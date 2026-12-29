# -*- coding: utf-8 -*-
"""3 个策略对照: oracle / day_ahead / mpc.

oracle:    用真实价 跑整日 LP (理论上限)
day_ahead: 用 L0 (D-1 预测) 跑整日 LP, 真实价格算实际收益
mpc:       每 slot 用 L1 (含已观察) 重解, 真实价算实际收益
"""
from __future__ import annotations
from dataclasses import dataclass
import numpy as np
import pandas as pd
from .lp import day_ahead_plan, mpc_step, multi_horizon_plan, make_cycle_anchors

_SLOTS_PER_DAY = 96


@dataclass
class StorageParams:
    cap_kwh: float       = 200_000.0
    p_rated_kw: float    = 50_000.0
    DOD: float           = 0.95
    CHG_EFF: float       = 0.92
    DIS_EFF: float       = 0.92
    dt_hours: float      = 0.25
    decision_lag: int    = 3
    soc_init_mode: str   = 'soc_min'   # 'soc_min' | 'carry'
    # 价差门槛 (元/kWh): LP 选 chg_n > 0 ⇔ η_rt × 放电价 − 节点价 > threshold
    #   主项目语义 A 情景=0, B 情景=0.20. chg_n 付门槛, 弃电免费充 chg_c 不付.
    threshold: float     = 0.0
    # 同一 slot 禁止同时充放 (MILP 互斥). 默认 True 与主项目对齐.
    #   实测线性套利下 LP 本就不会同时充放, 设 False 结果一致但更快 (大回测可关).
    forbid_simul: bool   = True
    # 弃电价差下限 (元/kWh): chg_c 虚拟成本. 0 = 弃电免费充无门槛.
    #   >0 → 仅当 η_rt×放电价 ≥ 此值才充弃电
    curt_threshold: float = 0.0

    def initial_soc(self, prev_soc_end=None):
        if self.soc_init_mode == 'carry' and prev_soc_end is not None:
            return float(prev_soc_end)
        return (1 - self.DOD) / 2 * self.cap_kwh    # soc_min


def _actual_revenue(chg_kw, dis_kw, real_prices, dt):
    return float(((dis_kw - chg_kw) * real_prices * dt).sum())


def _apply_exec_block(chg_n_plan, chg_c_plan, dis_plan, soc_init,
                       block_mask, params):
    """执行层 reality 应用 (方案 B): 真实弃电时段禁放, 放不出的电留 SOC.

    逐 slot:
      - block_mask[t]=True (真实弃电禁放) → dis[t]=0, 能量留电池 (SoC 不降)
      - SoC 守界 [soc_min, soc_max]:
          放电不能让 SoC < soc_min;
          充电超 soc_max 时先削 chg_n(付费) 再削 chg_c(免费) — 付费的先放弃
    返回 (chg_n_a, chg_c_a, dis_a, soc_trace, blocked_dis_kwh)
    block_mask=None → 无禁放, 仅做 SoC 守界 (= 老行为 + 守界保护)
    """
    T = len(dis_plan)
    soc_min = (1 - params.DOD) / 2 * params.cap_kwh
    soc_max = (1 + params.DOD) / 2 * params.cap_kwh
    dt, ec, ed = params.dt_hours, params.CHG_EFF, params.DIS_EFF
    cn = np.array(chg_n_plan, dtype=float)
    cc = np.array(chg_c_plan, dtype=float)
    da = np.array(dis_plan,   dtype=float)
    soc = np.zeros(T)
    s = float(soc_init)
    blocked = 0.0
    for t in range(T):
        d = da[t]
        # ① 真实弃电禁放 → 能量留存
        if block_mask is not None and t < len(block_mask) and block_mask[t] and d > 1e-9:
            blocked += d * dt
            d = 0.0
        # ② 放电守 soc_min
        max_d = max(0.0, (s - soc_min) * ed / dt)
        if d > max_d:
            d = max_d
        # ③ 充电守 soc_max: 超了先削付费 chg_n, 再削免费 chg_c
        max_c = max(0.0, (soc_max - s) / ec / dt)
        tot_c = cn[t] + cc[t]
        if tot_c > max_c:
            over = tot_c - max_c
            cut_n = min(cn[t], over); cn[t] -= cut_n; over -= cut_n
            if over > 1e-12:
                cc[t] = max(0.0, cc[t] - over)
        s += ((cn[t] + cc[t]) * ec - d / ed) * dt
        da[t] = d
        soc[t] = s
    return cn, cc, da, soc, blocked


