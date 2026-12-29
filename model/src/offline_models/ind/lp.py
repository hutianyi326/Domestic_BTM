"""电价序列按日对齐，供本地独立储能调度使用。"""
from collections import Counter

import pandas as pd


def series_to_frame(series: dict, min_day_cover: float = 0.95) -> tuple[pd.DataFrame, dict]:
    """{ts(區間起點 'YYYY-MM-DD HH:MM'): 元/kWh} → 只保留完整日的等步長表；缺 ≤4 點用線性補。"""
    s = pd.Series(series, dtype=float)
    s.index = pd.to_datetime(s.index)
    s = s.sort_index()
    s = s[~s.index.duplicated()]
    steps = Counter((s.index[1:] - s.index[:-1]).total_seconds() // 60)
    step = int(min([k for k, v in steps.items() if v >= 0.3 * sum(steps.values())] or [15]))
    if step not in (15, 30, 60):
        step = 60 if step > 45 else 15
    spd = 1440 // step
    days, kept, dropped = [], [], []
    for d, g in s.groupby(s.index.normalize()):
        full = pd.date_range(d, periods=spd, freq=f'{step}min')
        g = g.reindex(full)
        miss = int(g.isna().sum())
        if miss > max(4, int(spd * (1 - min_day_cover))):
            dropped.append(d.strftime('%Y-%m-%d')); continue
        g = g.interpolate(limit_direction='both')
        days.append(g); kept.append(d.strftime('%Y-%m-%d'))
    if not days:
        raise ValueError('电价数据没有一天是完整的')
    x = pd.concat(days)
    info = dict(step_min=step, slots_per_day=spd, days=len(kept), date_from=kept[0], date_to=kept[-1],
                dropped_days=len(dropped), price_mean=float(x.mean()), price_min=float(x.min()),
                price_max=float(x.max()), neg_slots=int((x < 0).sum()))
    return x, info
