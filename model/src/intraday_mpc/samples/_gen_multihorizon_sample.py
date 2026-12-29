# -*- coding: utf-8 -*-
"""生成 3 个 sample CSV 文件: real_prices / da_forecasts / intraday_forecasts.

合成数据规则:
  真实价 = 0.4 + 0.2 sin(2π t/96) + 早高峰 (6-9点) + 0.3, 晚高峰 (18-21点) + 0.4
           + 日常噪声 N(0, 0.03), 每天 SEED 固定可复现
  D 日前预测 D+1: 真实 D+1 + N(0, 0.04)  (准)
  D 日前预测 D+2: 真实 D+2 + N(0, 0.10) + 整体 ×随机偏置 0.9-1.1  (猜)
  D+1 日内 (slot_now, slot_target): 真实 + N(0, 0.02 × max(1, target-slot_now-1))
           越往后噪声越大. 跨日时 (target_date > slot_now's date), 噪声同 D+2 日前级别.
"""
from __future__ import annotations
from pathlib import Path
import numpy as np
import pandas as pd

OUT = Path(__file__).resolve().parent
N_DAYS = 5                    # 生成 5 天数据
START   = pd.Timestamp('2026-02-01')
SLOTS   = 96
INTRADAY_HORIZON = 8           # 后 8 slot


def synth_real_day(date_idx: int) -> np.ndarray:
    """合成 1 天 96 个 slot 真实价 — 双峰 + 噪声."""
    rng = np.random.RandomState(20260201 + date_idx)
    t = np.arange(SLOTS)
    hours = t / 4.0                                        # 0..24
    base = 0.4 + 0.15 * np.sin(2*np.pi*(hours - 6)/24)     # 大正弦
    am_peak = 0.30 * np.exp(-((hours - 8.0)/1.5)**2)       # 早高峰 8点
    pm_peak = 0.45 * np.exp(-((hours - 19.0)/1.8)**2)      # 晚高峰 19点
    noise = rng.normal(0, 0.03, SLOTS)
    return np.clip(base + am_peak + pm_peak + noise, 0.05, 1.5)


def main():
    dates = [START + pd.Timedelta(days=k) for k in range(N_DAYS + 2)]  # +2 给 D+2 预测留够
    reals = {d: synth_real_day(i) for i, d in enumerate(dates)}

    # 1. real_prices.csv — 加 光储一体可选列 (curt_kw / pv_actual_kw / dis_price)
    # 模拟: 弃电出现在每天 10-14 点 (中午光伏过剩), 风光实发恒 60 MW * sin 包络
    real_rows = []
    rng_sim = np.random.RandomState(42)
    for d, arr in reals.items():
        for s, p in enumerate(arr):
            hour = s / 4.0
            # 风光实发: 早 6 点起来, 晚 18 点收, 峰 60 MW
            pv_kw = 60_000 * max(0, np.sin(np.pi * (hour - 6) / 12))
            # 弃电: 10-14 点高发期里, 30% 时段被弃 (10 MW), 其余时段 0
            curt_kw = 0.0
            if 10 <= hour <= 14 and rng_sim.random() < 0.3:
                curt_kw = 10_000.0
            # 放电价: 弃电时段标记 -1 (禁放), 否则 = price
            dis_price = -1.0 if curt_kw > 0 else round(float(p), 4)
            real_rows.append({
                'date': d.date(), 'slot': s,
                'price': round(float(p), 4),
                'dis_price': dis_price,
                'curt_kw': round(curt_kw, 1),
                'pv_actual_kw': round(pv_kw, 1),
            })
    pd.DataFrame(real_rows).to_csv(OUT / 'sample_real_prices.csv', index=False)

    # 2. da_forecasts.csv — 每个 D 日傍晚预测 D+1 + D+2
    da_rows = []
    for i, d in enumerate(dates[:-2]):   # 最后 2 天作 target, 不作 forecast_date
        rng = np.random.RandomState(int(d.timestamp()) % (2**31))
        d1 = dates[i+1]
        d2 = dates[i+2]
        # D+1: 准 (噪声 0.04)
        pred_d1 = reals[d1] + rng.normal(0, 0.04, SLOTS)
        # D+2: 整体偏置 + 大噪声
        bias = rng.uniform(0.88, 1.12)
        pred_d2 = reals[d2] * bias + rng.normal(0, 0.10, SLOTS)
        pred_d1 = np.clip(pred_d1, 0.05, 1.6)
        pred_d2 = np.clip(pred_d2, 0.05, 1.6)
        for s in range(SLOTS):
            da_rows.append({'forecast_date': d.date(), 'target_date': d1.date(),
                             'slot': s, 'price': round(float(pred_d1[s]), 4)})
        for s in range(SLOTS):
            da_rows.append({'forecast_date': d.date(), 'target_date': d2.date(),
                             'slot': s, 'price': round(float(pred_d2[s]), 4)})
    pd.DataFrame(da_rows).to_csv(OUT / 'sample_da_forecasts.csv', index=False)

    # 3. intraday_forecasts.csv — 每个 D+1 当天 96 个 slot_now 都给 8 slot 前瞻
    intraday_rows = []
    for i, d in enumerate(dates[1:-1]):    # 跳首日 & 末日 (要 cross-day forecast)
        next_d = d + pd.Timedelta(days=1)
        real_today = reals[d]
        real_next  = reals[next_d]
        rng = np.random.RandomState(int(d.timestamp()) % (2**31) + 99)
        for slot_now in range(SLOTS):
            for k in range(INTRADAY_HORIZON):
                target = slot_now + k
                if target < SLOTS:
                    base_p = real_today[target]
                    tgt_date = d
                    tgt_slot = target
                else:
                    base_p = real_next[target - SLOTS]
                    tgt_date = next_d
                    tgt_slot = target - SLOTS
                # 噪声随 k 递增 (越远越不准)
                noise = rng.normal(0, 0.02 * max(1, k))
                pred = float(np.clip(base_p + noise, 0.05, 1.6))
                intraday_rows.append({
                    'date': d.date(),
                    'slot_now': slot_now,
                    'target_date': tgt_date.date(),
                    'target_slot': tgt_slot,
                    'price': round(pred, 4),
                })
    pd.DataFrame(intraday_rows).to_csv(OUT / 'sample_intraday_forecasts.csv', index=False)

    # 摘要
    for name in ('sample_real_prices', 'sample_da_forecasts', 'sample_intraday_forecasts'):
        p = OUT / f'{name}.csv'
        n = sum(1 for _ in open(p)) - 1
        sz = p.stat().st_size
        print(f'  {p.name}: {n} 行, {sz/1024:.1f} KB')


if __name__ == '__main__':
    main()
