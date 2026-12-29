# -*- coding: utf-8 -*-
"""达成率 JSON 报告."""
from __future__ import annotations
import pandas as pd


def realization_report(df: pd.DataFrame) -> dict:
    """从 simulator.run_backtest 的 DataFrame 生成 JSON 报告."""
    df = df.copy().sort_values('date').reset_index(drop=True)
    out = {
        'period': {
            'start':  str(df['date'].min().date()),
            'end':    str(df['date'].max().date()),
            'n_days': int(len(df)),
        },
        'totals': {},
    }

    has_oracle = 'rev_oracle' in df.columns
    oracle_total = float(df['rev_oracle'].sum()) if has_oracle else None

    for strat in ('oracle', 'day_ahead', 'mpc'):
        key = f'rev_{strat}'
        if key not in df.columns:
            continue
        total = float(df[key].sum())
        entry = {'revenue_yuan': round(total, 2)}
        if has_oracle and oracle_total and oracle_total != 0:
            entry['realization_pct'] = round(total / oracle_total * 100, 2)
        else:
            entry['realization_pct'] = None
        out['totals'][strat] = entry

    # MPC vs DA 增量
    if 'rev_mpc' in df.columns and 'rev_day_ahead' in df.columns:
        mpc_v_da = float((df['rev_mpc'] - df['rev_day_ahead']).sum())
        better = int((df['rev_mpc'] > df['rev_day_ahead'] + 1e-3).sum())
        pp = None
        if has_oracle and oracle_total and oracle_total != 0:
            pp = round((float(df['rev_mpc'].sum())
                         - float(df['rev_day_ahead'].sum())) / oracle_total * 100, 2)
        out['mpc_uplift_vs_dayahead'] = {
            'revenue_yuan':    round(mpc_v_da, 2),
            'pct_points':      pp,
            'mpc_better_days': better,
            'total_days':      int(len(df)),
        }

    # 按月
    df['ym'] = df['date'].dt.to_period('M').astype(str)
    by_month = []
    for ym, g in df.groupby('ym'):
        m_oracle = float(g['rev_oracle'].sum()) if has_oracle else None
        item = {'ym': ym, 'n_days': int(len(g))}
        if has_oracle:
            item['oracle_yuan'] = round(m_oracle, 2)
        if 'rev_day_ahead' in g.columns:
            v = float(g['rev_day_ahead'].sum())
            item['da_yuan'] = round(v, 2)
            item['da_pct'] = round(v / m_oracle * 100, 2) if m_oracle else None
        if 'rev_mpc' in g.columns:
            v = float(g['rev_mpc'].sum())
            item['mpc_yuan'] = round(v, 2)
            item['mpc_pct'] = round(v / m_oracle * 100, 2) if m_oracle else None
            if 'rev_day_ahead' in g.columns:
                da_v = float(g['rev_day_ahead'].sum())
                item['uplift_pp'] = round((v - da_v) / m_oracle * 100, 2) if m_oracle else None
        by_month.append(item)
    out['by_month'] = by_month

    # 合规性: 循环超额
    if 'mpc_cycle_excess_kwh' in df.columns:
        excess = df['mpc_cycle_excess_kwh']
        out['constraints'] = {
            'mpc_max_cycle_excess_kwh': round(float(excess.max()), 3),
            'mpc_days_with_excess':     int((excess > 1e-3).sum()),
        }

    return out
