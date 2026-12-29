# -*- coding: utf-8 -*-
"""绿电直连 · 给定容量配比 → 反求绿电直供价 (2026-06)

正向 (run_standard): 给绿电直供价(逐时) → 最优容量配比.
反向 (本模块):      给容量配比 → 反求 flat 绿电直供价, 卡:
    - 全投资 IRR = 目标 (如 8% / 10%)
    - 静态投资回收期 = 目标 (如 10 年)

锁定容量 (assets min=max=给定配比) → case 5 LP 只做调度, 不定容.
单调性: 绿电直供价↑ → 项目收益↑ → IRR↑ / 回收期↓, 二分必收敛.
"""
from __future__ import annotations
import numpy as np

from .standard_io import load_standard_input
from .optimizer import GreenDirectOptimizer
from .finance import static_payback
from . import gd_finance


def _metrics_at_price(price: float, data: dict, params: dict, locked: dict,
                      cache: dict) -> dict | None:
    """在 flat 绿电直供价 = price 下跑锁定容量 LP, 返回后税 IRR/PB/NPV.

    IRR/PB/NPV 取 gd_finance 全投资后税口径 (税/折旧/贷款/残值/换电池);
    单调性不变 (price↑ → 毛收益↑ → 后税利润↑ → IRR↑, PB↓), 二分仍收敛.
    另留 irr_pretax / pb_static 作对照.
    """
    key = round(price, 5)
    if key in cache:
        return cache[key]
    d = dict(data)
    d['green_direct_price'] = np.full(data['T'], float(price))
    opt = GreenDirectOptimizer(params, d, callback=lambda m: None)
    r = opt.run(case_id=5, assets_config=locked)
    if r.get('状态') != 'Optimal':
        cache[key] = None
        return None
    invest = float(r.get('总投资(万元)', 0))
    cf     = float(r.get('年运营现金流(万元)', 0))
    rb = r.get('revenue_breakdown') or {}
    gross_rev_wan  = float(rb.get('运营净收益(万元/年)', 0) or 0)
    batt_capex_wan = float(rb.get('储能投资(万元)', 0) or 0)

    # ── 后税经评 (与正向定容同口径) ──
    fin = gd_finance.evaluate(
        invest, gross_rev_wan, batt_capex_wan,
        income_tax=params.get('income_tax', 0.25),
        discount=params.get('discount_rate', 0.06),
        years=int(params.get('project_years', 20)),
        om_rate=params.get('om_rate', 0.02),
        om_growth=params.get('om_growth', 0.0),
        loan_ratio=params.get('loan_ratio', 0.70),
        loan_rate=params.get('loan_rate', 0.05),
        loan_years=int(params.get('loan_years', 15)),
        deprec_years=int(params.get('deprec_years', 15)),
        residual_rate=params.get('residual_rate', 0.05),
        batt_replace_year=int(params.get('batt_replace_year', 0)),
        fixed_annual_wan=params.get('FIXED_ANNUAL_COST', 0.0),
    )
    irr_at = fin.get('全投资IRR%')        # 后税 全投资 IRR(%)
    pb_at  = fin.get('全投资PB年')         # 后税 动态回收期(年)
    pbs_at = fin.get('全投资静态PB年')     # 后税 静态回收期(年, 模板口径)
    npv_at = fin.get('全投资NPV万')

    out = {
        'price': float(price),
        # 主口径 = 后税全投资 (二分目标)
        'irr':   float(irr_at) if irr_at is not None else 0.0,
        'pb':    float(pb_at) if pb_at is not None else None,   # 动态(折现) None=不回本
        'pb_static': float(pbs_at) if pbs_at is not None else None,  # 静态(模板口径)
        'npv':   float(npv_at) if npv_at is not None else 0.0,
        # 对照口径 (税前)
        'irr_pretax': float(r.get('IRR(%)', 0)),
        'pb_static_pretax':  static_payback(invest, cf),
        'npv_pretax': float(r.get('NPV(万元)', 0)),
        # 资本金后税
        'irr_equity': fin.get('资本金IRR%'),
        'invest_wan': invest,
        'annual_cf_wan': cf,
        'finance': fin,
        # 容量自由时, 记录该价位下的最优配比 (锁定时即给定值)
        'caps': {'wind_kw': float(r.get('风电容量(kW)', 0)),
                 'pv_kw':   float(r.get('光伏容量(kW)', 0)),
                 'batt_kwh':float(r.get('储能容量(kWh)', 0))},
    }
    cache[key] = out
    return out


def _bisect_price(target_type: str, target_val: float,
                  data, params, locked, cache,
                  lo: float = 0.0, hi: float = 3.0,
                  max_iter: int = 28, tol: float = 0.03,
                  progress=None) -> dict:
    """二分搜 flat 绿电直供价, 命中 IRR(%) 或 PB(年) 目标.

    单调: price↑ → IRR↑, PB↓.
    target_type: 'irr' | 'pb'
    """
    best = None
    for it in range(max_iter):
        mid = (lo + hi) / 2.0
        m = _metrics_at_price(mid, data, params, locked, cache)
        if m is None:
            # 无解 (价太低导致约束冲突罕见) → 抬价
            lo = mid
            continue
        if target_type == 'irr':
            cur = m['irr']
            # IRR 随价单调↑
            if cur < target_val:
                lo = mid
            else:
                hi = mid
        else:  # pb (动态回收期) | pb_static (静态回收期, 模板口径)
            _key = 'pb_static' if target_type == 'pb_static' else 'pb'
            cur = m[_key] if m[_key] is not None else 1e9   # 永不回本 = +∞
            # PB 随价单调↓; 太长(>目标) → 抬价
            if cur > target_val:
                lo = mid
            else:
                hi = mid
        best = m
        if progress:
            progress(it, target_type, target_val, mid, cur)
        if abs(cur - target_val) < tol:
            break
    return best


