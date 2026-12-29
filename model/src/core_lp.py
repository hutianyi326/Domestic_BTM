# -*- coding: utf-8 -*-
"""
LP 核心模块 - 从 notebook 抽出，供 web app + notebook 共用
- load_standard_data: 加载标准数据 + 一致性校验
- solve_month_lp:     单月 LP（按月分段调度）
- compute_metrics:    单点指标计算
- run_full_scan:      多 (cap, dur) 全年模拟（用于网格扫描）
"""
import os
import numpy as np
import pandas as pd
import pulp


def _get_solver(time_limit=120):
    """根据 LP_SOLVER 环境变量返回求解器对象.
    支持值:
        'cbc'   (默认): PULP_CBC_CMD, PuLP 自带, 无外部依赖
        'highs' (可选): HiGHS (highspy 直绑), 需 pip install highspy.
                       LP 加速 1.5-2×, MILP 加速 3-5×.
    """
    name = os.environ.get('LP_SOLVER', 'cbc').lower()
    # MILP 相对 gap: 整年充放互斥(8760 个 0/1)求最优要 5 分钟+, 给 1% gap 通常几十秒,
    #   而且拿到的解本身是整数可行的(互斥一定成立), 只是可能离最优差 ≤gap。
    gap = float(os.environ.get('LP_MIP_GAP', '0.01') or 0)
    if name == 'highs':
        try:
            solver = pulp.HiGHS(msg=0, timeLimit=time_limit, **({'gapRel': gap} if gap > 0 else {}))
            if solver.available():
                return solver
        except Exception:
            pass  # 回退 CBC
    return pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit,
                             **({'gapRel': gap} if gap > 0 else {}))


def _build_time_axis(dates, t_num):
    """由「日期」+「时」构造逐槽时间戳, 兼容 1h / 30min / 15min 及三种「时」编码。
    返回 (datetime Series, 每天槽数, 步长小时)。

    坑(线上真实事故): 旧写法一律 日期 + 时×1小时。15min 标准数据的「时」是槽序号 0~95
      (考核模块 assert_15min / data_adapter 同口径), 槽 95 被推到 3 天后 ——
      天数 151→154、步长 0.25→0.255、模型以为一天 94 槽: 情景B 日锚点/1充1放 的日切点每天漂 0.5h,
      分月 LP 把月末几天的槽算进下个月, 按小时的充放时段窗口整体错位。
    「时」三种编码:
      ① 槽序号 0..每天槽数-1(15min 标准格式)   → 偏移 = 时 × 每槽分钟 (1h 数据即原写法)
      ② 小时 0..23, 每小时重复多行            → 偏移 = 时 × 60 + 小时内序号 × 每槽分钟
      ③ 小数小时(0, 0.25, 0.5 ...)            → 偏移 = 时 × 60
    每天槽数取「每个日期行数」的众数, 不受首尾不完整日影响。
    """
    d = pd.to_datetime(dates).dt.normalize()
    t = pd.to_numeric(t_num, errors='coerce').astype(float)
    counts = d.value_counts()
    spd = int(counts.mode().iloc[0]) if len(counts) else 24
    if spd <= 0 or 1440 % spd != 0:
        spd = 24                                            # 非整分钟粒度: 退回按小时
    step_min = 1440 // spd
    if ((t % 1).abs() > 1e-9).any():
        off_min = t * 60.0                                  # ③
    elif spd > 24 and t.max() < 24:
        k = pd.Series(range(len(t)), index=t.index).groupby([d.values, t.values]).cumcount()
        off_min = t * 60.0 + k * step_min                   # ②
    else:
        off_min = t * step_min                              # ①
    return d + pd.to_timedelta(off_min, unit='m'), spd, 24.0 / spd


class DataError(ValueError):
    """用户数据本身的问题(中间空单元格 / 缺日期时 等)。入口脚本捕获后只报中文说明、不打 traceback,
    并按 [PROGRESS] stage=error 上报, 网页和 API 直接看得到。继承 ValueError, 老的 except ValueError 照样接得住。"""


def _excel_rows(pos, limit=5):
    """行位置(0 基, 与 Excel 数据行一一对应) → 'Excel 第 1842~1848、3361 行 等'。
    +2 = 1 基 + 表头行; 连续行并成区间, 只列前 limit 段。"""
    runs = []
    for p in np.asarray(pos, dtype=int):
        if runs and p == runs[-1][1] + 1:
            runs[-1][1] = p
        else:
            runs.append([p, p])
    txt = '、'.join(f'{a + 2}' if a == b else f'{a + 2}~{b + 2}' for a, b in runs[:limit])
    return f'Excel 第 {txt} 行{" 等" if len(runs) > limit else ""}'


def check_blank_cells(df, cols, label='标准数据', raw=None, shown=None):
    """数值列中间有空单元格(或非数字)就报错, 不替用户填 0。
    线上真实事故(2026-10-23/27 共 6 单): 「出力」「弃电量」中间留空 → 读表照单全收 →
      solve_month_lp 建 chg_c/chg_n 时上界是 NaN, pulp 抛 'upper bound must be finite',
      用户只看到 exit 1 + traceback, 改了三版数据才跑通。静默填 0 会凭空改掉那几个时段的出力/弃电/电价。
    cols:  要查的列, 不在 df 里的跳过(缺列由各自的读表逻辑处理)
    raw:   {列名: 转数字之前的原始列}, 用来区分「空」和「不是数字」
    shown: {内部列名: 用户表头}, 别名列报用户自己的列名
    """
    lines, total = [], 0
    for c in cols:
        if c not in df.columns:
            continue
        bad = pd.to_numeric(df[c], errors='coerce').isna().to_numpy()
        n = int(bad.sum())
        if not n:
            continue
        total += n
        name = (shown or {}).get(c, c)
        if n == len(bad):
            lines.append(f'  · 「{name}」整列为空 —— 用不到这一列就整列删掉, 否则请填满')
            continue
        msg = f'  · 「{name}」{n} 个: {_excel_rows(np.flatnonzero(bad))}'
        r = (raw or {}).get(c)
        r = df[c] if r is None else r.reindex(df.index)
        txt = r[bad & r.notna().to_numpy()]
        if len(txt):
            msg += f' (其中 {len(txt)} 个不是数字, 如 {str(txt.iloc[0])!r})'
        lines.append(msg)
    if lines:
        raise DataError(f'{label}有 {total} 个空单元格(或非数字), 模型不会替你填 0 —— 请补齐后再上传:\n'
                        + '\n'.join(lines))


def load_standard_data(file_or_path):
    """读取标准数据 sheet。返回 (df, days, actual, curt, theo)
    兼容: sheet 名 '标准数据' 或退回首个 sheet
          列名 '风光实发功率(kW)' 或 '光伏出力(kW)'/'出力(kW)'/'风光出力(kW)'/'光伏实发功率(kW)'
          缺 '风光理论功率(kW)' 时, theo = actual + curt
    """
    def _read(path_or_obj):
        try:
            return pd.read_excel(path_or_obj, sheet_name='标准数据', header=0)
        except (ValueError, KeyError):
            return pd.read_excel(path_or_obj, sheet_name=0, header=0)

    try:
        df = _read(file_or_path)
    except PermissionError:
        import shutil, tempfile, os as _os
        if isinstance(file_or_path, str):
            tmp = _os.path.join(tempfile.gettempdir(), '_temp_' + _os.path.basename(file_or_path))
            shutil.copy2(file_or_path, tmp)
            df = _read(tmp)
            try: _os.remove(tmp)
            except: pass
        else:
            raise
    # 列名归一: 兜底 str() — 有些 xlsx 表头单元格是纯数字, pandas 会读成 int
    df.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in df.columns]

    # 列别名归一: 统一到 '风光实发功率(kW)'
    _shown = {}                     # 内部列名 → 用户表头, 报错时报用户自己的列名
    if '风光实发功率(kW)' not in df.columns:
        for alias in ('光伏出力(kW)', '出力(kW)', '风光出力(kW)', '光伏实发功率(kW)'):
            if alias in df.columns:
                df = df.rename(columns={alias: '风光实发功率(kW)'})
                _shown['风光实发功率(kW)'] = alias
                break

    # 可选列: 超短期预测功率(kW)
    # 业务背景: 国网/调度对场站 D-1 报量 / D-0 超短期预测有考核, 储能可用来
    #   - 场站欠发 (实发 < 预测) → 中午放电拿"考核免罚"或"额外收益"
    #   - 场站超发 (实发 > 预测) → 充电相当于把"超发部分"吃下来, 成本接近 0
    # 此列**纯读入**, 当前不接 LP, 给后续策略迭代留接口.
    # 别名 → 归一到 '超短期预测功率(kW)'
    if '超短期预测功率(kW)' not in df.columns:
        for alias in ('超短期预测(kW)', '超短期出力(kW)', '超短期预测出力(kW)',
                      '超短期预测功率', '超短期预测出力', 'ultra_short_forecast_kw'):
            if alias in df.columns:
                df = df.rename(columns={alias: '超短期预测功率(kW)'})
                break

    _raw = {}                       # 转数字前的原值, 报错时区分「空」和「不是数字」
    for col in ['负荷(kW)', '弃电量(kW)', '风光实发功率(kW)', '风光理论功率(kW)',
                '超短期预测功率(kW)',
                '购电价(元/kWh)', '售电价(元/kWh)', '储能售电价(元/kWh)']:
        if col in df.columns:
            _raw[col] = df[col].copy()
            df[col] = pd.to_numeric(df[col], errors='coerce')

    # 末尾模板残留行: 模板铺到更长时段, 删数据时只清了部分列(常见是「弃电量」留一整列 0),
    #   pandas 不当空行 → 日期/时 读成 NaN → astype(int) 直接崩。
    #   (线上真实事故: 1-5 月 15min 数据拖了 6 月 2880 行, 网格扫描 1 秒报 IntCastingNaNError)
    #   只裁【末尾】连续缺时间戳的行; 中间缺时间戳说明数据本身断档, 静默删会让时序错位, 必须报出行号。
    import numpy as _np
    df['日期'] = pd.to_datetime(df['日期'], errors='coerce')
    _t_num = pd.to_numeric(df['时'], errors='coerce')
    _no_ts = (df['日期'].isna() | _t_num.isna()).to_numpy()
    if _no_ts.any():
        _ok = _np.flatnonzero(~_no_ts)
        if len(_ok) == 0:
            raise DataError('标准数据里没有任何带「日期」和「时」的有效行')
        _last = int(_ok[-1])
        _mid = _np.flatnonzero(_no_ts[:_last + 1])
        if len(_mid):
            _rows = '、'.join(str(int(i) + 2) for i in _mid[:5])       # +2 = Excel 行号(1 基, 含表头)
            raise DataError(f'标准数据中间有 {len(_mid)} 行缺「日期」或「时」(Excel 第 {_rows} 行'
                            f'{" 等" if len(_mid) > 5 else ""}), 其后还有正常数据 —— 请补齐或删掉这些行再上传')
        print(f'  [数据] 已裁掉末尾 {len(df) - (_last + 1)} 行无「日期/时」的模板残留行, 有效数据 {_last + 1} 行')
        df = df.iloc[:_last + 1].copy()
        _t_num = _t_num.iloc[:_last + 1]
    # 有日期/时、数值却留空的行(不论在中间还是末尾)一律报错: 进 LP 就是 NaN 上界, 填 0 又会改结果。
    #   负荷/购电价 不在这里查: 只有启用厂用电时才用得到, 由 run_one_point 启用时再查(独储根本不读)。
    #   超短期预测功率 纯读入不进 LP, 不查。
    check_blank_cells(df, ['风光实发功率(kW)', '弃电量(kW)', '风光理论功率(kW)',
                           '售电价(元/kWh)', '储能售电价(元/kWh)'], raw=_raw, shown=_shown)
    df['datetime'], _spd, _dt = _build_time_axis(df['日期'], _t_num)
    df['时']   = _t_num.astype(int)
    df['_ym'] = df['datetime'].dt.to_period('M')

    # PR-2 (2026-05-29): 通过唯一日期数推算 data_days, 兼容 1h / 30min / 15min
    # 旧版 days = len(df) / 24.0 仅在 1h 粒度下对; 15min 数据 (35040行) 会被算成 1460 天.
    # 天数 = 唯一日期数。不能数拼出来的时间戳: 旧写法 15min 槽序号溢出到后 3 天, 151 天算成 154
    days = float(df['日期'].dt.normalize().nunique())
    if days <= 0:
        days = max(1.0, len(df) / 24.0)
    # 步长 = 24h ÷ 每天槽数(众数), 与天数解耦 —— 旧写法 24×days/T 跟着天数一起歪(15min 全年 → 0.2521, 每天 95 槽)
    df.attrs['dt_hours'] = round(_dt, 4) if len(df) > 0 else 1.0
    df.attrs['slots_per_day'] = _spd

    # 可选列诊断: 超短期预测功率(kW)
    if '超短期预测功率(kW)' in df.columns:
        s = df['超短期预测功率(kW)'].fillna(0)
        n_nonzero = int((s > 0).sum())
        df.attrs['has_ultra_short_forecast'] = True
        print(f"  [数据] 检测到可选列 '超短期预测功率(kW)': "
              f"非零行={n_nonzero}/{len(df)}, max={s.max():.0f}kW, mean={s.mean():.0f}kW")
    else:
        df.attrs['has_ultra_short_forecast'] = False

    # 弃电/出力/理论 都是 kW × dt 才是 kWh; 这里保持 kW-sum, 让 run_one_point 再 × DT
    actual = df['风光实发功率(kW)'].clip(lower=0).sum()
    curt   = df['弃电量(kW)'].clip(lower=0).sum()
    if '风光理论功率(kW)' in df.columns:
        theo = df['风光理论功率(kW)'].clip(lower=0).sum()
        ref  = (df['风光理论功率(kW)'] - df['风光实发功率(kW)']).clip(lower=0).sum()
        if abs(curt - ref) / max(curt, 1) > 0.05:
            _file_curt = float(curt)
            _new = (df['风光理论功率(kW)'] - df['风光实发功率(kW)']).clip(lower=0)
            _chg = int(((_new - df['弃电量(kW)']).abs() > 1).sum())
            df['弃电量(kW)'] = _new
            curt = df['弃电量(kW)'].sum()
            # 替换不能静默: 用户手里「弃电量」列与模型实际用的差 >5%, 不记下来报告里的弃电就对不上账
            #   (线上真实事故: 高唐 1-5 月文件弃电量 34,801 MWh, 模型悄悄换成 45,469 MWh)
            df.attrs['curt_override'] = {'file_kw_sum': _file_curt, 'used_kw_sum': float(curt), 'slots_changed': _chg}
            print(f'  [数据] 「弃电量」合计与「理论−实发」相差 {abs(_file_curt - ref) / max(_file_curt, 1):.1%} > 5%, '
                  f'已改用 理论−实发 ({_chg} 槽数值变化)')
    else:
        theo = actual + curt

    return df, days, actual, curt, theo


