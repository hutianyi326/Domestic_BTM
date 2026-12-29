# -*- coding: utf-8 -*-
"""
finance_v342.py — V3.4.2 经评标准 (储能 20 年 · 第 11 年换直流侧) 的 Python 实现 (2026-10-28)

对照 docs/经评标准/ 两份样例的「经评_20年-可变换电池」sheet:
  V3.4.2_潍坊200MW400MWh_1028.xlsm (以它为准) / V3.4.2_仙女湖200MW800MWh_0522.xlsm
excel_compat=True 逐格复现 Excel (tests/test_finance_v342.py: 两份样例全部行 0 误差)。

平台默认 (excel_compat=False) 与 Excel 只差用户 10-28 确认过的几处:
  ① 原直流侧第 11–15 年不再按 原值/15 续提折旧 (Excel 行 82 R:AA 是旧直线公式残留, 多提 5,380 万)
  ② 衰减曲线: 年循环 ≤ 365 次用「一充一放」, ≥ 730 次用「两充两放」, 中间线性过渡 (Excel 固定一充一放)
  ③ 资本金/全投资在第 1 年就回正时照常算回收期 (Excel 第 1 年那格写死 0, 显示 0)
收入口径 (LP 接入, Excel 里没有 LP):
  可衰减收入第 t 年 = 年化基数(LP, 额定容量 365 天) × 运营天数/365 × 可利用率 × 第 t 年平均容量系数
  容量补偿 = 每年固定额, 不衰减、不乘运营天数 (用户 10-28: 不随衰减; 潍坊版也是固定 900 万)

单位: 金额万元, 容量 kWh/kW。数组长度 21: 下标 0 = 建设期, 1..20 = 运营期。
"""
from dataclasses import dataclass, field
from datetime import date
from typing import Optional

import numpy as np
import numpy_financial as npf

YEARS = 20

# 储能系统参数 sheet (海辰, 一年 350 天, 100% DOD) 第 1..10 年年末容量
SOH_1C = [0.9469, 0.9199, 0.8985, 0.8792, 0.8626, 0.8471, 0.8322, 0.8189, 0.8063, 0.7934]   # 一充一放 (行 48)
SOH_2C = [0.9331, 0.8977, 0.8690, 0.8430, 0.8205, 0.7997, 0.7794, 0.7611, 0.7437, 0.7263]   # 两充两放 (行 47)

# 造价模板 = 两份样例共用的执行概算 (新余 100MW/200MWh × 两期 = 200MW/400MWh, 静态 34,095.75 万)
#   E 项随容量(MWh)放大, 其余随功率(MW)放大; 总造价由用户给, 这里只决定拆分比例
_TPL_P_MW, _TPL_E_MWH = 200.0, 400.0
_TPL = {   # 万元: (随容量, 随功率)
    'dc':          (19200.00, 0.0),                    # 储能主设备 24000 × 80% 直流侧(含电池)
    'main_other':  (0.0, 4800.00),                     # 储能主设备其余 20% (PCS 等交流侧)
    'equip_other': (563.76, 2700 + 428.67 + 191.69 + 90),   # 储能区电缆 | 升压站设备 + 送出线路 + 升压站电缆 + 抽样送检
    'civil':       (109.35 + 471.38, 429.30 + 1216.52 + 800),   # 储能区安装 + 设备基础 | 升压站安装 + 升压站建筑 + 接网
    'otherfee':    (0.0, 2000.00),                     # 管理 / 前期 / 设计 / 总包 / 调试
    'prep':        (0.0, 470.00),                      # 生产准备 + 基本预备费
    'land':        (0.0, 625.08),
}


def cost_template(p_kw: float, cap_kwh: float) -> dict:
    """按 V3.4.2 造价模板给出该功率/容量下各分项 (万元); 总和 / 容量 = 模板默认总造价。"""
    e, p = cap_kwh / 1000.0 / _TPL_E_MWH, p_kw / 1000.0 / _TPL_P_MW
    return {k: ve * e + vp * p for k, (ve, vp) in _TPL.items()}


def default_k26(p_kw: float, cap_kwh: float) -> float:
    """模板默认静态总造价 (元/Wh): 2h 0.8524, 4h 0.6805。"""
    return sum(cost_template(p_kw, cap_kwh).values()) / (cap_kwh / 1000.0 * 100)


