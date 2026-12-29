# -*- coding: utf-8 -*-
"""独立储能收益 + V3.4.2 经评（议案口径）。

收益口径照两份样例（安福投决、诸城立项附件 4）的写法：
  首年放电量 = 年循环(额定口径) × 容量 × DOD × 放电效率 × 首年平均 SOH × 可利用率 × (1 − 调频预留)
  首年充电量 = 首年放电量 / (充电效率 × 放电效率)
  现货收入   = (放电量 × 放电均价 − 充电量 × 充电均价) × 现货达成率
  市场费用   = 充电量 × (上网折价 + 系统运行费) + 损耗电量 × (输配电价 + 政府性基金及附加)
  现货净收益 = (现货收入 − 市场费用) × 调频耦合系数
  以后各年按 V3.4.2 的年平均容量系数衰减（finance_v342.calc 的 spot_yr1_wan 口径）。
调频、容量补偿逐年给（容量补偿可按公式 × 年末 SOH 衰减），两者增值税都是 13%，在经评里合并进 other_income。
经评引擎是 yzs-storage src/finance_v342.py 的快照（见 SNAPSHOT.md），本文件不改它。
"""
from __future__ import annotations

import copy
import math
from typing import Any

import numpy as np

from . import finance_v342 as fv

YEARS = fv.YEARS

