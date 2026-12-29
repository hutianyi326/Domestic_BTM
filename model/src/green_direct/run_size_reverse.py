# -*- coding: utf-8 -*-
"""绿电直连(风光储一体) · 最优容量 → 反求三档直供电价 流水线 (2026-07)

流程:
  ① 边际拐点定容 (case7 自投, solve_marginal_sizing, 边际阈值 4e-5):
     扫储能 min→上限(步长25MWh)跑自投调度, 算 −d(自投后等效电价)/d(储能),
     找边际【首次】跌到 4e-5(元/kWh 每 MWh)的拐点作最优储能; 风光用输入上下界.
     阈值可 params['marginal_threshold'] 覆盖(秦淮成稿口径: 4e-5→约138.6MWh@新电价).
  ② 锁定最优容量, 基于自投调度反求三档直供电价 (solve_equity_irr_price):
     二分年营收 M 卡【资本金(equity)后税 IRR = 6% / 7% / 8%】, 再反解 flat 直供电价.
  ③ 每档附逐年现金流拆分 + 首年收益.

收入口径: 余电上网(节点价, 自投调度已折) + 直供电价 × 绿电直供量(含储能保供).
1192 绿电直供口径(系统运行费/线损豁免).

输出: out_dir/size_reverse_result.json (最优容量/边界条件/定容侧指标/三档价+经评/逐年现金流)
      + standard_hourly.csv (定容点 8760 逐时调度 + 能量流分解)
      + cashflow_<档>.csv (每档逐年现金流)
"""
from __future__ import annotations
import os, sys, json
from pathlib import Path

_PKG = Path(__file__).parent
sys.path.insert(0, str(_PKG))

import numpy as np                                              # noqa: E402
from core.standard_io import load_standard_input               # noqa: E402
from core.optimizer import GreenDirectOptimizer                # noqa: E402
from core.solve_price import solve_standard_price              # noqa: E402
from core import gd_finance                                    # noqa: E402
import run_standard                                            # noqa: E402

DEFAULT_TARGETS = [('irr_equity', 6.0), ('irr_equity', 7.0), ('irr_equity', 8.0)]


def solve_marginal_sizing(data, params, assets, threshold=4e-5, step_mwh=25.0, callback=print):
    """
    扫描 Cb (min, min+step, ... 上限 MWh) 跑 case7 (自投模式), 计算离散边际 -dP/dCb
    (每 MWh 储能再降的自投后等效电价 元/kWh), 用【绝对阈值判据】定容:
      找边际【首次】下降到 threshold(默认 4e-5, 即每再加 1MWh 储能只再降 4e-5 元/kWh)
      的拐点, 线性插值出对应 Cb → 最优储能; 风光用输入上下界.
    这是秦淮成稿采用的口径(用户综合电价边际降幅拐点). 阈值可经 params['marginal_threshold'] 覆盖。
    注: 曲线通常较平, 阈值 3.75 vs 4.0(x1e-5) 可差数十 MWh, 故阈值须与电价口径配套使用。
    """
    from run_self_invest import attach_self_invest_finance
    min_batt_kwh = float(assets['batt']['min'])
    max_batt_kwh = float(assets['batt']['max'])
    min_batt_mwh = min_batt_kwh / 1000.0
    max_batt_mwh = max_batt_kwh / 1000.0

    scan_mwhs = []
    curr = min_batt_mwh
    while curr < max_batt_mwh:
        scan_mwhs.append(curr)
        curr += float(step_mwh)
    if not scan_mwhs or scan_mwhs[-1] < max_batt_mwh:
        scan_mwhs.append(max_batt_mwh)

    callback(f"  [Sizing] 储能扫描范围: {scan_mwhs} MWh (步长 {step_mwh} MWh, 目标边际阈值 {threshold*1e5:.2f}e-5)")

    cbs_mwh = []
    prices = []
    runs = {}

    for cb_mwh in scan_mwhs:
        cb_kwh = cb_mwh * 1000.0
        a2 = {k: dict(v) for k, v in assets.items()}
        a2['batt']['min'] = cb_kwh
        a2['batt']['max'] = cb_kwh

        opt = GreenDirectOptimizer(params, data, callback=lambda m: None)
        r = opt.run(case_id=7, assets_config=a2)
        if r.get('状态') != 'Optimal':
            callback(f"    Cb={cb_mwh}MWh 求解非 Optimal: {r.get('状态')}")
            continue

        attach_self_invest_finance(r, params)
        ev = r.get('等效电价', {})
        p = ev.get('自投后等效电价_raw', ev.get('自投后等效电价(元/kWh)'))  # 优先未舍入值
        if p is not None:
            cbs_mwh.append(cb_mwh)
            prices.append(p)
            runs[cb_mwh] = r
            callback(f"    Cb={cb_mwh:6.1f} MWh -> 自投后等效电价 P={p:.4f} 元/kWh")

    if len(prices) < 2:
        raise ValueError("边际拐点定容扫描失败，有效求解点少于 2 个")

    # 计算离散边际, 采用【左端点】口径: 区间 [Cb_i, Cb_{i+1}] 的边际(下一 MWh 的降价)
    # 归属于左端 Cb_i —— "在容量 Cb_i 处, 再加 1MWh 只再降 m 元/kWh"。m 跌破阈值即在 Cb_i 停。
    marginals = []
    edges = []               # 左端点 (Cb_i)
    for i in range(len(prices) - 1):
        d_p = prices[i+1] - prices[i]
        d_cb = cbs_mwh[i+1] - cbs_mwh[i]
        m = - d_p / d_cb
        marginals.append(m)
        edges.append(cbs_mwh[i])
        callback(f"    区间 {cbs_mwh[i]} -> {cbs_mwh[i+1]} MWh (@左端 {cbs_mwh[i]:.1f} MWh): 边际 = {m*1e5:.2f} x 10^-5")

    # 绝对阈值判据: 边际【首次】跌到 threshold 处即拐点 (曲线随储能单调下降 → 首个 ≤阈值 的左端点)
    callback(f"    [Sizing] 目标边际阈值 = {threshold*1e5:.2f}e-5")
    cb_target_mwh = None
    for i in range(len(marginals)):
        if marginals[i] <= threshold:
            if i == 0:
                cb_target_mwh = edges[0]
            else:
                m_prev = marginals[i-1]; m_curr = marginals[i]
                denom = m_prev - m_curr
                if denom > 1e-12:
                    cb_target_mwh = edges[i-1] + (edges[i] - edges[i-1]) * (m_prev - threshold) / denom
                else:
                    cb_target_mwh = edges[i]
            break

    if cb_target_mwh is None:
        # 边际全程仍高于阈值 (储能一直划算) → 取最大储能
        cb_target_mwh = cbs_mwh[-1]
        callback(f"    边际全程 > {threshold*1e5:.2f}e-5 -> 取最大储能 {cb_target_mwh:.1f} MWh")
    else:
        callback(f"    [Sizing] 边际阈值 {threshold*1e5:.2f}e-5 拐点: {cb_target_mwh:.3f} MWh")

    cb_target_kwh = cb_target_mwh * 1000.0
    a2 = {k: dict(v) for k, v in assets.items()}
    a2['batt']['min'] = cb_target_kwh
    a2['batt']['max'] = cb_target_kwh
    opt = GreenDirectOptimizer(params, data, callback=lambda m: None)
    res_final = opt.run(case_id=7, assets_config=a2)
    attach_self_invest_finance(res_final, params)
    
    return cb_target_kwh, res_final


