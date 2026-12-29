# -*- coding: utf-8 -*-
"""
capacity_opt_core.py  ─  通用储能定容优化 共享函数库
（从 储能定容_通用 移植, 删除 allow_transfer, 增加 daily_one_cycle / daily_lp_mode）

提供:
  lp_scan()        ─ LP扫描各cap点, 返回含F折算/循环的DataFrame
  npv_batch()      ─ 通过xlwings批量计算NPV/IRR/回收期
  refine_scan()    ─ Phase2: 在最优点附近±N MWh加密
  gen_log()        ─ 生成小时级调度log
  plateau()        ─ 计算95%平台期
  capex_back()     ─ 8/10/15年回收期造价反求
  write_xlsx()     ─ 输出标准格式xlsx
"""
import os, sys, shutil, tempfile, time
import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from openpyxl.chart import LineChart, Reference
from openpyxl.chart.layout import Layout, ManualLayout
from datetime import datetime

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)

# ── 样式 ──
FILL_TIT = PatternFill('solid', fgColor='D9E1F2')
FILL_HDR = PatternFill('solid', fgColor='BDD7EE')
FILL_GLD = PatternFill('solid', fgColor='FFE699')
FILL_PQ  = PatternFill('solid', fgColor='C6EFCE')
FILL_PZ  = PatternFill('solid', fgColor='FFEB9C')
BOLD = Font(bold=True)
RED  = Font(bold=True, color='C00000')

CAPEX_TARGETS = (8, 10, 15)


# ══════════════════════════════════════════════════════════════
def lp_scan(df_data, curt, data_days, cap_grid_mwh, dur, dod,
            chg_eff, dis_eff, threshold, block_curt, forbid_simul,
            daily_one_cycle, daily_lp_mode,
            capture, share, k26, verbose=True,
            fee_wan=0.0, fee_trigger_mw=None,   # 一次性合规成本 + 触发功率(MW)
            full_year_lp=False, daily_anchor_soc=False,
            misc_fee=0.0, capacity_revenue_yr=0.0,
            standalone_mode=False,
            chg_price_col=None, dis_price_col=None,
            allow_chg_curt=True, allow_chg_nonc=True,
            min_chg_dis_gap_h=0,
            curt_threshold=0.0,            # 弃电价差下限 元/kWh
            aux_only_when_no_gen=False,    # 厂用电选项①: 有发电时不计厂用电
            aux_force_storage=False,       # 厂用电选项②: 不发电时段强制场内供应
            dt_hours=None,                 # PR-2: None=自动用 df.attrs['dt_hours']
            misc_after_capture=False):     # True = 杂费全额扣, 捕获率只打在电能量上 (V3.4.2 独储口径)
    """对 cap_grid_mwh 中每个容量点跑 LP, 返回 DataFrame.
    misc_fee: 杂费 元/kWh (按放电量); 独储用, 风储一体默认 0
    capacity_revenue_yr: 容量电价 元/年 (补贴, F 加项); 独储用
    chg_price_col / dis_price_col: 独储上下网电价列名 (xlsx 列名), None=默认
    """
    from core_lp import run_one_point
    # PR-2: 解析 dt_hours (None → 用 df.attrs, 默认 1.0)
    if dt_hours is None:
        dt_hours = float(df_data.attrs.get('dt_hours', 1.0)) if hasattr(df_data, 'attrs') else 1.0
    rows = []
    for cap_mwh in cap_grid_mwh:
        t0 = time.time()
        cap_kwh = cap_mwh * 1000.0
        p_kw    = cap_kwh / dur
        m = run_one_point(
            df_data, cap_kwh, p_kw,
            threshold=threshold,
            DOD=dod, CHG_EFF=chg_eff, DIS_EFF=dis_eff,
            sys_opex_per_kwh=misc_fee,            # 杂费
            total_curt_kwh=curt, data_days=data_days,
            price_col='售电价(元/kWh)',
            block_during_curt=block_curt,
            forbid_simul=forbid_simul,
            daily_one_cycle=daily_one_cycle,
            daily_lp_mode=daily_lp_mode,
            full_year_lp=full_year_lp,
            daily_anchor_soc=daily_anchor_soc,
            capture_rate=capture,
            share_ratio=share,
            capacity_revenue_yr=capacity_revenue_yr,   # 容量电价
            standalone_mode=standalone_mode,            # 独储模式
            chg_price_col=chg_price_col,
            dis_price_col=dis_price_col,
            allow_chg_curt=allow_chg_curt,
            allow_chg_nonc=allow_chg_nonc,
            min_chg_dis_gap_h=min_chg_dis_gap_h,
            curt_threshold=curt_threshold,      # 弃电价差下限
            aux_only_when_no_gen=aux_only_when_no_gen,
            aux_force_storage=aux_force_storage,
            dt_hours=dt_hours,                  # PR-2: 透传
            misc_after_capture=misc_after_capture,
        )
        r = {
            'cap(MWh)':           cap_mwh,
            'P(MW)':              round(p_kw / 1000, 1),
            'dur(h)':             dur,
            '充电电价(元/kWh)':    m['充电加权电价'],
            '放电电价(元/kWh)':    m['放电加权电价'],
            '年循环':              m['年循环'],
            '弃电消纳率':           m['弃电消纳率'],
            '年化电能量收益(元)':   m['年化电能量收益(元)'],
            '年化杂费(元)':         m.get('年化杂费(元)', 0),
            '年化容量电价(元)':     m.get('年化容量电价(元)', 0),
            'F_折算收益(元)':       m['F_折算收益(元)'],
            'CAPEX(万元)':         round(k26_eff_with_fee(k26, cap_mwh, dur, fee_wan,
                                                          fee_trigger_mw) * cap_mwh * 1e6 / 1e4, 1),
        }
        # 场站厂用电(填了负荷才有): 与套利分开列, 别混进电能量收益
        #   注意「年化自用降本_储能增量」才是储能的功劳 —— 没有电池, 弃电本来也能直供一部分厂用
        r['同时充放时段数'] = m.get('同时充放时段数', 0)   # 0 才是物理可行, 非 0 说明互斥没开
        # 年上网放电 / 非弃电充电: 光储一体情景二拆储能收益里的机制补差 (补差 × (放 − 非弃电充))
        r['年上网放电(kWh)'] = m.get('年放电(kWh)', 0)
        r['年充电_非弃电(kWh)'] = m.get('年充电_非弃电(kWh)', 0)
        for _k in ('厂用电口径', '强制场内供应未满足(kWh)', '年厂用电量(kWh)', '弃电直供厂用(kWh)', '实发直供厂用(kWh)', '储能供厂用(kWh)',
                   '电网购电供厂用(kWh)', '厂用电自供率', '年化避免购电(元)',
                   '年化动用实发机会成本(元)', '年化自用净降本(元)',
                   '年化自用降本_无储基线(元)', '年化自用降本_储能增量(元)',
                   'F_套利部分(元)', 'F_自用部分(元)'):
            if _k in m:
                r[_k] = m[_k]
        rows.append(r)
        if verbose:
            print(f'  cap={cap_mwh:>6.2f}MWh  P={r["P(MW)"]:>5.1f}MW  '
                  f'循环={r["年循环"]:>5.1f}  消纳={r["弃电消纳率"]:.1%}  '
                  f'F={r["F_折算收益(元)"]/10000:>6.1f}万  '
                  f'CAPEX={r["CAPEX(万元)"]:>6.0f}万  ({time.time()-t0:.0f}s)')
            # 拆分: 年化电能量 - 年化杂费 + 年化容量电价 = F首年
            print(f'    └ 电能量={r["年化电能量收益(元)"]/10000:>7.1f}万  '
                  f'杂费={r["年化杂费(元)"]/10000:>6.1f}万  '
                  f'容量电价={r["年化容量电价(元)"]/10000:>7.1f}万')
    return pd.DataFrame(rows)


