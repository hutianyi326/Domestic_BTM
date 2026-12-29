# -*- coding: utf-8 -*-
"""
绕过 RunScenarios 宏，直接驱动 经评模板 bisect 总造价 K26，
求 弃电率=20% 下 8/10/15 年回收期对应的总造价上限（元/Wh）。

依赖: xlwings + Excel (Windows)。

输入：充电电价、放电电价、年循环次数（模板口径: 年放电量 ÷ (cap×DOD×放电效率)）、cap_kWh、P_kW。
内部：
  1. 折算收益 F = (放×η放 − 充/η充)×cap×DOD×循环 − 系统运行费 + 容量电价
  2. 写 结果输出-1!AP4=F, AA4=P_kW, AB4=cap_kWh
  3. 对每个目标年限 ∈ [8,10,15]，二分 K26 ∈ [0.3, 3.0]
     使得 D22 = '经评_15年-NO'!F220（15年不换电池, 全投资税后回收期）≈ 目标
  4. 返回 {target_year: 总造价_元/Wh}
"""
import os
import glob
import xlwings as xw

def _find_template():
    here = os.path.dirname(os.path.abspath(__file__))
    # 先看 ../data/，再回退到同目录
    for d in (os.path.join(os.path.dirname(here), 'data'), here):
        cands = sorted(glob.glob(os.path.join(d, '敏感性分析用经评测算模板*.xlsm')))
        if cands:
            return cands[-1]
    return None

DEFAULT_TEMPLATE = _find_template()

DOD_DEFAULT = 0.90
RTE_DEFAULT = 0.92 * 0.92    # 0.8464
DIS_EFF_DEFAULT = 0.92       # 放电效率: 年循环按模板口径(放电基础)换算电量要用
SYS_OPEX_PER_KWH_DEFAULT = 0.04
CAP_PRICE_PER_KW_YR_DEFAULT = 0.0


def compute_capex(
    charge_price,           # 元/kWh, 充电加权电价
    discharge_price,        # 元/kWh, 放电加权电价
    cycles,                 # 年循环次数（模板口径 = 年放电量 ÷ (cap×DOD×放电效率)）
    cap_kwh,                # 直流容量, kWh
    p_kw,                   # 交流功率, kW
    targets=(8, 10, 15),    # 目标回收期年限
    template_path=DEFAULT_TEMPLATE,
    curt_rate=0.20,         # 弃电率（默认 20%, R16=1.0）
    DOD=DOD_DEFAULT,
    RTE=RTE_DEFAULT,
    DIS_EFF=DIS_EFF_DEFAULT,
    sys_opex_per_kwh_dis=SYS_OPEX_PER_KWH_DEFAULT,
    cap_price_per_kw_yr=CAP_PRICE_PER_KW_YR_DEFAULT,
    tol=0.01, max_iter=25,
    cost_lo=0.3, cost_hi=3.0,
    visible=False,
    verbose=True,
):
    if not os.path.exists(template_path):
        raise FileNotFoundError(template_path)

    # 1. 折算收益 (与宏 F13/AP4 同口径)
    annual_dis  = cap_kwh * DOD * DIS_EFF * cycles          # 循环为放电基础(模板口径)
    annual_chg  = annual_dis / RTE
    energy_arb  = discharge_price * annual_dis - charge_price * annual_chg
    sys_opex_yr = sys_opex_per_kwh_dis * annual_dis
    cap_yr      = cap_price_per_kw_yr * p_kw
    F_input     = energy_arb - sys_opex_yr + cap_yr

    if verbose:
        print(f'输入: 充={charge_price:.4f} 放={discharge_price:.4f} '
              f'循环={cycles:.1f} cap={cap_kwh}kWh P={p_kw}kW')
        print(f'  电能量套利     = {energy_arb:>14,.0f} 元')
        print(f'  - 系统运行费   = {sys_opex_yr:>14,.0f} 元')
        print(f'  + 容量电价     = {cap_yr:>14,.0f} 元')
        print(f'  = F (折算收益) = {F_input:>14,.0f} 元   → 写入 结果输出-1!AP4')
        print(f'  弃电率={curt_rate} (默认 R16=1, F=电能量净收益)')
        print()

    app = xw.App(visible=visible, add_book=False)
    app.display_alerts = False
    try:
        wb  = app.books.open(template_path)
        sen = wb.sheets['敏感性']
        res = wb.sheets['结果输出-1']
        core = wb.sheets['核心输入']

        # 写固定参数到 敏感性 sheet（让模板里依赖它的公式也对）
        sen.range('Q9').value  = p_kw  / 1000.0   # 交流 MW
        sen.range('Q10').value = cap_kwh / 1000.0 # 直流 MWh
        sen.range('Q16').value = curt_rate
        # 覆写 核心输入 B10/B11，让财评按真实项目容量算
        core.range('B10').value = p_kw  / 1000.0
        core.range('B11').value = cap_kwh / 1000.0

        # 直接驱动 结果输出-1（绕过宏的 Part 1）
        res.range('AP4').value = F_input
        res.range('AA4').value = p_kw
        res.range('AB4').value = cap_kwh
        # —— 修复：写入 LP 的真实循环次数到 AU4/AV4（之前默认 350）——
        res.range('AU4').value = float(cycles)
        res.range('AV4').value = float(cycles)

        def get_payback(K26):
            res.range('K26').value = K26
            app.calculate()
            return res.range('D22').value   # = '经评_15年-NO'!F220, 全投资税后回收期(年)

        results = {}
        for target in targets:
            lo, hi = cost_lo, cost_hi
            mid = (lo + hi) / 2
            yrs = None
            for it in range(max_iter):
                mid = (lo + hi) / 2
                yrs = get_payback(mid)
                if yrs is None:
                    break
                if abs(yrs - target) < tol:
                    break
                if yrs > target:
                    hi = mid
                else:
                    lo = mid
            ok = (yrs is not None) and (abs(yrs - target) <= 0.5)
            results[target] = round(mid, 4) if ok else None
            if verbose:
                tag = '✓' if ok else '✗'
                yrs_s = f'{yrs:.2f}' if yrs is not None else 'NA'
                print(f'  {tag} 目标 {target:>2}年 → 总造价 = {mid:.4f} 元/Wh  '
                      f'(收敛回收期 {yrs_s} 年, {it+1} 轮)')

        wb.close()
    finally:
        app.quit()

    return {
        'F_折算收益': round(F_input, 0),
        'capex_元/Wh': results,
    }


