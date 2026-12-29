# -*- coding: utf-8 -*-
"""考核感知定容 · JSON 驱动入口 (供 API worker 调用)

用法:  python run_from_json.py <config.json> <out_dir> [mode]
       mode: sizing(默认, 定容扫描) / dispatch(指定容量出调度底稿)

设计: 不改动 config.py / run_sizing.py 等原模块 —— JSON 里的参数在 import 之后
      直接 setattr 到 config 模块上(原模块全部用 C.XXX 引用, 故运行时覆盖有效)。
      ⚠️ config 里有 3 个"派生量"(INJECT_CAP_KW / COST_PER_MWH / FEE_TRIGGER_MW)
      是 import 时算好的, 覆盖上游量后必须重算, 否则改了场站容量/造价不生效。

进度: 按主工程约定输出 [PROGRESS] {json} 行, worker 解析。
"""
from __future__ import annotations
import os
import sys
import json
import time
from pathlib import Path

_PKG = Path(__file__).resolve().parent
sys.path.insert(0, str(_PKG))              # kaohe 自身模块
sys.path.insert(0, str(_PKG.parent))       # 主工程 src/ → 复用 finance_py.py


def _emit(stage, **kw):
    try:
        print('[PROGRESS] ' + json.dumps({'stage': stage, **kw}, ensure_ascii=False), flush=True)
    except Exception:
        pass


# ── 允许 JSON 覆盖的 config 键 (白名单; 未列出的键忽略, 防止误改内部常量) ──
_ALLOWED = {
    # 场站
    'STATION_NAME', 'STATION_SITE', 'STATION_TYPE', 'STATION_CAP_KW', 'DATA_PERIOD',
    'INJECT_CAP_KW',
    # LP / 调度
    'THRESHOLD', 'CURT_THRESHOLD', 'DOD', 'DAILY_ONE_CYCLE', 'BLOCK_BY_CURT', 'ALLOW_CHG_NONC',
    'AUX_ONLY_WHEN_NO_GEN', 'AUX_FORCE_STORAGE',
    'EXEMPT_CURT', 'LP_MODE', 'LP_TIME_LIMIT',
    # 考核规则
    'MECH_PRICE', 'MECH_RATIO', 'REF_PRICE', 'CM',
    'PLAN_NET_RATIO', 'EXEMPT_DROP', 'EXEMPT_MARKED', 'EXEMPT_ZERO_PLAN',
    # 收益
    'CAPTURE_RATE', 'SHARE_RATIO', 'KAOHE_CAPTURE_RATE',
    # 造价
    'COST_PER_WH', 'FEE_WAN', 'FEE_TRIGGER_RATIO', 'FINANCE_MODE',
    # 扫描点位
    'DUR_MAIN', 'CAPS_MAIN', 'POWER_FIXED_MW', 'HOURS_FIXED', 'PLATEAU_PCT',
}
# LP_SOLVER 故意不在白名单: 求解器是口径不是性能选项(Stage1 退化, CBC/HiGHS 减免差 11%),
# 必须钉死 highs, 详见 README「已知局限 · Stage1 退化」。
# CC_IN_DEV 也不在白名单: 充弃电不计入并网点出力是物理口径修正, 不是可选项。
# BLOCK_DURING_CURT 也不在白名单: 储能售电价为 -1 的时段一律不放电, 不提供开关(2026-09-18 用户要求)。


_MERGE_STAT: dict = {}          # 最近一次增量合并统计, 写进 result.json 供前端告警


_OK_SPD = {96: 15, 288: 5}        # 每天槽数 → 粒度(分钟)