def charge_price(raw):
    """充电(转移充电 / 独储网充)付的电价。负电价按原值计 —— 负价时段充电本身就有收益, 不能裁成 0。
    只把 <= -1 元/kWh 的值当 0: 那是禁放/禁充逻辑用的 -1 哨兵(真实负电价一般在 -0.1 元/kWh 以内);
    独储充电价可能直接取另一份文件的「储能售电价」列, 其中的 -1 禁放标记不能变成"充 1 度赚 1 元"。"""
    a = np.asarray(raw, dtype=float)
    return np.where(a <= -0.999, 0.0, a)


def solve_month_lp(sell_pv_raw, sell_ess_raw, curtail_kw, pv_actual_kw,
                   cap_kwh, p_rated_kw, threshold,
                   DOD=0.90, CHG_EFF=0.92, DIS_EFF=0.92,
                   block_during_curt=True,
                   forbid_simul=True,
                   daily_one_cycle=True,
                   daily_lp_mode=False,
                   daily_anchor_soc=False,  # 一个全局 S*, 每日午夜 SOC = S*
                   soc_init=None,           # 起始 SOC. None=自由 LpVariable, 数值=固定
                                            # 用于跨月连续 (上月末 SOC → 本月初)
                   allow_chg_curt=True,     # 允许"充弃电" (chg_c 通道). False = LP 设上限 0
                   allow_chg_nonc=True,     # 允许"充转移电" (chg_n 通道). False = LP 设上限 0
                   min_chg_dis_gap_h=0,     # 充放动作最小间隔 (小时). 0=无约束, >0 → MILP
                   dt_hours=1.0,            # PR-1 C1: 时间步长 (h). 默认 1.0 = 原版行为.
                                            # 0.25 = 15min (MPC), 0.5 = 30min
                   inject_cap_kw=None,      # 风光实发 + dis 的并网功率上限 (kW).
                                            # None = 无约束 (默认, 向后兼容)
                                            # 业务: 1.15 × 场站额定装机, station_rated 取 max(实发)×1.1
                   curt_threshold=0.0,      # 弃电价差下限 (元/kWh): chg_c 虚拟成本.
                                            # 0 = 弃电免费充无门槛 (老行为)
                   # ── 场站厂用电 (关口表内, 2026-09-23) ──
                   aux_load_kw=None,        # 厂用电负荷 (kW, 逐槽). None / 全 0 = 不启用,
                                            # LP 结构与旧版逐位一致 (不新增任何变量)
                   buy_price=None,          # 厂用电买网电价 (元/kWh, 逐槽), 启用时必填
                   aux_from_curt=True,      # 允许 弃电直供厂用 (电量免费)
                   aux_from_pv=True,        # 允许 实发直供厂用 (机会成本 = 售电价)
                   aux_dis_in_block=True,   # 禁放时段仍允许 储能→厂用:
                                            # 关口表内自用不倒送电网, 不加重弃电
                   simul_slots=None,        # 只给这些槽加互斥 0/1 (惰性 MILP).
                                            # None + forbid_simul=True = 全槽加(老行为)
                   aux_must_serve=None):    # bool 掩码: 这些槽的厂用电必须由场内供(不许买网电).
                                            # 供不上时用松弛变量兜底并如实报出, 不让 LP 直接不可行
    """
    LP 调度 — 充转移电+弃电, 倒送电网. 返回 dict

    目标函数 (2026-05 改):
        max  Σ dis·p_ess − chg_n·(p_pv + threshold) − chg_c·0
        即: 转移充储 (从风光出力中扣) 有价差门槛, 弃电充储 (从弃电中吸) 零成本零门槛

    block_during_curt: True = 弃电时段储能不能放电(避免加重弃电), 但仍可充电吸收弃电
                              chg_c 仍允许, dis 强制 0
    forbid_simul:      True = 同一时刻禁止同时充放 (MILP 互斥)
    daily_one_cycle:   仅在 daily_lp_mode=False 时生效
                       True = 每天总放电 ≤ 1 等效循环 (cap·DOD·DIS_EFF), SOC 跨天连续
    daily_lp_mode:     True = 365 次日 LP 模式 — 每天独立优化 24h, 强制 SOC[t=0]=SOC[t=24]=soc_min
                       对外接口仍是单次调用, 内部按日切片求解后拼接结果
    """
    T  = len(sell_pv_raw)
    DT = float(dt_hours)            # PR-1 C1: 不再硬编码 1.0
    slots_per_day = int(round(24.0 / DT))   # DT=1.0 → 24, DT=0.25 → 96
    p_pv  = charge_price(sell_pv_raw)                              # 负电价按原值: 负价充电即有收益
    p_ess = np.maximum(np.array(sell_ess_raw, dtype=float), 0.0)   # 放电价<0 的时段已禁放, 裁 0 不影响
    can_dis = (np.array(sell_ess_raw, dtype=float) >= 0).astype(float)
    curt  = np.clip(np.array(curtail_kw,    dtype=float), 0, None)
    pv    = np.clip(np.array(pv_actual_kw,  dtype=float), 0, None)
    # SOC 边界：DOD=0.9 → 可用区间居中 [5%, 95%]，宽度 = 0.9 × cap
    soc_min = (1 - DOD) / 2 * cap_kwh
    soc_max = (1 + DOD) / 2 * cap_kwh

    # ── 厂用电通道: 只有真填了负荷才启用 (全 0 / 缺列 = 不启用, LP 与旧版同构) ──
    aux_D = np.clip(np.asarray(aux_load_kw, dtype=float), 0, None) if aux_load_kw is not None \
        else np.zeros(T)
    aux_on = bool(aux_D.sum() > 1e-9)
    if aux_on and buy_price is None:
        raise ValueError('启用厂用电需要同时给 buy_price (购电价列)')
    aux_bp = np.asarray(buy_price, dtype=float) if aux_on else np.zeros(T)
    aux_must = (np.asarray(aux_must_serve, dtype=bool) if aux_must_serve is not None
                else np.zeros(T, dtype=bool))
    _M_unmet = float(aux_bp.max() * 10 + 10) if aux_on else 0.0   # 松弛罚价: 物理供不上才用

    # ────────────────────────────────────────────────────────────
    # daily_lp_mode: 365 次日 LP, 每天独立求解
    # ────────────────────────────────────────────────────────────
    if daily_lp_mode:
        chg_c_all = np.zeros(T); chg_n_all = np.zeros(T)
        dis_all   = np.zeros(T); soc_all   = np.zeros(T)
        alc_all = np.zeros(T); alp_all = np.zeros(T)
        als_all = np.zeros(T); alg_all = np.zeros(T); aum_all = np.zeros(T)
        _aux_kw = dict(aux_from_curt=aux_from_curt, aux_from_pv=aux_from_pv,
                       aux_dis_in_block=aux_dis_in_block)
        # PR-1 C3: slots_per_day 自适应 (DT=1.0→24, DT=0.25→96)
        n_days = T // slots_per_day
        for d in range(n_days):
            s, e = d * slots_per_day, (d + 1) * slots_per_day
            res = _solve_block_lp(
                p_pv[s:e], p_ess[s:e], can_dis[s:e],
                curt[s:e], pv[s:e],
                cap_kwh, p_rated_kw, threshold,
                CHG_EFF, DIS_EFF, soc_min, soc_max,
                block_during_curt=block_during_curt,
                forbid_simul=forbid_simul,
                daily_dis_cap=None,            # 不需要软约束
                soc_init=None, soc_end_eq_init=True,   # 自由闭环: LP 选最优起点, 终点 = 起点
                dt_hours=DT,                    # PR-1: 透传时间步长
                inject_cap_kw=inject_cap_kw,    # 2026-06-04: 透传并网上限
                curt_threshold=curt_threshold,  # 弃电价差下限
                aux_load_kw=(aux_D[s:e] if aux_on else None),
                buy_price=(aux_bp[s:e] if aux_on else None),
                aux_must_serve=(aux_must[s:e] if aux_on else None), **_aux_kw,
            )
            chg_c_all[s:e] = res['chg_curt_kw']
            chg_n_all[s:e] = res['chg_nonc_kw']
            dis_all[s:e]   = res['discharge_kw']
            soc_all[s:e]   = res['soc_kwh']
            alc_all[s:e] = res['aux_curt_kw']; alp_all[s:e] = res['aux_pv_kw']
            als_all[s:e] = res['aux_dis_kw'];  alg_all[s:e] = res['aux_grid_kw']
            aum_all[s:e] = res['aux_unmet_kw']
        # 月末非整段尾巴
        if T % slots_per_day != 0:
            s = n_days * slots_per_day
            res = _solve_block_lp(
                p_pv[s:], p_ess[s:], can_dis[s:],
                curt[s:], pv[s:],
                cap_kwh, p_rated_kw, threshold,
                CHG_EFF, DIS_EFF, soc_min, soc_max,
                block_during_curt=block_during_curt,
                forbid_simul=forbid_simul,
                daily_dis_cap=None,
                soc_init=None, soc_end_eq_init=True,   # 自由闭环: LP 选最优起点, 终点 = 起点
                dt_hours=DT,                    # PR-1: 透传
                inject_cap_kw=inject_cap_kw,    # 2026-06-04: 透传并网上限
                curt_threshold=curt_threshold,  # 弃电价差下限
                aux_load_kw=(aux_D[s:] if aux_on else None),
                buy_price=(aux_bp[s:] if aux_on else None),
                aux_must_serve=(aux_must[s:] if aux_on else None), **_aux_kw,
            )
            chg_c_all[s:] = res['chg_curt_kw']
            chg_n_all[s:] = res['chg_nonc_kw']
            dis_all[s:]   = res['discharge_kw']
            soc_all[s:]   = res['soc_kwh']
            alc_all[s:] = res['aux_curt_kw']; alp_all[s:] = res['aux_pv_kw']
            als_all[s:] = res['aux_dis_kw'];  alg_all[s:] = res['aux_grid_kw']
            aum_all[s:] = res['aux_unmet_kw']
        return {
            'chg_curt_kw':  chg_c_all,
            'chg_nonc_kw':  chg_n_all,
            'discharge_kw': dis_all,
            'soc_kwh':      soc_all,
            'aux_curt_kw':  alc_all,     # 弃电直供厂用
            'aux_pv_kw':    alp_all,     # 实发直供厂用
            'aux_dis_kw':   als_all,     # 储能放电供厂用
            'aux_grid_kw':  alg_all,     # 电网购电供厂用
            'aux_unmet_kw': aum_all,     # 强制场内供应但供不上的量
        }

    # 弃电时段标记：1=禁止放电，0=允许放电
    # 口径与数据生成对齐：用 sell_ess<0 作为权威信号（数据侧已按 12 MW 弃电阈值过滤毛刺）
    # 数据没有任何 -1 标记 = 不禁放(完全允许放电)。2026-09-15 前兜底按 curt>0 禁放, 已废止:
    #   高唐原版文件无标记 + 弃电量被换成 理论−实发(99% 时段>0) → 储能 99% 时段不许放电, 5MWh 年化 2.5 万
    #   (同数据另一版 52.6 万)。禁放必须由数据显式标注, 模型不替用户猜。
    # 充电（chg_c + chg_n）始终允许；只有"放电倒送电网"会加重弃电
    sell_ess_arr = np.array(sell_ess_raw, dtype=float)
    if block_during_curt:
        curt_mask = (sell_ess_arr < 0).astype(float)       # 只认 ess<0 标记; 无标记 = 全部允许放电
    else:
        curt_mask = np.zeros(T)

    prob = pulp.LpProblem('WS_ESS', pulp.LpMaximize)
    # 通道开关: False 时 LpVariable 上界设 0 → LP 该通道恒 0
    _chg_c_up = (lambda t: float(curt[t])) if allow_chg_curt else (lambda t: 0.0)
    _chg_n_up = (lambda t: float(pv[t]))   if allow_chg_nonc else (lambda t: 0.0)
    chg_c = [pulp.LpVariable(f'cc{t}', 0, _chg_c_up(t)) for t in range(T)]
    chg_n = [pulp.LpVariable(f'cn{t}', 0, _chg_n_up(t)) for t in range(T)]

    # 并网功率上限 (inject_cap_kw): 风光实发[t] + dis[t] ≤ inject_cap_kw
    # 等价收紧 dis 上界: dis_ub[t] = min(p_rated, inject_cap_kw - pv[t]) (非负)
    def _dis_ub(t):
        if curt_mask[t]:
            return 0.0
        base = p_rated_kw * float(can_dis[t])
        if inject_cap_kw is not None:
            base = min(base, max(0.0, float(inject_cap_kw) - float(pv[t])))
        return base
    dis   = [pulp.LpVariable(f'd{t}',  0,
             _dis_ub(t))
             for t in range(T)]
    soc   = [pulp.LpVariable(f's{t}', soc_min, soc_max) for t in range(T)]
    # 月初 SOC: 默认作为决策变量 (LP 自由选起点), 也可由调用方传 soc_init 固定数值
    # 固定数值用于"跨月连续": 上月 LP 算出的 soc[-1] 作为本月 soc_init, 避免跨月凭空充放
    if soc_init is None:
        soc_start = pulp.LpVariable('s_init', soc_min, soc_max)
    else:
        soc_start = float(soc_init)

    # ── 厂用电四条通路 (只在 aux_on 时建变量) ──
    #   弃电→厂用: 电量免费, 省下购电价   实发→厂用: 省购电价但丢售电价(机会成本)
    #   储能→厂用: 省购电价 (电从哪来的成本已在 chg_c/chg_n 里算过)
    #   电网→厂用: 兜底, 目标里不计 (它就是"没省下"的那部分)
    if aux_on:
        al_c = [pulp.LpVariable(f'alc{t}', 0, float(curt[t]) if aux_from_curt else 0.0)
                for t in range(T)]
        al_p = [pulp.LpVariable(f'alp{t}', 0, float(pv[t]) if aux_from_pv else 0.0)
                for t in range(T)]
        al_s = [pulp.LpVariable(f'als{t}', 0,
                (p_rated_kw if (aux_dis_in_block or not curt_mask[t]) else 0.0))
                for t in range(T)]
        # 电网兜底不建变量: = 负荷 − 其余三路(事后算)。少 T 个变量, MILP 快一截
        # 强制场内供应的槽: 允许一个带重罚的松弛量, 免得电池不够时整个 LP 不可行
        unmet = [pulp.LpVariable(f'aum{t}', 0, float(aux_D[t]) if aux_must[t] else 0.0)
                 for t in range(T)]

    # 目标: 转移充储扣门槛; 弃电充储默认零成本零门槛, 但 curt_threshold>0 时加虚拟成本
    #   (弃电价差下限: 仅当未来放电价差够大才占电池, 避免弃电填满挤掉更值钱循环)
    _obj = pulp.lpSum(
        dis[t] * p_ess[t] * DT
        - chg_n[t] * (p_pv[t] + threshold) * DT
        - chg_c[t] * curt_threshold * DT
        for t in range(T)
    )
    if aux_on:
        _obj += pulp.lpSum(
            (al_c[t] + al_s[t]) * aux_bp[t] * DT
            + al_p[t] * (aux_bp[t] - p_pv[t]) * DT
            - unmet[t] * _M_unmet * DT
            for t in range(T)
        )
    prob += _obj

    # 互斥 binary（仅在非弃电时段才有意义；弃电时段 chg=dis=0 已强制）
    # simul_slots 给定时只在这些槽建 0/1 —— 全年 8760 个 0/1 求解太慢(实测 >10min/点),
    #   而真正会"又充又放"的槽通常只有几百个, 惰性只钉这些槽, 结果同样满足互斥。
    _simul_idx = (range(T) if simul_slots is None else sorted(set(int(i) for i in simul_slots)))
    if forbid_simul:
        y = pulp.LpVariable.dicts('y', _simul_idx, cat='Binary')

    for t in range(T):
        prev = soc[t-1] if t > 0 else soc_start
        _dis_t = (dis[t] + al_s[t]) if aux_on else dis[t]     # 同一块电池: 上网放 + 供厂用
        prob += soc[t] == prev + (chg_c[t] + chg_n[t]) * CHG_EFF * DT - _dis_t / DIS_EFF * DT
        prob += chg_c[t] + chg_n[t] <= p_rated_kw
        if aux_on:
            # 单套 PCS: 充+放 总功率 ≤ 额定 (只在有厂用电时加, 免得动到已验证的老口径)
            prob += chg_c[t] + chg_n[t] + _dis_t <= p_rated_kw
            if aux_must[t]:          # 强制场内供应: 场内三路 + 松弛 = 负荷 (不许买网电)
                prob += al_c[t] + al_p[t] + al_s[t] + unmet[t] == float(aux_D[t])
            else:
                prob += al_c[t] + al_p[t] + al_s[t] <= float(aux_D[t])   # 差额买网电
            prob += chg_c[t] + al_c[t] <= float(curt[t])                  # 弃电用途: 充储+直供
            prob += chg_n[t] + al_p[t] <= float(pv[t])                    # 实发用途: 充储+直供
        if forbid_simul and t in y:
            # y=1 充电时段, y=0 放电(或闲置)时段
            # 弃电时段也加（即使 dis 已强制 0，加约束也无害）
            prob += chg_c[t] + chg_n[t] <= p_rated_kw * y[t]
            prob += _dis_t              <= p_rated_kw * (1 - y[t])

    # 一天一充一放约束: 每个自然日总放电 ≤ 1 等效循环 (cap × DOD × DIS_EFF)
    # SOC 跨天保持连续, 仅限制每天内的总放电量
    # PR-1 C3 + 单位修正: sum(dis[kW]) × DT = kWh, 才能 <= cap_kwh
    if daily_one_cycle:
        daily_dis_cap = cap_kwh * DOD * DIS_EFF        # kWh
        n_days = T // slots_per_day
        # 供厂用的放电也是同一块电池的吞吐, 一并算进"一天一循环"
        _d_all = (lambda t: dis[t] + al_s[t]) if aux_on else (lambda t: dis[t])
        for d in range(n_days):
            prob += pulp.lpSum(
                _d_all(d*slots_per_day + h) for h in range(slots_per_day)
            ) * DT <= daily_dis_cap
        if T % slots_per_day != 0:
            prob += pulp.lpSum(
                _d_all(t) for t in range(n_days*slots_per_day, T)
            ) * DT <= daily_dis_cap

    # 日 SOC 锚定: 全年用一个统一的 SOC 锚点 S* (=soc_start), 每天午夜回到该值
    # 物理意义: 储能日常运行循环回到固定状态, SOC 不在日间魔法跳变
    # 约束: soc[slots_per_day×d - 1] == soc_start, d = 1..n_days
    if daily_anchor_soc:
        n_days = T // slots_per_day
        for d in range(1, n_days + 1):
            prob += soc[d * slots_per_day - 1] == soc_start

    # ── 充放电最小间隔 N 小时 (MILP, 默认关) ────────────────────
    # 物理意义: 一次充电动作后, 至少 N 小时内不能反向放电 (反之亦然), 避免频繁切换损电池
    # z[t]=1 表示 t 时刻在充电; w[t]=1 表示 t 时刻在放电. 通过 big-M 链接连续变量.
    if min_chg_dis_gap_h and min_chg_dis_gap_h > 0:
        N = int(min_chg_dis_gap_h)
        z = pulp.LpVariable.dicts('z_chg', range(T), cat='Binary')
        w = pulp.LpVariable.dicts('w_dis', range(T), cat='Binary')
        for t in range(T):
            prob += chg_c[t] + chg_n[t] <= p_rated_kw * z[t]
            prob += (dis[t] + al_s[t] if aux_on else dis[t]) <= p_rated_kw * w[t]
            prob += z[t] + w[t] <= 1     # 同时刻互斥 (覆盖 forbid_simul 子集)
        # 窗口互斥: 充电动作 t 之前 N-1 小时不能有放电, 反之亦然
        # 等价: 对每对 (t1, t2) 距离 < N, z[t1] + w[t2] <= 1
        for t in range(T):
            for k in range(1, min(N, t + 1)):
                # t 充电 → t-k (k=1..N-1) 不能放电
                prob += z[t] + w[t - k] <= 1
                # t 放电 → t-k 不能充电
                prob += w[t] + z[t - k] <= 1

    prob.solve(_get_solver(time_limit=300))    # MILP 给更长上限
    _z = lambda vs: np.array([pulp.value(v) or 0 for v in vs])    # noqa: E731
    return {
        'chg_curt_kw': _z(chg_c),
        'chg_nonc_kw': _z(chg_n),
        'discharge_kw': _z(dis),
        'soc_kwh': _z(soc),
        'aux_curt_kw': _z(al_c) if aux_on else np.zeros(T),
        'aux_pv_kw':   _z(al_p) if aux_on else np.zeros(T),
        'aux_dis_kw':  _z(al_s) if aux_on else np.zeros(T),
        'aux_grid_kw': (np.clip(aux_D - _z(al_c) - _z(al_p) - _z(al_s), 0, None)
                        if aux_on else np.zeros(T)),
        'aux_unmet_kw': (_z(unmet) if aux_on else np.zeros(T)),
    }