# ══════════════════════════════════════════════════════════════
def k26_eff_with_fee(k26, cap_mwh, dur, fee_wan=0.0, fee_trigger_mw=None):
    """把【一次性合规/行政成本】折算进等效 K26 (元/Wh), 返回含费后的 K26。

    行业通用做法: 储能功率超过场站额定容量的某个比例(默认 5%)时, 一次性计列一笔
    固定合规成本。判据看【功率】不看容量, 且是【严格大于】——
    历史教训: 写成 P > 5MW 时, 最优点恰好落在 P=5.0MW 会漏收整笔费用。

    这里不改 finance_py(已与 Excel 模板 0 误差对齐), 而是复用其 "总固投 = K26×cap_kWh×0.1"
    的口径反推: 加 fee 万元 等价于 K26 增加 fee/(cap_MWh×100)。
    """
    if not fee_wan or fee_trigger_mw is None or cap_mwh <= 0 or dur <= 0:
        return k26
    p_mw = cap_mwh / float(dur)
    if p_mw > float(fee_trigger_mw):                  # 严格大于
        return k26 + float(fee_wan) / (cap_mwh * 100.0)
    return k26


def _python_npv_one(F_yuan, cycles, cap_mwh, dur, k26, mode_key='15y-NO',
                    finance_overrides=None, return_full=False):
    """用 finance_py 算一个点的 6 指标. 返回 dict (含 NPV/IRR/PB × 全投/资本金)
    finance_overrides: dict, 14 个边界条件字段, None=用 FinanceInputs 默认值
    return_full=True: 额外返回 cashflow 数组 (用于 现金流 sheet 输出)
    mode_key='v342' 走 V3.4.2 经评 (finance_v342, 2026-10-28 起默认), 其余 4 个老模式走 finance_py"""
    if mode_key == 'v342':
        from finance_v342 import npv_one
        return npv_one(F_yuan, cycles, cap_mwh, dur, k26, finance_overrides, return_full)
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


def _r(v, n=1): return round(v, n) if v not in (None, 0) else None
def _pct(v): return round(v * 100, 2) if v not in (None, 0) else None


