# -*- coding: utf-8 -*-
"""配储防压降 MPC —— 第二阶段: 储能每 15 分钟滚动决策, 计划曲线由压降规则内生决定

结算/物理口径 (与 kaohe_lp 一致):
  合并计量 (第九十八条): 场站计划 = 新能源计划(可被压降) + 储能申报
                         场站实际 = 新能源出力 + 放电 − 转移充电
  充弃电 cc   : 新能源可用功率超出(压降后)计划的部分, 零成本, 不改变并网点出力
  弃电时段禁放 (block_dis_in_curt, 默认开): 可用超出计划 > curt_eps 的时段场站正被限发, 电网不要更多电量,
                 储能放电只会顶掉光伏的上网份额 → 日前申报不许在这些时段放电 (同平台风光储「弃电时段禁放」);
                 实时由「只补不造」兜住 (储能不能让合功率超过计划), 不另加约束 —— 压降造成的限发时段,
                 储能照申报放电仍是计划内电量, 不能禁
  转移充电 cn : 从本该上网的新能源出力里充, 减少并网点出力
  上网电量价值 = 实时电价 + 机制补差 (储能放电同样拿机制电价: 机制电量 = 场站上网电量 × 比例)
  偏差考核     : 两个细则 (允许偏差 max(3%×计划, 1MW), γ 电价阈值 0 / 500 元/MWh), 单价 kh_price
  压降         : plan_compress.CompressState, 只压新能源部分, 按计划打折
  储能申报     : 每天一个日前套利 MILP (同 kaohe_lp joint 的 Stage1 口径), 所有带申报的策略共用

信息口径: 完全信息 —— 视野内的新能源出力 / 可用功率 / 计划 / 电价都按实际值。
  高估由收益折算抵消 (与平台考核模块同口径):
    储能收益 = (电能量套利 × arb_capture + 偏差相关收益 × kh_capture) × share
    偏差相关收益 = 新能源少被压降的上网收入 + 偏差考核减少; 默认 kh_capture = share = 0.8, arb_capture = 1

实时决策 (策略 mpc, 每个周期 t, 全天滚动):
  前段 F 个周期 (15 分钟, 0/1): 充放互斥 y、欠发超阈值 z、触发 u ≥ z[k−1] + z[k] − 1
     已排定的压降 (state.preview) 精确写进计划;
     视野内的新触发按预估损失计价: C_trig = 触发后 α 个压降周期 (+γ 恢复) 的新能源少发 × (电价 + 机制补差),
     ΔP 按 β × r_est 估 (r_est 默认 0.3, 第一阶段触发周期平均欠发 26~33%)
  后段延伸到 horizon_h 小时 (默认 36 = 96+48 个周期, 跨天看到第二天晚高峰; 1 小时粒度纯 LP):
     只给 SOC 定价 —— 套利 + 合功率偏差按考核单价 × γ 计价
  日循环 / 门槛 (用户口径 10-20 / 10-23, 同平台考核模拟默认): 不加每天 ≤ 1 等效循环, 只靠两个价差门槛 —
     转移充电付 电价 + threshold; 充弃电电量免费, 但付 curt_threshold (弃电价差下限); 两者都是决策用的虚拟成本, 不进收入;
     daily_one_cycle=True 时视野内每个自然日各自 ≤ 1 等效循环
  储能规则 storage_rule (考核只看合功率, 没有储能单独的考核):
    'only_reduce' (默认, 用户口径 10-20): 储能只能缩小合功率偏差, 不能自己制造 ——
        每个周期 合功率偏差 ∈ [0, 光伏自身偏差] (同向、不补过头); 夜里光伏偏差为 0 → 严格按储能申报;
        电不够时允许违反, 按 viol_pen 元/MWh 重罚 (远高于任何电价)
    'free': 只要净收益为正就可偏离, 包括在允许偏差带里挪电量 (对照用)
策略 strategy:
  none 无储能 / hist 历史运行 / decl 严格按申报执行 / rule 按申报 + 上一周期欠发时补到阈值以内 / mpc
"""
import numpy as np
import pulp

import kaohe_rules as KR
from plan_compress import CompressState, SCENARIOS, DEFAULT_SCENARIO

