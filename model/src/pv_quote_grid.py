"""光储一体: 造价区间 × 6% 最低机制电价反求 × 前线开发经理报价速查表 (2026-11-13 并入主工程)。

来源: 我的光储工作区/批量测算/尧都100MW_12年机制报价_* 的一次性脚本 (同仁做的三个功能), 改为主流程内置:
  1) 光伏造价、储能造价各取 基准 ± 0.05 / 0.10 / 0.15 (步长 0.05) 组网格;
  2) 每个造价组合 × 每个扫描容量, 反求 光储一体全投资税后 NPV(6%) ≥ 0 的最低机制电价
     (= 全投资税后 IRR ≥ 6%), 按 0.0001 元/kWh 向上取档并复核下一低档;
  3) 每个组合取最低报价对应的储能容量为推荐, 出速查表 (Excel 一页 + Word 报告一节)。

口径:
- 调度 (LP) 不随造价、机制电价重跑。储能不拿补差时, LP 与机制电价无关, 结果是精确的;
  储能也拿补差时, 储能补差部分按当前调度的净上网电量随补差线性缩放, 调度本身沿用当前机制电价下的结果 (近似)。
- 机制电价低于参考结算均价时补差为 0 (沿用 max(机制价 − 参考价, 0) 单向口径), 所以反求下限是参考价;
  参考价下已达 6% 的, 记为“无需补差”。
- 造价为初始静态造价; 储能换电投资等按所选储能生命周期模式(默认 25 年·第 13 年换直流侧)进逐年现金流。
"""
import math

import numpy as np
import pandas as pd

from finance_pv import StorageAddon, calc, _npv, NPV_RATES
from storage_lifecycle import storage_kwargs
import pv_integrated as PVI

STEP = 0.05
SPANS = (0.0, 0.05, 0.10, 0.15)
TICK = 1e-4
P_MAX = 2.0          # 反求机制电价上限 (元/kWh), 超过视为无解
RATE = NPV_RATES['after']


def offsets(span):
    n = int(round(float(span or 0) / STEP))
    return [round(k * STEP, 4) for k in range(-n, n + 1)]


def _unit_mech(r, base, prem0, cfg):
    """储能也拿补差时, 每 1 元/kWh 补差对应的储能年化补差收益 (元); 不拿返回 0。"""
    if not cfg.get('mech_to_storage') or not prem0:
        return 0.0
    return PVI._storage_mech_yuan(r, base, prem0) / prem0


class _Cap:
    """一个扫描容量: 缓存造价无关的调度量, 按 (光伏造价, 储能造价, 机制电价) 出现金流。"""

    def __init__(self, r, dur, cfg, prem0):
        self.cap = float(r['cap(MWh)'])
        self.p_mw = float(r['P(MW)']) if 'P(MW)' in r and pd.notna(r['P(MW)']) else self.cap / dur
        self.dur = dur
        base = float(r['F_折算收益(元)']) - float(r.get('年化容量电价(元)', 0) or 0)
        self.u = _unit_mech(r, base, prem0, cfg)
        self.base_nomech = base - self.u * prem0       # 去掉当前补差后的储能年化基数
        self.cycles = float(r.get('年循环', 330) or 330)
        self.cfg = cfg

    def run(self, pv_in, k26, prem):
        mech_y = self.u * prem
        st = StorageAddon(cap_kwh=self.cap * 1000, p_kw=self.cap / self.dur * 1000, K26=k26,
                          rev_base_yuan=self.base_nomech + mech_y, cycles_per_yr=self.cycles, rev_mech_yuan=mech_y,
                          mech_years=int(self.cfg.get('mech_years', 99)),
                          post_mech_factor=float(self.cfg.get('post_mech_factor', 1.0)), **storage_kwargs(self.cfg))
        return calc(pv_in, st)


def _pv_in(pv_base, cfg, pv_cost, mech_price):
    c = dict(cfg, pv_capex_per_w=pv_cost, mech_price=mech_price)
    if mech_price <= 0:
        c['post_mech_factor'] = 1.0
    pv_in, info = PVI.pv_inputs(pv_base, c)
    return pv_in, info['premium']


def _eval(capobj, pv_base, cfg, pv_cost, k26, price):
    pv_in, prem = _pv_in(pv_base, cfg, pv_cost, price)
    return capobj.run(pv_in, k26, prem)


