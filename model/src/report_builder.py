# -*- coding: utf-8 -*-
"""
光储一体优化定容模型 — 报告生成脚本
融和元储  |  版本 v2.0

功能：
  1. LP 套利扫描（弃电时段禁放）
  2. 经评 NPV/IRR/回收期（全投资 + 资本金双口径）
  3. 8/10/15 年造价反求（二分法）
  4. NPV 拐点对偶图（边际分析）
  5. 8760h 逐时策略 log

机制电价公式：
  p_avg = Σ(出力_t × p_node_t) / Σ(出力_t)
  p_settled[t] = p_node[t] + (1−ratio) × (p_mech − p_avg)
"""
import os, sys, time, glob as _glob
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import warnings; warnings.filterwarnings('ignore')

import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from datetime import datetime
import xlwings as xw

from core_lp import load_standard_data, run_one_point, solve_month_lp
from capex_solver import compute_capex_batch

SRC_DIR  = os.path.dirname(os.path.abspath(__file__))
ROOT     = os.path.dirname(SRC_DIR)
DATA_DIR = os.path.join(ROOT, 'data')
OUT_DIR  = os.path.join(ROOT, 'output')
os.makedirs(OUT_DIR, exist_ok=True)

# ── 数据文件自动探测（ENV > 目录自动匹配）──────────────────────────────
_data_env = (os.environ.get('DATA_FILE') or '').strip()
if _data_env and os.path.exists(_data_env):
    DATA_FILE = _data_env
else:
    _cands = (sorted(_glob.glob(os.path.join(DATA_DIR, '*标准数据*.xlsx'))) or
              sorted(_glob.glob(os.path.join(DATA_DIR, '*.xlsx'))))
    DATA_FILE = _cands[0] if _cands else os.path.join(DATA_DIR, '标准数据.xlsx')

# ── 经评模板（capex_solver 内部也会自动搜 data/）───────────────────────
_tpl_env = (os.environ.get('TEMPLATE_FILE') or '').strip()
if _tpl_env and os.path.exists(_tpl_env):
    TEMPLATE = _tpl_env
else:
    _tcands = sorted(_glob.glob(os.path.join(DATA_DIR, '*经评*模板*.xlsm')))
    TEMPLATE = _tcands[0] if _tcands else os.path.join(DATA_DIR, '经评测算模板.xlsm')

# ============================================================
# 参数（全部支持环境变量覆盖）
def _envf(key, default):
    v = os.environ.get(key)
    try:
        return float(v) if v not in (None, '') else default
    except (TypeError, ValueError):
        return default

def _envb(key, default):
    v = (os.environ.get(key) or '').strip().lower()
    if v in ('1', 'true', 'yes', 'on'):  return True
    if v in ('0', 'false', 'no', 'off'): return False
    return default

DUR_FIXED = _envf('DUR', 2.0)
_K26      = _envf('K26', 0.70)

PARAMS = {
    'K26_by_dur': {2.0: _K26, 4.0: _K26},
    'K26_total':           _K26,
    'dur_fixed':           DUR_FIXED,
    'cap_grid_mwh':        [1, 5, 10, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 28, 30, 35, 40, 45, 50],
    'log_caps_mwh':        [1, 15],
    'threshold':           _envf('THRESHOLD', 0.20),
    'DOD':                 _envf('DOD', 0.90),
    'CHG_EFF':             _envf('CHG_EFF', 0.92),
    'DIS_EFF':             _envf('DIS_EFF', 0.92),
    'sys_opex_per_kwh_dis': _envf('SYS_OPEX', 0.0),
    'curt_rate':           _envf('CURT_RATE', 0.20),
    'block_during_curt':   _envb('BLOCK_CURT', True),
    'forbid_simul':        _envb('FORBID_SIMUL', True),
    'daily_one_cycle':     _envb('DAILY_ONE_CYCLE', True),
    'mech_price':          _envf('MECH_PRICE', 0.3949),
    'mech_ratio':          _envf('MECH_RATIO', 0.80),
    'mech_note':           os.environ.get('MECH_NOTE', '存量光伏（2025前并网），增量光伏请改为 0.261'),
    'capture_rate':        _envf('CAPTURE', 0.90),
    'share_ratio':         _envf('SHARE', 0.90),
}

OUT_FILE = os.path.join(OUT_DIR,
    f'光储优化结果_{int(DUR_FIXED)}h_{datetime.now().strftime("%m%d_v1")}.xlsx')

print('=' * 76)
print(f'光储一体优化定容模型  |  融和元储')
print(f'  dur={DUR_FIXED}h 系统  |  cap 网格 = {PARAMS["cap_grid_mwh"]} MWh')
print(f'  K26 = {PARAMS["K26_total"]} 元/Wh')
print(f'  门槛 = {PARAMS["threshold"]}  弃电禁放 = {PARAMS["block_during_curt"]}')
print(f'  数据文件: {os.path.basename(DATA_FILE)}')
print('=' * 76)

# ============================================================
# 1. 数据加载 + 机制电价计算
# ============================================================
print('\n[1/5] 加载数据 + 计算机制结算电价')
df_data, data_days, actual, curt, theo = load_standard_data(DATA_FILE)
_DT = float(df_data.attrs.get('dt_hours', 1.0))     # actual/curt/theo 是逐槽 kW 求和, × 步长才是电量
print(f'  {len(df_data)} 行 / 弃电率 {curt/theo:.1%}')

p_node    = df_data['售电价(元/kWh)'].values
pv_actual = df_data['风光实发功率(kW)'].values
total_gen = pv_actual.sum()
p_avg_weighted = (pv_actual * p_node).sum() / total_gen if total_gen > 0 else p_node.mean()
print(f'  发电量加权节点电价 p_avg = {p_avg_weighted:.4f} 元/kWh')

