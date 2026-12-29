# -*- coding: utf-8 -*-
"""
pv_integrated.py — 光储一体投资: 光伏经评(可研口径, finance_pv) + 储能(V3.4.2 口径) 合在一张现金流 (2026-10-29)

run_dual_scenario 在 PV_INTEGRATED=1 时调用:
  pv_baseline(df_data, ...)        数据文件里的光伏实发 × 售电价 → 首年光伏电量/市场收入/捕获价
  pv_inputs(base)                  按环境变量拼 finance_pv.PVInputs (造价、衰减、机制电价补差)
  integrate_scan(df_scan, ...)     扫描表每行叠加光伏 → 光储一体 IRR/NPV、储能增量 IRR/NPV, 选推荐容量
  write_sheets / write_report      xlsx 追加「光储一体经评」两页 + docx 经评报告

机制电价 (136 号文): 机制电量 = 光伏上网电量 × MECH_RATIO, 差价 = 机制电价 − 参考结算均价, 执行 MECH_YEARS 年
  (默认 10 年: 山西 2025 年首轮增量竞价入选项目执行 10 年)。
  机制期满后: 补差停发 (储能情景二里拆出的补差部分也停), 光伏和储能剩下的市场收入再乘 POST_MECH_FACTOR (默认 1 = 不打折)。
  光伏每度电拿 MECH_RATIO × 差价 的补差 (同仁口径 0.8 × (0.3168 − 0.11063) = 0.1649)。
  储能是否也拿 (MECH_TO_STORAGE): 0 = 光伏发电已够填满机制电量, 储能多上网的电只拿现货;
  1 = 限电严重光伏填不满, 储能多上网的每度电也按补差计 (run_dual_scenario 把补差加到储能充放电价上)。
"""
import json
import os

import numpy as np
import pandas as pd

from finance_pv import PVInputs, StorageAddon, calc, N_OP, NPV_RATES
from storage_lifecycle import storage_kwargs, lifecycle_rows, lifecycle_text


def _f(k, d):
    v = os.environ.get(k, '')
    return float(v) if v not in ('', None) else d


def settings():
    c = dict(
        pv_dc_kw=_f('PV_DC_KW', 130000.0),
        pv_ac_kw=_f('PV_AC_KW', 100000.0),
        pv_capex_per_w=_f('PV_CAPEX_PER_W', 2.8),
        pv_vat_credit_ratio=_f('PV_VAT_CREDIT_RATIO', 0.10),
        degr_first=_f('PV_DEGR_FIRST', 0.01),          # 数据文件已是首年(含首年衰减), 只用来推逐年
        degr_annual=_f('PV_DEGR_ANNUAL', 0.004),
        mech_price=_f('MECH_PRICE', 0.0),
        mech_ref=_f('MECH_REF_PRICE', 0.0),
        mech_ratio=_f('MECH_RATIO', 0.8),
        mech_years=int(_f('MECH_YEARS', 10)),
        post_mech_factor=_f('POST_MECH_FACTOR', 1.0),
        mech_to_storage=os.environ.get('MECH_TO_STORAGE', '0') == '1',
        land_rent_wan=_f('PV_LAND_RENT_WAN', 35.47),
        staff=int(_f('PV_STAFF', 4)),
        equity_ratio=_f('PV_EQUITY_RATIO', 0.20),
        loan_rate=_f('PV_LOAN_RATE', 0.035),
        loan_years=int(_f('PV_LOAN_YEARS', 15)),
        project_title=os.environ.get('PV_PROJECT_TITLE', '').strip(),
        # 造价区间 (2026-11-13, pv_quote_grid): 基准 ± span, 步长 0.05; 0 = 只算基准造价
        pv_cost_span=_f('PV_COST_SPAN', 0.0),
        st_cost_span=_f('ST_COST_SPAN', 0.0),
        # 储能生命周期 (2026-11-13 并入, 源自个人工作区): 默认 25 年·第 13 个运营年换整个直流侧;
        # legacy20_y11_dc = 原 V3.4.2 20 年·第 11 年换直流侧
        storage_mode=os.environ.get('STORAGE_LIFECYCLE_MODE', 'custom25_y13_dc'),
        storage_replace_price=_f('STORAGE_REPLACE_PRICE', 0.20),
        storage_soh_tail=json.loads(os.environ.get('STORAGE_SOH_TAIL', 'null') or 'null'),
        storage_replace_downtime_days=_f('STORAGE_REPLACE_DOWNTIME_DAYS', 0),
        # 税收优惠（2026-11-18 投顾流）：逐运营年所得税率系数（×25%），null＝finance_pv 默认三免三减半
        tax_holiday=json.loads(os.environ.get('PV_TAX_HOLIDAY', 'null') or 'null'),
        tax_holiday_st=json.loads(os.environ.get('PV_TAX_HOLIDAY_ST', 'null') or 'null'),
        tax_compare=os.environ.get('PV_TAX_COMPARE', '0') == '1',
        tax_note=os.environ.get('PV_TAX_NOTE', '').strip(),
        tax_variants=json.loads(os.environ.get('PV_TAX_VARIANTS', 'null') or 'null'),
    )
    if c['mech_price'] <= 0:          # 不计机制电价就没有"期满后", 不打折
        c['post_mech_factor'] = 1.0
    return c


def mech_premium(cfg):
    """每度上网电的机制补差 (元/kWh, 含税)。"""
    return cfg['mech_ratio'] * max(cfg['mech_price'] - cfg['mech_ref'], 0.0) if cfg['mech_price'] > 0 else 0.0


def pv_baseline(df_data, data_days, dt_hours):
    """数据文件里的光伏(实发, 已扣弃电) 首年电量与现货收入, 年化到 365 天。"""
    act = np.clip(df_data['风光实发功率(kW)'].values.astype(float), 0, None)
    price = df_data['售电价(元/kWh)'].values.astype(float)
    k = 365.0 / float(data_days)
    gen_kwh = float((act * dt_hours).sum()) * k
    rev_yuan = float((act * dt_hours * price).sum()) * k
    curt = np.clip(df_data['弃电量(kW)'].values.astype(float), 0, None) if '弃电量(kW)' in df_data else 0 * act
    curt_kwh = float((curt * dt_hours).sum()) * k
    return dict(gen_mwh=gen_kwh / 1000, market_rev_wan=rev_yuan / 1e4,
                capture_price=rev_yuan / gen_kwh if gen_kwh else None,
                mean_price=float(np.mean(price)), curt_mwh=curt_kwh / 1000,
                curt_rate=curt_kwh / (gen_kwh + curt_kwh) if gen_kwh + curt_kwh else 0.0)


def pv_inputs(base, cfg):
    """逐年: 电量按首年 × (1 − 首年衰减 − 年衰减 × (t−1)) / (1 − 首年衰减); 收入 = 现货 + 机制补差,
    机制期满后补差停发、现货收入 × post_mech_factor。"""
    d1, da = cfg['degr_first'], cfg['degr_annual']
    fac = np.array([(1 - d1 - da * (t - 1)) / (1 - d1) for t in range(1, N_OP + 1)])
    gen = base['gen_mwh'] * fac
    prem = mech_premium(cfg)
    in_mech = np.arange(1, N_OP + 1) <= cfg['mech_years']
    mech = np.where(in_mech, gen * prem / 10.0, 0.0)
    rev = base['market_rev_wan'] * fac * np.where(in_mech, 1.0, cfg.get('post_mech_factor', 1.0)) + mech
    return PVInputs(cap_dc_kw=cfg['pv_dc_kw'], gen_mwh=list(gen), revenue_wan=list(rev),
                    static_invest_wan=cfg['pv_capex_per_w'] * cfg['pv_dc_kw'] / 10.0,
                    vat_credit_ratio=cfg['pv_vat_credit_ratio'], land_rent_wan=cfg['land_rent_wan'],
                    staff=cfg['staff'], equity_ratio=cfg['equity_ratio'], loan_rate=cfg['loan_rate'],
                    loan_years=cfg['loan_years'], **_tax_kw(cfg.get('tax_holiday'))), dict(gen=gen, mech_wan=mech, rev_wan=rev, premium=prem)


def _tax_kw(h):
    return {'tax_holiday': tuple(float(x) for x in h)} if h else {}


def _pct(v):
    return None if v is None else round(v * 100, 2)


def _storage_mech_yuan(r, base, premium):
    """储能也拿补差时, 年化收益基数里补差那部分: 补差 × (上网放电 − 非弃电充电), 按 F/电能量收益 同比例折算。"""
    dis, chg_n = r.get('年上网放电(kWh)'), r.get('年充电_非弃电(kWh)')
    if not premium or dis is None or chg_n is None or pd.isna(dis) or pd.isna(chg_n):
        return 0.0
    net_pl = float(r.get('年化电能量收益(元)', 0) or 0) - float(r.get('年化杂费(元)', 0) or 0)
    if abs(net_pl) < 1.0:
        return 0.0
    return premium * (float(dis) - float(chg_n)) * base / net_pl