def run_oracle_one_day(real_prices_96, params: StorageParams,
                       soc_init=None) -> dict:
    """Oracle: 用真实价 LP (理论上限)."""
    soc0 = params.initial_soc(soc_init)
    plan = day_ahead_plan(
        real_prices_96, soc0, params.cap_kwh, params.p_rated_kw,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours, daily_one_cycle=True,
    )
    return {
        'chg_kw':  plan['chg_kw'],
        'dis_kw':  plan['dis_kw'],
        'soc_kwh': plan['soc_kwh'],
        'revenue': _actual_revenue(plan['chg_kw'], plan['dis_kw'],
                                    real_prices_96, params.dt_hours),
        'status':  plan['status'],
    }


def run_day_ahead_one_day(real_prices_96, l0_prices_96,
                           params: StorageParams, soc_init=None) -> dict:
    """Day-ahead: 用 L0 跑 LP (规划), 真实价算收益."""
    soc0 = params.initial_soc(soc_init)
    plan = day_ahead_plan(
        l0_prices_96, soc0, params.cap_kwh, params.p_rated_kw,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours, daily_one_cycle=True,
    )
    # 用规划 dispatch 作为实际执行
    return {
        'chg_kw':  plan['chg_kw'],
        'dis_kw':  plan['dis_kw'],
        'soc_kwh': plan['soc_kwh'],
        'revenue': _actual_revenue(plan['chg_kw'], plan['dis_kw'],
                                    real_prices_96, params.dt_hours),
        'status':  plan['status'],
    }


def run_mpc_one_day(real_prices_96, predictor, date,
                    params: StorageParams, soc_init=None) -> dict:
    """MPC: 每 slot 用 L1 重解, 取 plan[0] 执行."""
    soc0 = params.initial_soc(soc_init)
    T = _SLOTS_PER_DAY
    chg_arr = np.zeros(T); dis_arr = np.zeros(T); soc_arr = np.zeros(T)

    # 初始 committed: 前 lag 步用 0 (冷启动) — 实际部署时由日前规划提供
    committed = [{'chg_kw': 0.0, 'dis_kw': 0.0}
                  for _ in range(params.decision_lag)]
    soc_cur = soc0
    daily_dis_so_far = 0.0

    lag = params.decision_lag
    for t in range(T):
        # observed: slots 0..t-1 的真实价
        obs = real_prices_96[:t] if t > 0 else None
        full_l1 = predictor.forecast_l1(date, t, observed_prices_today=obs)
        # LP 窗口从 t+lag 开始, 到当日末尾
        start = min(t + lag, T)
        window = full_l1[start:T] if start < T else np.array([])
        if len(window) == 0:
            # 已无后续 slot, committed 直接执行
            next_act = {'chg_kw': 0.0, 'dis_kw': 0.0}
        else:
            try:
                res = mpc_step(
                    t_now_in_day=t, soc_now_kwh=soc_cur,
                    committed_actions=committed,
                    daily_dis_so_far_kwh=daily_dis_so_far,
                    price_forecast=window,
                    cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
                    DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
                    dt_hours=params.dt_hours, decision_lag=lag,
                )
                next_act = res['next_action']
            except Exception:
                next_act = {'chg_kw': 0.0, 'dis_kw': 0.0}

        # 执行 committed[0] (即 slot t 的动作)
        a = committed[0]
        chg_arr[t] = a['chg_kw']; dis_arr[t] = a['dis_kw']
        soc_cur += (a['chg_kw'] * params.CHG_EFF
                    - a['dis_kw'] / params.DIS_EFF) * params.dt_hours
        soc_arr[t] = soc_cur
        daily_dis_so_far += a['dis_kw'] * params.dt_hours

        # 滚动: 弹出 committed[0], 入新 next_act
        committed.pop(0)
        committed.append(next_act)

    return {
        'chg_kw':  chg_arr,
        'dis_kw':  dis_arr,
        'soc_kwh': soc_arr,
        'revenue': _actual_revenue(chg_arr, dis_arr, real_prices_96,
                                    params.dt_hours),
        'status':  'Optimal',
    }


