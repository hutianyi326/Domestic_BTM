# -*- coding: utf-8 -*-
"""儲能規則策略回測（R16，2026-11-24）：門檻／分界線／時段／日初 SoC 分檔／價差門檻／分成，含逐日上帝解對比與網格掃描。

價格一律 元/MWh；功率 MW、容量 MWh；15 分鐘一格。
數據：門戶 hub（經 gw，必帶日期範圍，>62 天自動分段，一次只發一條）或請求體直接帶 rows。
策略 kind：
  rule —— 逐格判斷：價 ≤ X 且在充電窗 → 充；價 ≥ Y（或 價 − 倉內平均成本 ≥ spread）且在放電窗 → 放。
          X/Y 可給定值，或 'q0.2' 這種＝當天預測價的分位（日前就能定的分界線，不偷看實時價）。
          tiers：按日初 SoC 選一套規則（如 <30% / 30~70% / >70%），沒命中的用主規則。
  lp   —— 逐日完全資訊 LP（同 yzs 情景 B 思路）：充電多付 threshold 元/MWh 的虛擬成本（價差門檻），日循環上限。
上帝解 oracle：逐日完全資訊 LP，無門檻、同循環上限，SoC 首尾相同；用來算達成率。
"""
from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime, timedelta

from . import hub as H

DT = 0.25

# 預設數據源：price_ds/field/filter；pred = 預測價（rule 的分位分界線用）
SOURCES = {
    'gs': {'title': '甘肃节点实时价（gs.price_15m）', 'ds': 'gs.price_15m', 'field': 'rt', 'filter': 'node',
           'nodes': ['hongshen', 'juyan', 'penghua', 'sys'], 'label': 'end',
           'pred': {'ds': 'gs.fc_archive_15m', 'field': 'rt_pred', 'filter': 'ver', 'default': 'auto', 'extra': {'kind': 'D1'},
                    'prio': ['base', '0845', '2236'],
                    'note': '甘肃统一结算点 D1 实时价预测（交付版存档；同一时刻按 base > 0845 > 2236 > 其他版本取）'}},
    'gs_da': {'title': '甘肃节点日前价（gs.price_15m da）', 'ds': 'gs.price_15m', 'field': 'da', 'filter': 'node',
              'nodes': ['hongshen', 'juyan', 'penghua', 'sys'], 'label': 'end'},
    'sc': {'title': '四川全省实时出清价（mkt.sc_price_15m）', 'ds': 'mkt.sc_price_15m', 'field': 'rt_price', 'label': 'start',
           'pred': {'ds': 'sc.fc_daily_15m', 'field': 'pred', 'note': '四川日前电价预测（同一時刻取最後一次運行）'}},
    'sd_bp': {'title': '宝平到户价（sd_bp.price_15m user_price = 实时 + 杂费）', 'ds': 'sd_bp.price_15m', 'field': 'user_price',
              'label': 'end', 'pred': {'ds': 'sd_bp.price_15m', 'field': 'da_price', 'note': '宝平日前价（不含杂费）'}},
    'ph': {'title': '鹏华节点实时价（gs.price_15m node=penghua）＋鹏华策略站预测价（gs.ph_strategy_15m）', 'ds': 'gs.price_15m',
           'field': 'rt', 'filter': 'node', 'node_default': 'penghua', 'nodes': ['penghua'], 'label': 'end',
           'pred': {'ds': 'gs.ph_strategy_15m', 'field': 'live_pred,base_pred,sim_pred', 'field_from_ver': True,
                    'vers': ['d1_pred', 'base_pred', 'live_pred', 'sim_pred', 'sh_da', 'sh_rt', 'sh_spo'],
                    'note': '鹏华策略站当时用的预测价（pred_ver 选字段，逗号分隔按序补缺，默认 live_pred,base_pred,sim_pred：'
                            'd1_pred=D-1 定的次日（覆盖不全）、base_pred=当天凌晨 baseline、live_pred=当天最后一版 live、sim_pred=复盘用预测）'}},
    'sd_bp_hist': {'title': '宝平到户价（历史拼接）＝实时价＋该月该小时杂费：实时价按 sd_bp.price_15m rt_used > lq.price_15m 统一结算点 p_rt_usp '
                            '> lq 全省实时 p_prov_rt > 本机全省实时缓存（2026-01~07）取；杂费按 月×小时（宝平网关口径）',
                   'special': True},
    'sd_bp_rt': {'title': '宝平实时结算价（sd_bp.price_15m rt_used，不含杂费）', 'ds': 'sd_bp.price_15m', 'field': 'rt_used',
                 'label': 'end', 'pred': {'ds': 'sd_bp.price_15m', 'field': 'da_price'}},
}


def _num(x):
    try:
        v = float(x)
        return None if math.isnan(v) else v
    except (TypeError, ValueError):
        return None


def _chunks(start: str, end: str, n: int = 62):
    a, b = H._d(start), H._d(end)
    while a <= b:
        c = min(b, a + timedelta(days=n - 1))
        yield str(a), str(c)
        a = c + timedelta(days=1)


def _slot_key(ts: str, label: str) -> datetime:
    """→ 區間開始時刻（naive 北京時間）"""
    t = datetime.fromisoformat(str(ts)[:19])
    return t - timedelta(minutes=15) if label == 'end' else t


