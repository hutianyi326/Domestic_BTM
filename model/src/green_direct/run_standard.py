# -*- coding: utf-8 -*-
"""绿电直连 · 标准输入定容 CLI (2026-06)

用法:
    python run_standard.py <标准输入.xlsx> [out_dir]

读「绿电直连标准输入.xlsx」(时序 + 参数表) → GreenDirectOptimizer(case_id=7)
三价最大化年利润 + 政策约束(消纳 + 上网上限), 储能 c 值=储能效率(P=c×E).

可选 env 覆盖政策约束:
    TARGET_GREEN_RATIO   绿电渗透下限 (默认 0 = 关)
    ABSORPTION_RATIO     消纳下限     (默认 0.60)
    EXPORT_LIMIT_RATIO   上网上限     (默认 0.20)

输出: out_dir/standard_result.json + standard_hourly.csv
"""
from __future__ import annotations
import os
import sys
import json
from pathlib import Path

_PKG = Path(__file__).parent
sys.path.insert(0, str(_PKG))

from core.standard_io import load_standard_input, summarize     # noqa: E402
from core.optimizer import GreenDirectOptimizer, CASE_NAMES     # noqa: E402
from core import gd_finance                                     # noqa: E402


def attach_gd_finance(res: dict, params: dict) -> dict:
    """把 gd_finance 后税经评 (全投资/资本金 IRR/NPV/PB) 挂到 res['经评后税'].

    入参:
      capex      = res['总投资(万元)']
      gross_rev  = res['revenue_breakdown']['运营净收益(万元/年)']  (毛运营收益, om 由 gd_finance 内部扣)
      batt_capex = res['revenue_breakdown']['储能投资(万元)']        (换电池年用)
    税/折旧/贷款/残值/换电池 参数来自 params (standard_io 已注入, 缺省兜底).
    """
    rb = res.get('revenue_breakdown') or {}
    capex_wan = float(res.get('总投资(万元)', 0) or 0)
    gross_rev_wan = float(rb.get('运营净收益(万元/年)', 0) or 0)
    batt_capex_wan = float(rb.get('储能投资(万元)', 0) or 0)
    if capex_wan <= 0:
        return res

    fin = gd_finance.evaluate(
        capex_wan, gross_rev_wan, batt_capex_wan,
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
    res['经评后税'] = fin
    return res


def run(xlsx_path: str, out_dir: str = None, callback=print) -> dict:
    data, params, assets = load_standard_input(xlsx_path)

    # env 覆盖政策约束
    for env_key, p_key in (('TARGET_GREEN_RATIO', 'TARGET_GREEN_RATIO'),
                           ('ABSORPTION_RATIO',   'absorption_ratio'),
                           ('EXPORT_LIMIT_RATIO', 'EXPORT_LIMIT_RATIO')):
        v = os.environ.get(env_key)
        if v not in (None, ''):
            params[p_key] = float(v)

    callback(summarize(data, params, assets))
    callback(f"政策约束: 绿电渗透={params.get('TARGET_GREEN_RATIO', 0)} "
             f"消纳下限={params.get('absorption_ratio', 0.60)} "
             f"上网上限={params.get('EXPORT_LIMIT_RATIO', 0.20)}")

    opt = GreenDirectOptimizer(params, data, callback=lambda m: None)
    res = opt.run(case_id=5, assets_config=assets)

    if res.get('状态') != 'Optimal':
        callback(f"求解失败: {res.get('状态')} {res.get('error', '')}")
        return res

    stages = res.get('两阶段优化')
    if stages:
        callback(f"  售电公司目标值(元): {stages['一阶段项目目标值(元)']:,.2f} → "
                 f"{stages['二阶段项目目标值(元)']:,.2f}；"
                 f"工厂增量节费 {stages['工厂增量节费(元)']/10000:,.2f} 万元")
    # 后税经评 (税/折旧/贷款/残值/换电池) → res['经评后税']
    attach_gd_finance(res, params)

    # 摘要打印
    def g(k, d=0): return res.get(k, d)
    callback("─" * 60)
    callback(f"  情景: {CASE_NAMES.get(5)} (纯绿电直供)")
    callback(f"  风电容量 : {g('风电容量(kW)')/1e3:8.1f} MW")
    callback(f"  光伏容量 : {g('光伏容量(kW)')/1e3:8.1f} MW")
    callback(f"  储能容量 : {g('储能容量(kWh)')/1e3:8.1f} MWh "
             f"(功率 {g('储能容量(kWh)')*params['discharge_limit']/1e3:.1f} MW, "
             f"{1/params['discharge_limit']:.0f}h)")
    callback(f"  申报需量 : {g('申报需量(kW)')/1e3:8.1f} MW")
    callback(f"  消纳率   : {g('消纳率(%)'):8.2f} %")
    callback(f"  弃光率   : {g('弃光率(%)'):8.2f} %")
    callback(f"  总投资   : {g('总投资(万元)'):8.0f} 万元")
    callback(f"  税前NPV  : {g('NPV(万元)'):8.0f} 万元")
    callback(f"  税前IRR  : {g('IRR(%)'):8.2f} %")
    _fin = res.get('经评后税') or {}
    if _fin and not _fin.get('error'):
        callback("  ── 后税经评 (税/折旧/贷款/残值) ──")
        callback(f"  全投资IRR: {_fin.get('全投资IRR%') or float('nan'):8.2f} %   "
                 f"NPV {_fin.get('全投资NPV万', 0):.0f} 万   PB {_fin.get('全投资PB年')} 年")
        callback(f"  资本金IRR: {_fin.get('资本金IRR%') or float('nan'):8.2f} %   "
                 f"NPV {_fin.get('资本金NPV万', 0):.0f} 万   PB {_fin.get('资本金PB年')} 年")
    callback("─" * 60)

    if out_dir:
        out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
        # 结果 json (剔除大数组, 但保留 revenue_breakdown: 省电费/绿电收益明细)
        slim = {k: v for k, v in res.items()
                if k not in ('logs',) and not isinstance(v, (list,))}
        if isinstance(res.get('revenue_breakdown'), dict):
            slim['revenue_breakdown'] = res['revenue_breakdown']
        (out / 'standard_result.json').write_text(
            json.dumps(slim, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        # 逐时 log (在 res['logs']['hourly'])
        hl = (res.get('logs') or {}).get('hourly')
        if hl is not None and hasattr(hl, 'to_csv'):
            try:
                hl.to_csv(out / 'standard_hourly.csv', encoding='utf-8-sig')
            except Exception:
                pass
        callback(f"  → 已写 {out}/standard_result.json")
    return res


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
