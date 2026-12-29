# -*- coding: utf-8 -*-
"""MPC LP 内核 (薄包装, 复用 core_lp._solve_block_lp).

两个对外函数:
  day_ahead_plan(...)  - 整日 96 slot 一次性 LP, 给 D-1 日前调度规划
  mpc_step(...)        - 单步重解, 给 SCADA/BMS 每 15min 调用

复用 model.core_lp._solve_block_lp 的好处:
  1. SOC/功率/弃电时段约束等业务逻辑跟主项目一致
  2. PR-1 已加 daily_cycle_anchors 支持任意起点窗口
  3. dt_hours 参数化 (15min → 0.25)
"""
from __future__ import annotations
import os
import sys
import time
from pathlib import Path
from typing import Optional

import numpy as np

# 复用主项目 core_lp (PR-1 patched)
_SRC = Path(__file__).resolve().parents[2]
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from core_lp import _solve_block_lp, charge_price   # noqa: E402

_SLOTS_PER_DAY = 96   # 15min × 96 = 24h


def _soc_bounds(cap_kwh: float, DOD: float) -> tuple:
    """跟 core_lp.run_one_point 对齐: 居中区间 [5%, 95%]"""
    soc_min = (1 - DOD) / 2 * cap_kwh
    soc_max = (1 + DOD) / 2 * cap_kwh
    return soc_min, soc_max


def make_cycle_anchors(start_slot_in_day: int,
                       horizon: int,
                       already_today_kwh: float = 0.0,
                       cap_per_day_kwh: Optional[float] = None,
                       slots_per_day: int = _SLOTS_PER_DAY) -> list:
    """构造 daily_cycle_anchors, 让 LP 在跨天 horizon 内每天独立 1 cap.

    Args:
      start_slot_in_day:  LP 第 1 个 slot 在"当天"的位置 (0..slots_per_day-1)
      horizon:            LP 总长度 (slot 数), 可跨天
      already_today_kwh:  LP 起点前, 今天已实际放电 (kWh)
      cap_per_day_kwh:    每日 cap (kWh). None = 1 个 cap 全部留给 LP 自适应
      slots_per_day:      默认 96

    Returns:
      list of (lp_start, lp_end, already_kwh)  -- _solve_block_lp 用的 anchors

    举例: start=80 (D+1 晚 8 点), horizon=48 (跨进 D+2 早 8 点)
      anchors = [(0, 16, already_today), (16, 48, 0)]
      意思: LP 第 [0,16) slot 还是今天 (剩 16 slot), 今日 cap 已用 already_today
            LP 第 [16,48) slot 进入 D+2, 全新 cap 0 起算
    """
    anchors = []
    cursor = 0
    today_remaining = slots_per_day - start_slot_in_day
    if today_remaining > 0:
        end = min(today_remaining, horizon)
        anchors.append((cursor, end, float(already_today_kwh)))
        cursor = end
    while cursor + slots_per_day <= horizon:
        anchors.append((cursor, cursor + slots_per_day, 0.0))
        cursor += slots_per_day
    if cursor < horizon:
        anchors.append((cursor, horizon, 0.0))
    return anchors


