# -*- coding: utf-8 -*-
"""一口价反求 (Quote-back)

给定 CAPEX + 边界 + 负荷, 二分搜索 P_sell (固定一口价合同电价) 使售电方达到:
  - 单约束: IRR ≥ 目标 IRR (例如 8%)
  - 双约束: IRR ≥ A 且 用户综合电价 ≤ B (找可行域)

每次迭代跑一次完整 LP (~30s); MD5 缓存; 15 轮二分约 7 分钟首跑.

单调性: P_sell 越高 → 售电方收益↑ → 装机↑ → IRR↑ (二分必收敛).
"""
from __future__ import annotations
import sys
import json
import time
import pickle
import hashlib
from pathlib import Path
import numpy as np
import pandas as pd

_PKG = Path(__file__).parent
sys.path.insert(0, str(_PKG))

from core import lp as _lp
from core import data as _data
from core.finance import compute_irr, static_payback


# ─────────────────────────────────────────────────────────────────────
# 进度回调
# ─────────────────────────────────────────────────────────────────────
def _emit(stage: str, **kw):
    """打印 [PROGRESS] 行让前端 parser 解析."""
    payload = {'stage': stage, **kw}
    print(f'[PROGRESS] {json.dumps(payload, ensure_ascii=False)}', flush=True)


# ─────────────────────────────────────────────────────────────────────
# 单次 LP (固定一口价 P_sell)
# ─────────────────────────────────────────────────────────────────────
def _run_lp_at_price(p_sell_const: float,
                      pv_times, pv_cf, load_8760,
                      avoided_base_8760, spot_8760,
                      lp_params, assets_config, transformer_kva,
                      cache_dir: Path = None,
                      grid_limit_kw=None):
    """跑一次 LP, 收益信号 P_sell 全 8760h 为常数."""
    p_sell_arr = np.full(8760, float(p_sell_const), dtype=float)
    data = _lp.make_lp_data(pv_times, pv_cf, load_8760,
                             p_buy_8760=avoided_base_8760,
                             p_sell_8760=p_sell_arr,
                             p_spot_8760=spot_8760,
                             grid_limit_kw=grid_limit_kw)

    def _run():
        return _lp.run_lp(lp_params, data, assets_config,
                          scenario='固定一口价', transformer_kva=transformer_kva)

    if cache_dir:
        key = hashlib.md5(pickle.dumps((
            round(p_sell_const, 6), pv_cf.tobytes(), load_8760.tobytes(),
            avoided_base_8760.tobytes(), spot_8760.tobytes(),
            lp_params, assets_config, transformer_kva,
            grid_limit_kw.tobytes() if grid_limit_kw is not None else None,
        ))).hexdigest()[:12]
        cp = cache_dir / f'quote_p{p_sell_const:.4f}_{key}.pkl'
        if cp.exists():
            with open(cp, 'rb') as f: return pickle.load(f)
        res = _run()
        cp.parent.mkdir(parents=True, exist_ok=True)
        with open(cp, 'wb') as f: pickle.dump(res, f)
        return res
    return _run()


def _irr_and_user_price(res: dict, project_years: int, config: dict):
    """从 LP 结果算 IRR + 用户综合电价 (后处理)."""
    from core.finance import compute_user_price_breakdown
    if res.get('状态') != 'Optimal':
        return None, None
    cf  = [-res['总投资(万元)'] * 1e4] + [res['年运营现金流(万元)'] * 1e4] * project_years
    irr = compute_irr(cf)

    df_h = res['logs']['hourly']
    green_kwh = float(df_h['绿电直供(kW)'].sum())
    grid_kwh  = float(df_h['电网买电(kW)'].sum())
    bd = compute_user_price_breakdown(
        green_kwh, grid_kwh,
        p_sell          = res.get('_p_sell_const', 0),  # 由调用方塞
        monthly_kwh     = config.get('monthly_kwh', []),
        hours_per_month = [744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744],
        td_volumetric   = config.get('td_volumetric',  0.15),
        sys_op_fee      = config.get('sys_op_fee',    0.035),
        gov_surcharge   = config.get('gov_surcharge', 0.028),
        line_loss_rate  = config.get('line_loss_rate', 0.0164),
        avg_lt_proxy    = config.get('avg_lt_proxy') or 0.3728,
        cap_demand_rate = config.get('cap_demand_rate', 21.6),
        declared_kw     = res.get('申报需量(kW)'),
        transformer_kva = config.get('transformer_kva'),
        avg_load_factor = config.get('avg_load_factor', 0.5),
    )
    return irr, bd.get('p_comprehensive')


