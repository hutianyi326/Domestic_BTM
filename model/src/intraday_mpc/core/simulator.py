# -*- coding: utf-8 -*-
"""多日回测驱动."""
from __future__ import annotations
from typing import Optional
import pandas as pd, numpy as np
from .strategies import (
    StorageParams, run_oracle_one_day, run_day_ahead_one_day, run_mpc_one_day,
    run_pure_da_one_day, run_da_intraday_one_day,
    run_oracle_da_one_day, run_oracle_intraday_one_day,
)
from .lp import multi_horizon_plan


def run_backtest(
    predictor,
    dates: list,
    params: StorageParams,
    strategies: tuple = ('oracle', 'day_ahead', 'mpc'),
    real_prices_by_date: Optional[dict] = None,
    progress_cb: Optional[callable] = None,
) -> pd.DataFrame:
    """对每一天跑指定策略, 返回长格式 DataFrame.

    Args:
      predictor:           PriceForecaster 实例 (含 L0/L1, 也可有 real_prices 方法)
      dates:               待回测日期 list
      params:              StorageParams
      strategies:          要跑的策略 tuple
      real_prices_by_date: {date: np.ndarray[96]} 真实价. None = 从 predictor.real_prices(date) 拿
      progress_cb:         func(idx, total, date) → None, 用于进度上报

    Returns:
      DataFrame 每行 1 天, 列含:
        date, rev_oracle, rev_dayahead, rev_mpc,
        mpc_vs_da_excess (元/天),
        oracle_dis_kwh, da_dis_kwh, mpc_dis_kwh,
        soc_min, soc_max,
        cycle_excess_kwh (合规性, 应为 0)
    """
    rows = []
    prev_soc_ends = {s: None for s in strategies}
    cap_eff = params.cap_kwh * params.DOD * params.DIS_EFF

    for i, date in enumerate(dates):
        if real_prices_by_date is not None:
            real = real_prices_by_date[date]
        else:
            real = predictor.real_prices(date)
        rec = {'date': pd.Timestamp(date)}

        for strat in strategies:
            if strat == 'oracle':
                res = run_oracle_one_day(real, params, prev_soc_ends['oracle'])
            elif strat == 'day_ahead':
                l0 = predictor.forecast_l0(date)
                res = run_day_ahead_one_day(real, l0, params, prev_soc_ends['day_ahead'])
            elif strat == 'mpc':
                res = run_mpc_one_day(real, predictor, date, params,
                                       prev_soc_ends['mpc'])
            else:
                raise ValueError(f'未知策略 {strat}')
            prev_soc_ends[strat] = float(res['soc_kwh'][-1])
            rec[f'rev_{strat}'] = res['revenue']
            rec[f'{strat}_dis_kwh'] = float(np.sum(res['dis_kw']) * params.dt_hours)
            rec[f'{strat}_soc_min'] = float(np.min(res['soc_kwh']))
            rec[f'{strat}_soc_max'] = float(np.max(res['soc_kwh']))
            rec[f'{strat}_cycle_excess_kwh'] = max(
                0.0, rec[f'{strat}_dis_kwh'] - cap_eff)

        if 'mpc' in strategies and 'day_ahead' in strategies:
            rec['mpc_vs_da_excess'] = rec['rev_mpc'] - rec['rev_day_ahead']
        rows.append(rec)
        if progress_cb:
            progress_cb(i + 1, len(dates), date)

    return pd.DataFrame(rows)


# ════════════════════════════════════════════════════════════
# v2 连续仿真: 跨天 SoC 严格传递, 支持纯日前 / 日前+日内 / Oracle-Global
# ════════════════════════════════════════════════════════════
import numpy as np

_SLOTS_PER_DAY = 96
# 提供给上层调用的模式枚举
MODES_V2 = ('pure_da', 'da_intraday', 'oracle_da', 'oracle_intraday', 'oracle_global')