def _solve_block_lp(p_pv, p_ess, can_dis, curt, pv,
                    cap_kwh, p_rated_kw, threshold,
                    CHG_EFF, DIS_EFF, soc_min, soc_max,
                    block_during_curt=True, forbid_simul=True,
                    daily_dis_cap=None,
                    soc_init=None, soc_end_eq_init=False,
                    allow_chg_curt=True, allow_chg_nonc=True,
                    dt_hours=1.0,                 # PR-1 C2 加
                    daily_cycle_anchors=None,     # PR-1 C2 加
                    inject_cap_kw=None,           # 2026-06-04: 风光实发+dis 并网上限
                    curt_threshold=0.0,           # 弃电价差下限 (元/kWh): chg_c 虚拟成本.
                                                  # 0 = 弃电免费充无门槛 (老行为).
                                                  # >0 = 仅当 η_rt×放电价 ≥ 此值才充弃电
                    aux_load_kw=None,             # 场站厂用电负荷 (kW). None/全 0 = 不启用
                    buy_price=None,               # 厂用电买网电价 (元/kWh)
                    aux_must_serve=None,          # 必须场内供应的槽掩码
                    aux_from_curt=True, aux_from_pv=True, aux_dis_in_block=True):
    """
    通用 LP 子块求解器 — 用于 daily_lp_mode 的单日, 也可用于其他自定义片段
    soc_init:        起始 SOC. None ⇒ 由 LP 自由选 [soc_min, soc_max]
    soc_end_eq_init: True ⇒ 末时段 SOC = 起始 SOC (闭环). 与 soc_init=None 组合 ⇒
                     "自由闭环": LP 在 [soc_min, soc_max] 选最优起点, 终点等于该起点
    daily_dis_cap:   日放电上限 (None=不约束)
    dt_hours:        时间步长 (h). 默认 1.0 = 原版行为
    daily_cycle_anchors: List[Tuple[int, int, float]] 或 None.
                     非 None 时覆盖 daily_dis_cap 的硬编码切片逻辑.
                     每 tuple = (slot_start, slot_end, already_dis_kwh):
                       约束 sum(dis[s:e])*dt_hours <= cap_kwh*DOD*DIS_EFF - already
                     用于 MPC 跨夜窗口 / 任意起点窗口.
    """
    T = len(p_pv); DT = float(dt_hours)
    slots_per_day = int(round(24.0 / DT))
    # 与 solve_month_lp 对齐: 只认 can_dis (=sell_ess>=0); 没有任何 -1 标记 = 不禁放
    if block_during_curt:
        curt_mask = (np.asarray(can_dis, dtype=float) < 0.5).astype(float)   # ess<0 时段禁放
    else:
        curt_mask = np.zeros(T)

    prob = pulp.LpProblem('WS_BLK', pulp.LpMaximize)
    _cc_up = (lambda t: float(curt[t])) if allow_chg_curt else (lambda t: 0.0)
    _cn_up = (lambda t: float(pv[t]))   if allow_chg_nonc else (lambda t: 0.0)
    chg_c = [pulp.LpVariable(f'cc{t}', 0, _cc_up(t)) for t in range(T)]
    chg_n = [pulp.LpVariable(f'cn{t}', 0, _cn_up(t)) for t in range(T)]
    # 2026-06-04: 风光实发 + dis ≤ inject_cap_kw (并网功率上限)
    def _dis_ub_block(t):
        if curt_mask[t]:
            return 0.0
        base = p_rated_kw * float(can_dis[t])
        if inject_cap_kw is not None:
            base = min(base, max(0.0, float(inject_cap_kw) - float(pv[t])))
        return base
    dis   = [pulp.LpVariable(f'd{t}',  0, _dis_ub_block(t)) for t in range(T)]
    soc   = [pulp.LpVariable(f's{t}', soc_min, soc_max) for t in range(T)]

    # ── 起始 SOC: 数值固定 或 LP 决策变量 ──
    if soc_init is None:
        soc_start = pulp.LpVariable('s_init', soc_min, soc_max)   # 自由 决策变量
    else:
        soc_start = soc_init  # 固定数值

    # ── 厂用电通道 (与 solve_month_lp 同口径; 不填负荷时不建变量) ──
    aux_D = np.clip(np.asarray(aux_load_kw, dtype=float), 0, None) if aux_load_kw is not None \
        else np.zeros(T)
    aux_on = bool(aux_D.sum() > 1e-9)
    if aux_on and buy_price is None:
        raise ValueError('启用厂用电需要同时给 buy_price (购电价列)')
    aux_bp = np.asarray(buy_price, dtype=float) if aux_on else np.zeros(T)
    aux_must = (np.asarray(aux_must_serve, dtype=bool) if aux_must_serve is not None
                else np.zeros(T, dtype=bool))
    _M_unmet = float(aux_bp.max() * 10 + 10) if aux_on else 0.0
    if aux_on:
        al_c = [pulp.LpVariable(f'alc{t}', 0, float(curt[t]) if aux_from_curt else 0.0)
                for t in range(T)]
        al_p = [pulp.LpVariable(f'alp{t}', 0, float(pv[t]) if aux_from_pv else 0.0)
                for t in range(T)]
        al_s = [pulp.LpVariable(f'als{t}', 0,
                (p_rated_kw if (aux_dis_in_block or not curt_mask[t]) else 0.0))
                for t in range(T)]
        # 电网兜底不建变量: = 负荷 − 其余三路(事后算)。少 T 个变量, MILP 快一截
        unmet = [pulp.LpVariable(f'aum{t}', 0, float(aux_D[t]) if aux_must[t] else 0.0)
                 for t in range(T)]

    # 目标: 放电收益 − 转移充储成本(含价差门槛) − 弃电充储虚拟成本(弃电价差下限)
    #   chg_c 本身电量免费, 但加 curt_threshold 后, 仅当未来放电价差够大才值得占电池
    _obj = pulp.lpSum(
        dis[t] * p_ess[t] * DT
        - chg_n[t] * (p_pv[t] + threshold) * DT
        - chg_c[t] * curt_threshold * DT
        for t in range(T)
    )
    if aux_on:      # 弃电/储能供厂用省购电价; 动用实发另扣售电价机会成本
        _obj += pulp.lpSum(
            (al_c[t] + al_s[t]) * aux_bp[t] * DT
            + al_p[t] * (aux_bp[t] - p_pv[t]) * DT
            - unmet[t] * _M_unmet * DT
            for t in range(T)
        )
    prob += _obj

    if forbid_simul:
        y = pulp.LpVariable.dicts('y', range(T), cat='Binary')
    for t in range(T):
        prev = soc[t-1] if t > 0 else soc_start
        _dis_t = (dis[t] + al_s[t]) if aux_on else dis[t]
        prob += soc[t] == prev + (chg_c[t] + chg_n[t]) * CHG_EFF * DT - _dis_t / DIS_EFF * DT
        prob += chg_c[t] + chg_n[t] <= p_rated_kw
        if aux_on:
            prob += chg_c[t] + chg_n[t] + _dis_t <= p_rated_kw     # 单套 PCS 总功率
            if aux_must[t]:
                prob += al_c[t] + al_p[t] + al_s[t] + unmet[t] == float(aux_D[t])
            else:
                prob += al_c[t] + al_p[t] + al_s[t] <= float(aux_D[t])
            prob += chg_c[t] + al_c[t] <= float(curt[t])
            prob += chg_n[t] + al_p[t] <= float(pv[t])
        if forbid_simul:
            prob += chg_c[t] + chg_n[t] <= p_rated_kw * y[t]
            prob += _dis_t              <= p_rated_kw * (1 - y[t])

    if soc_end_eq_init:
        prob += soc[T-1] == soc_start

    # PR-1 C4: 模式 A — daily_cycle_anchors 优先 (MPC 任意起点窗口)
    if daily_cycle_anchors is not None:
        daily_dis_cap_kwh = cap_kwh * DOD * DIS_EFF if 'DOD' in dir() else cap_kwh * 0.95 * DIS_EFF
        # 注意: _solve_block_lp 签名里没 DOD, soc_min/soc_max 已经体现 DOD,
        # 这里 cap_eff = soc_max - soc_min (=DOD×cap) × DIS_EFF
        cap_eff = (soc_max - soc_min) * DIS_EFF
        for slot_start, slot_end, already_kwh in daily_cycle_anchors:
            remaining = cap_eff - float(already_kwh)
            prob += pulp.lpSum(
                ((dis[t] + al_s[t]) if aux_on else dis[t]) * DT
                for t in range(int(slot_start), int(slot_end))
            ) <= max(0.0, remaining)
    # 模式 B: 旧 daily_dis_cap 路径 (向后兼容, slots_per_day 自适应)
    elif daily_dis_cap is not None:
        # sum(dis[kW]) × DT = kWh, <= cap_kwh
        n_days = T // slots_per_day
        _dall = (lambda t: dis[t] + al_s[t]) if aux_on else (lambda t: dis[t])
        for d in range(n_days):
            prob += pulp.lpSum(
                _dall(d*slots_per_day + h) for h in range(slots_per_day)
            ) * DT <= daily_dis_cap
        if T % slots_per_day != 0:
            prob += pulp.lpSum(
                _dall(t) for t in range(n_days*slots_per_day, T)
            ) * DT <= daily_dis_cap

    prob.solve(_get_solver(time_limit=30))
    _z = lambda vs: np.array([pulp.value(v) or 0 for v in vs])    # noqa: E731
    return {
        'chg_curt_kw':  _z(chg_c),
        'chg_nonc_kw':  _z(chg_n),
        'discharge_kw': _z(dis),
        'soc_kwh':      _z(soc),
        'aux_curt_kw':  _z(al_c) if aux_on else np.zeros(T),
        'aux_pv_kw':    _z(al_p) if aux_on else np.zeros(T),
        'aux_dis_kw':   _z(al_s) if aux_on else np.zeros(T),
        'aux_grid_kw':  (np.clip(aux_D - _z(al_c) - _z(al_p) - _z(al_s), 0, None)
                         if aux_on else np.zeros(T)),
        'aux_unmet_kw': (_z(unmet) if aux_on else np.zeros(T)),
    }


