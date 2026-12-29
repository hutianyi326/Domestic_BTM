# -*- coding: utf-8 -*-
"""
finance_pv.py — 光伏电站经评 (可研口径) + 光储一体投资 (2026-10-29)

对照: 樊氏科技尧都区 100MW 光伏电站 可研 (中交城市能源院, 2026-03) 第 15 章与附表 6~10
     (借款还本付息 / 总成本费用 / 项目投资现金流量 / 资本金现金流量 / 利润与利润分配)。
     tests/test_finance_pv.py 用可研自己的输入逐年对账 (附表数字保留 2 位小数, 对到 ±0.01 万元)。

可研口径 (集团经济评价软件):
  - 计算期 26 年: 第 1 年建设期 (半年工期也占一整列), 第 2~26 年运营 25 年
  - 收入按不含税计, 建设期进项税(固定资产增值税抵扣)逐年抵销项, 抵扣部分当作现金流入
  - 销售税金附加 = 实缴增值税 × (城建 5% + 教育 5%)
  - 所得税三免三减半; 项目投资口径 调整所得税 = 息税前利润 × 税率; 资本金口径 = 利润总额 × 税率
  - 资本金 20% (动态投资口径), 长期借款 80% 年利率 3.5%, 投产后 15 年等额还本, 利息按年初余额
  - 流动资金 30 元/kW(直流), 30% 资本金 / 70% 借款(3.1%), 期末回收并还本
  - 固定资产 = 动态投资 − 建设期进项税; 折旧 20 年残值 5%; 期末回收残值
  - 修理费 = (静态投资 − 进项税) × 0.1% / 0.3% / 1%(运营 1~4 / 5~8 / 9~25 年, 即可研计算期第 2~5 / 6~9 / 10~26 年);
    保险 0.05% × 固定资产
  - 材料费、其他费用各 10 元/kW(直流); 人工 4 人 × 8 万 × (1+50% 福利); 土地租金第 4 个运营年起计

光储一体: 在同一张现金流里叠加储能 (造价/换电/运维/衰减/折旧按 V3.4.2, 见 finance_v342),
  融资、税收优惠、计算期按项目整体。储能运营 20 年后退役, 第 21~25 年只剩光伏。
金额单位万元; 数组下标 0 = 建设期 (可研第 1 年), 1..25 = 运营期 (可研第 2~26 年)。
"""
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import numpy_financial as npf

N_OP = 25
T = N_OP + 1


@dataclass
class PVInputs:
    cap_dc_kw: float                      # 直流侧 kWp (运维/流动资金按它)
    gen_mwh: list                         # 运营期逐年上网电量 MWh (25 个)
    static_invest_wan: float              # 静态投资(含送出)
    price_incl_vat: float = 0.332         # revenue_wan 未给时用: 收入 = 电量 × 含税电价 / 1.13
    revenue_wan: Optional[list] = None    # 逐年含税售电收入 (万元); 给了就不用 price
    construction_interest_wan: Optional[float] = None   # None = 借款 × 利率 × 工期 / 2
    vat_credit_wan: Optional[float] = None              # 建设期进项税; None = 静态投资 × vat_credit_ratio
    vat_credit_ratio: float = 0.10
    build_years: float = 0.5
    equity_ratio: float = 0.20
    loan_rate: float = 0.035
    loan_years: int = 15
    wc_per_kw: float = 30.0               # 流动资金 元/kW
    wc_equity_share: float = 0.30
    wc_loan_rate: float = 0.031
    depr_years: int = 20
    residual_rate: float = 0.05
    repair_bands: list = field(default_factory=lambda: [(1, 4, 0.001), (5, 8, 0.003), (9, 25, 0.01)])
    insurance_rate: float = 0.0005
    materials_per_kw: float = 10.0
    other_per_kw: float = 10.0
    staff: int = 4
    salary_wan: float = 8.0
    welfare_rate: float = 0.5
    land_rent_wan: float = 35.47
    land_rent_from: int = 4               # 第几个运营年起计 (前 3 年在概算里)
    vat_rate: float = 0.13
    surcharge_rate: float = 0.10
    income_tax_rate: float = 0.25
    tax_holiday: tuple = (0, 0, 0, 0.5, 0.5, 0.5)   # 运营前 6 年所得税率系数(三免三减半)
    loss_carry_years: int = 5


def _tax_rate(inp, t):
    k = inp.tax_holiday[t - 1] if t - 1 < len(inp.tax_holiday) else 1.0
    return inp.income_tax_rate * k


def _irr(cf):
    if not (np.any(cf > 0) and np.any(cf < 0)):
        return None
    try:
        v = float(npf.irr(cf))
    except Exception:
        return None
    return v if v == v and -0.5 < v < 10 else None