# ───────────────────────────── 默认参数 ─────────────────────────────
DEFAULTS: dict[str, Any] = {
    'stage': 'lixiang',                 # lixiang 立项 / touzi 投决
    'project': {
        'name': '', 'short': '', 'province': '', 'city': '', 'county': '', 'location': '',
        'company': '', 'parent': '', 'partner': '', 'voltage_kv': 220, 'node_name': '',
        'cod': '',                      # 预计商转，如 2027年9月
        'handler': '', 'dept_head': '', 'meeting': '',
    },
    'p_mw': 200.0, 'cap_mwh': 400.0,
    'tech': {'DOD': 0.95, 'chg_eff': 0.92, 'dis_eff': 0.92, 'availability': 0.99,
             'soh_curve': None,          # 第 1..10 年年末容量；None = V3.4.2 一充一放曲线
             'eol': 0.80, 'calendar_life_y': 10, 'cycle_life': 8000, 'residual': 0.05},
    'capex': {
        'static_wan': None,             # 静态总投资（万元）；None = k26 × 容量
        'k26': 0.83,                    # 元/Wh（static_wan 缺省时用）
        'items_wan': None,              # {'main_equipment','epc','epc_substation','epc_line','epc_offsite','land','other','other_preliminary','other_supervision'}
        'build_interest_wan': None,     # 建设期利息；None = 静态 × 融资比例 × 利率 × 建设期 / 2
    },
    'price': {'source': 'sample', 'sample': '', 'label': '', 'node': '', 'period': ''},
    'lp': {'threshold': 0.10, 'daily_one_cycle': True,
           'cycles_uplift': 1.0},       # LP 折合年循环再乘的系数（徐水样例：284 天 151 次折全年 194 次，再上浮 10% 取 213 次）
    'lp_override': None,                # {'cycles','chg_price','dis_price'} 手工给统计值，跳过 LP
    'spot': {'achievement': 0.90, 'fm_reserve': 0.0, 'coupling': 1.0,
             'grid_discount': 0.0174, 'sys_op': 0.0487, 'td': 0.1166, 'fund': 0.0268,
             'sys_op_basis': 'full',    # full 全电量收系统运行费 / loss 只按损耗电量收
             'fixed_fee_wan': 0.0},     # 每年固定的市场费用（如徐水「调频分摊 40 万元/年」），随现货一起衰减
    'fm': {'yr1_wan': 0.0, 'list_wan': None, 'decline': 0.0, 'floor_after_years': None,
           'scale': 1.0,                # 逐年调频收入整体乘的系数（情景「中标率下降」用）
           'pool': None},               # 调频总盘推演（徐水样例口径），给了就由它生成逐年调频收入，见 fm_pool()
    'capacity': {'mode': 'formula',     # formula / fixed / list / discharge（按放电量补偿：discharge_price 元/kWh × 放电量，执行 discharge_years 年）
                 'price_yuan_kw_yr': 165.0, 'peak_hours': 6.0, 'multiplier': 1.0,
                 'supply_demand': 0.8953, 'aux_rate': 0.0174, 'decay': False,   # 用户 11-17：容量补偿按铭牌容量、不随 SOH 衰减；三个内置样例自带 decay=true
                 'yr1_override_wan': None, 'fixed_wan': 0.0, 'list_wan': None,
                 'price_steps': None},  # [{'from_year': 4, 'price_yuan_kw_yr': 330}]：第 N 个运营年起容量电价改变
    # 运维：V3.4.2 经评引擎缺省（yzs src/finance_v342.py，11-12 定的经评规则）0.006 元/Wh＋质保 5 年后另加 0.003、年增 1% 线性；三个内置样例自带各自取值
    'opex': {'per_wh': 0.006, 'out_warranty_per_wh': 0.003, 'warranty_years': 5, 'growth': 0.01},
    'finance': {'loan_ratio': 0.80, 'loan_rate': 0.035, 'loan_years': 10, 'grace_quarters': 3,
                'build_years': 0.5, 'discount_rate': 0.04, 'replace_year': 11, 'replace_price': 0.20,
                'income_tax_rate': 0.25, 'surcharge_rate': 0.10,
                'excel_compat': False},         # True = 复现 V3.4.2 Excel 原表（含第 11–15 年多提折旧），对拍用
    # 敏感性网格（循环 × 单位静态造价 → 全投税后 IRR / 回收期）。两种版式照样例：
    #   立项（诸城附件4）：循环 基准−40…+20、造价 基准−0.03…+0.07；投决（安福）：循环 −30…+50、造价 −0.08…+0.04
    'sensitivity': {'lixiang': {'cycles_step': 10, 'cyc_down': 4, 'cyc_up': 2, 'k26_step': 0.01, 'k_down': 3, 'k_up': 7},
                    'touzi': {'cycles_step': 10, 'cyc_down': 3, 'cyc_up': 5, 'k26_step': 0.01, 'k_down': 8, 'k_up': 4},
                    # 徐水投决版式（议案表与风险提示报告表 3/4 共用）：9×9，造价步长 0.005；可用 cycles_offsets 给不等距循环
                    'xushui': {'cycles_step': 10, 'cyc_down': 4, 'cyc_up': 4, 'k26_step': 0.005, 'k_down': 6, 'k_up': 2}},
    # 税收优惠（11-18 用户：默认开启、按省份和项目类型自动套用，可整体关或逐项关）：共用参数表 line-hub/common/tax/tax_params.json
    #   enabled 整体开关；off/on 逐项关、强制开（待核项）；cod_year 首个运营年（None＝取 project.cod 的年份，再没有＝今年+1）
    'tax': {'enabled': True, 'off': [], 'on': [], 'cod_year': None, 'west15_extend': False, 'half_rate': 'applicable'},
    'scenarios': None,                  # [{'label','desc','overrides':{...}}]；None = 按 stage 给默认情景
    # 风险提示报告的两张情景表：[{'label','basis','overrides'}]；None = 主要假设表取上面的情景、调频表【待填】
    'risk': {'fm_scenarios': None, 'assumption_scenarios': None},
    'report': {'touzi_layout': 'xushui'},   # 投决版议案版式：xushui（默认，徐水投决议案）/ anfu（备用）
}


def deep_merge(base: dict, over: dict | None) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def normalize(params: dict) -> dict:
    p = deep_merge(DEFAULTS, params)
    p['p_mw'], p['cap_mwh'] = float(p['p_mw']), float(p['cap_mwh'])
    if p['p_mw'] <= 0 or p['cap_mwh'] <= 0:
        raise ValueError('功率和容量必须大于 0')
    cx = p['capex']
    if cx.get('items_wan'):
        it = cx['items_wan']
        tot = sum(float(it.get(k) or 0) for k in ('main_equipment', 'epc', 'land', 'other'))
        if not cx.get('static_wan'):
            cx['static_wan'] = tot
    if not cx.get('static_wan'):
        cx['static_wan'] = float(cx['k26']) * p['cap_mwh'] * 100
    cx['static_wan'] = float(cx['static_wan'])
    cx['k26'] = cx['static_wan'] / (p['cap_mwh'] * 100)
    pool = (p.get('fm') or {}).get('pool')
    if pool and pool.get('alloc') == 'capacity' and not pool.get('project_mw'):
        pool['project_mw'] = p['p_mw']             # 按装机均分时，本项目功率缺省取 p_mw
    return p


