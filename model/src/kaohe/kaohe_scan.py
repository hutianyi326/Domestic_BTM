# -*- coding: utf-8 -*-
"""考核感知定容扫描 —— 定容逻辑沿用主工程, 收益口径增加"减免考核"

F 首年收益 (元):
    F = (PL − 杂费) × 捕获率 × 分成 × 折算
      + 减免考核 × 减免捕获率 × 分成 × 折算            ← 新增项
      + 容量电价 × 折算

  减免捕获率默认 1.0: 减免来自物理响应(实时抵消偏差), 不依赖日前价格预测,
  因此不应被电能量的"捕获率(0.8~0.9)"打折; 需保守时可显式下调.

NPV/IRR/回收期、8/10/15 年造价反求 直接复用同目录 npv.py。
"""
import os
import sys
import time
import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_HERE, '..', 'src')
for p in (_SRC, _HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import data_adapter as DA
import kaohe_lp as KL


def f_formula(pl_yuan, kaohe_saving_yuan, dis_kwh,
              misc_fee=0.0, capture=0.90, share=1.0, conv=1.0,
              kaohe_capture=1.0, capacity_revenue_yr=0.0):
    misc = misc_fee * dis_kwh
    return ((pl_yuan - misc) * capture * share * conv
            + kaohe_saving_yuan * kaohe_capture * share * conv
            + capacity_revenue_yr * conv)


def scan(file_path, cap_grid_mwh, dur=2.0, mode='joint',
         threshold=0.20, DOD=0.95, chg_eff=0.92, dis_eff=0.92,
         block_curt=True, allow_chg_curt=True, allow_chg_nonc=True,
         daily_one_cycle=False, curt_threshold=0.10,
         inject_max_ratio=1.1,
         capture=0.90, kaohe_capture=1.0, share=1.0, conv=1.0,
         misc_fee=0.0, capacity_revenue_yr=0.0, k26=0.70,
         power_fee_threshold_mw=5.0, power_fee_wan=100.0,
         cm=None, use_gamma=True, drop_ratio=0.08,
         exempt_curt=True, exempt_drop=True,
         aux_only_when_no_gen=False, aux_force_storage=False,
         plan_col=None, plan_lag_slots=2, station_cap_kw=None,
         window_start_hour=9, require_15min=True, verbose=True,
         also_pure=True):
    """对 cap_grid 每个容量点跑考核感知 LP, 返回 DataFrame"""
    if verbose:
        print(f"[数据] {os.path.basename(file_path)}")
    data = DA.load(file_path, plan_col=plan_col, plan_lag_slots=plan_lag_slots,
                   station_cap_kw=station_cap_kw,
                   window_start_hour=window_start_hour, verbose=verbose)
    DA.check_resolution(data, require_15min=require_15min)
    yr_factor = 365.0 / max(len(data['windows']), 1)

    rows = []
    for cap_mwh in cap_grid_mwh:
        t0 = time.time()
        cap_kwh = cap_mwh * 1000.0
        p_kw = cap_kwh / dur
        ctx = KL.Ctx(data, cap_kwh, p_kw, threshold=threshold, curt_threshold=curt_threshold, DOD=DOD,
                     CHG_EFF=chg_eff, DIS_EFF=dis_eff,
                     block_during_curt=block_curt, daily_one_cycle=daily_one_cycle,
                     allow_chg_curt=allow_chg_curt, allow_chg_nonc=allow_chg_nonc,
                     inject_max_ratio=inject_max_ratio, cm=cm, use_gamma=use_gamma,
                     exempt_curt=exempt_curt, exempt_drop=exempt_drop,
                     drop_ratio=drop_ratio,
                     aux_only_when_no_gen=aux_only_when_no_gen,
                     aux_force_storage=aux_force_storage)
        r = KL.run_year(ctx, mode=mode)
        pl = r['annual_arb_yuan'] * yr_factor
        ks = r['kaohe_saving_yuan'] * yr_factor
        dis = r['dis_kwh'] * yr_factor
        F = f_formula(pl, ks, dis, misc_fee, capture, share, conv,
                      kaohe_capture, capacity_revenue_yr)
        row = {
            'cap(MWh)': cap_mwh, 'P(MW)': round(p_kw / 1000, 1), 'dur(h)': dur,
            '年循环': round(r['cycles'] * yr_factor, 1),
            '年放电(MWh)': round(dis / 1000, 0),
            '年充弃电(MWh)': round(r['chg_c_kwh'] * yr_factor / 1000, 0),
            '年充转移电(MWh)': round(r['chg_n_kwh'] * yr_factor / 1000, 0),
            '年化电能量收益(元)': round(pl, 0),
            '基线考核(元)': round(r['baseline_kaohe_yuan'] * yr_factor, 0),
            '残余考核(元)': round(r['residual_kaohe_yuan'] * yr_factor, 0),
            '年化减免考核(元)': round(ks, 0),
            '年化杂费(元)': round(misc_fee * dis, 0),
            '年化容量电价(元)': round(capacity_revenue_yr, 0),
            'F_折算收益(元)': round(F, 0),
        }
        # ── 场站厂用电 (填了「负荷(kW)」才有): 与套利/减免分开列 ──
        #    计入 F 的是【储能增量】= 自用净降本 − 无储基线(没有电池时弃电本来就能直供的部分)
        _F_core = F              # 套利+减免部分, 给 also_pure 对照用(不含厂用电自用)
        if 'aux_load_kwh' in r:
            _gain = r['aux_saving_gain_yuan'] * yr_factor
            row.update({
                '厂用电口径':          r.get('aux_mode', '全时段'),
                '强制场内供应未满足(MWh)': round(r.get('aux_unmet_kwh', 0.0) * yr_factor / 1000, 1),
                '年厂用电量(MWh)':     round(r['aux_load_kwh'] * yr_factor / 1000, 0),
                '弃电直供厂用(MWh)':   round(r['aux_curt_kwh'] * yr_factor / 1000, 0),
                '实发直供厂用(MWh)':   round(r['aux_pv_kwh'] * yr_factor / 1000, 0),
                '储能供厂用(MWh)':     round(r['aux_dis_kwh'] * yr_factor / 1000, 0),
                '电网购电供厂用(MWh)': round(r['aux_grid_kwh'] * yr_factor / 1000, 0),
                '厂用电自供率':        round(r['aux_self_ratio'], 4),
                '年化自用净降本(元)':  round(r['aux_saving_yuan'] * yr_factor, 0),
                '年化自用降本_无储基线(元)': round(r['aux_saving_base_yuan'] * yr_factor, 0),
                '年化自用降本_储能增量(元)': round(_gain, 0),
                '同时充放时段数':      int(r.get('simul_slots', 0)),
            })
            _F_aux = _gain * share                       # 自用降本不打市场捕获率, 只按分成
            row['F_套利与减免部分(元)'] = round(F, 0)
            row['F_自用部分(元)'] = round(_F_aux, 0)
            row['F_折算收益(元)'] = round(F + _F_aux, 0)
            F = F + _F_aux
        # ── 充放加权电价 (参考模型口径) ──
        _se = r['series']; _dis, _cc, _cn = _se['dis'], _se['chg_c'], _se['chg_n']
        _dt = data['dt_hours']; _pd_ = data['price_ess']; _pc = data['price_sell']
        _de = float((_dis * _dt).sum()); _ce = float(((_cc + _cn) * _dt).sum())
        row['充电加权电价'] = round(float((_pc * _cn * _dt).sum()) / _ce, 4) if _ce > 0 else 0.0
        row['放电加权电价'] = round(float((_pd_ * _dis * _dt).sum()) / _de, 4) if _de > 0 else 0.0
        # ── 电量平衡与结算校验 ──
        chg_tot = (r['chg_c_kwh'] + r['chg_n_kwh']) * yr_factor
        rte = chg_eff * dis_eff
        row['放/充比'] = round(dis / chg_tot, 4) if chg_tot > 0 else None
        row['电量平衡(放/充−η²)'] = round(dis / chg_tot - rte, 5) if chg_tot > 0 else None
        avail = float((data['curt'] * data['dt_hours']).sum()) * yr_factor
        row['可用弃电(MWh)'] = round(avail / 1000, 0)
        row['弃电消纳率'] = round(r['chg_c_kwh'] * yr_factor / avail, 3) if avail > 0 else None

        # 功率手续费: P > 阈值 时一次性额外造价 (只和功率有关, 与容量无关)
        p_mw = p_kw / 1000.0
        fee_wan = power_fee_wan if (power_fee_threshold_mw is not None
                                    and p_mw > power_fee_threshold_mw) else 0.0
        capex_wan = k26 * cap_mwh * 100.0 + fee_wan
        k26_eff = capex_wan / (cap_mwh * 100.0) if cap_mwh else k26
        row['功率手续费(万元)'] = fee_wan
        row['CAPEX(万元)'] = round(capex_wan, 1)
        row['K26等效(元/Wh)'] = round(k26_eff, 4)
        if also_pure:
            rp = KL.run_year(ctx, mode='pure')
            pl_p = rp['annual_arb_yuan'] * yr_factor
            F_p = f_formula(pl_p, 0.0, rp['dis_kwh'] * yr_factor, misc_fee,
                            capture, share, conv, kaohe_capture, capacity_revenue_yr)
            row['F_纯套利对照(元)'] = round(F_p, 0)
            # 对照的是"纯套利 vs 套利+减免", 不把厂用电自用算进来(它跟考核减免无关)
            row['减免带来的F增量(元)'] = round(_F_core - F_p, 0)
        rows.append(row)
        if verbose:
            print(f"  cap={cap_mwh:>6.1f}MWh P={row['P(MW)']:>5.1f}MW 循环={row['年循环']:>5.1f} "
                  f"| 套利={pl/1e4:>7.1f}万 减免={ks/1e4:>6.1f}万 "
                  f"(基线{row['基线考核(元)']/1e4:.0f}→残余{row['残余考核(元)']/1e4:.0f}) "
                  f"| F={F/1e4:>7.1f}万 ({time.time()-t0:.0f}s)")
    return pd.DataFrame(rows)


def add_finance(df_scan, dur, k26, mode_key='15y-NO', finance_overrides=None,
                verbose=True):
    """对扫描结果逐行算 NPV/IRR/回收期 (见 npv.py)"""
    from npv import _python_npv_one
    out = []
    for _, r in df_scan.iterrows():
        k = float(r['K26等效(元/Wh)']) if 'K26等效(元/Wh)' in r else k26
        ind = _python_npv_one(float(r['F_折算收益(元)']), float(r['年循环']),
                              float(r['cap(MWh)']), dur, k, mode_key,
                              finance_overrides)
        out.append({
            '全投资NPV(万元)': round((ind['NPV_quan'] or 0), 1),
            '全投资IRR(%)': round((ind['IRR_quan'] or 0) * 100, 2),
            '全投资回收期(年)': round(ind['PB_quan'], 2) if ind['PB_quan'] else None,
            '资本金NPV(万元)': round((ind['NPV_zibj'] or 0), 1),
            '资本金IRR(%)': round((ind['IRR_zibj'] or 0) * 100, 2),
        })
    res = pd.concat([df_scan.reset_index(drop=True), pd.DataFrame(out)], axis=1)
    if verbose:
        best = res.loc[res['全投资NPV(万元)'].idxmax()]
        print(f"\n[定容] NPV 最优: cap={best['cap(MWh)']}MWh  "
              f"NPV={best['全投资NPV(万元)']}万  IRR={best['全投资IRR(%)']}%")
    return res


def capex_backsolve(df_scan, dur, DOD=0.95, rte=0.8464, curt_rate=0.0,
                    finance_overrides=None, years=(8, 10, 15)):
    """对每个容量点反求 8/10/15 年回收期对应的造价 K26 (见 npv.py)"""
    from npv import capex_back
    rows = []
    for _, r in df_scan.iterrows():
        try:
            b = capex_back(f"cap{r['cap(MWh)']}", float(r['cap(MWh)']),
                           float(r['F_折算收益(元)']), float(r['年循环']),
                           dur, DOD, rte, curt_rate)
            rows.append(b if isinstance(b, dict) else {'K26': b})
        except Exception as e:
            rows.append({'err': str(e)[:60]})
    return pd.DataFrame(rows)