def _fetch_series(ds, field, start, end, label, filt=None, fval=None, extra=None, sources=None, prio=None):
    out, rank = {}, {}
    auto = fval == 'auto'
    if auto:
        fval = None
    for a, b in _chunks(start, end):
        rows, src = H.fetch(ds, a, b, '15m')
        if sources is not None:
            sources.append(src | {'field': field, 'filter': {filt: fval, **(extra or {})} if filt else extra})
        for r in rows:
            if filt and fval is not None and str(r.get(filt)) != str(fval):
                continue
            if extra and any(str(r.get(k)) != str(v) for k, v in extra.items()):
                continue
            v = _num(r.get(field))
            if v is None:
                continue
            k = _slot_key(r['ts'], label)
            if auto and prio is not None:                # 多版本：按優先序取
                g = str(r.get(filt))
                rk = prio.index(g) if g in prio else len(prio)
                if k in rank and rank[k] <= rk:
                    continue
                rank[k] = rk
            out[k] = v                                   # 同一時刻多行（多次運行）→ 取最後一行
    return out


def load_prices(source: str | None, start: str, end: str, node: str | None = None, pred: bool = True,
                pred_ver: str | None = None, rows: list | None = None) -> tuple[dict, dict, list, list]:
    """→ ({slot_start: price}, {slot_start: pred}, sources, notes)"""
    sources, notes = [], []
    if rows:
        price, prd = {}, {}
        for r in rows:
            t = datetime.fromisoformat(str(r['ts'])[:19])
            if str(r.get('label', 'start')) == 'end':
                t -= timedelta(minutes=15)
            if _num(r.get('price')) is not None:
                price[t] = float(r['price'])
            if _num(r.get('pred')) is not None:
                prd[t] = float(r['pred'])
        sources.append({'via': '請求體 rows', 'rows': len(rows)})
        return price, prd, sources, notes
    if source not in SOURCES:
        raise H.HubError(f'source 只能是 {list(SOURCES)}，或直接帶 rows')
    if source == 'sd_bp_hist':
        return _load_sd_bp_hist(start, end, sources, notes)
    S = SOURCES[source]
    node = node or S.get('node_default')
    if S.get('filter') and not node:
        raise H.HubError(f'{source} 要指定 node：{S.get("nodes")}')
    price = _fetch_series(S['ds'], S['field'], start, end, S['label'], S.get('filter'), node, None, sources)
    prd = {}
    if pred and S.get('pred'):
        P = S['pred']
        if P.get('field_from_ver'):                      # 預測價是同一數據集的不同欄位；可給 'a,b,c' 按序補缺
            ver = pred_ver or P['field']
            vs = [v.strip() for v in ver.split(',') if v.strip()]
            bad = [v for v in vs if v not in P['vers']]
            if bad or not vs:
                raise H.HubError(f'{source} 的 pred_ver 只能是 {P["vers"]}（可逗號分隔按序補缺）')
            got = _fetch_fields(P['ds'], vs, start, end, P.get('label', 'end'), sources)
            prd = {}
            for v in reversed(vs):
                prd.update(got[v])
        else:
            ver = pred_ver or P.get('default')
            prd = _fetch_series(P['ds'], P['field'], start, end, P.get('label', 'end'),
                                P.get('filter'), ver, P.get('extra'), sources, P.get('prio'))
        if P.get('note'):
            notes.append('預測價：' + P['note'] + (f'（版本 {ver}）' if ver else ''))
    return price, prd, sources, notes


def _load_sd_bp_hist(start, end, sources, notes):
    """寶平歷史到戶價：hub 寶平價（10-10 起）優先；更早用統一結算點實時價（＝寶平 rt_used 口徑，重疊段逐格一致），
    沒有再用全省實時價（與統一結算點平均差約 5 元/MWh），再沒有用本機全省實時緩存；加 月×小時 雜費。"""
    import json
    from pathlib import Path
    D = Path(__file__).resolve().parent / 'data'
    fee_tab = json.loads((D / 'sd_bp_fee_hourly.json').read_text(encoding='utf-8'))
    fee = fee_tab['fee']
    cache = json.loads((D / 'sd_prov_rt_2026.json').read_text(encoding='utf-8'))['rt']
    bp = _fetch_fields('sd_bp.price_15m', ['user_price', 'rt_used', 'da_price'], start, end, 'end', sources) \
        if H._d(end) >= H._d('2026-10-10') else {'user_price': {}, 'rt_used': {}, 'da_price': {}}
    lq = _fetch_fields('lq.price_15m', ['p_rt_usp', 'p_prov_rt', 'p_prov_da'], start, end, 'end', sources) \
        if H._d(start) <= H._d('2026-10-14') else {'p_rt_usp': {}, 'p_prov_rt': {}, 'p_prov_da': {}}
    price, prd, cnt, nofee = {}, {}, defaultdict(int), set()
    a, b = H._d(start), H._d(end)
    t = datetime(a.year, a.month, a.day)
    while t.date() <= b:
        if t in bp['user_price']:
            price[t] = bp['user_price'][t]; cnt['宝平到户价 sd_bp.price_15m'] += 1
        else:
            rt, src = None, None
            for name, d in (('统一结算点 lq p_rt_usp', lq['p_rt_usp']), ('全省实时 lq p_prov_rt', lq['p_prov_rt'])):
                if t in d:
                    rt, src = d[t], name
                    break
            if rt is None:
                v = cache.get(t.strftime('%Y-%m-%dT%H:%M'))
                if v is not None:
                    rt, src = v, '全省实时 本机缓存(samples_sd.parquet)'
            f = fee.get(f'{t.month}-{t.hour}')
            if rt is not None and f is None:
                nofee.add(t.month)
            elif rt is not None:
                price[t] = rt + f; cnt[src] += 1
        dp = bp['da_price'].get(t, lq['p_prov_da'].get(t))
        if dp is not None:
            prd[t] = dp
        t += timedelta(minutes=15)
    sources.append({'via': '寶平歷史拼接', 'slots_by_basis': dict(cnt), 'fee_months': fee_tab.get('source')})
    notes.append('寶平到戶價＝實時價＋該月該小時雜費（現貨聯動套餐，含 −4）；各口徑格數見 sources 的 slots_by_basis')
    if cnt.get('全省实时 lq p_prov_rt') or cnt.get('全省实时 本机缓存(samples_sd.parquet)'):
        notes.append('部分時段沒有統一結算點價，用全省實時價代替（兩者平均差約 5 元/MWh，寶平實際按統一結算點結算）')
    if nofee:
        raise H.HubError(f'{sorted(nofee)} 月的寶平雜費還沒緩存（sd_bp.fees_hourly 無日期欄，白天不能整表讀，19:00 後補）')
    return price, prd, sources, notes