# ════════════════════════════════════════════════════════════
# v2 策略组: 跨天 SoC 严格传递 + 双视野 (日前 + 日内可选)
# 设计原则:
#   - 所有策略接受 soc_init_kwh (来自调用方的 真实末 SoC), 严格继承
#   - 返回 'soc_end' 作为下一日 chain 起点
#   - revenue 永远用真实价计算 (实际收益, 非 LP 自评)
#   - daily_cycle 跨天通过 daily_cycle_anchors 切段, 不依赖 daily_dis_cap
# ════════════════════════════════════════════════════════════

def _exec_actions_get_soc_trace(chg_kw, dis_kw, soc_init, params):
    """按 commit 的 chg/dis 序列前推 SoC, 返回 SoC trace (长度 = T)."""
    T = len(chg_kw)
    soc = np.zeros(T)
    s = float(soc_init)
    for t in range(T):
        s += (chg_kw[t] * params.CHG_EFF - dis_kw[t] / params.DIS_EFF) * params.dt_hours
        soc[t] = s
    return soc


def _gather_curt_pv(predictor,
                     dates_in_order: list,
                     params: StorageParams,
                     pv_storage_integrated: bool) -> tuple:
    """从 predictor 拿 curt + pv 数组按 date 顺序拼接.
    pv_storage_integrated=False 或数据缺 → 返回 (None, None) (= 老行为).
    """
    if not pv_storage_integrated:
        return None, None
    if not (getattr(predictor, 'has_curt_data', False)
            and getattr(predictor, 'has_pv_data', False)):
        return None, None
    curt_chunks = []
    pv_chunks   = []
    for d in dates_in_order:
        c = predictor.real_curt(d)
        p = predictor.real_pv(d)
        if c is None or p is None:
            return None, None
        curt_chunks.append(c)
        pv_chunks.append(p)
    return np.concatenate(curt_chunks), np.concatenate(pv_chunks)


def _gather_dis_prices(predictor, dates_in_order: list,
                        pv_storage_integrated: bool):
    """拼接逐 slot 放电价 (含 -1 禁放标记), 给规划 LP 的 block_during_curt 用.
    pv_storage_integrated=False 或无 dis_price 列 → None (LP 退回 price 双用)."""
    if not pv_storage_integrated:
        return None
    if not getattr(predictor, 'has_dis_price_data', False):
        return None
    chunks = [predictor.real_dis_prices(d) for d in dates_in_order]
    return np.concatenate(chunks)