# ───────────────────────────── 分项 ─────────────────────────────
def soh_curve(p: dict, cycles: float) -> list[float]:
    c = p['tech'].get('soh_curve')
    if c:
        return [float(x) for x in c][:10]
    cyc_eff = cycles * 365 / 365.0               # 样例口径：运营 365 天
    return [float(x) for x in fv.soh_end(cyc_eff)]


def soh_series(s10: list[float], replace_year: int) -> np.ndarray:
    """第 0..20 年年末 SOH（换电当年回到新电池曲线）。"""
    soh = np.ones(YEARS + 1)
    for t in range(1, YEARS + 1):
        age = t if t < replace_year else t - replace_year + 1
        soh[t] = s10[min(age, 10) - 1]
    return soh


def spot_year1(p: dict, lp: dict, soh1: float) -> dict:
    t, sp = p['tech'], p['spot']
    E = p['cap_mwh'] * 1000.0                      # kWh
    avg1 = (1.0 + soh1) / 2
    factor = avg1 * t['availability'] * (1 - sp['fm_reserve'])
    dis = lp['cycles'] * E * t['DOD'] * t['dis_eff'] * factor
    chg = dis / (t['chg_eff'] * t['dis_eff'])
    loss = chg - dis
    gross = (dis * lp['dis_price'] - chg * lp['chg_price']) * sp['achievement']
    if sp.get('sys_op_basis', 'full') == 'loss':
        fee_full = chg * sp['grid_discount']
        fee_loss = loss * (sp['td'] + sp['fund'] + sp['sys_op'])
    else:
        fee_full = chg * (sp['grid_discount'] + sp['sys_op'])
        fee_loss = loss * (sp['td'] + sp['fund'])
    fee_fixed = float(sp.get('fixed_fee_wan') or 0) * 1e4
    fees = fee_full + fee_loss + fee_fixed
    net_pre = gross - fees
    net = net_pre * sp['coupling']
    return dict(dis_kwh=dis, chg_kwh=chg, loss_kwh=loss, gross_yuan=gross, fee_yuan=fees,
                fee_full_yuan=fee_full, fee_loss_yuan=fee_loss, fee_fixed_yuan=fee_fixed, net_before_coupling_yuan=net_pre,
                net_yuan=net, spread=lp['dis_price'] - lp['chg_price'], avg_soh1=avg1,
                energy_factor=factor)


def fm_pool(pool: dict) -> dict:
    """调频总盘推演（徐水投决样例口径）：
    年度调频总盘 = 起始总盘 × (1+增长)^n；储能分得比例 = 里程占比×K储 / (里程占比×K储 + (1−里程占比)×K火)（或直接给 storage_share）；
    alloc=stations：本项目 = 储能调频总盘 ÷ 中标场站数 × 本项目中标几率（场站逐年增长、几率逐年递减）；
    alloc=capacity：本项目 = 储能调频总盘 × 本项目MW ÷ 全网储能装机MW × 倍数（装机逐年增长）。
    changes 给某一年起的参数变化（如 2030 年里程占比 50%、场站增长 20%、几率降 20%）；stable_from 之后保持不变。"""
    q = dict(pool)
    y0, y1 = int(q.get('year0', 2026)), int(q.get('first_year', 2027))
    stable = int(q.get('stable_from', y1 + 3))
    changes = {int(k): v for k, v in (q.get('changes') or {}).items()}
    rows = []
    cur = dict(q)
    total = float(q['pool_wan']); st = float(q.get('stations0') or 0); pr = float(q.get('prob0') or 0)
    cap = float(q.get('storage_mw0') or 0)
    for y in range(y0, max(stable, y1) + 1):
        if y in changes:
            cur.update(changes[y])
        if y > y0:
            total *= 1 + float(cur.get('growth', 0))
            st *= 1 + float(cur.get('station_growth', 0))
            pr *= 1 - float(cur.get('prob_decay', 0))
            cap *= 1 + float(cur.get('cap_growth', 0))
        ms = float(cur.get('mileage_share', 0.3))
        if cur.get('storage_share') is not None:
            share = float(cur['storage_share'])
        else:
            ks, ko = float(cur.get('k_storage', 1.0)), float(cur.get('k_other', 1.0))
            share = ms * ks / (ms * ks + (1 - ms) * ko)
        spool = total * share
        if cur.get('alloc', 'stations') == 'capacity':
            proj = spool * float(q.get('project_mw', 100)) / cap * float(cur.get('multiple', 1.0)) if cap else 0.0
        else:
            proj = spool / st * pr if st else 0.0
        rows.append(dict(year=y, pool=total, mileage_share=ms, storage_share=share, storage_pool=spool,
                         stations=st, prob=pr, storage_mw=cap, project=proj))
    lst = [r['project'] for r in rows if r['year'] >= y1]
    return dict(rows=rows, list_wan=lst)