def resolve_aux_columns(df_data, aux_load_col='负荷(kW)', aux_buy_col=None, dt_hours=1.0,
                        verbose=True):
    """解析场站厂用电的两列。返回 (负荷kW数组, 购电价数组, 负荷列名, 购电价列名)。

    口径: 列缺失 / 全 0 = 不启用 (返回全 None)。填了负荷却没有购电价列 → 直接报错,
    不猜价格 —— 猜错就是白算一遍。购电价列按 购电价 → 负荷电价 顺序找。
    只由 run_one_point 调用; gen_log 出底稿直接取 run_one_point 的调度(2026-10-27 起), 两边不会再漂移。
    """
    if aux_load_col not in df_data.columns:
        return None, None, None, None
    d = pd.to_numeric(df_data[aux_load_col], errors='coerce').fillna(0.0).clip(lower=0)
    if float(d.sum()) <= 1e-9:
        return None, None, None, None
    bcol = aux_buy_col
    if not bcol:
        for c in ('购电价(元/kWh)', '负荷电价(元/kWh)'):
            if c in df_data.columns and pd.to_numeric(df_data[c], errors='coerce').notna().any():
                bcol = c
                break
    if not bcol:
        raise DataError(f'填了「{aux_load_col}」但找不到购电价列 '
                        f'(需要 购电价(元/kWh) 或 负荷电价(元/kWh))')
    D = d.values.astype(float)
    bp = pd.to_numeric(df_data[bcol], errors='coerce').fillna(0.0).values.astype(float)
    if verbose:
        print(f'  [厂用电] 启用: 负荷列「{aux_load_col}」年 {D.sum() * float(dt_hours) / 1e4:.1f} 万kWh, '
              f'购电价列「{bcol}」均值 {bp.mean():.4f} 元/kWh')
    return D, bp, aux_load_col, bcol


