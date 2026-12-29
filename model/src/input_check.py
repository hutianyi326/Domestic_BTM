# -*- coding: utf-8 -*-
"""标准输入校核 —— 用户常犯的错误在【输入 / 测算时】就查出来 (2026-11-06)

来源: luoyushun 2026-10-27 ~ 11-06 提交的 19 份标准输入 (山东 100MW 风电 v1~v13、山西光伏 v1~v3 / 尧都 v1、v12)
      与高唐三自交付包「数据清洗说明」第四、五节逐项对出来的问题。这里只做【只读诊断】, 不改数据:
      - error   : 几乎肯定是填错 (单位、容量参数、重复时间戳), 预检时禁止提交; 作业里照常算, 但报告置顶告警
      - warning : 口径很可能有问题, 提交前要人确认 (弃电口径、禁放标记、坏月份 ...)
      - info    : 提示性说明 (负出力被裁 0、数据不足一年会年化 ...)

弃电口径 (本模块重点, 用户 11-06「在我们看来弃电口径有问题」):
  平台的「弃电量」= 电网限电 (AGC 指令压出力) 损失的功率, 储能充这部分免费 (chg_c)。它不是:
    · 理论 − 实际 (含计量差、机组受阻、覆冰停机; 高唐 2025 年无限电时也有 5~10%)
    · 理论 − 可用 (机组自身受阻; luoyushun v11/v13 用 0.8 × (理论 − 可用), 全年 1.3%、48% 是 < 2MW 的毛刺)
  真实限电是【一段段】的: 集中在少数月份 / 时段, 单段几 MW ~ 几十 MW, 限电时实发仍贴着 AGC 指令。
  所以下列特征都提示口径不对: 弃电时段占发电时段大半、每个月都有且比例差不多、毛刺占比高、
  出力为 0 时记大额弃电 (停机 / 坏数据)、实发 + 弃电超装机。

用法:
    from input_check import check_standard_data, as_scenario_warnings, format_report
    res = check_standard_data(df, station_cap_kw=100_000, station_type='风电')   # df = load_standard_data 的返回
    print(format_report(res))
"""
from __future__ import annotations

import numpy as np
import pandas as pd

ACT = '风光实发功率(kW)'
CURT = '弃电量(kW)'
THEO = '风光理论功率(kW)'
SELL = '售电价(元/kWh)'
ESS = '储能售电价(元/kWh)'
LOAD = '负荷(kW)'

_LEVEL_ORDER = {'error': 0, 'warning': 1, 'info': 2}

# 阈值 (按 luoyushun 各版本与高唐清洗结果标定, 见文末 _CALIB)
CURT_EVERYWHERE = 0.60      # 发电时段 (实发 > 5% 装机) 里有弃电的比例 > 60%
EVERYWHERE_MAX_RATE = 0.15  # ... 且全年弃电率 < 15% 才算口径问题 (新疆木垒 26% / 和田 35% 是真重限电, 全天都限)
BURR_SHARE = 0.25           # 单段弃电 < max(2% 装机, 1MW) 的电量占弃电 > 25%
UNIFORM_CV = 0.50           # 月弃电率变异系数 < 0.5 且每月都有 → 像按比例折算的受阻, 不像限电
UNIFORM_MAX_RATE = 0.05     # ... 且月弃电率中位数 < 5%
ZERO_OUT_SHARE = 0.20       # 实发 ≈ 0 时的大额弃电 (> 10% 装机) 占弃电 > 20%
OVER_CAP_SLOTS = 0.01       # 实发 + 弃电 > 1.03 × 装机 的时段占弃电时段 > 1%
BLOCK_MISMATCH = 0.30       # 禁放标记与弃电时段错开 > 30%


def _f(level, code, title, detail, hint='', **extra):
    d = {'level': level, 'code': code, 'title': title, 'detail': detail, 'hint': hint}
    d.update(extra)
    return d


def _mw(kw):
    return f'{kw / 1000:,.1f}MW'


def _infer_type(act, hour, cap):
    """夜间 (0~4 点) 平均出力 < 0.5% 装机 → 光伏"""
    night = act[(hour < 4)]
    if len(night) == 0:
        return None
    return '光伏' if float(night.clip(lower=0).mean()) < 0.005 * cap else '风电'


