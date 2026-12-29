# -*- coding: utf-8 -*-
"""绿电直连 · 业主自投·自发自用降本 定容 CLI (2026-06)

用法:
    python run_self_invest.py <标准输入.xlsx> [out_dir]

定位: 取代"IRR=8% 联合反求容量+绿电价"。业主自投场景没有绿电售价/结算,
模型完全不考虑绿电结算, 只考虑用户降本:

    目标 = 最小化 [下网电成本 + 容量电费(需量,可削峰) + 新建电源年化造价 − 余电上网收入]

  - 下网电价 = 标准输入"负荷下网电价" = 到户综合价(含全栈), 直接用不叠费.
  - 余电上网 = 节点价 (算降本).
  - 其余政策约束(消纳/上网上限/渗透/铁律)全与绿电直供模式共用, 不变.

产出:
  - 最优容量配比 (风/光/储)
  - 最优调度 (8760 逐时)
  - 等效电价: 基线 / 自投后 / 降幅
  - 新建电源后税经济性 (全投资/资本金 IRR/NPV/动态回收期, gd_finance)
  - 边界条件清单

定容用 CRF 简单年化 (税近似均匀作用, 不改 argmin);
经济性报告走 gd_finance 后税 (投资 vs 年降本额, 含所得税/折旧抵税/贷款/残值).

输出: out_dir/standard_selfinvest_result.json + standard_selfinvest_hourly.csv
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
from run_size_reverse import _apply_finance_cfg, _precheck_green_feasible   # noqa: E402


def attach_self_invest_finance(res: dict, params: dict) -> dict:
    """给 case7 结果挂 等效电价(基线/自投后/降幅) + 后税经济性(年降本额做收益)."""
    rb = res.get('revenue_breakdown') or {}
    capex_wan = float(res.get('总投资(万元)', 0) or 0)
    saving_wan = float(rb.get('年降本额(万元/年)', 0) or 0)
    batt_capex_wan = float(rb.get('储能投资(万元)', 0) or 0)
    load_gwh = float(rb.get('总负荷(GWh)', 0) or 0)
    load_kwh = load_gwh * 1e6
    if capex_wan <= 0 or load_kwh <= 0:
        return res

    # ── 新建电源后税等额年化成本 (万元/年) ──
    src_lev_wan = gd_finance.after_tax_levelized_cost(
        capex_wan,
        income_tax=params.get('income_tax', 0.25),
        discount=params.get('discount_rate', 0.06),
        years=int(params.get('project_years', 20)),
        om_rate=params.get('om_rate', 0.02),
        deprec_years=int(params.get('deprec_years', 15)),
        residual_rate=params.get('residual_rate', 0.05),
    )

    # ── 等效电价 (元/kWh) ──
    baseline_cost_wan = float(rb.get('基线总成本(万元/年)', 0) or 0)
    proj_opcost_wan   = float(rb.get('自投运营成本(万元/年)', 0) or 0)  # 电费侧(下网+容量−上网)
    base_price = baseline_cost_wan * 1e4 / load_kwh
    self_total_wan = proj_opcost_wan + src_lev_wan         # 电费侧 + 新建电源后税年化
    self_price = self_total_wan * 1e4 / load_kwh
    drop = base_price - self_price

    res['等效电价'] = {
        '基线等效电价(元/kWh)':   round(base_price, 4),
        '自投后等效电价(元/kWh)': round(self_price, 4),
        '自投后等效电价_raw':     self_price,   # 不舍入, 供边际拐点定容(避免4位舍入把边际量化成台阶)
        '降幅(元/kWh)':           round(drop, 4),
        '降幅(%)':                round(drop / base_price * 100, 2) if base_price > 0 else 0.0,
        '新建电源后税年化(万元/年)': round(src_lev_wan, 1),
        '自投后总成本(万元/年)':   round(self_total_wan, 1),
    }

    # ── 度电平准化电价 LCOE (卡全投资后税 IRR = 目标, 默认8%; 含风光储全投资+所有成本) ──
    pv_used_gwh   = float(rb.get('光伏实际利用(GWh)', 0) or 0)
    wind_used_gwh = float(rb.get('风电实际利用(GWh)', 0) or 0)
    green_gen_kwh = (pv_used_gwh + wind_used_gwh) * 1e6     # 年绿电发电利用量
    _tgt = params.get('lcoe_target_irr', 0.08)             # 卡的全投资 IRR (默认8%)
    lcoe = gd_finance.breakeven_unit_price(
        capex_wan, green_gen_kwh,
        income_tax=params.get('income_tax', 0.25),
        discount=_tgt,
        years=int(params.get('project_years', 20)),
        om_rate=params.get('om_rate', 0.02),
        deprec_years=int(params.get('deprec_years', 15)),
        residual_rate=params.get('residual_rate', 0.05),
        fixed_annual_wan=params.get('FIXED_ANNUAL_COST', 0.0),
    )
    if lcoe is not None:
        # 对比口径: 到户网购"电量均价" (负荷加权, 不含固定容量费), 才与 LCOE(度电)可比
        base_grid_wan = float(rb.get('基线下网电费(万元/年)', 0) or 0)
        retail_avg = base_grid_wan * 1e4 / load_kwh if load_kwh > 0 else 0.0
        res['等效电价']['度电平准化电价(元/kWh)'] = round(lcoe, 4)
        res['等效电价']['平准化口径'] = f'全投资后税IRR={_tgt*100:.1f}%, 含风光储全投资+运维+固定成本+税'
        res['等效电价']['平准化_年发电(GWh)'] = round(green_gen_kwh / 1e6, 2)
        res['等效电价']['到户电量均价(元/kWh)'] = round(retail_avg, 4)
        res['等效电价']['度电净省(到户−平准化)'] = round(retail_avg - lcoe, 4)

    # ── 新建电源后税经济性 (年降本额做毛收益) ──
    fin = gd_finance.evaluate(
        capex_wan, saving_wan, batt_capex_wan,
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
        batt_replace_deprec_years=int(params.get('batt_replace_deprec_years', 0) or 0),
        fixed_annual_wan=params.get('FIXED_ANNUAL_COST', 0.0),
    )
    # 经评后税: 保留 全投资/资本金 IRR + NPV + 回收期 (IRR 看回报率, LCOE 看度电成本, 互补).
    res['经评后税'] = fin
    # 顶层 IRR(%) 是 case7 优化器的税前 saving-IRR, 与后税口径不同, 抹掉避免混淆;
    # 真正的回报率用 经评后税 里的 全投资/资本金后税 IRR.
    res.pop('IRR(%)', None)
    # ── 逐年现金流拆分 ──
    res['现金流拆分'] = gd_finance.cashflow_table(
        capex_wan, saving_wan, batt_capex_wan,
        income_tax=params.get('income_tax', 0.25),
        discount=params.get('discount_rate', 0.06),
        years=int(params.get('project_years', 20)),
        om_rate=params.get('om_rate', 0.02),
        loan_ratio=params.get('loan_ratio', 0.70),
        loan_rate=params.get('loan_rate', 0.05),
        loan_years=int(params.get('loan_years', 15)),
        deprec_years=int(params.get('deprec_years', 15)),
        residual_rate=params.get('residual_rate', 0.05),
        batt_replace_year=int(params.get('batt_replace_year', 0)),
        batt_replace_deprec_years=int(params.get('batt_replace_deprec_years', 0) or 0),
        fixed_annual_wan=params.get('FIXED_ANNUAL_COST', 0.0),
    )
    return res


def _pb_of(data, params, assets, cb_kwh, callback):
    """锁定储能=cb_kwh 跑 case7, 返回 (全投资后税PB, 结果). PB 随储能递减."""
    a2 = {k: dict(v) for k, v in assets.items()}
    a2['batt']['min'] = float(cb_kwh); a2['batt']['max'] = float(cb_kwh)
    r = GreenDirectOptimizer(params, data, callback=lambda m: None).run(case_id=7, assets_config=a2)
    if r.get('状态') != 'Optimal':
        return None, None
    attach_self_invest_finance(r, params)
    return r['经评后税'].get('全投资PB年'), r


def solve_payback_storage(data, params, assets, target_pb=10.0, callback=print,
                          max_iter=24, prec_kwh=100.0):
    """二分储能容量, 使全投资后税动态回收期 = target_pb (年). PB 随储能单调递减.

    精细收敛到 prec_kwh (默认 0.1MWh), 给出几点几MWh 的精确配比.
    返回命中目标的 case7 结果 (含等效电价/经评/现金流拆分). 风光按其上下界(锁定则固定).
    """
    lo = float(assets['batt']['min']); hi = float(assets['batt']['max'])
    callback(f"卡回收期定容: 目标全投资后税PB={target_pb}年, 储能搜索区间 "
             f"[{lo/1e3:.1f}, {hi/1e3:.1f}]MWh, 精度 {prec_kwh/1e3:.2f}MWh")
    pb_lo, r_lo = _pb_of(data, params, assets, lo, callback)   # 小储能 → PB 大
    pb_hi, r_hi = _pb_of(data, params, assets, hi, callback)   # 大储能 → PB 小
    # 边界判定: 目标落在区间外
    if pb_lo is not None and pb_lo <= target_pb:
        callback(f"  最小储能 {lo/1e3:.1f}MWh 的 PB={pb_lo} 已≤目标 → 取最小储能")
        return r_lo
    if pb_hi is not None and pb_hi >= target_pb:
        callback(f"  最大储能 {hi/1e3:.1f}MWh 的 PB={pb_hi} 仍≥目标 → 取最大储能")
        return r_hi
    best = r_hi
    for it in range(max_iter):
        if (hi - lo) < prec_kwh:      # 收敛到储能精度即止 (不靠 PB 容差, 避免停在整数)
            break
        mid = (lo + hi) / 2.0
        pb, r = _pb_of(data, params, assets, mid, callback)
        if pb is None:
            lo = mid; continue
        best = r
        callback(f"  iter{it}: 储能 {mid/1e3:.3f}MWh → 全投资后税PB={pb}年")
        if pb > target_pb:            # PB 偏大 → 加储能(降PB)
            lo = mid
        else:                         # PB 偏小 → 减储能
            hi = mid
    callback(f"  收敛: 储能 {best.get('储能容量(kWh)', 0)/1e3:.2f}MWh, "
             f"全投资后税PB={(best.get('经评后税') or {}).get('全投资PB年')}年")
    return best


def run(xlsx_path: str, out_dir: str = None, callback=print,
        target_payback: float = None, finance_cfg: dict = None) -> dict:
    """业主自投定容. target_payback 给定(如10年)→ 二分储能配比卡全投资后税回收期;
    否则按 case7 后税成本最优定容.
    finance_cfg: 经评模块边界条件覆盖(造价/融资/运维/单一制/降申报需量/交直流分开/省份负荷率等),
        与 standard-size-reverse 共用同一套 _apply_finance_cfg, 键见 run_size_reverse._apply_finance_cfg。"""
    data, params, assets = load_standard_input(xlsx_path)

    # 经评模块边界条件 (造价 override 必须在扫描前, 才能反映到定容)
    _apply_finance_cfg(params, finance_cfg, callback)

    # 绿电直连结算铁律: 买卖逐时互斥 + 满足负荷后余电才上网 (默认开, 可经评关); 与 size-reverse 对齐.
    params['no_simul_import_export'] = bool((finance_cfg or {}).get('no_simul_import_export', True))
    callback(f"  [经评] 买卖互斥(绿电优先自用): {'开' if params['no_simul_import_export'] else '关'}")

    # env 覆盖政策约束 (与 run_standard 一致)
    for env_key, p_key in (('TARGET_GREEN_RATIO', 'TARGET_GREEN_RATIO'),
                           ('ABSORPTION_RATIO',   'absorption_ratio'),
                           ('EXPORT_LIMIT_RATIO', 'EXPORT_LIMIT_RATIO')):
        v = os.environ.get(env_key)
        if v not in (None, ''):
            params[p_key] = float(v)

    # 到户电价组成四项: 经评未传则回落到标准输入文件的 1192 费用(键名不同, 见 run_size_reverse 同段注释)
    for _dst, _src in (('td_price', 'PRICE_TD_VOL'), ('gov_fund', 'GOV_FUND_FEE'),
                       ('sys_op_fee', 'SYS_OPS_FEE'), ('line_loss', 'LINE_LOSS_FEE')):
        if params.get(_dst) is None and params.get(_src) is not None:
            params[_dst] = float(params[_src])

    _precheck_green_feasible(data, params, assets, callback)   # 不可行(渗透够不到)→ 秒报错, 不空转

    callback(summarize(data, params, assets))
    callback(f"政策约束: 绿电渗透={params.get('TARGET_GREEN_RATIO', 0)} "
             f"消纳下限={params.get('absorption_ratio', 0.60)} "
             f"上网上限={params.get('EXPORT_LIMIT_RATIO', 0.20)} | "
             f"固定容量费={'含' if params.get('cap_fixed_on_transformer', True) else '不含'}")

    if target_payback is not None and target_payback > 0:
        _N = float(target_payback)
        # 先试【内生】(一次 LP, 快): min总投资 s.t. PB≤N. PB<折旧年限且盈利时精确.
        params['target_payback'] = _N
        res = GreenDirectOptimizer(params, data, callback=lambda m: None).run(
            case_id=7, assets_config=assets)
        params.pop('target_payback', None)   # 回退二分不能带它
        ok = False
        if res.get('状态') == 'Optimal':
            attach_self_invest_finance(res, params)
            pb = (res.get('经评后税') or {}).get('全投资PB年')
            if pb is not None and abs(pb - _N) < 0.3:
                callback(f"内生卡回收期(一次LP): 储能 {res['储能容量(kWh)']/1e3:.2f}MWh, "
                         f"全投资后税PB={pb}年")
                ok = True
            else:
                callback(f"内生 PB={pb} 偏离目标{_N}(可能 N≥折旧年限/封顶/亏损) → 回退二分法")
        else:
            callback(f"内生不可行({res.get('状态')}) → 回退二分法")
        if not ok:
            res = solve_payback_storage(data, params, assets, target_pb=_N, callback=callback)
        if res is None or res.get('状态') != 'Optimal':
            callback("卡回收期定容失败"); return res or {'状态': 'Infeasible'}
    else:
        opt = GreenDirectOptimizer(params, data, callback=lambda m: None)
        res = opt.run(case_id=7, assets_config=assets)
        if res.get('状态') != 'Optimal':
            callback(f"求解失败: {res.get('状态')} {res.get('error', '')}")
            return res
        attach_self_invest_finance(res, params)

    # 摘要打印
    def g(k, d=0): return res.get(k, d)
    rb = res.get('revenue_breakdown') or {}
    ev = res.get('等效电价') or {}
    fin = res.get('经评后税') or {}
    callback("─" * 64)
    callback(f"  情景: {CASE_NAMES.get(7)}")
    callback(f"  风/光/储 : {g('风电容量(kW)')/1e3:.1f} / {g('光伏容量(kW)')/1e3:.1f} MW / "
             f"{g('储能容量(kWh)')/1e3:.1f} MWh")
    callback(f"  申报需量 : {rb.get('自投后申报需量(kW)', 0)/1e3:.1f} MW "
             f"(基线峰值 {rb.get('基线峰值需量(kW)', 0)/1e3:.1f} MW)")
    callback(f"  消纳率   : {g('消纳率(%)'):.2f} %   弃光率 {g('弃光率(%)'):.2f} %")
    callback(f"  总投资   : {g('总投资(万元)'):.0f} 万元")
    callback("  ── 年降本 (万元/年) ──")
    callback(f"  自用避免电费 {rb.get('自用避免电费(万元/年)',0):.0f} + "
             f"容量费节省 {rb.get('容量费节省(万元/年)',0):.0f} + "
             f"余电上网 {rb.get('余电上网收入(万元/年)',0):.0f} = "
             f"年降本 {rb.get('年降本额(万元/年)',0):.0f}")
    callback("  ── 等效电价 (元/kWh) ──")
    callback(f"  基线 {ev.get('基线等效电价(元/kWh)')}  →  自投后 {ev.get('自投后等效电价(元/kWh)')}  "
             f"降幅 {ev.get('降幅(元/kWh)')} ({ev.get('降幅(%)')}%)")
    if ev.get('度电平准化电价(元/kWh)') is not None:
        callback(f"  度电平准化电价(LCOE) {ev.get('度电平准化电价(元/kWh)')} 元/kWh  [{ev.get('平准化口径')}]")
        callback(f"  vs 到户电量均价 {ev.get('到户电量均价(元/kWh)')}  →  度电净省 {ev.get('度电净省(到户−平准化)')}")
    if fin and not fin.get('error'):
        callback("  ── 新建电源后税经济性 (PB: 静态/动态@折现) ──")
        callback(f"  全投资: IRR {fin.get('全投资IRR%') or float('nan'):.2f}%  NPV {fin.get('全投资NPV万',0):.0f}万  "
                 f"PB {fin.get('全投资静态PB年')}/{fin.get('全投资PB年')}年")
        callback(f"  资本金: IRR {fin.get('资本金IRR%') or float('nan'):.2f}%  NPV {fin.get('资本金NPV万',0):.0f}万  "
                 f"PB {fin.get('资本金静态PB年')}/{fin.get('资本金PB年')}年 (杠杆70%→本金小、回收快)")
    _siv = res.get('revenue_breakdown', {})
    callback(f"  储能下网充电量 {_siv.get('储能下网充电量(GWh)', 0)} GWh (应0=储能全由风光充)")
    callback("─" * 64)

    # 现金流拆分摘要打印
    cf = res.get('现金流拆分') or []
    if cf:
        callback("  ── 现金流拆分 (万元, 摘录) ──")
        callback(f"  期初投资 {cf[0]['全投资税后CF']}; 首年税后CF {cf[1]['全投资税后CF']} "
                 f"(毛降本{cf[1]['毛降本']}-运维{cf[1]['运维']}-所得税{cf[1]['所得税']})")
    callback("─" * 64)

    if out_dir:
        out = Path(out_dir); out.mkdir(parents=True, exist_ok=True)
        slim = {k: v for k, v in res.items()
                if k not in ('logs', '现金流拆分') and not isinstance(v, (list,))}
        for key in ('revenue_breakdown', '等效电价', '经评后税'):
            if isinstance(res.get(key), dict):
                slim[key] = res[key]
        slim['现金流拆分'] = res.get('现金流拆分')
        (out / 'standard_selfinvest_result.json').write_text(
            json.dumps(slim, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        hl = (res.get('logs') or {}).get('hourly')
        if hl is not None and hasattr(hl, 'to_csv'):
            try:
                hl.to_csv(out / 'standard_selfinvest_hourly.csv', encoding='utf-8-sig')
            except Exception:
                pass
        # 现金流拆分 CSV
        if cf:
            try:
                import pandas as _pd
                _pd.DataFrame(cf).to_csv(out / 'standard_selfinvest_cashflow.csv',
                                         index=False, encoding='utf-8-sig')
            except Exception:
                pass
        callback(f"  → 已写 {out}/standard_selfinvest_result.json")
    return res


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__); sys.exit(1)
    _tpb = float(sys.argv[3]) if len(sys.argv) > 3 else None
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None, target_payback=_tpb)