def integrate_scan(df_scan, pv, dur, k26, cfg=None, premium=0.0):
    """每行: 储能年化基数 = F − 容量电价 (已含捕获率/分成), 叠加光伏算一体化指标。返回 (df, 光伏单独结果, {cap: 一体结果})。
    cfg 给了就按机制期限处理储能: 期满后扣掉补差部分 (仅储能也拿补差时), 再乘 post_mech_factor。"""
    cfg = cfg or {}
    pv_only = calc(pv)
    rows, res = [], {}
    import dataclasses as _dc
    from finance_pv import _irr as _firr, _npv as _fnpv
    pv0 = _dc.replace(pv, tax_holiday=(1.0,) * N_OP) if cfg.get('tax_compare') else None
    pv0_only = calc(pv0) if pv0 is not None else None
    # 储能部分另给系数（储能不在三免三减半目录，分开核算）：增量现金流按储能系数算，一体＝光伏单独＋增量
    pv_s = _dc.replace(pv, **_tax_kw(cfg.get('tax_holiday_st'))) if cfg.get('tax_holiday_st') else None
    po_s = calc(pv_s) if pv_s is not None else None
    for _, r in df_scan.iterrows():
        cap = float(r['cap(MWh)'])
        base = float(r['F_折算收益(元)']) - float(r.get('年化容量电价(元)', 0) or 0)
        mech_y = _storage_mech_yuan(r, base, premium) if cfg.get('mech_to_storage') else 0.0
        st = StorageAddon(cap_kwh=cap * 1000, p_kw=cap / dur * 1000, K26=k26, rev_base_yuan=base,
                          cycles_per_yr=float(r.get('年循环', 330) or 330), rev_mech_yuan=mech_y,
                          mech_years=int(cfg.get('mech_years', 99)),
                          post_mech_factor=float(cfg.get('post_mech_factor', 1.0)), **storage_kwargs(cfg))
        if pv_s is not None:
            x = calc(pv_s, st)
            dcf = x['cf_after'] - po_s['cf_after']
            i = dict(x['indicators'])
            _cf = pv_only['cf_after'] + dcf
            i['IRR_after'], i['NPV_after'] = _firr(_cf), _fnpv(_cf, NPV_RATES['after'])
        else:
            x = calc(pv, st)
            i = x['indicators']
            dcf = x['cf_after'] - pv_only['cf_after']
        try:
            import numpy_financial as npf
            inc_irr = float(npf.irr(dcf)) if (dcf > 0).any() and (dcf < 0).any() else None
        except Exception:
            inc_irr = None
        inc_npv = sum(dcf[t] / (1 + NPV_RATES['after']) ** (t + 1) for t in range(len(dcf)))
        rows.append({'光储一体全投资IRR税后(%)': _pct(i['IRR_after']), '光储一体全投资NPV税后(万元)': round(i['NPV_after'], 1),
                     '光储一体资本金IRR(%)': _pct(i['IRR_equity']), '储能增量IRR税后(%)': _pct(inc_irr),
                     '储能增量NPV税后(万元)': round(inc_npv, 1)})
        if pv0 is not None:                                   # 不含优惠（全程 25%）对照
            d0 = calc(pv0, st)['cf_after'] - pv0_only['cf_after']
            try:
                import numpy_financial as npf
                i0 = float(npf.irr(d0)) if (d0 > 0).any() and (d0 < 0).any() else None
            except Exception:
                i0 = None
            rows[-1].update({'储能增量IRR税后_不含优惠(%)': _pct(i0),
                             '储能增量NPV税后_不含优惠(万元)': round(sum(d0[t] / (1 + NPV_RATES['after']) ** (t + 1) for t in range(len(d0))), 1)})
            _cf0 = pv0_only['cf_after'] + d0
            rows[-1].update({'光储一体全投资IRR税后_不含优惠(%)': _pct(_firr(_cf0)),
                             '光储一体全投资NPV税后_不含优惠(万元)': round(_fnpv(_cf0, NPV_RATES['after']), 1),
                             '新能源单独全投资IRR税后(%)': _pct(pv_only['indicators']['IRR_after']),
                             '新能源单独全投资IRR税后_不含优惠(%)': _pct(pv0_only['indicators']['IRR_after'])})
        for _v in cfg.get('tax_variants') or []:              # 对照情景：储能部分换一组系数（分开核算，增量只看储能系数）
            _pv_v = _dc.replace(pv, **_tax_kw(_v['h_st']))
            dv = calc(_pv_v, st)['cf_after'] - calc(_pv_v)['cf_after']
            rows[-1].update({f"储能增量IRR税后_{_v['key']}(%)": _pct(_firr(dv)),
                             f"储能增量NPV税后_{_v['key']}(万元)": round(_fnpv(dv, NPV_RATES['after']), 1)})
        res[cap] = x
    add = pd.DataFrame(rows, index=df_scan.index)
    for c in add.columns:
        df_scan[c] = add[c]
    return df_scan, pv_only, res


def pick_best(df_scan, pv_only):
    """推荐: 光储一体全投资税后 NPV(6%) 最高; 所有储能点都不如纯光伏时推荐 0 (不配储)。"""
    i = df_scan['光储一体全投资NPV税后(万元)'].astype(float).idxmax()
    best = df_scan.loc[i]
    if float(best['光储一体全投资NPV税后(万元)']) < pv_only['indicators']['NPV_after']:
        return None
    return best


def summary_rows(base, cfg, pv_only, best, best_res, prem_info):
    po = pv_only['indicators']
    rows = [
        ('光伏', '装机', f"{cfg['pv_ac_kw']/1000:g} MW(交流) / {cfg['pv_dc_kw']/1000:g} MWp(直流)", ''),
        ('光伏', '造价', cfg['pv_capex_per_w'], '元/W(直流), 静态投资 %.0f 万元' % (cfg['pv_capex_per_w'] * cfg['pv_dc_kw'] / 10)),
        ('光伏', '首年上网电量(扣弃电)', round(base['gen_mwh'], 0), 'MWh'),
        ('光伏', '首年弃电', round(base['curt_mwh'], 0), f"MWh, 弃电率 {base['curt_rate']*100:.2f}%"),
        ('光伏', '现货捕获均价', round(base['capture_price'] or 0, 4), f"元/kWh(全时段均价 {base['mean_price']:.4f})"),
        ('机制电价', '机制电价/参考结算均价', f"{cfg['mech_price']:g} / {cfg['mech_ref']:g}", f"元/kWh, 执行 {cfg['mech_years']} 年"),
        ('机制电价', '期满后收入系数', cfg.get('post_mech_factor', 1.0), '机制期满后光伏、储能市场收入 × 此系数 (1 = 不打折)'),
        ('机制电价', '机制电量比例', cfg['mech_ratio'], f"每度补差 {prem_info['premium']:.4f} 元/kWh"),
        ('机制电价', '储能是否拿补差', '是(限电严重, 光伏填不满机制电量)' if cfg['mech_to_storage'] else '否(光伏已填满机制电量)', ''),
        ('经评', '口径', '可研口径: 资本金 %d%%, 借款 %.1f%% %d 年等额还本, %s, 折旧 20 年残值 5%%'
         % (cfg['equity_ratio'] * 100, cfg['loan_rate'] * 100, cfg['loan_years'], cfg.get('tax_note') or '三免三减半'), '储能部分: ' + lifecycle_text(cfg)),
        *lifecycle_rows(cfg),
        ('结果', '纯光伏 全投资IRR 税前/税后', f"{_pct(po['IRR_pre'])} / {_pct(po['IRR_after'])}", '%'),
        ('结果', '纯光伏 资本金IRR', _pct(po['IRR_equity']), '%'),
        ('结果', '纯光伏 全投资NPV 税后(6%)', round(po['NPV_after'], 1), '万元'),
        ('结果', '纯光伏 LCOE', round(po['LCOE'], 4), '元/kWh'),
    ]
    if best is None:
        rows.append(('结果', '推荐储能', '不配储', '所有扫描容量的光储一体 NPV 都低于纯光伏'))
    else:
        bi = best_res['indicators']
        rows += [
            ('结果', '推荐储能', f"{best['cap(MWh)']:g} MWh / {best['P(MW)']:g} MW", '光储一体全投资税后 NPV(6%) 最高'),
            ('结果', '光储一体 全投资IRR 税前/税后', f"{_pct(bi['IRR_pre'])} / {_pct(bi['IRR_after'])}", '%'),
            ('结果', '光储一体 资本金IRR', _pct(bi['IRR_equity']), '%'),
            ('结果', '光储一体 全投资NPV 税后(6%)', round(bi['NPV_after'], 1), '万元'),
            ('结果', '储能增量 IRR 税后 / NPV', f"{best['储能增量IRR税后(%)']} % / {best['储能增量NPV税后(万元)']} 万元", ''),
        ]
    return rows


def annual_table(x, pv_only=None):
    """逐年表(可研附表口径, 万元): 第 1 年建设期。"""
    T = len(x['cf_pre'])
    st = x.get('storage')
    d = {'年': [f'第{k+1}年' + ('(建设期)' if k == 0 else '') for k in range(T)],
         '光伏上网电量(MWh)': np.round(x['gen_mwh'], 1),
         '售电收入含税': np.round(x['revenue_incl'], 2),
         '其中储能收入含税': np.round(st['rev'], 2) if st else np.zeros(T),
         '销售收入(不含税)': np.round(x['revenue'], 2), '增值税抵扣': np.round(x['vat_credit_used'], 2),
         '建设/更换投资': np.round(x['invest'], 2), '经营成本': np.round(x['opex'], 2),
         '折旧': np.round(x['depreciation'], 2), '财务费用': np.round(x['finance_cost'], 2),
         '销售税金附加': np.round(x['surcharge'], 2), '利润总额': np.round(x['profit'], 2),
         '调整所得税': np.round(x['tax_project'], 2), '所得税(资本金)': np.round(x['tax_equity'], 2),
         '所得税前净现金流': np.round(x['cf_pre'], 2), '所得税后净现金流': np.round(x['cf_after'], 2),
         '资本金净现金流': np.round(x['cf_equity'], 2)}
    if st and 'soh_curve' in st:
        d['储能年平均容量保持率'] = np.round(st['avg_cap'], 6)
        d['储能直流侧更换投资(万元)'] = np.round(st['repl'], 2)
        d['储能运维含税(万元)'] = np.round(st['opex'], 2)
        d['储能残值回收(万元)'] = np.round(st['resid'], 2)
        d['直流侧服役年'] = [0] + [k if k < 13 else k - 12 for k in range(1, T)]
    if pv_only is not None:
        d['储能增量税后净现金流'] = np.round(x['cf_after'] - pv_only['cf_after'], 2)
    return pd.DataFrame(d)


def write_sheets(xlsx_path, summary, df_scan, annual_best, annual_pv):
    """在 run_dual_scenario 写好的 xlsx 后面追加三页。"""
    from openpyxl import load_workbook
    cols = ['cap(MWh)', 'P(MW)', 'F_折算收益(元)', '年循环', '光储一体全投资IRR税后(%)', '光储一体全投资NPV税后(万元)',
            '光储一体资本金IRR(%)', '储能增量IRR税后(%)', '储能增量NPV税后(万元)', '6%最低机制电价(元/kWh)',
            '全投资IRR(%)', '全投资NPV(万元)']
    with pd.ExcelWriter(xlsx_path, engine='openpyxl', mode='a', if_sheet_exists='replace') as xw:
        pd.DataFrame(summary, columns=['类别', '项目', '值', '说明']).to_excel(xw, sheet_name='光储一体经评', index=False)
        df_scan[[c for c in cols if c in df_scan.columns]].to_excel(xw, sheet_name='光储一体定容扫描', index=False)
        if annual_best is not None:
            annual_best.to_excel(xw, sheet_name='光储一体现金流(推荐)', index=False)
        annual_pv.to_excel(xw, sheet_name='纯光伏现金流', index=False)
        if any(row[0] == '储能生命周期' for row in summary):
            pd.DataFrame([['光储一体及储能增量', '运营25年，第13个运营年换整个直流侧'],
                          ['原储能单体指标及原造价反求', '保留原20年标准口径（V3.4.2），不代表25年储能单体结果'],
                          ['参数与假设', '详见光储一体经评页；非直流设备不自动更新，质保不重启']],
                         columns=['输出范围', '说明']).to_excel(xw, sheet_name='生命周期口径说明', index=False)
    wb = load_workbook(xlsx_path)
    for n in ('光储一体经评', '光储一体定容扫描', '光储一体现金流(推荐)', '纯光伏现金流'):
        if n in wb.sheetnames:
            ws = wb[n]
            for col in ws.columns:
                w = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, w * 1.6), 60)
    wb.save(xlsx_path)



