# -*- coding: utf-8 -*-
"""税收优惠：按省份、项目类型、首个运营年，从 tax_params.json 算出逐年企业所得税率和增值税即征即退比例。

四条经评链路共用（投顾流、独储议案 V3.4.2、yzs 绿电直连、风光储）。用法：
    from tax import plan
    tp = plan('甘肃', 'fgc', cod_year=2027, years=25, opts={'mix': {'wind': 1.0}})
    tp['rates']      # 长度 years+1，下标 0＝建设期，1..years＝第 k 个运营年
    tp['applied']    # 套用了哪几项（名称、年份、依据：文号＋条款＋原文）
    tp['skipped']    # 没套用的项和原因（待核、已废止、不适用）
opts：
    enabled        False＝整体关闭（rates 全为 25%，applied 为空）
    off            [item_id…] 逐项关闭
    on             [item_id…] 把默认关闭（待核）的项强制打开（用户自担，报告里注明）
    offshore       True＝海上风电（才有增值税即征即退）
    west15_extend  True＝假设西部 15% 到期后延续（默认按原文 2030-12-31 止）
    half_rate      'applicable'（默认，西部减半期按 15% 减半，财税〔2009〕69 号第一条）／'statutory'（一律按 25% 减半）
    mix            {'wind','pv','storage'} 收入占比（风光储、绿电直连用），三免三减半只对可享部分
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
BASE = 0.25
_P = None


def params():
    global _P
    if _P is None:
        _P = json.loads((HERE / 'tax_params.json').read_text('utf-8'))
    return _P


def norm_prov(p):
    p = (p or '').strip()
    for suf in ('维吾尔自治区', '壮族自治区', '回族自治区', '自治区', '省', '市'):
        if p.endswith(suf) and len(p) > len(suf):
            return p[:-len(suf)]
    return {'蒙西': '内蒙古', '蒙东': '内蒙古', '冀北': '河北', '河北南网': '河北'}.get(p, p)


def _cite(src_ids):
    P = params()['sources']
    out = []
    for s in src_ids:
        d = P.get(s)
        if d:
            out.append({'id': s, 'title': d['title'], 'doc_no': d.get('doc_no'), 'date': d.get('date'), 'url': d.get('url'),
                        'policy_lib': d.get('policy_lib'), 'quotes': d.get('quotes') or {}, 'cites': d.get('cites') or {},
                        'cite_ok': d.get('cite_ok', True), 'cite_note': d.get('cite_note')})
    return out


def _west15_status(prov, ptype):
    P = params()
    if prov not in P['west_provinces']:
        return None, '不在西部地区'
    if ptype == 'storage':
        if prov in P['west_storage_ok']:
            return '已核', '、'.join(P['west_entries'].get(prov, []))
        if prov in P.get('west_storage_national', []):      # 11-18 用户定：依全国目录默认套用
            return '依全国目录', P['dispute_text']['storage_west15']
        return '待核', '本省西部新增条目没有储能电站运营，只有全国鼓励类「各类新型储能技术及应用」，待核'
    if ptype == 'fgc':
        ok = prov in P['west_fgc_ok']
    else:
        ok = prov in P['west_windpv_ok']
    return ('已核' if ok else '待核'), ('、'.join(P['west_entries'].get(prov, [])) if ok else '本省西部新增条目没有单独的风光场站运营，待核')


def plan(province, ptype, cod_year, years, opts=None):
    o = dict(opts or {})
    prov = norm_prov(province)
    T = int(years) + 1
    res = {'enabled': o.get('enabled', True) is not False, 'province': prov, 'type': ptype, 'cod_year': int(cod_year),
           'base_rate': BASE, 'rates': [BASE] * T, 'vat_refund': [0.0] * T, 'applied': [], 'skipped': [], 'notes': [],
           'version': params()['version']}
    if not res['enabled']:
        res['notes'].append('税收优惠已整体关闭，企业所得税按 25% 计')
        return res
    off, force = set(o.get('off') or []), set(o.get('on') or [])
    cal = lambda k: int(cod_year) + k - 1           # 第 k 个运营年的日历年
    items = {it['id']: it for it in params()['items']}

    # ── 西部大开发 15% ──
    st, basis = _west15_status(prov, ptype)
    west = False
    if st:
        it = items['west15']
        if 'west15' in off:
            res['skipped'].append({'id': 'west15', 'name': it['name'], 'reason': '用户关闭'})
        elif st in ('已核', '依全国目录') or 'west15' in force:
            west = True
            last = 9999 if o.get('west15_extend') else 2030
            yrs = [k for k in range(1, T) if cal(k) <= last]
            res['applied'].append({'id': 'west15', 'name': it['name'], 'rate': 0.15, 'years': yrs,
                                   'calendar': f"{cal(yrs[0])}–{cal(yrs[-1])}" if yrs else '',
                                   'basis': basis, 'cond': it['cond'], 'forced': st == '待核',
                                   'dispute': basis if st == '依全国目录' else None, 'status': st, 'src': _cite(it['src']),
                                   'entry_cites': params().get('west_entry_cites', {}).get(prov) if st == '已核' else None})
            if not o.get('west15_extend') and T - 1 > len(yrs):
                res['notes'].append(f'西部大开发 15% 按公告执行到 2030-12-31，{cal(len(yrs) + 1)} 年起按 25% 计')
            if o.get('west15_extend'):
                res['notes'].append('假设西部大开发 15% 到期后延续（公告原文只到 2030-12-31）')
        else:
            res['skipped'].append({'id': 'west15', 'name': it['name'], 'reason': basis, 'status': st})
    west_last = (9999 if o.get('west15_extend') else 2030) if west else 0

    def type_rate(k):
        return 0.15 if west and cal(k) <= west_last else BASE

    # ── 三免三减半：按类型拆可享部分 ──
    it = items['sanmian']
    mix = dict(o.get('mix') or {})
    if ptype in ('wind', 'pv', 'storage'):
        mix = {ptype: 1.0}
    elif not mix:
        mix = {o['gen']: 1.0} if ptype in ('fgc', 'gdz') and o.get('gen') in ('wind', 'pv') else {}
    elig, why = 0.0, []
    for part, share in mix.items():
        bt = it['by_type'].get(part) or {}
        if not share:
            continue
        ok = bt.get('status') == '已核' or bt.get('default') is True or part in force or 'sanmian' in force and part != 'storage'
        if part == 'storage' and 'sanmian' not in force:
            ok = False
        if part == 'pv' and o.get('no_pv_sanmian'):
            ok = False
            why.append('光伏部分：对照情景不套')
            continue
        if ok and 'sanmian' not in off:
            elig += float(share)
        else:
            why.append(f"{ {'wind': '风电', 'pv': '光伏', 'storage': '储能'}[part]}部分：{bt.get('basis', '')}")
    if ptype in ('fgc', 'gdz') and not mix:
        why.append('没有给出风电、光伏、储能的收入占比，三免三减半不套用')
    hr = o.get('half_rate') or 'applicable'
    if elig > 0:
        yrs0, yrs1 = [k for k in range(1, min(4, T))], [k for k in range(4, min(7, T))]
        res['applied'].append({'id': 'sanmian', 'name': it['name'], 'share': round(elig, 4), 'exempt_years': yrs0, 'half_years': yrs1,
                               'half_basis': ('西部大开发企业减半期按 15% 减半（7.5%，财税〔2009〕69 号第一条；该条现行有效性待核，若不适用则为 12.5%）'
                                              if west and hr == 'applicable'
                                              else '减半期按 25% 减半'),
                               'basis': it['by_type'].get('wind', {}).get('basis') if mix.get('wind') else it['by_type'].get('pv', {}).get('basis', ''),
                               'dispute': params()['dispute_text']['pv_sanmian'] if mix.get('pv') and not o.get('no_pv_sanmian') else None,
                               'cond': '自第一个运营年（含试运营）起算；须与目录外项目分开核算（财税〔2008〕46 号第二条）',
                               'src': _cite(it['src'] + (['CS2009_69'] if west and hr == 'applicable' else []))})
        if elig < 1:
            res['notes'].append(f'三免三减半只对可享部分（占应纳税所得额 {elig:.0%}，按收入占比分摊）')
    if why:
        res['skipped'].append({'id': 'sanmian', 'name': it['name'], 'reason': '；'.join(why)})

    for k in range(T):
        r = type_rate(max(k, 1))
        if elig > 0 and 1 <= k <= 6:
            half_base = (r if hr == 'applicable' and west else BASE) * 0.5
            hol = 0.0 if k <= 3 else half_base
            r = (1 - elig) * r + elig * hol
        res['rates'][k] = round(r, 6)

    # ── 增值税即征即退（只有海上风电） ──
    if ptype in ('wind', 'fgc', 'gdz') and (mix.get('wind') or ptype == 'wind'):
        on = items['vat_wind_offshore']
        if o.get('offshore') and 'vat_wind_offshore' not in off:
            yrs = [k for k in range(1, T) if cal(k) <= 2027]
            w = float(mix.get('wind', 1.0))
            for k in yrs:
                res['vat_refund'][k] = 0.5 * w
            res['applied'].append({'id': 'vat_wind_offshore', 'name': on['name'], 'rate': 0.5, 'share': w, 'years': yrs,
                                   'basis': on['by_type']['wind']['basis'], 'src': _cite(on['src'])})
        else:
            res['skipped'].append({'id': 'vat_wind_onshore', 'name': items['vat_wind_onshore']['name'],
                                   'reason': items['vat_wind_onshore']['by_type']['wind']['basis']})

    # ── 默认关闭的地方项，列出来给报告 ──
    for iid in ('xj_kunnan', 'xz_local', 'minzu_local', 'west_like'):
        it2 = items[iid]
        where = it2.get('where')
        if where and prov not in where:
            continue
        if iid == 'minzu_local' and prov not in ('内蒙古', '广西', '宁夏', '新疆', '西藏'):
            continue
        if iid == 'west_like' and prov not in ('湖南', '湖北', '吉林', '江西'):
            continue
        res['skipped'].append({'id': iid, 'name': it2['name'], 'status': '待核', 'reason': it2['by_type']['*']['basis']})
    return res


def variants(province, ptype, cod_year, years, opts, tp):
    """对照情景（总控 11-18 定）：① 西部 15% 假设到期后延续；② 减半期按 12.5%（财税〔2009〕69 号第一条若不适用）。
    → [{'key','name','rates','plan'}]，只列跟当前计划有关的。"""
    o = dict(opts or {})
    ids = {a['id'] for a in tp.get('applied') or []}
    out = []
    if 'west15' in ids and not o.get('west15_extend'):
        p2 = plan(province, ptype, cod_year, years, {**o, 'west15_extend': True})
        out.append({'key': 'west15_extend', 'name': '假设西部大开发15%在2030年后延续', 'rates': p2['rates'], 'plan': p2})
    san = next((a for a in tp.get('applied') or [] if a['id'] == 'sanmian'), None)
    if san and 'west15' in ids and (o.get('half_rate') or 'applicable') == 'applicable':
        p3 = plan(province, ptype, cod_year, years, {**o, 'half_rate': 'statutory'})
        out.append({'key': 'half_statutory', 'name': '减半期按12.5%（财税〔2009〕69号第一条若不适用）', 'rates': p3['rates'], 'plan': p3})
    w = next((a for a in tp.get('applied') or [] if a['id'] == 'west15'), None)
    if w and w.get('dispute'):
        p4 = plan(province, ptype, cod_year, years, {**o, 'off': list(o.get('off') or []) + ['west15']})
        out.append({'key': 'no_west15', 'name': '不套西部大开发15%（本省未单列储能运营条目）', 'rates': p4['rates'], 'plan': p4})
    if san and san.get('dispute'):
        p5 = plan(province, ptype, cod_year, years, {**o, 'no_pv_sanmian': True})
        out.append({'key': 'no_pv_sanmian', 'name': '不套光伏三免三减半', 'rates': p5['rates'], 'plan': p5})
    return out


def summary_rows(tp):
    """报告用：每行 (优惠, 适用年份, 依据)。"""
    rows = []
    for a in tp['applied']:
        if a['id'] == 'west15':
            yrs = f"第 {a['years'][0]}～{a['years'][-1]} 运营年（{a['calendar']}）" if a['years'] else '无'
            val = '企业所得税 15%'
        elif a['id'] == 'sanmian':
            yrs = '第 1～3 运营年免征、第 4～6 运营年减半'
            val = '三免三减半' + (f"（可享部分 {a['share']:.0%}）" if a['share'] < 1 else '')
        else:
            yrs = f"第 {a['years'][0]}～{a['years'][-1]} 运营年" if a.get('years') else '无'
            val = a['name']
        rows.append((val, yrs, '；'.join(f"{s['doc_no'] or s['title']}" for s in a['src'])))
    return rows


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    for prov, t, o in [('甘肃', 'storage', {}), ('甘肃', 'fgc', {'mix': {'pv': 0.6, 'wind': 0.4}}), ('新疆', 'wind', {}),
                       ('山东', 'fgc', {'mix': {'wind': 1}}), ('重庆', 'storage', {}), ('山东', 'storage', {}), ('甘肃', 'wind', {'enabled': False})]:
        tp = plan(prov, t, 2027, 25, o)
        print(prov, t, o, [round(x, 4) for x in tp['rates'][:9]], '…', tp['rates'][-1])
        print('   applied', [(a['id'], a.get('share')) for a in tp['applied']], 'skipped', [s['id'] for s in tp['skipped']], tp['notes'])