def _metrics(x):
    i = x['indicators']
    return dict(irr=i['IRR_after'], equity=i['IRR_equity'], npv=float(_npv(x['cf_after'], RATE)))


def floor_price(capobj, pv_base, cfg, pv_cost, k26):
    """最低机制电价 (元/kWh, 向上取 0.0001 档), 使一体全投资税后 NPV(6%) ≥ 0。返回 (价, 状态)。
    状态: ok / no_subsidy (参考价下已达标) / none (P_MAX 内达不到) / n/a (机制比例或年限为 0)。"""
    ref = float(cfg['mech_ref'])
    if float(cfg['mech_ratio']) <= 0 or int(cfg['mech_years']) <= 0:
        return None, 'n/a'
    f = lambda p: _metrics(_eval(capobj, pv_base, cfg, pv_cost, k26, p))['npv']
    lo = max(ref, 0.0)
    if f(lo) >= 0:
        return round(lo, 4), 'no_subsidy'
    hi = lo + 0.2
    while f(hi) < 0:
        hi += 0.2
        if hi > P_MAX:
            return None, 'none'
    for _ in range(60):                      # 二分 (NPV 随机制电价单调不减)
        mid = (lo + hi) / 2
        if f(mid) >= 0:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-9:
            break
    q = math.ceil(hi / TICK - 1e-6) * TICK
    while f(q) < 0:                          # 取档后复核
        q += TICK
    while q - TICK >= ref and f(q - TICK) >= 0:
        q -= TICK
    return round(q, 4), 'ok'


def run(df_scan, pv_base, cfg, dur, k26, prem0):
    """返回 dict(base_floor={cap: (价, 状态)}, rows=[每个造价组合一行], pv_costs, st_costs, ...)。"""
    caps = [_Cap(r, dur, cfg, prem0) for _, r in df_scan.sort_values('cap(MWh)').iterrows()
            if float(r['cap(MWh)']) > 0]
    pv0, st0, mp0 = float(cfg['pv_capex_per_w']), float(k26), float(cfg['mech_price'])
    pv_costs = [round(pv0 + d, 4) for d in offsets(cfg.get('pv_cost_span', 0))]
    st_costs = [round(st0 + d, 4) for d in offsets(cfg.get('st_cost_span', 0))]
    pv_costs = [v for v in pv_costs if v > 0]
    st_costs = [v for v in st_costs if v > 0]
    rows, base_floor = [], {}
    for pc in pv_costs:
        for sc in st_costs:
            cand = []
            for c in caps:
                q, stt = floor_price(c, pv_base, cfg, pc, sc)
                at_base = _metrics(_eval(c, pv_base, cfg, pc, sc, mp0))
                at_q = _metrics(_eval(c, pv_base, cfg, pc, sc, q)) if q is not None else None
                cand.append(dict(cap=c.cap, p_mw=c.p_mw, quote=q, status=stt, at_q=at_q, at_base=at_base))
                if abs(pc - pv0) < 1e-9 and abs(sc - st0) < 1e-9:
                    base_floor[c.cap] = (q, stt)
            ok = [v for v in cand if v['quote'] is not None]
            best = min(ok, key=lambda v: (v['quote'], -v['at_base']['npv'], v['cap'])) if ok else None
            npv_best = max(cand, key=lambda v: (v['at_base']['npv'], -v['cap'])) if cand else None
            rows.append(dict(
                pv_cost=pc, st_cost=sc, is_base=abs(pc - pv0) < 1e-9 and abs(sc - st0) < 1e-9,
                pv_total_wan=pc * cfg['pv_dc_kw'] / 10.0,
                st_total_wan=(sc * best['cap'] * 100.0) if best else None,
                quote=best['quote'] if best else None, status=best['status'] if best else 'none',
                cap=best['cap'] if best else None, p_mw=best['p_mw'] if best else None,
                irr_q=best['at_q']['irr'] if best else None, equity_q=best['at_q']['equity'] if best else None,
                irr_base=best['at_base']['irr'] if best else None, npv_base=best['at_base']['npv'] if best else None,
                npv_best_cap=npv_best['cap'] if npv_best else None,
                npv_best_irr=npv_best['at_base']['irr'] if npv_best else None))
    approx = bool(cfg.get('mech_to_storage')) and prem0 > 0
    return dict(rows=rows, base_floor=base_floor, pv_costs=pv_costs, st_costs=st_costs,
                pv_span=float(cfg.get('pv_cost_span', 0) or 0), st_span=float(cfg.get('st_cost_span', 0) or 0),
                mech_price=mp0, mech_ref=float(cfg['mech_ref']), approx_storage_mech=approx)