# 平台默认总造价 = 风控口径 (用户 10-28): 设备 0.52~0.54 元/Wh 另计其他约 0.3, 正文按 4h 0.80;
#   2 小时系统比 4 小时贵 3 分 → 0.83。潍坊模板按时长折算出的 2h/4h 差 17 分, 与风控口径不符, 不再用作默认值
#   (模板只用来拆分项比例, 见 cost_template)
K26_4H, K26_2H = 0.80, 0.83


def k26_for_duration(dur_h: float) -> float:
    """平台默认总造价 (元/Wh): 2h 及以下 0.83, 4h 及以上 0.80, 其间线性。"""
    d = float(dur_h)
    if d <= 2:
        return K26_2H
    if d >= 4:
        return K26_4H
    return K26_2H + (K26_4H - K26_2H) * (d - 2) / 2


@dataclass
class V342Inputs:
    # ── LP / 项目 ──
    cap_kwh: float
    p_kw: float
    K26: float                          # 静态总造价 元/Wh
    rev_base_yuan: float = 0.0          # 可衰减收入的年化基数 (元/年, 额定容量、365 天口径)
    cycles_per_yr: float = 330.0        # LP 年循环 (模板口径, 365 天); 只用来选衰减曲线
    cap_comp_yuan: float = 0.0          # 容量补偿 元/年 (固定)
    capcomp_years: int = 20
    other_income_wan: Optional[list] = None   # 调频/调峰等逐年收入 (万元/年, 含税), 第 1..20 年
    revenue_vat: float = 0.13           # 可衰减收入增值税 (独储 13%; 风光储 6%)
    capcomp_vat: float = 0.13
    other_income_vat: float = 0.13
    annual_operating_days: float = 330.0
    availability: float = 0.99          # 设备可利用率
    DOD: float = 0.95                   # 只用于输出电量口径
    # ── 造价拆分 (None = 按模板比例拆 K26) ──
    cost_items_wan: Optional[dict] = None
    # ── 电池 / 换电 / 残值 ──
    replace_year: int = 11
    replace_price: float = 0.20         # 元/Wh
    recover_rate: float = 0.05          # 旧直流侧按含税原值回收
    dc_residual: float = 0.05
    other_residual: float = 0.05
    soh_curve: Optional[list] = None    # 显式给定第 1..10 年年末容量 (None = 按循环在两条曲线间取)
    # ── 运维 ──
    opex_per_wh: float = 0.006          # 含人工 / 设备费 / 保险
    opex_out_warranty_per_wh: float = 0.003
    warranty_years: int = 5
    opex_growth: float = 0.01           # 线性
    # ── 融资租赁 ──
    loan_ratio: float = 0.9474238652171841
    loan_rate: float = 0.035
    loan_years: float = 10              # 含建设期
    grace_quarters: int = 3
    build_years: float = 0.5
    loan_vat: float = 0.13
    lease_start: date = date(2025, 6, 30)
    # ── 税 ──
    vat_equip: float = 0.13
    vat_civil: float = 0.09
    vat_otherfee: float = 0.06
    vat_prep: float = 0.13
    vat_land: float = 0.0
    vat_opex: float = 0.06
    surcharge_rate: float = 0.10
    income_tax_rate: float = 0.25
    income_tax_rates: Optional[list] = None   # 逐年所得税率（下标 0＝建设期）；税收优惠用，None＝全程 income_tax_rate
    # ── 评价 ──
    discount_rate: float = 0.04
    # ── 口径开关 ──
    excel_compat: bool = False
    capcomp_decay: bool = False         # True = 容量补偿乘年末容量 (仙女湖版口径)
    spot_yr1_wan: Optional[float] = None   # 对账用: 直接给 Excel 首年现货(核心输入 I13), 覆盖 rev_base 推导


MODE_KEY = 'v342'
MODE_LABEL = '20年·第11年换直流侧 (V3.4.2)'

# 平台 finance_overrides 键 → V342Inputs 字段。老 14 个键里语义一致的照收;
#   opex_labor_per_wh / opex_insurance_rate 在 V3.4.2 里已含在 0.006 元/Wh 运维里, 忽略
_ALIAS = {'construction_years': 'build_years', 'vat_main': 'vat_equip', 'opex_total_per_wh': 'opex_per_wh'}
_IGNORED = {'opex_labor_per_wh', 'opex_insurance_rate'}