def fm_series(p: dict) -> np.ndarray:
    f = p['fm']
    out = np.zeros(YEARS + 1)
    sc = float(f.get('scale') or 1.0)
    if f.get('pool'):
        v = fm_pool(f['pool'])['list_wan']
        for t in range(1, YEARS + 1):
            out[t] = v[min(t, len(v)) - 1] * sc
        return out
    if f.get('list_wan'):
        v = [float(x) for x in f['list_wan']]
        for t in range(1, YEARS + 1):
            out[t] = v[min(t, len(v)) - 1] * sc
        return out
    y1 = float(f.get('yr1_wan') or 0) * sc
    d = float(f.get('decline') or 0)
    fl = f.get('floor_after_years')
    for t in range(1, YEARS + 1):
        k = t - 1 if fl is None else min(t - 1, int(fl))
        out[t] = y1 * (1 - d) ** k
    return out


def capacity_base_wan(p: dict) -> float:
    c = p['capacity']
    dur = p['cap_mwh'] / p['p_mw']
    ratio = min(1.0, dur / float(c['peak_hours'])) if c['peak_hours'] else 1.0
    return (float(c['price_yuan_kw_yr']) * p['p_mw'] * 1000 * ratio * float(c['multiplier'])
            * float(c['supply_demand']) * (1 - float(c['aux_rate'])) / 1e4)


def capacity_series(p: dict, soh: np.ndarray, dis_kwh1: float | None = None) -> np.ndarray:
    c = p['capacity']
    out = np.zeros(YEARS + 1)
    if c['mode'] == 'discharge':
        # 按放电量补偿（内蒙古：向公用电网放电量 × 补偿标准 元/kWh，标准明确后执行 discharge_years 年）：放电量随 SOH 衰减
        price, n = float(c.get('discharge_price') or 0), int(c.get('discharge_years') or YEARS)
        for t in range(1, min(n, YEARS) + 1):
            out[t] = float(dis_kwh1 or 0) * soh[t] / soh[1] * price / 1e4
        if c.get('yr1_override_wan') is not None:
            out[1] = float(c['yr1_override_wan'])
        return out
    if c['mode'] == 'list' and c.get('list_wan'):
        v = [float(x) for x in c['list_wan']]
        for t in range(1, YEARS + 1):
            out[t] = v[min(t, len(v)) - 1]
        return out
    if c['mode'] == 'fixed':
        out[1:] = float(c.get('fixed_wan') or 0)
    else:
        base = capacity_base_wan(p)
        out[1:] = base * (soh[1:] if c.get('decay', True) else 1.0)
        for stp in (c.get('price_steps') or []):
            k = int(stp['from_year'])
            if 1 <= k <= YEARS:
                out[k:] *= float(stp['price_yuan_kw_yr']) / float(c['price_yuan_kw_yr'])
    if c.get('yr1_override_wan') is not None:
        out[1] = float(c['yr1_override_wan'])
    a = c.get('assess') or {}
    if a.get('apply') and assess_deduct(a) is not None:
        out[1:] *= 1 - assess_deduct(a)
    return out


def assess_deduct(a: dict) -> float | None:
    """容量考核期望扣减率（储能容量电价政策库 表1 口径）：(1 − 程度综合评分/100) × 每月调度次数期望/3。"""
    if not a or a.get('score') is None or a.get('dispatch_per_month') is None:
        return None
    return max(0.0, min(1.0, (1 - float(a['score']) / 100) * float(a['dispatch_per_month']) / 3))