def npv_batch(df_scan, template_path, dur, k26, curt_rate, verbose=True,
              engine='excel', finance_mode='15y-NO', finance_overrides=None,
              fee_wan=0.0, fee_trigger_mw=None):
    """批量算 NPV/IRR/回收期.

    engine='excel'  (默认, 原 xlwings 行为)
    engine='python' (新, finance_py 纯计算, < 1ms/点, 跨平台)

    finance_mode: '10y' / '15y-NO' / '15y-YES' / '20y-YES'
                  (仅 engine='python' 有效; Excel 引擎固定 15y-NO 模板)
    """
    if engine == 'python':
        if verbose:
            print(f'  [Python engine, mode={finance_mode}]')
        NPV_q, IRR_q, PB_q, NPV_z, IRR_z, PB_z = [], [], [], [], [], []
        t0 = time.time()
        for _, row in df_scan.iterrows():
            _k = k26_eff_with_fee(k26, row['cap(MWh)'], dur, fee_wan, fee_trigger_mw)
            r = _python_npv_one(
                F_yuan=row['F_折算收益(元)'],
                cycles=row['年循环'],
                cap_mwh=row['cap(MWh)'],
                dur=dur, k26=_k, mode_key=finance_mode,
                finance_overrides=finance_overrides,
            )
            NPV_q.append(r['NPV_quan']); IRR_q.append(r['IRR_quan']); PB_q.append(r['PB_quan'])
            NPV_z.append(r['NPV_zibj']); IRR_z.append(r['IRR_zibj']); PB_z.append(r['PB_zibj'])
        df_scan['全投资NPV(万元)']  = [_r(v) for v in NPV_q]
        df_scan['全投资IRR(%)']     = [_pct(v) for v in IRR_q]
        df_scan['全投资回收期(年)'] = [_r(v, 2) for v in PB_q]
        df_scan['资本金NPV(万元)']  = [_r(v) for v in NPV_z]
        df_scan['资本金IRR(%)']     = [_pct(v) for v in IRR_z]
        df_scan['资本金回收期(年)'] = [_r(v, 2) for v in PB_z]
        if verbose:
            print(f'  完成 {len(df_scan)} 点 / {time.time()-t0:.2f}s')
        return df_scan

    # ── engine='excel' ──
    import xlwings as xw
    _tmp = os.path.join(tempfile.gettempdir(), f'_cap_npv_{os.getpid()}.xlsm')
    shutil.copy2(template_path, _tmp)
    app = xw.App(visible=False, add_book=False)
    app.display_alerts = False
    NPV_q, IRR_q, PB_q, NPV_z, IRR_z, PB_z = [], [], [], [], [], []
    try:
        wb = app.books.open(_tmp)
        rs = wb.sheets['结果输出-1']
        fn = wb.sheets['经评_15年-NO']
        sn = wb.sheets['敏感性']
        co = wb.sheets['核心输入']
        sn.range('Q16').value = curt_rate
        for _, row in df_scan.iterrows():
            cap_kwh = row['cap(MWh)'] * 1000
            p_kw    = cap_kwh / dur
            co.range('B10').value = p_kw / 1000
            co.range('B11').value = cap_kwh / 1000
            sn.range('Q9').value  = p_kw / 1000
            sn.range('Q10').value = cap_kwh / 1000
            rs.range('AA4').value = p_kw
            rs.range('AB4').value = cap_kwh
            rs.range('AP4').value = row['F_折算收益(元)']
            rs.range('AU4').value = row['年循环']
            rs.range('AV4').value = row['年循环']
            rs.range('K26').value = k26
            app.calculate()
            NPV_q.append(fn.range('F233').value); IRR_q.append(fn.range('F215').value)
            PB_q.append(fn.range('F220').value);  NPV_z.append(fn.range('F235').value)
            IRR_z.append(fn.range('F217').value); PB_z.append(fn.range('F222').value)
        wb.close()
    finally:
        try: app.quit()
        except: pass
    try: os.remove(_tmp)
    except: pass
    df_scan['全投资NPV(万元)']  = [_r(v) for v in NPV_q]
    df_scan['全投资IRR(%)']     = [_pct(v) for v in IRR_q]
    df_scan['全投资回收期(年)'] = [_r(v, 2) for v in PB_q]
    df_scan['资本金NPV(万元)']  = [_r(v) for v in NPV_z]
    df_scan['资本金IRR(%)']     = [_pct(v) for v in IRR_z]
    df_scan['资本金回收期(年)'] = [_r(v, 2) for v in PB_z]
    return df_scan


def npv_batch_phase2(extra_rows, template_path, dur, curt_rate,
                     k26_override_fn=None, verbose=True,
                     engine='excel', finance_mode='15y-NO',
                     finance_overrides=None, fee_wan=0.0, fee_trigger_mw=None):
    """Phase2 加密 — 同 npv_batch, 接 dict list"""
    if not extra_rows: return []

    if engine == 'python':
        for r in extra_rows:
            k26 = k26_override_fn(r) if k26_override_fn else r.get('K26_eff', 0.70)
            k26 = k26_eff_with_fee(k26, r['cap(MWh)'], dur, fee_wan, fee_trigger_mw)
            p = _python_npv_one(
                F_yuan=r['F_折算收益(元)'], cycles=r['年循环'],
                cap_mwh=r['cap(MWh)'], dur=dur, k26=k26,
                mode_key=finance_mode,
                finance_overrides=finance_overrides,
            )
            r['全投资NPV(万元)']  = _r(p['NPV_quan'])
            r['全投资IRR(%)']     = _pct(p['IRR_quan'])
            r['全投资回收期(年)'] = _r(p['PB_quan'], 2)
            r['资本金NPV(万元)']  = _r(p['NPV_zibj'])
            r['资本金IRR(%)']     = _pct(p['IRR_zibj'])
            r['资本金回收期(年)'] = _r(p['PB_zibj'], 2)
            if verbose:
                print(f'  cap={r["cap(MWh)"]:>4}MWh  '
                      f'NPV全={r["全投资NPV(万元)"]:>8} 资={r["资本金NPV(万元)"]:>8}')
        return extra_rows

    # ── engine='excel' ──
    import xlwings as xw
    _tmp = os.path.join(tempfile.gettempdir(), f'_cap_p2_{os.getpid()}.xlsm')
    shutil.copy2(template_path, _tmp)
    app = xw.App(visible=False, add_book=False)
    app.display_alerts = False
    out = []
    try:
        wb = app.books.open(_tmp)
        rs = wb.sheets['结果输出-1']; fn = wb.sheets['经评_15年-NO']
        sn = wb.sheets['敏感性'];     co = wb.sheets['核心输入']
        sn.range('Q16').value = curt_rate
        for r in extra_rows:
            t1 = time.time()
            k26 = k26_override_fn(r) if k26_override_fn else r.get('K26_eff', 0.70)
            cap_kwh = r['cap(MWh)'] * 1000; p_kw = cap_kwh / dur
            co.range('B10').value = p_kw / 1000
            co.range('B11').value = cap_kwh / 1000
            sn.range('Q9').value  = p_kw / 1000
            sn.range('Q10').value = cap_kwh / 1000
            rs.range('AA4').value = p_kw; rs.range('AB4').value = cap_kwh
            rs.range('AP4').value = r['F_折算收益(元)']
            rs.range('AU4').value = r['年循环']; rs.range('AV4').value = r['年循环']
            rs.range('K26').value = k26
            app.calculate()
            r['全投资NPV(万元)']  = _r(fn.range('F233').value)
            r['全投资IRR(%)']     = _pct(fn.range('F215').value)
            r['全投资回收期(年)'] = _r(fn.range('F220').value, 2)
            r['资本金NPV(万元)']  = _r(fn.range('F235').value)
            r['资本金IRR(%)']     = _pct(fn.range('F217').value)
            r['资本金回收期(年)'] = _r(fn.range('F222').value, 2)
            if verbose:
                print(f'  cap={r["cap(MWh)"]:>4}MWh  '
                      f'NPV全={r["全投资NPV(万元)"]:>8.1f}  '
                      f'NPV资={r["资本金NPV(万元)"]:>8.1f}  '
                      f'({time.time()-t1:.0f}s)')
            out.append(r)
        wb.close()
    finally:
        try: app.quit()
        except: pass
    try: os.remove(_tmp)
    except: pass
    return out


