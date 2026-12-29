# -*- coding: utf-8 -*-
"""绿电直连 · 后税经评 (2026-06)

为什么不直接用主项目 finance_py:
  finance_py 是储能专用 (运维按 Wh 单价 + K26 元/Wh + cycles), 对"光伏+风+储"的绿电
  项目硬套会算错 (现有桥接用 synth_k26 是 hack). 这里按绿电口径重写后税现金流, 但
  复用同款财务机理: 所得税 / 直线折旧 / 贷款本息 / 残值 / 中途换电池 / 建设期.

口径:
  毛运营收益 gross_rev = LP 运营收益 (绿电直供 + 上网 − 1192容量费 − 系统运行费), 已是"营业收入−这些政策费"
  运维 om   = 总投资 × om_rate (× 逐年增长)
  折旧      = (总投资 × (1−残值率)) / 折旧年限, 直线
  应纳税所得 = 毛收益 − 运维 − 折旧 [− 利息(资本金口径)]
  所得税    = max(0, 应纳税所得) × 税率
  全投资 CF = 毛收益 − 运维 − 所得税            (CF0 = −总投资)
  资本金 CF = 毛收益 − 运维 − 所得税 − 利息 − 本金   (CF0 = −资本金)
  末年 + 残值; 换电池年 − 电池投资
返回 全投资/资本金 的 IRR / NPV / 静态回收期(动态, 折现累计转正).
"""
from __future__ import annotations
from typing import Optional

try:
    import numpy_financial as npf
except ImportError:
    npf = None


def after_tax_levelized_cost(capex_wan: float, *,
                             income_tax: float = 0.25,
                             discount: float = 0.06,
                             years: int = 20,
                             om_rate: float = 0.02,
                             deprec_years: int = 15,
                             residual_rate: float = 0.05) -> float:
    """新建电源的【后税等额年化成本】(万元/年). 用于业主自投"自投后等效电价"的电源成本项.

    口径 (全投资, 不含贷款):
      后税净投资现值 = capex − PV(逐年折旧抵税) − PV(末年残值)
        折旧抵税_y = (capex × (1−残值率) / 折旧年限) × 税率,  y = 1..折旧年限
        残值       = capex × 残值率,                          末年回收
      资本年化 = 后税净投资现值 × CRF(discount, years)
      运维年化 = capex × om_rate × (1 − 税率)     (运维是可抵扣费用)
      → 返回 资本年化 + 运维年化
    """
    if capex_wan <= 0:
        return 0.0
    dr = discount
    crf = (dr / (1 - (1 + dr) ** (-years))) if (dr > 0 and years > 0) else 1.0 / max(years, 1)
    dep_annual = capex_wan * (1 - residual_rate) / max(deprec_years, 1)
    pv_shield = sum((dep_annual * income_tax) / ((1 + dr) ** y)
                    for y in range(1, int(deprec_years) + 1))
    pv_residual = (capex_wan * residual_rate) / ((1 + dr) ** years)
    net_invest_pv = capex_wan - pv_shield - pv_residual
    annual_capital = net_invest_pv * crf
    annual_om = capex_wan * om_rate * (1 - income_tax)
    return annual_capital + annual_om