# ════════════════════════════════════════════════════════════
# 报告 (公文版式同绿电直连测算报告: 方正小标宋 20 / 黑体 15 / 仿宋 14 固定行距 28 / 表 10.5)
# ════════════════════════════════════════════════════════════
class _Doc:
    def __init__(self):
        from docx import Document
        from docx.shared import Pt
        from docx.oxml.ns import qn
        from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_LINE_SPACING
        self.Pt, self.qn, self.CN, self.EX = Pt, qn, WD_ALIGN_PARAGRAPH.CENTER, WD_LINE_SPACING.EXACTLY
        self.doc = Document()
        self.n_tab = 0

    def _font(self, run, cn, sz, bold=False):
        run.font.size = self.Pt(sz); run.font.bold = bold; run.font.name = cn
        rf = run._element.get_or_add_rPr().get_or_add_rFonts()
        rf.set(self.qn('w:eastAsia'), cn); rf.set(self.qn('w:ascii'), cn); rf.set(self.qn('w:hAnsi'), cn)

    def para(self, text, cn='仿宋', sz=14.0, bold=False, center=False, indent=False, line=28):
        p = self.doc.add_paragraph(); pf = p.paragraph_format
        pf.line_spacing_rule = self.EX; pf.line_spacing = self.Pt(line)
        if center:
            p.alignment = self.CN
        if indent:
            pf.first_line_indent = self.Pt(sz * 2)
        self._font(p.add_run(text), cn, sz, bold)

    def title(self, t):
        self.para(t, cn='方正小标宋简体', sz=20, center=True, line=36)

    def H(self, t):
        self.para(t, cn='黑体', sz=15, bold=True)

    def P(self, t):
        self.para(t, indent=True)

    def table(self, caption, headers, rows):
        self.n_tab += 1
        self.para(f'表 {self.n_tab}  {caption}', cn='黑体', sz=10.5, center=True, line=18)
        t = self.doc.add_table(rows=1, cols=len(headers)); t.style = 'Table Grid'

        def _cell(c, v, bold=False):
            c.text = ''; pa = c.paragraphs[0]; pa.alignment = self.CN
            pa.paragraph_format.line_spacing_rule = self.EX; pa.paragraph_format.line_spacing = self.Pt(16)
            self._font(pa.add_run('' if v is None else str(v)), '仿宋', 10.5, bold)
        for j, h in enumerate(headers):
            _cell(t.rows[0].cells[j], h, True)
        for r in rows:
            cs = t.add_row().cells
            for j, v in enumerate(r):
                _cell(cs[j], v)

    def save(self, path):
        self.doc.save(path)
        return path


def _fp(v):
    return '—' if v is None else f'{v * 100:.2f}%'


def _fy(v):
    return '评价期内未回收' if v is None else f'{v:.2f}'


def _w(v):
    return '—' if v is None else f'{v:,.0f}'


def _pc(v):
    """扫描表里的百分数(已是 %) → 两位小数。"""
    return '—' if v is None else f'{float(v):.2f}%'


def _title_name(cfg, project):
    if cfg.get('project_title'):
        return cfg['project_title']
    return str(project).split('_光储一体')[0]


def _mech_text(cfg, prem):
    if not cfg['mech_price']:
        return '本次测算未计机制电价差价结算。'
    return (f"机制电价 {cfg['mech_price']:g} 元/kWh，参考结算均价 {cfg['mech_ref']:g} 元/kWh，机制电量按光伏上网电量的 "
            f"{cfg['mech_ratio'] * 100:.0f}% 计，执行期 {cfg['mech_years']} 年，折合每千瓦时上网电量差价结算收入 {prem:.4f} 元。"
            + _post_mech_text(cfg))


def _post_mech_text(cfg):
    if cfg['mech_years'] >= N_OP:
        return ''
    k = cfg.get('post_mech_factor', 1.0)
    return (f"执行期满后（第 {cfg['mech_years'] + 1} 个运营年起）不再计差价结算收入，项目收入全部按市场价格结算"
            + (f"，考虑市场价格不确定性，光伏及储能收入按测算值的 {k * 100:g}% 计。" if k < 1 else '。'))


def _scene_text(cfg, base=None):
    curt = base is None or base.get('curt_mwh', 0) > 0      # 不考虑弃电时不写「限电较为严重」
    return (('限电较为严重，' if curt else '') + '光伏发电量不足以覆盖机制电量，储能增发的上网电量同样纳入机制电量结算'
            if cfg['mech_to_storage'] else '光伏发电量已能覆盖机制电量，储能增发的上网电量按现货价格结算')


def _scene_short(cfg):
    return '储能增发电量纳入机制电量结算' if cfg['mech_to_storage'] else '储能增发电量按现货价格结算'


_BASIS = ('本次测算采用融和元储海内经·投顾模型。模型以项目所在地全年逐时电力现货出清价格、光伏出力及弃电数据为基础，'
          '以储能全年运行收益最大为目标构建线性规划模型，对全年 8760 小时储能充放电行为进行逐时模拟，'
          '储能可利用光伏弃电及低价时段电量充电、于高价时段放电上网，弃电时段不安排放电。在此基础上，'
          '将光伏电站与储能作为一体化投资项目，按全生命周期现金流开展财务评价，比选不同储能容量下项目的经济性，'
          '以光储一体化项目投资税后财务净现值（折现率 6%）最大为原则确定推荐配置。光伏部分财务评价参数与项目可行性研究报告一致，'
          '储能部分按企业储能项目经济评价标准取值。')


def _boundary_rows(cfg, base, dur_k26):
    pv_static = cfg['pv_capex_per_w'] * cfg['pv_dc_kw'] / 10
    rows = [
        ['光伏', '装机规模', f"交流侧 {cfg['pv_ac_kw'] / 1000:g} MW / 直流侧 {cfg['pv_dc_kw'] / 1000:g} MWp"],
        ['光伏', '单位造价 / 静态投资', f"{cfg['pv_capex_per_w']:g} 元/W / {pv_static:,.0f} 万元"],
        ['光伏', '首年上网电量 / 弃电率', f"{base['gen_mwh'] / 1e5:,.2f} 亿kWh / {base['curt_rate'] * 100:.2f}%"],
        ['光伏', '组件衰减', f"首年 {cfg['degr_first'] * 100:g}%，此后每年 {cfg['degr_annual'] * 100:g}%"],
        ['光伏', '土地租金', f"{cfg.get('land_rent_wan', 35.47):g} 万元/年（第 4 个运营年起计入经营成本）"],
    ]
    for d, k in dur_k26:
        rows.append(['储能', f'{d:g} 小时系统单位造价', f'{k:g} 元/Wh'])
    rows += [
        ['储能', '运行参数', '放电深度 0.95，充放电效率 0.92，年运行 330 天，可利用率 0.99'],
        ['储能', '运营与更换', lifecycle_text(cfg)],
        *[[cat, item, str(value) + '；' + note] for cat, item, value, note in lifecycle_rows(cfg)],
        ['电价', '现货价格', f"逐时实时出清价，光伏加权均价 {base['capture_price']:.4f} 元/kWh"],
        ['电价', '机制电价', (f"{cfg['mech_price']:g} 元/kWh（参考结算均价 {cfg['mech_ref']:g} 元/kWh，"
                             f"机制电量比例 {cfg['mech_ratio'] * 100:.0f}%，执行 {cfg['mech_years']} 年）") if cfg['mech_price'] else '不计'],
        *([['电价', '机制期满后收入', f"光伏及储能收入按测算值的 {cfg.get('post_mech_factor', 1.0) * 100:g}% 计"]]
          if cfg.get('post_mech_factor', 1.0) < 1 and cfg['mech_years'] < N_OP else []),
        ['财务', '资金结构', f"资本金 {cfg['equity_ratio'] * 100:.0f}%，长期借款年利率 {cfg['loan_rate'] * 100:.1f}%，"
                           f"{cfg['loan_years']} 年等额还本"],
        ['财务', '税收', '增值税 13%，城建及教育附加 10%，' + (cfg.get('tax_note') or '所得税 25%（三免三减半）')],
        ['财务', '计算期 / 基准', '建设期 1 年、运营期 25 年；项目投资税后基准收益率 6%'],
    ]
    return rows