mech_shift = PARAMS['mech_ratio'] * (PARAMS['mech_price'] - p_avg_weighted)
print(f'  机制电价偏移 = {PARAMS["mech_ratio"]:.0%} × ({PARAMS["mech_price"]} − {p_avg_weighted:.4f})'
      f' = {mech_shift:+.4f} 元/kWh')

df_data['结算电价(元/kWh)']   = df_data['售电价(元/kWh)'] + mech_shift
df_data['储能售电价(元/kWh)'] = df_data['结算电价(元/kWh)']

p_settled_weighted = (pv_actual * df_data['结算电价(元/kWh)'].values).sum() / total_gen \
                     if total_gen > 0 else df_data['结算电价(元/kWh)'].mean()
p_settled_check = (1 - PARAMS['mech_ratio']) * p_avg_weighted \
                  + PARAMS['mech_ratio'] * PARAMS['mech_price']

print(f'  结算电价 光伏加权 {p_settled_weighted:.4f} (= {p_settled_check:.4f} 公式自洽)')

# ============================================================
# 2. cap 扫描
# ============================================================
DUR = PARAMS['dur_fixed']
K26 = PARAMS['K26_by_dur'].get(DUR, PARAMS['K26_total'])
print(f'  dur={DUR}h → K26={K26} 元/Wh')

def _run_lp_one(cap_mwh):
    cap_kwh = cap_mwh * 1000; p_kw = cap_kwh / DUR
    m = run_one_point(
        df_data, cap_kwh, p_kw, threshold=PARAMS['threshold'],
        DOD=PARAMS['DOD'], CHG_EFF=PARAMS['CHG_EFF'], DIS_EFF=PARAMS['DIS_EFF'],
        sys_opex_per_kwh=PARAMS['sys_opex_per_kwh_dis'],
        total_curt_kwh=curt, data_days=data_days,
        price_col='结算电价(元/kWh)',
        block_during_curt=PARAMS['block_during_curt'],
        forbid_simul=PARAMS['forbid_simul'],
        daily_one_cycle=PARAMS['daily_one_cycle'],
        capture_rate=PARAMS['capture_rate'],
        share_ratio=PARAMS['share_ratio'],
    )
    return {
        'cap(MWh)': cap_mwh, 'P(MW)': p_kw/1000, 'dur(h)': DUR,
        '充电电价': m['充电加权电价'], '放电电价': m['放电加权电价'],
        '年循环': m['年循环'],
        '年化电能量收益(元)': m['年化电能量收益(元)'],
        'F_折算收益(元)': m['F_折算收益(元)'],
        '弃电消纳率': m['弃电消纳率'],
        'CAPEX(万元)': round(K26 * cap_kwh * 1000 / 10000, 1),
    }

print(f'\n[2/5] 自动加密扫描 cap (粗→密 两阶段)')
COARSE = PARAMS['cap_grid_mwh']
print(f'  Phase 1 粗扫: {COARSE} MWh')
metrics_rows = []
for cap_mwh in COARSE:
    t0 = time.time()
    row = _run_lp_one(cap_mwh)
    metrics_rows.append(row)
    print(f'  cap={cap_mwh:>6.2f}MWh F={row["F_折算收益(元)"]/10000:>6.1f}万 ({time.time()-t0:.1f}s)')
df_scan = pd.DataFrame(metrics_rows)

# ============================================================
# 3. Excel 算 NPV/IRR/回收期
# ============================================================
print('\n[3/5] Excel NPV 计算（Phase 2 加密 + 全投资 + 资本金）...')
t0 = time.time()

import shutil, tempfile as _tmp
_tmp_tpl = os.path.join(_tmp.gettempdir(), '_report_calc.xlsm')
try: shutil.copy2(TEMPLATE, _tmp_tpl)
except PermissionError: pass