def check_standard_data(df, station_cap_kw=None, station_type=None, storage_p_kw=None,
                        task='storage', label='标准数据'):
    """对 load_standard_data 读出的 df 做只读校核.

    station_cap_kw : 用户填的场站额定 / 核准容量 (kW); None = 从数据推断 (不做参数类校核)
    station_type   : '风电' / '光伏' / None (从数据推断)
    storage_p_kw   : 储能功率 (kW), 可选
    task           : 'storage' 风储一体 / 'standalone' 独储 / 'kaohe' 考核定容 (独储不查弃电口径)
    返回 dict(ok, n_error, n_warning, findings=[...], stats={...})
    """
    out = []
    dt = float(df.attrs.get('dt_hours', 1.0) or 1.0)
    spd = int(df.attrs.get('slots_per_day', round(24 / dt)) or 24)
    act_raw = pd.to_numeric(df[ACT], errors='coerce').fillna(0.0) if ACT in df.columns else None
    if act_raw is None:
        return {'ok': False, 'n_error': 1, 'n_warning': 0, 'stats': {},
                'findings': [_f('error', 'no_output', '缺出力列', f'{label}里找不到「出力(kW)」/「风光实发功率(kW)」列')]}
    act = act_raw.clip(lower=0)
    curt = pd.to_numeric(df[CURT], errors='coerce').fillna(0.0) if CURT in df.columns else pd.Series(0.0, index=df.index)
    ts = pd.to_datetime(df['datetime']) if 'datetime' in df.columns else None
    hour = ts.dt.hour.to_numpy() if ts is not None else np.zeros(len(df))
    ym = ts.dt.to_period('M') if ts is not None else pd.Series('all', index=df.index)
    max_act = float(act.max()) if len(act) else 0.0

    cap_given = bool(station_cap_kw) and float(station_cap_kw) > 0
    cap = float(station_cap_kw) if cap_given else max_act
    days = float(ts.dt.normalize().nunique()) if ts is not None else len(df) * dt / 24

    # ═══ 一、时间轴 ═══
    if ts is not None and len(ts):
        dup = int(ts.duplicated().sum())
        if dup:
            out.append(_f('error', 'dup_timestamp', '时间戳重复',
                          f'{dup} 个时段的「日期 + 时」与前面重复, 时序会错位',
                          '15min 数据「时」应为槽序号 0~95; 检查是否把两段数据拼接时重叠了'))
        per_day = ts.dt.normalize().value_counts().sort_index()
        bad_days = per_day[per_day != spd]
        if len(bad_days):
            ex = '、'.join(f'{d.date()}({n} 槽)' for d, n in bad_days.head(4).items())
            out.append(_f('warning', 'partial_day', '有不完整的天',
                          f'{len(bad_days)} 天的时段数不是 {spd}: {ex}{" 等" if len(bad_days) > 4 else ""}',
                          '日循环 / 日 SOC 锚点按自然日算, 半天数据会让当天套利失真; 建议裁到整天'))
        full = pd.date_range(ts.min(), ts.max(), freq=pd.Timedelta(hours=dt))
        missing = len(full) - ts.nunique()
        if missing > spd:
            out.append(_f('warning', 'gap', '时间不连续',
                          f'{ts.min():%Y-%m-%d} ~ {ts.max():%Y-%m-%d} 之间缺 {missing} 个时段 (约 {missing / spd:.0f} 天)',
                          '缺的天不会补, 但年化按实有天数折算; 确认是否有月份漏贴'))
        if days < 360:
            out.append(_f('warning' if days < 300 else 'info', 'short_period', '数据不足一年',
                          f'只有 {days:.0f} 天 ({ts.min():%Y-%m-%d} ~ {ts.max():%Y-%m-%d}), 收益按 365/{days:.0f} 年化',
                          '季节性 (风电冬春大、光伏夏季长) 会被放大或抹掉; 定容结论以整年数据为准'))
        elif days > 370:
            out.append(_f('info', 'long_period', '数据超过一年', f'{days:.0f} 天, 年化按 365/{days:.0f} 折算'))

    # ═══ 二、出力与参数 ═══
    if cap_given:
        if max_act > 1.15 * cap:
            likely = '模板默认值 49.9MW 没改' if abs(cap - 49_900) < 1 else '容量填小了或出力单位不是 kW'
            out.append(_f('error', 'cap_too_small', '场站容量参数小于数据最大出力',
                          f'参数 {_mw(cap)}, 数据最大出力 {_mw(max_act)} —— {likely}',
                          '并网点合功率上限、允许偏差档位、合规成本触发点都按这个容量算, 填小了储能几乎放不了电'))
            cap, cap_given = max_act, False          # 参数明显错了, 后面按数据最大出力查, 免得连带误报
        elif max_act < cap / 500 and max_act > 0:
            out.append(_f('error', 'unit_mw', '出力单位像是 MW',
                          f'参数 {_mw(cap)}, 数据最大出力只有 {max_act:,.1f} (按 kW 读)',
                          '「出力(kW)」「弃电量(kW)」单位是 kW, MW 数据要 ×1000'))
        elif max_act < 0.4 * cap:
            out.append(_f('warning', 'cap_too_large', '数据最大出力远小于场站容量',
                          f'参数 {_mw(cap)}, 全年最大出力仅 {_mw(max_act)} ({max_act / cap:.0%})',
                          '确认容量参数 (交流侧 / 直流侧) 或出力是否只贴了部分机组'))
    elif 0 < max_act < 2000:
        out.append(_f('warning', 'unit_maybe_mw', '出力数值很小, 单位可能是 MW',
                      f'最大出力 {max_act:,.2f} (按 kW 读 = {max_act / 1000:.3f}MW)',
                      '「出力(kW)」单位是 kW; 若源数据是 MW 请 ×1000'))

    n_neg = int((act_raw < 0).sum())
    if n_neg:
        out.append(_f('info', 'neg_output', '出力有负值 (厂用电)',
                      f'{n_neg} 个时段出力 < 0 (最小 {act_raw.min():,.0f}kW), 模型按 0 处理',
                      '要计厂用电成本请把下网功率填到「负荷(kW)」并给购电价; 否则可忽略'))

    typ_data = _infer_type(act, hour, max(cap, 1.0)) if ts is not None else None
    typ = station_type or typ_data
    if station_type and typ_data and station_type != typ_data:
        out.append(_f('warning', 'type_mismatch', '场站类型与数据不符',
                      f'参数是「{station_type}」, 但数据夜间出力{"≈ 0, 像光伏" if typ_data == "光伏" else "明显不为 0, 像风电"}',
                      '核对是否选错了数据集或场站类型'))
    if typ == '光伏' and ts is not None and act.sum() > 0:
        hrs_mid = ts.dt.hour + ts.dt.minute / 60 + dt / 2
        centroid = float((hrs_mid * act).sum() / act.sum())
        if not 11.3 <= centroid <= 15.0:
            out.append(_f('warning', 'pv_time_shift', '光伏出力峰值时刻不对',
                          f'出力重心在 {centroid:.1f} 点 (北京时间正常约 12:30~14:30)',
                          '可能是 UTC 时间未换算、或「时」列错位; 时间错了电价与出力就对不上'))
        night = act[(hrs_mid < 4) | (hrs_mid > 22)]
        if len(night) and float(night.mean()) > 0.01 * max(cap, 1.0):
            out.append(_f('warning', 'pv_night_output', '光伏夜间有出力',
                          f'0~4 点 / 22 点后平均出力 {_mw(float(night.mean()))}', '检查时区或是否混入了风电数据'))

    if ts is not None and days >= 28:
        e_m = act.groupby(ym).sum() * dt
        d_m = ts.dt.normalize().groupby(ym).nunique()
        per = e_m / d_m
        c_m = curt.clip(lower=0).groupby(ym).sum() * dt
        rate_m = c_m / (e_m + c_m).where(lambda s: s > 0)
        rate_all = float(c_m.sum() / max(e_m.sum() + c_m.sum(), 1e-9))
        med = float(per.median())
        low = per[(per < 0.5 * med) & (d_m >= 20)]
        bad, weak = [], []
        for p in low.index:
            r = float(rate_m.get(p, 0) or 0)
            (bad if r > max(2 * rate_all, 0.15) else weak).append((p, per[p] / med, r))
        if bad:
            out.append(_f('warning', 'bad_month', '低出力月份弃电异常高 (疑似坏数据被记成弃电)',
                          '; '.join(f'{p}: 日均电量为中位月的 {k:.0%}, 弃电率 {r:.0%}' for p, k, r in bad),
                          '高唐 2026-04/05 SCADA 实发坏 (比账单少 28%/52%), 用理论−实际算弃电就会凭空多出大量弃电; '
                          '请用结算单 / 计划曲线文件的实际电量核对这些月份'))
        if weak:
            out.append(_f('info', 'low_month', '个别月份出力偏低',
                          '; '.join(f'{p}: 日均电量为中位月的 {k:.0%}' for p, k, _ in weak),
                          '小风季属正常; 若与结算单差得多, 可能是计量坏数据或停运'))
        stuck = 0
        if len(act) > 16:
            v = act.to_numpy()
            # 只看非限电、非满发的时段: 限电时实发贴着 AGC 指令、满发时贴着装机, 平直是正常的
            nz = (v > 0.01 * max(cap, 1.0)) & (v < 0.98 * max(max_act, 1.0)) & (curt.to_numpy() <= 0)
            same = np.r_[False, (np.abs(np.diff(v)) < 1e-6) & nz[1:] & nz[:-1]]
            run_id = np.cumsum(~same)
            runs = pd.Series(same).groupby(run_id).sum()
            min_len = int(round(4 / dt))
            stuck = int(runs[runs >= min_len - 1].sum())
        if stuck > 0.005 * len(act):
            out.append(_f('warning', 'stuck_output', '出力长时间不变 (死数)',
                          f'{stuck} 个时段出力与前一时段完全相同且持续 ≥ 4 小时',
                          '通信中断时 SCADA 常保持最后值; 核对原始数据'))
        if cap_given and days >= 28:
            hrs = float(act.sum() * dt / cap * 365 / days)
            lo, hi = (700, 2200) if typ == '光伏' else (1000, 4500)
            if not lo <= hrs <= hi:
                out.append(_f('warning', 'util_hours', '年利用小时数异常',
                              f'折年 {hrs:,.0f} h (按 {_mw(cap)}; {typ or "风电"}一般 {lo}~{hi} h)',
                              '容量参数、出力单位或数据期间可能不对'))

    if storage_p_kw and cap_given and storage_p_kw > cap:
        out.append(_f('warning', 'storage_gt_station', '储能功率大于场站容量',
                      f'储能 {_mw(storage_p_kw)} > 场站 {_mw(cap)}', '风储一体配储一般 10%~30% 装机'))

    # ═══ 三、电价 ═══
    if SELL in df.columns:
        s = pd.to_numeric(df[SELL], errors='coerce')
        if float(s.abs().median()) > 5:
            out.append(_f('error', 'price_unit', '电价单位像是 元/MWh',
                          f'「售电价」中位数 {s.median():,.1f}', '标准数据电价单位是 元/kWh, 元/MWh 要 ÷1000'))
        zero = float((s.fillna(0) == 0).mean())
        if zero >= 0.999:   # 2026-11-24: 清洗时没接上电价会整列填 0, 测算收益恒为 0 —— 禁止提交, 请用户确认
            out.append(_f('error', 'price_all_zero', '售电价全为 0',
                          f'{zero:.1%} 的时段售电价 = 0 (或空), 储能没有任何套利收益, 定容结果没有意义',
                          '多半是清洗时没给电价文件 / 电价列没对上; 补上电价后再提交'))
        elif zero > 0.3:
            out.append(_f('info', 'price_zero', '电价大量为 0',
                          f'{zero:.0%} 的时段售电价 = 0', '确认负电价是否被截成 0 (负价充电本身有收益, 平台按原值计)'))
    stats_block = {}
    if ESS in df.columns:
        e = pd.to_numeric(df[ESS], errors='coerce')
        is_m1 = (e + 1).abs() < 1e-6
        neg_other = (e < 0) & ~is_m1
        stats_block = {'block_slots': int(is_m1.sum()), 'ess_negative_non_flag': int(neg_other.sum())}
        if float(e.abs().median()) > 5:
            out.append(_f('error', 'ess_price_unit', '储能售电价单位像是 元/MWh',
                          f'中位数 {e.median():,.1f}', '单位是 元/kWh'))
        if neg_other.any():
            vals = e[neg_other].round(3).value_counts().head(3)
            kh = task == 'kaohe'
            out.append(_f('warning' if kh else 'info', 'ess_negative_price', '「储能售电价」里混有非 −1 的负电价',
                          f'{int(neg_other.sum())} 个时段为负价 (如 {", ".join(f"{k:g}×{v}" for k, v in vals.items())}), '
                          f'平台把储能售电价 < 0 一律当「禁放」标记'
                          + ('; 考核模拟里这些时段储能不能放电补欠发 (负价时段欠发考核 γ = 3)' if kh else
                             '; 纯套利下影响很小 (负价时段本来就不会放电), 但禁放时段统计会混进负价时段'),
                          '−1 只用来标弃电时段禁放; 负电价原样填在「售电价」即可'
                          + (', 「储能售电价」非弃电时段请填非负的放电结算价' if kh else '')))
        if SELL in df.columns:
            s = pd.to_numeric(df[SELL], errors='coerce')
            diff = int(((e - s).abs() > 1e-6)[e >= 0].sum())
            if diff:
                out.append(_f('info', 'ess_differs', '储能售电价与售电价不同',
                              f'{diff} 个非禁放时段两列不一致, 储能放电按「储能售电价」结算', '如无单独结算价, 两列应一致'))

    # ═══ 四、弃电口径 (风储一体 / 考核; 独储不用弃电) ═══
    stats_curt = {}
    if task != 'standalone' and CURT in df.columns:
        c = curt.clip(lower=0)
        c_e = float(c.sum() * dt)
        a_e = float(act.sum() * dt)
        rate = c_e / max(a_e + c_e, 1e-9)
        has = c > 0
        gen = act > 0.05 * max(cap, 1.0)
        burr_thr = max(0.02 * max(cap, 1.0), 1000.0)
        burr = float(c[(c > 0) & (c < burr_thr)].sum() * dt / max(c_e, 1e-9))
        share_gen = float((has & gen).sum() / max(gen.sum(), 1))
        stats_curt = {'curt_mwh': round(c_e / 1000, 1), 'act_mwh': round(a_e / 1000, 1), 'curt_rate': round(rate, 4),
                      'curt_slot_share': round(float(has.mean()), 4), 'curt_slot_share_when_gen': round(share_gen, 4),
                      'burr_energy_share': round(burr, 4)}
        if c_e <= 0:
            out.append(_f('info', 'no_curt', '弃电量全为 0',
                          '储能不会有免费充电, 只能转移充电套利', '确认场站确实不限电, 而不是漏填'))
        else:
            out.append(_f('info', 'curt_summary', '弃电概况',
                          f'弃电 {c_e / 1000:,.0f}MWh, 弃电率 {rate:.1%}; 有弃电的时段占 {has.mean():.0%} '
                          f'(发电时段中占 {share_gen:.0%}); < {burr_thr / 1000:.0f}MW 的小弃电占电量 {burr:.0%}'))
            reasons = []
            if share_gen > CURT_EVERYWHERE and rate < EVERYWHERE_MAX_RATE:
                reasons.append(f'发电时段里 {share_gen:.0%} 都有弃电、但全年弃电率只有 {rate:.1%} —— 处处有、每段很浅, '
                               f'是计量差的特征 (真实限电是一段段的, 高唐清洗后约 20%)')
            elif share_gen > CURT_EVERYWHERE:
                out.append(_f('info', 'curt_heavy', '几乎全天都在限电',
                              f'发电时段里 {share_gen:.0%} 有弃电, 全年弃电率 {rate:.1%}',
                              '新疆等重限电地区可能属实; 若本地区限电不重, 请核对是否用了「理论 − 实际」'))
            if burr > BURR_SHARE:
                reasons.append(f'{burr:.0%} 的弃电电量来自 < {burr_thr / 1000:.0f}MW 的小毛刺 (高唐清洗后 < 1%)')
            if ts is not None and days >= 150:
                e_m = act.groupby(ym).sum()
                c_m = c.groupby(ym).sum()
                rm = (c_m / (e_m + c_m).where(lambda s: s > 0)).dropna()
                if len(rm) >= 5 and (c_m > 0).all() and rm.mean() > 0:
                    cv = float(rm.std() / rm.mean())
                    stats_curt['month_rate_cv'] = round(cv, 3)
                    if cv < UNIFORM_CV and float(rm.median()) < UNIFORM_MAX_RATE:
                        reasons.append(f'每个月都有弃电且比例接近 (月弃电率 {rm.min():.1%}~{rm.max():.1%}, 变异系数 {cv:.2f}), '
                                       f'像按固定比例折算的机组受阻')
            if reasons:
                out.append(_f('warning', 'curt_caliber', '弃电口径疑似不是电网限电',
                              '; '.join(reasons),
                              '「弃电量」只填 AGC 限电段被压掉的功率: 弃电 = 可用功率 − 实发 − 场站固定计量差, 只在 AGC 指令 < 可用 − 3MW 的时段计, '
                              '单段 < 2MW 不计。不要用「理论 − 实际」或「理论 − 可用」整列相减 (那是计量差 / 机组受阻)',
                              reasons=reasons))
            zero_big = (act <= 0.01 * max(cap, 1.0)) & (c > 0.10 * max(cap, 1.0))
            zs = float(c[zero_big].sum() * dt / max(c_e, 1e-9))
            if zs > ZERO_OUT_SHARE:
                out.append(_f('warning', 'curt_at_zero_output', '出力为 0 时记了大量弃电',
                              f'{int(zero_big.sum())} 个时段实发 ≈ 0 却有 > 10% 装机的弃电, 占弃电电量 {zs:.0%}',
                              '停机检修、通信中断、坏数据不是限电; 全场被调停的时段请保留, 其余请剔除'))
            if cap_given:                            # 不知道装机就不查: 常年限电的场站最大实发本身就被压着
                lim = 1.03 * cap
                over = (act + c) > lim
                if int(over.sum()) > OVER_CAP_SLOTS * max(int(has.sum()), 1):
                    out.append(_f('warning', 'curt_over_cap', '实发 + 弃电超过装机',
                                  f'{int(over.sum())} 个时段 实发 + 弃电 > {lim / 1000:,.1f}MW (最大 {_mw(float((act + c).max()))})',
                                  '可用功率不会超过装机; 弃电被高估 (常见于理论功率偏高或单位混用)'))
            if THEO in df.columns:
                th = pd.to_numeric(df[THEO], errors='coerce').fillna(0)
                gap0 = (th - act_raw).clip(lower=0)[c <= 0]
                if len(gap0) and float(gap0.mean()) > 0.01 * max(cap, 1.0):
                    out.append(_f('warning', 'theo_gap_no_curt', '不限电时「理论 − 实发」也不为 0',
                                  f'弃电 = 0 的时段 理论 − 实发 平均 {_mw(float(gap0.mean()))}',
                                  '说明理论功率含计量差 / 机组受阻, 不能直接当弃电'))
        ov = df.attrs.get('curt_override')
        if ov:
            out.append(_f('warning', 'curt_overridden', '平台已用「理论 − 实发」替换了你的弃电量',
                          f'文件弃电合计 {ov["file_kw_sum"] * dt / 1000:,.0f}MWh → 模型实际用 {ov["used_kw_sum"] * dt / 1000:,.0f}MWh '
                          f'({ov["slots_changed"]} 个时段数值变化)',
                          '两者差 > 5% 时平台按理论 − 实发重算; 若你的弃电量是按 AGC 限电段算的, 请删掉「风光理论功率」列再上传'))

        if ESS in df.columns and c_e > 0:
            e = pd.to_numeric(df[ESS], errors='coerce')
            blk = (e + 1).abs() < 1e-6                 # 只认 −1 禁放标记 (其他负值是负电价, 单独报 ess_negative_price)
            big = c >= burr_thr
            nb = int(blk.sum())
            if nb == 0:
                if rate > 0.03:
                    out.append(_f('info', 'no_block_flag', '没有禁放标记',
                                  '「储能售电价」没有 −1, 平台除负价时段外全时段允许放电 (含限电时段)',
                                  '限电时段放电只会顶掉风光上网份额; 要禁放请在弃电时段填 −1'))
            else:
                blk_wo = float((blk & ~has).sum() / nb)
                big_e = float(c[big].sum())
                cur_wo = float(c[big & ~blk].sum() / big_e) if big_e > 0 else 0.0
                stats_block.update({'block_without_curt': round(blk_wo, 4), 'curt_without_block': round(cur_wo, 4)})
                parts = []
                if blk_wo > BLOCK_MISMATCH:
                    parts.append(f'{blk_wo:.0%} 的禁放时段 (储能售电价 = −1) 没有弃电')
                if cur_wo > BLOCK_MISMATCH:
                    parts.append(f'{cur_wo:.0%} 的弃电电量 (≥ {burr_thr / 1000:.0f}MW 的时段) 没标禁放, 这些时段储能照常放电')
                if parts:
                    out.append(_f('warning', 'block_curt_mismatch', '禁放标记与弃电时段对不上',
                                  '; '.join(parts), '禁放 (−1) 应与限电时段一致: 同一套限电判定生成弃电量与禁放标记'))

    out.sort(key=lambda d: _LEVEL_ORDER.get(d['level'], 9))
    ne = sum(d['level'] == 'error' for d in out)
    nw = sum(d['level'] == 'warning' for d in out)
    stats = {'rows': int(len(df)), 'days': round(days, 1), 'dt_hours': dt, 'slots_per_day': spd,
             'max_output_kw': round(max_act, 1), 'station_cap_kw': (round(cap, 1) if cap_given else None),
             'station_type': typ, 'station_type_from_data': typ_data,
             'date_from': (str(ts.min()) if ts is not None and len(ts) else None),
             'date_to': (str(ts.max()) if ts is not None and len(ts) else None),
             **stats_curt, **stats_block}
    return {'ok': ne == 0, 'n_error': ne, 'n_warning': nw, 'findings': out, 'stats': stats}