# ───────────────────────── 模擬 ─────────────────────────
def _in_windows(t: datetime, wins):
    if not wins:
        return True
    m = t.hour * 60 + t.minute
    for w in wins:
        a, b = w.split('-')
        ma = int(a[:2]) * 60 + int(a[3:5])
        mb = int(b[:2]) * 60 + int(b[3:5]) if b not in ('24:00',) else 1440
        if (ma <= m < mb) if ma < mb else (m >= ma or m < mb):
            return True
    return False


def _level(spec, day_pred: list, day_price: list):
    """分界線：數字 / 'qA'（當天預測價分位） / None"""
    if spec is None:
        return None
    if isinstance(spec, (int, float)):
        return float(spec)
    s = str(spec).strip().lower()
    if s.startswith('q'):
        base = day_pred
        if not base:
            raise H.HubError(f'分界線 {spec} 要用預測價分位，但這段沒有預測價；改給定值或帶 rows.pred')
        a = float(s[1:])
        v = sorted(base)
        k = min(len(v) - 1, max(0, int(round(a * (len(v) - 1)))))
        return v[k]
    return float(s)


def _lp_day(prices, P, E, eta_c, eta_d, dod, max_cycles, threshold=0.0, soc0=None, soc_end_ge_start=True,
            p_chg=None, p_dis=None, soc_lb=None):
    """一天完全資訊 LP → (chg[], dis[]) MW。threshold：充電虛擬成本 元/MWh。
    p_chg/p_dis：充/放功率上限（如並網限額）；soc_lb：逐格 SoC 下限 MWh（預留電量），None＝無。"""
    import pulp
    n = len(prices)
    smin, smax = (1 - dod) / 2 * E, (1 + dod) / 2 * E
    m = pulp.LpProblem('d', pulp.LpMaximize)
    c = [pulp.LpVariable(f'c{i}', 0, min(P, p_chg) if p_chg else P) for i in range(n)]
    d = [pulp.LpVariable(f'd{i}', 0, min(P, p_dis) if p_dis else P) for i in range(n)]
    s0 = soc0 if soc0 is not None else (smin + smax) / 2
    soc, prev = [], s0
    for i in range(n):
        lb = smin if not soc_lb or soc_lb[i] is None else min(smax, max(smin, soc_lb[i]))
        x = pulp.LpVariable(f's{i}', lb, smax)
        m += x == prev + c[i] * eta_c * DT - d[i] / eta_d * DT
        soc.append(x)
        prev = x
    if soc_end_ge_start:
        m += soc[-1] >= s0
    if max_cycles:
        m += pulp.lpSum(d) * DT <= max_cycles * E * dod * eta_d
    m += pulp.lpSum((prices[i] * (d[i] - c[i]) - threshold * c[i]) * DT for i in range(n))
    m.solve(pulp.HiGHS(msg=0))
    if pulp.LpStatus[m.status] != 'Optimal':
        return None, None
    return [v.value() or 0.0 for v in c], [v.value() or 0.0 for v in d]


def _reserve_lb(slots, reserve, smin, usable):
    """預留電量：窗內每格 SoC ≥ smin + frac×可用容量（窗可跨午夜，如 17:00-07:00）。"""
    if not reserve or not reserve.get('soc_frac'):
        return None
    w = reserve.get('window') or '17:00-07:00'
    lb = smin + float(reserve['soc_frac']) * usable
    return [lb if _in_windows(t + timedelta(minutes=15), [w]) or _in_windows(t, [w]) else None for t, _ in slots]


def _share_for(unit, share, tiers):
    """分成檔位：tiers=[{unit_ge: 0.55, ours: 0.86}, ...]（度電收益 元/kWh 從高到低），沒命中用 share。"""
    if not tiers or unit is None:
        return share, None
    for k, t in enumerate(sorted(tiers, key=lambda t: -float(t.get('unit_ge', 0)))):
        if unit >= float(t.get('unit_ge', 0)):
            return float(t['ours']), t.get('name') or f'度電收益≥{float(t.get("unit_ge", 0)):g}'
    return share, '未命中檔位（用 share）'