def compute_capex_batch(scenarios, cap_kwh, p_kw,
                        targets=(8, 10, 15),
                        template_path=DEFAULT_TEMPLATE,
                        curt_rate=0.20,
                        DOD=DOD_DEFAULT, RTE=RTE_DEFAULT, DIS_EFF=DIS_EFF_DEFAULT,
                        sys_opex_per_kwh_dis=SYS_OPEX_PER_KWH_DEFAULT,
                        cap_price_per_kw_yr=CAP_PRICE_PER_KW_YR_DEFAULT,
                        tol=0.01, max_iter=25,
                        cost_lo=0.3, cost_hi=3.0,
                        visible=False, verbose=True):
    """
    批量版：对多个 (charge_price, discharge_price, cycles) 情景跑同样的二分。
    复用同一个 Excel 实例，速度比循环调 compute_capex 快得多。

    scenarios: list of dict, 每项含 keys: 'label', 'charge_price', 'discharge_price', 'cycles'
    返回：list of dict，每项含 'label', 'F', and 'capex_<year>'
    """
    import pandas as pd

    if not template_path or not os.path.exists(template_path):
        raise FileNotFoundError(f'模板未找到: {template_path}')

    app = xw.App(visible=visible, add_book=False)
    app.display_alerts = False
    rows = []
    try:
        wb  = app.books.open(template_path)
        sen = wb.sheets['敏感性']
        res = wb.sheets['结果输出-1']
        core = wb.sheets['核心输入']

        # 一次性写固定参数
        sen.range('Q9').value  = p_kw  / 1000.0
        sen.range('Q10').value = cap_kwh / 1000.0
        sen.range('Q16').value = curt_rate
        res.range('AA4').value = p_kw
        res.range('AB4').value = cap_kwh
        # 覆写 核心输入 B10/B11
        core.range('B10').value = p_kw  / 1000.0
        core.range('B11').value = cap_kwh / 1000.0

        def get_payback(K26):
            res.range('K26').value = K26
            app.calculate()
            return res.range('D22').value

        for sc in scenarios:
            cp = sc['charge_price']; dp = sc['discharge_price']; cy = sc['cycles']
            # 优先用 caller 显式传的 F（来自 LP 真实结果）；否则用简化公式估算
            if 'F' in sc and sc['F'] is not None:
                F_input = sc['F']
            else:
                annual_dis  = cap_kwh * DOD * DIS_EFF * cy          # 循环为放电基础(模板口径)
                energy_arb  = dp * annual_dis - cp * annual_dis / RTE
                sys_opex_yr = sys_opex_per_kwh_dis * annual_dis
                cap_yr      = cap_price_per_kw_yr * p_kw
                F_input     = energy_arb - sys_opex_yr + cap_yr
            res.range('AP4').value = F_input
            # —— 修复：写入 LP 真实循环次数 ——
            res.range('AU4').value = float(cy)
            res.range('AV4').value = float(cy)

            row = {'label': sc.get('label', ''),
                   '充电电价': cp, '放电电价': dp, '循环次数': cy,
                   'F_折算收益(元)': round(F_input, 0)}
            for target in targets:
                lo, hi = cost_lo, cost_hi
                mid = (lo + hi) / 2
                yrs = None
                for _ in range(max_iter):
                    mid = (lo + hi) / 2
                    yrs = get_payback(mid)
                    if yrs is None: break
                    if abs(yrs - target) < tol: break
                    if yrs > target: hi = mid
                    else:            lo = mid
                ok = (yrs is not None) and (abs(yrs - target) <= 0.5)
                row[f'造价_{target}年(元/Wh)'] = round(mid, 4) if ok else None
            rows.append(row)
            if verbose:
                cells = ' | '.join(f'{t}年={row[f"造价_{t}年(元/Wh)"]}' for t in targets)
                print(f'  {row["label"]:>20}  F={row["F_折算收益(元)"]:>11,.0f}  {cells}')

        wb.close()
    finally:
        app.quit()

    return pd.DataFrame(rows)