def check_file(path, **kw):
    """读文件 + 校核. 读文件本身报错 (空单元格等) 时作为一条 error 返回, 不抛异常."""
    import io
    import os
    import sys
    import contextlib
    _here = os.path.dirname(os.path.abspath(__file__))
    if _here not in sys.path:
        sys.path.insert(0, _here)
    try:
        from core_lp import load_standard_data, DataError
    except ImportError:                       # 从 kaohe 包内调用
        from stdio import load_standard_data, DataError
    log = io.StringIO()
    try:
        with contextlib.redirect_stdout(log):
            df, *_ = load_standard_data(path)
    except DataError as e:
        return {'ok': False, 'n_error': 1, 'n_warning': 0, 'stats': {},
                'findings': [_f('error', 'data_error', '数据读不进来', str(e))]}
    res = check_standard_data(df, **kw)
    import re
    notes = [ln.strip() for ln in log.getvalue().splitlines() if '[数据]' in ln]
    for n in notes:
        txt = n.replace('[数据]', '').strip()
        m = re.search(r'裁掉末尾 (\d+) 行.*有效数据 (\d+) 行', txt)
        if m and int(m.group(1)) > max(96, 0.05 * int(m.group(2))):
            res['findings'].insert(0, _f('warning', 'tail_trimmed', '末尾大量行被当作模板残留裁掉',
                                         f'{txt}。若这些行本来有数据, 只是「日期」或「时」列空了, 这部分时段不会参与测算',
                                         '尧都光伏 v1~v3 曾因 7/1 起「时」列全空, 只算了 1~6 月; 请检查日期/时列是否填满'))
            res['n_warning'] += 1
        else:
            res['findings'].append(_f('info', 'loader_note', '读入时的处理', txt))
    res['findings'].sort(key=lambda d: _LEVEL_ORDER.get(d['level'], 9))
    return res