def _split_by_month(daily, share, tiers):
    """按自然月結算分成：月度電收益＝月收益÷月放電 kWh → 檔位 → 我方/業主。"""
    out = []
    for mo in sorted({r['date'][:7] for r in daily}):
        rs = [r for r in daily if r['date'][:7] == mo]
        rev = sum(r['revenue'] for r in rs)
        dis = sum(r['dis_mwh'] for r in rs)
        unit = rev / (dis * 1000) if dis > 1e-9 else None
        sh, tier = _share_for(unit, share, tiers)
        out.append({'month': mo, 'days': len(rs), 'revenue': round(rev, 2), 'dis_mwh': round(dis, 3),
                    'rev_per_kwh_dis': None if unit is None else round(unit, 4), 'tier': tier, 'ours_share': sh,
                    'ours': round(rev * sh, 2), 'owner': round(rev * (1 - sh), 2)})
    return out


def simulate(price: dict, prd: dict, start: str, end: str, st: dict, strat: dict, share: float = 1.0,
             fee_per_mwh_chg: float = 0.0, oracle: bool = True, threshold_by_date: dict | None = None,
             share_tiers: list | None = None) -> dict:
    P, E = float(st['p_mw']), float(st['e_mwh'])
    p_chg_cap, p_dis_cap = st.get('p_chg_max'), st.get('p_dis_max')
    eta_c, eta_d, dod = float(st.get('eta_c', 0.92)), float(st.get('eta_d', 0.92)), float(st.get('dod', 0.95))
    smin, smax = (1 - dod) / 2 * E, (1 + dod) / 2 * E
    usable = smax - smin
    maxcyc = st.get('max_cycles_per_day', 1.0)
    soc = smin + usable * float(st.get('soc0', 0.5))
    cost_e = cost_y = 0.0                      # 倉內電量 MWh(放電側) 與其成本 元，算平均成本
    days = defaultdict(list)
    for t, p in sorted(price.items()):
        if H._d(start) <= t.date() <= H._d(end):
            days[t.date()].append((t, p))
    daily, gaps = [], []
    prev_prices = None
    for dd in sorted(days):
        slots = days[dd]
        if len(slots) < 90:
            gaps.append(f'{dd} 只有 {len(slots)} 格，跳過')
            continue
        dprices = [p for _, p in slots]
        dpred = [prd[t] for t, _ in slots if t in prd]
        soc_frac0 = (soc - smin) / usable if usable > 0 else 0
        rule = dict(strat)
        tier_name = '主規則'
        for k, tr in enumerate(strat.get('tiers') or []):
            lo, hi = float(tr.get('soc_ge', 0)), float(tr.get('soc_lt', 1.0001))
            if lo <= soc_frac0 < hi:
                rule.update({kk: vv for kk, vv in tr.items() if kk not in ('soc_ge', 'soc_lt', 'name') and vv is not None})
                tier_name = tr.get('name') or f'檔{k + 1} [{lo:.0%},{hi:.0%})'
                break
        chg = [0.0] * len(slots)
        dis = [0.0] * len(slots)
        X = Y = None
        if strat.get('kind', 'rule') == 'lp':
            thr = float((threshold_by_date or {}).get(str(dd), rule.get('threshold', 0.0)))
            lb = _reserve_lb(slots, strat.get('reserve'), smin, usable)
            if lb and lb[0] is not None and soc < lb[0]:      # 起點低於預留線：先放寬到起點（當天充上去）
                lb = [None if (v is not None and v > soc and k < 4) else v for k, v in enumerate(lb)]
            chg, dis = _lp_day(dprices, P, E, eta_c, eta_d, dod, maxcyc, thr, soc0=soc,
                               p_chg=p_chg_cap, p_dis=p_dis_cap, soc_lb=lb)
            if chg is None:
                gaps.append(f'{dd} 預留電量約束下不可行（起點 SoC 太低），改無預留')
                chg, dis = _lp_day(dprices, P, E, eta_c, eta_d, dod, maxcyc, thr, soc0=soc, p_chg=p_chg_cap, p_dis=p_dis_cap)
            for i in range(len(slots)):
                soc = soc + chg[i] * eta_c * DT - dis[i] / eta_d * DT
        else:
            basis = '預測價'
            if len(dpred) < 48 and any(isinstance(rule.get(k), str) and str(rule.get(k)).lower().startswith('q') for k in ('x', 'y')):
                dpred = prev_prices or []
                basis = '前一天實際價（當天沒有預測）' if dpred else '無'
                if not dpred:
                    gaps.append(f'{dd} 沒有預測價也沒有前一天價格，分位分界線無法定，當天不動作')
            X = _level(rule.get('x'), dpred, dprices) if dpred or not str(rule.get('x', '')).lower().startswith('q') else None
            Y = _level(rule.get('y'), dpred, dprices) if dpred or not str(rule.get('y', '')).lower().startswith('q') else None
            spread = rule.get('spread')
            dis_day = 0.0
            cap_dis = maxcyc * E * dod * eta_d if maxcyc else float('inf')
            for i, (t, p) in enumerate(slots):
                avg_cost = cost_y / cost_e if cost_e > 1e-9 else None
                want_d = (Y is not None and p >= Y) or (spread is not None and avg_cost is not None and p - avg_cost >= float(spread))
                want_c = X is not None and p <= X
                if want_d and _in_windows(t, rule.get('discharge_windows')) and soc > smin + 1e-9 and dis_day < cap_dis - 1e-9:
                    e_out = min(min(P, p_dis_cap or P) * DT, (soc - smin) * eta_d, cap_dis - dis_day)   # 上網 MWh
                    dis[i] = e_out / DT
                    soc -= e_out / eta_d
                    dis_day += e_out
                    if cost_e > 1e-9:
                        take = min(cost_e, e_out)
                        cost_y -= cost_y / cost_e * take
                        cost_e -= take
                elif want_c and _in_windows(t, rule.get('charge_windows')) and soc < smax - 1e-9:
                    e_in = min(min(P, p_chg_cap or P) * DT, (smax - soc) / eta_c)  # 網側 MWh
                    chg[i] = e_in / DT
                    soc += e_in * eta_c
                    cost_e += e_in * eta_c * eta_d                                 # 折到可放電量
                    cost_y += e_in * (p + fee_per_mwh_chg)
        rev = sum(p * (d - c) * DT for (_, p), c, d in zip(slots, chg, dis)) - fee_per_mwh_chg * sum(chg) * DT
        ch_e, dis_e = sum(chg) * DT, sum(dis) * DT
        row = {'date': str(dd), 'tier': tier_name, 'soc_start_pct': round(soc_frac0 * 100, 1),
               'X': None if X is None else round(X, 2), 'Y': None if Y is None else round(Y, 2),
               'revenue': round(rev, 2), 'chg_mwh': round(ch_e, 3), 'dis_mwh': round(dis_e, 3),
               'cycles': round(dis_e / (E * dod * eta_d), 3) if E else None,
               'avg_chg_price': round(sum(p * c for (_, p), c in zip(slots, chg)) / sum(chg), 2) if sum(chg) > 1e-9 else None,
               'avg_dis_price': round(sum(p * d for (_, p), d in zip(slots, dis)) / sum(dis), 2) if sum(dis) > 1e-9 else None,
               'rev_per_kwh_dis': round(rev / (dis_e * 1000), 4) if dis_e > 1e-9 else None,
               'soc_end_pct': round((soc - smin) / usable * 100, 1) if usable else None,
               'price_mean': round(sum(dprices) / len(dprices), 2), 'pred_slots': len(dpred),
               'xy_basis': basis if strat.get('kind', 'rule') != 'lp' else None}
        if oracle:
            oc, od = _lp_day(dprices, P, E, eta_c, eta_d, dod, maxcyc, 0.0, p_chg=p_chg_cap, p_dis=p_dis_cap)
            orv = sum(p * (d - c) * DT for p, c, d in zip(dprices, oc, od))
            row['oracle'] = round(orv, 2)
            row['achieve_pct'] = round(rev / orv * 100, 1) if orv > 1e-6 else None
        daily.append(row)
        prev_prices = dprices
    n = len(daily)
    tot = sum(r['revenue'] for r in daily)
    dis_t = sum(r['dis_mwh'] for r in daily)
    totals = {'days': n, 'revenue': round(tot, 2), 'revenue_wan': round(tot / 1e4, 4),
              'ours': round(tot * share, 2), 'owner': round(tot * (1 - share), 2), 'share': share,
              'chg_mwh': round(sum(r['chg_mwh'] for r in daily), 3), 'dis_mwh': round(dis_t, 3),
              'cycles': round(sum(r['cycles'] or 0 for r in daily), 2),
              'per_mw_day': round(tot / P / n, 2) if n and P else None,
              'rev_per_kwh_dis': round(tot / (dis_t * 1000), 4) if dis_t > 1e-9 else None,
              'annualized_wan': round(tot / n * 365 / 1e4, 2) if n else None}
    if oracle and n:
        o = sum(r.get('oracle') or 0 for r in daily)
        totals.update(oracle=round(o, 2), achieve_pct=round(tot / o * 100, 1) if o > 1e-6 else None)
    monthly = _split_by_month(daily, share, share_tiers) if daily else []
    if share_tiers:
        totals.update(ours=round(sum(m['ours'] for m in monthly), 2), owner=round(sum(m['owner'] for m in monthly), 2),
                      share='按月度電收益分檔（見 monthly）')
    return {'daily': daily, 'totals': totals, 'monthly': monthly, 'gaps': gaps}