def add_floor_column(df_scan, q):
    """定容扫描表加一列: 基准造价下各容量 6% 最低机制电价。"""
    col = '6%最低机制电价(元/kWh)'
    df_scan[col] = [q['base_floor'].get(float(c), (None, ''))[0] for c in df_scan['cap(MWh)']]
    return col


# ── 输出 ──
def _f4(v):
    return '—' if v is None else f'{v:.4f}'


def _pct3(v):
    return '—' if v is None else f'{v * 100:.3f}%'


def _quote_text(r):
    if r['quote'] is None:
        return f'>{P_MAX:g}' if r['status'] == 'none' else '—'
    return _f4(r['quote']) + ('*' if r['status'] == 'no_subsidy' else '')


def quick_df(q):
    """前线报价速查 (Excel 页 / 网页表)。"""
    out = []
    for r in q['rows']:
        out.append({
            '光伏单价(元/W)': r['pv_cost'], '储能单价(元/Wh)': r['st_cost'],
            '光伏总造价(万元)': round(r['pv_total_wan'], 0),
            '储能总造价(万元)': None if r['st_total_wan'] is None else round(r['st_total_wan'], 0),
            '6%最低机制报价(元/kWh)': r['quote'],
            '推荐储能功率(MW)': r['p_mw'], '推荐储能容量(MWh)': r['cap'],
            '最低报价时全投资税后IRR(%)': None if r['irr_q'] is None else round(r['irr_q'] * 100, 3),
            '最低报价时资本金IRR(%)': None if r['equity_q'] is None else round(r['equity_q'] * 100, 3),
            '基准报价时全投资税后IRR(%)': None if r['irr_base'] is None else round(r['irr_base'] * 100, 3),
            '基准报价时NPV税后6%(万元)': None if r['npv_base'] is None else round(r['npv_base'], 1),
            '基准报价NPV最优容量(MWh)': r['npv_best_cap'],
            '备注': ('基准造价; ' if r['is_base'] else '') + {
                'no_subsidy': '参考价下已达6%, 无需补差', 'none': f'{P_MAX:g}元/kWh内达不到6%',
                'n/a': '机制比例或执行年限为0, 机制电价不影响收益'}.get(r['status'], ''),
        })
    return pd.DataFrame(out)


def matrix_df(q):
    """最低机制报价二维表: 行 = 光伏单价, 列 = 储能单价。"""
    m = {(r['pv_cost'], r['st_cost']): r['quote'] for r in q['rows']}
    return pd.DataFrame([[m.get((pc, sc)) for sc in q['st_costs']] for pc in q['pv_costs']],
                        index=pd.Index(q['pv_costs'], name='光伏单价(元/W) \\ 储能单价(元/Wh)'),
                        columns=q['st_costs'])


def write_sheets(xlsx_path, q):
    from openpyxl import load_workbook
    with pd.ExcelWriter(xlsx_path, engine='openpyxl', mode='a', if_sheet_exists='replace') as xw:
        quick_df(q).to_excel(xw, sheet_name='前线报价速查', index=False)
        if len(q['pv_costs']) > 1 or len(q['st_costs']) > 1:
            matrix_df(q).to_excel(xw, sheet_name='最低机制报价矩阵')
    wb = load_workbook(xlsx_path)
    for n in ('前线报价速查', '最低机制报价矩阵'):
        if n in wb.sheetnames:
            ws = wb[n]
            for col in ws.columns:
                w = max(len(str(c.value)) if c.value is not None else 0 for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max(10, w * 1.6), 40)
    wb.save(xlsx_path)