DT = 0.25
SPD = 96          # 每天 15 分钟周期数; 数据须从当天第一个周期开始、整天连续
# ── 望海副本 (work/compress_mpc_wanghai, 2026-10-23) 加的开关; 默认值 = 原包口径, 不影响临清结果 ──
BAND_PCT = 0.03   # 允许偏差比例: 细则按装机分档 <100MW 3% / 100~1000MW 2% / ≥1000MW 1%; 望海 900MW 取 0.02
NEG_LE = False    # γ 负价档: False = 电价 < 0 → 3 (原包); True = 电价 ≤ 0 → 3 (望海 26,096 槽逐槽反推口径)
# 预测偏差考核: data 里带 'fc' (us/da 预测、curt 受限标记、w_us/w_da 月度边际权重 元/MWh) 时进 MPC 目标; 不带 = 原包口径
# 出力上限 (望海副本加, 用户 10-23): prm['plan_bound']=True 时 风电 + 放电 − 转移充电 ≤ 风电计划 (超短期预测/发电计划),
#   申报也不能把场站计划推高到风电计划以上 (申报净放电 ≤ 0); 风电自己超发时储能只能吸收、不能放。data['bound'] 有值时用它代替风电计划。
PV_OVER = False   # 新能源超发: False = 申报/MPC 把实发截到计划 (原包, 光伏口径); True = 未被压降时按实发 (同 backtest; 望海风电超发常见)


def default_params(**kw):
    p = dict(
        P=3.5, E=7.0, dod=0.95, eta_c=0.92, eta_d=0.92,      # 储能 3.5MW / 7MWh, 效率沿用平台默认
        cap=27.24,                                           # 额定容量 (交流侧)
        kh_price=232.01,                                     # 考核单价 元/MWh
        mech=0.8 * (394.9 - np.mean([144.825, 50.941, 104.367, 40.144])),  # 机制补差 元/MWh
        scenario=DEFAULT_SCENARIO, F=16, tail=True, horizon_h=36, r_est=0.3,
        mpc_hours=(0, 24), time_limit=5.0, eps=1e-3,
        daily_one_cycle=False,                               # 考核模拟口径 (用户 10-20): 不加日循环约束, 只靠价差门槛
        threshold=0.10,                                      # 套利价差门槛 元/kWh: 转移充电付 电价 + 门槛 (同 kaohe config)
        curt_threshold=0.10,                                 # 弃电价差下限 元/kWh: 充弃电付的虚拟成本 (同 kaohe config / core_lp)
        arb_capture=1.0, kh_capture=0.8, share=0.8,          # 收益折算: 抵消完全信息的高估
        storage_rule='only_reduce', viol_pen=2e4,            # 储能只补不造; 违反时罚 元/MWh
        decl_cyc_frac=1.0,                                   # 日前申报最多用掉日循环的比例 (<1 = 给实时补缺口留余量)
        block_dis_in_curt=True, curt_eps=0.1,                # 弃电时段禁放: 可用超出计划 > curt_eps MW 的时段不许储能多放
    )
    p.update(kw)
    p.update(SCENARIOS[p['scenario']])
    p['smin'] = (1 - p['dod']) / 2 * p['E']
    p['smax'] = (1 + p['dod']) / 2 * p['E']
    p['cyc_cap'] = p['E'] * p['dod'] * p['eta_d']             # 1 等效循环的放电量 MWh
    return p


def _gamma(price):
    """γ (两个细则): 电价 < 0 → 3; > 500 元/MWh 且少发 → 5; 其余 1. 返回 (多发用, 少发用)"""
    pr = np.asarray(price, dtype=float)
    neg = pr <= 0 if NEG_LE else pr < 0
    g_o = np.where(neg, 3.0, 1.0)
    g_u = np.where(neg, 3.0, np.where(pr > 500.0, 5.0, 1.0))
    return g_o, g_u


def _allow(plan):
    return np.maximum(BAND_PCT * np.abs(plan), 1.0)


def _solver(prm):
    return pulp.HiGHS(msg=0, timeLimit=prm['time_limit'])


def _fc_cost(m, pm0, act, pp, curt, w, item, name, hours):
    """预测偏差考核 (第三十四条) 一段的费用表达式 (望海副本加, data['fc'] 有值时才用).
    pm0 = 无储能 P_M (定 α 与允许偏差, 同 kaohe_lp_ext 的固定档位法); act = 含储能并网点出力 (LP 表达式);
    pp = 上报预测 + 储能申报; w = 该月该项的边际权重 元/MWh (顶格为 0); 受限段 P_M = 可用功率, 与储能无关 → 0"""
    if curt or w <= 0:
        return 0.0
    bf, bc = (0.25, 0.28) if item == 'us' else (0.30, 0.33)
    band = max(bf * abs(pm0), 1.0)
    dv = abs(pm0 - pp)
    ratio = dv / pm0 if pm0 > 0 else np.inf
    a = 0.1 if ratio < 0.5 else (0.3 if ratio < 1.0 else 0.7)
    fo = pulp.LpVariable(f'{name}o', 0); fu = pulp.LpVariable(f'{name}u', 0)
    m += fo >= act - pp - band
    m += fu >= pp - act - band
    return -w * a * (fo + fu) * hours


def _curt(avail, pl_eff, pv_out):
    """免费弃电 = 可用功率超出(压降后)新能源计划与实发的部分"""
    if avail is None:
        return np.zeros_like(np.asarray(pl_eff, dtype=float))
    return np.maximum(0.0, np.asarray(avail) - np.maximum(pl_eff, pv_out))