def assert_granularity(data, callback=print):
    """考核模拟必须 15min 或 5min 逐槽, 小时级数据要挡掉。

    坑(实测): 喂小时级数据不会报错, 而是静默出一份物理上不可能的表 ——
      · 计划曲线代理从"前瞻 30min"变成"前瞻 2h", 口径完全不同
      · 峨山小时数据实测 偏差 std = 191.71 MW, 而场站额定才 49.9 MW(偏差不可能超装机)
      · 逐槽合功率越界在小时聚合下被完全掩盖(细则考核本身就是按逐槽算的)
    结果看着像模像样, 用户无从判断是废的, 所以这里直接拒绝而不是告警。
    5min 是细则第二十九条计划曲线考核的计量周期, 有 5min 计划曲线明细时优先用 5min。
    """
    dt = float(data.get('dt_hours', 0) or 0)
    spd = int(data.get('slots_per_day', 0) or 0)
    if spd not in _OK_SPD or abs(dt - 24.0 / spd) > 1e-6:
        raise ValueError(
            f'考核模拟要求 15 分钟(每天 96 槽)或 5 分钟(每天 288 槽)逐槽数据, 当前数据为 '
            f'{("%.4g" % dt) if dt else "?"}h 粒度、每天 {spd} 槽。'
            f'偏差考核按逐槽计量, 小时级数据会让计划曲线代理口径失真、'
            f'并掩盖逐槽合功率越界, 算出的结果不可用。'
            f'请改用 15min 标准数据(「时」列为槽序号 0~95)或 5min 标准数据(「时」列为槽序号 0~287)。')
    callback(f'  [校验] 粒度 {_OK_SPD[spd]}min ✓ (每天 {spd} 槽)')


assert_15min = assert_granularity      # 旧名兼容


def assert_capacity(data, cap_kw, callback=print):
    """核准容量不能远小于数据里的实发峰值。
    坑(线上 09-18): 界面单位是 kW, 用户按 MW 填了 100 → 装机 0.1 MW, 合功率上限 100 kW,
      储能几乎放不了电, 结果照常出表(年循环 2~20、容量越大套利越少), 用户无从察觉。"""
    import numpy as _np
    peak = float(_np.nanmax(data['actual'])) if len(data['actual']) else 0.0
    if peak > 0 and float(cap_kw) < 0.5 * peak:
        raise ValueError(
            f'场站核准容量 {float(cap_kw)/1000:,.3f} MW 远小于数据里的实发峰值 {peak/1000:,.1f} MW, 无法计算。'
            f'请检查单位: 核准容量按 MW 填(100MW 风电场填 100); 经 API 直接传 STATION_CAP_KW 时单位是 kW(填 100000)。')
    callback(f'  [校验] 核准容量 {float(cap_kw)/1000:,.1f} MW / 实发峰值 {peak/1000:,.1f} MW ✓')


_INPUT_CHECK: dict = {}         # 最近一次输入校核 (src/input_check.py), 写进 kaohe_result.json


def run_input_check(data, callback=print):
    """输入校核 (只读诊断): 弃电口径 / 禁放标记 / 容量参数 / 电价单位 等, 结果打日志 + [PROGRESS] input_check。
    校核自身出错不影响测算。返回 check_standard_data 的结果 dict (失败返回 None)"""
    try:
        import input_check as _IC
        import config as C
        res = _IC.check_standard_data(
            data['df'], station_cap_kw=float(C.STATION_CAP_KW), station_type=getattr(C, 'STATION_TYPE', None),
            task='kaohe')
        for ln in _IC.format_report(res).splitlines():
            callback(ln)
        _emit('input_check', n_error=res['n_error'], n_warning=res['n_warning'],
              items=[{'level': d['level'], 'code': d['code'], 'title': d['title']} for d in res['findings']])
        return res
    except Exception as e:
        callback(f'  [输入校核] 跳过 (校核出错, 不影响测算): {e!r}')
        return None