app = xw.App(visible=False, add_book=False); app.display_alerts = False
try:
    wb_x = app.books.open(_tmp_tpl if os.path.exists(_tmp_tpl) else TEMPLATE)
    rs = wb_x.sheets['结果输出-1']; fn = wb_x.sheets['经评_15年-NO']
    sn = wb_x.sheets['敏感性']; co = wb_x.sheets['核心输入']
    sn.range('Q16').value = PARAMS['curt_rate']

    def _calc_one(r):
        cap_kwh = r['cap(MWh)'] * 1000; p_kw = cap_kwh / DUR
        co.range('B10').value = p_kw / 1000.0
        co.range('B11').value = cap_kwh / 1000.0
        sn.range('Q9').value  = p_kw / 1000.0
        sn.range('Q10').value = cap_kwh / 1000.0
        rs.range('AA4').value = p_kw
        rs.range('AB4').value = cap_kwh
        rs.range('AP4').value = r['F_折算收益(元)']
        rs.range('AU4').value = r['年循环']; rs.range('AV4').value = r['年循环']
        rs.range('K26').value = K26
        app.calculate()
        return {
            'NPV_全': fn.range('F233').value, 'IRR_全': fn.range('F215').value,
            'PB_全':  fn.range('F220').value,
            'NPV_资': fn.range('F235').value, 'IRR_资': fn.range('F217').value,
            'PB_资':  fn.range('F222').value,
        }

    # Phase 1 粗扫
    NPV_quan, IRR_quan, PB_quan, NPV_zi, IRR_zi, PB_zi = [], [], [], [], [], []
    for _, r in df_scan.iterrows():
        out = _calc_one(r)
        NPV_quan.append(out['NPV_全']); IRR_quan.append(out['IRR_全']); PB_quan.append(out['PB_全'])
        NPV_zi.append(out['NPV_资']);   IRR_zi.append(out['IRR_资']);   PB_zi.append(out['PB_资'])

    df_scan['全投资NPV(税后,万元)']  = [round(v, 2) for v in NPV_quan]
    df_scan['全投资IRR(税后,%)']     = [round(v*100, 2) for v in IRR_quan]
    df_scan['全投资回收期(税后,年)'] = [round(v, 2) for v in PB_quan]
    df_scan['资本金NPV(税后,万元)']  = [round(v, 2) for v in NPV_zi]
    df_scan['资本金IRR(税后,%)']     = [round(v*100, 2) for v in IRR_zi]
    df_scan['资本金回收期(税后,年)'] = [round(v, 2) for v in PB_zi]

    pv_share_coef = PARAMS['capture_rate'] * (1.0 - PARAMS['share_ratio'])
    df_scan['15年光伏总增收(万元)'] = (
        df_scan['年化电能量收益(元)'].astype(float) * pv_share_coef * 15.0 / 1e4
    ).round(1)

    # Phase 2 加密
    quan_best_idx = df_scan['全投资NPV(税后,万元)'].idxmax()
    zi_best_idx   = df_scan['资本金NPV(税后,万元)'].idxmax()
    refine_centers = sorted(set([df_scan.loc[quan_best_idx, 'cap(MWh)'],
                                  df_scan.loc[zi_best_idx,   'cap(MWh)']]))
    print(f'\n  Phase 2 加密扫: 中心={refine_centers}, ±5 MWh 步长 1')

    extra_caps = set()
    for ctr in refine_centers:
        for off in range(-5, 6):
            cap_new = ctr + off
            if cap_new > 0 and cap_new not in df_scan['cap(MWh)'].values:
                extra_caps.add(cap_new)

    extra_rows = []
    for cap_mwh in sorted(extra_caps):
        t1 = time.time()
        r = _run_lp_one(cap_mwh)
        out = _calc_one(r)
        r['全投资NPV(税后,万元)']  = round(out['NPV_全'], 2)
        r['全投资IRR(税后,%)']     = round(out['IRR_全']*100, 2)
        r['全投资回收期(税后,年)'] = round(out['PB_全'], 2)
        r['资本金NPV(税后,万元)']  = round(out['NPV_资'], 2)
        r['资本金IRR(税后,%)']     = round(out['IRR_资']*100, 2)
        r['资本金回收期(税后,年)'] = round(out['PB_资'], 2)
        pv_coef = PARAMS['capture_rate'] * (1.0 - PARAMS['share_ratio'])
        r['15年光伏总增收(万元)'] = round(r['年化电能量收益(元)'] * pv_coef * 15.0 / 1e4, 1)
        extra_rows.append(r)
        print(f'  cap={cap_mwh:>6.2f}MWh  NPV全={r["全投资NPV(税后,万元)"]:>7.1f}  '
              f'NPV资={r["资本金NPV(税后,万元)"]:>7.1f}  ({time.time()-t1:.1f}s)')

    if extra_rows:
        df_scan = pd.concat([df_scan, pd.DataFrame(extra_rows)], ignore_index=True)
        df_scan = df_scan.sort_values('cap(MWh)').reset_index(drop=True)
    wb_x.close()
finally:
    app.quit()

print(f'\n  完成 {time.time()-t0:.1f}s; 总扫描点 {len(df_scan)}')
print(df_scan[['cap(MWh)', '全投资NPV(税后,万元)', '全投资IRR(税后,%)',
               '资本金NPV(税后,万元)', '资本金IRR(税后,%)']].to_string(index=False))

# 最优 & plateau
best_quan_idx = df_scan['全投资NPV(税后,万元)'].idxmax()
best_zi_idx   = df_scan['资本金NPV(税后,万元)'].idxmax()
best_quan = df_scan.loc[best_quan_idx]
best_zi   = df_scan.loc[best_zi_idx]

npv_max_q = df_scan['全投资NPV(税后,万元)'].max()
plateau_q = df_scan[df_scan['全投资NPV(税后,万元)'] >= 0.95 * npv_max_q]
plateau_q_lo = plateau_q['cap(MWh)'].min()
plateau_q_hi = plateau_q['cap(MWh)'].max()

npv_max_z = df_scan['资本金NPV(税后,万元)'].max()
plateau_z = df_scan[df_scan['资本金NPV(税后,万元)'] >= 0.95 * npv_max_z]
plateau_z_lo = plateau_z['cap(MWh)'].min()
plateau_z_hi = plateau_z['cap(MWh)'].max()

print(f'\n★ 全投资 NPV 最优: cap={best_quan["cap(MWh)"]} MWh, '
      f'NPV={best_quan["全投资NPV(税后,万元)"]:.1f}万, '
      f'IRR={best_quan["全投资IRR(税后,%)"]:.2f}%')
print(f'  95% plateau: cap ∈ [{plateau_q_lo}, {plateau_q_hi}] MWh')
print(f'★ 资本金 NPV 最优: cap={best_zi["cap(MWh)"]} MWh, '
      f'NPV={best_zi["资本金NPV(税后,万元)"]:.1f}万, '
      f'IRR={best_zi["资本金IRR(税后,%)"]:.2f}%')
print(f'  95% plateau: cap ∈ [{plateau_z_lo}, {plateau_z_hi}] MWh')

best    = best_quan
sel_cap = best['cap(MWh)'] * 1000
sel_p   = sel_cap / DUR

# ============================================================
# 4. 8/10/15 年造价反求
# ============================================================
CAPEX_TARGETS = (8, 10, 15)