def write_report(path, project, sc, dur, k26, base, cfg, prem_info, pv_only, df_scan, best, best_res, summary, bc_rows,
                 quote=None):
    """单方案报告 (run_dual_scenario 每个情景出一份)。quote = pv_quote_grid.run 结果, 给了就加「开发经理报价速查表」一节。"""
    d = _Doc()
    name = _title_name(cfg, project)
    po, bi = pv_only['indicators'], (best_res['indicators'] if best_res else None)
    prem = prem_info['premium']
    d.title(f'{name}光储一体化储能配置及经济效益测算报告')
    d.P(f'为贯彻落实新能源上网电价市场化改革及新型储能高质量发展有关要求，科学确定{name}储能配置规模，'
        f'在项目可行性研究成果基础上，结合电力现货市场价格及新能源机制电价政策，对光伏电站配置储能后的电量消纳、'
        f'市场收益及全生命周期经济性开展测算。本报告为储能时长 {dur:g} 小时、{_scene_short(cfg)}情景下的测算结果。')
    d.H('一、测算依据')
    d.P(_BASIS)
    d.H('二、主要边界条件')
    d.P('本次测算的主要边界条件如下表。')
    d.table('主要边界条件', ['类别', '项目', '取值'], _boundary_rows(cfg, base, [(dur, k26)]))
    d.H('三、发电量与市场电价')
    d.P(f"经全年逐时模拟，光伏电站首年上网电量 {base['gen_mwh'] / 1e5:,.2f} 亿 kWh，弃电量 {base['curt_mwh'] / 1e5:,.2f} 亿 kWh，"
        f"弃电率 {base['curt_rate'] * 100:.2f}%。光伏上网电量按逐时现货价格结算，加权均价 {base['capture_price']:.4f} 元/kWh，"
        f"低于全时段算术均价 {base['mean_price']:.4f} 元/kWh，反映出光伏大发时段市场价格偏低的特点。{_mech_text(cfg, prem)}"
        f"本情景假设{_scene_text(cfg, base)}。")
    d.H('四、储能配置方案')
    d.P('在不同储能容量下分别进行全年逐时生产模拟，储能收益按相对纯光伏方案的增量计列，并与光伏电站合并计算一体化项目现金流，'
        '各容量测算结果如下表。表中储能年增量收益按满容量全年运行计，现金流测算中另计年运行天数、设备可利用率及容量衰减。')
    rows = []
    for _, r in df_scan.sort_values('cap(MWh)').iterrows():
        rows.append([f"{r['cap(MWh)']:g}", f"{r['P(MW)']:g}", f"{r['F_折算收益(元)'] / 1e4:,.1f}", f"{r['年循环']:.0f}",
                     _pc(r['储能增量IRR税后(%)']),
                     _pc(r['光储一体全投资IRR税后(%)']),
                     f"{r['光储一体全投资NPV税后(万元)']:,.0f}"])
    d.table('储能容量比选', ['储能容量(MWh)', '储能功率(MW)', '储能年增量收益(万元)', '年等效循环(次)',
                          '储能增量内部收益率', '光储一体全投资税后内部收益率', '一体化项目净现值(万元)'], rows)
    if best is None:
        d.P('各储能容量下储能增量财务净现值均为负值，配置储能后项目整体经济性不及纯光伏方案，本情景下不建议配置储能。')
    else:
        d.P(f"经比选，推荐配置储能 {best['cap(MWh)']:g} MWh / {best['P(MW)']:g} MW（{dur:g} 小时），储能年增量收益（按满容量全年计） "
            f"{best['F_折算收益(元)'] / 1e4:,.1f} 万元，年等效循环 {best['年循环']:.0f} 次，储能增量项目投资税后内部收益率 "
            f"{_pc(best['储能增量IRR税后(%)'])}，增量财务净现值 {best['储能增量NPV税后(万元)']:,.0f} 万元。")
    d.H('五、经济效益分析')
    if bi:
        d.table('主要财务指标对比', ['指标', '纯光伏方案', '光储一体化方案'], [
            ['静态总投资(万元)', _w(pv_only['static_invest']), _w(best_res['static_invest'])],
            ['项目投资内部收益率（所得税前）', _fp(po['IRR_pre']), _fp(bi['IRR_pre'])],
            ['项目投资内部收益率（所得税后）', _fp(po['IRR_after']), _fp(bi['IRR_after'])],
            ['资本金内部收益率', _fp(po['IRR_equity']), _fp(bi['IRR_equity'])],
            ['项目投资回收期（所得税后，年）', _fy(po['PB_after']), _fy(bi['PB_after'])],
            ['项目投资财务净现值（所得税后，万元）', _w(po['NPV_after']), _w(bi['NPV_after'])],
            ['资本金财务净现值（万元）', _w(po['NPV_equity']), _w(bi['NPV_equity'])]])
        d.P(f"配置储能后，项目投资税后内部收益率由 {_fp(po['IRR_after'])} 变为 {_fp(bi['IRR_after'])}，"
            f"财务净现值由 {_w(po['NPV_after'])} 万元增至 {_w(bi['NPV_after'])} 万元。"
            + ('储能部分增量收益率低于光伏电站自身收益率，使项目整体内部收益率略有下降，但高于 6% 的基准收益率，项目整体价值相应提高。'
               if bi['IRR_after'] < po['IRR_after'] else '储能部分增量收益率高于光伏电站自身收益率，项目整体收益水平有所提升。'))
        ann = annual_table(best_res, pv_only)
    else:
        d.table('纯光伏方案主要财务指标', ['指标', '数值'], [
            ['项目投资内部收益率（所得税后）', _fp(po['IRR_after'])], ['资本金内部收益率', _fp(po['IRR_equity'])],
            ['项目投资财务净现值（所得税后，万元）', _w(po['NPV_after'])]])
        ann = annual_table(pv_only)
    keep = ['年', '售电收入含税', '其中储能收入含税', '经营成本', '调整所得税', '所得税后净现金流']
    lab = ['年份', '售电收入', '其中：储能', '经营成本', '所得税', '税后净现金流']
    rows = [[r['年'].replace('(建设期)', '（建设期）')] + [f'{float(r[k]):,.0f}' for k in keep[1:]] for _, r in ann.iterrows()]
    d.table('推荐方案逐年现金流（万元）', lab, rows)
    if quote and quote.get('rows'):
        import pv_quote_grid as PQG
        PQG.report_section(d, quote, cfg, dur, k26, '六')
    d.H('七、结论与建议' if quote and quote.get('rows') else '六、结论与建议')
    if quote and quote.get('rows'):
        _b = next((r for r in quote['rows'] if r['is_base']), None)
        if _b and _b['quote'] is not None:
            d.P(f"基准造价下，全投资税后内部收益率达到 6% 的最低机制电价为 {_b['quote']:.4f} 元/kWh"
                f"（对应储能 {_b['cap']:g} MWh），按基准机制电价 {quote['mech_price']:.4f} 元/kWh 测算，"
                f"同一容量的全投资税后内部收益率为 {_fp(_b['irr_base'])}。")
    if best is None:
        d.P('在本情景边界条件下，配置储能不能提高项目整体经济效益，建议暂不配置储能，结合后续电价政策变化再行评估。')
    else:
        d.P(f"在本情景边界条件下，建议{name}配置 {dur:g} 小时储能 {best['cap(MWh)']:g} MWh（{best['P(MW)']:g} MW）。"
            f"该配置下光储一体化项目投资税后内部收益率 {_fp(bi['IRR_after'])}、财务净现值 {_w(bi['NPV_after'])} 万元，"
            f"较纯光伏方案增加净现值 {_w(bi['NPV_after'] - po['NPV_after'])} 万元。")
    d.P('测算结果受现货价格水平、弃电规模及机制电价执行方式影响较大，建议项目推进过程中结合最新市场价格、电网消纳条件及机制电价竞价结果对配置方案进行复核。')
    return d.save(path)


# ── 整合定容报告: 多个方案 (时长 × 机制补差情景) 的 result.json 合成一份 ──
def _parse_items(results):
    items = []
    for tag, r in results:
        sc = next(v for v in r['scenarios'].values() if v.get('pv_integrated'))
        pvi = sc['pv_integrated']
        items.append(dict(tag=tag, dur=float(r['sizing']['dur']), k26=float(r['sizing']['K26']), sc=sc, pvi=pvi,
                          cfg=pvi['settings'], base=pvi['pv_baseline'], po=pvi['pv_only'], best=pvi.get('best'),
                          cap=float(pvi.get('best_cap_mwh') or 0), project=r.get('project', '')))
    return items


def _pmf(it):
    return float(it['cfg'].get('post_mech_factor', 1.0))


def _gain(it):
    return (it['best'] or it['po'])['NPV_after'] - it['po']['NPV_after']


def _rng(vals, fmt=_w):
    lo, hi = min(vals), max(vals)
    return fmt(lo) if fmt(lo) == fmt(hi) else f'{fmt(lo)}~{fmt(hi)}'


def _sensitivity_section(d, items, sitems, cfg):
    """七、敏感性分析: 机制期满后收入系数。返回结论里用的一句话。"""
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    k0 = _pmf(items[0])
    fs = sorted({_pmf(it) for it in sitems if _pmf(it) != k0}, reverse=True)
    allf = [k0] + fs
    grp = {k0: items, **{f: [it for it in sitems if _pmf(it) == f] for f in fs}}
    lab = lambda f: f'{f * 100:g}%' + ('（基准）' if f == k0 else '')
    my = cfg['mech_years']
    d.H('七、敏感性分析')
    d.P(f"机制电价执行期满后，项目收入全部按市场价格结算，受新能源装机规模增长、电力供需形势变化等因素影响，未来市场价格存在较大不确定性。"
        f"为此，对执行期满后（第 {my + 1} 个运营年起）光伏及储能收入分别按测算值的 " + '、'.join(f'{f * 100:g}%' for f in fs)
        + ' 计取开展敏感性分析，其余边界条件不变。')
    po = {f: grp[f][0]['po'] for f in allf}
    d.table('纯光伏方案财务指标敏感性分析', ['期满后收入', '项目投资内部收益率（税前）', '项目投资内部收益率（税后）',
                                      '资本金内部收益率', '投资回收期（税后，年）', '项目投资净现值（税后，万元）'],
            [[lab(f), _fp(po[f]['IRR_pre']), _fp(po[f]['IRR_after']), _fp(po[f]['IRR_equity']), _fy(po[f]['PB_after']),
              _w(po[f]['NPV_after'])] for f in allf])
    rows = []
    for it0 in sorted(items, key=lambda x: (x['dur'], x['cfg']['mech_to_storage'])):
        for f in allf:
            it = next((x for x in grp[f] if x['dur'] == it0['dur']
                       and x['cfg']['mech_to_storage'] == it0['cfg']['mech_to_storage']), None)
            if it is None:
                continue
            b = it['best'] or it['po']
            rows.append([f"{it['dur']:g} 小时", scene(it), lab(f),
                         f"{it['cap']:g} MWh" if it['best'] else '不配置', _fp(b['IRR_after']), _w(b['NPV_after']), _w(_gain(it))])
    d.table('光储一体化方案推荐配置敏感性分析', ['储能时长', '结算情景', '期满后收入', '推荐储能', '一体化项目内部收益率（税后）',
                                          '一体化项目净现值（万元）', '较纯光伏增加净现值（万元）'], rows)
    fl = fs[-1]
    neg = [f for f in fs if po[f]['NPV_after'] < 0]
    txt = (f"期满后收入按 " + '、'.join(f'{f * 100:g}%' for f in fs) + f" 计时，纯光伏方案项目投资税后内部收益率由 {_fp(po[k0]['IRR_after'])} "
           + ('分别' if len(fs) > 1 else '') + '降至 ' + '、'.join(_fp(po[f]['IRR_after']) for f in fs)
           + f"，财务净现值由 {_w(po[k0]['NPV_after'])} 万元" + ('分别' if len(fs) > 1 else '') + '降至 '
           + '、'.join(_w(po[f]['NPV_after']) for f in fs) + ' 万元'
           + (f"；收入按 " + '、'.join(f'{f * 100:g}%' for f in neg) + " 计时，纯光伏方案财务净现值为负，项目投资税后内部收益率低于 6% 的基准收益率"
              if neg else '')
           + '。')
    # 储能: 每个系数下各情景净现值最优的时长与容量
    best = {}
    for f in allf:
        for it in grp[f]:
            k = (f, scene(it))
            if k not in best or (it['best'] or it['po'])['NPV_after'] > (best[k]['best'] or best[k]['po'])['NPV_after']:
                best[k] = it
    bd = {it['dur'] for it in best.values() if it['best']}
    note = None
    if len(bd) == 1 and all(it['best'] for it in best.values()):
        du = bd.pop()
        caps = [it['cap'] for it in best.values()]
        g = [_gain(it) for it in best.values() if _pmf(it) != k0]
        integ = [(it['best'])['NPV_after'] for it in best.values() if _pmf(it) == fl]
        txt += (f"各敏感性情形下，{du:g} 小时系统仍为最优储能时长，推荐容量 {_rng(caps, lambda v: f'{v:g}')} MWh，"
                f"储能较纯光伏增加净现值 {_rng(g)} 万元。储能对项目整体经济性的支撑作用在期满后收入下降时依然存在，"
                f"收入按 {fl * 100:g}% 计时，配置推荐规模储能后一体化项目财务净现值为 {_rng(integ)} 万元。")
        base_caps = [it['cap'] for k, it in best.items() if k[0] == k0]
        same = min(caps) >= min(base_caps) and max(caps) <= max(base_caps)
        note = (f"机制电价执行期满后的市场收入对项目整体经济性影响较大。期满后收入按 {fl * 100:g}% 计时，纯光伏方案财务净现值降至 "
                f"{_w(po[fl]['NPV_after'])} 万元，配置推荐规模储能后一体化项目财务净现值为 {_rng(integ)} 万元；"
                + ('推荐储能时长与容量区间不变。' if same else
                   f"推荐储能时长不变，推荐容量在 {_rng(caps, lambda v: f'{v:g}')} MWh 之间，基准推荐区间仍具合理性。")
                + '建议投资决策中充分考虑执行期满后的市场价格风险。')
    d.P(txt)
    return note