def merge_incremental(main_path, incr_path, out_dir, callback=print) -> str:
    """把【考核增量数据】并进主标准数据, 返回合并后 xlsx 路径。

    为什么要合并: 考核模拟是常规定容的可选加挂功能, 用户已有的标准数据里没有考核
    专用的两列, 只需另传一份增量表(日期/时/发电计划曲线/节点电价), 而不是重传整套数据。

    合并键 = (日期, 时)。增量列缺失时按主数据兜底:
      发电计划曲线(kW) 缺 → data_adapter 会退回 t-2 超短期代理
      节点电价(元/kWh) 缺 → 退回 售电价 (但会告警: 用结算价判 γ 会把基线考核抬高约35%)
    """
    import numpy as np
    import pandas as pd
    from stdio import DataError, check_blank_cells, _excel_rows
    NEED = ['发电计划曲线(kW)', '节点电价(元/kWh)']
    # 可选: 免考标记(1=免考); 场站厂用电两列(关口表内, 填了就一起算自用降本)
    OPTIONAL = ['免考标记', '负荷(kW)', '购电价(元/kWh)']

    def _read_std(p):
        try:
            return pd.read_excel(p, sheet_name='标准数据')
        except Exception:
            return pd.read_excel(p, sheet_name=0)

    main = _read_std(main_path)
    main.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in main.columns]
    if not incr_path:
        return str(main_path)

    incr = _read_std(incr_path)
    incr.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in incr.columns]
    for k in ('日期', '时'):
        if k not in main.columns or k not in incr.columns:
            raise DataError(f'合并失败: 主数据与增量数据都必须含「{k}」列用于对齐')
    have = [c for c in NEED if c in incr.columns]
    if not have:
        raise DataError(f'增量数据里没有任何考核专用列, 需要至少一列: {NEED}')
    have += [c for c in OPTIONAL if c in incr.columns]

    def _trim_no_ts(_df, _label):
        # 同 core_lp.load_standard_data: 只裁末尾缺「日期/时」的模板残留行, 中间断档报行号(静默删会错位)
        import numpy as _np
        _bad = (pd.to_datetime(_df['日期'], errors='coerce').isna()
                | pd.to_numeric(_df['时'], errors='coerce').isna()).to_numpy()
        if not _bad.any():
            return _df
        _ok = _np.flatnonzero(~_bad)
        if len(_ok) == 0:
            raise DataError(f'{_label}里没有任何带「日期」和「时」的有效行')
        _last = int(_ok[-1])
        _mid = _np.flatnonzero(_bad[:_last + 1])
        if len(_mid):
            _rows = '、'.join(str(int(i) + 2) for i in _mid[:5])
            raise DataError(f'{_label}中间有 {len(_mid)} 行缺「日期」或「时」(Excel 第 {_rows} 行'
                            f'{" 等" if len(_mid) > 5 else ""}), 其后还有正常数据 —— 请补齐或删掉这些行再上传')
        callback(f'  [合并] {_label}已裁掉末尾 {len(_df) - (_last + 1)} 行无「日期/时」的模板残留行')
        return _df.iloc[:_last + 1].copy()

    main = _trim_no_ts(main, '主数据')
    incr = _trim_no_ts(incr, '增量数据')
    # 要用到的增量列不许留空(同 core_lp 读表口径: 报 列名 + Excel 行号 + 个数, 不替用户填)。
    #   原来照单全收, 合并后到 data_adapter: 计划曲线空 = 计划 0(整槽实发都算偏差考核), 节点电价前值填充, 静默算错。
    #   免考标记留空 = 不免考(数据说明口径), 不查; 负荷/购电价 只在增量里真填了厂用电时才查(留空或全 0 = 不算)。
    _full = [c for c in have if c in NEED]
    if '负荷(kW)' in have and float(pd.to_numeric(incr['负荷(kW)'], errors='coerce')
                                    .fillna(0).clip(lower=0).sum()) > 1e-9:
        _full += [c for c in ('负荷(kW)', '购电价(元/kWh)') if c in have]
    check_blank_cells(incr, _full, label='增量数据')
    main['日期'] = pd.to_datetime(main['日期']).dt.normalize()
    incr['日期'] = pd.to_datetime(incr['日期']).dt.normalize()
    main['时'] = pd.to_numeric(main['时']).astype(int)
    incr['时'] = pd.to_numeric(incr['时']).astype(int)
    # 增量里同一 (日期, 时) 出现多次: 左连接会把主数据那一槽复制成多行, 整条时序往后错位
    _dupkey = incr.duplicated(['日期', '时']).to_numpy()
    if _dupkey.any():
        raise DataError(f'增量数据有 {int(_dupkey.sum())} 行「日期+时」与前面的行重复({_excel_rows(np.flatnonzero(_dupkey))}), '
                        f'合并会把主数据对应时段复制成多行、时序错位 —— 「时」应为槽序号'
                        f'(15min 数据 0~95、5min 数据 0~287), 请去重后再上传')

    # 增量列若主表已有, 以增量为准(用户显式上传即覆盖)
    drop = [c for c in have if c in main.columns]
    if drop:
        main = main.drop(columns=drop)
        callback(f'  [合并] 主数据已有 {drop}, 以增量数据为准覆盖')
    # 主数据已有同名列(如自己填了负荷/购电价)时, 先丢掉主数据那列, 以增量为准, 免得 merge 出 _x/_y
    _dup = [c for c in have if c in main.columns]
    if _dup:
        callback(f'  [合并] 增量数据覆盖主数据同名列: {_dup}')
        main = main.drop(columns=_dup)
    merged = main.merge(incr[['日期', '时'] + have], on=['日期', '时'], how='left', indicator=True)
    _nomatch = (merged.pop('_merge') == 'left_only').to_numpy()     # 主数据有、增量没有的时段

    miss = {c: int(merged[c].isna().sum()) for c in have}
    worst = max(miss.values()) if miss else 0
    for c, n in miss.items():
        if n and c not in _full:          # 要用的列缺了下面直接报错, 这里只提示可缺的列
            callback(f'  [合并] 警告: 「{c}」有 {n}/{len(merged)} 行未匹配到增量值(将按缺失处理)')
    callback(f'  [合并] 已并入 {have}; 共 {len(merged)} 行')
    # 未匹配率上抛到 progress, 让前端显式告警。2026-10-27 起要用的列(计划曲线/节点电价, 启用时的厂用电)
    #   缺时段直接报错(见下), 这里剩下的只有可缺的列(免考标记等); 原来部分匹配会静默算下去 ——
    #   注释与 API 文档说"未匹配退回 t-2 代理", 实际是 data_adapter 把计划当 0、节点价前值填充。
    _MERGE_STAT.clear()
    _MERGE_STAT.update({'rows': int(len(merged)), 'columns': have,
                        'unmatched': miss,
                        'unmatched_ratio': round(worst / max(len(merged), 1), 4)})
    _emit('merge_stat', **_MERGE_STAT)
    if len(merged) and _nomatch.all():
        raise DataError(
            f'增量数据与主数据完全对不上: {have} 全部 {len(merged)} 行未匹配。'
            f'请检查两边的「日期」与「时」是否一一对应('
            f'时应为槽序号: 15min 数据 0~95、5min 数据 0~287, 且两份数据覆盖同一时间范围)。')
    # 部分时段没对上: 这些槽拿不到计划曲线/节点电价, 原来到 data_adapter 计划当 0、电价前值填充 —— 同样报错。
    #   合并保持主数据行序(主数据只裁过末尾), 行位置 = 主数据 Excel 行
    if _full and _nomatch.any():
        _r0 = merged.loc[_nomatch].iloc[0]
        raise DataError(
            f'增量数据没覆盖主数据的 {int(_nomatch.sum())} 个时段(主数据 {_excel_rows(np.flatnonzero(_nomatch))}, '
            f'最早一个是 {_r0["日期"]:%Y-%m-%d} 时 {int(_r0["时"])}), 这些时段拿不到 '
            f'{"、".join(f"「{c}」" for c in _full)} —— 模型不会替你填 0 或拿代理曲线凑, '
            f'请把增量数据补齐到覆盖主数据的整个区间, 或把主数据裁到增量覆盖的区间')

    out = Path(out_dir) / '_merged_input.xlsx'
    out.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(out, engine='openpyxl') as xw:
        merged.to_excel(xw, sheet_name='标准数据', index=False)
    return str(out)


