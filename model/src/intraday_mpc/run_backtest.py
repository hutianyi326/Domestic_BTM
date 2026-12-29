#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MPC 多日回测 CLI (被 api/worker.py 作为 subprocess 调起).

用法: python run_backtest.py <config.json> <output_dir>
"""
from __future__ import annotations
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from intraday_mpc.core.predictor import CSVL0L1Forecaster, MultiHorizonForecaster
from intraday_mpc.core.strategies import StorageParams
from intraday_mpc.core.simulator import run_backtest, run_continuous_backtest, MODES_V2
from intraday_mpc.core.report import realization_report
import pandas as pd


def _emit(stage: str, **kw):
    payload = {'stage': stage, **kw}
    print(f'[PROGRESS] {json.dumps(payload, ensure_ascii=False)}', flush=True)


def main():
    cfg_path = Path(sys.argv[1])
    out_dir  = Path(sys.argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(cfg_path.read_text(encoding='utf-8'))

    mode = cfg.get('mode', 'legacy_daily')
    _emit('boot', cfg_keys=list(cfg.keys()), mode=mode)

    data_dir = Path(os.environ.get('DATA_DIR', '.')).resolve()

    def _resolve(name: str) -> Path:
        p = Path(name)
        if not p.is_absolute():
            p = data_dir / p
        if not p.exists():
            raise SystemExit(f'CSV 不存在: {p}')
        return p

    if mode == 'legacy_daily':
        # ── 老路径: 单 CSV (date,slot,price_pred,price_real,price_l1) ──
        csv_path = _resolve(cfg['predictions_csv'])
        pred = CSVL0L1Forecaster(str(csv_path), unit=cfg.get('price_unit', 'yuan_per_kwh'))
        _emit('predictor_loaded', dates=len(pred.dates),
              csv=os.path.basename(str(csv_path)))
    else:
        # ── v2 路径: 3 个 CSV ──
        real_csv = _resolve(cfg['real_prices_csv'])
        da_csv   = _resolve(cfg['da_forecasts_csv'])
        intraday_csv = (_resolve(cfg['intraday_forecasts_csv'])
                        if cfg.get('intraday_forecasts_csv') else None)
        pred = MultiHorizonForecaster(
            real_csv=str(real_csv), da_csv=str(da_csv),
            intraday_csv=str(intraday_csv) if intraday_csv else None,
            unit=cfg.get('price_unit', 'yuan_per_kwh'),
        )
        _emit('predictor_loaded', dates=len(pred.dates), mode=mode,
              real_csv=os.path.basename(str(real_csv)),
              da_csv=os.path.basename(str(da_csv)))

    # 日期范围
    all_dates = pred.dates
    start = pd.Timestamp(cfg['start_date']).normalize() if cfg.get('start_date') else all_dates[0]
    end   = pd.Timestamp(cfg['end_date']).normalize()   if cfg.get('end_date')   else all_dates[-1]
    dates = [d for d in all_dates if start <= d <= end]
    if not dates:
        raise SystemExit(f'空日期范围 {start.date()} ~ {end.date()}')

    sp = cfg['storage_params']
    params = StorageParams(
        cap_kwh=float(sp['cap_kwh']),
        p_rated_kw=float(sp['p_rated_kw']),
        DOD=float(sp.get('DOD', 0.95)),
        CHG_EFF=float(sp.get('CHG_EFF', 0.92)),
        DIS_EFF=float(sp.get('DIS_EFF', 0.92)),
        dt_hours=float(sp.get('dt_hours', 0.25)),
        decision_lag=int(cfg.get('decision_lag', 3)),
        threshold=float(sp.get('threshold', 0.0)),   # 价差门槛 (A=0, B=0.20)
        forbid_simul=bool(sp.get('forbid_simul', True)),  # 禁止同时充放
        curt_threshold=float(sp.get('curt_threshold', 0.0)),  # 弃电价差下限
    )
    t0 = time.time()
    def _prog(i, total, date):
        if i % max(1, total // 20) == 0 or i == total:
            _emit('day', i=i, total=total, date=str(date.date()))

    if mode == 'legacy_daily':
        strategies = tuple(cfg.get('strategies', ['oracle','day_ahead','mpc']))
        print(f'▌ MPC 回测 [legacy_daily]  {start.date()} ~ {end.date()} ({len(dates)} 天)  '
               f'cap={params.cap_kwh/1000:.0f}MWh P={params.p_rated_kw/1000:.0f}MW  '
               f'lag={params.decision_lag}', flush=True)
        _emit('backtest_start', n_days=len(dates), strategies=list(strategies),
              cap_mwh=params.cap_kwh/1000)
        df = run_backtest(pred, dates, params, strategies=strategies,
                           progress_cb=_prog)
        rep = realization_report(df)
        df.to_csv(out_dir / 'backtest_detail.csv', index=False, encoding='utf-8-sig')
        files = ['backtest_detail.csv']
    else:
        # ── v2 连续回测 (pure_da / da_intraday / 两个 oracle + global) ──
        # mode 可以是 'pure_da' / 'da_intraday' (规定哪一个是"主策略")
        # 默认报告里也加上对应的 oracle 上限 + oracle_global
        if mode == 'pure_da':
            modes = ('pure_da', 'oracle_da', 'oracle_global')
        elif mode == 'da_intraday':
            modes = ('pure_da', 'da_intraday', 'oracle_intraday', 'oracle_global')
        elif mode == 'all_v2':
            modes = MODES_V2
        else:
            raise SystemExit(f'未知 mode: {mode}')

        print(f'▌ MPC 回测 [{mode}]  {start.date()} ~ {end.date()} ({len(dates)} 天)  '
               f'cap={params.cap_kwh/1000:.0f}MWh P={params.p_rated_kw/1000:.0f}MW  '
               f'lag={params.decision_lag} '
               f'intraday_horizon={cfg.get("intraday_horizon_slots", 8)}', flush=True)
        _emit('backtest_start', n_days=len(dates), modes=list(modes),
              cap_mwh=params.cap_kwh/1000)

        out = run_continuous_backtest(
            pred, dates, params,
            modes=modes,
            intraday_horizon_slots=int(cfg.get('intraday_horizon_slots', 8)),
            soc_conservation_check=True,
            pv_storage_integrated=bool(cfg.get('pv_storage_integrated', False)),
            progress_cb=_prog,
        )
        out['daily'].to_csv(out_dir / 'backtest_detail.csv', index=False, encoding='utf-8-sig')
        # 落完整时序 (NPZ): 每策略 chg / chg_nonc(付费) / chg_curt(弃电免费) / dis / soc
        import numpy as _np
        trace_path = out_dir / 'backtest_traces.npz'
        _np.savez(trace_path,
                   **{f'{m}_chg_kw':      out['traces'][m]['chg_kw']      for m in modes},
                   **{f'{m}_chg_nonc_kw': out['traces'][m]['chg_nonc_kw'] for m in modes},
                   **{f'{m}_chg_curt_kw': out['traces'][m]['chg_curt_kw'] for m in modes},
                   **{f'{m}_dis_kw':      out['traces'][m]['dis_kw']      for m in modes},
                   **{f'{m}_soc_kwh':     out['traces'][m]['soc_kwh']     for m in modes})

        # 组装报告
        rep = {
            'mode': mode,
            'n_days': len(dates),
            'cap_mwh': params.cap_kwh/1000,
            'p_rated_mw': params.p_rated_kw/1000,
            'decision_lag': params.decision_lag,
            'intraday_horizon_slots': int(cfg.get('intraday_horizon_slots', 8)),
            'pv_storage_integrated': bool(cfg.get('pv_storage_integrated', False)),
            'has_curt_data': bool(getattr(pred, 'has_curt_data', False)),
            'has_pv_data':   bool(getattr(pred, 'has_pv_data', False)),
            'summary': out['summary'],
            'date_range': [str(dates[0].date()), str(dates[-1].date())],
        }
        # 加上 % 达成率 (相对 oracle_global)
        if 'oracle_global' in out['summary']:
            upper = out['summary']['oracle_global']['total_revenue']
            for m in modes:
                rep['summary'][m]['upper_bound_pct'] = round(
                    out['summary'][m]['total_revenue'] / upper * 100, 2) if upper > 0 else None
        files = ['backtest_detail.csv', 'backtest_traces.npz']

    elapsed = time.time() - t0
    rep['elapsed_seconds'] = round(elapsed, 1)
    rep_path = out_dir / f'mpc_backtest_result.json'
    rep_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2),
                         encoding='utf-8')

    _emit('done', result_json=rep_path.name, files=files,
          elapsed_seconds=elapsed)
    print(f'\n[OK] 用时 {elapsed:.1f}s  报告: {rep_path.name}', flush=True)


if __name__ == '__main__':
    main()