# ══════════════════════════════════════════════════════════════════
# 日前申报
# ══════════════════════════════════════════════════════════════════
def declare(data, prm):
    """逐日 MILP 排储能申报. 返回 dict(cn, cc, d, decl=d−cn, soc)"""
    n = len(data['price'])
    pv_plan, pv_act, avail, price = data['pv_plan'], data['pv_act'], data['avail'], data['price']
    out = {k: np.zeros(n) for k in ('cn', 'cc', 'd', 'soc')}
    days = np.arange(n) // SPD
    soc0 = (prm['smin'] + prm['smax']) / 2
    thr = prm['threshold'] * 1000.0                    # 元/MWh
    cthr = prm['curt_threshold'] * 1000.0
    for day in np.unique(days):
        idx = np.where(days == day)[0]
        m = pulp.LpProblem('decl', pulp.LpMaximize)
        cn = [pulp.LpVariable(f'cn{i}', 0, prm['P']) for i in range(len(idx))]
        cc = [pulp.LpVariable(f'cc{i}', 0, prm['P']) for i in range(len(idx))]
        d = [pulp.LpVariable(f'd{i}', 0, prm['P']) for i in range(len(idx))]
        y = [pulp.LpVariable(f'y{i}', cat='Binary') for i in range(len(idx))]
        so = [pulp.LpVariable(f's{i}', prm['smin'], prm['smax']) for i in range(len(idx))]
        obj = []
        for i, t in enumerate(idx):
            pv_out = pv_act[t] if PV_OVER else min(pv_act[t], pv_plan[t])   # 与执行同口径: 只能从实际上网的新能源里转移充电
            curt = float(_curt(None if avail is None else avail[t], pv_plan[t], pv_out))
            m += cn[i] <= max(pv_out, 0.0)
            m += cc[i] <= curt
            m += cn[i] + cc[i] <= prm['P'] * y[i]
            m += d[i] <= prm['P'] * (1 - y[i])
            if prm.get('plan_bound'):                      # 申报净放电不超过 风电计划上的余量 (上限 = 风电计划时为 0)
                bd = data['bound'][t] if data.get('bound') is not None else pv_plan[t]
                m += d[i] - cn[i] <= max(0.0, bd - pv_plan[t])
            if prm['block_dis_in_curt'] and curt > prm['curt_eps']:
                m += d[i] == 0                             # 弃电时段禁放: 场站被限发时储能放电只会顶掉光伏, 不会多上网
            prev = soc0 if i == 0 else so[i - 1]
            m += so[i] == prev + (cn[i] + cc[i]) * prm['eta_c'] * DT - d[i] / prm['eta_d'] * DT
            v = price[t] + prm['mech']
            obj.append(v * (d[i] - cn[i]) * DT - thr * cn[i] * DT - cthr * cc[i] * DT - prm['eps'] * (cn[i] + cc[i] + d[i]))
        if prm['daily_one_cycle']:
            m += pulp.lpSum(d) * DT <= prm['cyc_cap'] * prm['decl_cyc_frac']
        m += pulp.lpSum(obj)
        m.solve(_solver(prm))
        for k, vs in (('cn', cn), ('cc', cc), ('d', d), ('soc', so)):
            out[k][idx] = [v.value() or 0.0 for v in vs]
        soc0 = out['soc'][idx[-1]]
    out['decl'] = out['d'] - out['cn']
    return out