def breakeven_unit_price(capex_wan: float, annual_gen_kwh: float, *,
                         income_tax: float = 0.25,
                         discount: float = 0.06,
                         years: int = 20,
                         om_rate: float = 0.02,
                         deprec_years: int = 15,
                         residual_rate: float = 0.05,
                         fixed_annual_wan: float = 0.0) -> Optional[float]:
    """度电平准化电价 LCOE = 全投资后税 IRR 恰好 = discount 时的盈亏平衡度电价 (元/kWh).

    经评口径, 含风光储【全部投资】+ 运维 + 固定年成本(征地等) + 所得税/折旧抵税/残值,
    全投资(不含贷款). 比 IRR 不误导: 不受杠杆/卖价影响. 在此价上每度等额计价 → 全投资后税 NPV=0.

    推导 (应税企业, 盈亏平衡的税前年收入 R 使后税 NPV=0):
      后税年现金流 = (R − om − fixed − 折旧)(1−税) + 折旧
      令 Σ CF/(1+r)^t + PV(残值) − capex = 0  解 R:
        R = 净投资现值 × CRF/(1−税) + om + fixed
        净投资现值 = capex − PV(逐年折旧抵税) − PV(末年残值)
      → LCOE = R(元/年) / 年发电量(kWh)
    注: 投资那部分 ÷(1−税) 是把"要交税的收入"还原成税前口径, 才与到户网购(税前价)可比;
        om/fixed 是可抵扣费用, 直接 +(不还原).
    """
    if capex_wan <= 0 or annual_gen_kwh <= 0 or income_tax >= 1:
        return None
    dr = discount
    crf = (dr / (1 - (1 + dr) ** (-years))) if (dr > 0 and years > 0) else 1.0 / max(years, 1)
    dep_annual = capex_wan * (1 - residual_rate) / max(deprec_years, 1)
    pv_shield = sum((dep_annual * income_tax) / ((1 + dr) ** y)
                    for y in range(1, int(deprec_years) + 1))
    pv_residual = (capex_wan * residual_rate) / ((1 + dr) ** years)
    net_invest_pv = capex_wan - pv_shield - pv_residual
    r_wan = net_invest_pv * crf / (1 - income_tax) + capex_wan * om_rate + float(fixed_annual_wan)
    return r_wan * 1e4 / annual_gen_kwh   # 元/kWh


def _dynamic_payback(cfs: list, discount: float) -> Optional[float]:
    """动态回收期 (折现累计现金流首次转正的年, 线性插值). 不回本返 None."""
    cum = 0.0
    prev = 0.0
    for y, cf in enumerate(cfs):
        disc = cf / ((1 + discount) ** y)
        prev = cum
        cum += disc
        if cum >= 0 and y > 0:
            # 在 [y-1, y] 之间插值
            need = -prev
            return (y - 1) + (need / disc if disc > 0 else 0)
    return None


def repl_dep_schedule(repl_wan: float, repl_year: int, repl_deprec_years: int,
                      residual_rate: float, years: int) -> list:
    """换电池【资本化】后的逐年折旧额(万元). 返回 list, 下标 1..years 为各年折旧(0 位占位).

    对齐 finance_py 口径: 换电支出 repl_wan(含税) 不再当年一次性税后流出, 而是资本化,
    自 repl_year 起直线折旧 repl_deprec_years 年, 折旧基数 = repl_wan × (1−残值率), 产生折旧税盾.
    末年残值口径: 新电池按同一成本基数替换被拆旧电池(等 frac 等单价), 两者残值净额相抵,
      故末年总残值仍 = 总投资 × 残值率, 不重复叠加(见模块 docstring)。
    repl_deprec_years<=0 时按"换电年至评价期末"自动取剩余年限。
    """
    sched = [0.0] * (years + 1)
    if not (repl_wan > 0 and repl_year and repl_year >= 1):
        return sched
    n = int(repl_deprec_years) if (repl_deprec_years and repl_deprec_years > 0) \
        else max(1, years - int(repl_year) + 1)
    d = repl_wan * (1 - residual_rate) / n
    for y in range(int(repl_year), min(years, int(repl_year) + n - 1) + 1):
        sched[y] += d
    return sched


def _tax_y(income_tax, y):
    """税收优惠（2026-11-18 投顾流）：income_tax 为逐年列表时取第 y 个运营年，超出取末项；数字照旧。"""
    if isinstance(income_tax, (list, tuple)):
        return float(income_tax[min(y, len(income_tax)) - 1]) if income_tax else 0.25
    return income_tax