# ══════════════════════════════════════════════════════════════
def plateau(df_scan, col='全投资NPV(万元)', pct=0.95):
    npv_max = df_scan[col].max()
    if npv_max >= 0: th = pct * npv_max
    else:            th = npv_max * (2 - pct)
    plat = df_scan[df_scan[col] >= th]
    if len(plat) == 0:
        plat = df_scan.loc[[df_scan[col].idxmax()]]
    return plat, npv_max, plat['cap(MWh)'].min(), plat['cap(MWh)'].max()


# ══════════════════════════════════════════════════════════════
def _python_capex_back(F_yuan, cycles, cap_mwh, dur,
                       targets=(8, 10, 15), mode_key='15y-NO',
                       cost_lo=0.3, cost_hi=3.0, tol=0.01, max_iter=25,
                       accept_band=0.5, finance_overrides=None):
    """K26 二分反求 — 严格复刻 Excel capex_solver.compute_capex_batch 算法:
        lo, hi = 0.3, 3.0
        for _ in range(25):
            mid = (lo + hi) / 2
            yrs = pb(mid)
            if abs(yrs - target) < 0.01:   break
            if yrs > target: hi = mid
            else:            lo = mid
        ok = abs(yrs - target) <= 0.5
    PB 取 全投资税后 = F220
    """
    def pb_at_k26(k26):
        r = _python_npv_one(F_yuan, cycles, cap_mwh, dur, k26, mode_key=mode_key,
                            finance_overrides=finance_overrides)
        v = r['PB_quan']
        return None if v is None else v

    out = {}
    for tgt in targets:
        lo, hi = cost_lo, cost_hi
        mid = (lo + hi) / 2
        yrs = None
        for _ in range(max_iter):
            mid = (lo + hi) / 2
            yrs = pb_at_k26(mid)
            if yrs is None: break
            if abs(yrs - tgt) < tol: break
            if yrs > tgt: hi = mid
            else:         lo = mid
        ok = (yrs is not None) and (abs(yrs - tgt) <= accept_band)
        out[f'造价_{tgt}年(元/Wh)'] = round(mid, 4) if ok else None
    return out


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


# ══════════════════════════════════════════════════════════════
def gen_log(df_data, cap_mwh, dur, dod, chg_eff, dis_eff,
            threshold, block_curt, forbid_simul,
            daily_one_cycle, daily_lp_mode,
            dt_hours=None,                     # PR-2: None = auto
            full_year_lp=False,                # 与 run_one_point 调度口径对齐
            daily_anchor_soc=False,
            aux_only_when_no_gen=False, aux_force_storage=False,
            standalone_mode=False,
            chg_price_col=None, dis_price_col=None,
            allow_chg_curt=True, allow_chg_nonc=True,
            min_chg_dis_gap_h=0,
            curt_threshold=0.0):
    """生成逐 slot 调度 log DataFrame (1h / 30min / 15min 都支持)

    调度直接取 run_one_point(return_dispatch=True) —— 与 lp_scan 同一个函数、同一组参数, 底稿就是扫描表那一点的调度。
    2026-10-27 前这里自己调 solve_month_lp 重解一遍, 漏了 独储变换(弃电清零/实发=额定/不限电换价)、
      CHG/DIS_PRICE_COL 与价格数据集、禁充禁放时段、并网上限、弃电价差下限、通道开关、充放间隔:
      独储底稿实际是风储调度(木垒 60MWh 情景B: 底稿 371.0 万 / 免费充弃电 15.3 GWh, 扫描 192.4 万),
      风储开了门槛/时段限制也对不上。参数与 lp_scan 调 run_one_point 时一一对应, 改一边记得改另一边。
    光伏实发 / 弃电量 / 节点电价 三列是数据文件原值(独储下模型不用这两列出力, 弃电充储恒 0)。
    """
    from core_lp import run_one_point
    if dt_hours is None:
        dt_hours = float(df_data.attrs.get('dt_hours', 1.0)) if hasattr(df_data, 'attrs') else 1.0
    cap_kwh = cap_mwh * 1000.0; p_kw = cap_kwh / dur
    m = run_one_point(
        df_data, cap_kwh, p_kw,
        threshold=threshold,
        DOD=dod, CHG_EFF=chg_eff, DIS_EFF=dis_eff,
        price_col='售电价(元/kWh)',
        block_during_curt=block_curt,
        forbid_simul=forbid_simul,
        daily_one_cycle=daily_one_cycle,
        daily_lp_mode=daily_lp_mode,
        full_year_lp=full_year_lp,
        daily_anchor_soc=daily_anchor_soc,
        standalone_mode=standalone_mode,
        chg_price_col=chg_price_col,
        dis_price_col=dis_price_col,
        allow_chg_curt=allow_chg_curt,
        allow_chg_nonc=allow_chg_nonc,
        min_chg_dis_gap_h=min_chg_dis_gap_h,
        curt_threshold=curt_threshold,
        aux_only_when_no_gen=aux_only_when_no_gen,
        aux_force_storage=aux_force_storage,
        dt_hours=dt_hours,
        return_dispatch=True,
    )
    dp = m['_dispatch']
    chg_c, chg_n = dp['chg_curt_kw'], dp['chg_nonc_kw']
    dis_a, soc_a = dp['discharge_kw'], dp['soc_kwh']
    sell_pv, ess_price = dp['chg_price'], dp['dis_price']        # LP 实际用的充/放电价
    _auxD, _auxP = dp['aux_load_kw'], dp['aux_buy_price']
    al_c, al_p, al_s, al_g = dp['aux_curt_kw'], dp['aux_pv_kw'], dp['aux_dis_kw'], dp['aux_grid_kw']
    return pd.DataFrame({
        '日期':            df_data['日期'].dt.strftime('%Y-%m-%d').values,
        '时':              df_data['时'].values,
        '光伏实发(kW)':    df_data['风光实发功率(kW)'].values.round(1),
        '弃电量(kW)':      df_data['弃电量(kW)'].values.round(1),
        '节点电价(元/kWh)': df_data['售电价(元/kWh)'].values.round(5),
        '弃电充储(kW)':    chg_c.round(2),
        '转移充储(kW)':    chg_n.round(2),
        '放电(kW)':        dis_a.round(2),
        'SOC(kWh)':        soc_a.round(1),
        'SOC%':            (soc_a / cap_kwh).round(4),
        # 每行是一个时段(1h 或 15min), 收益必须 × 步长; 旧列名「小时收益」不乘步长,
        #   15min 数据直接加总会比真实大 4 倍(高唐 1-5 月: Σ=86.5 万 vs 真实 22.1 万)。
        #   电价取 LP 实际用的那两条(价格列覆盖/禁充禁放/独储不限电换价都已含), 加总 × 365/天数 = 扫描表年化收益
        '时段收益(元)':    ((dis_a * ess_price - chg_n * sell_pv) * dt_hours).round(2),
        **({} if _auxD is None else {
            '厂用电负荷(kW)':   _auxD.round(1),
            '弃电供厂用(kW)':   al_c.round(2),
            '实发供厂用(kW)':   al_p.round(2),
            '储能供厂用(kW)':   al_s.round(2),
            '电网供厂用(kW)':   al_g.round(2),
            '时段自用降本(元)': (((al_c + al_s) * _auxP - al_p * (sell_pv - _auxP))
                                 * dt_hours).round(2),
        }),
    })


