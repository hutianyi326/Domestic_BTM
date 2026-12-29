# -*- coding: utf-8 -*-
"""逐月表 + 每省可配的每日循环上限 / 价差门槛。

两条路：
1. yzs 路（议案默认，一充一放、门槛 0.10 元/kWh，yzs 口径 η_rt×放电价−充电价）：yzs 任务的输出 xlsx 有逐时段调度 log，
   取回来按月汇总成 lp.monthly（年循环等仍以 yzs 汇总值为准，逐月只是拆分）。
2. 本地路（lp.engine=local 或每日循环上限≠1）：逐日 LP（scipy HiGHS），每日 SOC 从 0 回到 0，沿用营销会话 marketing/tools/mk_lp.py
   的口径（样例反推）：价差门槛 thr 以「每放 1 kWh 扣 thr」进目标函数（只影响要不要充放，不从收益里扣）；
   每日最多 max_cycles 次完整循环（充电量 ≤ max_cycles × 额定容量 × DOD ÷ 充电效率）；年循环上限 cycles_cap（江西样例 330 次）。
口径：年循环＝额定容量、365 天口径（数据不足一年按 365/天数 年化，与 yzs 相同）；充放均价为电量加权（元/kWh）。
"""
from __future__ import annotations

import io
from collections import defaultdict

import numpy as np

from .lp import series_to_frame


def solve_day(p, dt, P, E, DOD=0.95, ec=0.92, ed=0.92, thr=0.0, n_cycles=1.0):
    """p: 元/kWh；P kW；E kWh。返回 (充电 kW, 放电 kW)。"""
    from scipy.optimize import linprog
    from scipy.sparse import lil_matrix
    T = len(p); Emax = E * DOD
    n = 3 * T                      # c(0..T-1) d(T..2T-1) s(2T..3T-1)
    cost = np.concatenate([p * dt, -p * dt + thr * dt, np.zeros(T)])
    A = lil_matrix((T, n)); b = np.zeros(T)
    for t in range(T):
        A[t, 2 * T + t] = 1
        if t:
            A[t, 2 * T + t - 1] = -1
        A[t, t] = -ec * dt
        A[t, T + t] = dt / ed
    Au = lil_matrix((1, n)); Au[0, :T] = ec * dt
    bounds = [(0, P)] * (2 * T) + [(0, Emax)] * (T - 1) + [(0, 0)]
    r = linprog(cost, A_ub=Au.tocsr(), b_ub=[n_cycles * Emax], A_eq=A.tocsr(), b_eq=b, bounds=bounds, method='highs')
    if r.status != 0:
        raise RuntimeError(r.message)
    c, d = r.x[:T].copy(), r.x[T:2 * T].copy()
    c[c < 1e-7] = 0; d[d < 1e-7] = 0
    return c, d


def _monthly(rows: list[dict], E: float, DOD: float, ec: float) -> list[dict]:
    """rows: [{'day','chg','dis','cost','rev'}]（kWh / 元）→ 逐月表。cycles 为当月实际循环（不年化）。"""
    per = E * DOD / ec
    mon = defaultdict(lambda: dict(chg=0.0, dis=0.0, cost=0.0, rev=0.0, days=0))
    for o in rows:
        m = mon[o['day'][:7]]
        for k in ('chg', 'dis', 'cost', 'rev'):
            m[k] += o[k]
        m['days'] += 1
    out = []
    for k in sorted(mon):
        m = mon[k]
        out.append(dict(month=k, days=m['days'], cycles=round(m['chg'] / per, 2),
                        chg_mwh=round(m['chg'] / 1e3, 1), dis_mwh=round(m['dis'] / 1e3, 1),
                        chg_price=round(m['cost'] / m['chg'], 4) if m['chg'] else 0.0,
                        dis_price=round(m['rev'] / m['dis'], 4) if m['dis'] else 0.0,
                        chg_cost_wan=round(m['cost'] / 1e4, 2), dis_rev_wan=round(m['rev'] / 1e4, 2),
                        arb_wan=round((m['rev'] - m['cost']) / 1e4, 2)))
    return out