def declare_kh(data, prm):
    """日前申报也计入考核 (望海副本加, 用户 10-23「申报不考虑考核总觉得奇怪」).
    原 declare 只按套利排申报, 会把放电先锁进计划: 照申报放电拿电价、不抵偏差, 实时能拿去减免的电就少了。
    这里每天一个 MILP, 同时排 申报 q (场站计划 = 风电计划 + q) 与 计划的实际动作 (d, cn, cc), 与 MPC 同一完全信息口径:
      目标 = (电价 + 机制补差) × (d − cn) − 价差门槛 − 计划曲线考核 (γ、2% 允许偏差、免考) − 预测偏差考核 (data['fc'] 有值时)
      储能偏离申报只能缩小合功率偏差 (only_reduce, 硬约束): d − cn − q ∈ [min(0, −风电偏差), max(0, −风电偏差)]
      弃电时段禁放、也不许申报放电; 允许偏差按风电计划算 (申报只改计划 0~80MW, 对 2% 带宽影响 < 1.6MW)
      预测偏差: P_M = 风电 + d − cn (非受限), P_P = 预测 + q; α 与允许偏差按无储能固定 (同 _fc_cost)
    返回同 declare: dict(cn, cc, d, soc, decl=q)
    ⚠ 2026-10-23 试跑判负, 勿用于结论: 完全信息下申报看得到实际偏差, 会「申报一个与风电偏差同向等量的储能动作、实际不做」,
      不动电就把偏差抵掉 (7 天样本 35~45% 的减免来自这种时段)。日前不可能知道偏差; 要做须改成只用日前已知信息 (历史偏差场景)。"""
    n = len(data['price'])
    pv_plan, pv_act, avail, price = data['pv_plan'], data['pv_act'], data['avail'], data['price']
    ex = data['exempt'] if data.get('exempt') is not None else np.zeros(n, dtype=bool)
    fcd = data.get('fc')
    g_o, g_u = _gamma(price)
    out = {k: np.zeros(n) for k in ('cn', 'cc', 'd', 'soc', 'decl')}
    days = np.arange(n) // SPD
    soc0 = (prm['smin'] + prm['smax']) / 2
    thr = prm['threshold'] * 1000.0
    cthr = prm['curt_threshold'] * 1000.0
    P = prm['P']
    for day in np.unique(days):
        idx = np.where(days == day)[0]
        L = len(idx)
        m = pulp.LpProblem('declkh', pulp.LpMaximize)
        cn = [pulp.LpVariable(f'cn{i}', 0, P) for i in range(L)]
        cc = [pulp.LpVariable(f'cc{i}', 0, P) for i in range(L)]
        d = [pulp.LpVariable(f'd{i}', 0, P) for i in range(L)]
        q = [pulp.LpVariable(f'q{i}', -P, P) for i in range(L)]
        y = [pulp.LpVariable(f'y{i}', cat='Binary') for i in range(L)]
        so = [pulp.LpVariable(f's{i}', prm['smin'], prm['smax']) for i in range(L)]
        obj = []
        for i, t in enumerate(idx):
            pv_out = pv_act[t] if PV_OVER else min(pv_act[t], pv_plan[t])
            curt = float(_curt(None if avail is None else avail[t], pv_plan[t], pv_out))
            m += cn[i] <= max(pv_out, 0.0)
            m += cc[i] <= curt
            m += cn[i] + cc[i] <= P * y[i]
            m += d[i] <= P * (1 - y[i])
            if prm['block_dis_in_curt'] and curt > prm['curt_eps']:
                m += d[i] == 0
                m += q[i] <= 0
            if prm.get('plan_bound'):
                bd = data['bound'][t] if data.get('bound') is not None else pv_plan[t]
                m += q[i] <= max(0.0, bd - pv_plan[t])
                m += d[i] - cn[i] <= max(0.0, bd - pv_out)
            prev = soc0 if i == 0 else so[i - 1]
            m += so[i] == prev + (cn[i] + cc[i]) * prm['eta_c'] * DT - d[i] / prm['eta_d'] * DT
            pvd = pv_out - pv_plan[t]
            sdev = d[i] - cn[i] - q[i]
            m += sdev >= min(0.0, -pvd)
            m += sdev <= max(0.0, -pvd)
            v = price[t] + prm['mech']
            obj.append(v * (d[i] - cn[i]) * DT - thr * cn[i] * DT - cthr * cc[i] * DT - prm['eps'] * (cn[i] + cc[i] + d[i]))
            if not ex[t]:
                band = max(BAND_PCT * abs(pv_plan[t]), 1.0)
                xo = pulp.LpVariable(f'xo{i}', 0); xu = pulp.LpVariable(f'xu{i}', 0)
                m += xo >= pvd + sdev - band
                m += xu >= -(pvd + sdev) - band
                obj.append(-prm['kh_price'] * (g_o[t] * xo + g_u[t] * xu) * DT)
            if fcd is not None and not fcd['curt'][t]:
                for it in ('us', 'da'):
                    w = fcd['w_' + it][t]
                    if w <= 0:
                        continue
                    bf = 0.25 if it == 'us' else 0.30
                    fb = max(bf * abs(pv_out), 1.0)
                    dv = abs(pv_out - fcd[it][t])
                    ratio = dv / pv_out if pv_out > 0 else np.inf
                    a = 0.1 if ratio < 0.5 else (0.3 if ratio < 1.0 else 0.7)
                    fo = pulp.LpVariable(f'f{it}o{i}', 0); fu = pulp.LpVariable(f'f{it}u{i}', 0)
                    fdev = pv_out + d[i] - cn[i] - fcd[it][t] - q[i]
                    m += fo >= fdev - fb
                    m += fu >= -fdev - fb
                    obj.append(-w * a * (fo + fu) * DT)
        if prm['daily_one_cycle']:
            m += pulp.lpSum(d) * DT <= prm['cyc_cap'] * prm['decl_cyc_frac']
        m += pulp.lpSum(obj)
        m.solve(_solver(prm))
        for k, vs in (('cn', cn), ('cc', cc), ('d', d), ('soc', so), ('decl', q)):
            out[k][idx] = [v.value() or 0.0 for v in vs]
        soc0 = out['soc'][idx[-1]]
    return out