def run_pure_da_one_day(forecast_date,
                         predictor,
                         real_prices_96,
                         params: StorageParams,
                         soc_init_kwh: float,
                         pv_storage_integrated: bool = False) -> dict:
    """纯日前: D 傍晚 (forecast_date=D) 看 D+1 + D+2 整段 (192 slot) LP,
    取前 96 slot 作为 D+1 执行. SoC 严格继承 soc_init_kwh.

    pv_storage_integrated=True → 光储一体模式:
      - LP 用 real curt + real pv (D+1 + D+2)
      - 开 allow_chg_curt + block_during_curt
      - 注意: 这里给 pure_da "完美 curt 预知", 是简化, curt 预测难, 暂用 real 顶
    """
    fc = predictor.da_forecast(forecast_date)
    if 'd_plus_2' not in fc:
        prices = fc['d_plus_1']
        date_list = [pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)]
    else:
        prices = np.concatenate([fc['d_plus_1'], fc['d_plus_2']])
        d1 = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
        d2 = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=2)
        date_list = [d1, d2]
    curt_arr, pv_arr = _gather_curt_pv(predictor, date_list, params, pv_storage_integrated)
    dis_arr = _gather_dis_prices(predictor, date_list, pv_storage_integrated)

    # ⚠ 数据泄露修复: 放电收益价必须用**预测** (prices), 真实放电价 dis_arr 只贡献 -1 禁放掩码.
    #   否则 LP 目标 = max Σ dis·(真实放电价) → 放电侧偷看未来真实峰段 → 达成率虚高到 99%.
    if dis_arr is not None:
        dis_fc = prices.copy()
        dis_fc[np.asarray(dis_arr, dtype=float) < 0] = -1.0   # 保留真实弃电禁放掩码
    else:
        dis_fc = None

    plan = multi_horizon_plan(
        prices=prices,
        soc_init_kwh=soc_init_kwh,
        cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
        start_slot_in_day=0,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours,
        daily_one_cycle=(not pv_storage_integrated),     # Mode A → no daily cycle
        threshold=params.threshold,
        forbid_simul=params.forbid_simul,
        curt_threshold=params.curt_threshold,
        curt_kw=curt_arr, pv_actual_kw=pv_arr, dis_prices=dis_fc,
        allow_chg_curt=pv_storage_integrated,
        block_during_curt=pv_storage_integrated,
    )

    # 只取前 96 slot 作为 D+1 实际执行
    chg_n = plan['chg_nonc_kw'][:_SLOTS_PER_DAY]
    chg_c = plan['chg_curt_kw'][:_SLOTS_PER_DAY]
    dis   = plan['dis_kw'][:_SLOTS_PER_DAY]
    # —— 执行层: 真实弃电禁放 + 留电 (方案 B) ——
    exec_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
    block_mask = predictor.real_block_mask(exec_date) if pv_storage_integrated else None
    chg_n, chg_c, dis, soc, blocked = _apply_exec_block(
        chg_n, chg_c, dis, soc_init_kwh, block_mask, params)
    chg = chg_n + chg_c
    # 实际收益: 只扣 chg_n × real_price (chg_c 免费)
    revenue = float(((dis - chg_n) * real_prices_96 * params.dt_hours).sum())
    return {
        'chg_kw':         chg,
        'chg_nonc_kw':    chg_n,
        'chg_curt_kw':    chg_c,
        'dis_kw':         dis,
        'soc_kwh':        soc,
        'soc_end':        float(soc[-1]),
        'revenue':        revenue,
        'blocked_dis_kwh': blocked,
        'status':         plan['status'],
        'solve_ms':       plan['solve_ms'],
    }