def _capex_scan(label, cap_mwh, charge_price, discharge_price, cycles, F):
    cap_kwh_loc = cap_mwh * 1000; p_kw_loc = cap_kwh_loc / DUR
    sc = [{'label': label, 'charge_price': charge_price, 'discharge_price': discharge_price,
            'cycles': cycles, 'F': F}]
    return compute_capex_batch(
        sc, cap_kwh=cap_kwh_loc, p_kw=p_kw_loc,
        targets=CAPEX_TARGETS, template_path=TEMPLATE,
        curt_rate=PARAMS['curt_rate'], DOD=PARAMS['DOD'],
        RTE=PARAMS['CHG_EFF']*PARAMS['DIS_EFF'],
        sys_opex_per_kwh_dis=PARAMS['sys_opex_per_kwh_dis'],
        cap_price_per_kw_yr=0.0, visible=False, verbose=False)

print(f'\n[4/5] 8/10/15 年造价反求')
t0 = time.time()
print(f'  ▶ 全投资最优 @ {best_quan["cap(MWh)"]} MWh')
df_capex_quan = _capex_scan(
    f'全投资最优_cap{best_quan["cap(MWh)"]:.0f}MWh',
    best_quan['cap(MWh)'],
    best_quan['充电电价'], best_quan['放电电价'],
    best_quan['年循环'],   best_quan['F_折算收益(元)'])

print(f'  ▶ 资本金最优 @ {best_zi["cap(MWh)"]} MWh')
df_capex_zi = _capex_scan(
    f'资本金最优_cap{best_zi["cap(MWh)"]:.0f}MWh',
    best_zi['cap(MWh)'],
    best_zi['充电电价'], best_zi['放电电价'],
    best_zi['年循环'],   best_zi['F_折算收益(元)'])

df_capex = df_capex_quan
print(f'  完成 {time.time()-t0:.1f}s')
for label, df_cx in (('全投资最优', df_capex_quan), ('资本金最优', df_capex_zi)):
    print(f'  [{label}]')
    for tgt in CAPEX_TARGETS:
        col = f'造价_{tgt}年(元/Wh)'
        if col in df_cx.columns:
            bnd = df_cx.iloc[0][col]
            if bnd is not None and not pd.isna(bnd):
                print(f'    {tgt:>2} 年 → {bnd:.4f} 元/Wh')
            else:
                print(f'    {tgt:>2} 年 → 不可达')

# ============================================================
# 5. 8760h log
# ============================================================
print(f'\n[5/5] 8760h 调度时序 @ {PARAMS["log_caps_mwh"]} MWh')

def gen_hourly_log(cap_mwh):
    cap_kwh = cap_mwh * 1000; p_kw = cap_kwh / DUR
    chg_c = np.zeros(len(df_data)); chg_n = np.zeros(len(df_data))
    dis_a = np.zeros(len(df_data)); soc_a = np.zeros(len(df_data))
    _carry_soc = None      # ★ 块间 soc carry, 避免月块边界凭空注电
    for ym in df_data['_ym'].unique():
        idx = (df_data['_ym'] == ym).values
        d = df_data[idx]
        res = solve_month_lp(
            d['结算电价(元/kWh)'].values,
            d['结算电价(元/kWh)'].values,
            d['弃电量(kW)'].values, d['风光实发功率(kW)'].values,
            cap_kwh, p_kw, PARAMS['threshold'],
            DOD=PARAMS['DOD'], CHG_EFF=PARAMS['CHG_EFF'], DIS_EFF=PARAMS['DIS_EFF'],
            block_during_curt=PARAMS['block_during_curt'],
            forbid_simul=PARAMS['forbid_simul'],
            daily_one_cycle=PARAMS['daily_one_cycle'],
            soc_init=_carry_soc,
        )
        chg_c[idx] = res['chg_curt_kw']; chg_n[idx] = res['chg_nonc_kw']
        dis_a[idx] = res['discharge_kw']; soc_a[idx] = res['soc_kwh']
        _carry_soc = float(res['soc_kwh'][-1]) if len(res['soc_kwh']) > 0 else None

    p_settled = df_data['结算电价(元/kWh)'].values
    revenue_t = dis_a * p_settled
    cost_t    = chg_n * p_settled
    cf_t      = revenue_t - cost_t
    log_df = pd.DataFrame({
        '日期':             df_data['日期'].dt.strftime('%Y-%m-%d').values,
        '时':               df_data['时'].values,
        '光伏实发(kW)':    df_data['风光实发功率(kW)'].values,
        '光伏理论(kW)':    df_data['风光理论功率(kW)'].values,
        '弃电量(kW)':       df_data['弃电量(kW)'].values,
        '节点电价(元/kWh)': df_data['售电价(元/kWh)'].values,
        '结算电价(元/kWh)': p_settled,
        '弃电充电(kW)':    chg_c,
        '转移充电(kW)':    chg_n,
        '总充电(kW)':      chg_c + chg_n,
        '放电(kW)':         dis_a,
        'SOC(kWh)':         soc_a,
        '放电收入(元)':     revenue_t,
        '转移充成本(元)':   cost_t,
        '净现金流(元)':     cf_t,
    })
    for c in log_df.columns[2:]:
        if log_df[c].dtype.kind in 'fc':
            log_df[c] = log_df[c].round(2)
    return log_df

log_caps_set = sorted(set(PARAMS['log_caps_mwh']) | {best['cap(MWh)']})
log_dict = {}
for c in log_caps_set:
    tag = ' (★最优)' if c == best['cap(MWh)'] else ''
    print(f'  跑 {c} MWh log{tag}...')
    log_dict[c] = gen_hourly_log(c)

# ============================================================
# 写 Excel
# ============================================================
print(f'\n[输出] {OUT_FILE}')