def solve_no_simul(solve_fn, max_rounds=6, tol=1.0, verbose=True):
    """惰性互斥: 反复调用 solve_fn(simul_slots) 直到没有"同一槽又充又放"。

    solve_fn(simul_slots) 要返回 solve_month_lp 那样的 dict。
    为什么不直接全年 MILP: 8760 个 0/1 实测单点 >10 分钟, 定容扫描几十个点根本跑不完;
    而真会同时充放的槽通常只有几百个, 钉住这些槽即可, 结果同样满足互斥。
    tol=1.0 kW: 低于这个值当数值噪声。
    """
    slots = set()
    for rnd in range(max_rounds):
        # 注意必须传 list(可能是空): 传 None 会被 solve_month_lp 当成"全槽加 0/1"(整年 MILP, 实测 300s/点)
        res = solve_fn(sorted(slots))
        chg = res['chg_curt_kw'] + res['chg_nonc_kw']
        dis = res['discharge_kw'] + res.get('aux_dis_kw', 0)
        viol = set(int(i) for i in np.flatnonzero((chg > tol) & (dis > tol)))
        new = viol - slots
        if not new:
            if verbose and slots:
                print(f'  [互斥] 惰性 MILP 收敛: {rnd} 轮, 钉了 {len(slots)} 个槽, 无同时充放')
            return res, slots, True
        slots |= new
        if verbose:
            print(f'  [互斥] 第 {rnd + 1} 轮发现 {len(new)} 个同时充放槽, 加 0/1 重解 '
                  f'(累计 {len(slots)})')
    if verbose:
        print(f'  [互斥] 警告: {max_rounds} 轮仍未收敛, 最后一解可能仍有同时充放槽')
    return res, slots, False