def capacity_assess(p: dict, cap: np.ndarray) -> dict | None:
    a = (p.get('capacity') or {}).get('assess')
    k = assess_deduct(a or {})
    if k is None:
        return None
    applied = bool(a.get('apply'))
    gross1 = float(cap[1]) / (1 - k) if applied and k < 1 else float(cap[1])
    return dict(deduct_rate=k, score=float(a['score']), dispatch_per_month=float(a['dispatch_per_month']),
                applied=applied, gross_yr1_wan=gross1, expected_net_yr1_wan=gross1 * (1 - k),
                expected_deduct_yr1_wan=gross1 * k,
                **{x: a.get(x) for x in ('billing', 'base_std', 'factors', 'peak_def', 'formula', 'nominal_4h',
                                         'trigger', 'steps', 'timing', 'prob', 'expected_net_4h_100mw', 'doc_no', 'from', 'status', 'src')
                   if a.get(x) is not None})


def cost_items(p: dict) -> dict:
    """→ V3.4.2 的造价拆分（万元）。有分项时：主设备 80% 直流侧 / 20% 交流侧，EPC 按模板比例拆成设备与建安，
    其他费用 → 可转固其他费用，土地 → 土地；没分项时按模板比例拆静态总投资。"""
    cx = p['capex']
    it = cx.get('items_wan')
    tpl = fv.cost_template(p['p_mw'] * 1000, p['cap_mwh'] * 1000)
    if not it:
        tot = sum(tpl.values())
        return {k: v / tot * cx['static_wan'] for k, v in tpl.items()}
    main = float(it.get('main_equipment') or 0)
    epc = float(it.get('epc') or 0)
    eo, cv, pr = tpl['equip_other'], tpl['civil'], tpl['prep']
    s = eo + cv + pr
    items = {'dc': main * 0.8, 'main_other': main * 0.2,
             'equip_other': epc * eo / s, 'civil': epc * cv / s, 'prep': epc * pr / s,
             'otherfee': float(it.get('other') or 0), 'land': float(it.get('land') or 0)}
    gap = cx['static_wan'] - sum(items.values())
    if abs(gap) > 0.5:                              # 静态总投资另给且与分项不一致：差额进其他费用
        items['otherfee'] += gap
    return items


# ───────────────────────────── 经评 ─────────────────────────────
def _v342_inputs(p: dict, lp: dict, spot1_wan: float, other: np.ndarray, s10: list[float]) -> fv.V342Inputs:
    f, o, t = p['finance'], p['opex'], p['tech']
    return fv.V342Inputs(
        cap_kwh=p['cap_mwh'] * 1000, p_kw=p['p_mw'] * 1000, K26=p['capex']['k26'],
        cycles_per_yr=lp['cycles'], cap_comp_yuan=0.0, other_income_wan=list(other[1:]),
        revenue_vat=0.13, other_income_vat=0.13, annual_operating_days=365.0,
        availability=t['availability'], DOD=t['DOD'], cost_items_wan=cost_items(p),
        replace_year=int(f['replace_year']), replace_price=float(f['replace_price']),
        dc_residual=t['residual'], other_residual=t['residual'], soh_curve=s10,
        opex_per_wh=float(o['per_wh']), opex_out_warranty_per_wh=float(o['out_warranty_per_wh']),
        warranty_years=int(o['warranty_years']), opex_growth=float(o['growth']),
        loan_ratio=float(f['loan_ratio']), loan_rate=float(f['loan_rate']), loan_years=float(f['loan_years']),
        grace_quarters=int(f['grace_quarters']), build_years=float(f['build_years']),
        income_tax_rate=float(f['income_tax_rate']), income_tax_rates=f.get('income_tax_rates'),
        surcharge_rate=float(f['surcharge_rate']),
        discount_rate=float(f['discount_rate']), spot_yr1_wan=spot1_wan,
        excel_compat=bool(f.get('excel_compat')),
    )


def _ratios(r: dict, inp: fv.V342Inputs) -> dict:
    """ROI / ROA / ROE，按 V3.4.2 Excel「经评_20年-可变换电池」F216:F218 的公式。"""
    items = r['cost_items']
    roi = float(np.mean(r['profit_quan'])) / r['invest0']
    net_profit_z = r['profit_zibj'] - r['income_tax_zibj']
    equip = items['dc'] + items['main_other'] + items['equip_other']
    assets = (equip / (1 + inp.vat_equip) + items['prep'] / (1 + inp.vat_prep)
              + items['civil'] / (1 + inp.vat_civil) + items['otherfee'] / (1 + inp.vat_otherfee)
              + items['land'] / (1 + inp.vat_land))
    roa = float(np.mean(net_profit_z[1:])) / (assets / 2)
    equity = (1 - inp.loan_ratio) * inp.K26 * inp.cap_kwh / 1000 * 100
    roe = float(np.mean(net_profit_z)) / equity if equity > 0 else None
    return dict(ROI=roi, ROA=roa, ROE=roe)