def multi_horizon_plan(
    prices: np.ndarray,
    soc_init_kwh: float,
    cap_kwh: float,
    p_rated_kw: float,
    start_slot_in_day: int = 0,
    already_today_kwh: float = 0.0,
    DOD: float = 0.95,
    CHG_EFF: float = 0.92,
    DIS_EFF: float = 0.92,
    dt_hours: float = 0.25,
    daily_one_cycle: bool = True,
    slots_per_day: int = _SLOTS_PER_DAY,
    threshold: float = 0.0,                        # 价差门槛 (元/kWh). chg_n 付门槛, chg_c 不付.
                                                    # 主项目 A 情景=0, B 情景=0.20
    forbid_simul: bool = True,                     # True = 同一 slot 禁止同时充放 (MILP 互斥)
    curt_threshold: float = 0.0,                   # 弃电价差下限 (元/kWh): chg_c 虚拟成本
    # ── 光储一体扩展 (2026-06 新增, 默认不开 = 老行为) ──
    curt_kw: Optional[np.ndarray] = None,         # 弃电量 (kW), 与 prices 等长. None = 全 0
    pv_actual_kw: Optional[np.ndarray] = None,    # 风光实发 (kW), 与 prices 等长. None = p_rated
    allow_chg_curt: bool = False,                  # True = 开启 chg_c 通道 (蹭弃电免费充)
    block_during_curt: bool = False,               # True = 弃电时段禁放 (主项目 Mode A 语义)
    dis_prices: Optional[np.ndarray] = None,       # 放电价 (元/kWh). None = 用 prices 双用.
                                                    # 可含 -1 标记禁放, can_dis 从此推导
    inject_cap_kw: Optional[float] = None,         # 并网上限 (kW). 风光实发+dis ≤ inject_cap_kw.
                                                    # None=无约束. 主项目内置 1.1 × max(实发)
) -> dict:
    """通用 LP 包装 — 接受任意 horizon, 自动按日切 daily_cycle_anchors.

    日前 192 slot:    start_slot_in_day=0, horizon=192 → 切成 [0,96) [96,192)
    全期 N×96 slot:   start_slot_in_day=0, horizon=N×96 → 切 N 段
    日内 t+lag 起:    start_slot_in_day=t+lag, horizon=任意 → 接 mpc_step 同款逻辑
    """
    prices = np.asarray(prices, dtype=float)
    H = len(prices)
    if H == 0:
        raise ValueError('multi_horizon_plan: prices 不能为空')

    soc_min, soc_max = _soc_bounds(cap_kwh, DOD)
    soc_init_kwh = float(max(soc_min, min(soc_max, soc_init_kwh)))

    # —— 价格预处理: 跟主项目 solve_month_lp 对齐 ——
    # chg_price = prices (节点价/售电价); dis_price = dis_prices or prices (储能售电价)
    # can_dis 从 dis_prices 推 (含 -1 禁放标记); 放电价裁负到 0(负价时段已禁放); 充电价负值按原值(负价充电即有收益)
    dp = np.asarray(dis_prices, dtype=float) if dis_prices is not None else prices.copy()
    if len(dp) != H:
        raise ValueError(f'dis_prices 长度需 = prices ({H})')
    can_dis = (dp >= 0).astype(float)
    p_pv  = charge_price(prices)
    p_ess = np.maximum(dp,     0.0)
    # 光储一体扩展: 接 curt + pv. None 时退化为老行为 (curt=0, pv=p_rated)
    curt = (np.asarray(curt_kw, dtype=float)
            if curt_kw is not None else np.zeros(H))
    pv   = (np.asarray(pv_actual_kw, dtype=float)
            if pv_actual_kw is not None else np.full(H, p_rated_kw))
    if len(curt) != H or len(pv) != H:
        raise ValueError(f'curt_kw/pv_actual_kw 长度需 = prices ({H})')

    if daily_one_cycle:
        anchors = make_cycle_anchors(
            start_slot_in_day=start_slot_in_day,
            horizon=H,
            already_today_kwh=already_today_kwh,
            slots_per_day=slots_per_day,
        )
        daily_dis_cap = None
    else:
        anchors = None
        daily_dis_cap = None

    t0 = time.time()
    res = _solve_block_lp(
        p_pv, p_ess, can_dis, curt, pv,
        cap_kwh, p_rated_kw, threshold=float(threshold),
        CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
        soc_min=soc_min, soc_max=soc_max,
        block_during_curt=block_during_curt, forbid_simul=forbid_simul,
        daily_dis_cap=daily_dis_cap,
        soc_init=soc_init_kwh, soc_end_eq_init=False,
        allow_chg_curt=allow_chg_curt,
        allow_chg_nonc=True,
        dt_hours=dt_hours,
        daily_cycle_anchors=anchors,
        inject_cap_kw=inject_cap_kw,
        curt_threshold=float(curt_threshold),
    )
    solve_ms = int((time.time() - t0) * 1000)

    chg_n  = res['chg_nonc_kw'].astype(float)
    chg_c  = res['chg_curt_kw'].astype(float)
    chg_kw = chg_n + chg_c                                 # 总充 = 市场充 + 弃电免费充
    dis_kw = res['discharge_kw'].astype(float)
    soc    = res['soc_kwh'].astype(float)
    # 收益: dis × p_ess - chg_n × p_pv (chg_c 弃电免费, 不入成本)
    revenue_planned = float(((dis_kw * p_ess - chg_n * p_pv) * dt_hours).sum())

    return {
        'chg_kw':     chg_kw,               # 总充 (用于 SoC 累加)
        'chg_nonc_kw': chg_n,                # 付钱市场充
        'chg_curt_kw': chg_c,                # 蹭弃电免费充
        'dis_kw':     dis_kw,
        'soc_kwh':    soc,
        'revenue':    revenue_planned,
        'status':     'Optimal' if soc.size > 0 else 'Error',
        'solve_ms':   solve_ms,
        'anchors':    anchors,
    }