def run_one_point(df_data, cap_kwh, p_rated, threshold,
                  DOD=0.90, CHG_EFF=0.92, DIS_EFF=0.92,
                  sys_opex_per_kwh=0.04, total_curt_kwh=None, data_days=None,
                  price_col='售电价(元/kWh)', block_during_curt=True,
                  forbid_simul=True,
                  daily_one_cycle=True,      # 月度LP模式下的"日放电上限"软约束
                  daily_lp_mode=False,       # True = 365 次日 LP (自动 SOC 闭环, 旧 B)
                  full_year_lp=False,        # True = 一次 8760 小时 LP (跨日 SOC 连续, 真正全局上限)
                  daily_anchor_soc=False,    # True (配合 full_year_lp): 每日午夜 SOC = 同一锚点 S*
                  capture_rate=0.90,         # 模板 Q12: 储能实际捕获率
                  share_ratio=1.0,           # 场站分成比例（业主拿到的比例）
                  conversion_factor=1.0,     # 模板 R16: 弃电率折算倍率
                  capacity_revenue_yr=0.0,   # 容量电价 元/年
                  standalone_mode=False,     # True = 独储 (sell_ess<0 用 sell_pv 替换, 模拟电网随时收)
                  chg_price_col=None,        # 上网电价(充电时付): None=用 price_col
                  dis_price_col=None,        # 下网电价(放电时收): None=旧逻辑 '储能售电价' or price_col
                  allow_chg_curt=True,       # 允许"充弃电" (chg_c). False = LP 该通道恒 0
                  allow_chg_nonc=True,       # 允许"充转移电" (chg_n). False = LP 该通道恒 0
                  min_chg_dis_gap_h=0,       # 充放动作最小间隔 (h). 0=不约束, >0 → MILP
                  dt_hours=1.0,               # PR-1 T3: 时间步长. 默认 1.0 = 原版
                  inject_max_ratio=1.1,       # 风光储一体并网功率上限: 风光实发+dis ≤ ratio×max(实发)
                                              # 内置默认 1.1 (实务口径, 对外 1.15× 场站装机).
                                              # 传 None / 0 = 关闭约束 (调试用).
                                              # standalone_mode=True 时自动忽略.
                  curt_threshold=0.0,         # 弃电价差下限 (元/kWh): 仅当 η_rt×放电价 ≥ 此值
                                              # 才充弃电. 0 = 弃电免费充无门槛 (老行为)
                  # ── 场站厂用电 (关口表内, 2026-09-23) ──
                  aux_load_col='负荷(kW)',     # 厂用电负荷列. 该列缺失/全 0 = 不启用
                  aux_buy_col=None,           # 厂用电买网电价列. None = 自动找
                                              # 购电价(元/kWh) → 负荷电价(元/kWh)
                  aux_enable=None,            # None = 自动(填了就算); False = 强制关
                  aux_capture_rate=1.0,       # 自用降本捕获率: 自用不过市场, 默认不打折
                  aux_share_ratio=None,       # 自用降本分成. None = 跟 share_ratio 一致
                  aux_misc_exempt=True,       # 供厂用的放电不计杂费(关口表内不过网)
                  aux_from_curt=True, aux_from_pv=True,
                  aux_dis_in_block=True,      # 禁放时段仍可供厂用(不倒送电网)
                  # ── 厂用电两个口径选项 (默认都关 = 全时段按经济性优化) ──
                  aux_only_when_no_gen=False, # True = 风光有出力的时段不计厂用电
                                              #        (认为场站发电本来就自供了)
                  aux_force_storage=False,    # True = 风光不发电的时段, 厂用电强制由场内供
                                              #        (即储能兜底, 不许买网电); 供不上会如实报出
                  return_dispatch=False,      # True = 返回值多一个 '_dispatch'(逐槽调度 + 实际用的电价),
                                              #        给 gen_log 出底稿用, 保证底稿与扫描是同一次求解
                  misc_after_capture=False):  # True = 杂费全额扣, 捕获率/分成只打在电能量收益上
                                              #        (V3.4.2 经评口径, 独储用; 默认 False = 老口径一起打折)
    """对一个 (cap, P) 跑全年月度 LP，返回汇总指标 dict

    price_col: 默认价列 (兼容旧 API). 若 chg_price_col / dis_price_col 同时 None,
               充电付 price_col, 放电收 '储能售电价(元/kWh)' 列 (如有) 否则 price_col.
    chg_price_col: 独储充电支付的"上网电价"列名. None = 用 price_col.
    dis_price_col: 独储放电收到的"下网电价"列名. None = 旧逻辑.
    block_during_curt: 弃电时段禁止储能充放
    daily_one_cycle: 每天总放电 ≤ 1 等效循环 (默认 True, 主流光储口径)
    """
    # PR-2: 自动从 df 推 dt_hours (load_standard_data 已设 attrs['dt_hours'])
    # 优先级: 显式 kwarg > df.attrs['dt_hours'] > 1.0 (向后兼容)
    if dt_hours == 1.0 and hasattr(df_data, 'attrs') and 'dt_hours' in df_data.attrs:
        dt_hours = float(df_data.attrs['dt_hours'])
    DT_local = float(dt_hours)
    if data_days is None:
        data_days = float(df_data['日期'].dt.normalize().nunique()) if '日期' in df_data.columns \
                    else len(df_data) * DT_local / 24.0
    # total_curt_kwh: 输入是 kW-sum (历史接口), 这里 × DT 转 kWh
    if total_curt_kwh is None:
        total_curt_kwh = df_data['弃电量(kW)'].sum() * DT_local

    chg_c = np.zeros(len(df_data)); chg_n = np.zeros(len(df_data))
    dis_a = np.zeros(len(df_data)); soc_a = np.zeros(len(df_data))

    # 价格列解析: chg_price_col / dis_price_col 优先, 否则回退到旧逻辑
    chg_col_resolved = chg_price_col if chg_price_col else price_col
    if dis_price_col:
        ess_col_global = dis_price_col
    else:
        ess_col_global = '储能售电价(元/kWh)' if '储能售电价(元/kWh)' in df_data.columns else price_col
    # 验证存在
    for c in (chg_col_resolved, ess_col_global):
        if c not in df_data.columns:
            raise KeyError(f"价格列 '{c}' 不在数据集中. 可用列: {[x for x in df_data.columns if '价' in str(x)]}")
    # 价格列可由 API 指定任意列名(chg_price_col / dis_price_col), 读表时查不到 —— 进 LP 前再兜一道, NaN 进 pulp 只会崩
    check_blank_cells(df_data, list(dict.fromkeys((chg_col_resolved, ess_col_global))))

    # ── standalone_mode: 真独储完整变换 (3 件事, 2026-05-29 改) ──
    #   ① 弃电量 = 0 → chg_c 上界 = 0 → 关闭"蹭弃电免费充储"通道
    #   ② 风光实发 = p_rated → chg_n 上界 = p_rated → chg 仅受额定功率限
    #   ③ 限电(block=True) 保留 sell_ess<0 标记；不限电(block=False) 替换为节点价
    #
    # 历史 第④件事 (杂费加到 chg 成本) 已删除:
    #   旧语义: LP 门槛 = η×放电价 - 节点价 - 杂费 > threshold (门槛含杂费扣减)
    #   新语义: LP 门槛 = η×放电价 - 节点价         > threshold (纯价差门槛, 杂费独立)
    #   杂费改成在 F 端按充电量扣 (跟风储一体的 F 端扣口径一致, 但基数不同)
    if standalone_mode:
        df_data = df_data.copy()
        df_data['弃电量(kW)']      = 0.0
        df_data['风光实发功率(kW)'] = float(p_rated)
        if not block_during_curt:
            mask_neg = df_data[ess_col_global] < 0
            df_data.loc[mask_neg, ess_col_global] = df_data.loc[mask_neg, chg_col_resolved]

    # 2026-06-04: 风光储一体并网功率上限 (内置默认 1.1)
    #   风光实发[t] + dis[t] ≤ inject_cap_kw = ratio × max(风光实发)
    #   独储模式自动忽略 (实发被改成 p_rated 常数, 无意义)
    _inject_cap = None
    if inject_max_ratio and float(inject_max_ratio) > 0 and not standalone_mode:
        _actual_max = float(df_data['风光实发功率(kW)'].clip(lower=0).max())
        _inject_cap = float(inject_max_ratio) * _actual_max
        print(f'  [并网上限] 实测峰值={_actual_max:.0f}kW × {inject_max_ratio:.2f} = '
               f'{_inject_cap:.0f}kW (风光实发+dis ≤ 此值)')

    # ── 厂用电: 列在就自动启用, 不用额外开关 (全 0 / 缺列 = 不启用) ──
    #   独储没有"场站厂用电"这回事, 强制关
    _aux_D = _aux_bp = _aux_col_used = _aux_buy_used = None
    _aux_must = None
    if aux_enable is not False and not standalone_mode:      # 独储没有场站厂用电这回事
        _aux_D, _aux_bp, _aux_col_used, _aux_buy_used = resolve_aux_columns(
            df_data, aux_load_col, aux_buy_col, dt_hours=DT_local)
        # 启用了厂用电就不许中间留空(整列空/全 0 = 不启用): 负荷空格当 0 会凭空抹掉那几个时段的厂用电,
        #   购电价空格当 0 等于那几个时段买网电免费。只在风光储且真启用厂用电时查 —— 独储不读这两列,
        #   不能因为一列用不到的「负荷」把独储用户拦下
        if _aux_D is not None:
            check_blank_cells(df_data, [_aux_col_used, _aux_buy_used])
    if _aux_D is not None:
        _gen = np.clip(df_data['风光实发功率(kW)'].values.astype(float), 0, None)
        _no_gen = _gen <= 1e-6
        if aux_only_when_no_gen:     # 有发电的时段认为场站自己就供了, 不进模型
            _cut = float((_aux_D[~_no_gen] * DT_local).sum())
            _aux_D = np.where(_no_gen, _aux_D, 0.0)
            print(f'  [厂用电] 选项① 有发电时不计厂用电: 扣掉 {_cut / 1e4:.1f} 万kWh, '
                  f'只算不发电时段的 {float((_aux_D * DT_local).sum()) / 1e4:.1f} 万kWh')
            if float(_aux_D.sum()) <= 1e-9:      # 全年都有出力 → 没有要算的厂用电
                _aux_D = _aux_bp = None
        if _aux_D is not None and aux_force_storage:
            _aux_must = _no_gen & (_aux_D > 1e-9)
            print(f'  [厂用电] 选项② 不发电时段强制场内供应: {int(_aux_must.sum())} 个时段, '
                  f'{float((_aux_D[_aux_must] * DT_local).sum()) / 1e4:.1f} 万kWh')
    # 有厂用电就强制 MILP 互斥: 供厂用的放电价(购电价)远高于上网价, "一边充免费弃电、
    #   一边按购电价放给厂用"在纯 LP 里是有利可图的(等于把弃电无损绕过 SOC 上限), 必须禁掉。
    if _aux_D is not None and not forbid_simul:
        forbid_simul = True       # 供厂用按购电价放, 不禁的话 LP 会"一边充免费弃电一边放"绕过 SOC 上限
        print('  [厂用电] 已自动开启充放互斥 (MILP, 相对 gap '
              f"{os.environ.get('LP_MIP_GAP', '0.01')}): 防止同一时刻又充又放")
    _aux_kw = dict(aux_load_kw=_aux_D, buy_price=_aux_bp, aux_must_serve=_aux_must,
                   aux_from_curt=aux_from_curt, aux_from_pv=aux_from_pv,
                   aux_dis_in_block=aux_dis_in_block)
    al_c = np.zeros(len(df_data)); al_p = np.zeros(len(df_data))
    al_s = np.zeros(len(df_data)); al_g = np.zeros(len(df_data))
    al_u = np.zeros(len(df_data))

    # ── 模式 1: 全年 LP (一次性 8760 小时, SOC 全年连续) ──
    if full_year_lp:
        def _solve_fy(_slots):
            return solve_month_lp(
                df_data[chg_col_resolved].values, df_data[ess_col_global].values,
                df_data['弃电量(kW)'].values, df_data['风光实发功率(kW)'].values,
                cap_kwh, p_rated, threshold, DOD, CHG_EFF, DIS_EFF,
                block_during_curt=block_during_curt,
                forbid_simul=forbid_simul, simul_slots=_slots,
                daily_one_cycle=daily_one_cycle,
                daily_lp_mode=daily_lp_mode,
                daily_anchor_soc=daily_anchor_soc,
                allow_chg_curt=allow_chg_curt,
                allow_chg_nonc=allow_chg_nonc,
                min_chg_dis_gap_h=min_chg_dis_gap_h,
                dt_hours=dt_hours,             # PR-1 T3: 透传
                inject_cap_kw=_inject_cap,     # 2026-06-04
                curt_threshold=curt_threshold, # 弃电价差下限
                **_aux_kw,                     # 厂用电四通路 (不填负荷时不建变量)
            )
        res = _solve_fy(None)                  # forbid_simul=True 时 None = 全槽互斥
        chg_c[:] = res['chg_curt_kw']; chg_n[:] = res['chg_nonc_kw']
        dis_a[:] = res['discharge_kw']; soc_a[:] = res['soc_kwh']
        al_c[:] = res['aux_curt_kw']; al_p[:] = res['aux_pv_kw']
        al_s[:] = res['aux_dis_kw'];  al_g[:] = res['aux_grid_kw']
        al_u[:] = res['aux_unmet_kw']
    else:
     # ── 模式 2: 月度 LP (按 _ym 列分组, 每月一个 LP) ──
     # ★ 跨月连续: 上月末 SOC → 本月初 soc_init, 避免月与月之间凭空增减电量
     #   第 1 个月 soc_init=None (LpVariable 自由选起点)
     #   全年首末 不强制闭环 (full_year_lp=True 时才闭环)
     _carry_soc = None
     for ym in df_data['_ym'].unique():
        idx = (df_data['_ym'] == ym).values
        d = df_data[idx]
        def _solve_m(_slots, idx=idx, d=d, _soc0=_carry_soc):
            return solve_month_lp(
                d[chg_col_resolved].values, d[ess_col_global].values,
                d['弃电量(kW)'].values, d['风光实发功率(kW)'].values,
                cap_kwh, p_rated, threshold, DOD, CHG_EFF, DIS_EFF,
                block_during_curt=block_during_curt,
                forbid_simul=forbid_simul,
                daily_one_cycle=daily_one_cycle,
                daily_lp_mode=daily_lp_mode,
                soc_init=_soc0,        # ★ 第 1 月=None (自由), 之后月=上月末 SOC
                dt_hours=dt_hours,     # PR-1 T3: 透传
                inject_cap_kw=_inject_cap,      # 2026-06-04
                curt_threshold=curt_threshold,  # 弃电价差下限
                aux_load_kw=(_aux_D[idx] if _aux_D is not None else None),
                buy_price=(_aux_bp[idx] if _aux_bp is not None else None),
                aux_must_serve=(_aux_must[idx] if _aux_must is not None else None),
                aux_from_curt=aux_from_curt, aux_from_pv=aux_from_pv,
                aux_dis_in_block=aux_dis_in_block,
                simul_slots=_slots,
            )
        res = _solve_m(None)
        chg_c[idx] = res['chg_curt_kw']; chg_n[idx] = res['chg_nonc_kw']
        dis_a[idx] = res['discharge_kw']; soc_a[idx] = res['soc_kwh']
        al_c[idx] = res['aux_curt_kw']; al_p[idx] = res['aux_pv_kw']
        al_s[idx] = res['aux_dis_kw'];  al_g[idx] = res['aux_grid_kw']
        al_u[idx] = res['aux_unmet_kw']
        # 记录这个月末 SOC, 下月作 soc_init
        _carry_soc = float(res['soc_kwh'][-1]) if len(res['soc_kwh']) > 0 else None

    sell_pv  = charge_price(df_data[chg_col_resolved].values)      # 与 LP 同口径: 负电价按原值
    sell_ess = np.maximum(df_data[ess_col_global].values, 0.0)
    # PR-2: kW-sum × DT = kWh, 然后年化
    total_chg = (chg_c.sum() + chg_n.sum()) * DT_local         # kWh (一段数据期内)
    total_dis = dis_a.sum() * DT_local                          # kWh
    revenue   = (dis_a * sell_ess).sum() * DT_local             # 元 (kW × 元/kWh × 小时)
    cost_pv   = (chg_n * sell_pv).sum() * DT_local              # 元
    energy_pl = revenue - cost_pv                                # 元
    avg_chg   = cost_pv / total_chg if total_chg > 0 else 0.0   # 元/kWh
    avg_dis   = revenue / total_dis if total_dis > 0 else 0.0
    scale     = 365.0 / data_days if data_days > 0 else 1.0
    annual_dis = total_dis * scale
    annual_chg = total_chg * scale
    annual_pl  = energy_pl * scale
    # 年循环 = 年放电量 ÷ (装机 × DOD × 放电效率), 与经评模板「核心输入!Q33」同口径 (2026-10-14)
    #   放电量含储能供厂用(同一块电池)。旧口径 充电量 ÷ (装机 × DOD) 多算 1/η充 ≈ 8.7%,
    #   情景B(每天 ≤ 1 等效循环)会报出 >365 次
    _dis_cell = (dis_a.sum() + al_s.sum()) * DT_local
    cycles     = (_dis_cell / (cap_kwh * DOD * DIS_EFF)) * scale if cap_kwh > 0 else 0.0

    # 杂费 (运维/管理等), F 端统一扣 (2026-05-29 起):
    #   - 风储一体 (standalone_mode=False): 按 放电量, F 端扣
    #   - 真独储  (standalone_mode=True ): 按 充电量, F 端扣
    # LP 内部不再处理杂费, 价差门槛恢复纯价差语义 (η × 放电价 − 节点价 > threshold)
    if standalone_mode:
        misc_yr = sys_opex_per_kwh * annual_chg     # 按充电量
    else:
        misc_yr = sys_opex_per_kwh * annual_dis     # 按放电量
    misc_yr_for_F = misc_yr

    # ── 厂用电自用: 与套利分开记账, 不混进电能量收益 ──
    #   算的是【储能带来的增量】: 没有电池时, 弃电/实发本来就能直供一部分厂用,
    #   那部分不是储能的功劳。增量 = 有电池的 LP 最优 − 无电池的逐槽最优(无时间耦合, 闭式解)
    aux_on_flag = _aux_D is not None
    aux_rows = {}
    # 自检: 同一槽又充又放 = 物理上不成立(一套 PCS), 必须是 0。MILP 求解器若撞时限可能留残余
    _simul_cnt = int(((chg_c + chg_n > 1.0) & (dis_a + al_s > 1.0)).sum())
    if _simul_cnt and forbid_simul:
        print(f'  [警告] 有 {_simul_cnt} 个时段同时充放, 但互斥是开着的 —— 求解器可能撞了时限, 结果偏乐观')
    elif _simul_cnt:
        print(f'  [提示] 有 {_simul_cnt}/{len(dis_a)} 个时段同时充放 (充放互斥未开, FORBID_SIMUL=0)。'
              f'弃电免费时纯 LP 会这么解, 等于让弃电绕过 SOC 上限多送一段, 结果偏乐观。'
              f'要禁掉: 环境变量 FORBID_SIMUL=1 (会变 MILP, 慢一个量级)')
    if aux_on_flag:
        _dt = DT_local
        aux_load_kwh = float((_aux_D * _dt).sum()) * scale
        aux_curt_kwh = float((al_c * _dt).sum()) * scale
        aux_pv_kwh   = float((al_p * _dt).sum()) * scale
        aux_dis_kwh  = float((al_s * _dt).sum()) * scale
        aux_grid_kwh = float((al_g * _dt).sum()) * scale
        _avoided = float(((_aux_D - al_g) * _aux_bp * _dt).sum()) * scale    # 少买的网电(元)
        _oppcost = float((al_p * sell_pv * _dt).sum()) * scale               # 动用实发的机会成本
        aux_net  = _avoided - _oppcost                                       # 自用净降本(元/年)
        # 无电池基线: 逐槽先用弃电(免费), 再看 购电价 > 售电价 才动用实发
        _b_c = np.minimum(_aux_D, np.clip(df_data['弃电量(kW)'].values.astype(float), 0, None))
        _rest = _aux_D - _b_c
        _use_pv = (_aux_bp > sell_pv).astype(float)
        _b_p = np.minimum(_rest, np.clip(df_data['风光实发功率(kW)'].values.astype(float), 0, None)) * _use_pv
        aux_base = float(((_b_c * _aux_bp + _b_p * (_aux_bp - sell_pv)) * _dt).sum()) * scale
        aux_gain = aux_net - aux_base                                        # 储能带来的增量
        _unmet_kwh = float((al_u * _dt).sum()) * scale
        if _unmet_kwh > 1.0:
            print(f'  [厂用电] 警告: 强制场内供应有 {_unmet_kwh / 1e4:.2f} 万kWh 供不上 '
                  f'(电池容量/功率不够), 这部分仍按买网电记, 已在指标里单列')
        aux_rows = {
            '厂用电口径':            ('仅不发电时段' if aux_only_when_no_gen else '全时段')
                                     + ('; 不发电时段强制场内供应' if aux_force_storage else ''),
            '强制场内供应未满足(kWh)': round(_unmet_kwh, 0),
            '厂用电负荷列':          _aux_col_used,
            '厂用电购电价列':        _aux_buy_used,
            '年厂用电量(kWh)':       round(aux_load_kwh, 0),
            '弃电直供厂用(kWh)':     round(aux_curt_kwh, 0),
            '实发直供厂用(kWh)':     round(aux_pv_kwh, 0),
            '储能供厂用(kWh)':       round(aux_dis_kwh, 0),
            '电网购电供厂用(kWh)':   round(aux_grid_kwh, 0),
            '厂用电自供率':          round(1 - aux_grid_kwh / aux_load_kwh, 4) if aux_load_kwh > 0 else 0.0,
            '年化避免购电(元)':      round(_avoided, 0),
            '年化动用实发机会成本(元)': round(_oppcost, 0),
            '年化自用净降本(元)':    round(aux_net, 0),
            '年化自用降本_无储基线(元)': round(aux_base, 0),
            '年化自用降本_储能增量(元)': round(aux_gain, 0),
        }
        # 杂费基数说明: annual_dis 只统计【上网放电】(供厂用的 al_s 不在 dis_a 里),
        #   所以"关口表内自用不缴过网杂费"是天然成立的, 这里不需要再减一次。
        #   若哪天要让自用也摊杂费, 在这里加, 别去动 annual_dis。
        aux_rows['杂费基数口径'] = ('上网放电量(供厂用不计)' if aux_misc_exempt
                                     else '上网放电量(供厂用不计, 口径开关已关但当前实现一致)')
    else:
        aux_gain = 0.0

    # F_折算收益 = (电能量收益 − 杂费) × 捕获率 × 分成 × 折算 + 容量电价 × 折算
    #              + 自用降本(储能增量) × 自用捕获率 × 自用分成 × 折算
    _aux_share = share_ratio if aux_share_ratio is None else float(aux_share_ratio)
    if misc_after_capture:
        F_arb = (annual_pl * capture_rate * share_ratio - misc_yr_for_F) * conversion_factor \
                + capacity_revenue_yr * conversion_factor
    else:
        F_arb = (annual_pl - misc_yr_for_F) * capture_rate * share_ratio * conversion_factor \
                + capacity_revenue_yr * conversion_factor
    F_aux = aux_gain * float(aux_capture_rate) * _aux_share * conversion_factor
    F_yuan = F_arb + F_aux

    out = {
        '同时充放时段数': _simul_cnt,
        **({'F_套利部分(元)': round(F_arb, 0), 'F_自用部分(元)': round(F_aux, 0)} if aux_on_flag else {}),
        **aux_rows,
        '充电加权电价': round(avg_chg, 4),
        '放电加权电价': round(avg_dis, 4),
        '年循环': round(cycles, 1),
        '年放电(kWh)': round(annual_dis, 0),          # 只含上网放电; 供厂用见「储能供厂用(kWh)」
        '年充电(kWh)': round(annual_chg, 0),
        '年充电_非弃电(kWh)': round(chg_n.sum() * DT_local * scale, 0),   # 光储一体拆机制补差用
        '年化电能量收益(元)': round(annual_pl, 0),
        '年化杂费(元)':       round(misc_yr, 0),
        '年化系统运行费(元)': round(misc_yr, 0),   # 保留兼容键, 等于杂费
        '年化容量电价(元)':   round(capacity_revenue_yr, 0),
        'F_折算收益(元)':    round(F_yuan, 0),
        '弃电消纳率': round(chg_c.sum() / total_curt_kwh, 4) if total_curt_kwh > 0 else 0.0,
        'PV转移占比': round(chg_n.sum() / total_chg, 4) if total_chg > 0 else 0.0,
    }
    if return_dispatch:
        # 逐槽调度原样交出去, 底稿不再自己重解一遍 LP —— 2026-10-27 前 gen_log 自己调 solve_month_lp,
        #   漏了独储变换/价格列覆盖/禁充禁放/并网上限/弃电价差下限等, 独储底稿实际是风储调度
        out['_dispatch'] = {
            'chg_curt_kw': chg_c, 'chg_nonc_kw': chg_n, 'discharge_kw': dis_a, 'soc_kwh': soc_a,
            'chg_price': sell_pv, 'dis_price': sell_ess,          # LP 实际用的充/放电价(收益同口径)
            'aux_load_kw': _aux_D, 'aux_buy_price': _aux_bp,      # 未启用厂用电时为 None
            'aux_curt_kw': al_c, 'aux_pv_kw': al_p, 'aux_dis_kw': al_s, 'aux_grid_kw': al_g,
        }
    return out