_TAX = None


def _tax_mod():
    """加载同一工程内随模型同步的税收参数。"""
    global _TAX
    if _TAX is None:
        from ..common.tax import tax
        _TAX = tax
    return _TAX


def cod_year(p: dict) -> int:
    import datetime as _dt
    import re as _re
    tx = p.get('tax') or {}
    if tx.get('cod_year'):
        return int(tx['cod_year'])
    m = _re.search(r'(20\d\d)', str((p.get('project') or {}).get('cod') or ''))
    return int(m.group(1)) if m else _dt.date.today().year + 1


def tax_plan(p: dict) -> dict | None:
    """独立储能（项目类型 storage）的税收优惠计划；关闭或省份为空 → None。"""
    tx = p.get('tax') or {}
    prov = (p.get('project') or {}).get('province') or ''
    if tx.get('enabled') is False or not prov:
        return None
    m = _tax_mod()
    if m is None:
        return None
    return m.plan(prov, 'storage', cod_year(p), YEARS, {k: tx.get(k) for k in ('off', 'on', 'west15_extend', 'half_rate')})


def evaluate(p: dict, lp: dict) -> dict:
    """一组参数 + LP 统计 → 全部议案数字。"""
    s10 = soh_curve(p, lp['cycles'])
    soh = soh_series(s10, int(p['finance']['replace_year']))
    sp1 = spot_year1(p, lp, s10[0])
    fm = fm_series(p)
    cap = capacity_series(p, soh, sp1['dis_kwh'])
    tp = tax_plan(p)
    if tp and tp['applied'] and p['finance'].get('income_tax_rates') is None:
        p = copy.deepcopy(p)
        p['finance']['income_tax_rates'] = [min(x, float(p['finance']['income_tax_rate'])) for x in tp['rates']]
    inp = _v342_inputs(p, lp, sp1['net_yuan'] / 1e4, fm + cap, s10)
    r = fv.calc(inp)
    r0 = None
    if p['finance'].get('income_tax_rates') is not None:          # 对照：不含优惠
        inp0 = copy.copy(inp); inp0.income_tax_rates = None
        r0 = fv.calc(inp0)
    var = []
    if tp and tp['applied'] and r0 is not None:                     # 对照情景：西部 15% 延续、减半期 12.5%（总控 11-18 定）
        tx_ = p.get('tax') or {}
        for v in _tax_mod().variants((p.get('project') or {}).get('province') or '', 'storage', tp['cod_year'], YEARS,
                                     {k: tx_.get(k) for k in ('off', 'on', 'west15_extend', 'half_rate')}, tp):
            iv = copy.copy(inp); iv.income_tax_rates = [min(x, float(p['finance']['income_tax_rate'])) for x in v['rates']]
            ri = fv.calc(iv)['indicators']
            var.append({'key': v['key'], 'name': v['name'], 'IRR_quan_after': None if ri['IRR_quan_after'] is None else round(ri['IRR_quan_after'] * 100, 2),
                        'NPV_quan_after': round(float(ri['NPV_quan_after']), 1)})
    ind = r['indicators']
    T = YEARS + 1
    taxes_z = r['vat_paid_zibj'] + r['surcharge_zibj'] + r['income_tax_zibj']
    rent = r['loan_principal'] + r['loan_interest']
    years = []
    cum = 0.0
    for t in range(1, T):
        net = r['spot_revenue'][t] + fm[t] + cap[t] - r['opex'][t] - rent[t] - taxes_z[t]
        cum += net
        years.append(dict(year=t, spot=float(r['spot_revenue'][t]), fm=float(fm[t]), capacity=float(cap[t]),
                          opex=float(r['opex'][t]), rent=float(rent[t]), tax=float(taxes_z[t]),
                          replace=float(r['replace_invest'][t]),
                          net=float(net), cum=float(cum), soh_end=float(soh[t]), avg_cap=float(r['avg_cap'][t]),
                          cf_quan_after=float(r['cf_quan_aftertax'][t]), cf_zibj_after=float(r['cf_zibj_aftertax'][t])))
    static = p['capex']['static_wan']
    bi = p['capex'].get('build_interest_wan')
    if bi is None:
        f = p['finance']
        bi = static * f['loan_ratio'] * f['loan_rate'] * f['build_years'] / 2
    ratios = _ratios(r, inp)
    pct = lambda v: None if v is None else round(v * 100, 2)
    rnd = lambda v, n=2: None if v is None else round(float(v), n)
    out = dict(
        static_wan=static, k26=p['capex']['k26'], build_interest_wan=float(bi), dynamic_wan=static + float(bi),
        dynamic_k26=(static + float(bi)) / (p['cap_mwh'] * 100),
        loan_wan=float(r['loan_amount']), equity_wan=static - float(r['loan_amount']),
        cost_items_wan={k: float(v) for k, v in r['cost_items'].items()},
        lp=lp, soh_end_10=s10,
        spot_yr1={k: (float(v) if isinstance(v, (int, float, np.floating)) else v) for k, v in sp1.items()},
        fm_yr1_wan=float(fm[1]), capacity_yr1_wan=float(cap[1]), capacity_base_wan=capacity_base_wan(p),
        total_yr1_wan=float(sp1['net_yuan'] / 1e4 + fm[1] + cap[1]),
        opex_yr1_wan=float(r['opex'][1]), opex_out_warranty_wan=float(p['opex']['out_warranty_per_wh'] * p['cap_mwh'] * 100),
        indicators=dict(
            IRR_quan_pre=pct(ind['IRR_quan_pre']), IRR_quan_after=pct(ind['IRR_quan_after']),
            IRR_zibj_pre=pct(ind['IRR_zibj_pre']), IRR_zibj_after=pct(ind['IRR_zibj_after']),
            PB_quan_pre=rnd(ind['PB_quan_pre']), PB_quan_after=rnd(ind['PB_quan_after']),
            PB_zibj_pre=rnd(ind['PB_zibj_pre']), PB_zibj_after=rnd(ind['PB_zibj_after']),
            NPV_quan_after=rnd(ind['NPV_quan_after'], 1), NPV_zibj_after=rnd(ind['NPV_zibj_after'], 1),
            NPV_quan_pre=rnd(ind['NPV_quan_pre'], 1), NPV_zibj_pre=rnd(ind['NPV_zibj_pre'], 1),
            ROI=pct(ratios['ROI']), ROA=pct(ratios['ROA']), ROE=pct(ratios['ROE'])),
        years=years,
    )
    if tp:
        t_out = {'applied': tp['applied'], 'skipped': tp['skipped'], 'notes': tp['notes'], 'cod_year': tp['cod_year'],
                 'version': tp['version'], 'rates': [float(x) for x in (p['finance'].get('income_tax_rates') or [])]}
        if r0 is not None:
            i0 = r0['indicators']
            t_out['no_incentive'] = dict(IRR_quan_after=pct(i0['IRR_quan_after']), IRR_zibj_after=pct(i0['IRR_zibj_after']),
                                         NPV_quan_after=rnd(i0['NPV_quan_after'], 1), NPV_zibj_after=rnd(i0['NPV_zibj_after'], 1),
                                         PB_quan_after=rnd(i0['PB_quan_after']), PB_zibj_after=rnd(i0['PB_zibj_after']))
            t_out['income_tax_years'] = [dict(year=t, rate=float(p['finance']['income_tax_rates'][t]) if t < len(p['finance']['income_tax_rates']) else None,
                                              with_wan=float(r['income_tax_zibj'][t]), without_wan=float(r0['income_tax_zibj'][t]))
                                         for t in range(1, T)]
        if var:
            t_out['variants'] = var
        out['tax'] = t_out
    ca = capacity_assess(p, cap)
    if ca:
        out['capacity_assess'] = ca
    return out