def as_scenario_warnings(res):
    """转成 run_dual_scenario 情景 warnings 的格式 (app._show_scenario 直接显示); info 不进"""
    m = {'error': 'critical', 'warning': 'warning'}
    return [{'level': m[d['level']], 'code': 'input_' + d['code'],
             'msg': f'【输入校核】{d["title"]}: {d["detail"]}' + (f' —— {d["hint"]}' if d.get('hint') else '')}
            for d in res.get('findings', []) if d['level'] in m]


def as_lines(res, levels=('error', 'warning')):
    """一条一行的中文文字 (预检接口 warnings / errors 字符串列表用)"""
    return [f'{d["title"]}: {d["detail"]}' + (f' —— {d["hint"]}' if d.get('hint') else '')
            for d in res.get('findings', []) if d['level'] in levels]


def format_report(res):
    tag = {'error': '✗ 错误', 'warning': '! 注意', 'info': '· 说明'}
    lines = [f'[输入校核] {res["n_error"]} 个错误, {res["n_warning"]} 个注意项']
    for d in res['findings']:
        lines.append(f'  {tag.get(d["level"], d["level"])} [{d["code"]}] {d["title"]}: {d["detail"]}')
        if d.get('hint') and d['level'] != 'info':
            lines.append(f'      → {d["hint"]}')
    return '\n'.join(lines)