def apply_overrides(C, cfg: dict, callback=print) -> list:
    """把 JSON 参数覆盖到 config 模块, 返回实际生效的改动说明列表"""
    changed = []
    for k, v in (cfg.get('params') or {}).items():
        if k not in _ALLOWED:
            callback(f'  [忽略] 不可覆盖的参数: {k}')
            continue
        if v is None:
            continue
        old = getattr(C, k, None)
        setattr(C, k, v)
        if old != v:
            changed.append(f'{k}: {old} → {v}')
    # ── 口径参数合法性 ──
    import kaohe_lp as _KL
    if C.LP_MODE not in _KL.MODES:
        raise ValueError(f'LP_MODE 只支持 {_KL.MODES}, 收到 {C.LP_MODE!r}')
    if not (0.0 < float(C.PLAN_NET_RATIO) <= 1.0):
        raise ValueError(f'PLAN_NET_RATIO(计划曲线考核结算系数) 应在 (0, 1] 之间, 收到 {C.PLAN_NET_RATIO}')
    if C.KAOHE_CAPTURE_RATE is not None and not (0.0 <= float(C.KAOHE_CAPTURE_RATE) <= 1.0):
        raise ValueError(f'KAOHE_CAPTURE_RATE(减免捕获率) 应在 [0, 1] 之间, 收到 {C.KAOHE_CAPTURE_RATE}')
    # ── 平台任务不沿用 config 里的样例场站信息: 用户没填就用任务名 / 留空 (否则交付表写着样例场站的名称和地点) ──
    _pp = cfg.get('params') or {}
    if not _pp.get('STATION_NAME'):
        C.STATION_NAME = str(cfg.get('project_name') or '配建储能场站')
    if not _pp.get('STATION_SITE'):
        C.STATION_SITE = ''
    if not _pp.get('DATA_PERIOD'):
        C.DATA_PERIOD = ''                             # 读完数据后按数据实际起止日期填
    # ── 派生量重算 (顺序: 依赖 STATION_CAP_KW / COST_PER_WH / FEE_TRIGGER_RATIO) ──
    if (cfg.get('params') or {}).get('INJECT_CAP_KW') is None:
        C.INJECT_CAP_KW = C.STATION_CAP_KW          # 未显式给则跟随核准容量
    C.COST_PER_MWH = C.COST_PER_WH * 100.0
    C.FEE_TRIGGER_MW = C.STATION_CAP_KW * C.FEE_TRIGGER_RATIO / 1000.0
    changed.append(f'(派生) INJECT_CAP_KW={C.INJECT_CAP_KW} '
                   f'COST_PER_MWH={C.COST_PER_MWH} FEE_TRIGGER_MW={C.FEE_TRIGGER_MW:.3f}')
    return changed