# ══════════════════════════════════════════════════════════════
def _write_cashflow_sheet(wb, project_name, title_extra,
                           best_q, best_z, dur, k26,
                           finance_mode='15y-NO', finance_overrides=None):
    """新增 '现金流' sheet, 对最优配置 (全投资 + 资本金) 各输出一张
    年度现金流表. 跟模板 结果输出-1 B66:G83 同口径:
      运营年份 | 现金流出 (融资本息 / 运维) | 现金流入 (电费) | 当年净 | 累计净
    """
    ws = wb.create_sheet('现金流')
    ws.cell(1, 1, f'{project_name}  现金流敏感性分析  ({title_extra})').fill = FILL_TIT
    ws.cell(1, 1).font = Font(bold=True, color='C00000', size=11)
    ws.merge_cells('A1:H1')

    cur_row = 3
    for label, best, view in [('★ 全投资视角', best_q, 'quan'),
                                ('★ 资本金视角', best_z, 'zibj')]:
        cap_mwh = float(best['cap(MWh)'])
        F_yuan  = float(best['F_折算收益(元)'])
        cycles  = float(best['年循环'])
        try:
            r = _python_npv_one(F_yuan=F_yuan, cycles=cycles, cap_mwh=cap_mwh,
                                 dur=dur, k26=k26, mode_key=finance_mode,
                                 finance_overrides=finance_overrides,
                                 return_full=True)
        except Exception as e:
            ws.cell(cur_row, 1, f'{label}: 现金流计算失败 — {e}').fill = FILL_TIT
            cur_row += 2; continue
        cf = r['cashflows']

        # 标题行
        ws.cell(cur_row, 1, f'{label}  '
                 f'cap={cap_mwh:.0f}MWh  K26={k26}元/Wh  '
                 f'mode={finance_mode} (项目年限 {cf["years"]} 年)').fill = FILL_TIT
        ws.cell(cur_row, 1).font = RED
        ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=7)
        cur_row += 1

        # 表头
        headers = ['运营年份', '融资偿还(万元)', '运维等流出(万元)',
                   '电费收入(万元)', '投资净流(万元)', '当年净现金流(万元)',
                   '累计净现金流(万元)']
        for ci, h in enumerate(headers, 1):
            c = ws.cell(cur_row, ci, h); c.fill = FILL_HDR; c.font = BOLD
            c.alignment = Alignment(horizontal='center', wrap_text=True)
        cur_row += 1

        # 数据: Y0 (建设期) + Y1..YN
        N = len(cf['cf_zibj_aftertax'])
        if view == 'quan':
            outflow_op = cf['cf_op_outflow_quan']
            cf_net     = cf['cf_quan_aftertax']
            cf_cum     = cf['cf_quan_cum_aftertax']
        else:
            outflow_op = cf['cf_op_outflow_zibj']
            cf_net     = cf['cf_zibj_aftertax']
            cf_cum     = cf['cf_zibj_cum_aftertax']
        for t in range(N):
            yr_label = '建设期 Y0' if t == 0 else f'第 {t} 年'
            fin_repay = -min(cf['cf_fin_net'][t], 0)        # 流出取正
            opex_out  = max(outflow_op[t], 0)
            arb_in    = cf['arbitrage_revenue'][t]
            inv_net   = cf['cf_inv_net'][t]
            ws.cell(cur_row, 1, yr_label)
            ws.cell(cur_row, 2, round(fin_repay, 2))
            ws.cell(cur_row, 3, round(opex_out, 2))
            ws.cell(cur_row, 4, round(arb_in, 2))
            ws.cell(cur_row, 5, round(inv_net, 2))
            ws.cell(cur_row, 6, round(cf_net[t], 2))
            ws.cell(cur_row, 7, round(cf_cum[t], 2))
            # 累计净转正的那一行染色 (回收期对应)
            if t > 0 and cf_cum[t] >= 0 and cf_cum[t-1] < 0:
                for ci in range(1, 8):
                    ws.cell(cur_row, ci).fill = openpyxl.styles.PatternFill(
                        'solid', fgColor='FFE699')
            cur_row += 1

        # 合计行
        c_total = ws.cell(cur_row, 1, '合计'); c_total.fill = FILL_HDR; c_total.font = BOLD
        for col_idx, key in [
            (2, lambda i: -min(cf['cf_fin_net'][i], 0)),
            (3, lambda i: max(outflow_op[i], 0)),
            (4, lambda i: cf['arbitrage_revenue'][i]),
            (5, lambda i: cf['cf_inv_net'][i]),
            (6, lambda i: cf_net[i]),
        ]:
            total = sum(key(i) for i in range(N))
            c = ws.cell(cur_row, col_idx, round(total, 2)); c.fill = FILL_HDR; c.font = BOLD
        # 累计净在最后一年=项目终值
        c = ws.cell(cur_row, 7, round(cf_cum[-1], 2)); c.fill = FILL_HDR; c.font = BOLD
        cur_row += 3   # 两个视角之间空 2 行

    # 列宽
    for col, w in zip('ABCDEFG', [14, 16, 16, 16, 14, 18, 18]):
        ws.column_dimensions[col].width = w