def evaluate(capex_wan: float,
             gross_rev_wan: float,
             batt_capex_wan: float = 0.0,
             *,
             income_tax: float = 0.25,
             discount: float = 0.06,
             years: int = 20,
             om_rate: float = 0.02,
             om_growth: float = 0.0,
             rev_growth: float = 0.0,
             loan_ratio: float = 0.0,
             loan_rate: float = 0.05,
             loan_years: int = 10,
             deprec_years: int = 15,
             residual_rate: float = 0.05,
             batt_replace_year: int = 0,
             batt_replace_deprec_years: int = 0,
             fixed_annual_wan: float = 0.0) -> dict:
    """绿电直连后税经评. 金额单位万元. 返回 全投资/资本金 IRR(%)/NPV(万)/PB(年).

    换电池对齐储能口径: 资本化 + 折旧抵税(见 repl_dep_schedule); batt_replace_deprec_years
    给新电池折旧年限(0=自动取剩余年限)。"""
    if npf is None or capex_wan <= 0:
        return {'error': 'numpy_financial 缺失或 capex<=0'}

    equity = capex_wan * (1 - loan_ratio)
    loan   = capex_wan * loan_ratio
    deprec_annual = capex_wan * (1 - residual_rate) / max(deprec_years, 1)
    _repl_amt = batt_capex_wan if batt_replace_year else 0.0
    repl_dep = repl_dep_schedule(_repl_amt, batt_replace_year, batt_replace_deprec_years,
                                 residual_rate, years)

    # 等额本金还款
    principal = [loan / loan_years if (loan_years > 0 and y <= loan_years) else 0.0
                 for y in range(1, years + 1)]
    bal = loan
    interest = []
    for y in range(1, years + 1):
        interest.append(bal * loan_rate if (loan_years > 0 and y <= loan_years) else 0.0)
        bal -= principal[y - 1]

    cf_quan = [-capex_wan]            # 全投资: 期初投全部
    cf_zibj = [-equity]              # 资本金: 期初只投自有
    for y in range(1, years + 1):
        rev = gross_rev_wan * ((1 + rev_growth) ** (y - 1))
        om  = (capex_wan * om_rate) * ((1 + om_growth) ** (y - 1)) + fixed_annual_wan
        dep = (deprec_annual if y <= deprec_years else 0.0) + repl_dep[y]   # +换电折旧税盾
        ir  = interest[y - 1]
        repl = batt_capex_wan if (batt_replace_year and y == batt_replace_year) else 0.0

        tax_quan = max(0.0, rev - om - dep) * _tax_y(income_tax, y)
        tax_zibj = max(0.0, rev - om - dep - ir) * _tax_y(income_tax, y)
        cf_quan.append(rev - om - tax_quan - repl)
        cf_zibj.append(rev - om - tax_zibj - ir - principal[y - 1] - repl)

    # 末年回收残值
    cf_quan[-1] += capex_wan * residual_rate
    cf_zibj[-1] += capex_wan * residual_rate

    def _irr(cfs):
        try:
            v = npf.irr(cfs)
            return float(v * 100) if v == v and abs(v) != float('inf') else None
        except Exception:
            return None

    def _pb(cfs, dr):
        v = _dynamic_payback(cfs, dr)
        return round(v, 2) if v is not None else None

    return {
        '全投资IRR%':  _irr(cf_quan),
        '全投资NPV万':  round(float(npf.npv(discount, cf_quan)), 1),
        '全投资PB年':   _pb(cf_quan, discount),    # 动态(折现 discount)
        '全投资静态PB年': _pb(cf_quan, 0.0),         # 静态(不折现)
        '资本金IRR%':  _irr(cf_zibj),
        '资本金NPV万':  round(float(npf.npv(discount, cf_zibj)), 1),
        '资本金PB年':   _pb(cf_zibj, discount),
        '资本金静态PB年': _pb(cf_zibj, 0.0),
    }