def _verify_soc_conservation(chg, dis, soc_trace, soc_init, params,
                              label: str = 'unknown'):
    """断言 SoC 严格守恒, 没有"凭空电量". atol=1 kWh (浮点累积容忍)"""
    expected = float(soc_init) + np.cumsum(
        chg * params.CHG_EFF - dis / params.DIS_EFF) * params.dt_hours
    diff = float(np.max(np.abs(expected - soc_trace)))
    if diff > 1.0:
        raise AssertionError(
            f'[{label}] SoC 不守恒, max|expected - actual| = {diff:.3f} kWh')


def run_continuous_backtest(
    predictor,
    execution_dates: list,
    params: StorageParams,
    modes: tuple = ('pure_da', 'da_intraday',
                    'oracle_da', 'oracle_intraday', 'oracle_global'),
    intraday_horizon_slots: int = 8,
    soc_init_kwh: Optional[float] = None,
    progress_cb: Optional[callable] = None,
    soc_conservation_check: bool = True,
    pv_storage_integrated: bool = False,
) -> dict:
    """v2 跨天连续回测主驱动.

    Args:
      predictor:        MultiHorizonForecaster 实例
      execution_dates:  待回测的"执行日"列表 (即 D+1 视角的日期).
                        日前快照 = execution_date - 1, 必须已在 predictor.da_forecast 中.
      params:           StorageParams (decision_lag=3 对应 40 min 硬约束)
      modes:            子集 of MODES_V2
      intraday_horizon_slots: 日内预出清前瞻 (默认 8 = 2 小时)
      soc_init_kwh:     仿真起点 SoC. None = params.initial_soc() (soc_min)
      progress_cb:      func(idx, total, date)
      soc_conservation_check: 每天每个策略做守恒断言 (强烈建议保留)

    Returns: {
      'daily':   pd.DataFrame, 每天 1 行, 各 mode 收益/放电/SoC
      'traces':  {mode: {'chg_kw': np[N×96], 'dis_kw': np[N×96], 'soc_kwh': np[N×96]}}
      'summary': {mode: {'total_revenue': ..., 'avg_daily_revenue': ..., 'total_dis_kwh': ...}}
    }
    """
    if soc_init_kwh is None:
        soc_init_kwh = params.initial_soc()

    execution_dates = [pd.Timestamp(d).normalize() for d in execution_dates]
    T = _SLOTS_PER_DAY
    N = len(execution_dates)

    # 每个 mode 独立的 SoC 状态 + 全量 trace
    # chg_kw = 总充; chg_nonc_kw = 付费充 (从风光/电网, 扣钱); chg_curt_kw = 弃电免费充
    soc_state = {m: float(soc_init_kwh) for m in modes}
    traces = {m: {'chg_kw': np.zeros((N, T)),
                  'chg_nonc_kw': np.zeros((N, T)),
                  'chg_curt_kw': np.zeros((N, T)),
                  'dis_kw': np.zeros((N, T)),
                  'soc_kwh': np.zeros((N, T))} for m in modes}
    rev_log = {m: np.zeros(N) for m in modes}
    blocked_log = {m: np.zeros(N) for m in modes}   # 真实弃电禁放 → 放不出的电 (kWh)

    # 跑各非全期模式 (每天独立调度)
    per_day_modes = [m for m in modes if m != 'oracle_global']

    for i, exec_date in enumerate(execution_dates):
        forecast_date = exec_date - pd.Timedelta(days=1)
        try:
            real_96 = predictor.real_prices(exec_date)
        except KeyError:
            raise KeyError(f'real_prices 缺 execution_date={exec_date.date()}')

        for m in per_day_modes:
            soc_init_today = soc_state[m]
            if m == 'pure_da':
                res = run_pure_da_one_day(forecast_date, predictor, real_96,
                                           params, soc_init_today,
                                           pv_storage_integrated=pv_storage_integrated)
            elif m == 'da_intraday':
                res = run_da_intraday_one_day(forecast_date, predictor, real_96,
                                               params, soc_init_today,
                                               intraday_horizon=intraday_horizon_slots,
                                               pv_storage_integrated=pv_storage_integrated)
            elif m == 'oracle_da':
                res = run_oracle_da_one_day(forecast_date, predictor, real_96,
                                             params, soc_init_today,
                                             pv_storage_integrated=pv_storage_integrated)
            elif m == 'oracle_intraday':
                res = run_oracle_intraday_one_day(forecast_date, predictor, real_96,
                                                    params, soc_init_today,
                                                    intraday_horizon=intraday_horizon_slots,
                                                    pv_storage_integrated=pv_storage_integrated)
            else:
                continue

            traces[m]['chg_kw'][i]  = res['chg_kw']
            traces[m]['dis_kw'][i]  = res['dis_kw']
            traces[m]['soc_kwh'][i] = res['soc_kwh']
            # 充电拆分 (光储一体): chg_nonc 付费, chg_curt 弃电免费. 缺则全算付费.
            traces[m]['chg_nonc_kw'][i] = res.get('chg_nonc_kw', res['chg_kw'])
            traces[m]['chg_curt_kw'][i] = res.get('chg_curt_kw',
                                                  np.zeros(_SLOTS_PER_DAY))
            rev_log[m][i] = res['revenue']
            blocked_log[m][i] = res.get('blocked_dis_kwh', 0.0)
            soc_state[m] = res['soc_end']

            if soc_conservation_check:
                _verify_soc_conservation(
                    res['chg_kw'], res['dis_kw'], res['soc_kwh'],
                    soc_init_today, params, label=f'{m}/{exec_date.date()}')

        if progress_cb:
            progress_cb(i + 1, N, exec_date)

    # 单独跑 Oracle-Global (全期一次性 LP). pv_storage_integrated=True 时切到 Mode A 语义
    if 'oracle_global' in modes:
        og = run_oracle_global(predictor, execution_dates, params, soc_init_kwh,
                                pv_storage_integrated=pv_storage_integrated)
        traces['oracle_global']['chg_kw']  = og['chg_kw'].reshape(N, T)
        traces['oracle_global']['dis_kw']  = og['dis_kw'].reshape(N, T)
        traces['oracle_global']['soc_kwh'] = og['soc_kwh'].reshape(N, T)
        og_chg_n = og.get('chg_nonc_kw', og['chg_kw'])
        og_chg_c = og.get('chg_curt_kw', np.zeros_like(og['chg_kw']))
        traces['oracle_global']['chg_nonc_kw'] = og_chg_n.reshape(N, T)
        traces['oracle_global']['chg_curt_kw'] = og_chg_c.reshape(N, T)
        # 切日还原成 per-day revenue (chg_n 才扣钱, chg_c 免费)
        chg_n_all = og_chg_n
        for i in range(N):
            dis_i = og['dis_kw'][i*T:(i+1)*T]
            chgn_i = chg_n_all[i*T:(i+1)*T]
            real_i = predictor.real_prices(execution_dates[i])
            rev_log['oracle_global'][i] = float(((dis_i - chgn_i) * real_i * params.dt_hours).sum())
        if soc_conservation_check:
            _verify_soc_conservation(og['chg_kw'], og['dis_kw'], og['soc_kwh'],
                                       soc_init_kwh, params, label='oracle_global/global')

    # 汇总 daily DataFrame + summary
    rows = []
    for i, d in enumerate(execution_dates):
        rec = {'date': d}
        for m in modes:
            rec[f'rev_{m}']      = float(rev_log[m][i])
            rec[f'dis_kwh_{m}']  = float(traces[m]['dis_kw'][i].sum() * params.dt_hours)
            rec[f'soc_end_{m}']  = float(traces[m]['soc_kwh'][i, -1])
        rows.append(rec)
    daily = pd.DataFrame(rows)

    summary = {}
    for m in modes:
        summary[m] = {
            'total_revenue':      float(rev_log[m].sum()),
            'avg_daily_revenue':  float(rev_log[m].mean()),
            'total_dis_kwh':      float(traces[m]['dis_kw'].sum() * params.dt_hours),
            'total_chg_kwh':      float(traces[m]['chg_kw'].sum() * params.dt_hours),
            'total_chg_nonc_kwh': float(traces[m]['chg_nonc_kw'].sum() * params.dt_hours),
            'total_chg_curt_kwh': float(traces[m]['chg_curt_kw'].sum() * params.dt_hours),
            'total_blocked_dis_kwh': float(blocked_log[m].sum()),  # 真实弃电禁放损失
            'soc_end_final':      float(traces[m]['soc_kwh'][-1, -1]),
        }

    return {
        'daily':   daily,
        'traces':  traces,
        'summary': summary,
        'modes':   modes,
    }