FILL_TITLE    = PatternFill('solid', fgColor='D9E1F2')
FILL_HDR      = PatternFill('solid', fgColor='BDD7EE')
FILL_GOLD     = PatternFill('solid', fgColor='FFE699')
FILL_PLATEAU_Q = PatternFill('solid', fgColor='C6EFCE')
FILL_PLATEAU_Z = PatternFill('solid', fgColor='FFEB9C')
BOLD = Font(bold=True)
RED  = Font(bold=True, color='C00000')

wb = openpyxl.Workbook()

# ── Sheet 1: 边界条件 ──────────────────────────────────────────
ws = wb.active; ws.title = '边界条件'
rows = [
    ('类别', '参数', '值', '单位', '说明'),
    ('数据', '数据文件', os.path.basename(DATA_FILE), '', ''),
    ('数据', '光伏理论年发', round(theo*_DT/1e6, 2), 'GWh', ''),
    ('数据', '光伏实发年发', round(actual*_DT/1e6, 2), 'GWh', ''),
    ('数据', '累计弃电', round(curt*_DT/1e6, 2), 'GWh', ''),
    ('数据', '弃电率', f'{curt/theo*100:.1f}%', '', ''),
    ('数据', '光伏结算均价', round(p_avg_weighted, 4), '元/kWh',
              'p_avg = Σ(光伏实发×节点价)/Σ(光伏实发)'),
    ('', '', '', '', ''),
    ('机制电价', '机制电价', PARAMS['mech_price'], '元/kWh', PARAMS['mech_note']),
    ('机制电价', '机制电价比例', PARAMS['mech_ratio'], '',
                  f'结算 = (1−r)×节点价 + r×(机制+节点−p_avg)，r={PARAMS["mech_ratio"]:.0%}'),
    ('', '', '', '', ''),
    ('成本模型', '储能总造价 K26', K26, '元/Wh', ''),
    ('成本模型', '系统时长', DUR, 'h', ''),
    ('成本模型', '运维费', 0.01, '元/Wh/年', '按装机容量×每瓦/年'),
    ('', '', '', '', ''),
    ('LP 参数', '套利价差门槛', PARAMS['threshold'], '元/kWh', ''),
    ('LP 参数', 'DOD', PARAMS['DOD'], '', ''),
    ('LP 参数', '充/放电效率', PARAMS['CHG_EFF'], '', ''),
    ('LP 参数', '捕获率', PARAMS['capture_rate'], '', '储能实际捕获比例'),
    ('LP 参数', '场站分成比例', PARAMS['share_ratio'], '',
                  f'F = 电能量收益 × 捕获率 {PARAMS["capture_rate"]} × 分成 {PARAMS["share_ratio"]}'
                  f' = ×{PARAMS["capture_rate"]*PARAMS["share_ratio"]:.2f}'),
    ('LP 参数', '弃电时段储能', '不禁充，禁放', '', ''),
    ('', '', '', '', ''),
    ('财评', '项目年限', 15, '年', '15年不换电池'),
    ('', '', '', '', ''),
    ('扫描', '粗扫描序列', str(PARAMS['cap_grid_mwh']), 'MWh', '加密：在峰值±5MWh 步长1'),
    ('扫描', '★ 全投资 NPV 最优',
              f'{best_quan["cap(MWh)"]} MWh / NPV {best_quan["全投资NPV(税后,万元)"]:.1f}万 / '
              f'IRR {best_quan["全投资IRR(税后,%)"]:.2f}%',
              '', f'95% plateau: cap ∈ [{plateau_q_lo}, {plateau_q_hi}] MWh'),
    ('扫描', '★ 资本金 NPV 最优',
              f'{best_zi["cap(MWh)"]} MWh / NPV {best_zi["资本金NPV(税后,万元)"]:.1f}万 / '
              f'IRR {best_zi["资本金IRR(税后,%)"]:.2f}%',
              '', f'95% plateau: cap ∈ [{plateau_z_lo}, {plateau_z_hi}] MWh'),
]
for ri, row in enumerate(rows, 1):
    for ci, v in enumerate(row, 1):
        c = ws.cell(ri, ci, v)
        if ri == 1:
            c.fill = FILL_HDR; c.font = BOLD
for col_letter, w in zip('ABCDE', [10, 22, 22, 12, 60]):
    ws.column_dimensions[col_letter].width = w

# ── Sheet 2: 最优定容 ──────────────────────────────────────────
ws = wb.create_sheet('最优定容')
ws.cell(1, 1,
    f'cap 一维扫描结果（K26={K26} 元/Wh, dur={DUR}h, 机制结算电价, 弃电禁放）').fill = FILL_TITLE
ws.cell(1, 1).font = Font(bold=True, color='C00000', size=12)
ws.merge_cells('A1:M1')

sr = 3
df_scan = df_scan.sort_values('cap(MWh)').reset_index(drop=True)
EQUITY_RATIO = 0.30

cols = ['cap(MWh)', 'P(MW)', 'dur(h)', '充电电价', '放电电价',
        '年循环', '年化电能量收益(元)', 'F_折算收益(元)', '弃电消纳率',
        'CAPEX(万元)',
        '全投资NPV(税后,万元)', '全投资IRR(税后,%)', '全投资回收期(税后,年)',
        '资本金NPV(税后,万元)', '资本金IRR(税后,%)', '资本金回收期(税后,年)',
        '15年光伏总增收(万元)']

df_scan_out = df_scan[cols].copy()
for ci, col in enumerate(df_scan_out.columns, 1):
    c = ws.cell(sr, ci, col); c.fill = FILL_HDR; c.font = BOLD
    c.alignment = Alignment(horizontal='center')