def run_da_intraday_one_day(forecast_date,
                              predictor,
                              real_prices_96,
                              params: StorageParams,
                              soc_init_kwh: float,
                              intraday_horizon: int = 8,
                              pv_storage_integrated: bool = False) -> dict:
    """日前 + 日内: D 傍晚日前规划当骨架, D+1 当天每 slot 用日内预出清覆盖前 N slot.

    pv_storage_integrated=True → 光储一体: LP 用 real curt + real pv,
                                 开 allow_chg_curt + block_during_curt.
    """
    lag = params.decision_lag
    fc = predictor.da_forecast(forecast_date)
    da_d1 = fc['d_plus_1']                          # np[96]
    da_d2 = fc.get('d_plus_2', np.zeros(_SLOTS_PER_DAY))

    # 光储一体: 预备 real curt + pv + dis_price (D+1 + D+2 拼接)
    d1_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
    d2_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=2)
    full_curt, full_pv = _gather_curt_pv(predictor, [d1_date, d2_date],
                                          params, pv_storage_integrated)
    full_dis = _gather_dis_prices(predictor, [d1_date, d2_date], pv_storage_integrated)
    # 执行日 (D+1) 真实禁放掩码 — 逐 slot 执行时用
    block_mask = predictor.real_block_mask(d1_date) if pv_storage_integrated else None
    soc_min = (1 - params.DOD) / 2 * params.cap_kwh
    soc_max = (1 + params.DOD) / 2 * params.cap_kwh

    # ⚠ 数据泄露修复 (同 pure_da): 日前骨架 init_plan 的放电收益价用**预测** da_d1/da_d2,
    #   真实放电价 full_dis 只贡献 -1 禁放掩码. (日内滚动 mpc_step 用 price_forecast, 本就干净)
    if full_dis is not None:
        dis_fc_init = np.concatenate([da_d1, da_d2]).copy()
        dis_fc_init[np.asarray(full_dis, dtype=float) < 0] = -1.0
    else:
        dis_fc_init = None

    # —— Step 1: 日前 192 slot LP, 用前 lag 个 slot 初始化 committed_queue ——
    init_plan = multi_horizon_plan(
        prices=np.concatenate([da_d1, da_d2]),
        soc_init_kwh=soc_init_kwh,
        cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours,
        daily_one_cycle=(not pv_storage_integrated),
        threshold=params.threshold,
        forbid_simul=params.forbid_simul,
        curt_threshold=params.curt_threshold,
        curt_kw=full_curt, pv_actual_kw=full_pv, dis_prices=dis_fc_init,
        allow_chg_curt=pv_storage_integrated,
        block_during_curt=pv_storage_integrated,
    )
    committed = [{'chg_kw': float(init_plan['chg_kw'][k]),
                  'dis_kw': float(init_plan['dis_kw'][k])}
                 for k in range(lag)]

    T = _SLOTS_PER_DAY
    chg_arr = np.zeros(T); dis_arr = np.zeros(T); soc_arr = np.zeros(T)
    chg_n_arr = np.zeros(T); chg_c_arr = np.zeros(T)
    # committed_queue 也要带 chg_n/c 分解 (revenue 算法用)
    for k in range(lag):
        committed[k]['chg_nonc_kw'] = float(init_plan['chg_nonc_kw'][k])
        committed[k]['chg_curt_kw'] = float(init_plan['chg_curt_kw'][k])
    soc_cur = float(soc_init_kwh)
    daily_dis_so_far = 0.0
    blocked_total = 0.0

    for t in range(T):
        # —— Step 2: 拼 LP 价格 horizon, LP 起点 = t+lag, 总长 = 192 - (t+lag) ——
        lp_start = t + lag
        if lp_start >= 2 * T:
            next_act = {'chg_kw': 0.0, 'dis_kw': 0.0,
                        'chg_nonc_kw': 0.0, 'chg_curt_kw': 0.0}
        else:
            H = 2 * T - lp_start
            prices_lp = np.zeros(H)
            try:
                ifc = predictor.intraday_forecast(forecast_date + pd.Timedelta(days=1),
                                                   slot_now=t,
                                                   horizon_slots=intraday_horizon)
                ifc_prices = ifc['price'].values.astype(float)
            except (KeyError, AttributeError):
                ifc_prices = None

            n_intra = max(0, t + intraday_horizon - lp_start)
            n_intra = min(n_intra, H)
            if n_intra > 0 and ifc_prices is not None:
                prices_lp[:n_intra] = ifc_prices[lag:lag + n_intra]
            elif n_intra > 0:
                _fill_from_da(prices_lp[:n_intra], lp_start, lp_start + n_intra,
                              da_d1, da_d2, T)
            tail_start = lp_start + n_intra
            if tail_start < 2 * T:
                tail_len = H - n_intra
                _fill_from_da(prices_lp[n_intra:n_intra + tail_len],
                              tail_start, tail_start + tail_len, da_d1, da_d2, T)

            # 光储一体: curt/pv 直接从 full_curt/full_pv (D+1+D+2 拼接) 切片
            curt_lp = full_curt[lp_start:lp_start + H] if full_curt is not None else None
            pv_lp   = full_pv[lp_start:lp_start + H]   if full_pv   is not None else None

            try:
                res = mpc_step(
                    t_now_in_day=t, soc_now_kwh=soc_cur,
                    committed_actions=committed,
                    daily_dis_so_far_kwh=daily_dis_so_far,
                    price_forecast=prices_lp,
                    cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
                    DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
                    dt_hours=params.dt_hours, decision_lag=lag,
                    slots_per_day=T,
                    threshold=params.threshold,
                    forbid_simul=params.forbid_simul,
                    curt_threshold=params.curt_threshold,
                    curt_forecast=curt_lp, pv_actual_forecast=pv_lp,
                    allow_chg_curt=pv_storage_integrated,
                    block_during_curt=pv_storage_integrated,
                    daily_one_cycle=(not pv_storage_integrated),
                )
                next_act = res['next_action']
            except Exception:
                next_act = {'chg_kw': 0.0, 'dis_kw': 0.0,
                            'chg_nonc_kw': 0.0, 'chg_curt_kw': 0.0}

        # —— Step 4: 执行 committed[0] — 真实弃电禁放 + 留电 + SoC 守界 ——
        a = committed[0]
        cn = a.get('chg_nonc_kw', a['chg_kw'])
        cc = a.get('chg_curt_kw', 0.0)
        d  = a['dis_kw']
        # ① 真实弃电禁放 → 留电
        if block_mask is not None and t < len(block_mask) and block_mask[t] and d > 1e-9:
            blocked_total += d * params.dt_hours
            d = 0.0
        # ② 放电守 soc_min
        max_d = max(0.0, (soc_cur - soc_min) * params.DIS_EFF / params.dt_hours)
        if d > max_d:
            d = max_d
        # ③ 充电守 soc_max (先削 chg_n, 再削 chg_c)
        max_c = max(0.0, (soc_max - soc_cur) / params.CHG_EFF / params.dt_hours)
        if cn + cc > max_c:
            over = cn + cc - max_c
            cut_n = min(cn, over); cn -= cut_n; over -= cut_n
            if over > 1e-12: cc = max(0.0, cc - over)
        chg_n_arr[t] = cn
        chg_c_arr[t] = cc
        chg_arr[t]   = cn + cc
        dis_arr[t]   = d
        soc_cur += ((cn + cc) * params.CHG_EFF - d / params.DIS_EFF) * params.dt_hours
        soc_arr[t] = soc_cur
        daily_dis_so_far += d * params.dt_hours

        # —— Step 5: 滚动队列 ——
        committed.pop(0)
        committed.append(next_act)

    # 真实收益: 只扣 chg_n × real_price (chg_c 弃电免费)
    revenue = float(((dis_arr - chg_n_arr) * real_prices_96 * params.dt_hours).sum())
    return {
        'chg_kw':      chg_arr,
        'chg_nonc_kw': chg_n_arr,
        'chg_curt_kw': chg_c_arr,
        'dis_kw':      dis_arr,
        'soc_kwh':     soc_arr,
        'soc_end':     float(soc_arr[-1]),
        'revenue':     revenue,
        'blocked_dis_kwh': blocked_total,
        'status':      'Optimal',
    }