# ───────────────────────────── 敏感性 / 情景 ─────────────────────────────
def sensitivity(p: dict, lp: dict, s: dict) -> dict:
    c0 = lp['cycles']
    base_c = round(c0)
    if s.get('cycles_offsets'):                     # 相对基准的偏移（徐水样例：−23,−19,−13,−8,−3,0,+5,+10,+15）
        cyc = [base_c + int(d) for d in s['cycles_offsets']]
    else:
        cyc = [base_c + s['cycles_step'] * k for k in range(-s['cyc_down'], s['cyc_up'] + 1)]
    k0 = round(p['capex']['k26'], 3)
    ks = [round(k0 + s['k26_step'] * k, 3) for k in range(-s['k_down'], s['k_up'] + 1)]
    irr, pb = [], []
    for k in ks:
        ri, rp = [], []
        for c in cyc:
            q = copy.deepcopy(p)
            q['capex']['static_wan'] = k * p['cap_mwh'] * 100
            q['capex']['k26'] = k
            if q['capex'].get('items_wan'):            # 造价变动按主设备增减（样例敏感性表里主设备列同步变化）
                it = dict(q['capex']['items_wan'])
                it['main_equipment'] = float(it.get('main_equipment') or 0) + (k - p['capex']['k26']) * p['cap_mwh'] * 100
                q['capex']['items_wan'] = it
            l2 = dict(lp, cycles=c * c0 / base_c if base_c else c)   # 网格写整数次，计算按基准比例
            ind = evaluate(q, l2)['indicators']
            ri.append(ind['IRR_quan_after']); rp.append(ind['PB_quan_after'])
        irr.append(ri); pb.append(rp)
    main = None
    if p['capex'].get('items_wan'):
        main = [round(float(p['capex']['items_wan'].get('main_equipment') or 0) + (k - p['capex']['k26']) * p['cap_mwh'] * 100)
                for k in ks]
    return dict(cycles=cyc, k26=ks, irr_quan_after=irr, pb_quan_after=pb, main_equipment_wan=main,
                base_cycles=base_c, base_k26=k0)