def day_ahead_plan(
    prices_96: np.ndarray,
    soc_init_kwh: Optional[float],
    cap_kwh: float,
    p_rated_kw: float,
    DOD: float = 0.95,
    CHG_EFF: float = 0.92,
    DIS_EFF: float = 0.92,
    dt_hours: float = 0.25,
    daily_one_cycle: bool = True,
) -> dict:
    """整日 96 slot LP — 给一组逐 slot 价格 + 起始 SOC, 返回逐 slot dispatch.

    Args:
      prices_96:    长度 96 数组, 元/kWh, 同时作为充电价和放电价 (套利).
      soc_init_kwh: 起始 SOC. None = LP 自由选 (闭环模式).
      cap_kwh:      储能容量 kWh
      p_rated_kw:   额定功率 kW
      DOD, CHG_EFF, DIS_EFF, dt_hours: 标准参数
      daily_one_cycle: 每天总放电 ≤ cap·DOD·η (1 等效循环)

    Returns:
      {
        'chg_kw':   np.ndarray[96],
        'dis_kw':   np.ndarray[96],
        'soc_kwh':  np.ndarray[96],
        'revenue':  float,   # 自评 = Σ(dis-chg) × price × dt
        'status':   'Optimal' | ...,
        'solve_ms': int,
      }
    """
    T = len(prices_96)
    if T != _SLOTS_PER_DAY:
        raise ValueError(f'day_ahead_plan 需要 96 slot, 实际 {T}')

    soc_min, soc_max = _soc_bounds(cap_kwh, DOD)
    prices = np.asarray(prices_96, dtype=float)
    # MPC 套利场景: 没有 PV/弃电, 充放都按节点价
    can_dis = np.ones(T)
    p_pv = prices.copy()           # 充电付节点价
    p_ess = prices.copy()           # 放电收节点价
    curt = np.zeros(T)              # 无弃电
    pv   = np.full(T, p_rated_kw)   # chg_n 上限 = 额定功率

    daily_dis_cap_kwh = cap_kwh * DOD * DIS_EFF if daily_one_cycle else None

    t0 = time.time()
    res = _solve_block_lp(
        p_pv, p_ess, can_dis, curt, pv,
        cap_kwh, p_rated_kw, threshold=0.0,
        CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
        soc_min=soc_min, soc_max=soc_max,
        block_during_curt=False, forbid_simul=False,
        daily_dis_cap=daily_dis_cap_kwh,
        soc_init=soc_init_kwh, soc_end_eq_init=False,
        allow_chg_curt=False,            # 套利场景没弃电通道
        allow_chg_nonc=True,
        dt_hours=dt_hours,
    )
    solve_ms = int((time.time() - t0) * 1000)

    chg_kw = res['chg_nonc_kw'].astype(float)   # 充电
    dis_kw = res['discharge_kw'].astype(float)
    soc    = res['soc_kwh'].astype(float)
    revenue = float(((dis_kw - chg_kw) * prices * dt_hours).sum())

    return {
        'chg_kw':   chg_kw,
        'dis_kw':   dis_kw,
        'soc_kwh':  soc,
        'revenue':  revenue,
        'status':   'Optimal' if soc.size > 0 else 'Error',
        'solve_ms': solve_ms,
    }