def write_xlsx(out_file, project_name, title_extra, bc_extra_rows,
               df_scan, best_q, best_z, pq_lo, pq_hi, pz_lo, pz_hi,
               df_cx_q, df_cx_z, log_df, log_cap_mwh,
               dur, curt, theo, targets=CAPEX_TARGETS,
               finance_mode='15y-NO', finance_overrides=None, k26=None):
    wb = openpyxl.Workbook()

    ws = wb.active; ws.title = '边界条件'
    std_bc = [('类别', '参数', '值', '单位', '说明')] + bc_extra_rows + [
        ('推荐', '★全投资最优',
         f'{best_q["cap(MWh)"]}MWh / {best_q["P(MW)"]}MW / NPV={best_q["全投资NPV(万元)"]:.1f}万',
         '', f'回收={best_q["全投资回收期(年)"]:.2f}年  平台期=[{pq_lo},{pq_hi}]MWh'),
        ('推荐', '★资本金最优',
         f'{best_z["cap(MWh)"]}MWh / {best_z["P(MW)"]}MW / NPV={best_z["资本金NPV(万元)"]:.1f}万',
         '', f'回收={best_z["资本金回收期(年)"]:.2f}年  平台期=[{pz_lo},{pz_hi}]MWh'),
    ]
    for ri, row in enumerate(std_bc, 1):
        for ci, v in enumerate(row, 1):
            c = ws.cell(ri, ci, v)
            if ri == 1: c.fill = FILL_HDR; c.font = BOLD
    for ltr, w in zip('ABCDE', [10, 24, 36, 8, 50]):
        ws.column_dimensions[ltr].width = w

    ws2 = wb.create_sheet('定容扫描')
    ws2.cell(1, 1, f'{project_name} 定容优化  {title_extra}').fill = FILL_TIT
    ws2.cell(1, 1).font = Font(bold=True, color='C00000', size=11)
    ws2.merge_cells('A1:P1')

    sr = 3
    # 厂用电那几列只有真填了负荷才会出现在 df_scan 里, 下面按存在与否自动取舍
    cols_out = ['cap(MWh)', 'P(MW)', 'dur(h)', '充电电价(元/kWh)', '放电电价(元/kWh)',
                '年循环', '弃电消纳率',
                '年化电能量收益(元)', '年化杂费(元)', '年化容量电价(元)',
                '厂用电口径', '强制场内供应未满足(kWh)',
                '年厂用电量(kWh)', '弃电直供厂用(kWh)', '实发直供厂用(kWh)', '储能供厂用(kWh)',
                '电网购电供厂用(kWh)', '厂用电自供率',
                '年化避免购电(元)', '年化动用实发机会成本(元)', '年化自用净降本(元)',
                '年化自用降本_无储基线(元)', '年化自用降本_储能增量(元)',
                'F_套利部分(元)', 'F_自用部分(元)', '同时充放时段数',
                'F_折算收益(元)', 'CAPEX(万元)',
                '全投资NPV(万元)', '全投资IRR(%)', '全投资回收期(年)',
                '资本金NPV(万元)', '资本金IRR(%)', '资本金回收期(年)']
    df_out = df_scan[[c for c in cols_out if c in df_scan.columns]].copy()
    for ci, col in enumerate(df_out.columns, 1):
        c = ws2.cell(sr, ci, col); c.fill = FILL_HDR; c.font = BOLD
        c.alignment = Alignment(horizontal='center', wrap_text=True)
    # 高亮列按【列名】定位 —— 之前写死 11..16, 一加厂用电列就涂错列
    _pos = {c: i for i, c in enumerate(df_out.columns, 1)}
    _ci_quan = {_pos[c] for c in ('全投资NPV(万元)', '全投资IRR(%)', '全投资回收期(年)') if c in _pos}
    _ci_zibj = {_pos[c] for c in ('资本金NPV(万元)', '资本金IRR(%)', '资本金回收期(年)') if c in _pos}
    for ri, row in enumerate(df_out.itertuples(index=False), sr + 1):
        cap_m = row[0]
        in_pq = pq_lo <= cap_m <= pq_hi
        in_pz = pz_lo <= cap_m <= pz_hi
        is_bq = cap_m == best_q['cap(MWh)']
        is_bz = cap_m == best_z['cap(MWh)']
        for ci, v in enumerate(row, 1):
            c = ws2.cell(ri, ci, v)
            if ci in _ci_quan:          # 全投资 NPV/IRR/回收期 三列
                if is_bq: c.fill = FILL_GLD; c.font = BOLD
                elif in_pq: c.fill = FILL_PQ
            elif ci in _ci_zibj:        # 资本金 NPV/IRR/回收期 三列
                if is_bz: c.fill = FILL_GLD; c.font = BOLD
                elif in_pz: c.fill = FILL_PZ
            else:
                if is_bq: c.fill = FILL_GLD; c.font = BOLD

    opt_r = sr + len(df_out) + 3
    ws2.cell(opt_r, 1, '★ 最优配置汇总').fill = FILL_TIT
    ws2.cell(opt_r, 1).font = RED
    ws2.merge_cells(f'A{opt_r}:H{opt_r}')
    opt_rows = [
        ('参数', '全投资最优', '资本金最优'),
        ('cap (MWh)', best_q['cap(MWh)'], best_z['cap(MWh)']),
        ('P (MW)', best_q['P(MW)'], best_z['P(MW)']),
        ('CAPEX (万元)', best_q['CAPEX(万元)'], best_z['CAPEX(万元)']),
        ('年循环', round(best_q['年循环'], 1), round(best_z['年循环'], 1)),
        ('F折算收益 (万元)', round(best_q['F_折算收益(元)']/1e4, 1),
                          round(best_z['F_折算收益(元)']/1e4, 1)),
        *([('  其中 套利 (万元)', round(best_q['F_套利部分(元)']/1e4, 1),
                                round(best_z['F_套利部分(元)']/1e4, 1)),
           ('  其中 厂用电自用 (万元)', round(best_q['F_自用部分(元)']/1e4, 1),
                                    round(best_z['F_自用部分(元)']/1e4, 1)),
           ('厂用电自供率', best_q.get('厂用电自供率'), best_z.get('厂用电自供率')),
           ('自用净降本合计 (万元)', round(best_q['年化自用净降本(元)']/1e4, 1),
                                  round(best_z['年化自用净降本(元)']/1e4, 1)),
           ('  其中 无储也能省 (万元)', round(best_q['年化自用降本_无储基线(元)']/1e4, 1),
                                    round(best_z['年化自用降本_无储基线(元)']/1e4, 1)),
           ('  其中 储能增量 (万元, 计入F)', round(best_q['年化自用降本_储能增量(元)']/1e4, 1),
                                        round(best_z['年化自用降本_储能增量(元)']/1e4, 1))]
          if 'F_自用部分(元)' in best_q else []),
        ('全投NPV (万元)', best_q['全投资NPV(万元)'], best_z['全投资NPV(万元)']),
        ('全投IRR (%)', best_q['全投资IRR(%)'], best_z['全投资IRR(%)']),
        ('全投回收期 (年)', best_q['全投资回收期(年)'], best_z['全投资回收期(年)']),
        ('资本金NPV (万元)', best_q['资本金NPV(万元)'], best_z['资本金NPV(万元)']),
        ('资本金IRR (%)', best_q['资本金IRR(%)'], best_z['资本金IRR(%)']),
        ('资本金回收期 (年)', best_q['资本金回收期(年)'], best_z['资本金回收期(年)']),
        ('95%平台期 cap', f'[{pq_lo},{pq_hi}]MWh', f'[{pz_lo},{pz_hi}]MWh'),
    ]
    for i, (k, vq, vz) in enumerate(opt_rows, opt_r + 1):
        c1 = ws2.cell(i, 1, k); c2 = ws2.cell(i, 2, vq); c3 = ws2.cell(i, 3, vz)
        if i == opt_r + 1:
            for cc in (c1, c2, c3): cc.fill = FILL_HDR; cc.font = BOLD

    if df_cx_q is not None or df_cx_z is not None:
        cx_r = opt_r + len(opt_rows) + 3
        ws2.cell(cx_r, 1, '8/10/15年回收期对应造价上限 (元/Wh)').fill = FILL_TIT
        ws2.cell(cx_r, 1).font = RED
        ws2.merge_cells(f'A{cx_r}:H{cx_r}')
        cx_hdr_r = cx_r + 1
        cx_hdr = ['回收年限',
                  f'全投最优@{best_q["cap(MWh)"]}MWh 造价上限(元/Wh)', '总造价上限(万元)',
                  f'资本金最优@{best_z["cap(MWh)"]}MWh 造价上限(元/Wh)', '总造价上限(万元)']
        for ci, h in enumerate(cx_hdr, 1):
            c = ws2.cell(cx_hdr_r, ci, h); c.fill = FILL_HDR; c.font = BOLD
            c.alignment = Alignment(horizontal='center', wrap_text=True)
        for i, tgt in enumerate(targets):
            r = cx_hdr_r + 1 + i
            ws2.cell(r, 1, tgt)
            col = f'造价_{tgt}年(元/Wh)'
            for ci_off, (df_cx, cap_m) in enumerate(
                    [(df_cx_q, best_q['cap(MWh)']),
                     (df_cx_z, best_z['cap(MWh)'])], 0):
                base_ci = 2 + ci_off * 2
                if df_cx is not None:
                    v = df_cx.iloc[0].get(col)
                    if v and not pd.isna(v):
                        ws2.cell(r, base_ci, round(v, 4))
                        ws2.cell(r, base_ci + 1, round(v * cap_m * 100, 1))
                    else:
                        ws2.cell(r, base_ci, 'NA'); ws2.cell(r, base_ci + 1, '不可达')

    for i, w in enumerate([10,24,20,24,20,12,12,14,10,12,16,14,16,16,14,16], 1):
        ws2.column_dimensions[get_column_letter(i)].width = w
    ws2.freeze_panes = 'A4'

    # ── 图表 sheet ──────────────────────────────────────────
    # 数据 reference 指向 ws2 (定容扫描) 已写入的单元格;
    # 重跑后改 cap 网格也无需手动调图表
    n_rows = len(df_out)
    if n_rows >= 2:
        ws_ch = wb.create_sheet('图表', 1)   # 插在 边界条件 之后
        ws_ch.cell(1, 1, f'{project_name}  定容扫描可视化  ({title_extra})').fill = FILL_TIT
        ws_ch.cell(1, 1).font = Font(bold=True, color='C00000', size=11)
        ws_ch.merge_cells('A1:V1')

        hdr_r  = sr            # 'cap(MWh)' 等表头所在行
        d0, d1 = sr + 1, sr + n_rows  # 数据行起止 (1-indexed)
        x_ref = Reference(ws2, min_col=1, max_col=1, min_row=d0, max_row=d1)

        # (标题, [(列号, 系列名)], y轴标签, 锚点)
        chart_specs = [
            ('全投资/资本金 NPV (万元) vs cap',
             [(11, '全投资 NPV'), (14, '资本金 NPV')], 'NPV (万元)', 'B3'),
            ('IRR (%) vs cap',
             [(12, '全投资 IRR'), (15, '资本金 IRR')], 'IRR (%)',   'L3'),
            ('回收期 (年) vs cap',
             [(13, '全投资 回收'), (16, '资本金 回收')], '年',       'B22'),
            ('F 折算收益 (元) vs cap',
             [(9, 'F 折算收益')], '元',                                'L22'),
        ]
        for title, cols, ylab, anchor in chart_specs:
            ch = LineChart()
            ch.title = title
            ch.x_axis.title = 'cap (MWh)'
            ch.y_axis.title = ylab
            ch.style = 2
            ch.width  = 18
            ch.height = 10
            for col_idx, _name in cols:
                series_ref = Reference(ws2, min_col=col_idx, max_col=col_idx,
                                       min_row=hdr_r, max_row=d1)  # 含 header
                ch.add_data(series_ref, titles_from_data=True)
            ch.set_categories(x_ref)
            # 标记最优点 — 通过加粗第一条系列实现 (openpyxl 没法画散点标记内点)
            ws_ch.add_chart(ch, anchor)

        # 在图表 sheet 顶部加最优点摘要表
        sum_r = 41
        ws_ch.cell(sum_r, 1, '★ 最优点速览').fill = FILL_TIT
        ws_ch.cell(sum_r, 1).font = RED
        ws_ch.merge_cells(f'A{sum_r}:F{sum_r}')
        ws_ch.cell(sum_r+1, 1, '口径').fill = FILL_HDR
        ws_ch.cell(sum_r+1, 2, 'cap(MWh)').fill = FILL_HDR
        ws_ch.cell(sum_r+1, 3, 'NPV(万元)').fill = FILL_HDR
        ws_ch.cell(sum_r+1, 4, 'IRR(%)').fill = FILL_HDR
        ws_ch.cell(sum_r+1, 5, '回收期(年)').fill = FILL_HDR
        ws_ch.cell(sum_r+1, 6, '95%平台期(MWh)').fill = FILL_HDR
        ws_ch.cell(sum_r+2, 1, '全投资')
        ws_ch.cell(sum_r+2, 2, best_q['cap(MWh)'])
        ws_ch.cell(sum_r+2, 3, best_q['全投资NPV(万元)'])
        ws_ch.cell(sum_r+2, 4, best_q['全投资IRR(%)'])
        ws_ch.cell(sum_r+2, 5, best_q['全投资回收期(年)'])
        ws_ch.cell(sum_r+2, 6, f'[{pq_lo},{pq_hi}]')
        ws_ch.cell(sum_r+3, 1, '资本金')
        ws_ch.cell(sum_r+3, 2, best_z['cap(MWh)'])
        ws_ch.cell(sum_r+3, 3, best_z['资本金NPV(万元)'])
        ws_ch.cell(sum_r+3, 4, best_z['资本金IRR(%)'])
        ws_ch.cell(sum_r+3, 5, best_z['资本金回收期(年)'])
        ws_ch.cell(sum_r+3, 6, f'[{pz_lo},{pz_hi}]')
        for col, w in zip('ABCDEF', [10,12,14,12,14,18]):
            ws_ch.column_dimensions[col].width = w

    # ── 现金流 sheet (最优配置, 跟模板 结果输出-1 B66:G83 同口径) ──
    if k26 is not None:
        try:
            _write_cashflow_sheet(wb, project_name, title_extra,
                                   best_q, best_z, dur, k26,
                                   finance_mode, finance_overrides)
        except Exception as _e:
            print(f'  ⚠ 现金流 sheet 生成失败: {_e}')

    if log_df is not None:
        sname = f'log_{log_cap_mwh}MWh_★推荐'[:31]
        ws3 = wb.create_sheet(sname)
        p_v = log_cap_mwh * 1000 / dur
        ws3.cell(1, 1, f'log cap={log_cap_mwh}MWh / P={p_v/1000:.1f}MW / dur={dur}h  '
                 f'{project_name}  (推荐口径: 全投资 NPV 最高点 = 汇总表 ★全投资最优; 95%平台期仅供参考)').fill = FILL_TIT
        ws3.cell(1, 1).font = RED
        ws3.merge_cells(f'A1:{get_column_letter(len(log_df.columns))}1')
        for ci, col in enumerate(log_df.columns, 1):
            c = ws3.cell(3, ci, col); c.fill = FILL_HDR; c.font = BOLD
            c.alignment = Alignment(horizontal='center')
        for ri, row in enumerate(log_df.itertuples(index=False), 4):
            for ci, v in enumerate(row, 1):
                ws3.cell(ri, ci, v)
        for i in range(1, len(log_df.columns) + 1):
            ws3.column_dimensions[get_column_letter(i)].width = 15
        ws3.freeze_panes = 'A4'

    try:
        wb.save(out_file)
    except PermissionError:
        ts = datetime.now().strftime('%H%M%S')
        out_file = out_file.replace('.xlsx', f'_{ts}.xlsx')
        wb.save(out_file)
        print(f'  ⚠ 文件被占用，已改名: {os.path.basename(out_file)}')
    return out_file