# ══════════════════════════════════════════════════════════════════
# MPC 一步
# ══════════════════════════════════════════════════════════════════
def mpc_step(t, st, soc, data, dec, prm, cyc_left=None):
    n = len(data['price'])
    F = min(prm['F'], n - t)
    a_, b_, g_ = prm['alpha'], prm['beta'], prm['gamma']
    look = F + 2 + a_ + g_
    if prm['tail']:
        look = max(look, int(prm['horizon_h'] * 4))
    ks = np.arange(t, min(n, t + look))
    L = len(ks)
    pl_f, pa_f = data['pv_plan'][ks], data['pv_act'][ks]
    dp = np.zeros(L); dp[0] = st.dp[t]; dp[1:] = st.preview(t + 1, t + L)
    pl_eff = pl_f * (1 - dp)
    pv_out = np.where(dp > 0, np.minimum(pa_f, pl_eff), pa_f) if PV_OVER else np.minimum(pa_f, pl_eff)
    curt = _curt(None if data['avail'] is None else data['avail'][ks], pl_eff, pv_out)
    price = data['price'][ks]
    decl = dec['decl'][ks]
    val = price + prm['mech']
    plan_st = pl_eff + decl
    g_o, g_u = _gamma(price)
    allow = _allow(plan_st)
    ex = data['exempt'][ks] if data.get('exempt') is not None else np.zeros(L, dtype=bool)
    dP = min(1.0, b_ * prm['r_est'])
    day_of = ks // SPD - t // SPD                      # 视野内第几天 (0 = 今天)
    pv_dev = pv_out - pl_eff                           # 光伏自身偏差 (完全信息已知)
    thr = prm['threshold'] * 1000.0                    # 价差门槛 元/MWh, 加在转移充电上
    cthr = prm['curt_threshold'] * 1000.0              # 弃电价差下限 元/MWh, 加在充弃电上
    only_reduce = prm['storage_rule'] == 'only_reduce'
    fcd = data.get('fc')
    pb = bool(prm.get('plan_bound'))
    bnd = (data['bound'][ks] * (1 - dp) if data.get('bound') is not None else pl_eff) if pb else None
    dis_by_day = {}

    m = pulp.LpProblem('mpc', pulp.LpMaximize)
    obj = []
    cn = [pulp.LpVariable(f'cn{k}', 0, prm['P']) for k in range(F)]
    cc = [pulp.LpVariable(f'cc{k}', 0, prm['P']) for k in range(F)]
    d = [pulp.LpVariable(f'd{k}', 0, prm['P']) for k in range(F)]
    y = [pulp.LpVariable(f'y{k}', cat='Binary') for k in range(F)]
    so = [pulp.LpVariable(f's{k}', prm['smin'], prm['smax']) for k in range(F)]
    xo = [pulp.LpVariable(f'xo{k}', 0) for k in range(F)]
    xu = [pulp.LpVariable(f'xu{k}', 0) for k in range(F)]
    z_prev = 1.0 if (st.pair_open(t) and st.short[t - 1]) else 0.0
    zs = []
    for k in range(F):
        m += cn[k] <= max(pv_out[k], 0.0)
        m += cc[k] <= curt[k]
        m += cn[k] + cc[k] <= prm['P'] * y[k]
        m += d[k] <= prm['P'] * (1 - y[k])
        if pb:                                       # 风电 + 放电 − 转移充电 ≤ 上限
            m += d[k] - cn[k] <= max(0.0, bnd[k] - pv_out[k])
        prev = soc if k == 0 else so[k - 1]
        m += so[k] == prev + (cn[k] + cc[k]) * prm['eta_c'] * DT - d[k] / prm['eta_d'] * DT
        dis_by_day.setdefault(int(day_of[k]), []).append(d[k] * DT)
        act = pv_out[k] - cn[k] + d[k]
        dev = act - plan_st[k]
        m += xo[k] >= dev - allow[k]
        m += xu[k] >= -dev - allow[k]
        obj.append(val[k] * act * DT - thr * cn[k] * DT - cthr * cc[k] * DT - prm['eps'] * (cn[k] + cc[k] + d[k]))
        if not ex[k]:
            obj.append(-prm['kh_price'] * (g_o[k] * xo[k] + g_u[k] * xu[k]) * DT)
        if only_reduce:                              # 合功率偏差 ∈ [0, 光伏偏差]: 储能偏离申报只能朝补缺口的方向, 不补过头
            lo, hi = min(0.0, -pv_dev[k]), max(0.0, -pv_dev[k])
            e = pulp.LpVariable(f'e{k}', 0)
            sdev = d[k] - cn[k] - decl[k]
            m += sdev >= lo - e
            m += sdev <= hi + e
            obj.append(-prm['viol_pen'] * e * DT)
        if fcd is not None:                          # 预测偏差考核 (望海副本加)
            j = ks[k]
            for it in ('us', 'da'):
                obj.append(_fc_cost(m, pv_out[k], act, fcd[it][j] + decl[k], fcd['curt'][j], fcd['w_' + it][j], it, f'f{it}{k}', DT))
        # 欠发超阈值 z: z = 0 ⇒ 实际 ≥ (1−θ)·计划
        if plan_st[k] > 0.1 * prm['cap']:
            z = pulp.LpVariable(f'z{k}', cat='Binary')
            m += act >= (1 - prm['theta']) * plan_st[k] - (plan_st[k] + prm['P'] + 1.0) * z
        else:
            z = 0.0
        zp = z_prev if k == 0 else zs[k - 1]
        if not (isinstance(z, float) or (isinstance(zp, float) and zp == 0.0)):
            u = pulp.LpVariable(f'u{k}', 0, 1)
            m += u >= zp + z - 1
            loss = 0.0
            for j in range(k + 2, k + 2 + a_ + g_ - 1):
                if j >= L:
                    break
                dj = dP if j < k + 2 + a_ else dP * (g_ - (j - (k + 1 + a_))) / g_
                loss += max(0.0, pv_out[j] - pl_f[j] * (1 - dj)) * val[j] * DT
            obj.append(-loss * u)
        zs.append(z)
    # ── 后段: 1 小时粒度纯 LP, 给 SOC 定价 ──
    if prm['tail'] and L > F:
        hrs = (L - F) // 4
        last = so[F - 1]
        for h in range(hrs):
            sl = slice(F + 4 * h, F + 4 * h + 4)
            hc = pulp.LpVariable(f'hcn{h}', 0, prm['P']); hcc = pulp.LpVariable(f'hcc{h}', 0, prm['P'])
            hd = pulp.LpVariable(f'hd{h}', 0, prm['P']); hs = pulp.LpVariable(f'hs{h}', prm['smin'], prm['smax'])
            hp = pulp.LpVariable(f'hp{h}', 0); hm = pulp.LpVariable(f'hm{h}', 0)
            m += hc <= max(float(pv_out[sl].mean()), 0.0)
            m += hcc <= float(curt[sl].mean())
            m += hc + hcc + hd <= prm['P']
            m += hs == last + (hc + hcc) * prm['eta_c'] - hd / prm['eta_d']
            if pb:
                m += hd - hc <= float(np.maximum(0.0, bnd[sl] - pv_out[sl]).mean())
            sdev_h = (hd - hc) - float(decl[sl].mean())
            if only_reduce:
                # 合功率偏差按两个细则计价 (允许偏差 + γ), 并约束储能只补不造
                pvd = float(pv_dev[sl].mean())
                band = max(BAND_PCT * abs(float(plan_st[sl].mean())), 1.0)
                m += hp >= pvd + sdev_h - band
                m += hm >= -(pvd + sdev_h) - band
                he = pulp.LpVariable(f'he{h}', 0)
                m += sdev_h >= min(0.0, -pvd) - he
                m += sdev_h <= max(0.0, -pvd) + he
                obj.append(-prm['viol_pen'] * he)
            else:
                m += hp - hm == sdev_h                 # 对照口径: 储能偏离申报按 γ 计价
            # 多发(hp)用多发系数, 少发(hm)用少发系数 (晚高峰电价 > 500 时少发 ×5)
            obj.append(float(val[sl].mean()) * (hd - hc) - thr * hc - cthr * hcc
                       - prm['kh_price'] * (float(g_o[sl].mean()) * hp + float(g_u[sl].mean()) * hm)
                       - prm['eps'] * (hc + hcc + hd))
            if fcd is not None:
                js = ks[sl]
                for it in ('us', 'da'):
                    obj.append(_fc_cost(m, float(pv_out[sl].mean()), float(pv_out[sl].mean()) + hd - hc,
                                        float(fcd[it][js].mean() + decl[sl].mean()), bool(fcd['curt'][js].any()),
                                        float(fcd['w_' + it][js].mean()), it, f'h{it}{h}', 1.0))
            dis_by_day.setdefault(int(day_of[F + 4 * h]), []).append(hd)
            last = hs
    if prm['daily_one_cycle']:                          # 视野内每个自然日各自 ≤ 1 等效循环
        for dd, terms in dis_by_day.items():
            cap = prm['cyc_cap'] if dd > 0 else (prm['cyc_cap'] if cyc_left is None else max(cyc_left, 0.0))
            m += pulp.lpSum(terms) <= cap
    m += pulp.lpSum(obj)
    m.solve(_solver(prm))
    if pulp.LpStatus[m.status] not in ('Optimal',):
        return None
    return (cn[0].value() or 0.0, cc[0].value() or 0.0, d[0].value() or 0.0)