def solve_standard_price(xlsx_path: str,
                         fixed_caps: dict | None = None,
                         targets: list | None = None,
                         price_range: tuple = (0.0, 3.0),
                         callback=print) -> dict:
    """主入口: 给容量配比反求绿电直供价.

    Args:
      xlsx_path:  标准输入 xlsx
      fixed_caps: {'wind':kW, 'pv':kW, 'batt':kWh}; None = 用输入的"上限"作给定配比
      targets:    [('irr',8.0), ('irr',10.0), ('pb',10.0)]; None = 这三档默认
      price_range:(lo, hi) 二分价格区间 元/kWh

    Returns: {
      'fixed_caps': {...},
      'results': {'irr_8.0': {price, irr, pb, npv, ...}, 'irr_10.0': {...}, 'pb_10.0': {...}},
    }
    """
    data, params, assets = load_standard_input(xlsx_path)

    if fixed_caps is None:
        fixed_caps = {'wind': assets['wind']['max'],
                      'pv':   assets['pv']['max'],
                      'batt': assets['batt']['max']}
    locked = {k: {'min': float(fixed_caps[k]), 'max': float(fixed_caps[k])}
              for k in ('wind', 'pv', 'batt')}

    if targets is None:
        targets = [('irr', 8.0), ('irr', 10.0), ('pb', 10.0)]

    callback(f"反求绿电直供价 | 锁定容量: 风{fixed_caps['wind']/1e3:.0f}MW "
             f"光{fixed_caps['pv']/1e3:.0f}MW 储{fixed_caps['batt']/1e3:.0f}MWh")

    cache: dict = {}
    results = {}
    for ttype, tval in targets:
        m = _bisect_price(ttype, tval, data, params, locked, cache,
                          lo=price_range[0], hi=price_range[1])
        tag = f'{ttype}_{tval}'
        if m is None:
            results[tag] = {'error': '未收敛/无可行价'}
            callback(f"  [{tag}] 未收敛")
        else:
            results[tag] = m
            unit = '%' if ttype == 'irr' else '年'
            callback(f"  目标 {ttype.upper()}={tval}{unit}  →  绿电直供价 = {m['price']:.4f} 元/kWh"
                     f"  (实测 IRR={m['irr']:.2f}% PB={m['pb']:.2f}年 NPV={m['npv']:.0f}万)")

    return {'fixed_caps': fixed_caps, 'results': results}


def solve_standard_joint(xlsx_path: str,
                         targets: list | None = None,
                         caps_bounds: dict | None = None,
                         price_range: tuple = (0.0, 3.0),
                         callback=print) -> dict:
    """联合求解: 容量自由 + 卡 IRR/回收期 → 同时出最优容量配比 + 绿电直供价.

    理论: 无目标时"同时优化容量+价格"无界(价可无限抬高). 卡 IRR/PB 后, 价被锁成
    容量的函数, 问题 well-posed. 二分搜价 P, 每个 P 下 LP 自由优化容量, 找 IRR/PB
    命中目标的 P → 该 P 是"达到目标的最低绿电直供价", 对应容量是该价位最优配比.
    (实测 IRR 随价单调↑, PB 单调↓, 二分必收敛.)

    Args:
      caps_bounds: {'wind':{'min','max'}, 'pv':..., 'batt':...}; None = 用 xlsx 上下界
      targets:     [('irr',8.0),('irr',10.0),('pb',10.0)]; None = 默认三档

    Returns: {'results': {tag: {price, irr, pb, npv, caps:{wind_kw,pv_kw,batt_kwh}}}}
    """
    data, params, assets = load_standard_input(xlsx_path)
    free = caps_bounds or assets    # 容量自由: 用输入的上下界 (不锁死)
    if targets is None:
        targets = [('irr', 8.0), ('irr', 10.0), ('pb', 10.0)]

    callback(f"联合求解 (容量自由) | 风≤{free['wind']['max']/1e3:.0f}MW "
             f"光≤{free['pv']['max']/1e3:.0f}MW 储≤{free['batt']['max']/1e3:.0f}MWh")

    cache: dict = {}
    results = {}
    for ttype, tval in targets:
        m = _bisect_price(ttype, tval, data, params, free, cache,
                          lo=price_range[0], hi=price_range[1])
        tag = f'{ttype}_{tval}'
        if m is None:
            results[tag] = {'error': '未收敛/无可行价'}
            callback(f"  [{tag}] 未收敛")
        else:
            results[tag] = m
            c = m['caps']; unit = '%' if ttype == 'irr' else '年'
            callback(f"  目标 {ttype.upper()}={tval}{unit}  →  绿电直供价={m['price']:.4f} 元/kWh"
                     f"  | 最优配比: 风{c['wind_kw']/1e3:.0f} 光{c['pv_kw']/1e3:.0f}MW "
                     f"储{c['batt_kwh']/1e3:.0f}MWh  (IRR={m['irr']:.2f}% PB={m['pb']:.2f}年)")

    return {'caps_bounds': {k: free[k] for k in free}, 'results': results}