def inputs_from_platform(F_yuan, cycles, cap_mwh, dur, k26, overrides=None) -> V342Inputs:
    """平台一个扫描点 → V342Inputs。

    F_yuan 是 LP 的首年折算收益 (含容量电价)。容量电价 (overrides['cap_comp_yuan'], 元/年) 从 F 里拆出来
    单列 (不衰减); 其余作为可衰减收入基数。其他收入: overrides['other_income_wan'] 逐年列表优先,
    否则 'other_income_yr1_wan' × (1 + 'other_income_growth')^(t−1)。
    """
    ov = dict(overrides or {})
    cap_comp = float(ov.pop('cap_comp_yuan', 0.0) or 0.0)
    yr1 = float(ov.pop('other_income_yr1_wan', 0.0) or 0.0)
    g = float(ov.pop('other_income_growth', 0.0) or 0.0)
    lst = ov.pop('other_income_wan', None)
    if not lst and yr1:
        lst = [yr1 * (1 + g) ** t for t in range(YEARS)]
    kw = {}
    fields = V342Inputs.__dataclass_fields__
    for k, v in ov.items():
        if v is None or k in _IGNORED:
            continue
        k = _ALIAS.get(k, k)
        if k in fields:
            kw[k] = v
    for k in ('loan_years', 'grace_quarters', 'warranty_years', 'capcomp_years', 'replace_year'):
        if k in kw:
            kw[k] = int(kw[k]) if k != 'loan_years' else float(kw[k])
    cap_kwh = cap_mwh * 1000.0
    return V342Inputs(cap_kwh=cap_kwh, p_kw=cap_kwh / dur, K26=k26,
                      rev_base_yuan=F_yuan - cap_comp, cycles_per_yr=cycles,
                      cap_comp_yuan=cap_comp, other_income_wan=lst or None, **kw)


def npv_one(F_yuan, cycles, cap_mwh, dur, k26, finance_overrides=None, return_full=False) -> dict:
    """与 capacity_opt_core._python_npv_one 同样的返回键 (税后口径)。

    回收期: 运营期内不回本时返回 运营期 + 建设期 (20.5), 和老引擎一样给个数 —— 造价反求的二分要它单调。
    """
    inp = inputs_from_platform(F_yuan, cycles, cap_mwh, dur, k26, finance_overrides)
    r = calc(inp)
    ind = r['indicators']
    never = YEARS + inp.build_years
    pb = lambda k: ind[k] if ind[k] is not None else never
    out = {'NPV_quan': ind['NPV_quan_after'], 'IRR_quan': ind['IRR_quan_after'], 'PB_quan': pb('PB_quan_after'),
           'NPV_zibj': ind['NPV_zibj_after'], 'IRR_zibj': ind['IRR_zibj_after'], 'PB_zibj': pb('PB_zibj_after')}
    if return_full:
        T = YEARS + 1
        cap_in = r['invest'] + r['replace_invest'] - np.where(np.arange(T) == 0, r['loan_amount'], 0.0)
        loan_in = np.where(np.arange(T) == 0, r['loan_amount'], 0.0)
        op_in = r['spot_revenue'] + r['other_income'] + r['capacity_comp']
        out_q = r['opex'] + r['vat_paid_quan'] + r['surcharge_quan'] + r['income_tax_quan']
        out_z = r['opex'] + r['vat_paid_zibj'] + r['surcharge_zibj'] + r['income_tax_zibj']
        out['cashflows'] = {
            'mode': MODE_KEY, 'years': YEARS,
            'arbitrage_revenue':    op_in.tolist(),
            'cf_fin_net':           (cap_in + loan_in - r['loan_principal'] - r['loan_interest']).tolist(),
            'cf_op_inflow':         op_in.tolist(),
            'cf_op_outflow_quan':   out_q.tolist(),
            'cf_op_outflow_zibj':   out_z.tolist(),
            'cf_inv_net':           r['cf_inv_net'].tolist(),
            'cf_quan_aftertax':     r['cf_quan_aftertax'].tolist(),
            'cf_quan_cum_aftertax': np.cumsum(r['cf_quan_aftertax']).tolist(),
            'cf_zibj_aftertax':     r['cf_zibj_aftertax'].tolist(),
            'cf_zibj_cum_aftertax': np.cumsum(r['cf_zibj_aftertax']).tolist(),
        }
    return out