# ══════════════════════════════════════════════════════════════════
# 闭环回测
# ══════════════════════════════════════════════════════════════════
def _clip(cn, cc, d, soc, pv_out, curt, prm):
    """把期望动作裁到本周期可行 (实发、弃电、功率、SOC)"""
    cn = min(max(cn, 0.0), max(pv_out, 0.0), prm['P'])
    cc = min(max(cc, 0.0), max(curt, 0.0), prm['P'])
    d = min(max(d, 0.0), prm['P'])
    if d > 1e-9 and cn + cc > 1e-9:                    # 不同时充放: 只保留净方向
        net = d - cn - cc
        if net >= 0:
            d, cn, cc = net, 0.0, 0.0
        else:                                          # 净充电, 先用免费的弃电
            need = -net
            cc2 = min(cc, need)
            cn, cc, d = min(cn, need - cc2), cc2, 0.0
    if cn + cc > prm['P']:
        s = prm['P'] / (cn + cc); cn *= s; cc *= s
    room = (prm['smax'] - soc) / (prm['eta_c'] * DT)
    if cn + cc > room:
        s = max(room, 0.0) / (cn + cc); cn *= s; cc *= s
    avail_e = (soc - prm['smin']) * prm['eta_d'] / DT
    d = min(d, max(avail_e, 0.0))
    return cn, cc, d