# ══════════════════════════════════════════════════════════════════
# 风光储 · 厂用电模式 (2026-07)
#   物理: 白天弃电充储 → 夜里放电供厂用电(24h不停), 少从电网买厂用电.
#   与套利 LP(solve_month_lp) 完全独立, 不改其语义.
#   目标: MAX Σ[ (风光/储供厂用)·购电价 − (动用实发)·售电价 ]
#     · 弃电充储→供厂用: 零成本×购电价 = 净赚购电价 (弃电优先, 先吃满)
#     · 动用实发(直供/充储): 收益购电价 − 机会成本售电价 (购<售时不划算, LP自动少动)
#     · 电网兜底: 买价=供厂用价, 净0, 纯 slack (不入目标)
# ══════════════════════════════════════════════════════════════════
def solve_plant_aux_lp(load_kw, curt_kw, pv_kw, buy_price, sell_price,
                       cap_kwh, p_rated_kw,
                       DOD=0.90, CHG_EFF=0.92, DIS_EFF=0.92, dt_hours=1.0,
                       allow_pv_supplement=True, soc_init=None, time_limit=120):
    """风光储厂用电 LP (全时段一次求解, SOC 闭环). 返回逐时调度 dict.

    load_kw: 厂用电负荷(逐时 kW).  curt_kw: 弃电(kW).  pv_kw: 风光实发(kW).
    buy_price/sell_price: 购电价/售电价 (元/kWh, 逐时).
    allow_pv_supplement: True=弃电不够时允许动用实发(充储/直供); False=严格只弃电.
    soc_init: 起始 SOC (数值); None=自由起点闭环(期末=期初).
    """
    T  = len(load_kw)
    DT = float(dt_hours)
    D    = np.clip(np.asarray(load_kw,  dtype=float), 0, None)
    curt = np.clip(np.asarray(curt_kw,  dtype=float), 0, None)
    pv   = np.clip(np.asarray(pv_kw,    dtype=float), 0, None)
    bp   = np.asarray(buy_price,  dtype=float)
    sp   = np.asarray(sell_price, dtype=float)
    soc_min = (1 - DOD) / 2 * cap_kwh
    soc_max = (1 + DOD) / 2 * cap_kwh

    prob = pulp.LpProblem('plant_aux', pulp.LpMaximize)
    c_curt   = [pulp.LpVariable(f'ccu{t}', 0, float(curt[t])) for t in range(T)]   # 弃电充储
    curt_load= [pulp.LpVariable(f'cld{t}', 0, float(curt[t])) for t in range(T)]   # 弃电直供厂用(免损耗)
    # allow_pv_supplement=False → 严格只弃电: 实发既不充储也不直供厂用(厂用电只由弃电/储能/电网供)
    _pv_ub   = (lambda t: float(pv[t])) if allow_pv_supplement else (lambda t: 0.0)
    c_pv     = [pulp.LpVariable(f'cpv{t}', 0, _pv_ub(t)) for t in range(T)]        # 实发充储(补充)
    pv_load  = [pulp.LpVariable(f'pvl{t}', 0, _pv_ub(t)) for t in range(T)]        # 实发直供厂用(补充)
    dis_load = [pulp.LpVariable(f'dsl{t}', 0, float(p_rated_kw)) for t in range(T)]# 储放供厂用
    grid     = [pulp.LpVariable(f'grd{t}', 0, None) for t in range(T)]             # 电网购电供厂用
    socv     = [pulp.LpVariable(f'soc{t}', soc_min, soc_max) for t in range(T)]
    soc_start = pulp.LpVariable('soc_start', soc_min, soc_max) if soc_init is None else float(soc_init)

    # 目标: 弃电直供/储放供厂用 收购电价; 动用实发扣售电价机会成本; 电网兜底净0(不入目标)
    prob += pulp.lpSum([(curt_load[t] + pv_load[t] + dis_load[t]) * float(bp[t]) * DT
                        - (pv_load[t] + c_pv[t]) * float(sp[t]) * DT for t in range(T)])
    for t in range(T):
        prob += curt_load[t] + pv_load[t] + dis_load[t] + grid[t] == float(D[t])  # 厂用电平衡
        prob += c_curt[t] + curt_load[t] <= float(curt[t])             # 弃电用途: 充储+直供 ≤ 弃电
        prob += pv_load[t] + c_pv[t] <= float(pv[t])                   # 实发用途: 直供+充储 ≤ 实发
        prob += c_curt[t] + c_pv[t] <= float(p_rated_kw)               # 充电功率上限
        prev = soc_start if t == 0 else socv[t - 1]
        prob += socv[t] == prev + (c_curt[t] + c_pv[t]) * CHG_EFF * DT - dis_load[t] / DIS_EFF * DT
    if soc_init is None:
        prob += socv[T - 1] == soc_start                               # 闭环: 期末=期初

    prob.solve(_get_solver(time_limit=time_limit))
    _v = lambda x: float(x.value() or 0.0)
    return {
        'status':    pulp.LpStatus[prob.status],
        'c_curt':    np.array([_v(x) for x in c_curt]),
        'curt_load': np.array([_v(x) for x in curt_load]),
        'c_pv':      np.array([_v(x) for x in c_pv]),
        'pv_load':   np.array([_v(x) for x in pv_load]),
        'dis_load':  np.array([_v(x) for x in dis_load]),
        'grid':      np.array([_v(x) for x in grid]),
        'soc':       np.array([_v(x) for x in socv]),
    }