def run_oracle_global(predictor,
                       execution_dates: list,
                       params: StorageParams,
                       soc_init_kwh: float,
                       pv_storage_integrated: bool = False) -> dict:
    """Oracle-Global: 全期 N×96 slot 一次 LP, 用真实价, 跨天 SoC 连续.

    pv_storage_integrated=True → 复刻主项目 Mode A 语义:
      - daily_one_cycle = False (Mode A 上限, 无每日 1 cap 约束)
      - block_during_curt = True (弃电时段禁放)
      - allow_chg_curt = True (chg_c 通道开, 蹭弃电免费充)
      - real curt + real pv 喂 LP (从 predictor)
      整段 _solve_block_lp 调用应该与主项目 run_one_point full_year_lp=True 等价.
    """
    N = len(execution_dates)
    real_concat = np.concatenate([predictor.real_prices(d) for d in execution_dates])

    # 光储一体: 拼接 real curt + pv + dis_prices
    if pv_storage_integrated and \
            predictor.has_curt_data and predictor.has_pv_data:
        curt_concat = np.concatenate([predictor.real_curt(d) for d in execution_dates])
        pv_concat   = np.concatenate([predictor.real_pv(d)   for d in execution_dates])
    else:
        curt_concat = None
        pv_concat   = None
    if pv_storage_integrated and predictor.has_dis_price_data:
        dis_concat = np.concatenate([predictor.real_dis_prices(d) for d in execution_dates])
    else:
        dis_concat = None

    # 主项目 Mode A 内置并网上限: 1.1 × max(实发). pv_storage_integrated=True 时启用
    inject_cap = None
    if pv_storage_integrated and pv_concat is not None:
        inject_cap = float(1.1 * np.max(pv_concat))

    # Mode A 上限: daily_one_cycle=False (主项目 A 情景明确这么设)
    daily_one_cycle = (not pv_storage_integrated)

    plan = multi_horizon_plan(
        prices=real_concat,
        soc_init_kwh=soc_init_kwh,
        cap_kwh=params.cap_kwh, p_rated_kw=params.p_rated_kw,
        start_slot_in_day=0,
        DOD=params.DOD, CHG_EFF=params.CHG_EFF, DIS_EFF=params.DIS_EFF,
        dt_hours=params.dt_hours,
        daily_one_cycle=daily_one_cycle,
        threshold=params.threshold,
        forbid_simul=params.forbid_simul,
        curt_threshold=params.curt_threshold,
        curt_kw=curt_concat, pv_actual_kw=pv_concat,
        dis_prices=dis_concat,
        allow_chg_curt=pv_storage_integrated,
        block_during_curt=pv_storage_integrated,
        inject_cap_kw=inject_cap,
    )
    return {
        'chg_kw':      plan['chg_kw'],
        'chg_nonc_kw': plan['chg_nonc_kw'],
        'chg_curt_kw': plan['chg_curt_kw'],
        'dis_kw':      plan['dis_kw'],
        'soc_kwh':     plan['soc_kwh'],
        'revenue':     plan['revenue'],
        'status':      plan['status'],
        'solve_ms':    plan['solve_ms'],
    }