def backtest(data, strategy, prm, dec=None, verbose=False):
    """闭环回测. data: dict(t, pv_plan, pv_act, avail|None, price, exempt|None, stor_hist)"""
    n = len(data['price'])
    st = CompressState(n, prm['cap'], prm['theta'], prm['alpha'], prm['beta'], prm['gamma'])
    hours = np.asarray(data['t']).astype('datetime64[h]').astype(int) % 24
    soc = (prm['smin'] + prm['smax']) / 2
    rec = {k: np.zeros(n) for k in ('a', 'p', 'pv_out', 'pl_eff', 'cn', 'cc', 'd', 'soc', 'lost', 'kh')}
    g_o, g_u = _gamma(data['price'])
    ex = data['exempt'] if data.get('exempt') is not None else np.zeros(n, dtype=bool)
    fails = 0
    dis_day = 0.0
    for t in range(n):
        if t % SPD == 0:
            dis_day = 0.0
        dpt, _ = st.begin(t)
        pl_eff = data['pv_plan'][t] * (1 - dpt)
        pv_out = min(data['pv_act'][t], pl_eff) if dpt > 0 else data['pv_act'][t]   # 只有被压降时才截到计划
        curt = float(_curt(None if data['avail'] is None else data['avail'][t], pl_eff, pv_out))
        if strategy == 'none':
            cn = cc = d = 0.0; plan = pl_eff
        elif strategy in ('track', 'track_thr'):
            # 傻瓜策略 (望海副本加): 不申报, 只看本周期 —— 欠发就放电补到零, 超发就吸收 (转移充电), 有弃电就充;
            # 弃电时段禁放; track_thr 另加同一价差门槛: 放电价值 (电价+机制补差+γ×考核单价) × η² ≥ 弃电价差下限才放,
            # 吸收超发要 电价 ≤ γ×考核单价 (吸收省下的考核不少于少卖的电) 才吸
            plan = pl_eff
            dv = pv_out - plan
            cn = cc = d = 0.0
            dis_ok = not (prm['block_dis_in_curt'] and curt > prm['curt_eps'])
            if dv < -prm.get('track_db', 0.5) and dis_ok:
                d = -dv
                if strategy == 'track_thr' and (data['price'][t] + prm['mech'] + g_u[t] * prm['kh_price']) * prm['eta_c'] * prm['eta_d']                         < prm['curt_threshold'] * 1000.0:
                    d = 0.0
            elif dv > prm.get('track_db', 0.5):
                cn = dv
                if strategy == 'track_thr' and data['price'][t] > g_o[t] * prm['kh_price']:
                    cn = 0.0
            if curt > 1e-9:
                cc = max(0.0, prm['P'] - cn)
            cn, cc, d = _clip(cn, cc, d, soc, pv_out, curt, prm)
        elif strategy == 'hist':
            s = data['stor_hist'][t]
            cn, cc, d = (0.0, 0.0, s) if s >= 0 else (-s, 0.0, 0.0)
            plan = pl_eff + s
        else:
            plan = pl_eff + dec['decl'][t]
            want = (dec['cn'][t], dec['cc'][t], dec['d'][t])
            if strategy == 'rule':
                cn, cc, d = _clip(*want, soc, pv_out, curt, prm)
                a0 = pv_out - cn + d
                if st.pair_open(t) and st.short[t - 1] and plan > 0.1 * prm['cap'] \
                        and a0 < (1 - prm['theta']) * plan:
                    need = (1 - prm['theta']) * plan * 1.001 - a0
                    red = min(cn, need); cn -= red; need -= red
                    d = d + need
                cn, cc, d = _clip(cn, cc, d, soc, pv_out, curt, prm)
            elif strategy == 'mpc' and prm['mpc_hours'][0] <= hours[t] < prm['mpc_hours'][1]:
                r = mpc_step(t, st, soc, data, dec, prm, prm['cyc_cap'] - dis_day)
                if r is None:
                    fails += 1; r = want
                cn, cc, d = _clip(*r, soc, pv_out, curt, prm)
            else:
                cn, cc, d = _clip(*want, soc, pv_out, curt, prm)
        if prm.get('plan_bound') and strategy not in ('none', 'hist'):   # 出力上限 (if/elif 链之后统一兜底)
            bd = data['bound'][t] if data.get('bound') is not None else pl_eff
            d = min(d, max(0.0, bd - pv_out + cn))
        if prm['daily_one_cycle'] and strategy not in ('none', 'hist'):
            d = min(d, max(0.0, prm['cyc_cap'] - dis_day) / DT)
        dis_day += d * DT
        a = pv_out - cn + d
        if strategy != 'hist':
            soc = soc + (cn + cc) * prm['eta_c'] * DT - d / prm['eta_d'] * DT
        st.end(t, plan, a)
        dev = a - plan
        exc = max(0.0, abs(dev) - max(BAND_PCT * abs(plan), 1.0))
        kh = 0.0 if ex[t] else exc * (g_o[t] if dev > 0 else g_u[t]) * DT * prm['kh_price']
        for k, v in (('a', a), ('p', plan), ('pv_out', pv_out), ('pl_eff', pl_eff), ('cn', cn), ('cc', cc), ('d', d), ('soc', soc),
                     ('lost', data['pv_act'][t] - pv_out), ('kh', kh)):
            rec[k][t] = v
        if verbose and t % 960 == 0:
            print(f'    {strategy} {t}/{n}')
    rec.update(trig=st.trig.copy(), dp=st.dp.copy(), stage=st.stage.copy(), short=st.short.copy(), fails=fails)
    return rec