def soh_end(cycles_eff: float, curve: Optional[list] = None) -> np.ndarray:
    """第 1..10 年年末容量。cycles_eff = 实际年循环 (已乘运营天数)。"""
    if curve is not None:
        return np.asarray(curve, float)
    w = min(max((cycles_eff - 365.0) / 365.0, 0.0), 1.0)
    return (1 - w) * np.asarray(SOH_1C) + w * np.asarray(SOH_2C)


def _ddb_compressed(base: float, nominal: int, actual: int) -> np.ndarray:
    """模板的加速折旧: 按 nominal 年双倍余额递减, actual 年内提完, 最后两年平分余额。"""
    out = np.zeros(actual)
    rem = base
    for k in range(1, actual + 1):
        if k == 1:
            x = base * 2 / nominal
        elif k <= actual - 2:
            x = rem * 2 / (nominal - (k - 1))
        elif k == actual - 1:
            x = rem / 2
        else:
            x = out[k - 2]
        out[k - 1] = x
        rem -= x
    return out


def _lease(amount_wan: float, inp: V342Inputs, T: int):
    """租金表: 按季等额本金, 宽限期只付息, 利息 = 上期余额 × 年利率 / 360 × 实际天数。返回各年本金/利息(万元)。"""
    n_per = int(round(inp.loan_years * 4))
    start = inp.lease_start
    dates = [date.fromordinal(start.toordinal() - 90), start]
    while len(dates) < n_per + 1:
        d = dates[-1]
        m = d.month + 3
        dates.append(date(d.year + (m > 12), (m - 1) % 12 + 1, d.day))
    principal, interest = np.zeros(T + 10), np.zeros(T + 10)
    bal = amount_wan
    per_principal = amount_wan / (n_per - inp.grace_quarters) if n_per > inp.grace_quarters else 0.0
    for b in range(1, n_per + 1):
        days = (dates[b] - dates[b - 1]).days
        f = 0.0 if b <= inp.grace_quarters else per_principal
        g = bal * inp.loan_rate / 360 * days
        bal -= f
        yr = 0 if b / 4 <= inp.build_years else int(np.ceil(b / 4 - inp.build_years - 1e-12))
        principal[yr] += f
        interest[yr] += g
    return principal[:T], interest[:T]


def _carry5(profit: np.ndarray) -> np.ndarray:
    """所得税 5 年亏损抵扣 (模板行 164/168 原样)。"""
    T = len(profit)
    out = np.zeros(T)
    for t in range(T):
        win = profit[max(0, t - 5):t + 1]
        if profit[t] < 0:
            out[t] = win.sum()
        elif t > 0 and out[t - 1] < 0:
            neg = win[win < 0].sum()
            out[t] = out[t - 1] if neg < out[t - 1] else neg
    return out


def _safe_irr(cf):
    if not (np.any(cf > 0) and np.any(cf < 0)):
        return None
    try:
        v = float(npf.irr(cf))
    except Exception:
        return None
    return v if v == v and -0.5 <= v <= 10.0 else None