def default_scenarios(p: dict) -> list[dict]:
    """照安福投决样例的三种情景：① 基准；② 取消调频耦合折减；③ 容量电价换顶峰时长。"""
    cap = p['capacity']
    parts = ['现货收益'] + (['调频'] if (p['fm'].get('list_wan') or p['fm'].get('yr1_wan')) else [])
    if cap['mode'] == 'formula':
        parts.append(f"容量电价({cap['peak_hours']:g}小时)")
    elif cap.get('fixed_wan') or cap.get('list_wan'):
        parts.append('容量补偿')
    sc = [{'label': '+'.join(parts), 'overrides': {}}]
    if p['spot']['coupling'] < 1:
        sc.append({'label': f"①+现货（取消调频耦合{(1 - p['spot']['coupling']) * 100:.0f}%折扣）", 'overrides': {'spot': {'coupling': 1.0}}})
    if cap['mode'] == 'formula':
        alt = 4.0 if cap['peak_hours'] != 4 else 6.0
        sc.append({'label': f'①+容量电价（{alt:g}小时）', 'overrides': {'capacity': {'peak_hours': alt}}})
    return sc


def scenarios(p: dict, lp: dict, lst: list | None = None) -> list[dict]:
    lst = lst or p.get('scenarios') or default_scenarios(p)
    out = []
    for s in lst:
        q = deep_merge(p, s.get('overrides') or {})
        q = normalize(q)
        e = evaluate(q, lp)
        out.append(dict(label=s['label'], desc=s.get('desc'), basis=s.get('basis'), base=bool(s.get('base')),
                        spot=e['spot_yr1']['net_yuan'] / 1e4, capacity=e['capacity_yr1_wan'],
                        fm=e['fm_yr1_wan'], total=e['total_yr1_wan'],
                        pb=e['indicators']['PB_quan_after'], irr=e['indicators']['IRR_quan_after'],
                        irr_zibj=e['indicators']['IRR_zibj_after'],
                        fm_list=[y['fm'] for y in e['years'][:10]]))
    return out


def run(params: dict, lp: dict) -> dict:
    p = normalize(params)
    base = evaluate(p, lp)
    base['sens_lixiang'] = sensitivity(p, lp, p['sensitivity']['lixiang'])
    base['sens_touzi'] = sensitivity(p, lp, p['sensitivity']['touzi'])
    base['sens_xs'] = sensitivity(p, lp, p['sensitivity']['xushui'])
    base['scenarios'] = scenarios(p, lp)
    if p['fm'].get('pool'):
        base['fm_pool'] = fm_pool(p['fm']['pool'])
    rk = p.get('risk') or {}
    base['risk_fm'] = scenarios(p, lp, rk['fm_scenarios']) if rk.get('fm_scenarios') else None
    base['risk_assume'] = scenarios(p, lp, rk['assumption_scenarios']) if rk.get('assumption_scenarios') else None
    base['params'] = p
    return base