def pick_days(price, prd, start, end, st, strat, low_threshold, n_days=None, target_unit_lt=None,
              share=1.0, share_tiers=None, fee=0.0, candidates=None):
    """挑幾天把門檻降到 low_threshold（lp），使月度電收益壓到 target 以下（或挑 n 天），看總收益與我方/業主變化。
    貪心：每天 降門檻後 Δ放電×target − Δ收益 越大、越能壓低度電收益且少損總收益，越先挑。"""
    base_thr = float(strat.get('threshold', 0.0))
    b = simulate(price, prd, start, end, st, strat, share, fee, oracle=False, share_tiers=share_tiers)
    lo = simulate(price, prd, start, end, st, {**strat, 'threshold': low_threshold}, share, fee, oracle=False,
                  share_tiers=share_tiers)
    lo_by = {r['date']: r for r in lo['daily']}
    tgt = float(target_unit_lt) if target_unit_lt is not None else None
    cand = []
    for r in b['daily']:
        q = lo_by.get(r['date'])
        if not q or (candidates and r['date'] not in candidates):
            continue
        dr, dd = q['revenue'] - r['revenue'], q['dis_mwh'] - r['dis_mwh']
        score = dd * 1000 * (tgt if tgt is not None else (b['totals'].get('rev_per_kwh_dis') or 0)) - dr
        cand.append({'date': r['date'], 'd_revenue': round(dr, 2), 'd_dis_mwh': round(dd, 3), 'score': round(score, 2)})
    cand.sort(key=lambda c: -c['score'])
    R, D = b['totals']['revenue'], b['totals']['dis_mwh']
    picked = []
    for c in cand:
        if n_days is not None and len(picked) >= int(n_days):
            break
        if n_days is None and tgt is not None and D > 1e-9 and R / (D * 1000) < tgt:
            break
        if c['score'] <= 0 and n_days is None:
            break
        picked.append(c)
        R += c['d_revenue']; D += c['d_dis_mwh']
    tbd = {c['date']: low_threshold for c in picked}
    after = simulate(price, prd, start, end, st, strat, share, fee, oracle=False, threshold_by_date=tbd,
                     share_tiers=share_tiers)
    bt, at = b['totals'], after['totals']
    reached = None
    if tgt is not None:
        reached = all((m['rev_per_kwh_dis'] or 0) < tgt for m in after['monthly'])
    return {'base_threshold': base_thr, 'low_threshold': low_threshold, 'target_unit_lt': tgt, 'n_days': n_days,
            'picked': sorted(c['date'] for c in picked), 'picked_detail': picked, 'candidates': cand,
            'target_reached': reached,
            'base': {'totals': bt, 'monthly': b['monthly']}, 'after': {'totals': at, 'monthly': after['monthly'],
                                                                       'daily': after['daily']},
            'delta': {k: round((at.get(k) or 0) - (bt.get(k) or 0), 2)
                      for k in ('revenue', 'ours', 'owner', 'dis_mwh') if isinstance(bt.get(k), (int, float))}}