def _payback(cf):
    """可研口径: 从建设期第 1 年年初算, 累计现金流转正那年 = (t-1) + 上年累计 / 当年现金流。"""
    cum = np.cumsum(cf)
    for t in range(1, len(cf)):
        if cum[t - 1] < 0 <= cum[t]:
            return t + (-cum[t - 1]) / cf[t]
    return None


def _npv(cf, r):
    """可研口径 = Excel NPV(): 建设期(第 1 年)也折现一期。"""
    return float(sum(cf[t] / (1 + r) ** (t + 1) for t in range(len(cf))))


# 可研指标口径: 净现值 税前 7% / 税后 6% / 资本金 8%; LCOE 按 6%
NPV_RATES = {'pre': 0.07, 'after': 0.06, 'equity': 0.08}
LCOE_RATE = 0.06


@dataclass
class StorageAddon:
    """光储一体里的储能部分 (V3.4.2 的造价拆分/换电/运维/衰减/折旧)。"""
    cap_kwh: float
    p_kw: float
    K26: float                            # 储能静态造价 元/Wh
    rev_base_yuan: float                  # LP 增量收益年化基数 (元/年, 额定容量 365 天, 已乘捕获率)
    rev_mech_yuan: float = 0.0            # 其中机制补差部分 (储能也拿补差时), 机制期满后扣掉
    mech_years: int = 99                  # 机制电价执行年数 (运营年)
    post_mech_factor: float = 1.0         # 机制期满后收入折扣 (0.8 = 打八折)
    cycles_per_yr: float = 330.0
    annual_operating_days: float = 330.0
    availability: float = 0.99
    life_years: int = 20                  # 运营 20 年后退役 (V3.4.2 计算期)
    replace_year: int = 11
    replace_price: float = 0.20
    recover_rate: float = 0.05
    dc_residual: float = 0.05
    other_residual: float = 0.05
    opex_per_wh: float = 0.006
    opex_out_warranty_per_wh: float = 0.003
    warranty_years: int = 5
    opex_growth: float = 0.01
    vat_opex: float = 0.06
    lifecycle_mode: str = 'legacy20_y11_dc'
    soh_tail: Optional[list] = None
    replace_downtime_days: float = 0.0

    def __post_init__(self):
        if self.lifecycle_mode == 'custom25_y13_dc':
            self.life_years,self.replace_year=25,13
        elif self.lifecycle_mode != 'legacy20_y11_dc':
            raise ValueError('未知储能生命周期模式')


def _storage_streams(s: StorageAddon, vat_rate):
    """储能各年: 含税收入、投资、进项税、运维(含税/不含税)、折旧、残值回收。下标同 PV (0 = 建设期)。"""
    if s.lifecycle_mode == 'custom25_y13_dc':
        from storage_25y import streams
        return streams(s,vat_rate)
    import finance_v342 as F
    cap100 = s.cap_kwh / 1000.0 * 100
    tpl = F.cost_template(s.p_kw, s.cap_kwh)
    tot = sum(tpl.values())
    items = {k: v / tot * s.K26 * cap100 for k, v in tpl.items()}
    vat = {'dc': 0.13, 'main_other': 0.13, 'equip_other': 0.13, 'civil': 0.09, 'otherfee': 0.06, 'prep': 0.13, 'land': 0.0}
    invest0 = sum(items.values())
    vat_in0 = sum(v - v / (1 + vat[k]) for k, v in items.items())
    L, Y = s.life_years, s.replace_year
    soh = F.soh_end(s.cycles_per_yr * s.annual_operating_days / 365.0)
    avg = np.zeros(T)
    prev = 1.0
    for t in range(1, L + 1):
        age = t if t < Y else t - Y + 1
        cur = soh[min(age, 10) - 1]
        avg[t] = (cur + (1.0 if t in (1, Y) else prev)) / 2
        prev = cur
    rev = np.zeros(T)
    for t in range(1, L + 1):
        post = t > s.mech_years
        base = (s.rev_base_yuan - s.rev_mech_yuan) * s.post_mech_factor if post else s.rev_base_yuan
        rev[t] = base / 1e4 * s.annual_operating_days / 365.0 * s.availability * avg[t]
    repl = np.zeros(T)
    if 1 <= Y <= L:
        repl[Y] = s.replace_price * cap100
    repl_vat = repl - repl / 1.13
    opex = np.zeros(T)
    for t in range(1, L + 1):
        opex[t] = ((s.opex_per_wh + (s.opex_out_warranty_per_wh if t > s.warranty_years else 0)) * cap100
                   * (1 + s.opex_growth * (t - 1)))
    opex_vat = opex - opex / (1 + s.vat_opex)
    # 折旧 (V3.4.2 口径, 已修第 11~15 年多提)
    net = {k: v / (1 + vat[k]) for k, v in items.items()}
    depr = np.zeros(T)
    n_dc = Y - 1 if 1 <= Y <= L else 10
    depr[1:n_dc + 1] += F._ddb_compressed(net['dc'] * (1 - s.dc_residual), 15, n_dc)
    depr[1:L + 1] += F._ddb_compressed((net['main_other'] + net['equip_other']) * (1 - s.other_residual), 20, L)
    depr[1:L + 1] += (net['civil'] + net['otherfee'] + net['prep']) * (1 - s.other_residual) / L
    depr[1:L + 1] += net['land'] / L
    if 1 <= Y <= L:
        depr[Y:L + 1] += F._ddb_compressed(repl[Y] / 1.13 * (1 - s.dc_residual), 15, L - Y + 1)
    resid = np.zeros(T)
    if 1 <= Y <= L:
        resid[Y] += items['dc'] * s.recover_rate
    resid[L] += repl.sum() * s.recover_rate + items['main_other'] * s.other_residual \
        + (net['civil'] + net['otherfee'] + net['prep']) * s.other_residual
    return dict(items=items, invest0=invest0, vat_in0=vat_in0, rev=rev, repl=repl, repl_vat=repl_vat,
                opex=opex, opex_vat=opex_vat, depr=depr, resid=resid, avg_cap=avg)