def solve_equity_irr_price(target_equity_irr_pct, capex_wan, direct_gen_gwh, export_revenue_wan, params,
                           fixed_price=None):
    """
    二分【直供电价 P】卡资本金后税 IRR, 支持逐年发电衰减 + 可选评价年限(如光伏25年)。
    第 y 年 直供量/上网量 = 首年 × (1-衰减)^(y-1); 年营收 = P×直供量×100 + 上网收入(同衰减)。
    资本金税后CF_y = 营收 - 运维 - 所得税 - 0.75×利息 - 还本 + 残值 - 换电池。
    衰减=0 且 sim_years=project_years 时, 与旧【二分营收M】口径数值等价。

    fixed_price 给定(元/kWh)时【指定直供价模式】: 跳过二分, 直接以该价评估经济性
    (返回 metrics 中 irr/irr_equity/回收期/NPV 均为该价下的正向结果, target 参数忽略)。
    """
    import numpy_financial as npf
    project_years = int(params.get('project_years', 20))
    sim_years = int(params.get('sim_years') or project_years)     # 评价/仿真年限(默认=项目年限)
    loan_ratio = float(params.get('loan_ratio', 0.70))
    loan_rate = float(params.get('loan_rate', 0.05))
    loan_years = int(params.get('loan_years', 15))
    deprec_years = int(params.get('deprec_years', 15))
    residual_rate = float(params.get('residual_rate', 0.05))
    om_rate = float(params.get('om_rate', 0.02))
    om_growth = float(params.get('om_growth', 0.0) or 0.0)
    fixed_annual_wan = float(params.get('FIXED_ANNUAL_COST', 0.0))
    income_tax = float(params.get('income_tax', 0.25))
    discount = float(params.get('discount_rate', 0.06))

    # ── 衰减 (风/光 分列, 缺省回退单一 gen_degradation) ──
    _g = float(params.get('gen_degradation', 0.0) or 0.0)
    wind_degr = float(params.get('wind_degr', _g) or 0.0)
    pv_degr   = float(params.get('pv_degr', _g) or 0.0)
    wind_kw = float(params.get('_wind_kw', 0) or 0); pv_kw = float(params.get('_pv_kw', 0) or 0)
    lp_gen = float(params.get('_lp_gen_gwh', 0) or 0)
    export_gwh0 = float(params.get('_export_gwh0', 0.0) or 0.0)
    wind_hours = params.get('wind_hours'); pv_hours = params.get('pv_hours')
    have_hours = bool(wind_hours and pv_hours and lp_gen > 0)
    gen_w1 = wind_kw * float(wind_hours) / 1e6 if wind_hours else 0.0
    gen_p1 = pv_kw * float(pv_hours) / 1e6 if pv_hours else 0.0

    # 风电退役年(之后仅光伏尾段, 上网按 tail_pv_price 折算); 缺省=sim_years(不退役)
    wind_life = min(int(params.get('wind_life') or sim_years), sim_years)
    tail_pv_price = float(params.get('tail_pv_price', 0.1) or 0.1)

    def _mult(y):     # 逐年发电系数(折利用小时+风光各自衰减, 归一到 LP 年发电)
        if have_hours:
            return (gen_w1 * (1 - wind_degr) ** (y - 1) + gen_p1 * (1 - pv_degr) ** (y - 1)) / lp_gen
        return (1 - pv_degr) ** (y - 1)

    # ── 运维: 逐段(元/kW) + 大修(万) + 委托运维 + 用地; 缺省回退单值/占capex% ──
    def _band(vals, y, width=5):
        return float(vals[min((y - 1) // width, len(vals) - 1)]) if vals else 0.0
    def _overhaul(y):
        for seg in (params.get('overhaul_bands') or []):
            s, e, v = seg
            if s <= y <= e:
                return float(v)
        return 0.0
    wind_om_bands = params.get('wind_om_bands'); pv_om_bands = params.get('pv_om_bands')
    wind_om = params.get('wind_om_per_kw'); pv_om = params.get('pv_om_per_kw')
    storage_overhaul_wan = float(params.get('storage_overhaul_wan', 0.0) or 0.0)
    storage_om_per_wh = float(params.get('storage_om_per_wh', 0.0) or 0.0)   # 储能运维 元/Wh·年
    storage_om_post_wty = float(params.get('storage_om_post_warranty_per_wh', 0.0) or 0.0)  # 质保期满后加价
    storage_wty_years = int(params.get('storage_warranty_years', 5) or 0)                # 质保年限
    storage_om_growth = float(params.get('storage_om_growth', 0.0) or 0.0)               # 年增(线性)
    _stor_kwh = float(params.get('_storage_kwh', 0) or 0)
    staff_om_wan = float(params.get('staff_om_wan', 0.0) or 0.0)
    # ── 用地租金: 直接填年总额, 或按【占地】随定容结果自动推算 ──
    #   痛点: 定容前不知道光伏做多大, 也就不知道占多少亩, 没法预先填年租金总额。
    #   解法: 填单价(元/亩·年) + 亩/MW 系数, 用 LP 定出来的容量现算 —— 容量变租金跟着变。
    #   光伏默认 25 亩/MW(地面电站常用口径); 风电占地口径差异大(仅机位+道路永久占地),
    #   默认 0 = 不计, 需要时自行填系数。
    land_rent_wan = float(params.get('land_rent_wan', 0.0) or 0.0)
    _rent_per_mu = float(params.get('land_rent_per_mu', 0.0) or 0.0)      # 元/亩·年
    if _rent_per_mu > 0:
        _mu_pv = float(params.get('mu_per_mw_pv', 25.0) or 0.0)
        _mu_wd = float(params.get('mu_per_mw_wind', 0.0) or 0.0)
        _mu_total = (pv_kw / 1000.0) * _mu_pv + (wind_kw / 1000.0) * _mu_wd
        land_rent_wan = _mu_total * _rent_per_mu / 1e4                     # 万元/年
        params['_land_mu_total'] = round(_mu_total, 1)                     # 供报告/边界条件展示
        params['_land_rent_wan_calc'] = round(land_rent_wan, 2)
    fixed_om_wan = float(params.get('fixed_om_wan', 0.0) or 0.0)
    extra_fixed_wan = float(params.get('extra_fixed_cost_wan', 0.0) or 0.0)
    have_detailed = bool(wind_om_bands or pv_om_bands or wind_om is not None or pv_om is not None)

    def _om_year(y):
        om = 0.0
        if y <= wind_life:                                     # 风电运维仅到退役年
            om += wind_kw * (_band(wind_om_bands, y) if wind_om_bands else float(wind_om or 0)) / 1e4
        om += pv_kw * (_band(pv_om_bands, y) if pv_om_bands else float(pv_om or 0)) / 1e4  # 光伏全程
        om += _overhaul(y)
        if y <= wind_life:                                     # 储能运维(元/Wh·年) + 大修(万/年), 储能运行期内
            # V3.4.2 口径: 基础单价 + 质保期满后加价, 按年线性增长 (缺省 0 = 旧口径单一单价)
            _som = storage_om_per_wh + (storage_om_post_wty if y > storage_wty_years else 0.0)
            om += _stor_kwh * 1000.0 * _som * (1.0 + storage_om_growth * (y - 1)) / 1e4
            om += storage_overhaul_wan
        if staff_om_wan or land_rent_wan:                     # 委托运维仅到退役年, 用地全程(光伏场区)
            om += (staff_om_wan + land_rent_wan) if y <= wind_life else land_rent_wan
        else:
            om += fixed_om_wan if y <= wind_life else 0.0
        om += extra_fixed_wan
        # 固定年成本(升压站/外线/VPP 年化)不在此计: 用户填报时这些投资已计入「固定造价」(总投资),
        #   再按年成本计一次就重复了。08-27 曾在此补计, 09-17 用户确认后回退, 不要再加回来。
        return om

    # ── 储能电芯更换 ──
    storage_kwh = float(params.get('_storage_kwh', 0) or 0)
    costb = float(params.get('costb', 700) or 700)
    if params.get('cell_replace_frac') is not None and params.get('cell_replace_year'):
        repl_wan = float(params['cell_replace_frac']) * (storage_kwh * costb / 1e4)
        repl_year = int(params['cell_replace_year'])
    else:
        repl_wan = float(params.get('batt_capex_wan', 0.0) or 0.0)
        repl_year = int(params.get('batt_replace_year', 0) or 0)
    # 换电池对齐储能: 资本化 + 折旧税盾(不再当年一次性税后流出). 新电池折旧年限 0=自动取剩余年限.
    repl_deprec_years = int(params.get('batt_replace_deprec_years', 0) or 0)
    _repl_dep = gd_finance.repl_dep_schedule(repl_wan, repl_year, repl_deprec_years,
                                             residual_rate, sim_years)

    equity = capex_wan * (1 - loan_ratio)
    loan = capex_wan * loan_ratio
    deprec_annual = capex_wan * (1 - residual_rate) / deprec_years
    principal = [loan / loan_years if (loan_years > 0 and y <= loan_years) else 0.0 for y in range(1, sim_years + 1)]
    bal = loan
    interest = []
    for y in range(1, sim_years + 1):
        interest.append(bal * loan_rate if (loan_years > 0 and y <= loan_years) else 0.0)
        bal -= principal[y - 1]

    mult = [_mult(y) for y in range(1, sim_years + 1)]
    # 简单运维分支(未填运维分段)也要计【用地租金 / 委托运维】——
    #   这两项是项目级固定成本, 不该因为"运维怎么填"而消失。
    #   坑: 之前只有详细分支的 _om_year 计它们, 简单分支静默丢弃, 但报告的"边界条件"
    #   照样把亩数与年租金印出来 → 报告声称的成本没进现金流(账实不符)。
    def _om_year_simple(y):
        om = (capex_wan * om_rate + fixed_annual_wan) * ((1.0 + om_growth) ** (y - 1)) + extra_fixed_wan
        om += land_rent_wan                                   # 用地全程计
        if y <= wind_life:
            om += staff_om_wan                                # 委托运维仅到退役年
        return om

    om_y = ([_om_year(y) for y in range(1, sim_years + 1)] if have_detailed
            else [_om_year_simple(y) for y in range(1, sim_years + 1)])

    # ── 逐年能量与营收: 1..wind_life 全系统直供(受 P); 之后仅光伏@tail_pv_price(不受 P) ──
    def _pv_gen(y):
        return (pv_kw * float(pv_hours) / 1e6 * (1 - pv_degr) ** (y - 1)) if pv_hours else 0.0
    vol_y = []; exp_gwh_y = []; fixed_rev_y = []; pcoef_y = []; tail_y = []
    for y in range(1, sim_years + 1):
        if y <= wind_life:
            vol = direct_gen_gwh * mult[y - 1]
            vol_y.append(vol); exp_gwh_y.append(export_gwh0 * mult[y - 1])
            fixed_rev_y.append(export_revenue_wan * mult[y - 1]); pcoef_y.append(vol * 100.0); tail_y.append(False)
        else:
            g = _pv_gen(y)                                     # 尾段: 仅光伏, 全部按 tail_pv_price(含税)计
            vol_y.append(g); exp_gwh_y.append(0.0)
            fixed_rev_y.append(g * tail_pv_price * 100.0); pcoef_y.append(0.0); tail_y.append(True)

    def _cf_zibj_for_price(P):
        cfs = [-equity]
        for y in range(1, sim_years + 1):
            rev = pcoef_y[y - 1] * P + fixed_rev_y[y - 1]
            dep = (deprec_annual if y <= deprec_years else 0.0) + _repl_dep[y]   # +换电折旧税盾
            ir = interest[y - 1]; pr = principal[y - 1]
            res = capex_wan * residual_rate if y == sim_years else 0.0
            repl = repl_wan if (repl_year and y == repl_year) else 0.0
            tax = income_tax * max(0.0, rev - om_y[y - 1] - dep - ir)   # 利息据实抵税(无正应税所得则不抵)
            cfs.append(rev - om_y[y - 1] - tax - ir - pr + res - repl)  # 扣全额利息
        return cfs

    def _cf_quan_for_price(P):     # 全投资口径(无利息/还本, 初始投入=总投资)
        cfs = [-capex_wan]
        for y in range(1, sim_years + 1):
            rev = pcoef_y[y - 1] * P + fixed_rev_y[y - 1]
            dep = (deprec_annual if y <= deprec_years else 0.0) + _repl_dep[y]   # +换电折旧税盾
            res = capex_wan * residual_rate if y == sim_years else 0.0
            repl = repl_wan if (repl_year and y == repl_year) else 0.0
            tax = income_tax * max(0.0, rev - om_y[y - 1] - dep)
            cfs.append(rev - om_y[y - 1] - tax + res - repl)
        return cfs

    # 二分【直供电价 P】(元/kWh) 卡 资本金(equity) 或 全投资(quan) 后税 IRR
    _basis = str(params.get('irr_basis', 'equity')).lower()
    _cf_fn = _cf_quan_for_price if _basis in ('quan', '全投资') else _cf_zibj_for_price
    if fixed_price is not None:
        # 指定直供价模式: 直接取给定价, 不反求
        price = float(fixed_price)
    else:
        lo_p, hi_p = 0.0, 5.0
        target_irr = target_equity_irr_pct / 100.0
        for _ in range(100):
            P = (lo_p + hi_p) / 2.0
            irr = npf.irr(_cf_fn(P))
            if irr is None or np.isnan(irr):
                lo_p = P
                continue
            if irr < target_irr:
                lo_p = P
            else:
                hi_p = P
        price = (lo_p + hi_p) / 2.0

    # 构造最终现金流拆分表 (逐年含直供量/收入分解)
    cf_table = []
    cf_table.append({
        '年份': 0, '绿电直供量(GWh)': 0.0, '余电上网量(GWh)': 0.0,
        '直供收入': 0.0, '上网收入': 0.0, '毛降本': 0.0, '运维': 0.0, '折旧': 0.0,
        '利息': 0.0, '还本': 0.0, '换电池': 0.0, '残值': 0.0, '应纳税所得': 0.0, '所得税': 0.0,
        '全投资税后CF': round(-capex_wan, 1), '资本金税后CF': round(-equity, 1),
        '全投资累计折现': round(-capex_wan, 1), '资本金累计折现': round(-equity, 1)
    })

    cum_q = -capex_wan
    cum_z = -equity
    for y in range(1, sim_years + 1):
        vol = vol_y[y - 1]
        rev = pcoef_y[y - 1] * price + fixed_rev_y[y - 1]
        if tail_y[y - 1]:                         # 尾段仅光伏@0.1: 记为直供收入, 无上网
            dir_rev = fixed_rev_y[y - 1]; exp_rev = 0.0
        else:
            dir_rev = pcoef_y[y - 1] * price; exp_rev = fixed_rev_y[y - 1]
        om = om_y[y - 1]
        dep = (deprec_annual if y <= deprec_years else 0.0) + _repl_dep[y]   # +换电折旧税盾
        ir = interest[y - 1]
        pr = principal[y - 1]
        repl = repl_wan if (repl_year and y == repl_year) else 0.0
        res = capex_wan * residual_rate if y == sim_years else 0.0

        taxable_q = max(0.0, rev - om - dep)
        tax_q = taxable_q * income_tax
        cf_q = rev - om - tax_q - repl + res
        tax_z = income_tax * max(0.0, rev - om - dep - ir)         # 资本金口径: 利息据实抵税
        cf_z = rev - om - tax_z - ir - pr - repl + res             # 扣全额利息

        cum_q += cf_q / ((1 + discount) ** y)
        cum_z += cf_z / ((1 + discount) ** y)

        cf_table.append({
            '年份': y, '绿电直供量(GWh)': round(vol, 3), '余电上网量(GWh)': round(exp_gwh_y[y - 1], 3),
            '直供收入': round(dir_rev, 1), '上网收入': round(exp_rev, 1),
            '毛降本': round(rev, 1), '运维': round(om, 1), '折旧': round(dep, 1),
            '利息': round(ir, 1), '还本': round(pr, 1), '换电池': round(repl, 1),
            '残值': round(res, 1), '应纳税所得': round(taxable_q, 1), '所得税': round(tax_q, 1),
            '全投资税后CF': round(cf_q, 1), '资本金税后CF': round(cf_z, 1),
            '全投资累计折现': round(cum_q, 1), '资本金累计折现': round(cum_z, 1)
        })

    cf_quan = [-capex_wan] + [row['全投资税后CF'] for row in cf_table[1:]]
    cf_zibj = [-equity] + [row['资本金税后CF'] for row in cf_table[1:]]
    
    def _irr(cfs):
        try:
            v = npf.irr(cfs)
            return float(v * 100) if v == v and abs(v) != float('inf') else None
        except Exception:
            return None
            
    def _pb(cfs, dr):
        from core.gd_finance import _dynamic_payback
        v = _dynamic_payback(cfs, dr)
        return round(v, 2) if v is not None else None

    metrics = {
        'price': price,
        'irr': _irr(cf_quan),
        'pb': _pb(cf_quan, discount),                  # 全投资 动态回收期
        'pb_static': _pb(cf_quan, 0.0),                # 全投资 静态回收期
        'pb_equity': _pb(cf_zibj, discount),           # 资本金 动态回收期
        'pb_equity_static': _pb(cf_zibj, 0.0),         # 资本金 静态回收期
        'npv': round(float(npf.npv(discount, cf_quan)), 1) if npf else 0.0,
        'npv_equity': round(float(npf.npv(discount, cf_zibj)), 1) if npf else 0.0,
        'irr_equity': _irr(cf_zibj),
        'invest_wan': capex_wan,
        'sim_years': sim_years,
        'wind_degradation': wind_degr,
        'pv_degradation': pv_degr,
        'cashflow_table': cf_table,
    }
    return metrics


def _run_case7_locked(data, params, assets, batt_kwh, wind_kw=None, pv_kw=None):
    """锁定容量跑一次 case7 自投调度 + 挂财评. 返回 res(含 revenue_breakdown/等效电价/经评后税)."""
    from run_self_invest import attach_self_invest_finance
    a2 = {k: dict(v) for k, v in assets.items()}
    a2['batt']['min'] = a2['batt']['max'] = float(batt_kwh)
    if wind_kw is not None:
        a2['wind']['min'] = a2['wind']['max'] = float(wind_kw)
    if pv_kw is not None:
        a2['pv']['min'] = a2['pv']['max'] = float(pv_kw)
    r = GreenDirectOptimizer(params, data, callback=lambda m: None).run(case_id=7, assets_config=a2)
    if r.get('状态') == 'Optimal':
        attach_self_invest_finance(r, params)
    return r


def _scan_self_invest_curve(data, params, assets, step_mwh, callback):
    """扫储能 (min→上限, 步长 step_mwh) 逐点跑 case7 自投, 返回 (cbs_mwh, prices_raw, pbs)."""
    min_mwh = float(assets['batt']['min']) / 1e3
    max_mwh = float(assets['batt']['max']) / 1e3
    scan = []; c = min_mwh
    while c < max_mwh:
        scan.append(c); c += float(step_mwh)
    if not scan or scan[-1] < max_mwh:
        scan.append(max_mwh)
    callback(f"  [Sizing] 储能扫描范围: {scan} MWh (步长 {step_mwh} MWh)")
    cbs = []; prices = []; pbs = []
    for cb in scan:
        r = _run_case7_locked(data, params, assets, cb * 1e3)
        if r.get('状态') != 'Optimal':
            callback(f"    Cb={cb}MWh 非 Optimal: {r.get('状态')}"); continue
        ev = r.get('等效电价') or {}
        p = ev.get('自投后等效电价_raw', ev.get('自投后等效电价(元/kWh)'))
        pb = (r.get('经评后税') or {}).get('全投资PB年')
        if p is None:
            continue
        cbs.append(cb); prices.append(p); pbs.append(pb)
        callback(f"    Cb={cb:6.1f} MWh -> 自投后等效电价 P={p:.5f}  全投资PB={pb}")
    if len(cbs) < 2:
        raise ValueError("储能扫描失败，有效求解点少于 2 个")
    return cbs, prices, pbs


# 按价定容的评价指标 → 「三档反求」档里的字段
_PS_KEY = {('irr', 'equity'): '资本金IRR%', ('irr', 'quan'): '全投资IRR%',
           ('npv', 'equity'): '资本金NPV万', ('npv', 'quan'): '全投资NPV万'}


def _price_sizing_scan(data, params, assets, step_mwh, retail_price, metric, callback, refine=True):
    """按指定绿电直供到户价定容 (2026-10-29): 扫储能 (min→上限, 步长 step_mwh) 逐点跑 case7 自投,
    在该到户价下正向评经济性 (与 targets 里 'price' 档同一口径), 取指标最高的储能容量。
    指标 = metric('irr'|'npv') × params['irr_basis'](资本金/全投资)。
    refine: 粗扫最优点左右两个区间各再按 step/5 细扫, 曲线平时少走一大步。
    返回 (最优 MWh, 最优点 case7 结果, 扫描表 rows, 指标字段名)。"""
    basis = 'quan' if str(params.get('irr_basis', 'equity')).lower() in ('quan', '全投资') else 'equity'
    key = _PS_KEY[(metric, basis)]
    min_mwh = float(assets['batt']['min']) / 1e3
    max_mwh = float(assets['batt']['max']) / 1e3
    scan = []; c = min_mwh
    while c < max_mwh:
        scan.append(round(c, 6)); c += float(step_mwh)
    if not scan or scan[-1] < max_mwh:
        scan.append(max_mwh)
    callback(f"  [按价定容] 到户价 {retail_price:g} 元/kWh, 取 {key} 最高; 储能扫描 {scan} MWh")
    rows, runs = {}, {}
    _quiet = lambda m: None
    tag = f'price_{retail_price}'

    def _eval(cb):
        if cb in rows:
            return
        r = _run_case7_locked(data, params, assets, cb * 1e3)
        if r.get('状态') != 'Optimal':
            callback(f"    Cb={cb:.1f}MWh 非 Optimal: {r.get('状态')}"); return
        m = _reverse_price_endpoint(r, params, [('price', retail_price)], _quiet)['三档反求'].get(tag) or {}
        if 'error' in m:
            callback(f"    Cb={cb:.1f}MWh 评价失败: {m['error']}"); return
        rows[cb] = {'储能(MWh)': round(cb, 2),
                    '风电(MW)': round(float(r.get('风电容量(kW)', 0)) / 1e3, 1),
                    '光伏(MW)': round(float(r.get('光伏容量(kW)', 0)) / 1e3, 1),
                    '总投资(万元)': round(float(r.get('总投资(万元)', 0)), 0),
                    '绿电直供量(GWh)': m.get('绿电直供量(GWh)'),
                    '资本金IRR%': m.get('资本金IRR%'), '全投资IRR%': m.get('全投资IRR%'),
                    '资本金NPV万': m.get('资本金NPV万'), '全投资NPV万': m.get('全投资NPV万'),
                    '资本金动态回收期年': m.get('资本金动态回收期年'), '全投资动态回收期年': m.get('全投资动态回收期年')}
        runs[cb] = r
        callback(f"    Cb={cb:6.1f} MWh -> {key}={rows[cb][key]}")

    def _best():
        return max(rows, key=lambda cb: (rows[cb][key] if rows[cb][key] is not None else float('-inf'), -cb))

    for cb in scan:
        _eval(cb)
    if not rows:
        raise ValueError("储能扫描失败，没有可行点")
    if refine and len(scan) > 1:
        b = _best(); i = scan.index(b)
        lo, hi = scan[max(i - 1, 0)], scan[min(i + 1, len(scan) - 1)]
        fine = (hi - lo) / 10.0
        if fine > 1e-6:
            callback(f"  [按价定容] 在 {lo:.1f}~{hi:.1f} MWh 内按 {fine:.2f} MWh 细扫")
            for k in range(1, 10):
                _eval(round(lo + k * fine, 6))
    b = _best()
    callback(f"  [按价定容] 最优储能 {b:.2f} MWh, {key}={rows[b][key]}")
    return b, runs[b], [rows[c] for c in sorted(rows)], key


def _marginal_cutoff_mwh(cbs, prices, threshold, callback):
    """效率拐点: 左端口径边际 -dP/dCb 【首次】跌到 threshold 的插值 Cb(MWh). 全程>阈值→None."""
    marg = []; edge = []
    for i in range(len(prices) - 1):
        m = -(prices[i + 1] - prices[i]) / (cbs[i + 1] - cbs[i])
        marg.append(m); edge.append(cbs[i])
        callback(f"    区间 {cbs[i]}->{cbs[i+1]} MWh (@左端 {cbs[i]:.1f}): 边际 = {m*1e5:.2f} x 10^-5")
    for i in range(len(marg)):
        if marg[i] <= threshold:
            if i == 0:
                return edge[0]
            mp, mc = marg[i - 1], marg[i]; d = mp - mc
            return edge[i - 1] + (edge[i] - edge[i - 1]) * (mp - threshold) / d if d > 1e-12 else edge[i]
    return None


def _auto_threshold(cbs, prices, callback, sep=0.25e-5, tgt=(80.0, 120.0), fine=0.05e-5):
    """自动寻优双阈值: 固定"紧−松=sep(默认0.25e-5)", 使定容区间宽度(上端−下端)落入 tgt=(80,120] MWh.
       曲线只扫一次, 任意阈值对的宽度都由缓存曲线插值秒算 → 寻优几乎零额外耗时.
       做法: 在整条边际区间内扫紧阈值(细步), 排除"双封顶"(紧松都到扫描上限)的无效点,
       取宽度落入窗口且储能最小(紧阈值最大)的一对; 若窗口不可达(曲线太陡)则取宽度最接近窗口中点的一对.
    """
    lo_t, hi_t = float(tgt[0]), float(tgt[1]); ceil = float(cbs[-1])
    margs = [-(prices[i + 1] - prices[i]) / (cbs[i + 1] - cbs[i]) for i in range(len(prices) - 1)]
    m_hi, m_lo = max(margs), min(margs)

    def _band(hi):
        c_hi = _marginal_cutoff_mwh(cbs, prices, hi, lambda m: None)          # 紧→下端(小)
        c_lo = _marginal_cutoff_mwh(cbs, prices, hi - sep, lambda m: None)    # 松→上端(大)
        c_hi = ceil if c_hi is None else c_hi
        c_lo = ceil if c_lo is None else c_lo
        return (c_lo - c_hi), c_hi, c_lo

    cand = []
    hi = m_hi + sep
    while hi > m_lo - 1e-9:
        b, c_hi, c_lo = _band(hi)
        if not (c_hi >= ceil - 1e-6 and c_lo >= ceil - 1e-6):     # 排除双封顶
            cand.append((hi, b, c_hi, c_lo))
        hi -= fine
    inwin = [c for c in cand if lo_t < c[1] <= hi_t]
    if inwin:
        pick = max(inwin, key=lambda c: c[0])                     # 落窗口: 取紧阈值最大(储能最小)
        note = ''
    elif cand:
        pick = min(cand, key=lambda c: abs(c[1] - (lo_t + hi_t) / 2.0))  # 不可达: 最接近窗口中点
        note = ' (窗口内不可达, 取最接近)'
    else:
        return 3.15e-5, 3.0e-5                                    # 兜底: 回退默认
    hi, fb, c_hi, c_lo = pick
    callback(f"  [自动寻优阈值] 紧 {hi*1e5:.3f}e-5 / 松 {(hi-sep)*1e5:.3f}e-5 → 区间 [{c_hi:.1f}, {c_lo:.1f}] MWh "
             f"(宽 {fb:.1f}, 目标 {lo_t:.0f}~{hi_t:.0f}){note}")
    return hi, hi - sep


def _knee_detect(cbs, prices, callback, min_frac=0.5):
    """膝盖检测(定容锚拐点): 边际(左端 −dP/dCb)【单步降幅最大】处 = 高价值肩部末端.
       返回该拐点容量 MWh. 曲线抬高/漂移时自适应(找形状拐点, 不依赖绝对阈值).
       min_frac: 只在边际仍 ≥ min_frac×峰值边际 的区段里找拐点, 避免误落到尾部小波动.
    """
    marg = [-(prices[i + 1] - prices[i]) / (cbs[i + 1] - cbs[i]) for i in range(len(prices) - 1)]
    if len(marg) < 2:
        return cbs[-1]
    m_peak = max(marg)
    best_drop, best_cb = -1.0, cbs[len(cbs) // 2]
    for i in range(1, len(marg)):
        drop = marg[i - 1] - marg[i]                 # 从上一区段到本区段的边际降幅
        if marg[i - 1] < min_frac * m_peak:          # 已进入低边际尾部, 不再算拐点
            break
        if drop > best_drop:
            best_drop, best_cb = drop, cbs[i]        # 拐点容量 = 降幅最大区段的左端(肩部末端)
    callback(f"  [膝盖检测] 峰值边际 {m_peak*1e5:.2f}e-5; 最陡降 {best_drop*1e5:.2f}e-5 "
             f"→ 定容取拐点 {best_cb:.1f} MWh")
    return best_cb


def _payback_limit_mwh(cbs, pbs, target_pb, callback):
    """回收红线: 全投资后税PB 随储能递增, 【首次】超过 target_pb 的插值 Cb(MWh). 全程≤目标→None(封顶)."""
    xs = [c for c, pb in zip(cbs, pbs) if pb is not None]
    ys = [pb for pb in pbs if pb is not None]
    if len(xs) < 2:
        return None
    for i in range(len(ys)):
        if ys[i] > target_pb:
            if i == 0:
                return xs[0]
            yp, yc = ys[i - 1], ys[i]; d = yc - yp
            return xs[i - 1] + (xs[i] - xs[i - 1]) * (target_pb - yp) / d if d > 1e-12 else xs[i]
    return None


_LABEL = {'irr_equity_6.0': '卡资本金IRR=6%', 'irr_equity_7.0': '卡资本金IRR=7%',
          'irr_equity_8.0': '卡资本金IRR=8%'}


def _reverse_price_endpoint(res_fwd, params, targets, callback):
    """给一个自投调度结果 → 反求三档直供电价 + 组装 {容量/总投资/定容侧指标/三档反求}."""
    rb = res_fwd.get('revenue_breakdown') or {}
    direct_gen_gwh = float(rb.get('绿电直供量(GWh)', 0))
    export_revenue_wan = float(rb.get('余电上网收入(万元/年)', 0))
    export_gwh0 = float(rb.get('余电上网量(GWh)', 0) or 0)
    # 【经评不计余电上网收入】口径: LP 照旧(仍按上网收益定容), 只是现金流/反价不认这笔钱。
    #   上网【电量】仍如实展示 —— 电确实送出去了, 只是收入不归项目(归电网/业主)。
    #   收口在这一处: 反求三档、逐年现金流、毛收益、LCOE 全部从 export_revenue_wan 取数。
    _excl_exp = bool(params.get('EXCLUDE_EXPORT_REVENUE', False))
    if _excl_exp:
        params['_export_revenue_excluded_wan'] = round(export_revenue_wan, 2)   # 留档: 被剔除了多少
        export_revenue_wan = 0.0
    capex_wan = float(res_fwd.get('总投资(万元)', 0))
    caps = {'wind': float(res_fwd.get('风电容量(kW)', 0)),
            'pv': float(res_fwd.get('光伏容量(kW)', 0)),
            'batt': float(res_fwd.get('储能容量(kWh)', 0)),
            'batt_power_mw': round(float(res_fwd.get('储能功率(kW)', 0) or 0) / 1e3, 2),
            'batt_duration_h': res_fwd.get('储能时长(h)')}
    lp_gen_gwh = float(rb.get('光伏实际利用(GWh)', 0) or 0) + float(rb.get('风电实际利用(GWh)', 0) or 0)
    # 利用小时归一的分母要用【理论发电(含弃电)】: 用实际利用量做分母时, LP 弃电越多 → 系数越大,
    #   现金流会把弃掉的电按比例"补回来"记成直供/上网(上网≤10% 比 ≤20% 直供价反而低, 2026-11-25 太钢 v14/v15)。
    _uw = float(rb.get('风电实际利用(GWh)', 0) or 0); _us = float(rb.get('光伏实际利用(GWh)', 0) or 0)
    _rw = float(res_fwd.get('弃风率(%)') or 0) / 100.0; _rs = float(res_fwd.get('弃光率(%)') or 0) / 100.0
    _theo = (_uw / (1 - _rw) if _rw < 1 else _uw) + (_us / (1 - _rs) if _rs < 1 else _us)
    if _theo > 0:
        lp_gen_gwh = _theo
    params = dict(params)
    params['_export_gwh0'] = export_gwh0          # 供逐年表显示上网量
    params['_wind_kw'] = caps['wind']; params['_pv_kw'] = caps['pv']
    params['_storage_kwh'] = caps['batt']; params['_lp_gen_gwh'] = lp_gen_gwh
    _basis = str(params.get('irr_basis', 'equity')).lower()
    _pfx = '卡全投资IRR' if _basis in ('quan', '全投资') else '卡资本金IRR'
    results = {}
    for ttype, tval in targets:
        tag = f'{ttype}_{tval}'
        if ttype == 'price':
            # 指定绿电直供【到户价】(含输配+政府基金, 已豁免系统运行费/线损) → 换算成本价 → 正向评估经济性.
            #   项目实收 = 成本价(输配+基金为过网/政府性过手, 不进项目营收); 成本价 = 到户价 − 输配 − 基金.
            #   仅在三档IRR之外【附加】一档, 不参与定容(容量此时已锁定)。
            _td_h = float(params.get('td_price', 0.0290) or 0.0290)
            _gov_h = float(params.get('gov_fund', 0.0434) or 0.0434)
            _cost = float(tval) - _td_h - _gov_h
            m = solve_equity_irr_price(None, capex_wan, direct_gen_gwh, export_revenue_wan,
                                       params, fixed_price=_cost)
            _lbl = f'指定到户价={float(tval):g}元'
        elif ttype == 'price_blend':
            # 指定【用户综合到户电价】(绿电直供 + 网购电 按电量加权) → 反解绿电直供价 → 评经济性.
            #   业主/招标常直接给"综合到户电价不超过 X", 而不是给绿电那一段的价。
            #   P_综合 × Q_负荷 = P_绿电到户 × Q_绿电 + P_网购到户 × Q_网购
            #   → P_绿电到户 = (P_综合 × Q_负荷 − P_网购到户 × Q_网购) / Q_绿电
            #   成本价 = P_绿电到户 − 输配 − 基金 (与 'price' 档同一换算)
            _td_h = float(params.get('td_price', 0.0290) or 0.0290)
            _gov_h = float(params.get('gov_fund', 0.0434) or 0.0434)
            _sys_h = float(params.get('sys_op_fee', 0.1006) or 0.1006)
            _loss_h = float(params.get('line_loss', 0.0127) or 0.0127)
            _ret_h = float(params.get('retail_energy_price', 0.2608) or 0.2608)
            _grid_retail = _ret_h + _td_h + _gov_h + _sys_h + _loss_h      # 网购电到户价
            _q_load = float(rb.get('总负荷(GWh)', 0) or 0)
            _q_green = float(direct_gen_gwh or 0)
            _q_grid = max(0.0, _q_load - _q_green)
            if _q_load <= 0 or _q_green <= 0:
                results[tag] = {'error': '综合到户价反解失败: 负荷或绿电直供量为 0', 'label': tag}
                continue
            _floor = round(_grid_retail * _q_grid / _q_load, 4)            # 绿电白送时的综合价下限
            _gd_retail = (float(tval) * _q_load - _grid_retail * _q_grid) / _q_green
            if _gd_retail <= 0:
                results[tag] = {
                    'error': (f'指定综合到户价 {float(tval):g} 元/kWh 不可达: 网购部分({_q_grid:.1f}GWh '
                              f'× {_grid_retail:.4f})已占 {_floor:.4f} 元/kWh, 即使绿电免费也降不到该水平。'
                              f'请提高目标综合价, 或提高绿电直供占比(增大电源/放宽渗透)。'),
                    'label': f'指定综合到户价={float(tval):g}元', '是否指定价': True,
                    '是否综合价': True, '指定综合到户价(元/kWh)': round(float(tval), 4),
                    '综合价理论下限(元/kWh)': _floor}
                continue
            _cost = _gd_retail - _td_h - _gov_h
            m = solve_equity_irr_price(None, capex_wan, direct_gen_gwh, export_revenue_wan,
                                       params, fixed_price=_cost)
            _lbl = f'指定综合到户价={float(tval):g}元'
        elif ttype == 'irr_equity':
            m = solve_equity_irr_price(tval, capex_wan, direct_gen_gwh, export_revenue_wan, params)
            _lbl = f'{_pfx}={tval:g}%'
        else:
            results[tag] = {'error': f'不支持的定价目标类型: {ttype}', 'label': tag}
            continue
        _cf = m['cashflow_table']
        _y1 = _cf[1] if len(_cf) > 1 else {}
        results[tag] = {
            'label': _lbl,
            '直供电价(元/kWh)': round(m['price'], 4),
            '全投资IRR%': round(m['irr'] or 0.0, 2),
            '全投资静态回收期年': m['pb_static'], '全投资动态回收期年': m['pb'],
            '资本金静态回收期年': m['pb_equity_static'], '资本金动态回收期年': m['pb_equity'],
            '静态回收期年': m['pb_static'], '动态回收期年': m['pb'],   # 兼容旧字段(=全投资)
            '全投资NPV万': round(m['npv'] or 0.0, 0), '资本金NPV万': round(m.get('npv_equity') or 0.0, 0),
            '资本金IRR%': round(m['irr_equity'] or 0.0, 2),
            '毛收益万每年': round(direct_gen_gwh * 100.0 * m['price'] + export_revenue_wan, 0),
            '首年毛收益(万元)': _y1.get('毛降本'),
            '首年全投资税后现金流(万元)': _y1.get('全投资税后CF'),
            '首年资本金税后现金流(万元)': _y1.get('资本金税后CF'),
            '绿电直供量(GWh)': direct_gen_gwh, '余电上网量(GWh)': rb.get('余电上网量(GWh)', 0),
            '总投资(万元)': capex_wan, '现金流拆分': _cf,
        }
        if ttype == 'price':
            # 附加档: 标记 + 记录用户指定的到户价(成本价 = 到户价 − 输配 − 基金)
            results[tag]['是否指定价'] = True
            results[tag]['指定到户价(元/kWh)'] = round(float(tval), 4)
        elif ttype == 'price_blend':
            # 附加档(综合价反解): 记录目标综合价 + 反解出的绿电到户价, 便于核对
            results[tag]['是否指定价'] = True
            results[tag]['是否综合价'] = True
            results[tag]['指定综合到户价(元/kWh)'] = round(float(tval), 4)
            results[tag]['反解绿电直供到户价(元/kWh)'] = round(_gd_retail, 4)
            results[tag]['对应网购电到户价(元/kWh)'] = round(_grid_retail, 4)
            results[tag]['绿电直供占比(%)'] = round(_q_green / _q_load * 100, 2)
            results[tag]['综合价理论下限(元/kWh)'] = _floor
    # ── 逐年 绿电直供量 + 各档收益 表 (含发电衰减; 衰减=0 则逐年持平) ──
    yearly = []
    _valid = [(tag, m) for tag, m in results.items() if 'error' not in m]
    if _valid:
        _n = _valid[0][1].get('sim_years') or len(_valid[0][1]['现金流拆分']) - 1
        for y in range(1, _n + 1):
            row = {'年份': y}
            _cf0 = _valid[0][1]['现金流拆分']
            row['绿电直供量(GWh)'] = _cf0[y].get('绿电直供量(GWh)') if y < len(_cf0) else None
            row['余电上网量(GWh)'] = _cf0[y].get('余电上网量(GWh)') if y < len(_cf0) else None
            for tag, m in _valid:
                lab = m.get('label', tag)
                cf = m['现金流拆分']
                if y < len(cf):
                    row[f'{lab}·直供收入(万元)'] = cf[y].get('直供收入')
                    row[f'{lab}·资本金税后CF(万元)'] = cf[y].get('资本金税后CF')
            yearly.append(row)

    # ── 到户综合电价组成对比 (网购电 vs 绿电直供三档; 直供豁免系统运行费/线损, 1192号文) ──
    _t_energy = float(params.get('retail_energy_price', 0.2608) or 0.2608)  # 网购电量价
    _t_td = float(params.get('td_price', 0.0290) or 0.0290)                 # 输配电价
    _t_gov = float(params.get('gov_fund', 0.0434) or 0.0434)               # 政府性基金及附加
    _t_sys = float(params.get('sys_op_fee', 0.1006) or 0.1006)             # 系统运行费(仅网购)
    _t_loss = float(params.get('line_loss', 0.0127) or 0.0127)            # 线损/上网折价(仅网购)
    _tiers = [(m.get('label', tag), m.get('直供电价(元/kWh)'))
              for tag, m in results.items() if 'error' not in m]
    grid_total = round(_t_energy + _t_td + _t_gov + _t_sys + _t_loss, 4)
    price_rows = [{'组成项': '电量价/绿电直供成本价', '网购电': round(_t_energy, 4),
                   **{lab: p for lab, p in _tiers}},
                  {'组成项': '输配电价', '网购电': round(_t_td, 4), **{lab: round(_t_td, 4) for lab, _ in _tiers}},
                  {'组成项': '政府性基金及附加', '网购电': round(_t_gov, 4), **{lab: round(_t_gov, 4) for lab, _ in _tiers}},
                  {'组成项': '系统运行费', '网购电': round(_t_sys, 4), **{lab: 0.0 for lab, _ in _tiers}},
                  {'组成项': '线损/上网折价', '网购电': round(_t_loss, 4), **{lab: 0.0 for lab, _ in _tiers}},
                  {'组成项': '到户综合电价(合计)', '网购电': grid_total,
                   **{lab: round((p or 0) + _t_td + _t_gov, 4) for lab, p in _tiers}}]

    # ── 用户综合到户电价(含网购电) ────────────────────────────────────────
    #   业主实际关心的是"整个用电量的平均到户电价", 而不是绿电那一段的到户价——
    #   不少项目直接把"综合到户电价不超过 X 元/kWh"写进要求。
    #   综合到户 = (绿电直供电量×绿电到户价 + 网购电量×网购到户价) / 年用电量
    #   注: 绿电只覆盖一部分负荷(受 650 号文渗透率/电源规模限制), 缺口由网购补。
    _load_gwh = float(rb.get('总负荷(GWh)', 0) or 0)
    _green_gwh = float(direct_gen_gwh or 0)
    _grid_gwh = max(0.0, _load_gwh - _green_gwh)              # 网购补充电量
    _blend_rows = []
    _capfee_detail = {}
    if _load_gwh > 0:
        _gp_ratio = _green_gwh / _load_gwh
        def _wan(gwh, price):                                  # 亿kWh→万元: GWh × 元/kWh × 100
            return round(gwh * float(price) * 100.0, 1)
        _grid_fee = _wan(_grid_gwh, grid_total)
        _base_fee = _wan(_load_gwh, grid_total)                # 全额网购基准电费
        _cols = {}
        for lab, p in _tiers:
            _gd_retail = round((p or 0) + _t_td + _t_gov, 4)   # 绿电到户价(含输配+基金, 免系统运行费/线损)
            _gd_fee = _wan(_green_gwh, _gd_retail)
            _tot_fee = round(_gd_fee + _grid_fee, 1)
            _blend = round(_tot_fee / (_load_gwh * 100.0), 4) if _load_gwh > 0 else 0.0
            _cols[lab] = dict(gd_retail=_gd_retail, gd_fee=_gd_fee, tot_fee=_tot_fee,
                              blend=_blend, diff=round(_blend - grid_total, 4),
                              save_wan=round(_base_fee - _tot_fee, 1))
        _E = 100.0                    # GWh → 亿kWh (1 亿kWh = 100 GWh); 与汇总表口径一致
        _blend_rows = [
            {'项目': '年用电量(亿kWh)', '全额网购(基准)': round(_load_gwh / _E, 3),
             **{lab: round(_load_gwh / _E, 3) for lab in _cols}},
            {'项目': '　绿电直供电量(亿kWh)', '全额网购(基准)': 0.0,
             **{lab: round(_green_gwh / _E, 3) for lab in _cols}},
            {'项目': '　网购补充电量(亿kWh)', '全额网购(基准)': round(_load_gwh / _E, 3),
             **{lab: round(_grid_gwh / _E, 3) for lab in _cols}},
            {'项目': '绿电直供占比(%)', '全额网购(基准)': 0.0,
             **{lab: round(_gp_ratio * 100, 2) for lab in _cols}},
            {'项目': '绿电直供到户价(元/kWh)', '全额网购(基准)': '—',
             **{lab: v['gd_retail'] for lab, v in _cols.items()}},
            {'项目': '网购电到户价(元/kWh)', '全额网购(基准)': grid_total,
             **{lab: grid_total for lab in _cols}},
            {'项目': '绿电直供电费(万元/年)', '全额网购(基准)': 0.0,
             **{lab: v['gd_fee'] for lab, v in _cols.items()}},
            {'项目': '网购电费(万元/年)', '全额网购(基准)': _base_fee,
             **{lab: _grid_fee for lab in _cols}},
            {'项目': '年电费合计(万元/年)', '全额网购(基准)': _base_fee,
             **{lab: v['tot_fee'] for lab, v in _cols.items()}},
            {'项目': '★用户综合到户电价(元/kWh)', '全额网购(基准)': grid_total,
             **{lab: v['blend'] for lab, v in _cols.items()}},
            {'项目': '　较全额网购增减(元/kWh)', '全额网购(基准)': 0.0,
             **{lab: v['diff'] for lab, v in _cols.items()}},
            {'项目': '　年电费节省(万元/年)', '全额网购(基准)': 0.0,
             **{lab: v['save_wan'] for lab, v in _cols.items()}},
        ]
        # ── 容需量电费(基本电费): 两部制用户按申报需量(或变压器容量)每月缴纳, 与用电量无关 ──
        #   客户反馈报告里看不到这笔支出。基准=全额网购(需量按负荷峰值), 直连后=按自投后申报需量。
        #   只计【现行基本电费】: 1192 号文新两部制的「固定容量费」是输配电价按接入容量折算,
        #   本表电价已按电度计入输配电价, 再计会重复算输配 → 只在正文如实列金额, 不进综合价。
        #   IDC_容量费 = 需量费 + 容量制基本电费 + 1192固定容量费(无条件含), 扣掉后即基本电费,
        #   按需量/按容量/单一制(费率清零)三种计费方式自动覆盖。
        _fix1192_yuan = float(rb.get('1192_固定容量费(万元/年)') or 0.0) * 1e4
        _basic_base = max(0.0, float(rb.get('IDC_容量费(无PV)') or 0.0) - _fix1192_yuan) / 1e4
        _basic_tier = max(0.0, float(rb.get('IDC_容量费(有PV)') or 0.0) - _fix1192_yuan) / 1e4
        _to_kwh = lambda wan: round(wan / (_load_gwh * 100.0), 4)      # 万元 ÷ (GWh×100) = 元/kWh
        _blend_base_cap = round(grid_total + _to_kwh(_basic_base), 4)
        _blend_rows += [
            {'项目': '容需量电费(基本电费)(万元/年)', '全额网购(基准)': round(_basic_base, 1),
             **{lab: round(_basic_tier, 1) for lab in _cols}},
            {'项目': '　折算度电成本(元/kWh)', '全额网购(基准)': _to_kwh(_basic_base),
             **{lab: _to_kwh(_basic_tier) for lab in _cols}},
            {'项目': '★用户综合到户电价(含容需量电费)(元/kWh)', '全额网购(基准)': _blend_base_cap,
             **{lab: round(v['blend'] + _to_kwh(_basic_tier), 4) for lab, v in _cols.items()}},
            {'项目': '　较全额网购增减(含容需量电费)(元/kWh)', '全额网购(基准)': 0.0,
             **{lab: round(v['blend'] + _to_kwh(_basic_tier) - _blend_base_cap, 4) for lab, v in _cols.items()}},
        ]
        _capfee_detail = {
            '计费方式': ('单一制(无基本电费)' if bool(params.get('single_tariff', False))
                        else '按容量' if str(params.get('BASIC_FEE_BASIS', 'demand')) == 'capacity' else '按需量'),
            '需量电价(元/kW·月)': rb.get('1192_需量电价(元/kVA/月)'),
            '基线峰值需量(kW)': rb.get('基线峰值需量(kW)'),
            '直连后申报需量(kW)': rb.get('自投后申报需量(kW)'),
            '基本电费_全额网购(万元/年)': round(_basic_base, 1),
            '基本电费_绿电直连后(万元/年)': round(_basic_tier, 1),
            '1192固定容量费_实收(万元/年)': round(float(rb.get('固定容量费(万元/年)') or 0.0), 1),
            '结算制式': ('单一制' if bool(params.get('single_tariff', False)) else rb.get('结算制式')),
            **_capfee_compare(params, rb),
        }

    # ── 上网价拆解(电量加权节点价): 全部余电 / 风光直接上网 / 储能放电上网 ──
    def _wprice(flow_col):
        hl = ((res_fwd.get('logs') or {}).get('hourly'))
        if hl is None or flow_col not in hl.columns or '售电价(元/kWh)' not in hl.columns:
            return None, None
        q = hl[flow_col].astype(float); p = hl['售电价(元/kWh)'].astype(float)
        Q = float(q.sum())
        return (round(float((q * p).sum()) / Q, 4), round(Q / 1e6, 3)) if Q > 0 else (None, 0.0)
    _p_exp_all = (round(float(rb.get('余电上网收入(万元/年)') or 0) / float(rb.get('余电上网量(GWh)') or 1) / 100.0, 4)
                  if float(rb.get('余电上网量(GWh)') or 0) > 0 else None)
    _p_s2g, _q_s2g = _wprice('流_储能→上网(kW)')     # 储能放电上网均价(套利到最高价时段)
    _p_r2g, _q_r2g = _wprice('流_风光→上网(kW)')     # 风光直接上网均价
    # 网购下网均价(log口径): Σ购电成本/Σ电网买电 —— LP 自投调度用的下网价(=文件负荷下网电价)
    _p_down = None
    _hl0 = ((res_fwd.get('logs') or {}).get('hourly'))
    if _hl0 is not None and '购电成本(元)' in _hl0.columns and '电网买电(kW)' in _hl0.columns:
        _bq = float(_hl0['电网买电(kW)'].astype(float).sum())
        if _bq > 0:
            _p_down = round(float(_hl0['购电成本(元)'].astype(float).sum()) / _bq, 4)

    ev = res_fwd.get('等效电价') or {}
    # ── 代表档(LCOE 显示口径 + 敏感性基准): 可配置, 默认 8.5% ──
    #   坑: 以前写死找 irr_equity_7.0, 用户把档位改成 6.5/7.5/8.5 后找不到,
    #   就静默回退成"全投资8%"的值, 标签却还印着"@资本金IRR7%" —— 标签与数不符。
    #   现在: 取最接近代表档的实际档位, 并把【真正用到的档】回报出去, 标签随之动态生成。
    _rep_want = float(params.get('REPRESENTATIVE_IRR', 8.5) or 8.5)
    _irr_tiers = [(t, m) for t, m in results.items()
                  if 'error' not in m and not m.get('是否指定价') and t.startswith('irr_equity')]
    _m7, _rep_used = None, None
    if _irr_tiers:
        _t, _m7 = min(_irr_tiers, key=lambda kv: abs(float(kv[0].split('_')[-1]) - _rep_want))
        _rep_used = float(_t.split('_')[-1])
    _lcoe_basis = f'资本金IRR{_rep_used:g}%' if _rep_used is not None else '全投资8%(回退)'
    _lcoe_eq7 = ev.get('度电平准化电价(元/kWh)')     # 回退值(全投资8%口径)
    if _m7 and (direct_gen_gwh + export_gwh0) > 0:
        _P7 = float(_m7.get('直供电价(元/kWh)') or 0)
        _lcoe_eq7 = round((_P7 * direct_gen_gwh * 100.0 + export_revenue_wan)
                          / ((direct_gen_gwh + export_gwh0) * 100.0), 4)
    dc = {
        '等效电价': {'基线': ev.get('基线等效电价(元/kWh)'), '自投后': ev.get('自投后等效电价(元/kWh)'),
                     '降幅': ev.get('降幅(元/kWh)'), '降幅%': ev.get('降幅(%)'),
                     'LCOE': _lcoe_eq7, 'LCOE口径': _lcoe_basis},   # 平准化售价(=平均售价), 口径见 LCOE口径
        '能量流(GWh)': {k: rb.get(f'流_{k}(GWh)') for k in
                        ('风光→负荷', '风光→储能', '风光→上网', '储能→负荷', '储能→上网', '电网→负荷', '电网→储能')},
        '真实自发供负荷(GWh)': rb.get('真实自发供负荷(GWh)'),
        '真实自发供负荷占负荷%': rb.get('真实自发供负荷占负荷%'),
        # 注: 优化器口径 消纳率 = 绿电直供/理论发电 = 650号文的【自发自用率】(不是"实发/理论")
        '消纳率%': res_fwd.get('消纳率(%)'), '弃光率%': res_fwd.get('弃光率(%)'),
        '弃风率%': res_fwd.get('弃风率(%)'),
        '综合弃电率%': res_fwd.get('综合弃电率(%)'),
        # 上网比例/绿电占比 在 revenue_breakdown 里(case7), 顶层没有; 顶层兜底
        '上网比例%': rb.get('上网比例(%)', res_fwd.get('上网比例(%)')),
        '绿电占比%': rb.get('绿电占比(%)', res_fwd.get('绿电占比(%)')),
        '储能往返损耗(GWh)': rb.get('储能往返损耗(GWh)'), '总负荷(GWh)': rb.get('总负荷(GWh)'),
        # 上网价拆解(电量加权节点价): 余电集中在高价时段, 加权价 ≫ 节点简单均价; 储能更专挑最高价放电上网
        '余电上网结算均价(元/kWh)': _p_exp_all,
        '风光直接上网均价(元/kWh)': _p_r2g,
        '储能放电上网均价(元/kWh)': _p_s2g,
        '绿电直供量(GWh)': rb.get('绿电直供量(GWh)'),
        '余电上网量(GWh)': rb.get('余电上网量(GWh)'),
        '储能放电上网量(GWh)': _q_s2g,
        '网购下网均价(元/kWh)': _p_down,       # LP自投下网价(Σ购电成本/Σ电网买电)
    }
    # ── 总造价敏感性: 造价 ±6000 万(步长 2000) 下的三个价格 ────────────────
    #   容量与调度不变(只改造价), 逐档重新反求直供价, 看价格对总投的敏感度。
    #   三个价逐级传导: 直供成本价 → +输配+基金 = 绿电到户价 → 与网购加权 = 用户综合到户价
    _sens_rows = []
    try:
        _basis_lbl = '卡全投资IRR' if _basis in ('quan', '全投资') else '卡资本金IRR'
        # 敏感性基准档 = 代表档(默认8.5%, 可由 sens/representative_irr 配置)
        _mid, _tgt_irr = _m7, (_rep_used if _rep_used is not None else _rep_want)
        _q_load = float(rb.get('总负荷(GWh)', 0) or 0)
        _q_green = float(direct_gen_gwh or 0)
        _q_grid = max(0.0, _q_load - _q_green)
        _td_s = float(params.get('td_price', 0.0290) or 0.0290)
        _gov_s = float(params.get('gov_fund', 0.0434) or 0.0434)
        _grid_retail_s = (float(params.get('retail_energy_price', 0.2608) or 0.2608)
                          + _td_s + _gov_s
                          + float(params.get('sys_op_fee', 0.1006) or 0.1006)
                          + float(params.get('line_loss', 0.0127) or 0.0127))
        if _mid and 'error' not in _mid and _q_load > 0 and _q_green > 0:
            # 步长可配置(默认 2000 万): 小项目 2000 万太粗, 按项目投资体量调
            _step = float(params.get('SENS_STEP_WAN', 2000.0) or 2000.0)
            _lv = int(params.get('SENS_LEVELS', 3) or 3)          # 上下各几档
            for _k in range(-_lv, _lv + 1):
                _d = _k * _step
                _cx = capex_wan + _d
                if _cx <= 0:
                    continue
                _m = solve_equity_irr_price(_tgt_irr, _cx, direct_gen_gwh,
                                            export_revenue_wan, params)
                _cost = float(_m['price'])
                _retail = _cost + _td_s + _gov_s
                _blend = (_retail * _q_green + _grid_retail_s * _q_grid) / _q_load
                _sens_rows.append({
                    '总投资(万元)': round(_cx, 0),
                    '相对基准(万元)': ('基准' if _k == 0 else f'{_d:+,.0f}'),
                    '绿电直供成本价(元/kWh)': round(_cost, 4),
                    '绿电直供到户价(元/kWh)': round(_retail, 4),
                    '用户综合到户电价(元/kWh)': round(_blend, 4),
                })
            callback(f'  [敏感性] 总造价 ±{_lv * _step:,.0f}万(步长{_step:,.0f}万) × '
                     f'{_basis_lbl}={_tgt_irr:g}% 共 {len(_sens_rows)} 档')
    except Exception as _e:
        callback(f'  (总造价敏感性计算跳过: {type(_e).__name__}: {_e})')

    return {'容量': caps, '总投资(万元)': capex_wan, '定容侧指标': dc, '三档反求': results,
            '逐年直供量与收益': yearly, '到户电价组成': price_rows,
            '用户综合到户电价': _blend_rows,
            '容需量电费明细': _capfee_detail,
            # 650 三约束门槛(供报告"政策管控指标达标表"标注实际约束值)
            '_thr_absorption': float(params.get('absorption_ratio', 0.60) or 0.60),
            '_thr_green':      float(params.get('TARGET_GREEN_RATIO', 0.35) or 0.35),
            '_thr_export':     float(params.get('EXPORT_LIMIT_RATIO', 0.20)),
            '固定上网率': bool(params.get('fix_export_ratio', False)),
            '敏感性分析': _sens_rows,
            # 用地租金按亩推算的结果 (params 在本函数内是副本, 需显式带出给 run() 写进边界条件)
            '_land_mu_total': params.get('_land_mu_total'),
            '_land_rent_wan_calc': params.get('_land_rent_wan_calc'),
            '_res_fwd': res_fwd}


def _norm_curtail(v):
    """弃电率上限归一成小数: ≥1 按百分数(1→1%, 8→8%), <1 按小数(0.08→8%); 空/≤0/≥100% → None(不卡)."""
    if v in (None, '', False):
        return None
    try:
        x = float(str(v).strip().rstrip('%'))
    except (TypeError, ValueError):
        return None
    if x >= 1.0:                     # ≥1 一律按百分数: 1 → 1%, 8 → 8%; <1 按小数: 0.08 → 8%
        x /= 100.0
    return x if 0.0 < x < 1.0 else None


def _curtail_compare(data, params, assets, targets, levels, callback, wind_kw=None, pv_kw=None, batt_kwh=None):
    """弃电率上限对比: 基准 = 主方案(风光储即主方案/指定容量, 不卡弃电率); 各档上限下【风光装机不变】,
    求满足该弃电率的【最小储能】(LP 储能项加大权重, 下限 = 主方案储能, 上限 = 标准输入储能上限),
    再锁定该储能跑常规自投调度 + 同一套经评反求代表档直供价/LCOE。
    返回 {'行': [...], '口径': str, '结论': str}."""
    from run_self_invest import attach_self_invest_finance
    assets = {k: dict(v) for k, v in assets.items()}
    if wind_kw is not None: assets['wind']['min'] = assets['wind']['max'] = float(wind_kw)
    if pv_kw is not None:   assets['pv']['min'] = assets['pv']['max'] = float(pv_kw)
    b0 = float(batt_kwh if batt_kwh is not None else assets['batt']['min'])
    bmax = max(float(assets['batt']['max']), b0)
    _free_txt = (f"风{float(assets['wind']['max'])/1e3:g}MW/光{float(assets['pv']['max'])/1e3:g}MW 不变, "
                 f"储能从主方案 {b0/1e3:g}MWh 起按需增加(上限 {bmax/1e3:g}MWh)")
    callback(f"③ 弃电率上限对比: 主方案 + {', '.join(f'{c*100:g}%' for c in levels)} ({_free_txt})")

    def _row(tag, cap, r, p2):
        attach_self_invest_finance(r, p2)
        ep = _reverse_price_endpoint(r, p2, targets, lambda m: None)
        dc = ep['定容侧指标']; ev = dc.get('等效电价') or {}; cp = ep['容量']
        _load = float(dc.get('总负荷(GWh)') or 0); _eq = ev.get('自投后')
        return {
            '方案': tag, '弃电率上限%': None if cap is None else round(cap * 100, 2),
            '综合弃电率%': dc.get('综合弃电率%'), '弃风率%': dc.get('弃风率%'), '弃光率%': dc.get('弃光率%'),
            '风电(MW)': round(cp['wind'] / 1e3, 2), '光伏(MW)': round(cp['pv'] / 1e3, 2),
            '储能(MWh)': round(cp['batt'] / 1e3, 2), '储能功率(MW)': cp.get('batt_power_mw'),
            '总投资(万元)': round(float(ep.get('总投资(万元)') or 0), 1),
            '绿电直供量(GWh)': dc.get('绿电直供量(GWh)'), '绿电占比%': dc.get('绿电占比%'),
            '上网比例%': dc.get('上网比例%'),
            '自投后等效电价(元/kWh)': _eq,
            '年用电总成本(万元)': (round(float(_eq) * _load * 100.0, 1) if (_eq is not None and _load) else None),
            'LCOE(元/kWh)': ev.get('LCOE'), 'LCOE口径': ev.get('LCOE口径'),
        }

    rows = []
    p0 = dict(params); p0['CURTAIL_MAX'] = 1.0
    r0 = _run_case7_locked(data, p0, assets, b0)
    if r0.get('状态') != 'Optimal':
        callback(f"    [主方案] 求解失败: {r0.get('状态')}"); return None
    base = _row('主方案(不卡弃电率)', None, r0, p0)
    base['约束是否起作用'] = '—'
    rows.append(base)
    callback(f"    [主方案] 弃电率 {base['综合弃电率%']}% 储{base['储能(MWh)']}MWh 等效电价 {base['自投后等效电价(元/kWh)']} LCOE {base['LCOE(元/kWh)']}")
    _base_cur = float(base.get('综合弃电率%') or 0)
    for cap in levels:
        tag = f'弃电率≤{cap*100:g}%'
        if _base_cur <= cap * 100 + 1e-6:
            r = dict(base); r.update({'方案': tag, '弃电率上限%': round(cap * 100, 2),
                                      '约束是否起作用': '否(主方案弃电率已低于上限)'})
            rows.append(r); continue
        # 第一步: 最小储能
        p1 = dict(params); p1['CURTAIL_MAX'] = cap; p1['_MIN_STORAGE_FIRST'] = 1e4
        a1 = {k: dict(v) for k, v in assets.items()}; a1['batt']['min'] = b0; a1['batt']['max'] = bmax
        r1 = GreenDirectOptimizer(p1, data, callback=lambda m: None).run(case_id=7, assets_config=a1)
        if r1.get('状态') != 'Optimal':
            callback(f"    [{tag}] 储能上限内压不到: {r1.get('状态')}")
            rows.append({'方案': tag, '弃电率上限%': round(cap * 100, 2),
                         '结果': f"无可行解: 储能加到上限 {bmax/1e3:g}MWh 仍压不到该弃电率"})
            continue
        cb_min = float(r1.get('储能容量(kWh)') or b0)
        cb_min = min(bmax, max(b0, cb_min * 1.0005))          # 留一点余量, 防锁定后数值上刚好越线
        # 第二步: 锁定该储能, 常规成本目标调度 + 经评
        p2 = dict(params); p2['CURTAIL_MAX'] = cap
        r2 = _run_case7_locked(data, p2, assets, cb_min)
        if r2.get('状态') != 'Optimal':
            rows.append({'方案': tag, '弃电率上限%': round(cap * 100, 2), '结果': f"锁定储能 {cb_min/1e3:.1f}MWh 后求解失败"})
            continue
        row = _row(tag, cap, r2, p2); row['约束是否起作用'] = '是'
        rows.append(row)
        callback(f"    [{tag}] 储能 {base['储能(MWh)']}→{row['储能(MWh)']}MWh 等效电价 {row['自投后等效电价(元/kWh)']} LCOE {row['LCOE(元/kWh)']}")
    for row in rows:
        if row.get('自投后等效电价(元/kWh)') is None:
            continue
        for k, kd in (('自投后等效电价(元/kWh)', '等效电价较主方案(元/kWh)'),
                      ('LCOE(元/kWh)', 'LCOE较主方案(元/kWh)'),
                      ('年用电总成本(万元)', '年用电总成本较主方案(万元)'),
                      ('储能(MWh)', '储能较主方案(MWh)')):
            if row.get(k) is not None and base.get(k) is not None:
                row[kd] = round(float(row[k]) - float(base[k]), 4 if '元/kWh' in kd else 1)
    return {'行': rows, '口径': f'{_free_txt}; 各档储能取满足弃电率上限的最小值, 再按常规自投调度与同一经评测算',
            '结论': _curtail_conclusion(rows)}


def _curtail_conclusion(rows):
    """对比结论一句话: 弃电率压得越低, 等效电价/LCOE 越高."""
    ok = [r for r in rows if r.get('自投后等效电价(元/kWh)') is not None]
    base = next((r for r in ok if r.get('弃电率上限%') is None), None)
    if not base:
        return ''
    parts = []
    for r in ok:
        if r is base:
            continue
        if str(r.get('约束是否起作用', '')).startswith('否'):
            parts.append(f"上限 {r['弃电率上限%']:g}% 不起作用（主方案弃电率 {base.get('综合弃电率%')}% 已低于该值）")
            continue
        _seg = (f"压到 {r['弃电率上限%']:g}% 时，储能 {base.get('储能(MWh)')} → {r.get('储能(MWh)')} MWh，自投后等效电价 {r['自投后等效电价(元/kWh)']} 元/kWh"
                f"（{float(r.get('等效电价较主方案(元/kWh)') or 0):+.4f}）")
        if r.get('LCOE(元/kWh)') is not None:
            _seg += f"、LCOE {r['LCOE(元/kWh)']} 元/kWh（{float(r.get('LCOE较主方案(元/kWh)') or 0):+.4f}）"
        if r.get('年用电总成本较主方案(万元)') is not None:
            _seg += f"，年用电总成本 {float(r['年用电总成本较主方案(万元)']):+,.1f} 万元"
        parts.append(_seg)
    if not parts:
        return ''
    _bind = [r for r in ok if str(r.get('约束是否起作用', '')) == '是']
    _lc_down = any(float(r.get('LCOE较主方案(元/kWh)') or 0) < 0 for r in _bind)
    _eq_down = any(float(r.get('等效电价较主方案(元/kWh)') or 0) < 0 for r in _bind)
    return (f"主方案（储能 {base.get('储能(MWh)')} MWh）综合弃电率为 {base.get('综合弃电率%')}%，"
            f"自投后等效电价 {base.get('自投后等效电价(元/kWh)')} 元/kWh、LCOE {base.get('LCOE(元/kWh)')} 元/kWh；"
            + '；'.join(parts) + '。'
            + ('（LCOE 为项目每度售电的平准化价格，压低弃电率时售出电量增加、可能摊薄单位投资而使 LCOE 略降；'
               '但综合用电成本上升，经济性以等效电价与年用电总成本为准。）' if _lc_down else '')
            + ('（自投后等效电价下降，是因为新增储能把更多绿电移到负荷侧、替代了高价网购电，反映的是用户综合用电成本；'
               '项目度电成本以 LCOE 衡量。）' if (_eq_down and not _lc_down) else ''))


def _capfee_compare(params, rb):
    """基本电费两种计费口径并列(元/kVA·月×变压器 vs 元/kW·月×需量), 只做披露, 不改结果。"""
    try:
        cap = float(params.get('PRICE_CAP_OLD') or 0.0)
        dem = float(params.get('PRICE_DEMAND') or 0.0)
        tkva = float(params.get('DEFAULT_TRANSFORMER_CAP') or 0.0)
        peak = float(rb.get('基线峰值需量(kW)') or 0.0)
        decl = float(rb.get('自投后申报需量(kW)') or 0.0)
    except (TypeError, ValueError):
        return {}
    by_cap = tkva * cap * 12 / 1e4
    by_dem_base = peak * dem * 12 / 1e4
    by_dem_gd = decl * dem * 12 / 1e4
    return {
        '容量电价_标准输入(元/kVA·月)': round(cap, 4),
        '需量电价_计算用(元/kW·月)': round(dem, 4),
        '需量电价来源': params.get('PRICE_DEMAND_SRC') or '参数未注明',
        '变压器容量(kVA)': round(tkva, 1),
        '口径对照_按容量_变压器×容量电价×12(万元/年)': round(by_cap, 1),
        '口径对照_按需量_全额网购_峰值×需量电价×12(万元/年)': round(by_dem_base, 1),
        '口径对照_按需量_直连后_申报需量×需量电价×12(万元/年)': round(by_dem_gd, 1),
        '口径对照_按容量−按需量全额网购(万元/年)': round(by_cap - by_dem_base, 1),
        '口径说明': ('标准输入「容量电价」单位是 元/kVA·月，只在计费方式=按容量时乘变压器容量；'
                     '按需量(默认)用「需量电价」元/kW·月乘申报需量，没填需量电价时取容量电价×1.5。'
                     '1192 号文固定容量费(输配电价×平均负荷率×730，元/kVA·月×变压器容量)另列，不进综合到户价。'),
    }


def _apply_finance_cfg(params, fc, callback):
    """把 经评模块 传来的边界条件合并进 params (造价/融资/运维/衰减/利用小时/电芯更换)。
    造价用 元/W(风光) / 元/Wh(储) → 内部 元/kW / 元/kWh; 固定造价(升压站等) → other_capex_wan(万元)。"""
    if not fc:
        return
    if fc.get('costw_per_w') is not None: params['costw'] = float(fc['costw_per_w']) * 1000.0
    if fc.get('costs_per_w') is not None:
        # 光伏造价按 元/Wp(直流); LP 用交流容量, 乘容配比(DC/AC, 默认1.2) 折成 元/kW(交流)
        _ratio = float(fc.get('pv_dc_ac_ratio', 1.2) or 1.2)
        params['costs'] = float(fc['costs_per_w']) * _ratio * 1000.0
    if fc.get('costb_per_wh') is not None: params['costb'] = float(fc['costb_per_wh']) * 1000.0
    if fc.get('fixed_capex_wan') is not None: params['other_capex_wan'] = float(fc['fixed_capex_wan'])
    if fc.get('equity_ratio') is not None: params['loan_ratio'] = 1.0 - float(fc['equity_ratio'])
    if fc.get('spot_export_factor') is not None: params['SPOT_EXPORT_FACTOR'] = float(fc['spot_export_factor'])
    # 综合弃电率上限 (可选): curtail_max = 主方案上限(0.08 或 8 都认); curtail_caps = 额外对比档
    _cm = _norm_curtail(fc.get('curtail_max'))
    if _cm is not None:
        params['CURTAIL_MAX'] = _cm
    _cc = [c for c in (_norm_curtail(x) for x in (fc.get('curtail_caps') or [])) if c is not None]
    if _cc:
        params['_curtail_caps'] = _cc
    for k in ('loan_rate', 'loan_years', 'sim_years', 'wind_om_per_kw', 'pv_om_per_kw', 'fixed_om_wan',
              # 经评边界条件 (界面「边界条件」活口; 不传即用标准输入文件/模型默认)
              'income_tax', 'discount_rate', 'residual_rate', 'om_rate', 'om_growth', 'project_years',
              # 各资产运行期 (LP 年化造价的资本回收系数)
              'life_wind', 'life_pv', 'life_batt',
              'extra_fixed_cost_wan', 'cell_replace_frac', 'cell_replace_year',
              'wind_degr', 'pv_degr', 'wind_hours', 'pv_hours',
              # 逐段运维 + 大修 + 储能运维 + 委托/用地 + 折旧 + 风电退役尾段
              'wind_om_bands', 'pv_om_bands', 'overhaul_bands', 'storage_overhaul_wan',
              'storage_om_per_wh', 'deprec_years', 'batt_replace_deprec_years',
              'storage_om_post_warranty_per_wh', 'storage_warranty_years', 'storage_om_growth',
              'staff_om_wan', 'land_rent_wan', 'wind_life', 'tail_pv_price', 'irr_basis',
              # 到户电价组成 (元/kWh): 电量价(网购)/输配/政府基金/系统运行费/线损
              'retail_energy_price', 'td_price', 'gov_fund', 'sys_op_fee', 'line_loss',
              # 结算制式(三选一, 互斥): 单一制(删容量电费) / 新两部制(默认) / 传统两部制(自发自用也缴电量电费)
              'single_tariff', 'legacy_two_part_tariff',
              # 平均负荷率(1192号文容量电费固定部分参数, 元/kVA·月 = 输配电价×负荷率×730); 不传=默认0.5
              'AVG_LOAD_FACTOR',
              # 两部制基本电费(二选一, 口径不同不可混用):
              #   BASIC_FEE_BASIS='demand' → PRICE_DEMAND(元/kW·月) × 申报需量, 可削峰
              #   BASIC_FEE_BASIS='capacity' → PRICE_CAP_OLD(元/kVA·月) × 变压器容量, 常数
              'PRICE_CAP_OLD', 'PRICE_DEMAND', 'BASIC_FEE_BASIS',
              # 代表档(LCOE 显示口径 + 总造价敏感性基准), 单位 %; 默认 8.5
              'REPRESENTATIVE_IRR',
              # 定容扫描步长(MWh, 默认25); 小项目 25MWh 太粗
              'marginal_step_mwh',
              # 总造价敏感性: 步长(万元, 默认2000) + 上下档数(默认3)
              'SENS_STEP_WAN', 'SENS_LEVELS',
              # 用地租金按占地推算: 单价(元/亩·年) + 亩/MW 系数(光伏默认25, 风电默认0=不计)
              'land_rent_per_mu', 'mu_per_mw_pv', 'mu_per_mw_wind',
              # 经评口径: 不计余电上网收入(LP 照旧上网/照旧按上网收益定容, 仅现金流不认这笔钱)
              'EXCLUDE_EXPORT_REVENUE',
              # LP 口径: 不优化下网电(储能放电不得顶替下网电量, 只能上网)
              'NO_STORAGE_TO_LOAD', 'fix_export_ratio',
              # 降申报需量特性 (可选): 开关 + 申报需量下限占平均负荷比(默认0.7)
              #   + 边际递减子开关 & 分档边界/credit
              'optimize_declared_demand', 'declared_demand_floor_ratio',
              'demand_reduction_diminishing', 'demand_band_edges', 'demand_band_credits',
              # 交直流分开定容 (可选): 开关 + 电芯(元/kWh)/PCS(元/kW) + 时长护栏(h) + 整数时长
              'optimize_duration', 'costb_dc', 'costb_ac', 'duration_min_h', 'duration_max_h',
              'duration_integer'):
        if fc.get(k) is not None:
            params[k] = fc[k]
    if fc.get('PRICE_DEMAND') is not None:
        params['PRICE_DEMAND_SRC'] = '网页/API经评参数显式指定'
    callback(f"  [经评] 造价 风{params.get('costw')}/光{params.get('costs')}/储{params.get('costb')} "
             f"固定造价{params.get('other_capex_wan',0)}万 资本金{(1-params.get('loan_ratio',0.7))*100:.0f}% "
             f"贷款{params.get('loan_rate')} 评价{params.get('sim_years')}年")


def _diagnose_constraints(data, params, assets):
    """开跑前 O(T) 政策约束体检: 逐条算【要求 vs 物理可达上限】, 返回诊断表。

    不抛错 —— 绿电量不够是很常见的输入问题(尤其风光 min=max 被钉死时), 抛
    "储能扫描失败,有效求解点少于2个" 用户根本看不出是哪条约束顶死的。这里给结论。

    可达上限用【无限功率 + 完美预见】的贪心搬移做严格上界: 连它都够不到, 就一定不可行。
    要点: 绿电能送进负荷的量受【逐时匹配】限制 —— 出力高于负荷的那部分只能弃掉/上网/进储能,
    进储能还要吃往返效率。只比年度总电量会得出"刚好够"的假象。
    """
    import numpy as _np
    dt = float(data.get('dt_hours', 1.0) or 1.0)
    L = _np.asarray(data['D_u'], float)
    gen_h = (_np.asarray(data.get('alpha_wind', _np.zeros_like(L)), float) * float(assets['wind']['max'])
             + _np.asarray(data.get('alpha_pv', _np.zeros_like(L)), float) * float(assets['pv']['max']))
    LOAD = float(L.sum()) * dt / 1e6
    GEN = float(gen_h.sum()) * dt / 1e6
    if LOAD <= 0 or GEN <= 0 or gen_h.shape != L.shape:
        return None

    direct0 = float(_np.minimum(gen_h, L).sum()) * dt / 1e6          # 不配储的直供上限
    eff = float(params.get('eff', 0.92) or 0.92)
    cb_max = float((assets.get('batt') or {}).get('max', 0.0) or 0.0)
    # 【不优化下网电】开着时储能放电只能上网(s2l=0), 一度都进不了负荷 ——
    #   绿电直供封死在"风光逐时直供"上, 加多少储能都没用。
    #   坑(线上真实事故): 诊断早先不认这个开关, 仍按"储能能顶负荷"报可达值(37.01%/37.43%),
    #   而真实天花板只有 36.80%; 用户照着报出来的数一路下调绿电渗透, 永远差一点, 反复无解。
    if bool(params.get('NO_STORAGE_TO_LOAD', False)):
        best = direct0
        _no_s2l = True
    else:
        _no_s2l = False
    # 功率上限也要算进来 —— 只卡容量的上界过于乐观(实测: 200MWh 被判"够"但 LP 实跑仍无解)。
    #   固定C比时 P = discharge_limit x Cb; 优化时长时按时长下限给最宽松的 P(保持是上界)。
    _dl = float(params.get('discharge_limit', 0.25) or 0.25)
    if bool(params.get('optimize_duration', False)):
        _dl = max(_dl, 1.0 / max(float(params.get('duration_min_h', 2.0) or 2.0), 1e-6))
    p_max = _dl * cb_max
    sur = _np.maximum(gen_h - L, 0.0); dfc = _np.maximum(L - gen_h, 0.0)
    soc = 0.0; extra = 0.0
    for t in range(len(L)):                                          # O(T), 毫秒级
        if sur[t] > 0 and eff > 0:
            ch = min(sur[t], p_max, (cb_max - soc) / eff)
            if ch > 0: soc += ch * eff
        if dfc[t] > 0:
            ds = min(dfc[t], p_max, soc * eff)
            if ds > 0: soc -= ds / eff; extra += ds
    best = direct0 if _no_s2l else (direct0 + extra * dt / 1e6)      # 配到储能上限的直供上限
    ceil_ = min(GEN, LOAD)                                           # 绝对天花板(零弃电零上网零损耗)

    tg = float(params.get('TARGET_GREEN_RATIO', 0.0) or 0.0)
    ab = float(params.get('absorption_ratio', 0.0) or 0.0)
    ex = float(params.get('EXPORT_LIMIT_RATIO', 0.20))
    fixed_export = bool(params.get('fix_export_ratio', False))
    rows, bad = [], []

    ok_g = (tg <= 0) or (best / LOAD >= tg - 1e-6)
    _cap_note = '(已开「不优化下网电」: 储能不得供负荷, 加储能无效)' if _no_s2l else ''
    rows.append({'约束': '绿电渗透率(占负荷)', '要求': f'≥{tg*100:.2f}%  ({tg*LOAD:.0f} GWh)',
                 '物理可达上限': f'{best/LOAD*100:.2f}%  ({best:.0f} GWh){_cap_note}',
                 '是否满足': '是' if ok_g else '否',
                 '缺口': '—' if ok_g else f'{(tg*LOAD-best):.1f} GWh  ({(tg-best/LOAD)*100:.2f} 个百分点)'})
    if not ok_g: bad.append('绿电渗透率(占负荷)')

    ok_a = (ab <= 0) or (best / GEN >= ab - 1e-6)
    # 风光容量可变(min<max)时, 上面按上限装机算的自发自用率不是"不可行"的证据:
    #   装机越大发电越多、自发自用率越低, LP 可以选更小的风光容量满足 ≥ab.
    #   只在【按下界装机】也达不到时才判不可行(下界发电为 0 时无法下结论, 交给 LP).
    _var_caps = any(float((assets.get(k) or {}).get('min', 0.0) or 0.0) <
                    float((assets.get(k) or {}).get('max', 0.0) or 0.0) - 1e-6 for k in ('wind', 'pv'))
    if not ok_a and _var_caps:
        _gmin = (_np.asarray(data.get('alpha_wind', _np.zeros_like(L)), float) * float(assets['wind'].get('min', 0.0) or 0.0)
                 + _np.asarray(data.get('alpha_pv', _np.zeros_like(L)), float) * float(assets['pv'].get('min', 0.0) or 0.0))
        _GMIN = float(_gmin.sum()) * dt / 1e6
        if _GMIN <= 1e-9 or float(_np.minimum(_gmin, L).sum()) * dt / 1e6 / _GMIN >= ab - 1e-6:
            ok_a = True
    rows.append({'约束': '自发自用率(占发电)', '要求': f'≥{ab*100:.2f}%  ({ab*GEN:.0f} GWh)',
                 '物理可达上限': f'{best/GEN*100:.2f}%  ({best:.0f} GWh)',
                 '是否满足': '是' if ok_a else '否',
                 '缺口': '—' if ok_a else f'{(ab*GEN-best):.1f} GWh'})
    if not ok_a: bad.append('自发自用率(占发电)')

    rows.append({'约束': '上网率（占理论发电量）',
                 '要求': f"{'=' if fixed_export else '≤'}{ex*100:g}%（按{GEN:.1f} GWh发电量折算为{ex*GEN:.1f} GWh）",
                 '物理可达上限': '需结合逐时调度判断' if fixed_export else '—',
                 '是否满足': '待求解' if fixed_export else '未单独判定', '缺口': '—'})

    if not bad:
        return None

    return {
        '不满足约束': bad,
        '约束诊断': rows,
        '关键数据': {'负荷年电量(GWh)': round(LOAD, 2), '理论发电量(GWh)': round(GEN, 2),
                     '不配储直供上限(GWh)': round(direct0, 2),
                     f'配储{cb_max/1e3:.0f}MWh直供上限(GWh)': round(best, 2),
                     '绝对天花板(GWh)': round(ceil_, 2),
                     '绝对天花板(占负荷)': f'{ceil_/LOAD*100:.2f}%'},
        '说明': '本次未求解 —— 上述约束在物理上无法同时满足, 求解器只会在不可行问题上空转。'
                '这与「买卖互斥」无关, 那是目标函数偏好, 不影响可行性。',
    }


def _precheck_green_feasible(data, params, assets, callback=print):
    """兼容入口(run_self_invest 在用): 该路径的返回契约不同, 无法像定容反价那样返回诊断对象,
    所以仍抛异常 —— 但把 _diagnose_constraints 的完整诊断塞进消息里, 用户照样看得到
    "哪条约束不满足、差多少", 而不是一句 subprocess exit 1。"""
    diag = _diagnose_constraints(data, params, assets)
    if not diag:
        return
    lines = [f"政策约束不可行: {'、'.join(diag['不满足约束'])}", '']
    for r in diag['约束诊断']:
        lines.append(f"  {r['约束']}: 要求 {r['要求']} / 物理可达上限 {r['物理可达上限']} / 满足={r['是否满足']}"
                     + ('' if r['缺口'] == '—' else f" / 缺口 {r['缺口']}"))
    lines += ['', diag['说明']]
    raise ValueError('\n'.join(lines))


def _emit_infeasible(diag, data, params, assets, out_dir, callback):
    """约束物理不可满足 → 出简短诊断报告(md + json), 状态标 不可行, 不抛异常。

    这样任务是 done 而不是 error, GUI 能直接把"哪条约束不满足、差多少"渲染出来,
    而不是甩用户一句 subprocess exit 1。
    """
    if float(params.get('CURTAIL_MAX', 1.0) or 1.0) < 1.0:
        diag = dict(diag)
        diag['说明'] = (str(diag.get('说明') or '') + f" 本次另设综合弃电率上限 {float(params['CURTAIL_MAX'])*100:g}%,"
                        " 风光容量固定或储能上限不足时可能压不到该值, 可放宽上限或调大储能/放开风光下限后重试。").strip()
    if params.get('fix_export_ratio'):
        diag = dict(diag)
        export_pct = float(params.get('EXPORT_LIMIT_RATIO', 0.20)) * 100
        diag['说明'] = (str(diag.get('说明') or '') + f' 本次要求实际上网率等于 {export_pct:g}%，'
                        '需与逐时调度和其余约束同时满足。').strip()
    callback('─' * 60)
    callback('未求解: 政策约束在物理上无法同时满足, 出具约束诊断')
    for r in diag['约束诊断']:
        callback(f"  {r['约束']:<20} 要求 {r['要求']:<24} 可达 {r['物理可达上限']:<22} {r['是否满足']}")
    callback('─' * 60)

    out = {'状态': '不可行', '模式': '约束诊断', '端点': {}, '边界条件': {
        '负荷年电量(GWh)': diag['关键数据'].get('负荷年电量(GWh)'),
        '理论发电量(GWh)': diag['关键数据'].get('理论发电量(GWh)'),
        '风电容量上限(MW)': round(float(assets['wind']['max']) / 1e3, 1),
        '光伏容量上限(MW)': round(float(assets['pv']['max']) / 1e3, 1),
        '储能容量上限(MWh)': round(float((assets.get('batt') or {}).get('max', 0) or 0) / 1e3, 1),
        '650约束': (f"自发自用≥{params.get('absorption_ratio', 0)*100:.0f}%发电 / "
                    f"绿电≥{params.get('TARGET_GREEN_RATIO', 0)*100:.2f}%负荷 / "
                    f"上网{'=' if params.get('fix_export_ratio') else '≤'}"
                    f"{params.get('EXPORT_LIMIT_RATIO', 0.2)*100:g}%理论发电量"),
    }, **diag}

    if out_dir:
        outp = Path(out_dir); outp.mkdir(parents=True, exist_ok=True)
        L = ['# 约束诊断报告（本次未求解）', '',
             '## 一、结论', '',
             f"下列约束在当前装机与数据下**物理上无法满足**：**{'、'.join(diag['不满足约束'])}**。", '',
             diag['说明'], '', '## 二、逐条约束体检', '',
             '| 约束 | 要求 | 物理可达上限 | 是否满足 | 缺口 |', '|---|---|---|---|---|']
        for r in diag['约束诊断']:
            L.append(f"| {r['约束']} | {r['要求']} | {r['物理可达上限']} | {r['是否满足']} | {r['缺口']} |")
        L += ['', '## 三、关键数据', '', '| 项 | 值 |', '|---|---|']
        for k, v in diag['关键数据'].items():
            L.append(f'| {k} | {v} |')
        L.append('')
        (outp / '约束诊断报告.md').write_text('\n'.join(L), encoding='utf-8')
        (outp / 'size_reverse_result.json').write_text(
            json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    return out


def run(xlsx_path: str, out_dir: str = None, callback=print, targets=None,
        fixed_caps: dict = None, finance_cfg: dict = None) -> dict:
    """绿电直连 定容反价流水线。
    - 默认【区间模式】: 一次储能扫描 → 双边际阈值带得容量区间, 两端各反求三档直供电价。
        下端 = 紧阈值(params['marginal_threshold'], 默认3.15e-5) 边际首次跌破处(小储能)；
        上端 = 松阈值(params['marginal_threshold_loose'], 默认3.0e-5) 边际首次跌破处(大储能)。
        边际 = 每再加 1MWh 储能, 自投后等效电价再降多少(元/kWh); 采用左端点口径。
    - fixed_caps={'wind':kW,'pv':kW,'batt':kWh} 给定时【指定容量模式】: 跳过定容, 单点反价。
    - finance_cfg: 经评模块边界条件(造价/融资/运维/衰减/利用小时/电芯更换), 见 _apply_finance_cfg。
    """
    targets = [tuple(t) for t in targets] if targets else DEFAULT_TARGETS
    data, params, assets = load_standard_input(xlsx_path)

    # env 覆盖政策约束 (与 run_self_invest.py / run_standard.py 一致; worker.py 把 API 的
    #   target_green_ratio/absorption_ratio/export_limit_ratio 写进这三个环境变量, 之前这里漏读, 参数是死的)
    for env_key, p_key in (('TARGET_GREEN_RATIO', 'TARGET_GREEN_RATIO'),
                           ('ABSORPTION_RATIO',   'absorption_ratio'),
                           ('EXPORT_LIMIT_RATIO', 'EXPORT_LIMIT_RATIO')):
        v = os.environ.get(env_key)
        if v not in (None, ''):
            params[p_key] = float(v)

    # 经评模块边界条件 (造价 override 必须在扫描前, 才能反映到定容)
    _apply_finance_cfg(params, finance_cfg, callback)

    # ── 到户电价组成四项: 经评模块未传时, 回落到【标准输入文件里的 1192 费用】, 而非硬编码默认 ──
    #   坑: 文件里的费用读进来存的是另一套键名(PRICE_TD_VOL/SYS_OPS_FEE/GOV_FUND_FEE/LINE_LOSS_FEE),
    #   而到户价换算/展示读 td_price/gov_fund/sys_op_fee/line_loss(只有 GUI 经评模块会传)。
    #   于是走 API 不填经评时会静默套用秦淮默认值(0.029/0.0434/...), 与项目实际不符。
    for _dst, _src in (('td_price', 'PRICE_TD_VOL'), ('gov_fund', 'GOV_FUND_FEE'),
                       ('sys_op_fee', 'SYS_OPS_FEE'), ('line_loss', 'LINE_LOSS_FEE')):
        if params.get(_dst) is None and params.get(_src) is not None:
            params[_dst] = float(params[_src])
            callback(f"  [到户口径] {_dst} 未显式给定, 取标准输入文件值 {params[_dst]:.4f} 元/kWh")

    # 网购电量价(到户组成对比展示用): 未显式指定则从标准输入的逐时下网电价自动推导.
    #   下网电价(购电价) = 电量价 + 杂费 → 电量价 = 逐时下网电价均值 − 杂费(输配+基金+系统运行费+线损).
    #   注: 实际经济性用的是文件逐时购电价(gp), 不受此参数影响; 此参数仅决定展示表"网购电"列.
    if params.get('retail_energy_price') is None:
        _fee = (float(params.get('td_price', 0.0290) or 0.0290)
                + float(params.get('gov_fund', 0.0434) or 0.0434)
                + float(params.get('sys_op_fee', 0.1006) or 0.1006)
                + float(params.get('line_loss', 0.0127) or 0.0127))
        _gp = np.asarray(data.get('grid_buy_price'), dtype=float)
        _gp = _gp[_gp > 1e-6]
        if _gp.size:
            params['retail_energy_price'] = round(float(np.mean(_gp)) - _fee, 4)
            callback(f"  [到户展示] 网购电量价自动推导 = 下网电价均{float(np.mean(_gp)):.4f} − 杂费{_fee:.4f} "
                     f"= {params['retail_energy_price']:.4f} 元/kWh")

    # 绿电直连结算铁律: 买卖逐时互斥 + 满足负荷后余电才上网 (默认开, 可经评关).
    #   关掉会允许尖峰节点价>到户价时"负荷全额购网 + 绿电/储能全额高价上网"的套利.
    params['no_simul_import_export'] = bool((finance_cfg or {}).get('no_simul_import_export', True))
    callback(f"  [经评] 买卖互斥(绿电优先自用): {'开' if params['no_simul_import_export'] else '关'}")

    # 政策约束体检: 物理上不可能满足时不再求解, 出一份"哪条约束不满足"的简短诊断(不当报错处理)
    _diag = _diagnose_constraints(data, params, assets)
    if _diag:
        return _emit_infeasible(_diag, data, params, assets, out_dir, callback)

    # 双边际阈值带: 紧阈值(高, 下端小储能) / 松阈值(低, 上端大储能)
    _thr_hi = float(os.environ.get('GD_MARGINAL_THRESHOLD_HI')
                    or params.get('marginal_threshold', 3.15e-5))     # 紧 (默认 3.15e-5) → 下端
    _thr_lo = float(os.environ.get('GD_MARGINAL_THRESHOLD_LO')
                    or params.get('marginal_threshold_loose', 3.0e-5))  # 松 (默认 3.0e-5) → 上端
    _step = float(params.get('marginal_step_mwh', 25.0))

    # 逐年模拟: 评价年限(默认=项目年限, 可 25=光伏寿命) + 发电年衰减率
    _sim_years = int(float(os.environ.get('GD_SIM_YEARS') or params.get('sim_years') or params.get('project_years', 20)))
    _degr = float(os.environ.get('GD_GEN_DEGRADATION') or params.get('gen_degradation', 0.0) or 0.0)
    params['sim_years'] = _sim_years
    params['gen_degradation'] = _degr

    endpoints = {}          # 名称 -> endpoint dict
    sizing_range = None
    ps_rows = None
    # 按指定绿电直供到户价定容 (finance_cfg['price_sizing'] = {'price': 到户价, 'metric': 'irr'|'npv'}); 指定容量时不起作用
    _ps = (finance_cfg or {}).get('price_sizing') or None
    if _ps and _ps.get('price') in (None, ''):
        _ps = None
    if _ps and fixed_caps:
        callback("  [按价定容] 已指定容量, 按价定容不起作用(仍附加该价一档)")
        targets = list(targets) + [('price', float(_ps['price']))]
        _ps = None

    if fixed_caps:
        # ── 指定容量模式 ──
        callback("① 指定容量模式: 跳过自动定容, 锁定风光储 ...")
        # 先按【指定的这组容量】体检: 诊断用的是严格上界, 判不可行就一定不可行 ——
        #   直接短路, 省掉一次注定失败的 8760h LP(实测 ~100s)。
        _a_pre = {'wind': {'min': float(fixed_caps.get('wind', assets['wind']['min'])),
                           'max': float(fixed_caps.get('wind', assets['wind']['max']))},
                  'pv':   {'min': float(fixed_caps.get('pv', assets['pv']['min'])),
                           'max': float(fixed_caps.get('pv', assets['pv']['max']))},
                  'batt': {'min': float(fixed_caps.get('batt', assets['batt']['min'])),
                           'max': float(fixed_caps.get('batt', assets['batt']['min']))}}
        _d_pre = _diagnose_constraints(data, params, _a_pre)
        if _d_pre:
            r = {'状态': 'Infeasible', 'error': '指定容量下政策约束不可满足(开跑前体检拦截)'}
        else:
            r = _run_case7_locked(data, params, assets,
                                  float(fixed_caps.get('batt', assets['batt']['min'])),
                                  wind_kw=fixed_caps.get('wind'), pv_kw=fixed_caps.get('pv'))
        if r.get('状态') != 'Optimal':
            # 指定容量模式单点无解 —— 原来直接返回 {'状态':'Infeasible'} 且【一个文件都不写】,
            #   任务是 done 但 GUI 拿不到 result.json, 只能渲染出一个空壳(定容判据/节点价均全是 "-")。
            #   现在按【用户指定的那组容量】体检并出诊断报告, 与自动定容模式口径一致。
            _a_fx = {'wind': {'min': float(fixed_caps.get('wind', assets['wind']['min'])),
                              'max': float(fixed_caps.get('wind', assets['wind']['max']))},
                     'pv':   {'min': float(fixed_caps.get('pv', assets['pv']['min'])),
                              'max': float(fixed_caps.get('pv', assets['pv']['max']))},
                     'batt': {'min': float(fixed_caps.get('batt', assets['batt']['min'])),
                              'max': float(fixed_caps.get('batt', assets['batt']['min']))}}
            _dfx = _diagnose_constraints(data, params, _a_fx)
            if _dfx:
                _dfx = dict(_dfx)
                _dfx['不满足约束'] = [f'{c}(在指定容量 储{_a_fx["batt"]["max"]/1e3:.0f}MWh 下)'
                                      for c in _dfx['不满足约束']]
                _dfx['说明'] = ('指定容量模式下, 这组风光储容量无法同时满足上述约束, 未求解。'
                                '这与「买卖互斥」无关, 那是目标函数偏好, 不影响可行性。')
            else:
                _dfx = {'不满足约束': ['(指定容量单点无解, 非三条政策约束可定位)'],
                        '约束诊断': [{'约束': '指定容量单点求解', '要求': 'Optimal',
                                      '物理可达上限': str(r.get('状态', 'Infeasible')),
                                      '是否满足': '否', '缺口': str(r.get('error', ''))[:120]}],
                        '关键数据': {'指定风电(MW)': _a_fx['wind']['max'] / 1e3,
                                     '指定光伏(MW)': _a_fx['pv']['max'] / 1e3,
                                     '指定储能(MWh)': _a_fx['batt']['max'] / 1e3},
                        '说明': '指定容量单点求解未得到最优解。这与「买卖互斥」无关。'}
            return _emit_infeasible(_dfx, data, params, assets, out_dir, callback)
        callback(f"  指定容量: 风 {r.get('风电容量(kW)',0)/1e3:.1f} / 光 {r.get('光伏容量(kW)',0)/1e3:.1f} MW "
                 f"/ 储 {r.get('储能容量(kWh)',0)/1e3:.2f} MWh")
        callback("② 基于自投调度反求三档直供电价 ...")
        endpoints['指定容量'] = _reverse_price_endpoint(r, params, targets, callback)
        mode = '指定容量'
    elif _ps:
        # ── 按指定绿电直供到户价定容: 逐点按该价评经济性, 取 IRR/NPV 最高的储能 ──
        _pp = float(_ps['price'])
        _metric = 'npv' if str(_ps.get('metric', 'irr')).lower() == 'npv' else 'irr'
        callback(f"① 按指定绿电直供到户价 {_pp:g} 元/kWh 定容 (case7 自投) ...")
        try:
            cb_best, r_best, ps_rows, ps_key = _price_sizing_scan(
                data, params, assets, _step, _pp, _metric, callback,
                refine=bool(_ps.get('refine', True)))
        except ValueError as _e:
            _d2 = _diagnose_constraints(data, params, assets) or {
                '不满足约束': ['(求解器全线无解, 非单一约束可定位)'],
                '约束诊断': [{'约束': '储能容量扫描', '要求': '至少 1 个可行点',
                              '物理可达上限': '0 个', '是否满足': '否', '缺口': str(_e)}],
                '关键数据': {}, '说明': '按价定容的储能扫描没有一个可行点。'}
            return _emit_infeasible(_d2, data, params, assets, out_dir, callback)
        _edge = cb_best in (ps_rows[0]['储能(MWh)'], ps_rows[-1]['储能(MWh)'])
        sizing_range = {
            '按价定容MWh': round(cb_best, 2),
            '指定到户价(元/kWh)': _pp, '评价指标': ps_key,
            '最优值': next(r[ps_key] for r in ps_rows if r['储能(MWh)'] == round(cb_best, 2)),
            '扫描范围MWh': f"{ps_rows[0]['储能(MWh)']}~{ps_rows[-1]['储能(MWh)']}",
            '定容判据': f"按指定绿电直供到户价 {_pp:g} 元/kWh 取{ps_key.replace('%', '').replace('万', '')}最高",
            **({'提示': '最优点在扫描边界, 放宽储能上下限可能更优'} if _edge else {}),
        }
        callback("② 锁定最优容量, 按指定到户价评价(三档 IRR 反求作参照) ...")
        _tg = [('price', _pp)] + [t for t in targets if not (t[0] == 'price' and float(t[1]) == _pp)]
        ep = _reverse_price_endpoint(r_best, params, _tg, callback)
        ep['三档反求'][f'price_{_pp}']['是否定容价'] = True
        endpoints['按价最优'] = ep
        mode = '按价定容'
    else:
        # ── 区间模式: 一次扫描 → 双边际阈值带 (紧阈值→下端小储能 / 松阈值→上端大储能) ──
        callback("① 储能扫描定容 (case7 自投) ...")
        try:
            cbs, prices, pbs = _scan_self_invest_curve(data, params, assets, _step, callback)
        except ValueError as _e:
            # 预检放行但求解器仍全线无解(其他约束/数据原因) —— 同样出诊断, 不甩 subprocess exit 1
            _d2 = _diagnose_constraints(data, params, assets)
            if not _d2:
                # 储能上限够、下限不够 —— 扫描是从下限起步的, 起点不可行就凑不满 2 个点。
                #   再按【扫描下端】体检一次, 直接告诉用户"下限得抬到多少"。
                _bmin = float((assets.get('batt') or {}).get('min', 0.0) or 0.0)
                _bmax = float((assets.get('batt') or {}).get('max', 0.0) or 0.0)
                _a_lo = {k: dict(v) for k, v in assets.items()}
                _a_lo.setdefault('batt', {})['max'] = _bmin
                _d_lo = _diagnose_constraints(data, params, _a_lo)
                if _d_lo:
                    _d2 = dict(_d_lo)
                    _d2['不满足约束'] = [f'{c}(在储能扫描下端 {_bmin/1e3:.0f} MWh 处)' for c in _d_lo['不满足约束']]
                    _d2['说明'] = ('储能扫描从容量下限起步, 下端的点全部不可行, 无法拟合定容曲线。'
                                   '上表是按【扫描下端】口径体检的结果。'
                                   '这与「买卖互斥」无关, 那是目标函数偏好, 不影响可行性。')
            if not _d2:
                _d2 = {
                    '不满足约束': ['(求解器全线无解, 非单一约束可定位)'],
                    '约束诊断': [{'约束': '储能容量扫描', '要求': '至少 2 个可行点',
                                  '物理可达上限': '0 个', '是否满足': '否', '缺口': str(_e)}],
                    '关键数据': {},
                    '说明': '储能容量扫描的每个点都不可行, 无法拟合定容曲线。这与「买卖互斥」无关, '
                            '那是目标函数偏好, 不影响可行性。',
                }
            return _emit_infeasible(_d2, data, params, assets, out_dir, callback)
        _auto_knee = bool((finance_cfg or {}).get('auto_knee', False))
        if _auto_knee:
            # 膝盖模式: 定容锚"边际最陡拐点"(高价值肩部末端), 单点; 曲线抬高/漂移自适应.
            _mf = float((finance_cfg or {}).get('auto_knee_min_frac', 0.5))
            cb_knee = _knee_detect(cbs, prices, callback, min_frac=_mf)
            sizing_range = {
                '下端MWh': round(cb_knee, 2), '上端MWh': round(cb_knee, 2),
                '推荐中点MWh': round(cb_knee, 2), '膝盖MWh': round(cb_knee, 2),
                '定容判据': '膝盖检测(边际最陡拐点)',
            }
            _eps_list = [('推荐', cb_knee)]
            mode = '膝盖'
        else:
            # 区间模式: 双边际阈值带 (紧阈值→下端小储能 / 松阈值→上端大储能)
            if bool((finance_cfg or {}).get('auto_threshold', False)):
                _tb = (finance_cfg or {}).get('auto_band_mwh') or (80.0, 120.0)
                _sep = float((finance_cfg or {}).get('auto_sep_e5', 0.25)) * 1e-5
                _thr_hi, _thr_lo = _auto_threshold(cbs, prices, callback, sep=_sep, tgt=tuple(_tb))
            cb_hi = _marginal_cutoff_mwh(cbs, prices, _thr_hi, callback)   # 紧阈值 → 较小储能
            cb_lo = _marginal_cutoff_mwh(cbs, prices, _thr_lo, callback)   # 松阈值 → 较大储能
            if cb_hi is None:
                cb_hi = cbs[-1]; callback(f"    边际全程 > 紧阈值 → 取最大储能 {cb_hi:.1f} MWh")
            else:
                callback(f"    [紧阈值] {_thr_hi*1e5:.2f}e-5 → {cb_hi:.2f} MWh")
            if cb_lo is None:
                cb_lo = cbs[-1]; callback(f"    边际全程 > 松阈值 → 取最大储能 {cb_lo:.1f} MWh")
            else:
                callback(f"    [松阈值] {_thr_lo*1e5:.2f}e-5 → {cb_lo:.2f} MWh")
            lo_mwh, hi_mwh = sorted([cb_hi, cb_lo])   # 下端(小) / 上端(大)
            sizing_range = {
                '下端MWh': round(lo_mwh, 2), '上端MWh': round(hi_mwh, 2),
                '推荐中点MWh': round((lo_mwh + hi_mwh) / 2.0, 2),
                '紧阈值(x1e-5)': round(_thr_hi * 1e5, 3), '松阈值(x1e-5)': round(_thr_lo * 1e5, 3),
                '紧阈值→MWh': round(cb_hi, 2), '松阈值→MWh': round(cb_lo, 2),
                '定容判据': f"双边际阈值带: 紧 {_thr_hi*1e5:.2f}e-5(下端) / 松 {_thr_lo*1e5:.2f}e-5(上端)",
            }
            callback(f"  定容区间: [{lo_mwh:.1f}, {hi_mwh:.1f}] MWh "
                     f"(紧阈值 {cb_hi:.1f} / 松阈值 {cb_lo:.1f})")
            _eps_list = [('下端', lo_mwh), ('上端', hi_mwh)]
            mode = '区间'

        callback("② 锁定容量, 反求三档直供电价 ...")
        for nm, cb in _eps_list:
            r = _run_case7_locked(data, params, assets, cb * 1e3)
            if r.get('状态') != 'Optimal':
                callback(f"  [{nm}] {cb:.1f}MWh 求解失败: {r.get('状态')}"); continue
            endpoints[nm] = _reverse_price_endpoint(r, params, targets, callback)

    # ── 弃电率上限对比 (主方案上限 + 额外对比档): 风光锁在主方案/指定装机, 储能在标准输入上下限内优化 ──
    _cmp_levels = sorted({c for c in ([params.get('CURTAIL_MAX')] + list(params.get('_curtail_caps') or []))
                          if c is not None and 0 < float(c) < 1}, reverse=True)
    curtail_cmp = None
    if _cmp_levels:
        try:
            _cp0 = next(iter(endpoints.values()))['容量'] if endpoints else {}
            curtail_cmp = _curtail_compare(data, params, assets, targets, _cmp_levels, callback,
                                           wind_kw=_cp0.get('wind'), pv_kw=_cp0.get('pv'), batt_kwh=_cp0.get('batt'))
        except Exception as _e:
            callback(f"  (弃电率对比跳过: {type(_e).__name__}: {_e})")

    # ── 边界条件 (共用) ──
    _land_info = {'mu': None, 'wan': None}
    for _e in endpoints.values():
        if _e.get('_land_rent_wan_calc') is not None:
            _land_info = {'mu': _e.get('_land_mu_total'), 'wan': _e.get('_land_rent_wan_calc')}
            break
    bc = {
        '造价': {'风元每kW': params['costw'], '光元每kW': params['costs'], '储元每kWh': params['costb']},
        '节点价均元每kWh': round(float(np.mean(data['node_price'])), 4),
        '折现率': params['discount_rate'], '所得税率': params['income_tax'],
        '折旧年限': params['deprec_years'], '残值率': params['residual_rate'], '项目年限': params['project_years'],
        '贷款': f"{params['loan_ratio']*100:.0f}%@{params['loan_rate']*100:.1f}%×{params['loan_years']}年",
        '运维率(无运维分段时用)': params.get('om_rate'), '运维年增长': params.get('om_growth', 0.0),
        **({'储能运维(元/Wh·年)': (f"{params.get('storage_om_per_wh')}，质保"
                                 f"{params.get('storage_warranty_years', 5)}年后+"
                                 f"{params.get('storage_om_post_warranty_per_wh', 0)}，年增"
                                 f"{float(params.get('storage_om_growth', 0) or 0)*100:g}%(线性)")}
           if params.get('storage_om_per_wh') else {}),
        '运行期(年) 风/光/储': f"{params.get('life_wind')}/{params.get('life_pv')}/{params.get('life_batt')}",
        '固定年成本万': params['FIXED_ANNUAL_COST'],
        # 用地租金: 按亩推算时把算出来的亩数与年租金如实列出(手填总额时不显示)
        **({'用地面积(亩)': _land_info.get('mu'),
            '用地租金(万元/年)': _land_info.get('wan'),
            '用地租金口径': (f"按占地推算: {params.get('mu_per_mw_pv', 25)}亩/MW(光伏)"
                            + (f" + {params.get('mu_per_mw_wind')}亩/MW(风电)"
                               if float(params.get('mu_per_mw_wind', 0) or 0) > 0 else '')
                            + f" × {params.get('land_rent_per_mu')}元/亩·年")}
           if _land_info.get('wan') is not None else {}),
        '定容判据': ((sizing_range or {}).get('定容判据', '自动定容')
                    if mode in ('区间', '膝盖', '按价定容') else '指定容量(跳过自动定容)'),
        '评价年限(年)': _sim_years,
        '发电年衰减率%': round(_degr * 100, 3),
        '余电上网折算系数': float(params.get('SPOT_EXPORT_FACTOR', 1.0) or 1.0),
        '结算制式': ('单一制(仅电量电价, 无容量电费)' if bool((finance_cfg or {}).get('single_tariff', False))
                    else '传统两部制(电量电费按实际用电量含自发自用缴纳; 可靠性要求高/需容量备份项目可选)'
                    if bool((finance_cfg or {}).get('legacy_two_part_tariff', False))
                    else '新两部制(下网电量免输配电度价, 自发自用免电量电费, 仅折算固定容量费; 默认口径)'),
        '容配比DC/AC': float((finance_cfg or {}).get('pv_dc_ac_ratio', 1.2) or 1.2),
        '平均负荷率': round(float(params.get('AVG_LOAD_FACTOR', 0.5) or 0.5), 4),
        '1192口径': ('自投调度: 直供量 = 绿电直供年合计(含储能保供); 上网收入 = 余电上网 x 节点价 x 折算系数'
                    if not bool(params.get('EXCLUDE_EXPORT_REVENUE', False))
                    else '自投调度: 直供量 = 绿电直供年合计(含储能保供); 【经评不计余电上网收入】上网电量照常发生但收入不归项目'),
        **({'经评上网收入口径': f"不计入(定容仍按上网收益优化; 首年被剔除 {params.get('_export_revenue_excluded_wan', 0):.1f} 万元)"}
           if bool(params.get('EXCLUDE_EXPORT_REVENUE', False)) else {}),
        **({'下网电口径': '不优化下网电: 储能放电不得顶替下网电量(只能上网), 下网电 = 负荷 − 风光直供'}
           if bool(params.get('NO_STORAGE_TO_LOAD', False)) else {}),
        '650约束': f"自发自用≥{params['absorption_ratio']*100:.0f}%发电/绿电≥{params['TARGET_GREEN_RATIO']*100:.0f}%负荷/上网{'=' if params.get('fix_export_ratio') else '≤'}{params['EXPORT_LIMIT_RATIO']*100:g}%理论发电量",
        '买卖互斥口径': ('逐时互斥: 同一小时有下网购电则不上网, 满足负荷后的余电照常上网(套利时段 LP 内上网价封顶为下网边际成本)'
                         if params.get('no_simul_import_export') else '关闭(允许同一小时购电与上网)'),
        '逐年电量口径': '按利用小时校准理论发电量, 弃电比例沿用 LP 调度结果' if (params.get('wind_hours') and params.get('pv_hours'))
                         else '沿用 LP 调度电量(按衰减率逐年递减)',
        **({'弃电率上限': f"综合弃电率(弃风+弃光)/理论发电 ≤ {float(params['CURTAIL_MAX'])*100:g}%"}
           if float(params.get('CURTAIL_MAX', 1.0) or 1.0) < 1.0 else {}),
    }

    out = {'状态': 'Optimal', '模式': mode, '边界条件': bc, '端点': endpoints}
    if curtail_cmp:
        out['弃电率对比'] = curtail_cmp
    if sizing_range is not None:
        out['定容区间'] = sizing_range
    if ps_rows:
        out['按价定容扫描'] = ps_rows

    # ── 控制台摘要 ──
    callback("─" * 60)
    if sizing_range and '按价定容MWh' in sizing_range:
        callback(f"定容(按价): {sizing_range['按价定容MWh']} MWh  [{sizing_range.get('定容判据','')}]")
    elif sizing_range and '膝盖MWh' in sizing_range:
        callback(f"定容(膝盖): {sizing_range['膝盖MWh']} MWh  [{sizing_range.get('定容判据','')}]")
    elif sizing_range:
        callback(f"定容区间: [{sizing_range['下端MWh']}, {sizing_range['上端MWh']}] MWh "
                 f"(紧阈值 {sizing_range.get('紧阈值→MWh')} / 松阈值 {sizing_range.get('松阈值→MWh')})")
    for nm, ep in endpoints.items():
        cp = ep['容量']
        callback(f"● {nm}: 风{cp['wind']/1e3:.0f}/光{cp['pv']/1e3:.0f}MW/储{cp['batt']/1e3:.1f}MWh, "
                 f"总投资{ep['总投资(万元)']:.0f}万")
        for tag, m in ep['三档反求'].items():
            if 'error' in m:
                callback(f"    {m.get('label')}: {m['error']}"); continue
            callback(f"    {m['label']:14s} → 直供电价 {m['直供电价(元/kWh)']} 元/kWh "
                     f"(资本金IRR {m['资本金IRR%']}% 静态PB {m['静态回收期年']}y)")
    callback("─" * 60)

    if out_dir:
        outp = Path(out_dir); outp.mkdir(parents=True, exist_ok=True)
        # xlsx 先写 (需要端点里的 _res_fwd 逐时 log)
        _write_xlsx(outp / '定容反价结果.xlsx', out, bc, endpoints, sizing_range, callback)
        _write_report(outp / '测算报告.md', out, callback)     # 公文式报告(md, xxxx占位)
        _write_report_docx(outp / '测算报告.docx', out, callback)  # 公文格式 docx(保留套话)
        # json 去掉 _res_fwd (体积大/不可序列化) 再落盘, 供 GUI 渲染
        out_json = dict(out)
        out_json['端点'] = {nm: {k: v for k, v in ep.items() if k != '_res_fwd'}
                            for nm, ep in endpoints.items()}
        _prof = _daily24_profile(endpoints)                    # 日内24h曲线 → 供 GUI 堆积柱状图
        if _prof is not None:
            out_json['日内24h曲线'] = _prof.reset_index().to_dict('records')
        (outp / 'size_reverse_result.json').write_text(
            json.dumps(out_json, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    return out


def _write_xlsx(xlsx_path, out, bc, endpoints, sizing_range, callback):
    """整合成单个 xlsx: 汇总 / (定容区间) / 三档反求 / 能量流 / 现金流×端点×档 / 调度log×端点."""
    try:
        import pandas as pd
        with pd.ExcelWriter(xlsx_path, engine='openpyxl') as xw:
            # ① 汇总: 关键指标(每端点一列) + 代表配置(下端/首端点)的 到户电价/逐年量收益/逐年现金流 全搞进一张
            # 平准化售价的口径标签随实际代表档动态生成, 别写死"7%"(改档后会标签与数不符)
            _lb = '未知口径'
            for _e in endpoints.values():
                _lb = ((_e.get('定容侧指标') or {}).get('等效电价') or {}).get('LCOE口径') or _lb
                break
            idx = ['风(MW)', '光(MW)', '储(MWh)', '总投资(万元)', '基线等效电价(元/kWh)',
                   '自投后等效电价(元/kWh)', '等效电价降幅(%)', f'度电平准化售价@{_lb}(元/kWh)',
                   '真实自发供负荷(GWh)', '真实自发供负荷占负荷(%)', '消纳率(%)', '弃光率(%)',
                   '余电上网结算均价(元/kWh)', '风光直接上网均价(元/kWh)', '储能放电上网均价(元/kWh)']
            summ = {'指标': idx}
            for nm, ep in endpoints.items():
                cp = ep['容量']; dc = ep['定容侧指标']; evd = dc.get('等效电价') or {}
                summ[nm] = [round(cp['wind']/1e3, 1), round(cp['pv']/1e3, 1), round(cp['batt']/1e3, 2),
                            round(ep['总投资(万元)'], 0), evd.get('基线'), evd.get('自投后'),
                            evd.get('降幅%'), evd.get('LCOE'), dc.get('真实自发供负荷(GWh)'),
                            dc.get('真实自发供负荷占负荷%'), dc.get('消纳率%'), dc.get('弃光率%'),
                            dc.get('余电上网结算均价(元/kWh)'), dc.get('风光直接上网均价(元/kWh)'),
                            dc.get('储能放电上网均价(元/kWh)')]
            pd.DataFrame(summ).to_excel(xw, sheet_name='汇总', index=False)

            # 在同一张「汇总」下方追加代表配置(下端)的三张表
            ws_s = xw.sheets['汇总']

            def _dump(ws, df, r0, title):
                ws.cell(r0, 1, title)
                for j, col in enumerate(df.columns, 1):
                    ws.cell(r0 + 1, j, str(col))
                r = r0 + 2
                for _, row in df.iterrows():
                    for j, v in enumerate(row, 1):
                        ws.cell(r, j, v if (v is None or isinstance(v, (int, float, str))) else str(v))
                    r += 1
                return r + 1     # 空一行

            _rep_nm, _rep_ep = next(iter(endpoints.items()))
            _cur = len(idx) + 3
            # ▼ 电量与电价结构 (电量×均价, 每项标注 log 核算公式) —— 一眼可对上
            _rdc = _rep_ep.get('定容侧指标') or {}
            _rfl = _rdc.get('能量流(GWh)') or {}
            _rrows = [m for m in (_rep_ep.get('三档反求') or {}).values()
                      if 'error' not in m and not m.get('是否指定价')]   # 代表口径排除指定到户价附加档
            _rmid = next((m for m in _rrows if '7%' in str(m.get('label', ''))),
                         (_rrows[len(_rrows) // 2] if _rrows else {}))
            _rps = next((m for m in (_rep_ep.get('三档反求') or {}).values()
                         if isinstance(m, dict) and m.get('是否定容价')), None)
            if _rps:                                   # 按价定容: 代表口径就是定容用的那个价
                _rmid = _rps

            def _yi(g):
                return round(float(g) / 100, 3) if g is not None else None   # GWh→亿kWh
            _estruct = [
                {'电量流': '绿电直供(供数据中心)', '电量(亿kWh)': _yi(_rdc.get('绿电直供量(GWh)')),
                 '均价(元/kWh)': _rmid.get('直供电价(元/kWh)'), 'log核算': f"{_rmid.get('label','')}反求直供成本价"},
                {'电量流': '余电上网(合计)', '电量(亿kWh)': _yi(_rdc.get('余电上网量(GWh)')),
                 '均价(元/kWh)': _rdc.get('余电上网结算均价(元/kWh)'), 'log核算': 'Σ上网收入/Σ电网卖电'},
                {'电量流': '  ├ 风光直接上网', '电量(亿kWh)': _yi(_rfl.get('风光→上网')),
                 '均价(元/kWh)': _rdc.get('风光直接上网均价(元/kWh)'), 'log核算': 'Σ(流_风光→上网×售电价)/Σ流_风光→上网'},
                {'电量流': '  └ 储能放电上网', '电量(亿kWh)': _yi(_rfl.get('储能→上网')),
                 '均价(元/kWh)': _rdc.get('储能放电上网均价(元/kWh)'), 'log核算': 'Σ(流_储能→上网×售电价)/Σ流_储能→上网'},
                {'电量流': '电网下网(网购补充)', '电量(亿kWh)': _yi(_rfl.get('电网→负荷')),
                 '均价(元/kWh)': _rdc.get('网购下网均价(元/kWh)'),
                 'log核算': 'Σ购电成本/Σ电网买电(=文件负荷下网电价)'},
                {'电量流': '负荷合计', '电量(亿kWh)': _yi(_rdc.get('总负荷(GWh)')), '均价(元/kWh)': None, 'log核算': 'Σ负荷'},
            ]
            _cur = _dump(ws_s, pd.DataFrame(_estruct), _cur, f'▼ {_rep_nm}·电量与电价结构(可由调度log逐时核算)')
            _comp = _rep_ep.get('到户电价组成')
            if isinstance(_comp, list) and _comp:
                _cur = _dump(ws_s, pd.DataFrame(_comp), _cur, f'▼ {_rep_nm}·到户综合电价组成对比(元/kWh)')
            _bl = _rep_ep.get('用户综合到户电价')
            if isinstance(_bl, list) and _bl:
                _cur = _dump(ws_s, pd.DataFrame(_bl), _cur, f'▼ {_rep_nm}·用户综合到户电价(含网购电)')
            _sv = _rep_ep.get('敏感性分析')
            if isinstance(_sv, list) and _sv:
                _cur = _dump(ws_s, pd.DataFrame(_sv), _cur, f'▼ {_rep_nm}·总造价敏感性分析(元/kWh)')
            _yr = _rep_ep.get('逐年直供量与收益')
            if isinstance(_yr, list) and _yr:
                _cur = _dump(ws_s, pd.DataFrame(_yr), _cur, f'▼ {_rep_nm}·逐年绿电直供量与收益')
            _cfs = [(m.get('label'), m.get('现金流拆分')) for m in (_rep_ep.get('三档反求') or {}).values()
                    if isinstance(m, dict) and isinstance(m.get('现金流拆分'), list) and m.get('现金流拆分')]
            if _cfs:
                _lab, _cf = _cfs[len(_cfs) // 2]     # 取中间档(如 IRR7%)
                if _rps and isinstance(_rps.get('现金流拆分'), list) and _rps['现金流拆分']:
                    _lab, _cf = _rps.get('label'), _rps['现金流拆分']
                _cur = _dump(ws_s, pd.DataFrame(_cf), _cur, f'▼ {_rep_nm}·逐年现金流({_lab})')

            # 边界条件
            pd.DataFrame([[k, v] for k, v in bc.items() if not isinstance(v, dict)],
                         columns=['边界条件', '值']).to_excel(xw, sheet_name='边界条件', index=False)

            # ② 定容区间 (区间模式) / 按价定容
            if sizing_range:
                pd.DataFrame(list(sizing_range.items()), columns=['项', '值']).to_excel(
                    xw, sheet_name='定容区间', index=False)
            if out.get('按价定容扫描'):
                pd.DataFrame(out['按价定容扫描']).to_excel(xw, sheet_name='按价定容扫描', index=False)
            _ccmp = out.get('弃电率对比') or {}
            if _ccmp.get('行'):
                _dfc = pd.DataFrame(_ccmp['行'])
                _dfc.to_excel(xw, sheet_name='弃电率对比', index=False)
                _wsc = xw.sheets['弃电率对比']
                _r0 = len(_dfc) + 3
                _wsc.cell(row=_r0, column=1, value='口径'); _wsc.cell(row=_r0, column=2, value=_ccmp.get('口径', ''))
                _wsc.cell(row=_r0 + 1, column=1, value='结论'); _wsc.cell(row=_r0 + 1, column=2, value=_ccmp.get('结论', ''))

            # ③ 三档反求: 端点 × 档
            rows = []
            for nm, ep in endpoints.items():
                for tag, m in ep['三档反求'].items():
                    if 'error' in m:
                        rows.append({'端点': nm, '目标': m.get('label', tag), '结果': m['error']}); continue
                    rows.append({'端点': nm, '目标': m.get('label'),
                                 '储(MWh)': round(ep['容量']['batt']/1e3, 1),
                                 '直供电价(元/kWh)': m.get('直供电价(元/kWh)'),
                                 '资本金IRR%': m.get('资本金IRR%'), '全投资IRR%': m.get('全投资IRR%'),
                                 '资本金静态PB(年)': m.get('资本金静态回收期年'), '资本金动态PB(年)': m.get('资本金动态回收期年'),
                                 '全投资静态PB(年)': m.get('全投资静态回收期年'), '全投资动态PB(年)': m.get('全投资动态回收期年'),
                                 '资本金NPV万': m.get('资本金NPV万'), '全投资NPV万': m.get('全投资NPV万'),
                                 '首年毛收益(万元)': m.get('首年毛收益(万元)'),
                                 '首年资本金税后CF(万元)': m.get('首年资本金税后现金流(万元)')})
            pd.DataFrame(rows).to_excel(xw, sheet_name='三档反求', index=False)

            # ③a 到户综合电价组成对比: 每端点一块 (网购电 vs 绿电直供三档) 竖排到一张 sheet
            comp_all = []
            for nm, ep in endpoints.items():
                pr = ep.get('到户电价组成')
                if isinstance(pr, list) and pr:
                    comp_all.append({'端点': nm, '组成项': '', '网购电': ''})   # 分隔/标题行
                    for r in pr:
                        comp_all.append({'端点': nm, **r})
            if comp_all:
                pd.DataFrame(comp_all).to_excel(xw, sheet_name='到户电价组成对比', index=False)

            # ③a2 用户综合到户电价(含网购电): 绿电+网购按电量加权, 项目常按此口径考核上限
            blend_all = []
            for nm, ep in endpoints.items():
                bl = ep.get('用户综合到户电价')
                if isinstance(bl, list) and bl:
                    blend_all.append({'端点': nm, '项目': '', '全额网购(基准)': ''})
                    for r in bl:
                        blend_all.append({'端点': nm, **r})
            if blend_all:
                pd.DataFrame(blend_all).to_excel(xw, sheet_name='用户综合到户电价', index=False)

            # ③a3 总造价敏感性分析
            sens_all = []
            for nm, ep in endpoints.items():
                sv = ep.get('敏感性分析')
                if isinstance(sv, list) and sv:
                    for r in sv:
                        sens_all.append({'端点': nm, **r})
            if sens_all:
                pd.DataFrame(sens_all).to_excel(xw, sheet_name='总造价敏感性', index=False)

            # ③b 逐年直供量与收益: 每端点一张 (含发电衰减)
            for nm, ep in endpoints.items():
                yr = ep.get('逐年直供量与收益')
                if isinstance(yr, list) and yr:
                    pd.DataFrame(yr).to_excel(xw, sheet_name=(f'逐年直供收益_{nm}')[:31], index=False)

            # ④ 能量流: 每端点一列
            flow_keys = ('风光→负荷', '风光→储能', '风光→上网', '储能→负荷', '储能→上网', '电网→负荷', '电网→储能')
            flow = {'能量流(GWh)': list(flow_keys)}
            for nm, ep in endpoints.items():
                ef = (ep['定容侧指标'].get('能量流(GWh)') or {})
                flow[nm] = [ef.get(k) for k in flow_keys]
            pd.DataFrame(flow).to_excel(xw, sheet_name='能量流', index=False)

            # ⑤ 现金流: 端点 × 档
            for nm, ep in endpoints.items():
                for tag, m in ep['三档反求'].items():
                    cf = m.get('现金流拆分') if isinstance(m, dict) else None
                    if isinstance(cf, list) and cf:
                        _sn = (f'现金流_{nm}_{m.get("label", tag)}')[:31]
                        pd.DataFrame(cf).to_excel(xw, sheet_name=_sn, index=False)

            # ⑥ 日内24h平均出力 (堆积柱状图: 风电/光伏/储能放电/负荷下网)
            _prof = _daily24_profile(endpoints)
            if _prof is not None:
                _prof.to_excel(xw, sheet_name='日内24h曲线')
                try:
                    from openpyxl.chart import BarChart, Reference
                    ws = xw.sheets['日内24h曲线']
                    ch = BarChart(); ch.type = 'col'; ch.grouping = 'stacked'; ch.overlap = 100
                    ch.title = '日内24小时平均出力(堆积)'; ch.y_axis.title = 'MW'; ch.x_axis.title = '时刻'
                    ch.height = 9; ch.width = 18
                    data = Reference(ws, min_col=2, max_col=1 + _prof.shape[1], min_row=1, max_row=_prof.shape[0] + 1)
                    cats = Reference(ws, min_col=1, min_row=2, max_row=_prof.shape[0] + 1)
                    ch.add_data(data, titles_from_data=True); ch.set_categories(cats)
                    ws.add_chart(ch, 'H2')
                except Exception as _ce:
                    callback(f"  (24h图警告: {_ce})")

            # ⑦ 8760 调度log: 每端点一张
            for nm, ep in endpoints.items():
                hl = ((ep.get('_res_fwd') or {}).get('logs') or {}).get('hourly')
                if hl is not None and hasattr(hl, 'to_excel'):
                    hl.to_excel(xw, sheet_name=(f'调度log_{nm}')[:31])
        callback(f"  → 已写整合结果 {xlsx_path}")
    except Exception as _e:
        callback(f"  (写 xlsx 警告: {_e})")


def _monthly_balance(ep):
    """从端点 _res_fwd 逐时 log 聚合逐月电量平衡(万kWh): 风/光/储充/储放/绿电直供/余电上网/电网下网/负荷。"""
    try:
        import pandas as pd
        hl = ((ep.get('_res_fwd') or {}).get('logs') or {}).get('hourly')
        if hl is None:
            return None
        mp = {'风电出力(kW)': '风电', '光伏出力(kW)': '光伏', '储能充电(kW)': '储能充电',
              '储能放电(kW)': '储能放电', '绿电直供(kW)': '绿电直供', '电网卖电(kW)': '余电上网',
              '电网买电(kW)': '电网下网', '负荷(kW)': '负荷'}
        have = [c for c in mp if c in hl.columns]
        m = hl[have].resample('ME').sum() / 1e4
        m.columns = [mp[c] for c in have]
        m.index = [f"{i+1}月" for i in range(len(m))]
        return m.round(0)
    except Exception:
        return None


def _constraint_rows(ep, bc, tot):
    """政策管控指标达标表: [指标, 计算值, 政策约束, 是否满足]。

    ⚠️ 口径以优化器输出为准, 不要自己拿逐月表反推分母 ——
      优化器的「消纳率」定义就是 绿电直供 / 理论总发电, 即 650 号文的【自发自用率】;
      「上网比例」同样以理论总发电为分母。二者与 LP 约束端同口径, 直接取用最可靠。
    """
    dc = ep.get('定容侧指标') or {}
    _f = lambda v: None if v is None else float(v)            # noqa: E731
    _pct = lambda v: f'{v:.2f}%' if v is not None else '—'    # noqa: E731

    _self_use = _f(dc.get('消纳率%'))        # = 自发自用率(占理论发电)
    _export   = _f(dc.get('上网比例%'))      # = 上网率(占理论发电)
    _green    = _f(dc.get('绿电占比%'))      # = 绿电渗透率(占总用电量)
    _cs, _cw  = _f(dc.get('弃光率%')), _f(dc.get('弃风率%'))

    _ab = float(ep.get('_thr_absorption') or 0.60) * 100
    _gr = float(ep.get('_thr_green') or 0.35) * 100
    _ex = float(ep.get('_thr_export', 0.20)) * 100

    rows = []
    if _cs is not None or _cw is not None:
        _txt = []
        if _cw is not None: _txt.append(f'风 {_cw:.2f}%')
        if _cs is not None: _txt.append(f'光 {_cs:.2f}%')
        _cap_txt = str(bc.get('弃电率上限') or '')
        _call = _f(dc.get('综合弃电率%'))
        if _cap_txt and _call is not None:
            _cv = float(_cap_txt.split('≤')[-1].strip().rstrip('%'))
            rows.append(['综合弃电率（' + ' / '.join(_txt) + '）', _pct(_call), f'不高于 {_cv:g}%',
                         '满足' if _call <= _cv + 0.05 else '不满足'])
        else:
            rows.append(['弃电率', ' / '.join(_txt) if _txt else '—', '—', '—'])
    if _self_use is not None:
        rows.append(['自发自用率（占理论发电量）', _pct(_self_use),
                     f'不低于 {_ab:.0f}%', '满足' if _self_use >= _ab - 1e-6 else '不满足'])
    if _export is not None:
        fixed_export = ep.get('固定上网率', False)
        # 优化器展示值保留两位小数，按同一精度核对。
        target = round(_ex, 2)
        meets_export = _export == target if fixed_export else _export <= target
        rows.append(['上网率（占理论发电量）', _pct(_export),
                     f"{'等于' if fixed_export else '不超过'} {_ex:g}%",
                     '满足' if meets_export else '不满足'])
    if _green is not None:
        rows.append(['绿电渗透率（占总用电量）', _pct(_green),
                     f'不低于 {_gr:.0f}%', '满足' if _green >= _gr - 1e-6 else '不满足'])
    return rows


def _write_report_docx(docx_path, out, callback):
    """生成公文格式 docx 测算报告: 保留全部套话(依据/目标函数/边界/经济效益/结论), 项目信息 xxxx 占位, 数据如实。"""
    try:
        from docx import Document
        from docx.shared import Pt
        from docx.oxml.ns import qn
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
    except ImportError:
        callback("  (未装 python-docx, 跳过 docx 报告; 已出 .md)")
        return
    try:
        bc = out.get('边界条件') or {}
        eps = out.get('端点') or {}
        rng = out.get('定容区间') or {}
        nm0 = next(iter(eps)); ep = eps[nm0]
        cp = ep.get('容量') or {}; dc = ep.get('定容侧指标') or {}
        rows3 = [m for m in (ep.get('三档反求') or {}).values() if 'error' not in m]
        # 分离: IRR 反求档(驱动叙述/代表口径) 与 指定到户价附加档(单列呈现, 不进"三档"叙述)
        _irr_rows = [m for m in rows3 if not m.get('是否指定价')]
        _price_rows = [m for m in rows3 if m.get('是否指定价')]
        comp = ep.get('到户电价组成') or []
        blend = ep.get('用户综合到户电价') or []
        wmw, pmw, bmwh = cp.get('wind', 0)/1e3, cp.get('pv', 0)/1e3, cp.get('batt', 0)/1e3
        _dcac = float(bc.get('容配比DC/AC', 1.2) or 1.2)   # 光伏交流→直流 容配比
        invest = ep.get('总投资(万元)', 0)
        cst = bc.get('造价') or {}
        _lbls = [m.get('label', '') for m in _irr_rows]

        doc = Document()
        _CN = WD_ALIGN_PARAGRAPH.CENTER

        def _font(run, cn, sz, bold=False):
            run.font.size = Pt(sz); run.font.bold = bold; run.font.name = cn
            rf = run._element.get_or_add_rPr().get_or_add_rFonts()
            rf.set(qn('w:eastAsia'), cn); rf.set(qn('w:ascii'), cn); rf.set(qn('w:hAnsi'), cn)

        def _para(text, cn='仿宋', sz=14.0, bold=False, center=False, indent=False, line=28):
            p = doc.add_paragraph(); pf = p.paragraph_format
            pf.line_spacing_rule = WD_LINE_SPACING.EXACTLY; pf.line_spacing = Pt(line)
            if center:
                p.alignment = _CN
            if indent:
                pf.first_line_indent = Pt(sz * 2)
            _font(p.add_run(text), cn, sz, bold)
            return p

        def H(txt):        # 一级标题: 黑体 15磅 加粗
            _para(txt, cn='黑体', sz=15, bold=True)

        def P(txt):        # 正文: 仿宋 14磅 首行缩进2字
            _para(txt, cn='仿宋', sz=14, indent=True)

        def TCAP(txt):     # 表标题: 黑体 10.5磅 居中
            _para(txt, cn='黑体', sz=10.5, center=True, line=18)

        def table(headers, data_rows):
            t = doc.add_table(rows=1, cols=len(headers)); t.style = 'Table Grid'

            def _cell(cell, text, bold=False):
                cell.text = ''
                para = cell.paragraphs[0]; para.alignment = _CN
                para.paragraph_format.line_spacing_rule = WD_LINE_SPACING.EXACTLY
                para.paragraph_format.line_spacing = Pt(16)
                _font(para.add_run('' if text is None else str(text)), '仿宋', 10.5, bold)
            for j, h in enumerate(headers):
                _cell(t.rows[0].cells[j], h, bold=True)
            for r in data_rows:
                c = t.add_row().cells
                for j, v in enumerate(r):
                    _cell(c[j], v)
            return t

        # 标题: 方正小标宋简体 20磅 居中 (公文体例)
        _para('xxxx县xxxx数据绿电直连项目电量平衡与经济效益测算', cn='方正小标宋简体', sz=20, center=True, line=36)
        P('说明：文中 xxxx 为项目信息占位（项目名称/地点/单位/接入电压/负荷等），请按实际填写；其余数据由模型测算如实生成。')
        P('为深入贯彻习近平生态文明思想和“碳达峰、碳中和”重大战略决策，落实能源革命综合改革精神及算电协同高质量发展要求，'
          '持续提高数据中心绿色电力消费比例，xxxx（项目单位）联合 xxxx、上海融和元储，就 xxxx县 xxxx 数据中心绿电直连项目'
          '开展电量平衡与经济效益测算。项目拟接入 xxxx kV，数据中心负荷约 xxxx MW。')

        _ccmp = out.get('弃电率对比') or {}
        _cb_rows = [r for r in (_ccmp.get('行') or []) if str(r.get('约束是否起作用', '')) == '是']
        _cbind = bool(_cb_rows)
        _lc_up = any(float(r.get('LCOE较主方案(元/kWh)') or 0) > 0 for r in _cb_rows)
        if _ccmp.get('结论') and _cbind:
            _para('【弃电率与度电成本】' + _ccmp['结论']
                  + ('风光装机不变时，压低弃电率只能靠多配储能，新增储能投资推高平准化度电成本（LCOE）；'
                     '主方案弃电率虽较高，但度电成本更低。' if _lc_up else '')
                  + '详见“弃电率约束对经济性的影响”一节。',
                  cn='仿宋', sz=14, bold=True, indent=True)
        H('一、测算依据')
        P('本项目测算采用融和元储海内经·投顾模型。模型以政策知识库、现货电价数据库及私有项目库为基础，'
          '获取项目所在节点全年逐时现货出清价格，对齐新能源出力及弃电数据，结合数据中心 24 小时不间断、'
          '负荷曲线平坦的用电特性，以用户用电综合成本最低为优化目标，构建混合整数线性规划（MILP）模型，'
          '对全年 8760 小时风、光、储与负荷的电力电量平衡及储能充放电行为进行全过程模拟。模型基于融和元储储能'
          '产品设计参数与电站实际运行数据，合理选取储能系统运行边界与全生命周期性能衰减特性，在满足绿电直连各项'
          '政策管控约束的前提下，统筹平衡绿色电力就地消纳与用户用电成本，优化储能充放电行为以获取项目全生命周期'
          '收益最优，进而求解得到经济最优的储能配置方案及绿电直供电价。')

        H('二、目标函数与边界条件')
        _tariff_regime = str(bc.get('结算制式', ''))
        _single = '单一制' in _tariff_regime
        _legacy = '传统两部制' in _tariff_regime
        if _single:
            _obj_parts = '下网购电电费、余电上网降本、各资产后税年化投资成本三部分构成'
            _tariff_note = '本项目按单一制结算，下网电费仅按电量电价计列，不设容量电费。'
        elif _legacy:
            _obj_parts = '下网购电电费、余电上网降本、各资产后税年化投资成本、自发自用电量电费五部分构成'
            _tariff_note = ('本项目为可靠性要求高、需容量备份项目，按传统两部制结算：容（需）量电费按现行政策执行，'
                            '电量电费按实际用电量（含自发自用电量）以及所在电压等级电量电价标准缴纳——即自发自用绿电'
                            '同样需缴纳电量电费，不享受新两部制下的电量费豁免。')
        else:
            _obj_parts = '下网购电电费、余电上网降本、各资产后税年化投资成本、申报需量容量电费四部分构成'
            _tariff_note = ('本项目按 1192 号文新两部制结算：下网电量不再缴纳系统备用费及输配环节电量电费，'
                            '改按接入公共电网容量折算固定容量费；自发自用绿电免缴电量电费。')
        P('本项目按业主自投模式建模，不设绿电结算环节，目标函数以用户用电综合成本最低（等价于年度降本最大）为准则，'
          '在新能源出力、储能运行、完整能量流分解及政策管控等约束下，对全年 8760 小时求解混合整数线性规划。'
          f'{_tariff_note}目标函数由{_obj_parts}；投资项以后税口径折算为税前收入口径，避免简单资本回收'
          '系数低估投资、导致过度建设。约束（边界）条件包括：新能源出力等式、储能充放功率与 SOC 动态年度闭环、'
          '完整能量流分解（电网仅被动供负荷，无“电网→储能”路径）、变压器/上网容量、年循环寿命，'
          f"以及 650 号文三红线（{bc.get('650约束', '自发自用≥60%发电/绿电≥35%负荷/上网≤20%发电')}）。")
        P('主要测算参数（按约束用途分类）如下表。')
        TCAP('表 2  主要测算参数')
        table(['类别', '参数', '取值'], [
            ['总投约束', '风/光/储单位造价', f"{cst.get('风元每kW','xxxx')} 元/kW / {cst.get('光元每kW','xxxx')} 元/kW / {cst.get('储元每kWh','xxxx')} 元/kWh"],
            ['现金流约束', '折现率 / 评价年限', f"{bc.get('折现率','xxxx')} / {bc.get('评价年限(年)','xxxx')} 年"],
            ['现金流约束', '所得税率 / 融资', f"{bc.get('所得税率','xxxx')} / {bc.get('贷款','xxxx')}"],
            ['现金流约束', '系统运行费/输配/政府性基金', 'xxxx / xxxx / xxxx 元/kWh（见到户电价组成）'],
            ['结算', '结算制式', str(bc.get('结算制式', 'xxxx'))],
            ['结算', '平均负荷率(容量电费固定部分)', f"{bc.get('平均负荷率', 0.5)*100:.2f}%"],
            ['政策约束', '650 号文三红线', str(bc.get('650约束', 'xxxx'))],
            ['定容', '判据', str(bc.get('定容判据', 'xxxx'))],
        ])

        H('三、装机配置及投资估算')
        if rng and rng.get('按价定容MWh') is not None:
            P(f"综合下游负荷规模、场址风光资源条件及绿电直连政策管控要求，按指定绿电直供到户价 "
              f"{rng.get('指定到户价(元/kWh)')} 元/kWh，在储能 {rng.get('扫描范围MWh')} MWh 范围内逐点进行全年生产模拟与经济测算，"
              f"取{str(rng.get('评价指标', '')).replace('%', '').replace('万', '')}最高的配置，推荐储能容量 {rng.get('按价定容MWh')} MWh；"
              f"下文以该配置进行说明。")
        elif rng and rng.get('膝盖MWh') is not None:
            P(f"综合下游负荷规模、场址风光资源条件及绿电直连政策管控要求，经全年生产模拟与经济测算，"
              f"以储能边际降本曲线最陡拐点（膝盖）定容，推荐储能容量 {rng.get('膝盖MWh')} MWh；下文以该配置为代表进行说明。")
        elif rng:
            P(f"综合下游负荷规模、场址风光资源条件及绿电直连政策管控要求，经全年生产模拟与经济测算，推荐储能容量区间"
              f" {rng.get('下端MWh')}~{rng.get('上端MWh')} MWh；下文以下端 {bmwh:.1f} MWh 为代表配置进行说明。")
        else:
            P(f"经全年生产模拟与经济测算，本项目配置为风电 {wmw:.0f} MW、光伏 {pmw:.1f} MW（交流）/{pmw*_dcac:.1f} MWp（直流）、储能 {bmwh:.1f} MWh。")
        TCAP('表 3  项目投资估算表')
        table(['项目', '建设规模', '投资(万元)'], [
            ['集中式风电', f'{wmw:.0f} MW', '—'],
            ['集中式光伏', f'{pmw:.1f} MW(交流) / {pmw*_dcac:.1f} MWp(直流)', '—'],
            ['储能电站', f'{bmwh:.1f} MWh', '—'],
            ['合计静态总投资', '—', f'{invest:,.0f}'],
        ])

        H('四、发电消纳与电力平衡分析')
        P('经全年 8760 小时电力电量平衡测算，逐月电量平衡与各项政策管控指标达标情况见下表。')
        mb = _monthly_balance(ep)
        _tot = None
        if mb is not None:
            _tot = mb.sum()          # 各列全年合计, 供下方占比表复用
            TCAP('表 4  全年逐月电量平衡表（单位：万 kWh）')
            _rows = [[idx] + [f"{v:,.0f}" for v in mb.loc[idx].tolist()] for idx in mb.index]
            _rows.append(['全年'] + [f"{v:,.0f}" for v in _tot.tolist()])   # ← 底部全年合计行
            table(['月份'] + list(mb.columns), _rows)
        else:
            P('（逐月电量平衡数据见配套 xlsx「调度log」聚合。）')

        # ── 政策管控指标达标表 (原为正文叙述, 改表格呈现) ──
        _cons = _constraint_rows(ep, bc, _tot)
        if _cons:
            TCAP('表 5  政策管控指标达标情况')
            table(['指标', '计算值', '政策约束', '是否满足'], _cons)

        H('五、经济效益分析')
        # 代表口径: 取资本金IRR7%(缺则IRR档中位); 指定到户价附加档不参与代表口径选取
        _mid = next((m for m in _irr_rows if '7%' in str(m.get('label', ''))),
                    (_irr_rows[len(_irr_rows) // 2] if _irr_rows else {}))
        _rbf = (ep.get('_res_fwd') or {}).get('revenue_breakdown') or {}
        if _legacy:
            _new_fee = _rbf.get('两制式对比_新两部制固定容量费(万元/年)')
            _leg_fee = _rbf.get('两制式对比_传统两部制总电量电费(万元/年)')
            if _new_fee is not None and _leg_fee is not None:
                _diff = _leg_fee - _new_fee
                _cheaper = '传统两部制' if _diff < 0 else '新两部制'
                P(f'两制式静态对比（不影响定容/降本额，两制式下最优容量与年降本额完全一致，'
                  f'差异仅体现在年度总成本）：新两部制固定容量费 {_new_fee:.1f} 万元/年 '
                  f'（按接入容量×平均负荷率×730h折算），传统两部制总电量电费 {_leg_fee:.1f} 万元/年 '
                  f'（按全年实际用电量含自发自用折算）；本项目场景下，{_cheaper}账面成本更低约 '
                  f'{abs(_diff):.1f} 万元/年，供是否选择传统两部制参考。')
        _v_dir = float(_rbf.get('绿电直供量(GWh)') or 0.0)               # 年直供量 GWh (=log Σ绿电直供)
        _v_exp = float(_rbf.get('余电上网量(GWh)') or 0.0)               # 年上网量 GWh (=log Σ电网卖电)
        _exp_rev = float(_rbf.get('余电上网收入(万元/年)') or 0.0)        # 年上网收入 万元 (=log Σ上网收入)
        _p_dir = float(_mid.get('直供电价(元/kWh)') or 0)                 # 直供成本价(反求)
        # 上网结算价 = 上网收入/上网电量(电量加权), 而非节点简单均价——余电集中在高价时段上网, 两者差别大
        _p_node = round(_exp_rev / _v_exp / 100.0, 4) if _v_exp else float(bc.get('节点价均元每kWh') or 0)
        _node_simple = bc.get('节点价均元每kWh')
        _lcoe = (dc.get('等效电价') or {}).get('LCOE')                   # 度电平准化成本(全投资口径)
        _tot_e = _v_dir + _v_exp
        _avg_sell = round((_p_dir * _v_dir + _p_node * _v_exp) / _tot_e, 4) if _tot_e else 0.0
        _midlbl = _mid.get('label', '目标口径')
        _tot = [r for r in comp if '合计' in str(r.get('组成项'))]
        _gridtot = _tot[0].get('网购电') if _tot else 'xxxx'
        _dtot = ' / '.join(str(_tot[0].get(l)) for l in _lbls) if _tot else 'xxxx'
        P('本项目收益由绿电直供与余电上网两部分构成：绿电直供按结算电价供给数据中心，富余绿电参与电力现货市场交易上网。'
          '绿电直供电价（成本价）由反求得到——即在满足目标资本金内部收益率下，用户可接受的最低直供价；'
          '余电上网按项目所在节点逐时现货价结算，且由于余电集中在高价时段上网，其电量加权结算均价明显高于节点简单均价。')
        _rel = '高于' if _p_node > _p_dir else '低于'
        P(f"以 {_midlbl} 为例：绿电直供成本价 {_p_dir:.4f} 元/kWh（直供电量约 {_v_dir/100:.2f} 亿 kWh）；"
          f"余电上网电量约 {_v_exp/100:.2f} 亿 kWh、上网收入约 {_exp_rev/1e4:.2f} 亿元，"
          f"电量加权上网结算均价 {_p_node:.4f} 元/kWh"
          + (f"（节点简单均价仅 {_node_simple} 元/kWh）" if _node_simple else "")
          + f"。将绿电直供与余电上网两部分按售电量加权，项目平均售电价约 {_avg_sell:.4f} 元/kWh，"
          + f"即为在资本金税后内部收益率 7% 标准下覆盖项目全部投资、运维及税费的度电平准化售价——该值由直供、上网两部分电价按电量直接加权即可得到，与项目定价标准一致，无需另行折算。"
          + "绿电直供成本价与平均售电价基本相当，表明项目收益主要来自向数据中心的绿电直供。")
        _p_s2g = (dc.get('储能放电上网均价(元/kWh)') if isinstance(dc, dict) else None)
        _p_r2g = (dc.get('风光直接上网均价(元/kWh)') if isinstance(dc, dict) else None)
        if _p_s2g:
            P(f"进一步拆分余电上网：风光直接上网均价约 {_p_r2g} 元/kWh，而储能专于高价时段放电上网，"
              f"其放电上网均价高达约 {_p_s2g} 元/kWh——储能通过将富余绿电搬移至现货高价时段套利，"
              f"是拉升上网结算均价、支撑项目收益的关键。各电量流与对应均价见下表，均可在配套 xlsx 的 8760 调度log 逐时核算。")
        # 表 6: 电量与电价结构 —— 每个价都标注 log 核算公式, 便于一眼对上
        _fl = dc.get('能量流(GWh)') if isinstance(dc, dict) else {}
        _fl = _fl or {}

        def _yk(g):
            return f"{float(g)/100:.2f}" if g is not None else '—'   # GWh → 亿kWh
        TCAP('表 6  全年电量与电价结构（各项均可由 8760 调度log 逐时核算）')
        table(['电量流', '电量(亿kWh)', '均价(元/kWh)', 'log 核算方式'], [
            ['绿电直供（供数据中心）', _yk(_v_dir), f'{_p_dir:.4f}', f'{_midlbl} 反求直供成本价'],
            ['余电上网（合计）', _yk(_v_exp), f'{_p_node:.4f}', 'Σ上网收入(元)/Σ电网卖电(kW)=Σ(电网卖电×售电价)/Σ电网卖电'],
            ['　├ 风光直接上网', _yk(_fl.get('风光→上网')), f'{_p_r2g}', 'Σ(流_风光→上网×售电价)/Σ流_风光→上网'],
            ['　└ 储能放电上网', _yk(_fl.get('储能→上网')), f'{_p_s2g}', 'Σ(流_储能→上网×售电价)/Σ流_储能→上网'],
            ['电网下网（网购补充）', _yk(_fl.get('电网→负荷')), f"{dc.get('网购下网均价(元/kWh)')}", 'Σ购电成本(元)/Σ电网买电(kW)（=文件负荷下网电价）'],
            ['负荷合计', _yk(dc.get('总负荷(GWh)') if isinstance(dc, dict) else None), '—', 'Σ负荷(kW)（=绿电直供+电网下网）'],
        ])
        P(f"注：余电上网合计均价 {_p_node:.4f} = (风光直接上网 {_p_r2g}×{_yk(_fl.get('风光→上网'))}亿 + "
          f"储能放电上网 {_p_s2g}×{_yk(_fl.get('储能→上网'))}亿) / 上网电量 {_yk(_v_exp)}亿；"
          f"两部分按电量加权的平均售电价 {_avg_sell:.4f} = (直供 {_p_dir:.4f}×{_yk(_v_dir)}亿 + 上网 {_p_node:.4f}×{_yk(_v_exp)}亿) / 总售电量 {_yk(_v_dir + _v_exp)}亿。")
        def _fpb(v):
            return f"{v}" if v is not None else "＞评价期未回本"
        P(f"财务评价指标（{_midlbl}）：资本金内部收益率 {_mid.get('资本金IRR%')}%、全投资内部收益率 {_mid.get('全投资IRR%')}%；"
          f"资本金静态/动态回收期 {_fpb(_mid.get('资本金静态回收期年'))} / {_fpb(_mid.get('资本金动态回收期年'))} 年，"
          f"全投资静态/动态回收期 {_fpb(_mid.get('全投资静态回收期年'))} / {_fpb(_mid.get('全投资动态回收期年'))} 年"
          f"（余电上网现货收益已按折算系数计入节点电价，即节点电价=实时出清价×折算系数−线损）。三档目标的各回收期见配套 xlsx『三档反求』。")
        P('用户与项目按一口价结算：绿电直供电价 = 绿电直供成本价 + 不予豁免的输配电价及政府性基金；'
          '绿电直供豁免系统运行费及线损，故其到户综合电价较网购电具有明显优势。不同目标内部收益率下的到户综合电价组成见下表。')
        TCAP('表 7  到户综合电价组成对比（元/kWh）')
        if comp:
            cols = list(comp[0].keys())
            table(cols, [[r.get(c, '') for c in cols] for r in comp])
        # 结论按【实际数值】判断措辞: 绿电到户价未必总低于网购(电价低的地区可能更高), 不能写死"明显低于"
        try:
            _gt_v = float(_gridtot)
            _dt_vals = [float(str(x).strip()) for x in str(_dtot).replace('／', '/').split('/') if str(x).strip()]
        except Exception:
            _gt_v, _dt_vals = None, []
        if _gt_v is not None and _dt_vals and max(_dt_vals) <= _gt_v:
            P(f"由上表，三档目标（{' / '.join(_lbls)}）下绿电直供到户综合电价为 {_dtot} 元/kWh，"
              f"均低于网购电到户综合电价 {_gridtot} 元/kWh。综上，本项目通过绿电直连供电模式实现新能源就近就地消纳，"
              '为数据中心提供绿色电力，到户综合电价低于网购电价，可有效降低用能成本、规避市场电价波动风险，'
              '同时显著减少二氧化碳排放，建议按上述配置与电价推进后续工作。')
        elif _gt_v is not None and _dt_vals and min(_dt_vals) > _gt_v:
            P(f"由上表，三档目标（{' / '.join(_lbls)}）下绿电直供到户综合电价为 {_dtot} 元/kWh，"
              f"均高于网购电到户综合电价 {_gridtot} 元/kWh。这是由于本项目所在地网购电价较低、余电上网结算价格有限，"
              '绿电直连在当前边界条件下不具备相对网购电的价格优势。若需推进，建议重点复核造价水平、上网电价预期、'
              '容量配比及可享受的政策支持，或适当放宽目标收益率要求后再行评估。')
        else:
            P(f"由上表，三档目标（{' / '.join(_lbls)}）下绿电直供到户综合电价为 {_dtot} 元/kWh，"
              f"网购电到户综合电价为 {_gridtot} 元/kWh，两者互有高低，具体以各档对应列为准；"
              '建议结合目标收益率要求与用户可接受的综合用能成本，择优确定结算电价档位。')

        # ── 表 8: 用户综合到户电价(含网购电) ──
        #   业主/招标常直接要求"综合到户电价 ≤ X 元/kWh", 需把绿电与网购按电量加权后给出。
        if blend:
            P('由于绿电直供仅覆盖部分用电量（受电源规模与 650 号文渗透率约束），用户实际承担的是'
              '【绿电直供 + 网购补充】按电量加权后的综合到户电价。该指标为多数项目考核口径'
              '（常要求综合到户电价不超过约定上限），测算如下。')
            TCAP('表 8  用户综合到户电价（含网购电）汇总')
            _bcols = list(blend[0].keys())
            table(_bcols, [[r.get(c, '') for c in _bcols] for r in blend])
            _star = next((r for r in blend if '综合到户电价' in str(r.get('项目'))), None)
            _diff = next((r for r in blend if '较全额网购增减' in str(r.get('项目'))), None)
            if _star:
                _bv = [f"{lab} {_star.get(lab)}" for lab in _lbls if _star.get(lab) is not None]
                _txt = (f"由上表，各档目标下用户综合到户电价（含网购电）分别为 {'、'.join(_bv)} 元/kWh，"
                        f"对照全额网购基准 {_star.get('全额网购(基准)')} 元/kWh")
                if _diff:
                    _dv = [_diff.get(lab) for lab in _lbls if isinstance(_diff.get(lab), (int, float))]
                    if _dv and max(_dv) < 0:
                        _txt += f"，综合到户电价下降 {abs(max(_dv)):.4f}~{abs(min(_dv)):.4f} 元/kWh。"
                    elif _dv and min(_dv) > 0:
                        _txt += f"，综合到户电价上升 {min(_dv):.4f}~{max(_dv):.4f} 元/kWh。"
                    else:
                        _txt += "。"
                else:
                    _txt += "。"
                P(_txt + '若用户对综合到户电价设有上限要求，可据此表逐档比对是否满足。')
            _cap = ep.get('容需量电费明细') or {}
            _capr = next((r for r in blend if '含容需量电费' in str(r.get('项目')) and '综合到户电价' in str(r.get('项目'))), None)
            _capk = next((r for r in blend if '折算度电成本' in str(r.get('项目'))), None)
            if _cap and _capr and _capk:
                _way = _cap.get('计费方式', '')
                if _way == '按需量':
                    _basis_txt = (f"按需量计费（需量电价 {_cap.get('需量电价(元/kW·月)')} 元/kW·月）："
                                  f"全额网购时按负荷峰值 {float(_cap.get('基线峰值需量(kW)') or 0):,.0f} kW 计，"
                                  f"年 {_cap.get('基本电费_全额网购(万元/年)')} 万元；"
                                  f"绿电直连后按申报需量 {float(_cap.get('直连后申报需量(kW)') or 0):,.0f} kW 计，"
                                  f"年 {_cap.get('基本电费_绿电直连后(万元/年)')} 万元")
                elif _way == '按容量':
                    _basis_txt = (f"按变压器容量计费，全额网购与绿电直连后均为年 {_cap.get('基本电费_绿电直连后(万元/年)')} 万元")
                else:
                    _basis_txt = None
                _cv = [f"{lab} {_capr.get(lab)}" for lab in _lbls if _capr.get(lab) is not None]
                _pk = next((_capk.get(lab) for lab in _lbls if _capk.get(lab) is not None), None)
                if _basis_txt is None:
                    _ptxt = '本项目按单一制结算，不收容需量电费（基本电费），含容需量电费的用户综合到户电价与不含时一致。'
                else:
                    _ptxt = (f"表中另列容需量电费（基本电费），与用电量无关，{_basis_txt}，折合度电成本 {_pk} 元/kWh。"
                             f"计入后用户综合到户电价（含容需量电费）分别为 {'、'.join(_cv)} 元/kWh，"
                             f"全额网购基准为 {_capr.get('全额网购(基准)')} 元/kWh。")
                _fx = float(_cap.get('1192固定容量费_实收(万元/年)') or 0.0)
                if _fx > 0:
                    _ptxt += (f"另按 1192 号文新两部制，绿电直连项目还需缴纳固定容量费约 {_fx:,.1f} 万元/年；"
                              '该项系输配电价按接入容量折算，表中电价已按电度计入输配电价，故未重复计入综合到户电价。')
                P(_ptxt)

        # ── 指定用户综合到户电价(绿电+网购) 反解附加测算 ──
        _blend_rows_t = [m for m in rows3 if m.get('是否综合价')]
        if _blend_rows_t:
            P('此外，按用户指定的【综合到户电价（绿电直供＋网购电加权）】反解绿电直供电价并评估经济性'
              '（不参与容量优选与三档反求）。反解式：绿电直供到户价 =（综合到户价×年用电量 − 网购电到户价×网购电量）÷ 绿电直供电量；'
              '项目实收成本价 = 绿电直供到户价 − 输配电价 − 政府性基金。')
            for _bm in _blend_rows_t:
                _bt = _bm.get('指定综合到户价(元/kWh)')
                if _bm.get('error'):
                    P(f"指定综合到户电价 {_bt} 元/kWh：不可达。{_bm.get('error')}")
                    continue
                P(f"指定综合到户电价 {_bt} 元/kWh（绿电直供占比 {_bm.get('绿电直供占比(%)')}%，"
                  f"网购电到户价 {_bm.get('对应网购电到户价(元/kWh)')} 元/kWh）："
                  f"反解绿电直供到户价 {_bm.get('反解绿电直供到户价(元/kWh)')} 元/kWh，"
                  f"对应绿电直供成本价 {_bm.get('直供电价(元/kWh)')} 元/kWh；"
                  f"资本金内部收益率 {_bm.get('资本金IRR%')}%、全投资内部收益率 {_bm.get('全投资IRR%')}%；"
                  f"资本金静态/动态回收期 {_fpb(_bm.get('资本金静态回收期年'))} / {_fpb(_bm.get('资本金动态回收期年'))} 年，"
                  f"全投资静态/动态回收期 {_fpb(_bm.get('全投资静态回收期年'))} / {_fpb(_bm.get('全投资动态回收期年'))} 年；"
                  f"该口径下资本金净现值 {_bm.get('资本金NPV万')} 万元、全投资净现值 {_bm.get('全投资NPV万')} 万元。"
                  f"（该综合价在本项目电量结构下的理论下限为 {_bm.get('综合价理论下限(元/kWh)')} 元/kWh，即绿电免费时的水平。）")

        # ── 指定绿电直供到户价 附加测算(不参与定容与三档反求, 单列呈现) ──
        _price_rows = [m for m in _price_rows if not m.get('是否综合价')]   # 综合价档已单独叙述
        for _pm in [m for m in _price_rows if m.get('是否定容价')]:        # 按价定容: 定容所用的价
            P(f"本项目容量按指定绿电直供到户价 {_pm.get('指定到户价(元/kWh)')} 元/kWh 优选（到户口径含输配电价与政府性基金、"
              f"豁免系统运行费与线损；项目实收成本价 = 到户价 − 输配 − 政府性基金 = {_pm.get('直供电价(元/kWh)')} 元/kWh）。"
              f"推荐配置下资本金内部收益率 {_pm.get('资本金IRR%')}%、全投资内部收益率 {_pm.get('全投资IRR%')}%；"
              f"资本金静态/动态回收期 {_fpb(_pm.get('资本金静态回收期年'))} / {_fpb(_pm.get('资本金动态回收期年'))} 年，"
              f"全投资静态/动态回收期 {_fpb(_pm.get('全投资静态回收期年'))} / {_fpb(_pm.get('全投资动态回收期年'))} 年；"
              f"资本金净现值 {_pm.get('资本金NPV万')} 万元、全投资净现值 {_pm.get('全投资NPV万')} 万元。"
              f"上文三档目标收益率对应的直供电价为同一配置下的参照。")
        _price_rows = [m for m in _price_rows if not m.get('是否定容价')]
        if _price_rows:
            P('此外，按指定绿电直供到户价另作单列测算（不参与容量优选与三档反求，仅评估给定价格下的经济性）。'
              '指定到户价为含输配电价与政府性基金、豁免系统运行费与线损的到户口径；项目实收成本价 = 到户价 − 输配 − 政府性基金。')
            for _pm in _price_rows:
                _ph = _pm.get('指定到户价(元/kWh)')
                P(f"指定绿电直供到户价 {_ph} 元/kWh：对应绿电直供成本价 {_pm.get('直供电价(元/kWh)')} 元/kWh，"
                  f"资本金内部收益率 {_pm.get('资本金IRR%')}%、全投资内部收益率 {_pm.get('全投资IRR%')}%；"
                  f"资本金静态/动态回收期 {_fpb(_pm.get('资本金静态回收期年'))} / {_fpb(_pm.get('资本金动态回收期年'))} 年，"
                  f"全投资静态/动态回收期 {_fpb(_pm.get('全投资静态回收期年'))} / {_fpb(_pm.get('全投资动态回收期年'))} 年；"
                  f"该口径下资本金净现值 {_pm.get('资本金NPV万')} 万元、全投资净现值 {_pm.get('全投资NPV万')} 万元。"
                  f"（到户综合电价组成见表 7 对应列。）")

        # ── 末章: 总造价敏感性分析 ──
        _sens = ep.get('敏感性分析') or []
        if _sens:
            H('六、总造价敏感性分析')
            try:
                _stp_w = abs(float(_sens[1]['总投资(万元)']) - float(_sens[0]['总投资(万元)'])) if len(_sens) > 1 else 2000.0
            except Exception:
                _stp_w = 2000.0
            _nlv = max((len(_sens) - 1) // 2, 1)
            _nlv_cn = '一二三四五六七八九十'[_nlv - 1] if _nlv <= 10 else str(_nlv)
            P(f'工程量与调度方案不变，仅将静态总投资在基准值上下各浮动{_nlv_cn}档（步长 {_stp_w:,.0f} 万元），'
              '逐档重新反求满足同一目标收益率的绿电直供电价，考察造价变动对三个价格的传导：'
              '绿电直供成本价 →（加输配电价与政府性基金）绿电直供到户价 →（与网购电按电量加权）'
              '用户综合到户电价。')
            TCAP('表 9  总造价敏感性分析（元/kWh）')
            _sc = list(_sens[0].keys())
            table(_sc, [[str(r.get(c, '')) for c in _sc] for r in _sens])
            try:
                _b = next(r for r in _sens if r.get('相对基准(万元)') == '基准')
                _lo, _hi = _sens[0], _sens[-1]
                _sp_cost = abs(float(_hi['绿电直供成本价(元/kWh)']) - float(_lo['绿电直供成本价(元/kWh)']))
                _sp_blend = abs(float(_hi['用户综合到户电价(元/kWh)']) - float(_lo['用户综合到户电价(元/kWh)']))
                _d_inv = abs(float(_hi['总投资(万元)']) - float(_lo['总投资(万元)']))
                P(f"由上表，静态总投资每变动 {_stp_w:,.0f} 万元，绿电直供成本价约变动 "
                  f"{_sp_cost / max(_d_inv / _stp_w, 1):.4f} 元/kWh、"
                  f"用户综合到户电价约变动 {_sp_blend / max(_d_inv / _stp_w, 1):.4f} 元/kWh；"
                  f"基准总投资 {_b['总投资(万元)']:,.0f} 万元对应绿电直供到户价 "
                  f"{_b['绿电直供到户价(元/kWh)']} 元/kWh、用户综合到户电价 "
                  f"{_b['用户综合到户电价(元/kWh)']} 元/kWh。"
                  f"若用户对综合到户电价设有上限，可据此表反推可接受的造价区间。")
            except Exception:
                pass

        # ── 末章: 弃电率约束对经济性的影响 ──
        _crows = [r for r in (_ccmp.get('行') or [])]
        if _crows:
            _sec = '七' if _sens else '六'
            _tno = 10 if _sens else 9
            H(f'{_sec}、弃电率约束对经济性的影响')
            _capbc = bc.get('弃电率上限')
            P(('本方案' + (f'按{_capbc}进行定容' if _capbc else '未设弃电率上限') + '。为评估弃电率管控的经济代价，'
               '在同一套负荷、出力、电价与经评边界下，保持风光装机不变，以主方案为基准，'
               '测算将综合弃电率压到各档上限所需的最小储能容量，并按同一目标收益率反求平准化电价。'))
            TCAP(f'表 {_tno}  不同弃电率上限下的配置与经济性对比')
            _hd = ['方案', '综合弃电率', '风电/光伏(MW)', '储能(MWh)', '总投资(万元)',
                   '等效电价(元/kWh)', '较主方案', 'LCOE(元/kWh)', '较主方案']
            _tr = []
            for r in _crows:
                if r.get('自投后等效电价(元/kWh)') is None:
                    _tr.append([r.get('方案'), '—', '—', '—', '—', r.get('结果', '无可行解'), '—', '—', '—']); continue
                _tr.append([r.get('方案'), f"{r.get('综合弃电率%')}%", f"{r.get('风电(MW)')}/{r.get('光伏(MW)')}",
                            r.get('储能(MWh)'), f"{float(r.get('总投资(万元)') or 0):,.0f}",
                            r.get('自投后等效电价(元/kWh)'),
                            ('基准' if r.get('弃电率上限%') is None else f"{float(r.get('等效电价较主方案(元/kWh)') or 0):+.4f}"),
                            r.get('LCOE(元/kWh)'),
                            ('基准' if r.get('弃电率上限%') is None else f"{float(r.get('LCOE较主方案(元/kWh)') or 0):+.4f}")])
            table(_hd, _tr)
            _lb = next((r.get('LCOE口径') for r in _crows if r.get('LCOE口径')), '')
            P(f'注：等效电价为业主自投后的度电综合用电成本；LCOE 为按{_lb}反求的平准化售价。' + str(_ccmp.get('口径', '')).split(',')[0] + '。')
            if _ccmp.get('结论'):
                _para(_ccmp['结论'], cn='仿宋', sz=14, bold=True, indent=True)
            if _cbind and _lc_up:
              P('由此可见，在风光装机既定时，弃电率并非越低越好：消纳出力高峰时段最后一部分电量需要成倍增加储能，'
                '新增投资使平准化度电成本持续上升。建议在满足电网与政策管控要求的前提下，统筹度电成本与用户综合用电成本'
                '确定合理弃电率，不宜将弃电率作为越低越好的单一指标。')

        doc.save(str(docx_path))
        callback(f"  → 已写公文报告 {docx_path}")
    except Exception as _e:
        callback(f"  (写 docx 报告警告: {_e})")


def _write_report(md_path, out, callback):
    """生成公文式测算报告(markdown): 项目信息留 xxxx 占位, 测算结果如实填。取「下端」为代表配置。"""
    try:
        bc = out.get('边界条件') or {}
        eps = out.get('端点') or {}
        rng = out.get('定容区间') or {}
        nm0 = next(iter(eps)); ep = eps[nm0]
        cp = ep.get('容量') or {}; dc = ep.get('定容侧指标') or {}
        rows3 = ep.get('三档反求') or {}
        _rv = [m for m in rows3.values() if 'error' not in m]
        _irr_rows = [m for m in _rv if not m.get('是否指定价')]      # IRR 反求档
        _price_rows = [m for m in _rv if m.get('是否指定价')]        # 指定到户价附加档
        comp = ep.get('到户电价组成') or []
        wmw, pmw, bmwh = cp.get('wind', 0)/1e3, cp.get('pv', 0)/1e3, cp.get('batt', 0)/1e3
        _dcac = float(bc.get('容配比DC/AC', 1.2) or 1.2)   # 光伏交流→直流 容配比
        invest = ep.get('总投资(万元)', 0)
        # 三档表行(仅 IRR 反求档; 指定到户价单列另述)
        def _fmt_tier(key):
            return ' / '.join(f"{m.get(key)}" for m in _irr_rows)
        L = []
        L.append('# xxxx县xxxx数据绿电直连项目电量平衡与经济效益测算\n')
        L.append('> 说明：**xxxx** 为项目信息占位，请按实际填写；其余数据由模型测算如实生成。\n')
        L.append('为落实绿电直连相关政策、提高数据中心绿色电力消费比例，xxxx（项目单位）联合 xxxx，'
                 '就 xxxx县 xxxx 数据中心绿电直连项目开展电量平衡与经济效益测算。项目拟接入 xxxx kV，'
                 '数据中心负荷约 xxxx MW。\n')
        L.append('## 一、测算依据\n')
        L.append('本项目测算采用融和元储海内经·投顾模型。模型以政策知识库、现货电价数据库及私有项目库为基础，'
                 '获取项目所在节点全年逐时现货出清价格，对齐新能源出力及弃电数据，结合数据中心 24 小时不间断、'
                 '负荷曲线平坦的用电特性，以用户用电综合成本最低为优化目标，构建混合整数线性规划（MILP）模型，'
                 '对全年 8760 小时风、光、储与负荷的电力电量平衡及储能充放电行为进行全过程模拟，'
                 '进而求解得到经济最优的储能配置方案及绿电直供电价。\n')
        L.append('## 二、主要测算参数与边界条件\n')
        L.append('| 类别 | 参数 | 取值 |')
        L.append('|---|---|---|')
        cst = bc.get('造价') or {}
        L.append(f"| 总投 | 风/光/储单位造价 | {cst.get('风元每kW','xxxx')} 元/kW / {cst.get('光元每kW','xxxx')} 元/kW / {cst.get('储元每kWh','xxxx')} 元/kWh |")
        L.append(f"| 现金流 | 折现率 / 评价年限 | {bc.get('折现率','xxxx')} / {bc.get('评价年限(年)','xxxx')} 年 |")
        L.append(f"| 现金流 | 所得税率 / 融资 | {bc.get('所得税率','xxxx')} / {bc.get('贷款','xxxx')} |")
        L.append(f"| 结算 | 结算制式 | {bc.get('结算制式','xxxx')} |")
        L.append(f"| 结算 | 平均负荷率(容量电费固定部分) | {bc.get('平均负荷率', 0.5)*100:.2f}% |")
        L.append(f"| 政策 | 650号文三红线 | {bc.get('650约束','xxxx')} |")
        L.append(f"| 定容 | 判据 | {bc.get('定容判据','xxxx')} |\n")
        L.append('## 三、装机配置及投资估算\n')
        if rng and rng.get('按价定容MWh') is not None:
            L.append(f"按指定绿电直供到户价 {rng.get('指定到户价(元/kWh)')} 元/kWh，在储能 {rng.get('扫描范围MWh')} MWh 内逐点测算，"
                     f"取 {rng.get('评价指标')} 最高，推荐储能容量 **{rng.get('按价定容MWh')} MWh**；下列以该配置为代表。\n")
        elif rng and rng.get('膝盖MWh') is not None:
            L.append(f"经全年生产模拟与经济测算，以储能边际降本曲线最陡拐点（膝盖）定容，"
                     f"推荐储能容量 **{rng.get('膝盖MWh')} MWh**；下列以该配置为代表。\n")
        elif rng:
            L.append(f"经全年生产模拟与经济测算，推荐储能容量区间 **{rng.get('下端MWh')}~{rng.get('上端MWh')} MWh**；"
                     f"下列以下端 **{bmwh:.1f} MWh** 为代表配置。\n")
        L.append('| 项目 | 建设规模 | 投资(万元) |')
        L.append('|---|---|---|')
        L.append(f"| 风电 | {wmw:.0f} MW | — |")
        L.append(f"| 光伏 | {pmw:.1f} MW(交流) / {pmw*_dcac:.1f} MWp(直流) | — |")
        L.append(f"| 储能 | {bmwh:.1f} MWh | — |")
        L.append(f"| **合计静态总投资** | — | **{invest:,.0f}** |\n")
        L.append('## 四、发电消纳与电力平衡分析\n')
        L.append(f"- 真实自发供负荷：**{dc.get('真实自发供负荷(GWh)')} GWh**（占负荷 {dc.get('真实自发供负荷占负荷%')}%）\n"
                 f"- 新能源消纳率：**{dc.get('消纳率%')}%**；弃光率 {dc.get('弃光率%')}%\n"
                 f"- 自投后综合电价：基线 {(dc.get('等效电价') or {}).get('基线')} → 自投后 {(dc.get('等效电价') or {}).get('自投后')} 元/kWh\n")
        L.append('（逐月电量平衡、日内24h平均出力堆积图见配套 xlsx。）\n')
        L.append('## 五、经济效益与绿电直供电价\n')
        _lbl = ' / '.join(m.get('label','') for m in _irr_rows)
        L.append(f"卡口径三档（{_lbl}）：")
        L.append(f"- 绿电直供电价：**{_fmt_tier('直供电价(元/kWh)')} 元/kWh**")
        L.append(f"- 资本金IRR：{_fmt_tier('资本金IRR%')} %；全投资IRR：{_fmt_tier('全投资IRR%')} %")
        L.append(f"- 静态回收期：{_fmt_tier('静态回收期年')} 年\n")
        # 指定绿电直供到户价 附加档(不参与定容与三档反求)
        for _pm in _price_rows:
            _note = '（定容所用价格）' if _pm.get('是否定容价') else '（附加测算，不影响定容与三档反求）'
            _pbt = lambda v: '＞评价期未回本' if v is None else v
            L.append(f"**指定绿电直供到户价 {_pm.get('指定到户价(元/kWh)')} 元/kWh{_note}**："
                     f"对应成本价 **{_pm.get('直供电价(元/kWh)')} 元/kWh**；"
                     f"资本金IRR {_pm.get('资本金IRR%')}%、全投资IRR {_pm.get('全投资IRR%')}%；"
                     f"资本金静态/动态回收期 {_pbt(_pm.get('资本金静态回收期年'))} / {_pbt(_pm.get('资本金动态回收期年'))} 年；"
                     f"资本金NPV {_pm.get('资本金NPV万')} 万元。\n")
        L.append('## 六、到户综合电价对比（元/kWh）\n')
        if comp:
            cols = list(comp[0].keys())
            L.append('| ' + ' | '.join(cols) + ' |')
            L.append('|' + '|'.join(['---'] * len(cols)) + '|')
            for r in comp:
                L.append('| ' + ' | '.join(str(r.get(c, '')) for c in cols) + ' |')
        L.append('\n> 绿电直供口径下，系统运行费与线损/上网折价按 1192 号文豁免。')
        _bl_md = ep.get('用户综合到户电价') or []
        if _bl_md:
            L.append('\n## 六之二、用户综合到户电价（含网购电）\n')
            L.append('> 绿电直供仅覆盖部分用电量，用户实际承担的是【绿电直供 + 网购补充】按电量加权后的综合到户电价，'
                     '多数项目按此口径考核上限。\n')
            _bc = list(_bl_md[0].keys())
            L.append('| ' + ' | '.join(_bc) + ' |')
            L.append('|' + '|'.join(['---'] * len(_bc)) + '|')
            for r in _bl_md:
                L.append('| ' + ' | '.join(str(r.get(c, '')) for c in _bc) + ' |')
            _cap_md = ep.get('容需量电费明细') or {}
            if _cap_md:
                if str(_cap_md.get('计费方式', '')).startswith('单一制'):
                    L.append('\n> 本项目按单一制结算，不收容需量电费（基本电费），含容需量电费的用户综合到户电价与不含时一致。')
                else:
                    _fx_md = float(_cap_md.get('1192固定容量费_实收(万元/年)') or 0.0)
                    L.append(f"\n> 容需量电费（基本电费）{_cap_md.get('计费方式')}计费：全额网购 {_cap_md.get('基本电费_全额网购(万元/年)')} 万元/年，"
                             f"绿电直连后 {_cap_md.get('基本电费_绿电直连后(万元/年)')} 万元/年，与用电量无关，"
                             "已按年用电量折算计入「用户综合到户电价（含容需量电费）」。"
                             + (f"另按 1192 号文新两部制需缴纳固定容量费约 {_fx_md:,.1f} 万元/年，系输配电价按接入容量折算，"
                                "表中电价已按电度计入输配电价，未重复计入。" if _fx_md > 0 else ''))
        _ccmp = out.get('弃电率对比') or {}
        if _ccmp.get('行'):
            L.append('\n## 弃电率约束对经济性的影响\n')
            if bc.get('弃电率上限'):
                L.append(f"本方案按 {bc['弃电率上限']} 定容。")
            L.append(f"> {_ccmp.get('口径', '')}\n")
            _mc = ['方案', '约束是否起作用', '综合弃电率%', '风电(MW)', '光伏(MW)', '储能(MWh)', '总投资(万元)',
                   '自投后等效电价(元/kWh)', '等效电价较主方案(元/kWh)', 'LCOE(元/kWh)', 'LCOE较主方案(元/kWh)',
                   '年用电总成本较主方案(万元)']
            L.append('| ' + ' | '.join(_mc) + ' |')
            L.append('|' + '|'.join(['---'] * len(_mc)) + '|')
            for r in _ccmp['行']:
                if r.get('自投后等效电价(元/kWh)') is None:
                    L.append(f"| {r.get('方案')} | {r.get('结果', '无可行解')} |" + ' |' * (len(_mc) - 2)); continue
                L.append('| ' + ' | '.join('' if r.get(c) is None else str(r.get(c)) for c in _mc) + ' |')
            if _ccmp.get('结论'):
                _mb = any(str(r.get('约束是否起作用', '')) == '是' and float(r.get('LCOE较主方案(元/kWh)') or 0) > 0
                          for r in _ccmp['行'])
                L.append(f"\n**{_ccmp['结论']}" + ('风光装机不变时，压低弃电率只能靠多配储能，度电成本（LCOE）随之上升；'
                                                   '主方案弃电率虽较高，但度电成本更低。' if _mb else '') + "**")
        Path(md_path).write_text('\n'.join(L), encoding='utf-8')
        callback(f"  → 已写测算报告 {md_path}")
    except Exception as _e:
        callback(f"  (写报告警告: {_e})")


def _daily24_profile(endpoints):
    """从第一个端点的 8760 逐时 log 聚合出日内 24h 平均出力(MW): 风电/光伏/储能放电/负荷下网。"""
    try:
        import pandas as pd
        ep0 = next(iter(endpoints.values()))
        hl = ((ep0.get('_res_fwd') or {}).get('logs') or {}).get('hourly')
        if hl is None:
            return None
        cols = {'风电出力(kW)': '风电出力(MW)', '光伏出力(kW)': '光伏出力(MW)',
                '储能放电(kW)': '储能放电(MW)', '储能充电(kW)': '储能充电(MW)', '电网买电(kW)': '负荷下网(MW)'}
        have = [c for c in cols if c in hl.columns]
        if not have:
            return None
        h = hl[have].copy()
        h['时刻'] = h.index.hour
        prof = h.groupby('时刻')[have].mean() / 1e3
        prof.columns = [cols[c] for c in have]
        if '储能充电(MW)' in prof.columns:
            prof['储能充电(MW)'] = -prof['储能充电(MW)']   # 充电为负(耗电), 堆积图显示在零轴下方
        prof.index.name = '时刻'
        return prof.round(3)
    except Exception:
        return None


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