def scan(price, prd, start, end, st, strat, xs=None, ys=None, thresholds=None, share=1.0, fee=0.0, share_tiers=None):
    """rule：X×Y 網格；lp：門檻列表。不算上帝解（掃描只比總收益）。"""
    out = []
    if strat.get('kind', 'rule') == 'lp':
        for th in thresholds or []:
            r = simulate(price, prd, start, end, st, {**strat, 'threshold': th}, share, fee, oracle=False,
                         share_tiers=share_tiers)['totals']
            out.append({'threshold': th, **r})
    else:
        for x in xs or [strat.get('x')]:
            for y in ys or [strat.get('y')]:
                try:
                    if isinstance(x, (int, float)) and isinstance(y, (int, float)) and y <= x:
                        continue
                except TypeError:
                    pass
                r = simulate(price, prd, start, end, st, {**strat, 'x': x, 'y': y}, share, fee, oracle=False,
                             share_tiers=share_tiers)['totals']
                out.append({'x': x, 'y': y, **r})
    out.sort(key=lambda r: -(r.get('revenue') or 0))
    return out


# ───────────────────────── 純放電（光伏配儲：充電來自場內光伏，只排放電） ─────────────────────────
PH_DS = 'gs.ph_strategy_15m'
PH_PLANS = {'d1_dis_mw': 'D-1 定的次日计划', 'base_dis_mw': '当天 baseline', 'com_dis_mw': 'committed（用户批准）',
            'sim_dis_mw': '复盘执行（sim_daily 08-13 版）', 'orc_dis_mw': '复盘上帝曲线'}
ENERGY_BASIS = {'full': '每天按满充：可用容量（SoC 上下限之差）× 放電效率',
                'met_chg': '每天按計量充電量（gs.ph_strategy_15m met_chg_mwh，06-30~07-26）× 往返效率',
                'met_dis': '每天按計量放電量（met_dis_mwh，06-30~07-26）',
                'sim_dis': '每天按複盤執行放電量（sim_dis_mw）',
                'orc_dis': '每天按複盤上帝放電量（orc_dis_mw）',
                'by_date': '請求體 energy_by_date 逐日給（MWh，上網側）'}


def _fetch_fields(ds, fields, start, end, label='end', sources=None):
    """一次取數，抽多個欄位 → {field: {slot_start: v}}"""
    out = {f: {} for f in fields}
    for a, b in _chunks(start, end):
        rows, src = H.fetch(ds, a, b, '15m')
        if sources is not None:
            sources.append(src | {'fields': list(fields)})
        for r in rows:
            k = _slot_key(r['ts'], label)
            for f in fields:
                v = _num(r.get(f))
                if v is not None:
                    out[f][k] = v
    return out