def _fill_from_da(buf: np.ndarray,
                   start_slot: int,
                   end_slot: int,
                   da_d1: np.ndarray,
                   da_d2: np.ndarray,
                   slots_per_day: int):
    """从全局 slot 范围 [start_slot, end_slot) 抓 DA 价格填入 buf (长度 = end-start).
    全局 slot = 0..95 → D+1, 96..191 → D+2. 越界 0 兜底."""
    for i, gs in enumerate(range(start_slot, end_slot)):
        if 0 <= gs < slots_per_day:
            buf[i] = da_d1[gs]
        elif slots_per_day <= gs < 2 * slots_per_day:
            buf[i] = da_d2[gs - slots_per_day]
        else:
            buf[i] = 0.0


# ── Oracle 对应版本 ──
# 用真实价代替预测, 同样保持 SoC 严格跨天传递

def run_oracle_da_one_day(forecast_date,
                            predictor,
                            real_prices_96,
                            params: StorageParams,
                            soc_init_kwh: float,
                            pv_storage_integrated: bool = False) -> dict:
    """Oracle (DA 视角): 真实价 192 LP, commit 前 96. 假设日前 100% 准."""
    d1 = real_prices_96
    d1_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
    next_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=2)
    try:
        d2 = predictor.real_prices(next_date)
        prices = np.concatenate([d1, d2])
        date_list = [d1_date, next_date]
    except (KeyError, AttributeError):
        prices = d1
        date_list = [d1_date]
    curt_arr, pv_arr = _gather_curt_pv(predictor, date_list, params, pv_storage_integrated)
    dis_arr = _gather_dis_prices(predictor, date_list, pv_storage_integrated)

    plan = multi_horizon_plan(
        prices=prices,
        soc_init_kwh=soc_init_kwh,
        cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours,
        daily_one_cycle=(not pv_storage_integrated),
        threshold=params.threshold,
        forbid_simul=params.forbid_simul,
        curt_threshold=params.curt_threshold,
        curt_kw=curt_arr, pv_actual_kw=pv_arr, dis_prices=dis_arr,
        allow_chg_curt=pv_storage_integrated,
        block_during_curt=pv_storage_integrated,
    )
    chg_n = plan['chg_nonc_kw'][:_SLOTS_PER_DAY]
    chg_c = plan['chg_curt_kw'][:_SLOTS_PER_DAY]
    dis   = plan['dis_kw'][:_SLOTS_PER_DAY]
    exec_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
    block_mask = predictor.real_block_mask(exec_date) if pv_storage_integrated else None
    chg_n, chg_c, dis, soc, blocked = _apply_exec_block(
        chg_n, chg_c, dis, soc_init_kwh, block_mask, params)
    chg = chg_n + chg_c
    revenue = float(((dis - chg_n) * real_prices_96 * params.dt_hours).sum())
    return {
        'chg_kw':         chg,
        'chg_nonc_kw':    chg_n,
        'chg_curt_kw':    chg_c,
        'dis_kw':         dis,
        'soc_kwh':        soc,
        'soc_end':        float(soc[-1]),
        'revenue':        revenue,
        'blocked_dis_kwh': blocked,
        'status':         plan['status'],
    }