for ri, row in enumerate(df_scan_out.itertuples(index=False), sr+1):
    cap_mwh = row[0]
    in_plateau_q = (plateau_q_lo <= cap_mwh <= plateau_q_hi)
    in_plateau_z = (plateau_z_lo <= cap_mwh <= plateau_z_hi)
    is_best_q = (cap_mwh == best_quan['cap(MWh)'])
    is_best_z = (cap_mwh == best_zi['cap(MWh)'])
    for ci, v in enumerate(row, 1):
        c = ws.cell(ri, ci, v)
        if 11 <= ci <= 13:
            if is_best_q: c.fill = FILL_GOLD; c.font = BOLD
            elif in_plateau_q: c.fill = FILL_PLATEAU_Q
        elif 14 <= ci <= 16:
            if is_best_z: c.fill = FILL_GOLD; c.font = BOLD
            elif in_plateau_z: c.fill = FILL_PLATEAU_Z
        else:
            if is_best_q: c.fill = FILL_GOLD; c.font = BOLD

sec_r = sr + len(df_scan_out) + 3
ws.cell(sec_r, 1, '★ 最优配置').fill = FILL_TITLE
ws.cell(sec_r, 1).font = RED
ws.merge_cells(f'A{sec_r}:M{sec_r}')

opt_rows = [
    ('参数', '全投资最优', '资本金最优'),
    ('cap (MWh)',       best_quan['cap(MWh)'],             best_zi['cap(MWh)']),
    ('P (MW)',          round(best_quan['cap(MWh)']/DUR, 2), round(best_zi['cap(MWh)']/DUR, 2)),
    ('dur (h)',         DUR,                                DUR),
    ('总投资 (万元)',   round(K26*best_quan['cap(MWh)']*100, 1),
                         round(K26*best_zi['cap(MWh)']*100, 1)),
    ('年循环',          round(best_quan['年循环'], 1),      round(best_zi['年循环'], 1)),
    ('年化净收益 (万元)', round(best_quan['F_折算收益(元)']/10000, 1),
                         round(best_zi['F_折算收益(元)']/10000, 1)),
    ('NPV (税后,万元)', best_quan['全投资NPV(税后,万元)'],  best_zi['资本金NPV(税后,万元)']),
    ('IRR (税后,%)',    best_quan['全投资IRR(税后,%)'],     best_zi['资本金IRR(税后,%)']),
    ('回收期 (税后,年)', best_quan['全投资回收期(税后,年)'], best_zi['资本金回收期(税后,年)']),
]
for i, (k, v_q, v_z) in enumerate(opt_rows, sec_r+1):
    c1 = ws.cell(i, 1, k); c2 = ws.cell(i, 2, v_q); c3 = ws.cell(i, 3, v_z)
    if i == sec_r + 1:
        for c in (c1, c2, c3): c.fill = FILL_HDR; c.font = BOLD

sec2_r = sec_r + len(opt_rows) + 3
ws.cell(sec2_r, 1, '8/10/15 年回收期对应总造价上限 (元/Wh)').fill = FILL_TITLE
ws.cell(sec2_r, 1).font = RED
ws.merge_cells(f'A{sec2_r}:M{sec2_r}')

PV_SHARE_COEF = PARAMS['capture_rate'] * (1.0 - PARAMS['share_ratio'])
annual_pl_quan = best_quan['年化电能量收益(元)']
annual_pl_zi   = best_zi['年化电能量收益(元)']
pv_yr_quan = annual_pl_quan * PV_SHARE_COEF / 1e4
pv_yr_zi   = annual_pl_zi   * PV_SHARE_COEF / 1e4

hdr_r = sec2_r + 2
cap_hdr = ['回收期\n目标(年)',
           f'全投资@{best_quan["cap(MWh)"]}MWh\n造价上限(元/Wh)',
           f'全投资@{best_quan["cap(MWh)"]}MWh\n总投资(万元)',
           f'全投资 N年\n光伏总增收(万元)',
           f'资本金@{best_zi["cap(MWh)"]}MWh\n造价上限(元/Wh)',
           f'资本金@{best_zi["cap(MWh)"]}MWh\n总投资(万元)',
           f'资本金 N年\n光伏总增收(万元)']
for ci, h in enumerate(cap_hdr, 1):
    c = ws.cell(hdr_r, ci, h); c.fill = FILL_HDR; c.font = BOLD
    c.alignment = Alignment(horizontal='center', wrap_text=True)

for i, tgt in enumerate(CAPEX_TARGETS):
    r = hdr_r + 1 + i
    ws.cell(r, 1, tgt)
    col = f'造价_{tgt}年(元/Wh)'
    bnd_q = df_capex_quan.iloc[0].get(col) if col in df_capex_quan.columns else None
    if bnd_q is not None and not pd.isna(bnd_q):
        ws.cell(r, 2, round(bnd_q, 4))
        ws.cell(r, 3, round(bnd_q * best_quan['cap(MWh)'] * 100, 1))
    else:
        ws.cell(r, 2, 'NA'); ws.cell(r, 3, '不可达')
    ws.cell(r, 4, round(pv_yr_quan * tgt, 1))
    bnd_z = df_capex_zi.iloc[0].get(col) if col in df_capex_zi.columns else None
    if bnd_z is not None and not pd.isna(bnd_z):
        ws.cell(r, 5, round(bnd_z, 4))
        ws.cell(r, 6, round(bnd_z * best_zi['cap(MWh)'] * 100, 1))
    else:
        ws.cell(r, 5, 'NA'); ws.cell(r, 6, '不可达')
    ws.cell(r, 7, round(pv_yr_zi * tgt, 1))