def cashflow_table(capex_wan: float, gross_rev_wan: float, batt_capex_wan: float = 0.0, *,
                   income_tax: float = 0.25, discount: float = 0.06, years: int = 20,
                   om_rate: float = 0.02, om_growth: float = 0.0, rev_growth: float = 0.0,
                   loan_ratio: float = 0.0, loan_rate: float = 0.05, loan_years: int = 10,
                   deprec_years: int = 15, residual_rate: float = 0.05,
                   batt_replace_year: int = 0, batt_replace_deprec_years: int = 0,
                   fixed_annual_wan: float = 0.0) -> list:
    """逐年现金流拆分 (万元). 返回 list[dict], 每行一个年份(0=期初投资).

    列: 年份/毛降本/运维/折旧/利息/还本/换电池/残值/应纳税所得/所得税/全投资税后CF/
        资本金税后CF/全投资累计折现/资本金累计折现. 折旧列含换电池资本化折旧(见 repl_dep_schedule).
    """
    if capex_wan <= 0:
        return []
    equity = capex_wan * (1 - loan_ratio)
    loan   = capex_wan * loan_ratio
    deprec_annual = capex_wan * (1 - residual_rate) / max(deprec_years, 1)
    _repl_amt = batt_capex_wan if batt_replace_year else 0.0
    repl_dep = repl_dep_schedule(_repl_amt, batt_replace_year, batt_replace_deprec_years,
                                 residual_rate, years)
    principal = [loan / loan_years if (loan_years > 0 and y <= loan_years) else 0.0
                 for y in range(1, years + 1)]
    bal = loan; interest = []
    for y in range(1, years + 1):
        interest.append(bal * loan_rate if (loan_years > 0 and y <= loan_years) else 0.0)
        bal -= principal[y - 1]

    rows = [{'年份': 0, '毛降本': 0.0, '运维': 0.0, '折旧': 0.0, '利息': 0.0, '还本': 0.0,
             '换电池': 0.0, '残值': 0.0, '应纳税所得': 0.0, '所得税': 0.0,
             '全投资税后CF': round(-capex_wan, 1), '资本金税后CF': round(-equity, 1),
             '全投资累计折现': round(-capex_wan, 1), '资本金累计折现': round(-equity, 1)}]
    cum_q = -capex_wan; cum_z = -equity
    for y in range(1, years + 1):
        rev = gross_rev_wan * ((1 + rev_growth) ** (y - 1))
        om  = (capex_wan * om_rate) * ((1 + om_growth) ** (y - 1)) + fixed_annual_wan
        dep = (deprec_annual if y <= deprec_years else 0.0) + repl_dep[y]   # +换电折旧税盾
        ir  = interest[y - 1]; pr = principal[y - 1]
        repl = batt_capex_wan if (batt_replace_year and y == batt_replace_year) else 0.0
        res  = capex_wan * residual_rate if y == years else 0.0
        taxable_q = max(0.0, rev - om - dep)
        taxable_z = max(0.0, rev - om - dep - ir)
        tax_q = taxable_q * _tax_y(income_tax, y)
        cf_q = rev - om - tax_q - repl + res
        cf_z = rev - om - taxable_z * _tax_y(income_tax, y) - ir - pr - repl + res
        cum_q += cf_q / ((1 + discount) ** y)
        cum_z += cf_z / ((1 + discount) ** y)
        rows.append({'年份': y, '毛降本': round(rev, 1), '运维': round(om, 1), '折旧': round(dep, 1),
                     '利息': round(ir, 1), '还本': round(pr, 1), '换电池': round(repl, 1),
                     '残值': round(res, 1), '应纳税所得': round(taxable_q, 1), '所得税': round(tax_q, 1),
                     '全投资税后CF': round(cf_q, 1), '资本金税后CF': round(cf_z, 1),
                     '全投资累计折现': round(cum_q, 1), '资本金累计折现': round(cum_z, 1)})
    return rows