def _blocks(ts_list, mw, eps=1e-3):
    """連續放電塊 → [{'from','to','slots','mw_avg'}]（時刻為區間起點～終點）"""
    out, cur = [], None
    for t, v in zip(ts_list, mw):
        if v > eps:
            if cur and t == cur['_end']:
                cur['_end'] = t + timedelta(minutes=15); cur['v'].append(v)
            else:
                cur = {'_start': t, '_end': t + timedelta(minutes=15), 'v': [v]}
                out.append(cur)
    return [{'from': b['_start'].strftime('%H:%M'), 'to': b['_end'].strftime('%H:%M'), 'slots': len(b['v']),
             'mw_avg': round(sum(b['v']) / len(b['v']), 2), 'mwh': round(sum(b['v']) * DT, 3)} for b in out]


def _dis_day(prices, cap, e_day, allowed, min_block=1, p_floor=0.0):
    """純放電排程：max Σ價×放×DT，s.t. 放 ≤ cap、Σ放×DT ≤ e_day（上網側 MWh）、時段窗、
    每段連續 ≥ min_block 格、放電時功率 ≥ p_floor。有塊長/功率下限時是 MILP。"""
    import pulp
    n = len(prices)
    m = pulp.LpProblem('dis', pulp.LpMaximize)
    d = [pulp.LpVariable(f'd{i}', 0, cap if allowed[i] else 0) for i in range(n)]
    milp = (min_block and min_block > 1) or (p_floor and p_floor > 0)
    if milp:
        on = [pulp.LpVariable(f'o{i}', cat='Binary') for i in range(n)]
        # 11-26 修：沒給 p_floor 時「開」的格可以放 0 MW，塊長約束形同虛設（U27 出現 1 格的塊）。
        #   有塊長要求就一律要求開的格真的在放：下限＝p_floor，沒給用額定的 1%（至少 0.01MW）。
        lo = min(p_floor, cap) if p_floor else (max(0.01 * cap, 0.01) if min_block and min_block > 1 else 0.0)
        for i in range(n):
            m += d[i] <= cap * on[i]
            if lo:
                m += d[i] >= lo * on[i]
            if not allowed[i]:
                m += on[i] == 0
        if min_block and min_block > 1:
            k = int(min_block)
            sv = [pulp.LpVariable(f's{i}', cat='Binary') for i in range(n)]
            for i in range(n):
                m += sv[i] >= on[i] - (on[i - 1] if i else 0)
                if i + k > n:
                    m += sv[i] == 0
                else:
                    for j in range(i, i + k):
                        m += on[j] >= sv[i]
    m += pulp.lpSum(d) * DT <= max(0.0, e_day)
    m += pulp.lpSum(prices[i] * d[i] * DT for i in range(n)) - 1e-6 * pulp.lpSum(d)
    m.solve(pulp.HiGHS(msg=0, mip_rel_gap=1e-4) if milp else pulp.HiGHS(msg=0))
    if pulp.LpStatus[m.status] != 'Optimal':
        return [0.0] * n
    return [max(0.0, v.value() or 0.0) for v in d]