note_r = hdr_r + len(CAPEX_TARGETS) + 1
ws.cell(note_r, 1,
    f'光伏总增收 = 年化电能量收益 × 捕获率 {PARAMS["capture_rate"]} × '
    f'(1−分成 {PARAMS["share_ratio"]}) × N 年；'
    f'全投资最优 annual_pl={annual_pl_quan/1e4:.1f} 万/年, 年度光伏增收={pv_yr_quan:.2f} 万/年；'
    f'资本金最优 annual_pl={annual_pl_zi/1e4:.1f} 万/年, 年度光伏增收={pv_yr_zi:.2f} 万/年')
ws.cell(note_r, 1).font = Font(italic=True, color='666666', size=10)
ws.merge_cells(f'A{note_r}:G{note_r}')

# 子表：插值点
sub_r = note_r + 2
ws.cell(sub_r, 1, '扫描结果中全投资回收期=8/10/15 年的 cap 插值点（光伏总增收）').fill = FILL_TITLE
ws.cell(sub_r, 1).font = RED
ws.merge_cells(f'A{sub_r}:G{sub_r}')

sub_hdr = ['回收期目标(年)', '插值 cap (MWh)', 'P (MW)',
           '该点年化收益 (万元)', '该点 F 折算 (万元)',
           '年度光伏增收 (万元)', 'N 年累计光伏总增收 (万元)']
sub_hdr_r = sub_r + 1
for ci, h in enumerate(sub_hdr, 1):
    c = ws.cell(sub_hdr_r, ci, h); c.fill = FILL_HDR; c.font = BOLD
    c.alignment = Alignment(horizontal='center', wrap_text=True)

_pb  = df_scan['全投资回收期(税后,年)'].astype(float).values
_cap = df_scan['cap(MWh)'].astype(float).values
_pl  = df_scan['年化电能量收益(元)'].astype(float).values
_F   = df_scan['F_折算收益(元)'].astype(float).values
_idx_pb = np.argsort(_pb)
_pb_s, _cap_s, _pl_s, _F_s = _pb[_idx_pb], _cap[_idx_pb], _pl[_idx_pb], _F[_idx_pb]

for i, tgt in enumerate(CAPEX_TARGETS):
    r = sub_hdr_r + 1 + i
    ws.cell(r, 1, tgt)
    if tgt < _pb_s.min() or tgt > _pb_s.max():
        ws.cell(r, 2, '超出范围')
        for cc in range(3, 8): ws.cell(r, cc, '-')
        continue
    cap_i = float(np.interp(tgt, _pb_s, _cap_s))
    pl_i  = float(np.interp(tgt, _pb_s, _pl_s))
    F_i   = float(np.interp(tgt, _pb_s, _F_s))
    pv_yr = pl_i * PV_SHARE_COEF / 1e4
    ws.cell(r, 2, round(cap_i, 2))
    ws.cell(r, 3, round(cap_i / DUR, 2))
    ws.cell(r, 4, round(pl_i / 1e4, 1))
    ws.cell(r, 5, round(F_i  / 1e4, 1))
    ws.cell(r, 6, round(pv_yr, 2))
    ws.cell(r, 7, round(pv_yr * tgt, 1))

widths = [12, 10, 8, 11, 11, 9, 18, 16, 12, 13, 16, 14, 16, 16, 14, 16, 18]
for i, w in enumerate(widths, 1):
    ws.column_dimensions[get_column_letter(i)].width = w

# 边际分析（前向差分）
data_first_row = sr + 1
data_last_row  = sr + len(df_scan_out)
n_scan         = len(df_scan_out)

COL_CAP   = 'A'
COL_CAPEX = 'J'
COL_NPV_Q = 'K'
COL_NPV_Z = 'N'

m_title_r = hdr_r + 2 * len(CAPEX_TARGETS) + 6
ws.cell(m_title_r, 1,
    '边际分析（前向差分）— ΔPV(经营)/Δcap 与 ΔCAPEX/Δcap 交叉点 = NPV 极值').fill = FILL_TITLE
ws.cell(m_title_r, 1).font = RED
ws.merge_cells(f'A{m_title_r}:H{m_title_r}')

m_hdr_r = m_title_r + 1
margin_cols = ['cap中点(MWh)', 'ΔX(MWh)',
               'ΔPV(经营,全)/Δcap (万/MWh)', 'ΔCAPEX/Δcap (万/MWh)', 'NPV(全,税后,万元)',
               'ΔPV(经营,资)/Δcap (万/MWh)', 'Δ自有资金/Δcap (万/MWh)', 'NPV(资,税后,万元)']
for ci, h in enumerate(margin_cols, 1):
    c = ws.cell(m_hdr_r, ci, h); c.fill = FILL_HDR; c.font = BOLD
    c.alignment = Alignment(horizontal='center', wrap_text=True)

m_data_top = m_hdr_r + 1
for i in range(n_scan - 1):
    r   = m_data_top + i
    top = data_first_row + i
    bot = data_first_row + i + 1
    dx  = f'({COL_CAP}{bot}-{COL_CAP}{top})'
    ws.cell(r, 1, f'=({COL_CAP}{top}+{COL_CAP}{bot})/2')
    ws.cell(r, 2, f'={dx}')
    ws.cell(r, 3, f'=(({COL_NPV_Q}{bot}+{COL_CAPEX}{bot})-({COL_NPV_Q}{top}+{COL_CAPEX}{top}))/{dx}')
    ws.cell(r, 4, f'=({COL_CAPEX}{bot}-{COL_CAPEX}{top})/{dx}')
    ws.cell(r, 5, f'=({COL_NPV_Q}{top}+{COL_NPV_Q}{bot})/2')
    ws.cell(r, 6, f'=(({COL_NPV_Z}{bot}-{COL_NPV_Z}{top})+({COL_CAPEX}{bot}-{COL_CAPEX}{top})*{EQUITY_RATIO})/{dx}')
    ws.cell(r, 7, f'=({COL_CAPEX}{bot}-{COL_CAPEX}{top})*{EQUITY_RATIO}/{dx}')
    ws.cell(r, 8, f'=({COL_NPV_Z}{top}+{COL_NPV_Z}{bot})/2')