def _capex(it):
    return float(it['cfg'].get('pv_capex_per_w', 2.8))


def _sensitivity_section2(d, items, sitems, cfg, head=True, pv=True, tag='', pv_tag=''):
    """七、敏感性分析: 光伏单位造价 × 机制期满后收入系数 两因素组合。返回结论里用的一句话。
    整合多个弃电口径时: head/pv=False 不出标题、引言与纯光伏表, tag 加在储能表题与段首。"""
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    key = lambda it: (_capex(it), _pmf(it))
    k0 = key(items[0])
    every = items + [it for it in sitems if key(it) != k0]
    cs = sorted({_capex(it) for it in every}, reverse=True)
    fs = sorted({_pmf(it) for it in every}, reverse=True)
    allk = [(c, f) for c in cs for f in fs if any(key(it) == (c, f) for it in every)]
    grp = {k: [it for it in every if key(it) == k] for k in allk}
    lc = lambda c: f'{c:g} 元/W' + ('（基准）' if c == k0[0] else '')
    lf = lambda f: f'{f * 100:g}%' + ('（基准）' if f == k0[1] else '')
    my = cfg['mech_years']
    if head:
        d.H('七、敏感性分析')
        d.P('光伏单位造价直接决定项目初始投资规模；机制电价执行期满后，项目收入全部按市场价格结算，受新能源装机规模增长、'
            '电力供需形势变化等因素影响，未来市场价格存在较大不确定性。为此，对光伏单位造价按 ' + '、'.join(f'{c:g}' for c in sorted(cs))
            + f' 元/W，执行期满后（第 {my + 1} 个运营年起）光伏及储能收入按测算值的 ' + '、'.join(f'{f * 100:g}%' for f in fs)
            + ' 进行组合，开展敏感性分析，其余边界条件不变。')
    po = {k: grp[k][0]['po'] for k in allk}
    if pv:
        d.table('纯光伏方案财务指标敏感性分析' + (f'（{pv_tag}）' if pv_tag else ''), ['光伏单位造价', '期满后收入', '项目投资内部收益率（税前）', '项目投资内部收益率（税后）',
                                          '资本金内部收益率', '投资回收期（税后，年）', '项目投资净现值（税后，万元）', '度电成本（元/kWh）'],
                [[lc(c), lf(f), _fp(po[(c, f)]['IRR_pre']), _fp(po[(c, f)]['IRR_after']), _fp(po[(c, f)]['IRR_equity']),
                  _fy(po[(c, f)]['PB_after']), _w(po[(c, f)]['NPV_after']), f"{po[(c, f)]['LCOE']:.4f}"] for c, f in allk])
    rows = []
    for it0 in sorted(items, key=lambda x: (x['dur'], x['cfg']['mech_to_storage'])):
        for k in allk:
            it = next((x for x in grp[k] if x['dur'] == it0['dur']
                       and x['cfg']['mech_to_storage'] == it0['cfg']['mech_to_storage']), None)
            if it is None:
                continue
            b = it['best'] or it['po']
            rows.append([f"{it['dur']:g} 小时", scene(it), lc(k[0]), lf(k[1]),
                         f"{it['cap']:g} MWh" if it['best'] else '不配置', _fp(b['IRR_after']), _w(b['NPV_after']), _w(_gain(it))])
    d.table('光储一体化方案推荐配置敏感性分析' + (f'（{tag}）' if tag else ''), ['储能时长', '结算情景', '光伏单位造价', '期满后收入', '推荐储能',
                                          '一体化项目内部收益率（税后）', '一体化项目净现值（万元）', '较纯光伏增加净现值（万元）'], rows)
    # 纯光伏: 最好 / 最差组合, 达到基准收益率的组合
    hi, lo = max(allk, key=lambda k: po[k]['NPV_after']), min(allk, key=lambda k: po[k]['NPV_after'])
    ok = [k for k in allk if po[k]['NPV_after'] >= 0]
    kt = lambda k: f'造价 {k[0]:g} 元/W、期满后收入 {k[1] * 100:g}%'
    txt = '' if not pv else (f"纯光伏方案项目投资税后内部收益率在 {_fp(po[lo]['IRR_after'])}（{kt(lo)}）至 {_fp(po[hi]['IRR_after'])}（{kt(hi)}）之间，"
           f"财务净现值 {_w(po[lo]['NPV_after'])}~{_w(po[hi]['NPV_after'])} 万元。"
           + ('各组合下纯光伏方案财务净现值均为负，项目投资税后内部收益率均低于 6% 的基准收益率。' if not ok else
              '仅' + '；'.join(kt(k) for k in ok) + ' 时纯光伏方案财务净现值为正，其余组合项目投资税后内部收益率低于 6% 的基准收益率。'
              if len(ok) <= len(allk) / 2 else
              '除' + '；'.join(kt(k) for k in allk if k not in ok) + ' 外，其余组合纯光伏方案财务净现值均为正。'
              if len(ok) < len(allk) else '各组合下纯光伏方案财务净现值均为正。'))
    # 储能: 每个组合下各情景净现值最优的时长与容量
    best = {}
    for k in allk:
        for it in grp[k]:
            kk = (k, scene(it))
            if kk not in best or (it['best'] or it['po'])['NPV_after'] > (best[kk]['best'] or best[kk]['po'])['NPV_after']:
                best[kk] = it
    note = None
    bd = {it['dur'] for it in best.values() if it['best']}
    if len(bd) == 1 and all(it['best'] for it in best.values()):
        du = bd.pop()
        caps = [it['cap'] for it in best.values()]
        g = [_gain(it) for it in best.values()]
        txt += (f"{tag + '情形下，各敏感性组合中' if tag else '各敏感性组合下'}，{du:g} 小时系统均为最优储能时长，推荐容量 {_rng(caps, lambda v: f'{v:g}')} MWh，"
                f"储能较纯光伏增加净现值 {_rng(g)} 万元。")
        # 造价对推荐容量的影响: 同一系数、同一情景下不同造价的推荐容量差; 系数对容量: 最低系数 vs 基准系数的平均容量
        spread = max(max(v) - min(v) for v in [[best[((c, f), sc_)]['cap'] for c in cs if ((c, f), sc_) in best]
                                               for f in fs for sc_ in {kk[1] for kk in best}] if v)
        txt += ('光伏单位造价主要影响光伏电站自身经济性，对储能推荐规模影响较小' if spread <= 20 else
                f'光伏单位造价变化时储能推荐容量最多相差 {spread:g} MWh')
        cap_f = lambda f: np.mean([it['cap'] for kk, it in best.items() if kk[0][1] == f])
        txt += ('；期满后收入下降时储能增量收益相应减少，推荐容量有所收窄。' if cap_f(fs[-1]) < cap_f(k0[1]) else
                '；期满后收入下降时储能增量收益相应减少。')
        base_caps = [it['cap'] for kk, it in best.items() if kk[0] == k0]
        note = (f"光伏单位造价及机制电价执行期满后的市场收入对项目整体经济性影响较大。纯光伏方案财务净现值在 "
                f"{_w(po[lo]['NPV_after'])}~{_w(po[hi]['NPV_after'])} 万元之间"
                + ('，' + '；'.join(kt(k) for k in ok) + ' 时方能达到 6% 的基准收益率' if 0 < len(ok) < len(allk) else
                   '，各组合均未达到 6% 的基准收益率' if not ok else '')
                + f"。各组合下配置 {du:g} 小时储能 {_rng(caps, lambda v: f'{v:g}')} MWh 均可提高项目净现值 {_rng(g)} 万元，"
                + ('推荐储能时长与容量区间不变。' if min(caps) >= min(base_caps) and max(caps) <= max(base_caps) else
                   f"基准推荐区间 {_rng(base_caps, lambda v: f'{v:g}')} MWh 仍具合理性。")
                + '建议投资决策中重点控制光伏工程造价，并充分考虑执行期满后的市场价格风险。')
    else:
        for sc_ in sorted({kk[1] for kk in best}):
            its = [best[(k, sc_)] for k in allk if (k, sc_) in best]
            wb = [it for it in its if it['best']]
            if not wb:
                txt += f"{tag}{sc_}下，各组合配置储能均不能提高项目经济性。"
                continue
            txt += (f"{tag}{sc_}下，{len(wb)}/{len(its)} 个组合配置储能可提高项目经济性，最优时长 "
                    + '、'.join(f'{x:g}' for x in sorted({it['dur'] for it in wb})) + f" 小时，推荐容量 {_rng([it['cap'] for it in wb], lambda v: f'{v:g}')} MWh，"
                    f"较纯光伏增加净现值 {_rng([_gain(it) for it in wb])} 万元。")
        note = (f"光伏单位造价及机制电价执行期满后的市场收入对项目整体经济性影响较大，纯光伏方案财务净现值在 "
                f"{_w(po[lo]['NPV_after'])}~{_w(po[hi]['NPV_after'])} 万元之间。建议投资决策中重点控制光伏工程造价，并充分考虑执行期满后的市场价格风险。")
    d.P(txt)
    return note