def mpc_step(
    t_now_in_day: int,
    soc_now_kwh: float,
    committed_actions: list,
    daily_dis_so_far_kwh: float,
    price_forecast: np.ndarray,
    cap_kwh: float,
    p_rated_kw: float,
    DOD: float = 0.95,
    CHG_EFF: float = 0.92,
    DIS_EFF: float = 0.92,
    dt_hours: float = 0.25,
    decision_lag: int = 3,
    slots_per_day: int = _SLOTS_PER_DAY,
    threshold: float = 0.0,                        # 价差门槛. chg_n 付门槛, chg_c 不付
    forbid_simul: bool = True,                     # 同一 slot 禁止同时充放 (MILP 互斥)
    curt_threshold: float = 0.0,                   # 弃电价差下限 (元/kWh): chg_c 虚拟成本
    # ── 光储一体扩展 (2026-06 新增, 默认不开 = 老行为) ──
    curt_forecast: Optional[np.ndarray] = None,
    pv_actual_forecast: Optional[np.ndarray] = None,
    allow_chg_curt: bool = False,
    block_during_curt: bool = False,
    daily_one_cycle: bool = True,
) -> dict:
    """MPC 单步重解.

    LP 窗口 = price_forecast 长度 H, 起点 = t_now + decision_lag.

    流程:
      1. 把 committed_actions 这 lag 步前推 SOC, 得到 LP 起点的 soc_lp_start
      2. 用 daily_cycle_anchors 处理跨天循环约束:
         - 当日剩余段 [0, today_remaining), already = daily_dis_so_far + committed_today_dis
         - 之后整日段每段 96 slot, already = 0
         - 尾巴段 already = 0
      3. 解 LP, 返回 plan[0] 作为 next_action

    Args:
      t_now_in_day:         当前在今日的 slot 索引 (0..slots_per_day-1)
      soc_now_kwh:          当前实际 SOC
      committed_actions:    长度 = decision_lag 的 list of {'chg_kw': f, 'dis_kw': f}
                            代表 slot t_now ... t_now+lag-1 的已锁定动作
      daily_dis_so_far_kwh: slots 0..t_now-1 已实际放电
      price_forecast:       长度 H, 起点 = t_now + lag, 元/kWh
      decision_lag:         决策滞后 (slot 数)

    Returns:
      {
        'next_action':       {'chg_kw': f, 'dis_kw': f},  # slot (t_now+lag) 新动作
        'projected_soc_kwh': float,                       # 执行 committed[0] 后 SOC
        'tentative_plan': {'slots': [...], 'chg_kw': [...], 'dis_kw': [...], 'soc_kwh': [...]},
        'expected_revenue':  float,
        'lp_status':         str,
        'solve_ms':          int,
      }
    """
    if len(committed_actions) != decision_lag:
        raise ValueError(
            f'committed_actions 长度 {len(committed_actions)} ≠ decision_lag {decision_lag}')

    forecast = np.asarray(price_forecast, dtype=float)
    H = len(forecast)
    if H == 0:
        raise ValueError('price_forecast 不能为空')

    lp_start_slot_in_day = t_now_in_day + decision_lag

    # Step 1: 用 committed 前推 SOC 到 LP 起点
    soc_lp_start = float(soc_now_kwh)
    committed_today_dis_kwh = 0.0
    for k in range(decision_lag):
        a = committed_actions[k]
        chg = float(a.get('chg_kw', 0.0))
        dis = float(a.get('dis_kw', 0.0))
        soc_lp_start += (chg * CHG_EFF - dis / DIS_EFF) * dt_hours
        if (t_now_in_day + k) < slots_per_day:
            committed_today_dis_kwh += dis * dt_hours

    soc_min, soc_max = _soc_bounds(cap_kwh, DOD)
    soc_lp_start = float(max(soc_min, min(soc_max, soc_lp_start)))

    # Step 2: 构造 daily_cycle_anchors
    daily_dis_cap_kwh = cap_kwh * DOD * DIS_EFF
    anchors = []
    cursor = 0
    today_remaining = slots_per_day - lp_start_slot_in_day
    if today_remaining > 0:
        end = min(today_remaining, H)
        already_today = daily_dis_so_far_kwh + committed_today_dis_kwh
        anchors.append((cursor, end, already_today))
        cursor = end
    # 后续整日
    while cursor + slots_per_day <= H:
        anchors.append((cursor, cursor + slots_per_day, 0.0))
        cursor += slots_per_day
    # 尾巴
    if cursor < H:
        anchors.append((cursor, H, 0.0))

    # Step 3: 调 LP. 价格预处理跟 multi_horizon_plan 一致
    can_dis = (forecast >= 0).astype(float)
    p_pv = charge_price(forecast)
    p_ess = np.maximum(forecast, 0.0)
    curt = (np.asarray(curt_forecast, dtype=float)
            if curt_forecast is not None else np.zeros(H))
    pv   = (np.asarray(pv_actual_forecast, dtype=float)
            if pv_actual_forecast is not None else np.full(H, p_rated_kw))
    if len(curt) != H or len(pv) != H:
        raise ValueError(f'curt_forecast/pv_actual_forecast 长度需 = price_forecast ({H})')

    # 用户传 daily_one_cycle=False (Mode A 上限) 时, 丢掉 anchors, 走整段 LP 无 cycle 约束
    use_anchors = anchors if daily_one_cycle else None

    t0 = time.time()
    res = _solve_block_lp(
        p_pv, p_ess, can_dis, curt, pv,
        cap_kwh, p_rated_kw, threshold=float(threshold),
        CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
        soc_min=soc_min, soc_max=soc_max,
        block_during_curt=block_during_curt, forbid_simul=forbid_simul,
        daily_dis_cap=None,                       # 用 anchors 接管
        curt_threshold=float(curt_threshold),
        soc_init=soc_lp_start, soc_end_eq_init=False,
        allow_chg_curt=allow_chg_curt,
        allow_chg_nonc=True,
        dt_hours=dt_hours,
        daily_cycle_anchors=use_anchors,
    )
    solve_ms = int((time.time() - t0) * 1000)

    chg_n  = res['chg_nonc_kw'].astype(float)
    chg_c  = res['chg_curt_kw'].astype(float)
    chg_kw = chg_n + chg_c
    dis_kw = res['discharge_kw'].astype(float)
    soc    = res['soc_kwh'].astype(float)

    # 执行 committed[0] 后的 SOC
    a0 = committed_actions[0]
    proj_soc = float(soc_now_kwh
                     + (float(a0.get('chg_kw', 0)) * CHG_EFF
                        - float(a0.get('dis_kw', 0)) / DIS_EFF) * dt_hours)

    # 收益: 只扣 chg_n × price (chg_c 弃电免费不入成本)
    revenue = float(((dis_kw - chg_n) * forecast * dt_hours).sum())

    next_act = {
        'chg_kw':     float(chg_kw[0]) if H > 0 else 0.0,
        'chg_nonc_kw': float(chg_n[0]) if H > 0 else 0.0,
        'chg_curt_kw': float(chg_c[0]) if H > 0 else 0.0,
        'dis_kw':     float(dis_kw[0]) if H > 0 else 0.0,
    }
    return {
        'next_action':       next_act,
        'projected_soc_kwh': proj_soc,
        'tentative_plan': {
            'slots':       list(range(lp_start_slot_in_day,
                                       lp_start_slot_in_day + H)),
            'chg_kw':      chg_kw.tolist(),
            'chg_nonc_kw': chg_n.tolist(),
            'chg_curt_kw': chg_c.tolist(),
            'dis_kw':      dis_kw.tolist(),
            'soc_kwh':     soc.tolist(),
        },
        'expected_revenue': revenue,
        'lp_status':        'Optimal' if soc.size > 0 else 'Error',
        'solve_ms':         solve_ms,
    }