def calc(pv: PVInputs, storage: Optional[StorageAddon] = None, npv_rates=()) -> dict:
    """光伏(可研口径) 或 光储一体 的逐年表 + 指标。"""
    t = np.arange(T)
    gen = np.zeros(T); gen[1:] = np.asarray(pv.gen_mwh, float)[:N_OP]
    if pv.revenue_wan is not None:
        rev_incl = np.zeros(T); rev_incl[1:] = np.asarray(pv.revenue_wan, float)[:N_OP]
    else:
        rev_incl = gen * pv.price_incl_vat / 10.0          # MWh × 元/kWh × 1000 / 1e4
    st = _storage_streams(storage, pv.vat_rate) if storage else None

    # ── 投资与资金 ──
    pv_S = pv.static_invest_wan
    st_S = st['invest0'] if st else 0.0
    S = pv_S + st_S
    pv_vc = pv.vat_credit_wan if pv.vat_credit_wan is not None else pv_S * pv.vat_credit_ratio
    vat_credit = pv_vc + (st['vat_in0'] if st else 0.0)
    if pv.construction_interest_wan is not None and not st:
        ci = pv.construction_interest_wan
    else:
        ci = S * (1 - pv.equity_ratio) * pv.loan_rate * pv.build_years / 2
    ci_pv = ci * pv_S / S
    D = S + ci                                               # 动态投资
    loan = D * (1 - pv.equity_ratio)
    equity0 = D * pv.equity_ratio
    fixed = D - vat_credit                                   # 形成固定资产 (光伏 + 储能)
    pv_fixed = pv_S + ci_pv - pv_vc
    wc = pv.wc_per_kw * pv.cap_dc_kw / 1e4
    wc_loan = wc * (1 - pv.wc_equity_share)

    # ── 收入 / 增值税 ──
    rev_incl_tot = rev_incl + (st['rev'] if st else 0.0)
    rev = rev_incl_tot / (1 + pv.vat_rate)                   # 不含税销售收入
    vat_out = rev_incl_tot - rev
    credit_add = np.zeros(T); credit_add[0] = vat_credit
    if st:
        credit_add += st['repl_vat'] + st['opex_vat']
    left, used = 0.0, np.zeros(T)
    for k in range(T):
        left += credit_add[k]
        used[k] = min(vat_out[k], left)
        left -= used[k]
    vat_paid = vat_out - used
    surcharge = vat_paid * pv.surcharge_rate

    # ── 成本 ──
    repair = np.zeros(T)
    for a, b, r in pv.repair_bands:
        repair[a:b + 1] = (pv_S - pv_vc) * r
    insurance = np.where(t >= 1, pv_fixed * pv.insurance_rate, 0.0)   # 储能保险已含在 0.006 元/Wh 运维里
    materials = np.where(t >= 1, pv.materials_per_kw * pv.cap_dc_kw / 1e4, 0.0)
    other = np.where(t >= 1, pv.other_per_kw * pv.cap_dc_kw / 1e4, 0.0)
    salary = np.where(t >= 1, pv.staff * pv.salary_wan * (1 + pv.welfare_rate), 0.0)
    land = np.where(t >= pv.land_rent_from, pv.land_rent_wan, 0.0); land[0] = 0.0
    opex = materials + salary + repair + insurance + other + land
    if st:
        opex = opex + st['opex'] - st['opex_vat']            # 储能运维按不含税入成本(进项已抵)
    pv_depr_base = pv_fixed
    depr = np.zeros(T); depr[1:pv.depr_years + 1] = pv_depr_base * (1 - pv.residual_rate) / pv.depr_years
    if st:
        depr = depr + st['depr']
        ci_depr_years = 20 if storage.lifecycle_mode == 'custom25_y13_dc' else storage.life_years
        depr[1:ci_depr_years + 1] += (ci - ci_pv) / ci_depr_years   # 储能分摊的建设期利息

    # ── 借款 ──
    bal = np.zeros(T); prin = np.zeros(T); intr = np.zeros(T)
    b = loan
    for k in range(1, T):
        bal[k] = b
        if k <= pv.loan_years:
            prin[k] = loan / pv.loan_years
        intr[k] = b * pv.loan_rate
        b -= prin[k]
    wc_int = np.where(t >= 1, wc_loan * pv.wc_loan_rate, 0.0)
    fin_cost = intr + wc_int

    # ── 利润 / 所得税 ──
    total_cost = opex + depr + fin_cost
    profit = rev - surcharge - total_cost
    ebit = profit + fin_cost
    rate = np.array([0.0] + [_tax_rate(pv, k) for k in range(1, T)])
    # 资本金口径: 亏损 5 年结转
    taxable = np.zeros(T); losses = []
    for k in range(1, T):
        p = profit[k]
        losses = [(y, l) for (y, l) in losses if k - y <= pv.loss_carry_years]
        if p > 0:
            for i, (y, l) in enumerate(losses):
                use = min(p, l); p -= use; losses[i] = (y, l - use)
            losses = [(y, l) for (y, l) in losses if l > 1e-9]
            taxable[k] = p
        elif p < 0:
            losses.append((k, -p))
    tax_eq = taxable * rate
    tax_proj = np.maximum(ebit, 0) * rate                   # 调整所得税(无亏损结转, 同可研)

    # ── 现金流 ──
    resid = np.zeros(T); resid[N_OP] = pv_depr_base * pv.residual_rate
    if st:
        resid = resid + st['resid']
    wc_flow = np.zeros(T); wc_flow[1] = wc
    wc_back = np.zeros(T); wc_back[N_OP] = wc
    inflow = rev + used + resid + wc_back
    invest = np.zeros(T); invest[0] = S
    if st:
        invest = invest + st['repl']
    out_pre = invest + wc_flow + opex + surcharge
    cf_pre = inflow - out_pre
    cf_after = cf_pre - tax_proj
    eq_in = np.zeros(T); eq_in[0] = equity0; eq_in[1] = wc * pv.wc_equity_share
    if st:
        eq_in = eq_in + st['repl']                          # 换电由资本金出
    prin_all = prin.copy(); prin_all[N_OP] += wc_loan
    cf_eq = inflow - (eq_in + prin_all + fin_cost + opex + surcharge + tax_eq)

    ind = {'IRR_pre': _irr(cf_pre), 'IRR_after': _irr(cf_after), 'IRR_equity': _irr(cf_eq),
           'PB_pre': _payback(cf_pre), 'PB_after': _payback(cf_after)}
    ind['NPV_pre'] = _npv(cf_pre, NPV_RATES['pre'])
    ind['NPV_after'] = _npv(cf_after, NPV_RATES['after'])
    ind['NPV_equity'] = _npv(cf_eq, NPV_RATES['equity'])
    # LCOE = 现值(投资 + 经营成本 − 增值税抵扣 − 残值) / 现值(上网电量), 6% (与可研 0.2461 一致)
    _c = invest + opex - used - resid
    _d = (1 + LCOE_RATE) ** np.arange(T)
    _g = (gen + (st['rev'] * 0 if st else 0)) * 1000
    ind['LCOE'] = float((_c / _d).sum() * 1e4 / (_g / _d).sum()) if _g.sum() > 0 else None
    for r in npv_rates:
        ind[f'NPV_pre@{r:g}'] = _npv(cf_pre, r)
        ind[f'NPV_after@{r:g}'] = _npv(cf_after, r)
        ind[f'NPV_equity@{r:g}'] = _npv(cf_eq, r)
    return dict(indicators=ind, gen_mwh=gen, revenue_incl=rev_incl_tot, revenue=rev, vat_out=vat_out,
                vat_credit_used=used, vat_paid=vat_paid, surcharge=surcharge,
                materials=materials, salary=salary, repair=repair, insurance=insurance, other=other, land=land,
                opex=opex, depreciation=depr, interest=intr, wc_interest=wc_int, finance_cost=fin_cost,
                principal=prin, loan_balance=bal, total_cost=total_cost, profit=profit, ebit=ebit,
                tax_project=tax_proj, tax_equity=tax_eq, residual=resid, working_capital=wc_flow,
                invest=invest, equity_in=eq_in, cf_pre=cf_pre, cf_after=cf_after, cf_equity=cf_eq,
                dynamic_invest=D, static_invest=S, construction_interest=ci, loan=loan, fixed_assets=fixed,
                vat_credit=vat_credit, storage=st)