def write_combined_report(results, path, title=None, sens=None, suffix=''):
    """results: [(方案名, result_json_dict), ...]; 各 result 的 scenarios 里第一个带 pv_integrated 的情景。
    sens: 同样格式的敏感性方案 (机制期满后收入系数、光伏造价不同), 给了就加一节敏感性分析;
    光伏造价也有变化时按 造价 × 期满后收入 两因素出表。suffix 只加在报告标题后, 如「（考虑弃电）」。"""
    items = _parse_items(results)
    sitems = _parse_items(sens or [])
    it0 = items[0]
    cfg, base, po = it0['cfg'], it0['base'], it0['po']
    name = title or _title_name(cfg, it0['project'])
    durs = sorted({it['dur'] for it in items})
    d = _Doc()
    two = len({_capex(it) for it in items + sitems}) > 1
    curt = base.get('curt_mwh', 0) > 0
    d.title(f'{name}光储一体化储能定容测算报告{suffix}')
    d.P(f'为贯彻落实新能源上网电价市场化改革及新型储能高质量发展有关要求，科学确定{name}储能配置规模，'
        f'在项目可行性研究成果基础上，结合电力现货市场价格及新能源机制电价政策，对 '
        + '、'.join(f'{x:g}' for x in durs) + ' 小时两类储能系统在两种机制电价结算情景下的配置规模及项目经济性开展测算'
        + ('，并对光伏单位造价及机制电价执行期满后市场收入开展敏感性分析' if two else
           '，并对机制电价执行期满后市场收入下降的情形进行敏感性分析' if sitems else '')
        + ('' if curt else '（测算不考虑光伏弃电）') + '，形成本报告。')
    d.H('一、测算依据')
    d.P(_BASIS)
    d.H('二、项目概况与边界条件')
    d.P(f"本项目光伏电站交流侧装机容量 {cfg['pv_ac_kw'] / 1000:g} MW、直流侧装机容量 {cfg['pv_dc_kw'] / 1000:g} MWp。"
        '本次测算的主要边界条件如下表。')
    d.table('主要边界条件', ['类别', '项目', '取值'],
            _boundary_rows(cfg, base, sorted({(it['dur'], it['k26']) for it in items})))
    d.H('三、发电量与市场电价')
    prem = cfg['mech_ratio'] * max(cfg['mech_price'] - cfg['mech_ref'], 0) if cfg['mech_price'] else 0.0
    d.P(f"经全年逐时模拟，光伏电站首年上网电量 {base['gen_mwh'] / 1e5:,.2f} 亿 kWh，"
        + (f"弃电量 {base['curt_mwh'] / 1e5:,.2f} 亿 kWh，弃电率 {base['curt_rate'] * 100:.2f}%。" if curt else '本报告不考虑弃电。')
        + f"光伏上网电量按逐时现货价格结算，加权均价 {base['capture_price']:.4f} 元/kWh，"
        f"低于全时段算术均价 {base['mean_price']:.4f} 元/kWh，光伏大发时段市场价格偏低，为储能将电量转移至高价时段提供了空间。"
        f"{_mech_text(cfg, prem)}")
    d.H('四、机制电价结算情景')
    d.P('储能增发上网电量能否纳入机制电量结算，取决于光伏自身发电量对机制电量的覆盖程度，对储能收益影响较大。本次测算设置两种情景：')
    d.P('情景一：光伏发电量已能覆盖机制电量，储能增发的上网电量按现货价格结算，不享受机制电价差价结算。')
    d.P(('情景二：限电较为严重、' if curt else '情景二：') + f'光伏发电量不足以覆盖机制电量，储能增发的上网电量同样纳入机制电量结算，'
        f'每千瓦时增加差价结算收入 {prem:.4f} 元' + ('（机制电价执行期内）。' if cfg['mech_years'] < N_OP else '。'))
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    d.H('五、储能定容测算')
    d.P('针对每种储能时长与结算情景，在不同储能容量下分别进行全年逐时生产模拟，储能收益按相对纯光伏方案的增量计列，'
        '并与光伏电站合并计算一体化项目现金流，以项目投资税后财务净现值最大确定推荐容量。各方案推荐结果如下表。')
    rows = []
    for it in sorted(items, key=lambda x: (x['dur'], x['cfg']['mech_to_storage'])):
        b = it['best']
        row = next((x for x in it['sc']['scan'] if float(x['cap(MWh)']) == it['cap']), None)
        rows.append([f"{it['dur']:g} 小时", scene(it),
                     f"{it['cap']:g} MWh / {it['cap'] / it['dur']:g} MW" if b else '不配置',
                     _pc(row['储能增量IRR税后(%)']) if row else '—',
                     _fp((b or it['po'])['IRR_after']), _w((b or it['po'])['NPV_after']),
                     _w((b or it['po'])['NPV_after'] - it['po']['NPV_after'])])
    d.table('各方案推荐配置及经济指标', ['储能时长', '结算情景', '推荐储能', '储能增量内部收益率',
                                    '一体化项目内部收益率（税后）', '一体化项目净现值（万元）', '较纯光伏增加净现值（万元）'], rows)
    for du in durs:
        grp = sorted([it for it in items if it['dur'] == du], key=lambda x: x['cfg']['mech_to_storage'])
        caps = sorted({float(x['cap(MWh)']) for it in grp for x in it['sc']['scan']})
        hdr = ['储能容量(MWh)']
        for it in grp:
            hdr += [f'{scene(it)}增量内部收益率', f'{scene(it)}一体化净现值(万元)']
        body = []
        for c in caps:
            line = [f'{c:g}']
            for it in grp:
                x = next((y for y in it['sc']['scan'] if float(y['cap(MWh)']) == c), None)
                line += ([_pc(x['储能增量IRR税后(%)']), _w(x['光储一体全投资NPV税后(万元)'])] if x else ['—', '—'])
            body.append(line)
        d.table(f'{du:g} 小时储能容量比选', hdr, body)
    d.H('六、经济效益分析')
    rows = [['纯光伏方案', '—', _fp(po['IRR_pre']), _fp(po['IRR_after']), _fp(po['IRR_equity']), _fy(po['PB_after']), _w(po['NPV_after'])]]
    for it in sorted(items, key=lambda x: (x['dur'], x['cfg']['mech_to_storage'])):
        b = it['best'] or it['po']
        rows.append([f"{it['dur']:g} 小时·{scene(it)}", f"{it['cap']:g} MWh" if it['best'] else '不配置',
                     _fp(b['IRR_pre']), _fp(b['IRR_after']), _fp(b['IRR_equity']), _fy(b['PB_after']), _w(b['NPV_after'])])
    d.table('纯光伏与光储一体化方案财务指标对比', ['方案', '储能配置', '项目投资内部收益率（税前）', '项目投资内部收益率（税后）',
                                          '资本金内部收益率', '投资回收期（税后，年）', '项目投资净现值（税后，万元）'], rows)
    with_st = [it for it in items if it['best']]
    up = [it for it in with_st if it['best']['IRR_after'] > it['po']['IRR_after']]
    d.P(f"纯光伏方案项目投资税后内部收益率 {_fp(po['IRR_after'])}、财务净现值 {_w(po['NPV_after'])} 万元，"
        f"度电成本 {po['LCOE']:.4f} 元/kWh。"
        + ('' if not with_st else
           '配置储能后，储能部分增量收益率高于光伏电站自身收益率及 6% 的基准收益率，项目整体内部收益率与财务净现值均有所提高。'
           if len(up) == len(with_st) else
           '配置储能后，储能部分增量收益率低于光伏电站自身收益率，项目整体内部收益率略有下降，'
           '但储能增量收益率高于 6% 的基准收益率，项目财务净现值相应增加。' if not up else
           '配置储能后，储能增量收益率高于 6% 的基准收益率，各方案项目财务净现值均有所增加。'))
    sens_note = (_sensitivity_section2 if two else _sensitivity_section)(d, items, sitems, cfg) if sitems else None
    # 结论: 各情景下净现值最大的时长及容量
    d.H('八、结论与建议' if sitems else '七、结论与建议')
    num = iter('一二三四五六七八九')
    by_scene = {}
    for it in items:
        k = scene(it)
        cur = by_scene.get(k)
        if cur is None or (it['best'] or it['po'])['NPV_after'] > (cur['best'] or cur['po'])['NPV_after']:
            by_scene[k] = it
    best_durs = {it['dur'] for it in by_scene.values()}
    if len(best_durs) == 1 and all(it['best'] for it in by_scene.values()):
        du = best_durs.pop()
        caps = sorted(it['cap'] for it in by_scene.values())
        rng = f'{caps[0]:g}' if caps[0] == caps[-1] else f'{caps[0]:g}~{caps[-1]:g}'
        mw = f'{caps[0] / du:g}' if caps[0] == caps[-1] else f'{caps[0] / du:g}~{caps[-1] / du:g}'
        others = [x for x in durs if x != du]
        d.P(f"（{next(num)}）推荐配置 {du:g} 小时储能 {rng} MWh（{mw} MW）。两种结算情景下均以 {du:g} 小时系统经济性最优，"
            + '；'.join(f"{k}推荐 {it['cap']:g} MWh，较纯光伏增加净现值 {_w((it['best'])['NPV_after'] - it['po']['NPV_after'])} 万元"
                       for k, it in sorted(by_scene.items())) + '。')
        if others:
            o = [it for it in items if it['dur'] in others]
            d.P(f"（{next(num)}）" + '、'.join(f'{x:g}' for x in others) + ' 小时系统单位造价略低，但新增容量的利用率及价差收益下降较快，较纯光伏'
                f"增加净现值 {_w(min((it['best'] or it['po'])['NPV_after'] - it['po']['NPV_after'] for it in o))}~"
                f"{_w(max((it['best'] or it['po'])['NPV_after'] - it['po']['NPV_after'] for it in o))} 万元，经济性不及 {du:g} 小时系统。")
    else:
        for k, it in sorted(by_scene.items()):
            d.P(f"{k}下，" + (f"推荐配置 {it['dur']:g} 小时储能 {it['cap']:g} MWh，较纯光伏增加净现值 "
                              f"{_w(it['best']['NPV_after'] - it['po']['NPV_after'])} 万元。" if it['best'] else '配置储能不能提高项目经济性，建议暂不配置。'))
    if sens_note:
        d.P(f"（{next(num)}）{sens_note}")
    # 情景二 vs 情景一: 按实际方向写 (不考虑弃电时储能电量全部来自光伏转移, 纳入机制结算反而少拿损耗部分的差价)
    g2 = {it['dur']: _gain(it) for it in items if it['cfg']['mech_to_storage']}
    g1 = {it['dur']: _gain(it) for it in items if not it['cfg']['mech_to_storage']}
    both = [x for x in g1 if x in g2]
    if both and all(g2[x] > g1[x] for x in both):
        d.P(f'（{next(num)}）储能增量收益对机制电价结算方式较为敏感。若储能增发电量可纳入机制电量结算，储能收益率明显提高，'
            '建议结合项目所在地机制电价竞价结果及实际限电情况确定最终配置规模。')
    elif both and all(g2[x] < g1[x] for x in both):
        d.P(f'（{next(num)}）储能增量收益对机制电价结算方式较为敏感。' + ('' if curt else '不考虑弃电时，储能充电电量全部来自光伏发电转移，')
            + '储能充放电损耗电量同样损失差价结算收入，储能纳入机制电量结算后增量收益低于按现货价格结算的情景。'
            '建议结合项目所在地机制电价竞价结果及实际限电情况确定最终配置规模。')
    else:
        d.P(f'（{next(num)}）储能增量收益受机制电价结算方式影响，建议结合项目所在地机制电价竞价结果及实际限电情况确定最终配置规模。')
    d.P(f"（{next(num)}）本次测算采用全年逐时现货价格，光伏加权均价 {base['capture_price']:.4f} 元/kWh"
        + (f"，高于机制电价参考结算均价 {cfg['mech_ref']:g} 元/kWh；若光伏大发时段市场价格进一步走低，光伏现货收益将相应下降"
           if cfg.get('mech_ref') and base['capture_price'] > cfg['mech_ref'] else '')
        + '。建议后续结合最新市场价格、电网消纳条件' + ('，对现货价格水平' if sitems else '') + '开展敏感性分析，并对配置方案进行复核。')
    d.P('各方案逐年现金流、储能容量比选及全年逐时调度结果详见配套测算底稿。')
    return d.save(path)