def run_local(series: dict, cap_mwh: float, p_mw: float, *, max_cycles=1.0, thr=0.0, cycles_cap=None,
              DOD=0.95, chg_eff=0.92, dis_eff=0.92, progress=None) -> dict:
    """本地逐日 LP。thr 元/kWh。返回与 lp.run_lp 同构的统计 + monthly。"""
    x, info = series_to_frame(series)
    E, P = cap_mwh * 1000.0, p_mw * 1000.0
    spd = info['slots_per_day']; dt = 24.0 / spd
    rows = []
    vals = x.values.astype(float)
    days = x.index.normalize().strftime('%Y-%m-%d')
    for i in range(0, len(vals), spd):
        p = vals[i:i + spd]
        if len(p) < spd:
            break
        c, d = solve_day(p, dt, P, E, DOD, chg_eff, dis_eff, thr, max_cycles)
        rows.append(dict(day=days[i], chg=float(c.sum() * dt), dis=float(d.sum() * dt),
                         cost=float((p * c).sum() * dt), rev=float((p * d).sum() * dt)))
        if progress and len(rows) % 60 == 0:
            progress(f'本地逐日 LP {len(rows)}/{info["days"]} 天')
    n = len(rows)
    chg = sum(o['chg'] for o in rows); dis = sum(o['dis'] for o in rows)
    cost = sum(o['cost'] for o in rows); rev = sum(o['rev'] for o in rows)
    ann = 365.0 / n if n else 0.0
    cyc_raw = chg / (E * DOD / chg_eff) * ann
    scale = 1.0
    warns = []
    if n < 360:
        warns.append(f'【输入校核】数据不足一年: 只有 {n} 天 ({info["date_from"]} ~ {info["date_to"]}), 收益按 365/{n} 年化')
    if cycles_cap and cyc_raw > float(cycles_cap):
        scale = float(cycles_cap) / cyc_raw
        warns.append(f'年循环 {cyc_raw:.1f} 次超过上限 {float(cycles_cap):g} 次，按上限取（充放电量与价差收益同比例缩减，均价不变）')
    return dict(
        cycles=round(cyc_raw * scale, 2), cycles_raw=round(cyc_raw, 2),
        chg_price=round(cost / chg, 4) if chg else 0.0, dis_price=round(rev / dis, 4) if dis else 0.0,
        dis_kwh=round(dis * ann * scale), chg_kwh=round(chg * ann * scale), energy_rev_yuan=round((rev - cost) * ann * scale),
        price_info=info, warnings=warns, threshold=thr, daily_one_cycle=float(max_cycles) == 1.0,
        max_cycles_day=float(max_cycles), cycles_cap=cycles_cap, source='local',
        monthly=_monthly(rows, E, DOD, chg_eff),
        monthly_note='本地逐日 LP 逐月实际值（未年化、未按年循环上限缩减）')


def yzs_monthly(xlsx: bytes, cap_mwh: float, DOD=0.95, chg_eff=0.92) -> list[dict]:
    """yzs 任务输出 xlsx 的 log 页（日期、时、…、节点电价、弃电充储、转移充储、放电…）→ 逐月表。"""
    import openpyxl
    wb = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    ws = next((w for w in wb.worksheets if w.title.startswith('log_')), None)
    if ws is None:
        raise ValueError('yzs 输出没有 log 页')
    it = ws.iter_rows(values_only=True)
    hdr = None
    for r in it:
        if r and r[0] == '日期':
            hdr = [str(v or '') for v in r]
            break
    if not hdr:
        raise ValueError('yzs log 页没有表头')
    ix = {k: next(i for i, h in enumerate(hdr) if h.startswith(k)) for k in ('日期', '时', '节点电价', '弃电充储', '转移充储', '放电')}
    recs = []
    for r in it:
        if not r or r[ix['日期']] is None:
            continue
        recs.append((str(r[ix['日期']])[:10], float(r[ix['节点电价']] or 0), float(r[ix['弃电充储']] or 0) + float(r[ix['转移充储']] or 0),
                     float(r[ix['放电']] or 0)))
    if not recs:
        return []
    per_day = defaultdict(int)
    for d, *_ in recs:
        per_day[d] += 1
    spd = max(per_day.values())
    dt = 24.0 / spd
    day = defaultdict(lambda: dict(chg=0.0, dis=0.0, cost=0.0, rev=0.0))
    for d, p, c, s in recs:
        o = day[d]
        o['chg'] += c * dt; o['dis'] += s * dt; o['cost'] += p * c * dt; o['rev'] += p * s * dt
    rows = [dict(day=d, **v) for d, v in sorted(day.items())]
    return _monthly(rows, cap_mwh * 1000.0, DOD, chg_eff)