def calc(inp: V342Inputs) -> dict:
    N, T = YEARS, YEARS + 1
    yrs = np.arange(T)
    E_mwh = inp.cap_kwh / 1000.0
    cap100 = E_mwh * 100                      # 元/Wh × MWh × 100 = 万元
    Y = inp.replace_year

    # ── 衰减: 第 t 年平均容量系数 (年初、年末平均; 换电当年从 1 起) ──
    cyc_eff = inp.cycles_per_yr * inp.annual_operating_days / 365.0
    s10 = soh_end(cyc_eff, inp.soh_curve)
    soh = np.ones(T)
    for t in range(1, T):
        age = t if t < Y else t - Y + 1
        soh[t] = s10[min(age, 10) - 1]
    avg = np.zeros(T)
    for t in range(1, T):
        prev = 1.0 if t in (1, Y) else soh[t - 1]
        avg[t] = (soh[t] + prev) / 2

    # ── 收入 ──
    if inp.spot_yr1_wan is not None:
        spot = np.where(yrs >= 1, inp.spot_yr1_wan * avg / avg[1], 0.0)
    else:
        spot = np.where(yrs >= 1, inp.rev_base_yuan / 1e4 * inp.annual_operating_days / 365.0
                        * inp.availability * avg, 0.0)
    capc = np.zeros(T)
    capc[1:inp.capcomp_years + 1] = inp.cap_comp_yuan / 1e4
    if inp.capcomp_decay:
        capc[1:] *= soh[1:]
    other = np.zeros(T)
    if inp.other_income_wan:
        v = np.asarray(list(inp.other_income_wan)[:N], float)
        other[1:1 + len(v)] = v

    # ── 投资 ──
    items = dict(inp.cost_items_wan) if inp.cost_items_wan else None
    if items is None:
        tpl = cost_template(inp.p_kw, inp.cap_kwh)
        tot = sum(tpl.values())
        items = {k: v / tot * inp.K26 * cap100 for k, v in tpl.items()}
    dc, main_other = items['dc'], items['main_other']
    equip = dc + main_other + items['equip_other']
    civil, otherfee, prep, land = items['civil'], items['otherfee'], items['prep'], items['land']
    invest0 = equip + civil + otherfee + prep + land
    net = lambda x, v: x / (1 + v)
    equip_net, civil_net = net(equip, inp.vat_equip), net(civil, inp.vat_civil)
    otherfee_net, prep_net, land_net = net(otherfee, inp.vat_otherfee), net(prep, inp.vat_prep), net(land, inp.vat_land)
    repl = np.zeros(T)
    if 1 <= Y <= N:
        repl[Y] = inp.replace_price * cap100
    invest = np.zeros(T); invest[0] = invest0

    # 残值 / 回收
    bat_res = np.zeros(T)
    if 1 <= Y <= N:
        bat_res[Y] += dc * inp.recover_rate
    bat_res[N] += repl.sum() * inp.recover_rate
    oth_res = np.zeros(T); oth_res[N] = main_other * inp.other_residual
    civ_res = np.zeros(T); civ_res[N] = (prep_net + otherfee_net + civil_net) * inp.other_residual

    rev = spot + other + capc + bat_res + oth_res + civ_res
    rev_net = (net(spot, inp.revenue_vat) + net(other, inp.other_income_vat) + net(capc, inp.capcomp_vat)
               + net(bat_res, inp.vat_equip) + net(oth_res, inp.vat_equip) + net(civ_res, inp.vat_prep))
    vat_out = rev - rev_net

    # ── 折旧 ──
    F82 = dc / (1 + inp.vat_equip) * (1 - inp.dc_residual)
    d_dc = np.zeros(T)
    n_dc = min(Y - 1, N) if 1 <= Y <= N else 10
    d_dc[1:n_dc + 1] = _ddb_compressed(F82, 15, n_dc)
    if inp.excel_compat:
        d_dc[Y:16] += F82 / 15                 # Excel 行 82 R:AA 残留的直线公式
    F85 = (equip - dc) / (1 + inp.vat_equip) * (1 - inp.other_residual)
    d_oth = np.zeros(T); d_oth[1:] = _ddb_compressed(F85, 20, N)
    d_civ = np.zeros(T); d_civ[1:] = (prep_net + otherfee_net + civil_net) * (1 - inp.other_residual) / 20
    d_land = np.zeros(T); d_land[1:] = land_net / 20
    d_rep = np.zeros(T)
    if 1 <= Y <= N:
        F109 = repl.sum() / (1 + inp.vat_equip) * (1 - inp.dc_residual)
        d_rep[Y:] = _ddb_compressed(F109, 15, N - Y + 1)
    depr = d_dc + d_oth + d_civ + d_land + d_rep

    # ── 运维 ──
    opex = np.zeros(T)
    for t in range(1, T):
        opex[t] = ((inp.opex_per_wh + (inp.opex_out_warranty_per_wh if t > inp.warranty_years else 0)) * cap100
                   * (1 + inp.opex_growth * (t - 1)))
    opex_net = opex / (1 + inp.vat_opex)

    # ── 融资租赁 ──
    loan = invest0 * inp.loan_ratio
    prin, intr = _lease(loan, inp, T)
    vat_rate = np.where(prin > 0, inp.loan_vat, 0.0); vat_rate[0] = inp.loan_vat
    intr_net = intr / (1 + vat_rate)
    intr_tax = intr - intr_net

    # ── 增值税 (留抵结转) ──
    vin_q = np.zeros(T)
    vin_q[0] = (equip - equip_net) + (civil - civil_net) + (otherfee - otherfee_net) + (prep - prep_net) + (land - land_net)
    vin_q += (repl - repl / (1 + inp.vat_equip)) + (opex - opex_net)
    vin_z = vin_q + intr_tax
    left_z, left_q = np.zeros(T), np.zeros(T)
    pay_z, pay_q = np.zeros(T), np.zeros(T)
    left_z[0] = left_q[0] = vin_q[0]
    for t in range(1, T):
        s = left_z[t - 1] + vin_z[t] - vat_out[t]
        left_z[t] = max(s, 0.0)
        pay_z[t] = 0.0 if left_z[t] > 0 else vat_out[t] - left_z[t - 1] - vin_z[t]
        s = left_q[t - 1] + vin_q[t] - vat_out[t]
        left_q[t] = max(s, 0.0)
        pay_q[t] = 0.0 if left_q[t] > 0 else vat_out[t] - (left_q[t - 1] + vin_q[t])
    sur_z, sur_q = pay_z * inp.surcharge_rate, pay_q * inp.surcharge_rate

    # ── 利润 / 所得税 ──
    cost_q = depr + opex_net
    cost_z = cost_q + intr_net
    prof_z = rev_net - cost_z - sur_z
    prof_q = rev_net - cost_q - sur_q
    c_z, c_q = _carry5(prof_z), _carry5(prof_q)
    taxable_z = np.where(prof_z < 0, 0, np.maximum(prof_z + c_z, 0))
    taxable_q = np.where(prof_q < 0, 0, np.maximum(prof_q + c_q, 0))
    if inp.income_tax_rates is not None:
        tr = np.full(T, inp.income_tax_rate)
        v = np.asarray(list(inp.income_tax_rates)[:T], float)
        tr[:len(v)] = v
    else:
        tr = inp.income_tax_rate
    tax_z, tax_q = taxable_z * tr, taxable_q * tr

    # ── 现金流 ──
    inv_in = bat_res + oth_res + civ_res
    inv_net = inv_in - (invest + repl)
    loan_in = np.zeros(T); loan_in[0] = loan
    out_z = opex + pay_z + sur_z + tax_z
    out_q = opex + pay_q + sur_q + tax_q
    cf_z_after = rev - out_z + inv_net + loan_in - (prin + intr)
    cf_z_pre = cf_z_after + tax_z
    cf_q_after = rev - out_q + inv_net
    cf_q_pre = cf_q_after + tax_q

    def payback(cf):
        cum = np.cumsum(cf)
        first = 2 if inp.excel_compat else 1           # Excel 第 1 年那格写死 0
        pb = [t - cum[t] / cf[t] + inp.build_years for t in range(first, T) if cum[t - 1] * cum[t] < 0]
        pb = [x for x in pb if x > 0]
        return min(pb) if pb else None

    def npv(cf):                                        # Excel NPV(): 建设期也折现一期
        return float(sum(cf[t] / (1 + inp.discount_rate) ** (t + 1) for t in range(T)))

    ind = {}
    for tag, cf in (('quan_pre', cf_q_pre), ('quan_after', cf_q_after),
                    ('zibj_pre', cf_z_pre), ('zibj_after', cf_z_after)):
        ind[f'NPV_{tag}'] = npv(cf)
        ind[f'IRR_{tag}'] = _safe_irr(cf)
        ind[f'PB_{tag}'] = payback(cf)

    return dict(
        indicators=ind,
        soh_end=soh, avg_cap=avg, cycles_eff=cyc_eff,
        spot_revenue=spot, other_income=other, capacity_comp=capc,
        battery_residual=bat_res, other_residual=oth_res, civil_residual=civ_res,
        revenue=rev, revenue_net=rev_net, vat_output=vat_out,
        cost_items=items, invest0=invest0, invest=invest, replace_invest=repl,
        depr_dc=d_dc, depr_other=d_oth, depr_civil=d_civ, amort_land=d_land, depr_replace=d_rep, depreciation=depr,
        opex=opex, opex_net=opex_net,
        loan_amount=loan, loan_principal=prin, loan_interest=intr, loan_interest_net=intr_net,
        vat_paid_zibj=pay_z, vat_paid_quan=pay_q, vat_left_zibj=left_z, vat_left_quan=left_q,
        surcharge_zibj=sur_z, surcharge_quan=sur_q,
        profit_zibj=prof_z, profit_quan=prof_q, carry_zibj=c_z, carry_quan=c_q,
        income_tax_zibj=tax_z, income_tax_quan=tax_q,
        cf_inv_net=inv_net,
        cf_zibj_pretax=cf_z_pre, cf_zibj_aftertax=cf_z_after,
        cf_quan_pretax=cf_q_pre, cf_quan_aftertax=cf_q_after,
    )
