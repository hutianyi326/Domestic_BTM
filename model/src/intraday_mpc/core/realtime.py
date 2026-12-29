# -*- coding: utf-8 -*-
"""单步实盘接口 step() — 给 SCADA/BMS 每 15min 调一次."""
from __future__ import annotations
from typing import Optional
import numpy as np
from .lp import mpc_step


def step(
    soc_now_kwh: float,
    t_now_in_day: int,
    committed_queue: list,
    daily_dis_so_far_kwh: float,
    price_forecast: list,
    storage_params: dict,
    decision_lag: int = 3,
) -> dict:
    """无状态 MPC 单步.

    所有状态由客户端 (SCADA) 持久化, 服务端只算下一步动作.

    Args:
      soc_now_kwh:          当前 SOC (slot t_now 起点)
      t_now_in_day:         今日 slot 索引 0..95
      committed_queue:      长度 = decision_lag 的动作队列
                            [{'chg_kw': f, 'dis_kw': f}, ...]
                            committed_queue[0] = slot t_now 的动作 (即将下发 BMS)
                            committed_queue[-1] = slot t_now+lag-1 的动作
      daily_dis_so_far_kwh: slots 0..t_now-1 已实际放电
      price_forecast:       长度 H, 起点 = t_now + lag, 元/kWh
      storage_params:       {cap_kwh, p_rated_kw, DOD, CHG_EFF, DIS_EFF, dt_hours}
      decision_lag:         决策滞后 (slot 数), 默认 3 (= 45 min)

    Returns: 见 mpc_step 文档.
    """
    cap_kwh   = float(storage_params['cap_kwh'])
    p_rated   = float(storage_params['p_rated_kw'])
    DOD       = float(storage_params.get('DOD', 0.95))
    CHG_EFF   = float(storage_params.get('CHG_EFF', 0.92))
    DIS_EFF   = float(storage_params.get('DIS_EFF', 0.92))
    dt_hours  = float(storage_params.get('dt_hours', 0.25))
    threshold = float(storage_params.get('threshold', 0.0))
    slots_pd  = int(round(24.0 / dt_hours))

    # 输入校验
    soc_min = (1 - DOD) / 2 * cap_kwh
    soc_max = (1 + DOD) / 2 * cap_kwh
    if not (soc_min - 1e-3 <= soc_now_kwh <= soc_max + 1e-3):
        raise ValueError(
            f'soc_now_kwh={soc_now_kwh} 超出范围 [{soc_min:.1f}, {soc_max:.1f}]')
    if not (0 <= t_now_in_day < slots_pd):
        raise ValueError(f't_now_in_day={t_now_in_day} 超出 [0, {slots_pd})')
    if t_now_in_day + decision_lag >= slots_pd and len(price_forecast) == 0:
        raise ValueError('t_now + lag >= slots_per_day 且 price_forecast 为空')
    if daily_dis_so_far_kwh < 0:
        raise ValueError('daily_dis_so_far_kwh 必须 >= 0')

    return mpc_step(
        t_now_in_day=t_now_in_day,
        soc_now_kwh=soc_now_kwh,
        committed_actions=committed_queue,
        daily_dis_so_far_kwh=daily_dis_so_far_kwh,
        price_forecast=np.asarray(price_forecast, dtype=float),
        cap_kwh=cap_kwh, p_rated_kw=p_rated,
        DOD=DOD, CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
        dt_hours=dt_hours, decision_lag=decision_lag,
        slots_per_day=slots_pd,
        threshold=threshold,
    )