# ─────────────────────────────────────────────────────────────────────
# 主反求逻辑
# ─────────────────────────────────────────────────────────────────────
def find_optimal_p_sell(
    pv_times, pv_cf, load_8760,
    avoided_base_8760, spot_8760,
    lp_params, assets_config, transformer_kva,
    project_years: int,
    config: dict,
    *,
    target_irr_pct: float = 8.0,
    user_price_cap: float = None,    # 双约束: 用户综合电价上限 (元/kWh), None=不约束
    p_lo: float = 0.20,
    p_hi: float = 0.80,
    tol_irr_pct: float = 0.05,        # 收敛容差 (IRR 绝对差 %, 默认 ±0.05%)
    max_iter: int = 15,
    cache_dir: Path = None,
    grid_limit_kw=None,
) -> dict:
    """二分反求一口价 P_sell.

    单约束模式 (user_price_cap=None):
        找 P_sell 使 IRR ≈ target_irr_pct

    双约束模式 (user_price_cap=X):
        找 P_sell 使 IRR ≥ target_irr_pct  AND  用户综合电价 ≤ X
        若同时满足: 返回最小 P_sell (对用户最有利)
        若不可行: 返回最接近可行的方案 + 标记 feasible=False

    返回 dict:
        {
            'ok': True/False,
            'optimal_p_sell': float,
            'achieved_irr_pct': float,
            'achieved_user_price': float,
            'iters': [{'iter','p_sell','irr_pct','user_price','pv_mwp','batt_mwh', ...}],
            'final_res': dict (LP raw result at optimal point),
            'feasible': bool (双约束时是否同时满足),
            'mode': 'single' | 'dual',
        }
    """
    mode = 'dual' if user_price_cap is not None else 'single'
    target_irr = float(target_irr_pct)
    target_irr_frac = target_irr / 100.0
    tol_frac = float(tol_irr_pct) / 100.0

    _emit('quote_back_start', mode=mode, target_irr_pct=target_irr,
          user_price_cap=user_price_cap, p_lo=p_lo, p_hi=p_hi,
          max_iter=max_iter)

    iters = []
    best = None  # 最接近的可行点 (双约束用)
    t_total = time.time()

    for k in range(max_iter):
        mid = (p_lo + p_hi) / 2
        t0 = time.time()
        res = _run_lp_at_price(
            mid, pv_times, pv_cf, load_8760,
            avoided_base_8760, spot_8760,
            lp_params, assets_config, transformer_kva,
            cache_dir=cache_dir,
            grid_limit_kw=grid_limit_kw,
        )
        res['_p_sell_const'] = mid

        if res.get('状态') != 'Optimal':
            _emit('quote_back_iter', iter=k+1, p_sell=round(mid, 4),
                  status='infeasible', secs=round(time.time()-t0, 1))
            # LP 不可行: 提高价格通常会更可行 (装机大利润高)
            p_lo = mid
            iters.append({'iter': k+1, 'p_sell': round(mid, 6),
                          'status': 'infeasible'})
            continue

        irr_frac, user_price = _irr_and_user_price(res, project_years, config)
        if irr_frac is None:
            _emit('quote_back_iter', iter=k+1, p_sell=round(mid, 4),
                  status='no_irr', secs=round(time.time()-t0, 1))
            iters.append({'iter': k+1, 'p_sell': round(mid, 6),
                          'status': 'no_irr'})
            p_lo = mid
            continue

        irr_pct = irr_frac * 100
        rec = {
            'iter':       k + 1,
            'p_sell':     round(mid, 6),
            'irr_pct':    round(irr_pct, 3),
            'user_price': round(user_price, 4) if user_price is not None else None,
            'pv_mwp':     round(res['光伏容量(kW)'] / 1000, 2),
            'batt_mwh':   round(res['储能容量(kWh)'] / 1000, 2),
            'wind_mw':    round(res.get('风电容量(kW)', 0) / 1000, 2),
            'annual_cf_wan': round(res['年运营现金流(万元)'], 1),
            'invest_wan':    round(res['总投资(万元)'], 1),
            'secs':       round(time.time() - t0, 1),
            'status':     'ok',
        }
        iters.append(rec)
        _emit('quote_back_iter', **rec)

        # ── 单约束: IRR 命中 target 即停 ──
        if mode == 'single':
            if abs(irr_pct - target_irr) < tol_irr_pct:
                break
            if irr_pct > target_irr:
                p_hi = mid
            else:
                p_lo = mid

        # ── 双约束: 先看 IRR, 再看用户电价 ──
        else:
            irr_ok   = irr_pct >= target_irr - tol_irr_pct
            price_ok = (user_price is not None and
                         user_price <= user_price_cap + 1e-4)
            rec['irr_ok'] = irr_ok
            rec['price_ok'] = price_ok
            if irr_ok and price_ok:
                # 都满足: 记下来, 再尝试更低 P_sell (对用户更友好)
                if best is None or mid < best['p_sell']:
                    best = rec | {'_res': res}
                p_hi = mid
            elif not irr_ok:
                # IRR 不够 → 提价
                p_lo = mid
            else:
                # IRR 够但用户电价超 → 降价 (P_sell 降, IRR 降, 用户电价降)
                p_hi = mid

    # ── 收敛 ──
    secs = round(time.time() - t_total, 1)
    if mode == 'dual':
        if best is not None:
            optimal = best
            feasible = True
        else:
            # 找最接近的: 优先满足 IRR 的里 user_price 最低的
            ok_irr = [r for r in iters if r.get('status') == 'ok'
                       and r['irr_pct'] >= target_irr - tol_irr_pct]
            if ok_irr:
                optimal = min(ok_irr, key=lambda r: r['user_price'] or 1e9)
            elif [r for r in iters if r.get('status') == 'ok']:
                optimal = max([r for r in iters if r.get('status') == 'ok'],
                              key=lambda r: r['irr_pct'])
            else:
                _emit('quote_back_done', ok=False, secs=secs)
                return {'ok': False, 'error': '所有迭代均不可行', 'iters': iters,
                        'mode': mode}
            feasible = False
    else:
        ok_iters = [r for r in iters if r.get('status') == 'ok']
        if not ok_iters:
            _emit('quote_back_done', ok=False, secs=secs)
            return {'ok': False, 'error': '所有迭代均不可行', 'iters': iters,
                    'mode': mode}
        optimal = min(ok_iters, key=lambda r: abs(r['irr_pct'] - target_irr))
        feasible = abs(optimal['irr_pct'] - target_irr) < tol_irr_pct

    _emit('quote_back_done', ok=True, secs=secs,
          optimal_p_sell=optimal['p_sell'],
          achieved_irr_pct=optimal['irr_pct'],
          achieved_user_price=optimal.get('user_price'),
          feasible=feasible, iters_count=len(iters))

    return {
        'ok':                  True,
        'mode':                mode,
        'feasible':            feasible,
        'optimal_p_sell':      optimal['p_sell'],
        'achieved_irr_pct':    optimal['irr_pct'],
        'achieved_user_price': optimal.get('user_price'),
        'pv_mwp':              optimal['pv_mwp'],
        'batt_mwh':            optimal['batt_mwh'],
        'wind_mw':             optimal.get('wind_mw', 0),
        'invest_wan':          optimal['invest_wan'],
        'annual_cf_wan':       optimal['annual_cf_wan'],
        'iters':               iters,
        'total_secs':          secs,
    }