def simulate_discharge(price, prd, start, end, st, strat, share=1.0, share_tiers=None,
                       ph=None, energy_by_date=None, detail_date=None):
    """純放電回測。計劃價：strat.plan_price='pred'（預測，沒有則跳過當天）或 'actual'（＝完全資訊）。
    評價一律用實際價；上帝解＝同約束、實際價；power_only＝只保功率上限與能量（去掉塊長/功率下限/時段窗）。"""
    P, E = float(st['p_mw']), float(st['e_mwh'])
    eta_c, eta_d, dod = float(st.get('eta_c', 0.92)), float(st.get('eta_d', 0.92)), float(st.get('dod', 0.95))
    cap = min(P, float(st.get('p_dis_max') or P))
    usable = dod * E
    basis = strat.get('energy_basis') or 'full'
    if basis not in ENERGY_BASIS:
        raise H.HubError(f'energy_basis 只能是 {list(ENERGY_BASIS)}')
    k, floor = int(strat.get('min_block_slots') or 1), float(strat.get('p_floor_mw') or 0.0)
    wins = strat.get('discharge_windows') or ['16:00-24:00']   # 光伏白天充、傍晚起放；可覆蓋
    plan_mode = strat.get('plan_price') or 'pred'
    ph = ph or {}
    days = defaultdict(list)
    for t, p in sorted(price.items()):
        if H._d(start) <= t.date() <= H._d(end):
            days[t.date()].append((t, p))

    def _e_day(dd, ts):
        if basis == 'full':
            return usable * eta_d
        if basis == 'by_date':
            return (energy_by_date or {}).get(str(dd))
        f = {'met_chg': 'met_chg_mwh', 'met_dis': 'met_dis_mwh', 'sim_dis': 'sim_dis_mw', 'orc_dis': 'orc_dis_mw'}[basis]
        vals = [ph.get(f, {}).get(t) for t in ts]
        vals = [v for v in vals if v is not None]
        if not vals:
            return None
        if basis == 'met_chg':
            return min(usable, sum(vals) * eta_c) * eta_d
        return sum(vals) if basis == 'met_dis' else sum(vals) * DT

    daily, gaps, detail = [], [], None
    for dd in sorted(days):
        slots = days[dd]
        if len(slots) < 90:
            gaps.append(f'{dd} 實際價只有 {len(slots)} 格，跳過'); continue
        ts = [t for t, _ in slots]
        act = [p for _, p in slots]
        e_day = _e_day(dd, ts)
        if e_day is None:
            gaps.append(f'{dd} 沒有 {basis} 能量數據，跳過'); continue
        if plan_mode == 'pred':
            plan = [prd.get(t) for t in ts]
            if sum(v is not None for v in plan) < 90:
                gaps.append(f'{dd} 預測價不足 90 格，跳過'); continue
            plan = [v if v is not None else a for v, a in zip(plan, act)]
        else:
            plan = act
        allowed = [_in_windows(t, wins) for t in ts]
        dis = _dis_day(plan, cap, e_day, allowed, k, floor)
        orc = _dis_day(act, cap, e_day, allowed, k, floor)
        po = _dis_day(act, cap, e_day, allowed, 1, 0.0)
        rev = sum(a * d * DT for a, d in zip(act, dis))
        o_rev = sum(a * d * DT for a, d in zip(act, orc))
        p_rev = sum(a * d * DT for a, d in zip(act, po))
        mwh = sum(dis) * DT
        row = {'date': str(dd), 'energy_mwh': round(e_day, 3), 'dis_mwh': round(mwh, 3), 'revenue': round(rev, 2),
               'avg_price': round(rev / mwh, 2) if mwh > 1e-9 else None,
               'blocks': '；'.join(f"{b['from']}-{b['to']}（{b['slots']}格 {b['mw_avg']}MW）" for b in _blocks(ts, dis)),
               'oracle': round(o_rev, 2), 'achieve_pct': round(rev / o_rev * 100, 1) if o_rev > 1e-6 else None,
               'oracle_power_only': round(p_rev, 2),
               'oracle_power_only_mwh': round(sum(po) * DT, 3)}
        for f, lab in PH_PLANS.items():
            v = [ph.get(f, {}).get(t) for t in ts]
            if any(x is not None for x in v):
                v = [x or 0.0 for x in v]
                row[f'{f}_mwh'] = round(sum(v) * DT, 3)
                row[f'{f}_rev'] = round(sum(a * x * DT for a, x in zip(act, v)), 2)
        if ph.get('met_dis_mwh'):
            v = [ph['met_dis_mwh'].get(t) for t in ts]
            if any(x is not None for x in v):
                row['met_dis_mwh'] = round(sum(x or 0 for x in v), 3)
                row['met_dis_rev'] = round(sum(a * (x or 0) for a, x in zip(act, v)), 2)
        daily.append(row)
        if detail_date and str(dd) == str(detail_date):
            e0 = e_day / eta_d
            soc_hi = (1 + dod) / 2 if basis == 'full' else min(1.0, (1 - dod) / 2 + e0 / E)
            soc, prof = soc_hi * E, []
            for i, t in enumerate(ts):
                soc -= dis[i] * DT / eta_d
                prof.append({'from': t.strftime('%H:%M'), 'plan_price': round(plan[i], 2), 'act_price': round(act[i], 2),
                             'dis_mw': round(dis[i], 3), 'soc_end_pct': round(soc / E * 100, 1),
                             'oracle_mw': round(orc[i], 3),
                             **{f: round(ph.get(f, {}).get(t) or 0.0, 3) for f in PH_PLANS if ph.get(f)}})
            detail = {'date': str(dd), 'soc_start_pct': round(soc_hi * 100, 1), 'soc_end_pct': prof[-1]['soc_end_pct'],
                      'blocks': _blocks(ts, dis), 'oracle_blocks': _blocks(ts, orc),
                      'old_plan_blocks': {lab: _blocks(ts, [ph.get(f, {}).get(t) or 0.0 for t in ts])
                                          for f, lab in PH_PLANS.items() if ph.get(f)},
                      'slots': prof}
    n = len(daily)
    S = lambda key: round(sum(r.get(key) or 0 for r in daily), 3)
    tot, mwh, o = S('revenue'), S('dis_mwh'), S('oracle')
    totals = {'days': n, 'dis_mwh': mwh, 'revenue': round(tot, 2), 'avg_price': round(tot / mwh, 2) if mwh else None,
              'oracle': round(o, 2), 'oracle_mwh': None, 'achieve_pct': round(tot / o * 100, 1) if o else None,
              'oracle_power_only': S('oracle_power_only'), 'oracle_power_only_mwh': S('oracle_power_only_mwh'),
              'ours': round(tot * share, 2), 'owner': round(tot * (1 - share), 2), 'share': share,
              'per_mw_day': round(tot / P / n, 2) if n else None}
    totals['oracle_power_only_avg_price'] = (round(totals['oracle_power_only'] / totals['oracle_power_only_mwh'], 2)
                                             if totals['oracle_power_only_mwh'] else None)
    for f, lab in list(PH_PLANS.items()) + [('met_dis', '计量实际放电')]:
        key = f + ('_mwh' if f != 'met_dis' else '_mwh')
        if any(key in r for r in daily):
            rk = f + '_rev'
            dm = [r for r in daily if key in r]
            totals[f'compare_{f}'] = {'label': lab, 'days': len(dm), 'mwh': round(sum(r[key] for r in dm), 3),
                                      'revenue': round(sum(r[rk] for r in dm), 2)}
    monthly = _split_by_month([{**r, 'dis_mwh': r['dis_mwh']} for r in daily], share, share_tiers) if daily else []
    return {'daily': daily, 'totals': totals, 'monthly': monthly, 'gaps': gaps, 'detail': detail,
            'energy_basis': ENERGY_BASIS[basis], 'discharge_windows': wins}