def _case_conclusion(lab, its, durs):
    """一个弃电口径的推荐结论句: 各结算情景净现值最优的时长与容量。"""
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    by_scene = {}
    for it in its:
        k = scene(it)
        if k not in by_scene or (it['best'] or it['po'])['NPV_after'] > (by_scene[k]['best'] or by_scene[k]['po'])['NPV_after']:
            by_scene[k] = it
    bd = {it['dur'] for it in by_scene.values() if it['best']}
    if len(bd) == 1 and all(it['best'] for it in by_scene.values()):
        du = bd.pop()
        caps = sorted(it['cap'] for it in by_scene.values())
        others = [it for it in its if it['dur'] != du]
        return (f"{lab}情形下，推荐配置 {du:g} 小时储能 {_rng(caps, lambda v: f'{v:g}')} MWh"
                f"（{_rng([c / du for c in caps], lambda v: f'{v:g}')} MW）。两种结算情景下均以 {du:g} 小时系统经济性最优，"
                + '；'.join(f"{k}推荐 {it['cap']:g} MWh，较纯光伏增加净现值 {_w(_gain(it))} 万元" for k, it in sorted(by_scene.items()))
                + ('；' + '、'.join(f'{x:g}' for x in durs if x != du) + ' 小时系统较纯光伏增加净现值 '
                   + _rng([_gain(it) for it in others]) + f' 万元，经济性不及 {du:g} 小时系统' if others else '') + '。')
    return (f"{lab}情形下，" + '；'.join(
        f"{k}" + (f"推荐配置 {it['dur']:g} 小时储能 {it['cap']:g} MWh，较纯光伏增加净现值 {_w(_gain(it))} 万元" if it['best']
                  else '配置储能不能提高项目经济性，建议暂不配置') for k, it in sorted(by_scene.items())) + '。')


def _merged_appendix(d, cs, cfg, label, main_po):
    """附件: 另一组光伏出力口径 (如出力不折减) 下各弃电情形的测算结果, 版式压缩为五部分。"""
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    srt = lambda its: sorted(its, key=lambda x: (x['dur'], x['cfg']['mech_to_storage']))
    sub = lambda t: d.para(t, cn='楷体', sz=14, bold=True, indent=True)
    lab0, items0, _ = cs[0]
    base, po = items0[0]['base'], items0[0]['po']
    durs = sorted({it['dur'] for _, its, _ in cs for it in its})
    d.H(f'附件  {label}情形测算结果')
    d.P(f'为便于比较，本附件按{label}口径（光伏出力及弃电量按标准输入原值计列）重新测算，其余边界条件及测算方法与正文相同，'
        + '分' + '、'.join(lab for lab, _, _ in cs) + '两种情形，主要结果如下。')
    sub('（一）发电量')
    d.P(f"{label}时光伏电站首年上网电量 {base['gen_mwh'] / 1e5:,.2f} 亿 kWh，"
        + '；'.join((f"{lab}情形下弃电量 {its[0]['base']['curt_mwh'] / 1e5:,.2f} 亿 kWh，弃电率 {its[0]['base']['curt_rate'] * 100:.2f}%"
                     if its[0]['base']['curt_mwh'] > 0 else f'{lab}情形下弃电量按 0 计') for lab, its, _ in cs)
        + f"。纯光伏方案项目投资税后内部收益率 {_fp(po['IRR_after'])}、财务净现值 {_w(po['NPV_after'])} 万元、度电成本 {po['LCOE']:.4f} 元/kWh，"
        f"较正文（税后内部收益率 {_fp(main_po['IRR_after'])}、财务净现值 {_w(main_po['NPV_after'])} 万元）"
        + ('明显改善。' if po['NPV_after'] > main_po['NPV_after'] else '有所下降。'))
    sub('（二）储能推荐配置')
    rows = []
    for lab, its, _ in cs:
        for it in srt(its):
            b = it['best'] or it['po']
            rows.append([lab, f"{it['dur']:g} 小时", scene(it), f"{it['cap']:g} MWh / {it['cap'] / it['dur']:g} MW" if it['best'] else '不配置',
                         _fp(b['IRR_after']), _fp(b['IRR_equity']), _w(b['NPV_after']), _w(_gain(it))])
    d.table(f'{label}各方案推荐配置及经济指标', ['弃电情形', '储能时长', '结算情景', '推荐储能', '一体化项目内部收益率（税后）',
                                           '资本金内部收益率', '一体化项目净现值（万元）', '较纯光伏增加净现值（万元）'], rows)
    sub('（三）敏感性分析')
    d.P(f'{label}时，同样对光伏单位造价及机制电价执行期满后收入系数组合开展敏感性分析。')
    for n, (lab, its, sv) in enumerate(cs):
        if sv:
            _sensitivity_section2(d, its, sv, cfg, head=False, pv=(n == 0), tag=f'{label}·{lab}', pv_tag=label)
    sub('（四）小结')
    for lab, its, _ in cs:
        d.P(_case_conclusion(f'{label}、{lab}', its, durs))