def grid_scan_npv(
    df_data, total_curt_kwh, data_days,
    cap_grid_mwh,                  # list, e.g. [7, 10, 14, 20, 28]
    dur_grid_h,                    # list, e.g. [1, 1.5, 2, 3, 4, 6]
    c_B_per_kwh=600.0,             # 直流侧（电池+BMS+直流配电）单价 元/kWh
    c_P_per_kw=200.0,              # 交流侧（PCS+变压器+交流配电）单价 元/kW
    other_fixed_per_wh=0.0,        # 其他固定造价（建安/线路/咨询） 元/Wh，按总容量摊
    threshold=0.0,                 # LP 价差门槛
    DOD=0.90,
    CHG_EFF=0.92, DIS_EFF=0.92,
    sys_opex_per_kwh_dis=0.04,
    cap_price_per_kw_yr=0.0,
    curt_rate=0.20,
    template_path=DEFAULT_TEMPLATE,
    visible=False, verbose=True,
    npv_cell='F233',               # = '经评_15年-NO'!F233 (NPV-全投资税后)
    irr_cell='F215',               # IRR-全投资(税后)
    payback_cell='F220',           # 回收期-全投资(税后)
    block_during_curt=True,        # 弃电时段禁止放电
    forbid_simul=True,             # 同时刻禁止同时充放 (MILP)
    daily_one_cycle=True,          # 一天一充一放 (主流光储口径)
):
    """
    cap × dur 网格扫描：
      1) 对每个 (cap, dur) 跑月度 LP，得到 充/放电价、循环次数、年化电能量收益
      2) K26 = c_B/1000 + c_P/(dur*1000) + other_fixed
      3) 写入 经评模板 ⇒ 调用 Excel 重算 ⇒ 读 NPV/IRR/回收期
      4) 返回 DataFrame，可画热力图找 NPV 最优点

    依赖外部函数 solve_month_lp（在 notebook Cell 4 定义），必须传入。
    返回的 DataFrame 含每个网格点的指标。
    """
    import pandas as pd, numpy as np
    if not template_path or not os.path.exists(template_path):
        raise FileNotFoundError(f'模板未找到: {template_path}')

    # 优先从 caller 拿（兼容 notebook 旧调用），否则用 core_lp
    import inspect
    frame = inspect.currentframe().f_back
    solve_month_lp = frame.f_globals.get('solve_month_lp')
    if solve_month_lp is None:
        try:
            from core_lp import solve_month_lp
        except ImportError:
            raise RuntimeError('需要 solve_month_lp（在 notebook Cell 4 或 core_lp.py 中定义）')

    RTE = CHG_EFF * DIS_EFF

    # ---------- Step 1: LP per (cap, dur) ----------
    if verbose:
        print(f'网格: {len(cap_grid_mwh)} cap × {len(dur_grid_h)} dur = '
              f'{len(cap_grid_mwh)*len(dur_grid_h)} 个组合')
        print(f'参数: c_B={c_B_per_kwh}元/kWh  c_P={c_P_per_kw}元/kW  '
              f'其他={other_fixed_per_wh}元/Wh  门槛={threshold}')
        print('-' * 80)

    pts = []
    for cap_mwh in cap_grid_mwh:
        for dur_h in dur_grid_h:
            cap_kwh = cap_mwh * 1000.0
            p_kw    = cap_kwh / dur_h

            # 月度 LP，按现有约定
            if 'datetime' in df_data.columns:
                ymcol = df_data['datetime'].dt.to_period('M')
            else:
                # 不能 日期+时×1小时: 15min 数据「时」是槽序号 0~95, 月末几天的槽会被划进下个月
                from core_lp import _build_time_axis
                ymcol = _build_time_axis(df_data['日期'], df_data['时'])[0].dt.to_period('M')

            chg_c = np.zeros(len(df_data)); chg_n = np.zeros(len(df_data))
            dis   = np.zeros(len(df_data)); soc   = np.zeros(len(df_data))
            _carry_soc = None      # ★ 块间 soc carry, 避免月块边界凭空注电
            for ym in ymcol.unique():
                idx = (ymcol == ym).values
                d = df_data[idx]
                res = solve_month_lp(
                    d['售电价(元/kWh)'].values,
                    d['储能售电价(元/kWh)'].values,
                    d['弃电量(kW)'].values,
                    d['风光实发功率(kW)'].values,
                    cap_kwh, p_kw, threshold,
                    DOD=DOD, CHG_EFF=CHG_EFF, DIS_EFF=DIS_EFF,
                    block_during_curt=block_during_curt,
                    forbid_simul=forbid_simul,
                    daily_one_cycle=daily_one_cycle,
                    soc_init=_carry_soc,
                )
                chg_c[idx] = res['chg_curt_kw']
                chg_n[idx] = res['chg_nonc_kw']
                dis[idx]   = res['discharge_kw']
                soc[idx]   = res['soc_kwh']
                _carry_soc = float(res['soc_kwh'][-1]) if len(res['soc_kwh']) > 0 else None

            from core_lp import charge_price
            sell_pv  = charge_price(df_data['售电价(元/kWh)'].values)   # 与 LP 同口径: 负电价按原值
            sell_ess = np.maximum(df_data['储能售电价(元/kWh)'].values, 0.0)
            total_chg = chg_c.sum() + chg_n.sum()
            total_dis = dis.sum()
            revenue   = (dis * sell_ess).sum()
            cost_pv   = (chg_n * sell_pv).sum()
            energy_pl = revenue - cost_pv
            avg_chg = cost_pv / total_chg if total_chg > 0 else 0.0
            avg_dis = revenue   / total_dis if total_dis > 0 else 0.0
            scale   = 365.0 / data_days if data_days > 0 else 1.0
            ann_pl  = energy_pl * scale
            ann_dis = total_dis * scale
            ann_chg = total_chg * scale
            cycles  = (total_dis / (cap_kwh * DOD * DIS_EFF)) * scale   # 模板口径(放电基础)

            sys_opex_yr = sys_opex_per_kwh_dis * ann_dis
            cap_yr      = cap_price_per_kw_yr * p_kw
            F_input     = ann_pl - sys_opex_yr + cap_yr
            K26 = c_B_per_kwh / 1000.0 + c_P_per_kw / (dur_h * 1000.0) + other_fixed_per_wh
            total_capex = K26 * cap_kwh * 1000  # 元 (kWh × 1000 = Wh)

            pts.append({
                '容量(MWh)': cap_mwh, '时长(h)': dur_h, 'P_rated(kW)': p_kw,
                'C-rate': round(1.0/dur_h, 3),
                '充电电价': round(avg_chg, 4),
                '放电电价': round(avg_dis, 4),
                '年循环': round(cycles, 1),
                '年放电(MWh)': round(ann_dis/1000, 1),
                '年化电能量收益(元)': round(ann_pl, 0),
                '系统运行费(元)': round(sys_opex_yr, 0),
                'F_折算收益(元)':   round(F_input, 0),
                'K26(元/Wh)':       round(K26, 4),
                '总造价(万元)':     round(total_capex/10000, 1),
            })
            if verbose:
                print(f'  cap={cap_mwh:>4.1f}MWh dur={dur_h:>3.1f}h '
                      f'P={p_kw:>6.0f}kW  循环={cycles:>5.1f}  '
                      f'F={F_input:>11,.0f}  K26={K26:.3f}元/Wh  '
                      f'capex={total_capex/10000:>7.1f}万元')

    df_pts = pd.DataFrame(pts)

    # ---------- Step 2: 调用 Excel 算 NPV/IRR/回收期 ----------
    if verbose:
        print(f'\n调 Excel 算 NPV...')

    app = xw.App(visible=visible, add_book=False)
    app.display_alerts = False
    try:
        wb  = app.books.open(template_path)
        sen = wb.sheets['敏感性']
        res_ws = wb.sheets['结果输出-1']
        fin_ws = wb.sheets['经评_15年-NO']
        core   = wb.sheets['核心输入']

        sen.range('Q16').value = curt_rate

        npvs, irrs, paybacks = [], [], []
        for _, row in df_pts.iterrows():
            cap_kwh = row['容量(MWh)'] * 1000.0
            p_kw    = row['P_rated(kW)']
            # —— 关键：覆写 核心输入 B10/B11，让财评按真实项目容量算（否则按默认 1MWh）——
            core.range('B10').value = p_kw  / 1000.0   # MW
            core.range('B11').value = cap_kwh / 1000.0 # MWh
            sen.range('Q9').value  = p_kw  / 1000.0
            sen.range('Q10').value = cap_kwh / 1000.0
            res_ws.range('AA4').value = p_kw
            res_ws.range('AB4').value = cap_kwh
            res_ws.range('AP4').value = row['F_折算收益(元)']
            res_ws.range('AU4').value = float(row['年循环'])
            res_ws.range('AV4').value = float(row['年循环'])
            res_ws.range('K26').value = row['K26(元/Wh)']
            app.calculate()
            npvs.append(fin_ws.range(npv_cell).value)
            irrs.append(fin_ws.range(irr_cell).value)
            paybacks.append(fin_ws.range(payback_cell).value)
            if verbose:
                npv = npvs[-1]; irr = irrs[-1]; pb = paybacks[-1]
                # F233 单位是万元（G206 已是万元单位），不再 /10000
                npv_s = f'{npv:>9,.1f}' if npv is not None else '      NA'
                irr_s = f'{irr*100:>6.2f}%' if irr is not None else '    NA'
                pb_s  = f'{pb:>5.2f}y'      if pb  is not None else '   NA'
                print(f'  cap={row["容量(MWh)"]:>4.1f}MWh dur={row["时长(h)"]:>3.1f}h  '
                      f'NPV={npv_s}万元  IRR={irr_s}  回收期={pb_s}')

        # F233 单位是万元
        df_pts['NPV-15年税后(万元)'] = [round(v, 1) if v is not None else None for v in npvs]
        df_pts['IRR-15年税后(%)']    = [round(v*100, 2) if v is not None else None for v in irrs]
        df_pts['回收期-15年税后(年)'] = [round(v, 2)     if v is not None else None for v in paybacks]
        wb.close()
    finally:
        app.quit()

    return df_pts


if __name__ == '__main__':
    # 示例：14MWh-2h, thr=0.20 那一行（来自 notebook 输出）
    out = compute_capex(
        charge_price    = 0.0112,
        discharge_price = 0.4963,
        cycles          = 340.1,
        cap_kwh         = 14000,
        p_kw            = 7000,
    )
    print()
    print('=== 结果 ===')
    print(out)