m_data_bot = m_data_top + n_scan - 2

# ── Sheet 3: 图表 ──────────────────────────────────────────────
from openpyxl.chart import ScatterChart, Reference, Series
from openpyxl.chart.shapes import GraphicalProperties
from openpyxl.drawing.line import LineProperties

ws_chart = wb.create_sheet('图表')
CLR_BLUE  = '2E75B6'
CLR_RED   = 'C00000'
CLR_GREEN = '548235'

def _make_xy_chart(title_txt, y_rev_col, y_cost_col, y_npv_col,
                    rev_label, cost_label, npv_label):
    c1 = ScatterChart()
    c1.title = title_txt; c1.style = 13
    c1.x_axis.title = 'cap (MWh)'; c1.y_axis.title = '万元 / MWh'
    c1.height = 12; c1.width = 22
    c1.legend.position = 'b'
    c1.x_axis.delete = False; c1.y_axis.delete = False
    c1.x_axis.tickLblPos = 'nextTo'; c1.y_axis.tickLblPos = 'nextTo'
    c1.x_axis.majorTickMark = 'out'; c1.y_axis.majorTickMark = 'out'
    c1.x_axis.number_format = '0'; c1.y_axis.number_format = '0'

    xref = Reference(ws, min_col=1, min_row=m_data_top, max_row=m_data_bot)

    def _add(ch, y_col, label, color):
        yref = Reference(ws, min_col=y_col, min_row=m_data_top, max_row=m_data_bot)
        s = Series(yref, xref, title=label)
        s.smooth = False
        s.graphicalProperties = GraphicalProperties(
            ln=LineProperties(solidFill=color, w=28000))
        ch.series.append(s)

    _add(c1, y_rev_col,  rev_label,  CLR_BLUE)
    _add(c1, y_cost_col, cost_label, CLR_RED)

    c2 = ScatterChart()
    c2.y_axis.axId = 200; c2.y_axis.crosses = 'max'
    c2.y_axis.title = 'NPV (万元)'; c2.y_axis.delete = False
    c2.y_axis.tickLblPos = 'nextTo'; c2.y_axis.majorTickMark = 'out'
    c2.y_axis.number_format = '0'; c2.x_axis.delete = True
    _add(c2, y_npv_col, npv_label, CLR_GREEN)
    c1 += c2
    return c1

chart_q = _make_xy_chart(
    f'全投资视角：ΔPV(经营)/Δcap vs ΔCAPEX/Δcap '
    f'[NPV* @ cap={best_quan["cap(MWh)"]} MWh, NPV={best_quan["全投资NPV(税后,万元)"]:.1f} 万元]',
    y_rev_col=3, y_cost_col=4, y_npv_col=5,
    rev_label='ΔPV(经营,全投资)/Δcap', cost_label='ΔCAPEX/Δcap', npv_label='NPV(全投资,税后)')
ws_chart.add_chart(chart_q, 'A1')

chart_z = _make_xy_chart(
    f'资本金视角：ΔPV(经营,资本金口径)/Δcap vs Δ自有资金/Δcap '
    f'[NPV* @ cap={best_zi["cap(MWh)"]} MWh, NPV={best_zi["资本金NPV(税后,万元)"]:.1f} 万元]',
    y_rev_col=6, y_cost_col=7, y_npv_col=8,
    rev_label='ΔPV(经营,资本金口径)/Δcap', cost_label='Δ自有资金/Δcap',
    npv_label='NPV(资本金,税后)')
ws_chart.add_chart(chart_z, 'A26')

# ── 8760h log sheets ──────────────────────────────────────────
for cap_mwh, log_df in log_dict.items():
    is_best = (cap_mwh == best['cap(MWh)'])
    tag = '_★最优' if is_best else ''
    sheet_name = f'log_{cap_mwh}MWh{tag}'[:31]
    ws = wb.create_sheet(sheet_name)
    p_v = cap_mwh * 1000 / DUR
    title_extra = ' ★ 最优配置' if is_best else ''
    ws.cell(1, 1,
        f'8760h log (cap={cap_mwh}MWh / P={p_v/1000:.2f}MW / dur={DUR}h, '
        f'弃电禁放, 机制电价){title_extra}').fill = FILL_TITLE
    ws.cell(1, 1).font = RED
    ws.merge_cells(f'A1:{get_column_letter(len(log_df.columns))}1')
    for ci, col in enumerate(log_df.columns, 1):
        c = ws.cell(3, ci, col); c.fill = FILL_HDR; c.font = BOLD
        c.alignment = Alignment(horizontal='center')
    for ri, row in enumerate(log_df.itertuples(index=False), 4):
        for ci, v in enumerate(row, 1):
            ws.cell(ri, ci, v)
    widths = [12, 5] + [14] * (len(log_df.columns) - 2)
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = 'A4'

try:
    wb.save(OUT_FILE)
except PermissionError:
    OUT_FILE = OUT_FILE.replace('.xlsx', f'_{datetime.now().strftime("%H%M%S")}.xlsx')
    wb.save(OUT_FILE)
    print('(原文件被锁，已改用新文件名)')
print(f'\n✓ 报告已生成: {OUT_FILE}')