def run_plant_aux(df_data, cap_kwh, p_rated,
                  DOD=0.90, CHG_EFF=0.92, DIS_EFF=0.92,
                  allow_pv_supplement=True, aux_ratio=None,
                  buy_col='购电价(元/kWh)', sell_col='售电价(元/kWh)',
                  load_col='负荷(kW)', dt_hours=None):
    """风光储厂用电模式: 弃电优先充储供厂用, 算避免购电降本. 返回汇总指标 dict.

    厂用电负荷 D: ① 有 load_col(负荷)列 → 逐时用之;
                  ② 否则用 aux_ratio × 逐时总发电(实发+弃电) 展平成 24h 恒定负荷.
    """
    DT = float(dt_hours) if dt_hours else float(getattr(df_data, 'attrs', {}).get('dt_hours', 1.0))
    pv   = df_data['风光实发功率(kW)'].clip(lower=0).values.astype(float)
    curt = df_data['弃电量(kW)'].clip(lower=0).values.astype(float)
    theo = pv + curt
    bp   = df_data[buy_col].values.astype(float)
    sp   = df_data[sell_col].values.astype(float)
    T    = len(pv)

    if load_col in df_data.columns and df_data[load_col].notna().any():
        D = df_data[load_col].clip(lower=0).fillna(0).values.astype(float)
        load_source = f'{load_col}列(逐时)'
    elif aux_ratio and float(aux_ratio) > 0:
        aux_total = float(aux_ratio) * theo.sum() * DT          # 年厂用电量(kWh) = 率 × 总发电
        D = np.full(T, aux_total / (T * DT))                    # 展平成 24h 恒定负荷
        load_source = f'厂用电率{float(aux_ratio)*100:.2f}%×总发电(展平24h)'
    else:
        return {'status': 'NoLoad', 'error': '无 负荷(kW) 列且未给 aux_ratio, 无法确定厂用电负荷'}

    r = solve_plant_aux_lp(D, curt, pv, bp, sp, cap_kwh, p_rated,
                           DOD=DOD, CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
                           dt_hours=DT, allow_pv_supplement=allow_pv_supplement)
    if r['status'] != 'Optimal':
        return {'status': r['status']}

    days  = float(df_data['datetime'].dt.normalize().nunique()) if 'datetime' in df_data else (T * DT / 24.0)
    scale = 365.0 / days if days > 0 else 1.0
    load_kwh    = (D * DT).sum()
    curtload_kwh= (r['curt_load'] * DT).sum()         # 弃电直供厂用(免损耗)
    dis_kwh     = (r['dis_load']  * DT).sum()          # 储能供厂用
    pvload_kwh  = (r['pv_load']   * DT).sum()          # 实发直供厂用
    grid_kwh    = (r['grid']      * DT).sum()          # 电网购电供厂用
    ccurt_kwh   = (r['c_curt']    * DT).sum()          # 弃电充储
    cpv_kwh     = (r['c_pv']      * DT).sum()          # 实发充储
    self_kwh    = load_kwh - grid_kwh                  # 自供量 = 避免买网量
    avoided_yuan = ((D - r['grid']) * bp * DT).sum()   # 避免购电(元) = 自供量×购电价
    oppcost_yuan = ((r['pv_load'] + r['c_pv']) * sp * DT).sum()   # 动用实发机会成本(元)
    net_yuan     = avoided_yuan - oppcost_yuan         # 净降本 = LP 目标值
    total_curt_kwh = (curt * DT).sum()
    curt_used_kwh  = ccurt_kwh + curtload_kwh          # 弃电总利用 = 充储 + 直供

    return {
        'status': 'Optimal',
        '厂用电负荷来源': load_source,
        '年厂用电量(kWh)':      round(load_kwh    * scale, 0),
        '弃电直供厂用(kWh)':    round(curtload_kwh* scale, 0),
        '储能供厂用(kWh)':      round(dis_kwh     * scale, 0),
        '实发直供厂用(kWh)':    round(pvload_kwh  * scale, 0),
        '电网购电供厂用(kWh)':  round(grid_kwh    * scale, 0),
        '厂用电自供率':          round(self_kwh / load_kwh, 4) if load_kwh > 0 else 0.0,
        '弃电充储(kWh)':        round(ccurt_kwh   * scale, 0),
        '实发充储(kWh)':        round(cpv_kwh     * scale, 0),
        '弃电利用率(直供+充储/总弃电)': round(curt_used_kwh / total_curt_kwh, 4) if total_curt_kwh > 0 else 0.0,
        '年循环':               round(dis_kwh / (cap_kwh * DOD * DIS_EFF) * scale, 1) if cap_kwh > 0 else 0.0,
        '避免购电(元/年)':      round(avoided_yuan * scale, 0),
        '动用实发机会成本(元/年)': round(oppcost_yuan * scale, 0),
        '净降本(元/年)':        round(net_yuan * scale, 0),
        '_hourly': r,
    }