def write_merged_report(cases, path, title=None, appendix=None, appendix_label='光伏出力不折减'):
    """多个弃电口径合成一份整合报告 (2026-11-02)。cases: [(口径名, results, sens), ...], 第一个为主口径;
    results/sens 同 write_combined_report。各口径光伏出力相同、只是弃电不同, 纯光伏指标共用。
    appendix: 同样格式的另一组光伏出力口径 (如出力不折减), 给了就在结论后加附件, 结论里加一条对比。"""
    cs = [(lab, _parse_items(r), _parse_items(sv or [])) for lab, r, sv in cases]
    lab0, items0, sitems0 = cs[0]
    it0 = items0[0]
    cfg, base, po = it0['cfg'], it0['base'], it0['po']
    name = title or _title_name(cfg, it0['project'])
    durs = sorted({it['dur'] for _, its, _ in cs for it in its})
    labs = [lab for lab, _, _ in cs]
    scene = lambda it: '情景二' if it['cfg']['mech_to_storage'] else '情景一'
    srt = lambda its: sorted(its, key=lambda x: (x['dur'], x['cfg']['mech_to_storage']))
    two = any(len({_capex(it) for it in its + sv}) > 1 for _, its, sv in cs)
    has_sens = any(sv for _, _, sv in cs)
    bases = {lab: its[0]['base'] for lab, its, _ in cs}
    d = _Doc()
    d.title(f'{name}光储一体化储能定容测算报告')
    d.P(f'为贯彻落实新能源上网电价市场化改革及新型储能高质量发展有关要求，科学确定{name}储能配置规模，'
        f'在项目可行性研究成果基础上，结合电力现货市场价格及新能源机制电价政策，分' + '、'.join(labs) + '两种情形，对 '
        + '、'.join(f'{x:g}' for x in durs) + ' 小时两类储能系统在两种机制电价结算情景下的配置规模及项目经济性开展测算'
        + ('，并对光伏单位造价及机制电价执行期满后市场收入开展敏感性分析' if two else
           '，并对机制电价执行期满后市场收入下降的情形进行敏感性分析' if has_sens else '')
        + (f'，另附{appendix_label}情形的测算结果' if appendix else '') + '，形成本报告。')
    d.H('一、测算依据')
    d.P(_BASIS)
    d.H('二、项目概况与边界条件')
    d.P(f"本项目光伏电站交流侧装机容量 {cfg['pv_ac_kw'] / 1000:g} MW、直流侧装机容量 {cfg['pv_dc_kw'] / 1000:g} MWp。"
        '本次测算的主要边界条件如下表。')
    rows = _boundary_rows(cfg, base, sorted({(it['dur'], it['k26']) for _, its, _ in cs for it in its}))
    for r in rows:
        if r[1] == '首年上网电量 / 弃电率':
            r[2] = f"{base['gen_mwh'] / 1e5:,.2f} 亿kWh / " + '；'.join(f"{lab} {bases[lab]['curt_rate'] * 100:.2f}%" for lab in labs)
    d.table('主要边界条件', ['类别', '项目', '取值'], rows)
    d.H('三、发电量与市场电价')
    prem = mech_premium(cfg)
    d.P(f"经全年逐时模拟，光伏电站首年上网电量 {base['gen_mwh'] / 1e5:,.2f} 亿 kWh。"
        + '；'.join((f"{lab}情形下弃电量 {b['curt_mwh'] / 1e5:,.2f} 亿 kWh，弃电率 {b['curt_rate'] * 100:.2f}%，弃电时段储能不放电"
                     if b['curt_mwh'] > 0 else f"{lab}情形下弃电量按 0 计，全年不设储能禁放时段") for lab, b in bases.items())
        + f"。光伏上网电量按逐时现货价格结算，加权均价 {base['capture_price']:.4f} 元/kWh，"
        f"低于全时段算术均价 {base['mean_price']:.4f} 元/kWh，光伏大发时段市场价格偏低，为储能将电量转移至高价时段提供了空间。"
        f"{_mech_text(cfg, prem)}")
    d.H('四、机制电价结算情景')
    d.P('储能增发上网电量能否纳入机制电量结算，取决于光伏自身发电量对机制电量的覆盖程度，对储能收益影响较大。本次测算设置两种情景：')
    d.P('情景一：光伏发电量已能覆盖机制电量，储能增发的上网电量按现货价格结算，不享受机制电价差价结算。')
    d.P(f'情景二：光伏发电量不足以覆盖机制电量，储能增发的上网电量同样纳入机制电量结算，'
        f'每千瓦时增加差价结算收入 {prem:.4f} 元' + ('（机制电价执行期内）。' if cfg['mech_years'] < N_OP else '。'))
    d.H('五、储能定容测算')
    d.P('针对每种弃电情形、储能时长与结算情景，在不同储能容量下分别进行全年逐时生产模拟，储能收益按相对纯光伏方案的增量计列，'
        '并与光伏电站合并计算一体化项目现金流，以项目投资税后财务净现值最大确定推荐容量。各方案推荐结果如下表。')
    rows = []
    for lab, its, _ in cs:
        for it in srt(its):
            b = it['best']
            row = next((x for x in it['sc']['scan'] if float(x['cap(MWh)']) == it['cap']), None)
            rows.append([lab, f"{it['dur']:g} 小时", scene(it),
                         f"{it['cap']:g} MWh / {it['cap'] / it['dur']:g} MW" if b else '不配置',
                         _pc(row['储能增量IRR税后(%)']) if row and b else '—',
                         _fp((b or it['po'])['IRR_after']), _w((b or it['po'])['NPV_after']), _w(_gain(it))])
    d.table('各方案推荐配置及经济指标', ['弃电情形', '储能时长', '结算情景', '推荐储能', '储能增量内部收益率',
                                    '一体化项目内部收益率（税后）', '一体化项目净现值（万元）', '较纯光伏增加净现值（万元）'], rows)
    for du in durs:
        grp = [(lab, it) for lab, its, _ in cs for it in srt(its) if it['dur'] == du]
        caps = sorted({float(x['cap(MWh)']) for _, it in grp for x in it['sc']['scan']})
        hdr = ['储能容量(MWh)'] + [f'{lab}·{scene(it)}' for lab, it in grp]
        body = []
        for c in caps:
            line = [f'{c:g}']
            for _, it in grp:
                x = next((y for y in it['sc']['scan'] if float(y['cap(MWh)']) == c), None)
                line.append(_w(x['光储一体全投资NPV税后(万元)']) if x else '—')
            body.append(line)
        d.table(f'{du:g} 小时储能容量比选（一体化项目净现值，万元）', hdr, body)
    # 弃电对储能的贡献: 同一时长、情景下两种情形的增量净现值差
    pairs = []
    if len(cs) == 2:
        (la, ia, _), (lb, ib, _) = cs
        for a in srt(ia):
            b = next((x for x in ib if x['dur'] == a['dur'] and x['cfg']['mech_to_storage'] == a['cfg']['mech_to_storage']), None)
            if b:
                pairs.append((a, b))
        if pairs:
            d.P(f'对比两种弃电情形，{la}时储能可利用免费弃电充电，各方案较纯光伏增加净现值比{lb}高 '
                + _rng([_gain(a) - _gain(b) for a, b in pairs]) + ' 万元'
                + ('；其中情景二差异更为明显，' + f'{lb}时储能充电电量全部来自光伏发电转移，充放电损耗部分同样损失差价结算收入。'
                   if min(_gain(a) - _gain(b) for a, b in pairs if a['cfg']['mech_to_storage'])
                   > max(_gain(a) - _gain(b) for a, b in pairs if not a['cfg']['mech_to_storage']) else '。')
                if all(_gain(a) >= _gain(b) for a, b in pairs) else
                f'对比两种弃电情形，各方案较纯光伏增加净现值差值为 ' + _rng([_gain(a) - _gain(b) for a, b in pairs]) + ' 万元。')
    d.H('六、经济效益分析')
    rows = [['纯光伏方案', '—', '—', _fp(po['IRR_pre']), _fp(po['IRR_after']), _fp(po['IRR_equity']), _fy(po['PB_after']), _w(po['NPV_after'])]]
    for lab, its, _ in cs:
        for it in srt(its):
            b = it['best'] or it['po']
            rows.append([lab, f"{it['dur']:g} 小时·{scene(it)}", f"{it['cap']:g} MWh" if it['best'] else '不配置',
                         _fp(b['IRR_pre']), _fp(b['IRR_after']), _fp(b['IRR_equity']), _fy(b['PB_after']), _w(b['NPV_after'])])
    d.table('纯光伏与光储一体化方案财务指标对比', ['弃电情形', '方案', '储能配置', '项目投资内部收益率（税前）', '项目投资内部收益率（税后）',
                                          '资本金内部收益率', '投资回收期（税后，年）', '项目投资净现值（税后，万元）'], rows)
    with_st = [it for _, its, _ in cs for it in its if it['best']]
    no_st = [(lab, it) for lab, its, _ in cs for it in its if not it['best']]
    d.P(f"纯光伏方案项目投资税后内部收益率 {_fp(po['IRR_after'])}、财务净现值 {_w(po['NPV_after'])} 万元，度电成本 {po['LCOE']:.4f} 元/kWh"
        + ('，低于 6% 的基准收益率' if po['NPV_after'] < 0 else '') + '。'
        + ('配置储能后，储能增量收益率高于 6% 的基准收益率，项目整体内部收益率与财务净现值均有所提高。' if with_st else '')
        + ('' if not no_st else '但' + '、'.join(f"{lab}·{it['dur']:g} 小时{scene(it)}" for lab, it in no_st)
           + '各容量下储能增量净现值均为负，不建议配置储能。'))
    sens_notes = []
    if has_sens:
        if two:
            d.H('七、敏感性分析')
            allc = sorted({_capex(it) for _, its, sv in cs for it in its + sv})
            allf = sorted({_pmf(it) for _, its, sv in cs for it in its + sv}, reverse=True)
            d.P('光伏单位造价直接决定项目初始投资规模；机制电价执行期满后，项目收入全部按市场价格结算，受新能源装机规模增长、'
                '电力供需形势变化等因素影响，未来市场价格存在较大不确定性。为此，对光伏单位造价按 ' + '、'.join(f'{c:g}' for c in allc)
                + f" 元/W，执行期满后（第 {cfg['mech_years'] + 1} 个运营年起）光伏及储能收入按测算值的 " + '、'.join(f'{f * 100:g}%' for f in allf)
                + ' 进行组合，开展敏感性分析，其余边界条件不变。两种弃电情形下光伏上网电量相同，纯光伏方案指标一致。')
            for n, (lab, its, sv) in enumerate(cs):
                sens_notes.append((lab, _sensitivity_section2(d, its, sv, cfg, head=False, pv=(n == 0), tag=lab)))
        else:
            for lab, its, sv in cs:
                sens_notes.append((lab, _sensitivity_section(d, its, sv, cfg)))
    d.H('八、结论与建议' if has_sens else '七、结论与建议')
    num = iter('一二三四五六七八九十')
    for lab, its, _ in cs:
        d.P(f"（{next(num)}）" + _case_conclusion(lab, its, durs))
    acs = [(lab, _parse_items(r), _parse_items(sv or [])) for lab, r, sv in (appendix or [])]
    if acs:
        apo = acs[0][1][0]['po']
        bests = [(lab, it) for lab, its, _ in acs for it in its if it['best']]
        d.P(f"（{next(num)}）{appendix_label}时（详见附件），光伏首年上网电量 {acs[0][1][0]['base']['gen_mwh'] / 1e5:,.2f} 亿 kWh，"
            f"纯光伏方案项目投资税后内部收益率 {_fp(apo['IRR_after'])}、财务净现值 {_w(apo['NPV_after'])} 万元"
            + ('，达到 6% 的基准收益率' if apo['NPV_after'] >= 0 else '，仍低于 6% 的基准收益率')
            + ('；各方案推荐储能 ' + _rng([it['cap'] for _, it in bests], lambda v: f'{v:g}') + ' MWh，较纯光伏增加净现值 '
               + _rng([_gain(it) for _, it in bests]) + ' 万元' if bests else '')
            + '。光伏发电量水平对项目整体经济性影响显著，建议结合实测辐照资料及同类电站运行数据进一步复核发电量。')
    if two:
        allpo = {(_capex(it), _pmf(it)): it['po'] for it in items0 + sitems0}
        hi = max(allpo, key=lambda k: allpo[k]['NPV_after']); lo = min(allpo, key=lambda k: allpo[k]['NPV_after'])
        ok = [k for k in allpo if allpo[k]['NPV_after'] >= 0]
        kt = lambda k: f'造价 {k[0]:g} 元/W、期满后收入 {k[1] * 100:g}%'
        d.P(f"（{next(num)}）光伏单位造价及机制电价执行期满后的市场收入对项目整体经济性影响较大。纯光伏方案财务净现值在 "
            f"{_w(allpo[lo]['NPV_after'])}~{_w(allpo[hi]['NPV_after'])} 万元之间，"
            + ('仅' + '；'.join(kt(k) for k in ok) + ' 时达到 6% 的基准收益率' if ok and len(ok) <= len(allpo) / 2 else
               '除' + '；'.join(kt(k) for k in allpo if k not in ok) + ' 外均达到 6% 的基准收益率' if ok and len(ok) < len(allpo) else
               '各组合均未达到 6% 的基准收益率' if not ok else '各组合均达到 6% 的基准收益率')
            + '。储能在各组合下均可提高项目净现值，但不足以改变项目整体经济性的基本判断，建议投资决策中重点控制光伏工程造价，'
            '并充分考虑执行期满后的市场价格风险。')
    elif sens_notes:
        for lab, nt in sens_notes:
            if nt:
                d.P(f"（{next(num)}）{lab}情形下，{nt}")
    if pairs:
        def _m2s(its):     # 每个时长: (情景一增量, 情景二增量)
            return {du: tuple(next((_gain(x) for x in its if x['dur'] == du and x['cfg']['mech_to_storage'] == m), None)
                              for m in (False, True)) for du in durs}
        txt = ''
        for lab, its, _ in cs:
            g = {du: v for du, v in _m2s(its).items() if None not in v}
            if not g:
                continue
            if all(abs(b - a) <= 0.1 * max(abs(a), 1) for a, b in g.values()):
                txt += f'{lab}时，储能纳入机制电量结算与否对增量收益影响有限；'
            elif all(b < a for a, b in g.values()):
                nd = [x for x in its if x['cfg']['mech_to_storage'] and not x['best']]
                txt += (f'{lab}时，储能纳入机制电量结算后增量收益明显下降'
                        + ('，' + '、'.join(f"{x['dur']:g}" for x in nd) + ' 小时系统不宜配置' if nd else '') + '；')
            elif all(b > a for a, b in g.values()):
                txt += f'{lab}时，储能纳入机制电量结算后增量收益明显提高；'
        d.P(f"（{next(num)}）储能经济性受弃电规模及机制电价结算方式影响较大。" + (txt[:-1] + '。' if txt else '')
            + '建议结合项目所在地机制电价竞价结果及实际限电情况确定最终配置规模。')
    d.P(f"（{next(num)}）本次测算采用全年逐时现货价格，光伏加权均价 {base['capture_price']:.4f} 元/kWh"
        + (f"，高于机制电价参考结算均价 {cfg['mech_ref']:g} 元/kWh；若光伏大发时段市场价格进一步走低，光伏现货收益将相应下降"
           if cfg.get('mech_ref') and base['capture_price'] > cfg['mech_ref'] else '')
        + '。建议后续结合最新市场价格、电网消纳条件，对现货价格水平开展敏感性分析，并对配置方案进行复核。')
    d.P('各方案逐年现金流、储能容量比选及全年逐时调度结果详见配套测算底稿。')
    if acs:
        _merged_appendix(d, acs, cfg, appendix_label, po)
    return d.save(path)


if __name__ == '__main__':
    import argparse, json
    ap = argparse.ArgumentParser(description='把多个光储一体方案的 result.json 合成一份整合定容报告')
    ap.add_argument('results', nargs='+', help='方案名=result.json 路径')
    ap.add_argument('-o', '--out', required=True)
    ap.add_argument('--title', default=None)
    ap.add_argument('--sens', nargs='*', default=[], help='敏感性方案 方案名=result.json (机制期满后收入系数 / 光伏造价不同)')
    ap.add_argument('--suffix', default='', help='标题后缀, 如「（考虑弃电）」')
    a = ap.parse_args()
    load = lambda xs: [(x.split('=', 1)[0], json.load(open(x.split('=', 1)[1], encoding='utf-8'))) for x in xs]
    print(write_combined_report(load(a.results), a.out, a.title, sens=load(a.sens), suffix=a.suffix))
