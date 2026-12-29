# -*- coding: utf-8 -*-
"""财务指标与 NPV 平台期 (自 主工程 src/capacity_opt_core.py 内联)

_python_npv_one 依赖同目录 finance_py.py (FinanceInputs / FinanceEngine)。
"""
import numpy as np
import pandas as pd


def _python_npv_one(F_yuan, cycles, cap_mwh, dur, k26, mode_key='15y-NO',
                    finance_overrides=None, return_full=False):
    """用 finance_py 算一个点的 6 指标. 返回 dict (含 NPV/IRR/PB × 全投/资本金)
    finance_overrides: dict, 14 个边界条件字段, None=用 FinanceInputs 默认值
    return_full=True: 额外返回 cashflow 数组 (用于 现金流 sheet 输出)
    mode_key='v342' 走 V3.4.2 经评 (主工程 finance_v342, 2026-10-28 起默认); 考核是风光储, 收入增值税默认 6%"""
    if mode_key == 'v342':
        from finance_v342 import npv_one
        ov = {'revenue_vat': 0.06, **(finance_overrides or {})}
        return npv_one(F_yuan, cycles, cap_mwh, dur, k26, ov, return_full)
    from finance_py import FinanceInputs, ALL_MODES, FinanceEngine
    mode = ALL_MODES[mode_key]
    cap_kwh = cap_mwh * 1000
    p_kw    = cap_kwh / dur
    kwargs = {
        'F_yr0': F_yuan, 'cycles_per_yr': cycles,
        'cap_kwh': cap_kwh, 'p_kw': p_kw, 'K26': k26,
    }
    if finance_overrides:
        kwargs.update(finance_overrides)
    inp = FinanceInputs(**kwargs)
    res = FinanceEngine(inp, mode).calc()
    ind = res.indicators
    out = {
        'NPV_quan': ind.get('NPV_quan_after'),
        'IRR_quan': ind.get('IRR_quan_after'),
        'PB_quan':  ind.get('PB_quan_after'),
        'NPV_zibj': ind.get('NPV_zibj_after'),
        'IRR_zibj': ind.get('IRR_zibj_after'),
        'PB_zibj':  ind.get('PB_zibj_after'),
    }
    if return_full:
        # 年度现金流数组 (跟模板 结果输出-1 B66:G83 区域对应)
        # 单位: 万元. 长度 = 项目年限 + 1 (含建设期 t=0)
        out['cashflows'] = {
            'mode':                  mode_key,
            'years':                 mode.years,
            # 模板"敏感性现金流" 视角:
            #   E 电费收入 = arbitrage_revenue (R12, 含税)
            #   C 经租租金 ≈ −cf_fin_net (R192, 融资净流, 负为偿还本息)
            #   D 运维支出 = opex_total (含税运维, R 表的 H89...)
            # 这里取 finance_py 内已算好的标准 cashflow:
            'arbitrage_revenue':     res.arbitrage_revenue.tolist(),    # R12 电费/套利收入
            'cf_fin_net':            res.cf_fin_net.tolist(),           # R192 融资净 (负 = 还本息)
            'cf_op_inflow':          res.cf_op_inflow.tolist(),         # R186
            'cf_op_outflow_quan':    res.cf_op_outflow_quan.tolist(),   # R188 全投视角运营流出
            'cf_op_outflow_zibj':    res.cf_op_outflow_zibj.tolist(),   # R187 资本金视角
            'cf_inv_net':            res.cf_inv_net.tolist(),           # R189 投资净
            'cf_quan_aftertax':      res.cf_quan_aftertax.tolist(),     # R206 全投税后净 CF
            'cf_quan_cum_aftertax':  res.cf_quan_cum_aftertax.tolist(), # R208
            'cf_zibj_aftertax':      res.cf_zibj_aftertax.tolist(),     # R199 资本金税后净 CF
            'cf_zibj_cum_aftertax':  res.cf_zibj_cum_aftertax.tolist(), # R201
        }
    return out


def plateau(df_scan, col='全投资NPV(万元)', pct=0.95):
    npv_max = df_scan[col].max()
    if npv_max >= 0: th = pct * npv_max
    else:            th = npv_max * (2 - pct)
    plat = df_scan[df_scan[col] >= th]
    if len(plat) == 0:
        plat = df_scan.loc[[df_scan[col].idxmax()]]
    return plat, npv_max, plat['cap(MWh)'].min(), plat['cap(MWh)'].max()


def capex_back(label, cap_mwh, F, cycles, dur, dod, rte, curt_rate,
               template_path, targets=(8, 10, 15), verbose=True,
               engine='excel', finance_mode='15y-NO', finance_overrides=None):
    """造价反求.

    engine='excel'  : 调 capex_solver.compute_capex_batch (xlwings)
    engine='python' : finance_py + scipy.brentq, < 1s/点, 无 Excel 依赖
    """
    if engine == 'python':
        result = _python_capex_back(F, cycles, cap_mwh, dur,
                                    finance_overrides=finance_overrides,
                                     targets=targets, mode_key=finance_mode)
        if verbose:
            for tgt in targets:
                col = f'造价_{tgt}年(元/Wh)'
                v = result.get(col)
                if v is not None and not pd.isna(v):
                    print(f'    {tgt:>2}年回收 → {v:.4f} 元/Wh  '
                          f'总造价上限 {v*cap_mwh*100:,.0f} 万元')
                else:
                    print(f'    {tgt:>2}年回收 → 不可达')
        # 返回 DataFrame 保持兼容
        df = pd.DataFrame([{'label': label, **result}])
        return df

    # ── engine='excel' ──
    from capex_solver import compute_capex_batch
    cap_kwh = cap_mwh * 1000; p_kw = cap_kwh / dur
    sc = [{'label': label, 'charge_price': 0.0, 'discharge_price': 0.0,
           'cycles': cycles, 'F': F}]
    # 临时副本写到系统 tempdir, 避免脏 data/ 目录
    import tempfile
    tmp = os.path.join(tempfile.gettempdir(),
          f'_cx_{os.getpid()}_{int(time.time()*1000)%100000}.xlsm')
    shutil.copy2(template_path, tmp)
    try:
        df = compute_capex_batch(
            sc, cap_kwh=cap_kwh, p_kw=p_kw,
            targets=targets, template_path=tmp,
            curt_rate=curt_rate, DOD=dod, RTE=rte,
            sys_opex_per_kwh_dis=0.0,
            visible=False, verbose=False)
        if verbose:
            for tgt in targets:
                col = f'造价_{tgt}年(元/Wh)'
                v = df.iloc[0].get(col)
                if v and not pd.isna(v):
                    print(f'    {tgt:>2}年回收 → {v:.4f} 元/Wh  '
                          f'总造价上限 {v*cap_mwh*100:,.0f} 万元')
                else:
                    print(f'    {tgt:>2}年回收 → 不可达')
        return df
    finally:
        try: os.remove(tmp)
        except: pass