def report_section(d, q, cfg, dur, k26, num):
    """Word 报告一节「开发经理报价速查表」(用 pv_integrated._Doc 排版)。"""
    rows = q['rows']
    grid = len(q['pv_costs']) > 1 or len(q['st_costs']) > 1
    d.H(f'{num}、开发经理报价速查表')
    span_t = []
    if q['pv_span'] > 0:
        span_t.append(f"光伏造价在基准 {cfg['pv_capex_per_w']:.2f} 元/W 上下各 {q['pv_span']:.2f} 元/W")
    if q['st_span'] > 0:
        span_t.append(f"储能造价在基准 {k26:.2f} 元/Wh 上下各 {q['st_span']:.2f} 元/Wh")
    d.P((('本节按' + '，'.join(span_t) + f'、步长 {STEP:.2f} 组合，共 {len(rows)} 组造价，') if grid else
         f"本节按基准造价（光伏 {cfg['pv_capex_per_w']:.2f} 元/W、储能 {k26:.2f} 元/Wh），")
        + '对各储能容量分别反求光储一体化项目投资税后内部收益率达到 6% 所需的最低机制电价，按 0.0001 元/kWh 向上取档并复核下一低档；'
          '每组造价取最低机制报价对应的储能容量作为推荐配置（同价比较 6% 折现净现值）。'
        + f"基准机制电价 {q['mech_price']:.4f} 元/kWh，机制电量比例 {cfg['mech_ratio']:.2f}，执行 {int(cfg['mech_years'])} 年。")
    tab = []
    for r in rows:
        tab.append([f"{r['pv_cost']:.2f}", f"{r['st_cost']:.2f}", PVI._w(r['pv_total_wan']), PVI._w(r['st_total_wan']),
                    _quote_text(r),
                    '—' if r['cap'] is None else f"{r['p_mw']:g}／{r['cap']:g}",
                    _pct3(r['irr_q']), _pct3(r['irr_base'])])
    d.table('造价、最低机制报价与推荐配储',
            ['光伏单价\n（元/瓦）', '储能单价\n（元/瓦时）', '光伏总造价\n（万元）', '储能总造价\n（万元）',
             '最低机制报价\n（元/千瓦时）', '推荐储能功率／容量\n（兆瓦／兆瓦时）', '最低报价时\n全投资税后收益率',
             '基准报价时\n全投资税后收益率'], tab)
    notes = [f"光伏总造价按 {cfg['pv_dc_kw'] / 1000:g} 兆瓦峰值直流装机计，储能总造价按各行推荐储能容量计，"
             '均为初始静态造价，后续换电投资计入逐年现金流。“基准报价时”指按基准机制电价测算的同一容量收益率。']
    if any(r['status'] == 'no_subsidy' for r in rows):
        notes.append(f"标“*”的报价等于参考结算均价 {q['mech_ref']:.4f} 元/千瓦时，表示不需机制补差即可达到 6%。")
    if any(r['status'] == 'none' for r in rows):
        notes.append(f'标“>{P_MAX:g}”的组合在 {P_MAX:g} 元/千瓦时以内达不到 6%。')
    if q['approx_storage_mech']:
        notes.append('本情景储能也拿补差：反求时储能补差按当前调度的净上网电量随机制电价线性缩放，调度沿用基准机制电价下的结果，'
                     '最低报价与基准报价相差较大时建议按该报价重新测算复核。')
    d.P(''.join(notes))
    if grid and len(q['pv_costs']) > 1 and len(q['st_costs']) > 1:
        m = {(r['pv_cost'], r['st_cost']): r for r in rows}
        d.table('最低机制报价速查矩阵（元/千瓦时）',
                ['光伏＼储能'] + [f'{sc:.2f}' for sc in q['st_costs']],
                [[f'{pc:.2f}'] + [_quote_text(m[(pc, sc)]) for sc in q['st_costs']] for pc in q['pv_costs']])
        d.P('矩阵行为光伏单价（元/瓦），列为储能单价（元/瓦时），各格推荐容量见上表。')


def to_json(q):
    return dict(pv_costs=q['pv_costs'], st_costs=q['st_costs'], pv_span=q['pv_span'], st_span=q['st_span'],
                approx_storage_mech=q['approx_storage_mech'],
                base_floor={f'{k:g}': {'quote': v[0], 'status': v[1]} for k, v in q['base_floor'].items()},
                rows=[{k: (None if isinstance(v, float) and not np.isfinite(v) else v) for k, v in r.items()}
                      for r in q['rows']])