if __name__ == '__main__':
    import argparse
    import json
    import sys
    ap = argparse.ArgumentParser(description='标准输入校核')
    ap.add_argument('files', nargs='+')
    ap.add_argument('--cap-mw', type=float, default=None, help='场站额定容量 MW')
    ap.add_argument('--type', default=None, choices=['风电', '光伏'])
    ap.add_argument('--task', default='storage', choices=['storage', 'standalone', 'kaohe'])
    ap.add_argument('--json', action='store_true')
    a = ap.parse_intermixed_args()
    for f in a.files:
        r = check_file(f, station_cap_kw=(a.cap_mw * 1000 if a.cap_mw else None), station_type=a.type, task=a.task)
        print(f'== {f}')
        print(json.dumps(r, ensure_ascii=False, indent=1, default=str) if a.json else format_report(r))
    sys.exit(0)

# _CALIB (2026-11-06 标定, 100MW 山东风电 / 山西光伏):
#   luoyushun 风电 v3~v10 : 发电时段弃电占比 85~100%            → curt_caliber
#   luoyushun 风电 v11/v13: 毛刺占弃电 48%、月弃电率 CV 0.41、12 个月都有 → curt_caliber; 禁放 4,726 + 非 −1 负价 3,9xx → ess_negative_price
#   luoyushun 风电 v8     : 5 月出力为中位月一半、弃电率 65%; 出力 0 时大额弃电占 42% → bad_month / curt_at_zero_output
#   luoyushun 风电 v7     : 15min 只贴了 4,344 行 = 46 天, 最后一天不完整   → short_period / partial_day
#   高唐清洗 gapadj       : 发电时段弃电占比 ~20%、毛刺 0.5%、CV 0.85, 3 个月为 0 → 不报
#   木垒 / 和田 基线      : 发电时段弃电占比 100% / 73%, 但弃电率 26% / 35% (重限电) → 只给 info curt_heavy


def ext_price_given(res):
    """另给了充/放电价数据集时, 主数据售电价全 0 不影响储能收益: price_all_zero 降为 warning, 重算 ok/n_error。"""
    if not res or not res.get('findings'):
        return res
    for d in res['findings']:
        if d.get('code') == 'price_all_zero' and d.get('level') == 'error':
            d['level'] = 'warning'
            d['hint'] = '已另给充/放电价数据集, 储能按外挂电价算; 主数据售电价只影响新能源自身收入展示'
    res['n_error'] = sum(1 for d in res['findings'] if d['level'] == 'error')
    res['n_warning'] = sum(1 for d in res['findings'] if d['level'] == 'warning')
    res['ok'] = res['n_error'] == 0
    return res