def summarize(rec, data, prm, days):
    f = 30.0 / days
    val = data['price'] + prm['mech']
    rev = float((rec['a'] * val).sum() * DT)
    kh = float(rec['kh'].sum())
    dis = float(rec['d'].sum() * DT)
    pvd = rec['pv_out'] - rec['pl_eff']                       # 光伏自身偏差
    comb = rec['a'] - rec['p']                                # 合功率偏差
    viol = np.maximum(0.0, np.minimum(0.0, pvd) - comb) + np.maximum(0.0, comb - np.maximum(0.0, pvd))
    return {
        '储能制造偏差MWh/月': round(float(viol.sum() * DT) * f, 2),
        '触发次数/月': round(rec['trig'].sum() * f, 1),
        '受压降小时/月': round(((rec['dp'] > 0).sum()) * DT * f, 1),
        '新能源少发MWh/月': round(float(np.clip(rec['lost'], 0, None).sum() * DT) * f, 1),
        '充弃电MWh/月': round(float(rec['cc'].sum() * DT) * f, 1),
        '放电MWh/月': round(dis * f, 1),
        '年循环(模板口径)': round(dis / (prm['E'] * prm['dod'] * prm['eta_d']) * 365 / days, 1),
        '上网收入万元/月': round(rev * f / 1e4, 2),
        '偏差考核万元/月': round(kh * f / 1e4, 2),
        '净收入万元/月': round((rev - kh) * f / 1e4, 2),
        'MPC求解失败': int(rec.get('fails', 0)),
    }


def storage_value(rec, rec_none, data, prm, days):
    """储能相对无储能的收益拆分与折算 (万元/月).
    套利 = 储能 (放电 − 转移充电) × (电价 + 机制补差)
    偏差相关 = 新能源少被压降的上网收入 + 偏差考核减少
    折算后 = (套利 × arb_capture + 偏差相关 × kh_capture) × share"""
    f = 30.0 / days / 1e4
    val = data['price'] + prm['mech']
    arb = float(((rec['d'] - rec['cn']) * val).sum() * DT) * f
    comp = float(((rec['pv_out'] - rec_none['pv_out']) * val).sum() * DT) * f
    khg = float(rec_none['kh'].sum() - rec['kh'].sum()) * f
    dev = comp + khg
    adj = (arb * prm['arb_capture'] + dev * prm['kh_capture']) * prm['share']
    return {'电能量套利': round(arb, 2), '少被压降': round(comp, 2), '考核减少': round(khg, 2),
            '偏差相关小计': round(dev, 2), '未折算合计': round(arb + dev, 2),
            f'折算后(套利×{prm["arb_capture"]}+偏差×{prm["kh_capture"]})×分成{prm["share"]}': round(adj, 2)}