def run_oracle_intraday_one_day(forecast_date,
                                  predictor,
                                  real_prices_96,
                                  params: StorageParams,
                                  soc_init_kwh: float,
                                  intraday_horizon: int = 8,
                                  pv_storage_integrated: bool = False) -> dict:
    """Oracle (Intraday 视角): 每 slot 用真实价 (含日内 horizon 之内) + 日前 (远段) 重解.
    实际就是给 mpc_step 喂真实价当 forecast. 上限参考线: 假设日内 8 slot 预出清 100% 准."""
    lag = params.decision_lag
    fc = predictor.da_forecast(forecast_date)
    init_prices = np.concatenate([fc['d_plus_1'],
                                   fc.get('d_plus_2', np.zeros(_SLOTS_PER_DAY))])
    # 光储一体: 预备 curt + pv
    d1_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=1)
    d2_date = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=2)
    full_curt, full_pv = _gather_curt_pv(predictor, [d1_date, d2_date],
                                          params, pv_storage_integrated)
    full_dis = _gather_dis_prices(predictor, [d1_date, d2_date], pv_storage_integrated)
    block_mask = predictor.real_block_mask(d1_date) if pv_storage_integrated else None
    soc_min = (1 - params.DOD) / 2 * params.cap_kwh
    soc_max = (1 + params.DOD) / 2 * params.cap_kwh
    init_plan = multi_horizon_plan(
        prices=init_prices, soc_init_kwh=soc_init_kwh,
        cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours,
        daily_one_cycle=(not pv_storage_integrated),
        threshold=params.threshold,
        forbid_simul=params.forbid_simul,
        curt_threshold=params.curt_threshold,
        curt_kw=full_curt, pv_actual_kw=full_pv, dis_prices=full_dis,
        allow_chg_curt=pv_storage_integrated,
        block_during_curt=pv_storage_integrated,
    )
    committed = [{'chg_kw':      float(init_plan['chg_kw'][k]),
                  'chg_nonc_kw': float(init_plan['chg_nonc_kw'][k]),
                  'chg_curt_kw': float(init_plan['chg_curt_kw'][k]),
                  'dis_kw':      float(init_plan['dis_kw'][k])}
                 for k in range(lag)]

    T = _SLOTS_PER_DAY
    chg_arr = np.zeros(T); dis_arr = np.zeros(T); soc_arr = np.zeros(T)
    chg_n_arr = np.zeros(T); chg_c_arr = np.zeros(T)
    soc_cur = float(soc_init_kwh)
    daily_dis_so_far = 0.0
    blocked_total = 0.0

    next_d = pd.Timestamp(forecast_date).normalize() + pd.Timedelta(days=2)
    try:
        real_d2 = predictor.real_prices(next_d)
    except (KeyError, AttributeError):
        real_d2 = np.zeros(T)
    real_global = np.concatenate([real_prices_96, real_d2])

    for t in range(T):
        lp_start = t + lag
        if lp_start >= 2 * T:
            next_act = {'chg_kw': 0.0, 'dis_kw': 0.0,
                        'chg_nonc_kw': 0.0, 'chg_curt_kw': 0.0}
        else:
            H = 2 * T - lp_start
            prices_lp = np.zeros(H)
            n_intra = max(0, t + intraday_horizon - lp_start)
            n_intra = min(n_intra, H)
            if n_intra > 0:
                prices_lp[:n_intra] = real_global[lp_start:lp_start + n_intra]
            tail_start = lp_start + n_intra
            tail_len = H - n_intra
            if tail_len > 0:
                _fill_from_da(prices_lp[n_intra:n_intra + tail_len],
                              tail_start, tail_start + tail_len,
                              fc['d_plus_1'],
                              fc.get('d_plus_2', np.zeros(T)), T)
            curt_lp = full_curt[lp_start:lp_start + H] if full_curt is not None else None
            pv_lp   = full_pv[lp_start:lp_start + H]   if full_pv   is not None else None
            try:
                res = mpc_step(
                    t_now_in_day=t, soc_now_kwh=soc_cur,
                    committed_actions=committed,
                    daily_dis_so_far_kwh=daily_dis_so_far,
                    price_forecast=prices_lp,
                    cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
                    DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
                    dt_hours=params.dt_hours, decision_lag=lag,
                    slots_per_day=T,
                    threshold=params.threshold,
                    forbid_simul=params.forbid_simul,
                    curt_threshold=params.curt_threshold,
                    curt_forecast=curt_lp, pv_actual_forecast=pv_lp,
                    allow_chg_curt=pv_storage_integrated,
                    block_during_curt=pv_storage_integrated,
                    daily_one_cycle=(not pv_storage_integrated),
                )
                next_act = res['next_action']
            except Exception:
                next_act = {'chg_kw': 0.0, 'dis_kw': 0.0,
                            'chg_nonc_kw': 0.0, 'chg_curt_kw': 0.0}

        # 执行 committed[0] — 真实弃电禁放 + 留电 + SoC 守界
        a = committed[0]
        cn = a.get('chg_nonc_kw', a['chg_kw'])
        cc = a.get('chg_curt_kw', 0.0)
        d  = a['dis_kw']
        if block_mask is not None and t < len(block_mask) and block_mask[t] and d > 1e-9:
            blocked_total += d * params.dt_hours
            d = 0.0
        max_d = max(0.0, (soc_cur - soc_min) * params.DIS_EFF / params.dt_hours)
        if d > max_d:
            d = max_d
        max_c = max(0.0, (soc_max - soc_cur) / params.CHG_EFF / params.dt_hours)
        if cn + cc > max_c:
            over = cn + cc - max_c
            cut_n = min(cn, over); cn -= cut_n; over -= cut_n
            if over > 1e-12: cc = max(0.0, cc - over)
        chg_n_arr[t] = cn
        chg_c_arr[t] = cc
        chg_arr[t]   = cn + cc
        dis_arr[t]   = d
        soc_cur += ((cn + cc) * params.CHG_EFF - d / params.DIS_EFF) * params.dt_hours
        soc_arr[t] = soc_cur
        daily_dis_so_far += d * params.dt_hours
        committed.pop(0)
        committed.append(next_act)

    # 真实收益: 只扣 chg_n × real_price (chg_c 弃电免费)
    revenue = float(((dis_arr - chg_n_arr) * real_prices_96 * params.dt_hours).sum())
    return {
        'chg_kw':      chg_arr,
        'chg_nonc_kw': chg_n_arr,
        'chg_curt_kw': chg_c_arr,
        'dis_kw':      dis_arr,
        'soc_kwh':     soc_arr,
        'soc_end':     float(soc_arr[-1]),
        'revenue':     revenue,
        'blocked_dis_kwh': blocked_total,
        'status':  'Optimal',
    }