def run_sizing_job(cfg, out_dir, callback=print):
    import numpy as np
    import pandas as pd
    import config as C
    import data_adapter as DA
    import run_sizing as RS
    from solver import active_name

    changed = apply_overrides(C, cfg, callback)
    for c in changed:
        callback('  [参数] ' + c)

    slv = active_name()
    if slv != C.LP_SOLVER:
        callback(f'  ⚠️ 实际求解器 {slv} 与钉死口径 {C.LP_SOLVER} 不符, 减免口径会变(约±11%)')
    callback(f'  求解器: {slv}')
    callback(f'  口径: 调度 {C.LP_MODE} | 计划曲线考核结算系数 {C.PLAN_NET_RATIO} | 减免捕获率 {C.kaohe_capture()} | '
             f'资源骤降免考代理 {"开" if C.exempt_drop() else "关"} | 充弃电{"计入" if C.CC_IN_DEV else "不计入"}并网点出力 | '
             f'禁放: {"-1 标记" if C.BLOCK_DURING_CURT else "无"}{" + 弃电量>0" if C.BLOCK_BY_CURT else ""}')

    data_path = cfg.get('data_path') or C.DEFAULT_DATA
    if cfg.get('incr_path'):
        data_path = merge_incremental(data_path, cfg['incr_path'], out_dir, callback)
    _emit('data_loading', file=os.path.basename(str(data_path)))
    data = DA.load(data_path, station_cap_kw=C.STATION_CAP_KW, verbose=True)
    assert_15min(data, callback)
    assert_capacity(data, C.STATION_CAP_KW, callback)
    _INPUT_CHECK.clear()
    _INPUT_CHECK.update(run_input_check(data, callback) or {})
    if not C.DATA_PERIOD:
        C.DATA_PERIOD = f"{data['ts'].min():%Y-%m-%d} ~ {data['ts'].max():%Y-%m-%d}"
    n_win = len(data['windows'])
    yr = 365.0 / max(n_win, 1)
    _emit('data_loaded', windows=n_win, slots=int(len(data.get('df', []))),
          dt_hours=float(data.get('dt_hours', 0) or 0), plan_source=str(data.get('plan_source', '')))

    pts_a = [(e / C.DUR_MAIN, e) for e in C.CAPS_MAIN]
    pts_b = [(C.POWER_FIXED_MW, C.POWER_FIXED_MW * h) for h in C.HOURS_FIXED]
    # 厂用电模式每窗口多四路变量, 0/1 互斥 MILP 明显变慢(山东 100MW 15min 实测 ~47s/点, 不带厂用电 ~1.5s/点),
    #   22 点就逼近 worker 默认 20 分钟超时。按点数 × 每窗口槽数估一个上限报给 worker 放宽看门狗
    #   (同 run_dual_scenario 的 slow_mode; worker 封顶 2h)。每点按 150s/96 槽留 3 倍余量。
    _ld = data.get('aux_load')
    if _ld is not None and float(np.asarray(_ld, dtype=float).sum()) > 1e-9:
        _spw = max((len(w) for w in data['windows']), default=96)
        _emit('slow_mode', reason=f'场站厂用电 → MILP 充放互斥 ({len(pts_a) + len(pts_b)} 点)',
              timeout_hint_s=int(600 + (len(pts_a) + len(pts_b)) * 150 * max(_spw, 96) / 96))
    _emit('scan_start', total=len(pts_a) + len(pts_b))

    callback(f'[A/C] {C.DUR_MAIN} 小时系统 · 容量扫描 ({len(pts_a)} 点)')
    raw_a = RS.scan(data, yr, pts_a, 'A/C', keep=not cfg.get('skip_log'))
    _emit('scan_progress', done=len(pts_a), total=len(pts_a) + len(pts_b))

    callback(f'[B] P={C.POWER_FIXED_MW}MW · 各时长扫描 ({len(pts_b)} 点)')
    raw_b = RS.scan(data, yr, pts_b, 'B')
    _emit('scan_progress', done=len(pts_a) + len(pts_b), total=len(pts_a) + len(pts_b))

    A = RS.mark_plateau(pd.DataFrame([RS.row_of(b, C.fee_for(b['P'])) for b in raw_a]))
    B = RS.mark_plateau(pd.DataFrame([RS.row_of(b, C.fee_for(b['P'])) for b in raw_b]))
    Cc = RS.mark_plateau(pd.DataFrame([RS.row_of(b, 0.0) for b in raw_a]))

    fee_txt = '储能功率超过场站额定 %.0f%%(%.3fMW)' % (C.FEE_TRIGGER_RATIO * 100, C.FEE_TRIGGER_MW)
    blocks = [
        ('A  %.0f 小时系统 · 合规成本按%s 计列' % (C.DUR_MAIN, fee_txt), A),
        ('B  储能功率 %.0fMW · 各时长 · 功率%s%.3fMW, %s合规成本'
         % (C.POWER_FIXED_MW,
            '均超 ' if C.POWER_FIXED_MW > C.FEE_TRIGGER_MW else '未超 ',
            C.FEE_TRIGGER_MW,
            '计列' if C.POWER_FIXED_MW > C.FEE_TRIGGER_MW else '不计'), B),
        ('C  %.0f 小时系统 · 不计合规成本(对照 A, 隔离合规成本影响)' % C.DUR_MAIN, Cc),
    ]

    best = A.loc[A[RS.NPVC].idxmax()]
    callback('[最优点] %.2f MWh / %.2f MW (%.1fh) | 总造价 %.0f万 | NPV %.1f万 | IRR %.2f%%'
             % (best['E(MWh)'], best['P(MW)'], best['时长(h)'],
                best['总造价(万元)'], best[RS.NPVC], best['全投资IRR(%)']))

    if cfg.get('skip_log'):
        log = pd.DataFrame({'说明': ['已跳过最优点日度明细']})
    else:
        _emit('daily_log')
        # 直接用扫描时这一点的解(未取整的 P/E), 不再重解一遍全年(厂用电 MILP 时要几分钟)
        _b = raw_a[best.name]
        log = RS.daily_log(data, float(_b['P']), float(_b['E']), r=_b.get('_r'))

    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    xlsx = out / '配储定容表.xlsx'
    RS.write_excel(str(xlsx), RS.boundary(A['原本考核量(万元)'].iloc[0], data), blocks, log)

    summary = {
        '最优容量(MWh)': round(float(best['E(MWh)']), 2),
        '最优功率(MW)': round(float(best['P(MW)']), 2),
        '时长(h)': round(float(best['时长(h)']), 2),
        '总造价(万元)': round(float(best['总造价(万元)']), 1),
        '全投资NPV(万元)': round(float(best[RS.NPVC]), 1),
        '全投资IRR(%)': round(float(best['全投资IRR(%)']), 2),
        '全投资回收期(年)': round(float(best['全投资回收期(年)']), 2),
        '求解器': slv, '窗口数': n_win,
        '调度口径': C.LP_MODE, '计划曲线考核结算系数': float(C.PLAN_NET_RATIO),
        '减免捕获率': C.kaohe_capture(), '资源骤降免考代理': C.exempt_drop(),
        '系统免考标记列': data.get('exempt_marked_col') or '',
        '时间粒度(min)': int(round(float(data['dt_hours']) * 60)),
        '计划曲线来源': str(data.get('plan_source', '')),
    }
    (out / 'kaohe_result.json').write_text(
        json.dumps({'summary': summary, 'merge_stat': dict(_MERGE_STAT),
                    'input_check': dict(_INPUT_CHECK) or None,
                    'A表': A.to_dict('records'), 'B表': B.to_dict('records'),
                    'C表': Cc.to_dict('records')},
                   ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    files = [p.name for p in out.iterdir() if p.is_file() and p.suffix in {'.xlsx', '.json', '.csv'}]
    _emit('done', result_json='kaohe_result.json', files=files, **summary)
    return summary


def run_dispatch_job(cfg, out_dir, callback=print):
    import config as C
    import data_adapter as DA
    import run_dispatch as RD

    changed = apply_overrides(C, cfg, callback)
    for c in changed:
        callback('  [参数] ' + c)

    e = float(cfg.get('e_mwh') or 0)
    p = float(cfg.get('p_mw') or 0)
    if e <= 0 or p <= 0:
        raise ValueError('dispatch 模式需要 e_mwh 与 p_mw (储能容量 MWh / 功率 MW)')

    data_path = cfg.get('data_path') or C.DEFAULT_DATA
    if cfg.get('incr_path'):
        data_path = merge_incremental(data_path, cfg['incr_path'], out_dir, callback)
    _emit('data_loading', file=os.path.basename(str(data_path)))
    data = DA.load(data_path, station_cap_kw=C.STATION_CAP_KW, verbose=True)
    assert_15min(data, callback)
    assert_capacity(data, C.STATION_CAP_KW, callback)
    _emit('data_loaded', windows=len(data['windows']))

    out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
    xlsx = out / '调度底稿.xlsx'
    _emit('dispatch', e_mwh=e, p_mw=p)
    # 复用原入口的 main(): 用 argv 传参, 避免复制其自检逻辑(逐槽越界/限电放电检查)
    argv_bak = sys.argv
    try:
        sys.argv = ['run_dispatch.py', '--data', str(data_path), '--out', str(xlsx),
                    '--e', str(e), '--p', str(p)]
        if cfg.get('no_slot'):
            sys.argv.append('--no-slot')
        RD.main()
    finally:
        sys.argv = argv_bak
    files = [q.name for q in out.iterdir() if q.is_file()]
    _emit('done', result_json=None, files=files, e_mwh=e, p_mw=p)
    return {'e_mwh': e, 'p_mw': p, 'files': files}


def main():
    if len(sys.argv) < 3:
        print(__doc__); sys.exit(2)
    cfg_path, out_dir = sys.argv[1], sys.argv[2]
    mode = sys.argv[3] if len(sys.argv) > 3 else 'sizing'
    cfg = json.loads(Path(cfg_path).read_text(encoding='utf-8'))
    t0 = time.time()
    _emit('boot', mode=mode, project=cfg.get('project_name') or '考核定容')
    try:
        if mode == 'dispatch':
            run_dispatch_job(cfg, out_dir)
        else:
            run_sizing_job(cfg, out_dir)
    except Exception as e:
        from stdio import DataError
        if isinstance(e, DataError):
            # 用户数据问题(空单元格/缺时段等): 只报中文说明, 不打 traceback(同 run_dual_scenario)
            print(f'\n✗ 数据有误, 已停止计算:\n{e}', flush=True)
            _emit('error', error=str(e))
            sys.exit(1)
        import traceback
        traceback.print_exc()
        _emit('error', error=f'{type(e).__name__}: {e}')
        sys.exit(1)
    print('用时 %.0f s' % (time.time() - t0))


if __name__ == '__main__':
    main()
