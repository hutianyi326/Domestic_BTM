# -*- coding: utf-8 -*-
"""考核定容 · MPC 闭环版 (乳山 MPC 新规版 gapadjn 口径, 高唐三自 2026-11-06 交付所用算法) —— JSON 驱动入口

用法:  python mpc_sizing.py <config.json> <out_dir>
       python mpc_sizing.py --selftest          # 只校验输入读取, 不跑 MPC

和 /kaohe/sizing (kaohe_lp 完全信息 LP) 的区别:
  · 储能每 15 分钟滚动 MILP 决策 (mpc_compress.backtest, 闭环), 计划曲线考核 + 预测偏差考核 (第三十四条) 都进目标;
  · 新规开关 rule=new: 非限电段全部免考 (2026-10 起「非限电时段系数取0」); old = 2026 年 1~9 月实际规则;
  · 预测偏差考核可按全省台账逐月校准 (ledger_fc_mwh), 无预测月份按有预测月份的减免率外推;
  · 经评按 finance_py 的 15y-NO (高唐交付口径) 等模式。
算法代码 (mpc_compress / plan_compress / kaohe_rules / fc_kaohe) 与乳山 compress_mpc_wanghai/model、高唐 ~/gaotang_mpc_1124/mpc 逐字相同;
本文件只把高唐的 run_sizing.py + run_wanghai.py + summarize2.py 参数化, 默认值 = 高唐 gapadjn 交付口径。

输入 (config['data_path']):
  A. yzs 标准数据 (日期/时/风光实发功率(kW)/弃电量(kW)/售电价(元/kWh), 可带 发电计划曲线(kW)/节点电价(元/kWh)/
     超短期预测功率(kW)/短期预测功率(kW)/免考标记/风光理论功率(kW)) —— green /standardize 加 kaohe_cols=auto 即可产出;
  B. 引擎原生 15 分钟表 (MW, 段末时标): t, plan, act, price(元/MWh) 必有; avail_model/avail_mw/curt_mw/curtailed/exempt/
     us_fc_mw/st_fc_mw 可选 —— 高唐 input_15min_gapadj 就是这种。
进度: [PROGRESS] {json} 行 (worker 解析); 先报 slow_mode 把超时放宽到 2 小时。
"""
from __future__ import annotations

import json
import os
import sys
import time
from multiprocessing import get_context
from pathlib import Path

import numpy as np
import pandas as pd

_PKG = Path(__file__).resolve().parent
sys.path.insert(0, str(_PKG))
sys.path.insert(0, str(_PKG.parent))       # 主工程 src/ → finance_py

DT = 0.25
SPD = 96

# ── 默认口径 = 高唐 gapadjn 交付 (2026-11-06) ──
DEFAULTS = dict(
    rule='new',                     # new = 非限电段免考 (主口径); old = 2026 年 1~9 月实际规则
    sizes_mw=[5, 10, 15, 20, 30, 40],
    hours=2.0,
    strategies=['mpc'],             # mpc = 联合优化; track = 跟曲线 (对照, 跑时翻倍)
    station_cap_mw=None,            # 场站额定 MW; 不给 = 数据里 可用/实发 峰值
    band_pct=None,                  # 计划曲线允许偏差; 不给按装机分档 <100MW 3% / 100~1000MW 2% / ≥1000MW 1%
    cm=0.3236,                      # 考核单价 C_m 元/kWh (山东风电月度统一价)
    plan_net_ratio=0.30,            # 计划曲线考核结算系数 (月度净值 = 毛值 × 0.30)
    mech_price=0.3949, mech_ratio=0.8, ref_price=0.287018,   # 机制补差 = 比例 × (机制电价 − 结算参考价)
    mech_yuan_per_mwh=None,         # 直接给机制补差 元/MWh 就覆盖上面三项
    fc=True,                        # 预测偏差考核进 MPC 目标与收益 (数据没有预测列时自动关)
    fc_weight='open',               # open = 两项都按 C_m 边际进目标 (高唐: 台账没顶到 10%); cap = 按无储能是否顶格定
    ledger_fc_mwh=None,             # {"2026-01": 1692.2, ...} 全省台账 预测偏差考核电量 MWh/月, 用来逐月校准
    ledger_plan_mwh=None,           # {"2026-01": 1538.2, ...} 台账 计划曲线考核电量 MWh/月, 只做核对不校准
    no_fc_months=None,              # 没有预测数据的月份; 不给 = 自动判 (预测列空或与实发相同 ≥95%)
    plan_cap_ratio=0.10,            # 计划曲线考核月度封顶 = 当月上网电量 × 此比例 × C_m
    capture_mpc=[0.85, 0.8],        # 联合优化 (电能量, 考核减免) 捕获率
    capture_track=[1.0, 1.0],       # 跟曲线 捕获率
    share=1.0,                      # 分成比例
    cost_yuan_per_wh=0.80,          # 储能造价 元/Wh
    finance_mode='15y-NO',          # 经评模式 (finance_py.ALL_MODES): 高唐交付 15y-NO (折现 6%, 15 年不换电)
    subsidy_yuan_per_mwh=0.0,       # 补贴 元/MWh (按净上网电量, 高唐敏感性 205.1); 0 = 不算含补贴口径
    threshold=0.10, curt_threshold=0.10, dod=0.95, eta_c=0.92, eta_d=0.92,
    daily_one_cycle=False,
    neg_le=True,                    # γ 负价档: 电价 ≤ 0 → 3 (望海逐槽反推口径)
    pv_over=True,                   # 新能源超发按实发 (风电超发常见)
    block_months=2,                 # 回测分段: 每段几个月 (段首 SOC 中点起步)
    workers=None,                   # 并行进程数; 不给 = min(6, CPU−2)
    time_limit=5.0,                 # 单步 MILP 时限 s
    # 《山东电网新能源发电能力优化试运行方案》(2026-10-10) 附件1《调整原则(试行)》出清预测下调 (plan_compress.SCENARIOS)
    compress_scenario='不压降',     # 不压降 = 不计入 (θ=9.9 永不触发, 11-25 前口径); 场景一~七; 乳山望海本地模型用 场景五
    compress_theta=None,            # 覆写 θ 欠发比例阈值 (场景值之上)
    compress_alpha=None,            # 覆写 α 下调持续周期数
    compress_beta=None,             # 覆写 β 下调放大系数
    compress_gamma=None,            # 覆写 γ 恢复批数
)
COMPRESS_OFF = '不压降'
NAME = {'mpc': '联合优化', 'track': '跟曲线'}


def _emit(stage, **kw):
    try:
        print('[PROGRESS] ' + json.dumps({'stage': stage, **kw}, ensure_ascii=False, default=str), flush=True)
    except Exception:
        pass


class InputError(Exception):
    pass


# ───────────────────────────── 输入 ─────────────────────────────
def _read_table(path: Path) -> pd.DataFrame:
    suf = path.suffix.lower()
    if suf == '.parquet':
        return pd.read_parquet(path)
    if suf == '.csv':
        try:
            return pd.read_csv(path)
        except UnicodeDecodeError:
            return pd.read_csv(path, encoding='gbk')
    xl = pd.ExcelFile(path)
    sh = '标准数据' if '标准数据' in xl.sheet_names else xl.sheet_names[0]
    return xl.parse(sh)


def load_input(path, no_fc_months=None):
    """→ (15 分钟引擎表 DataFrame, 说明 dict)。引擎表列: t(段末) month plan act avail_model avail_mw curt_mw curtailed exempt
    price(元/MWh) us_fc_mw st_fc_mw, 功率 MW。"""
    path = Path(path)
    raw = _read_table(path)
    raw.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in raw.columns]
    notes = {'source_format': None, 'plan_source': None, 'price_column': None, 'warnings': []}
    if {'t', 'act', 'plan', 'price'} <= set(raw.columns):
        notes['source_format'] = '引擎原生表 (MW, 段末时标)'
        g = raw.copy()
        g['t'] = pd.to_datetime(g['t'])
        g = g.sort_values('t').reset_index(drop=True)
        for c in ('plan', 'act', 'price'):
            g[c] = pd.to_numeric(g[c], errors='coerce')
        if 'curt_mw' not in g:
            g['curt_mw'] = (pd.to_numeric(g['avail_model'], errors='coerce') - g['act'].clip(lower=0)).clip(lower=0) \
                if 'avail_model' in g else 0.0
        if 'avail_model' not in g:
            g['avail_model'] = g['act'].clip(lower=0) + g['curt_mw']
        if 'curtailed' not in g:
            g['curtailed'] = g['curt_mw'] > 1e-6
        if 'avail_mw' not in g:
            g['avail_mw'] = g['avail_model']
        if 'exempt' not in g:
            g['exempt'] = (g['plan'].abs() < 1e-6) & (g['act'] < 0)
        for c in ('us_fc_mw', 'st_fc_mw'):
            if c not in g:
                g[c] = np.nan
        notes['plan_source'] = '数据列 plan' + (f" (其中构造 {float((g['plan_src'] != '真实').mean()):.1%})"
                                                if 'plan_src' in g else '')
        notes['price_column'] = 'price (元/MWh)'
    else:
        need = ['日期', '风光实发功率(kW)', '售电价(元/kWh)']
        miss = [c for c in need if c not in raw.columns]
        if miss:
            raise InputError(f'既不是引擎原生表 (t/act/plan/price), 也缺 yzs 标准数据必需列 {miss}; 现有列 {list(raw.columns)}')
        notes['source_format'] = 'yzs 标准数据 (kW, 日期+时)'
        d = raw.copy()
        d['日期'] = pd.to_datetime(d['日期'], errors='coerce').dt.normalize()
        d = d[d['日期'].notna()].reset_index(drop=True)
        k = d.groupby('日期').cumcount()
        n_day = d.groupby('日期')['日期'].transform('size')
        if (n_day != SPD).any():
            bad = sorted({str(x)[:10] for x in d.loc[n_day != SPD, '日期']})
            if len(bad) > 2 or (n_day != SPD).mean() > 0.02:
                raise InputError(f'MPC 版只收 15 分钟数据 (一天 96 槽); 这些日期槽数不对: {bad[:8]}')
            notes['warnings'].append(f'首尾不完整的天已丢弃: {bad}')
            d = d[n_day == SPD].reset_index(drop=True)
            k = d.groupby('日期').cumcount()
        num = lambda c: pd.to_numeric(d[c], errors='coerce') if c in d else None  # noqa: E731
        g = pd.DataFrame({'t': d['日期'] + pd.to_timedelta((k + 1) * 15, unit='m')})
        g['act'] = num('风光实发功率(kW)').fillna(0).to_numpy() / 1000
        curt = num('弃电量(kW)')
        g['curt_mw'] = (curt.fillna(0).clip(lower=0).to_numpy() / 1000) if curt is not None else 0.0
        g['avail_model'] = g['act'].clip(lower=0) + g['curt_mw']
        g['curtailed'] = g['curt_mw'] > 1e-6
        theo = next((num(c) for c in ('风光理论功率(kW)', '可用功率(kW)') if c in d), None)
        g['avail_mw'] = (theo.fillna(0).to_numpy() / 1000) if theo is not None else g['avail_model']
        g['price'] = num('售电价(元/kWh)').ffill().bfill().to_numpy() * 1000
        notes['price_column'] = '售电价(元/kWh) ×1000 (套利与 γ 判据同用)'
        us, st = num('超短期预测功率(kW)'), num('短期预测功率(kW)')
        g['us_fc_mw'] = us.to_numpy() / 1000 if us is not None else np.nan
        g['st_fc_mw'] = st.to_numpy() / 1000 if st is not None else np.nan
        plan = num('发电计划曲线(kW)') if '发电计划曲线(kW)' in d else num('发电计划(kW)')
        if plan is not None and plan.notna().mean() > 0.5:
            g['plan'] = plan.to_numpy() / 1000
            fill = g['plan'].isna()
            if fill.any():
                g.loc[fill, 'plan'] = g.loc[fill, 'us_fc_mw'].fillna(g.loc[fill, 'act'])
                notes['warnings'].append(f'计划曲线 {int(fill.sum())} 槽空, 用超短期预测 (没有则实发) 补')
            notes['plan_source'] = '数据列 发电计划曲线(kW)'
        elif us is not None and us.notna().mean() > 0.5:
            g['plan'] = g['us_fc_mw'].fillna(g['act'])
            notes['plan_source'] = '代理: 超短期预测功率 (高唐无计划段同法构造)'
            notes['warnings'].append('没有发电计划曲线, 用超短期预测代理; 计划曲线考核量级只供参考')
        else:
            g['plan'] = np.r_[g['act'].iloc[:2].to_numpy(), g['act'].iloc[:-2].to_numpy()] if len(g) > 2 else g['act']
            notes['plan_source'] = '代理: 实发前瞻平移 30min (月度量级可信, 逐日不可核对)'
            notes['warnings'].append('没有计划曲线也没有超短期预测, 计划曲线用实发平移代理')
        ex = next((c for c in ('免考标记', '系统免考标记', '免考(系统标记)') if c in d), None)
        exm = np.zeros(len(g), bool)
        if ex:
            exm = (pd.to_numeric(d[ex], errors='coerce').fillna(0).to_numpy() > 0) | \
                d[ex].astype(str).str.strip().isin(['是', 'Y', 'y', 'True', 'TRUE', 'true']).to_numpy()
        g['exempt'] = exm | ((g['plan'].abs() < 1e-6) & (g['act'] < 0)).to_numpy()
    # 段末时标 → 月份; 掐成整天 (首槽 00:15)
    g = g[g['t'].notna()].reset_index(drop=True)
    first = int(np.argmax((g['t'].dt.hour == 0) & (g['t'].dt.minute == 15)))
    g = g.iloc[first:].reset_index(drop=True)
    g = g.iloc[:len(g) // SPD * SPD].reset_index(drop=True)
    if len(g) < SPD * 7:
        raise InputError(f'整天数据不足 7 天 ({len(g)} 槽)')
    step = g['t'].diff().dropna().dt.total_seconds()
    if (step != 900).mean() > 0.001:
        raise InputError('时间轴不是连续 15 分钟 (有缺槽或重复); 请先补齐')
    g['month'] = (g['t'] - pd.Timedelta(minutes=15)).dt.strftime('%Y-%m')
    for c in ('plan', 'act', 'price', 'avail_model', 'avail_mw'):
        if g[c].isna().any():
            n = int(g[c].isna().sum())
            g[c] = g[c].interpolate(limit_direction='both')
            notes['warnings'].append(f'{c} 有 {n} 槽空, 已线性插补')
    g['exempt'] = g['exempt'].astype(bool)
    g['curtailed'] = g['curtailed'].astype(bool)
    # 预测: 缺的月份 = 没有预测数据 (预测偏差考核不算, 由台账外推)
    has_any_fc = g['us_fc_mw'].notna().any() and g['st_fc_mw'].notna().any()
    if no_fc_months is None:
        nf = []
        for m, s in g.groupby('month'):
            us_ok = s['us_fc_mw'].notna() & ((s['us_fc_mw'] - s['act']).abs() > 1e-6)
            st_ok = s['st_fc_mw'].notna() & ((s['st_fc_mw'] - s['act']).abs() > 1e-6)
            if us_ok.mean() < 0.05 or st_ok.mean() < 0.05:
                nf.append(m)
        no_fc_months = nf
    g['us_fc_mw'] = g['us_fc_mw'].fillna(g['act'])
    g['st_fc_mw'] = g['st_fc_mw'].fillna(g['act'])
    notes['has_forecast'] = bool(has_any_fc)
    notes['no_fc_months'] = sorted(no_fc_months)
    notes['months'] = sorted(g['month'].unique())
    notes['period'] = [str(g['t'].iloc[0]), str(g['t'].iloc[-1])]
    notes['rows'] = int(len(g))
    return g, notes


# ───────────────────────────── 子进程 ─────────────────────────────
_W: dict = {}


def _init_worker(input_path, cfg):
    import mpc_compress as M
    import plan_compress as PC
    M.BAND_PCT = cfg['_band_pct']
    M.NEG_LE = bool(cfg['neg_le'])
    M.PV_OVER = bool(cfg['pv_over'])
    PC.SCENARIOS['不压降'] = dict(theta=9.9, alpha=4, beta=1.5, gamma=2)
    if cfg['_sc_key'] not in PC.SCENARIOS:          # 场景 + θ/α/β/γ 覆写 → 自定义情景
        PC.SCENARIOS[cfg['_sc_key']] = dict(cfg['_compress'])
    df =pd.read_parquet(input_path)
    _W.update(df=df, cfg=cfg, M=M, fcw=_fc_weights(df, cfg))


def _energy_by_month(df):
    return df.assign(e=df['act'].clip(lower=0) * DT).groupby('month')['e'].sum()


def _fc_weights(df, cfg):
    """预测偏差考核进 MPC 目标的月度边际权重 元/MWh (同 run_wanghai.fc_frame)"""
    import fc_kaohe as FK
    cm = cfg['cm'] * 1000
    months = sorted(df['month'].unique())
    if cfg['fc_weight'] == 'open':
        return pd.DataFrame({'w_us': cm, 'w_da': cm}, index=months)
    curt = df['curtailed'].to_numpy(bool)
    pm = np.where(curt, df['avail_mw'], df['act'])
    us = FK.slot_penalty(pm, df['us_fc_mw'].to_numpy(), curt, 'us')[0]
    da = FK.slot_penalty(pm, df['st_fc_mw'].to_numpy(), curt, 'da')[0]
    m = pd.DataFrame({'month': df['month'], 'us': us, 'da': da}).groupby('month').sum()
    m['E'] = _energy_by_month(df)
    tot = FK.monthly_cap(m['us'], m['da'], m['E'])
    open_ = tot < m['E'] * FK.CAP_TOTAL - 1e-6
    return pd.DataFrame({f'w_{k}': np.where(open_ & (m[k] < m['E'] * FK.CAP_ITEM), cm, 0.0) for k in ('us', 'da')},
                        index=m.index)


def _params(cfg, P, E):
    M = _W['M']
    return M.default_params(P=float(P), E=float(E), cap=cfg['_cap'], kh_price=cfg['plan_net_ratio'] * cfg['cm'] * 1000,
                            mech=cfg['_mech'], scenario=cfg['_sc_key'], plan_bound=True,
                            threshold=cfg['threshold'], curt_threshold=cfg['curt_threshold'], dod=cfg['dod'],
                            eta_c=cfg['eta_c'], eta_d=cfg['eta_d'], daily_one_cycle=bool(cfg['daily_one_cycle']),
                            time_limit=float(cfg['time_limit']))


def _run_task(task):
    """一段 × 一个策略 × 一个容量 → 月度汇总 (summarize2.load 的逐月口径)"""
    import fc_kaohe as FK
    label, i0, i1, strategy, P, E = task
    M, cfg, df = _W['M'], _W['cfg'], _W['df']
    t0 = time.time()
    s = df.iloc[i0:i1]
    n = len(s)
    ex = s['exempt'].to_numpy(bool)
    curt = s['curtailed'].to_numpy(bool)
    if cfg['rule'] == 'new':
        ex = ex | ~curt
    data = dict(t=s['t'].values, pv_plan=s['plan'].to_numpy(float), pv_act=s['act'].to_numpy(float),
                avail=s['avail_model'].to_numpy(float), price=s['price'].to_numpy(float), exempt=ex, stor_hist=np.zeros(n))
    if cfg['_fc']:
        w = _W['fcw'].reindex(s['month'].to_numpy())
        data['fc'] = {'us': s['us_fc_mw'].to_numpy(float), 'da': s['st_fc_mw'].to_numpy(float), 'curt': curt,
                      'w_us': w['w_us'].to_numpy(float), 'w_da': w['w_da'].to_numpy(float)}
    prm = _params(cfg, P, E)
    dec = (M.declare_kh(data, prm) if prm.get('decl_kh') else M.declare(data, prm)) \
        if strategy in ('decl', 'rule', 'mpc') else None
    rec = M.backtest(data, strategy, prm, dec)
    price = data['price']
    a, p, ple, d, cn, cc, kh, soc = (rec[k] for k in ('a', 'p', 'pl_eff', 'd', 'cn', 'cc', 'kh', 'soc'))
    decl = p - ple
    pm = np.where(curt, s['avail_mw'].to_numpy(float), a)
    us = FK.slot_penalty(pm, s['us_fc_mw'].to_numpy(float) + decl, curt, 'us')[0]
    da = FK.slot_penalty(pm, s['st_fc_mw'].to_numpy(float) + decl, curt, 'da')[0]
    m = pd.DataFrame({'month': s['month'].to_numpy(), 'dis': d * DT, 'cn': cn * DT, 'cc': cc * DT,
                      'rev': d * price * DT, 'cost': cn * price * DT, 'net': (d - cn) * DT, 'kh': kh, 'fc': us + da,
                      'E': np.clip(s['act'].to_numpy(), 0, None) * DT}).groupby('month').sum()
    soc0 = (prm['smin'] + prm['smax']) / 2
    m['soc_adj'] = 0.0
    m.loc[m.index[-1], 'soc_adj'] = (soc[-1] - soc0) * prm['eta_d'] * (price + prm['mech']).mean()
    m['fails'] = 0
    m.loc[m.index[0], 'fails'] = int(rec.get('fails', 0))
    return (strategy, float(P), label), m.reset_index().to_dict('list'), time.time() - t0


# ───────────────────────────── 汇总 ─────────────────────────────
def _npv(F, cycles, E, hours, cfg):
    from npv import _python_npv_one
    return _python_npv_one(F, cycles, E, hours, cfg['cost_yuan_per_wh'], cfg['finance_mode'])


def summarize(recs, cfg, notes):
    """同高唐 summarize2: 计划曲线考核 (封顶) + 预测偏差考核 (台账校准 + 无预测月外推) → 首年收益 F → 经评"""
    cm = cfg['cm'] * 1000
    mech = cfg['_mech']
    base = recs[('none', 0.0)]
    warns = []
    n_days = notes['rows'] / SPD
    ann = 365.0 / n_days                     # 年化: 数据不满一年时按天数折成全年 (高唐 365 天 → 1.0)
    if abs(ann - 1) > 1e-9:
        warns.append(f'数据 {n_days:.0f} 天, 收益/电量按 ×365/{n_days:.0f} 年化' +
                     ('; 不足 300 天, 季节性没覆盖全, 结果只作量级参考' if n_days < 300 else ''))
    capE = cfg['plan_cap_ratio'] * base['E'] * cm
    kh0 = np.minimum(base['kh'], capE)
    no_fc = [m for m in notes['no_fc_months'] if m in base.index] if cfg['_fc'] else list(base.index)
    has_fc = [m for m in base.index if m not in no_fc]
    led = {str(k): float(v) for k, v in (cfg.get('ledger_fc_mwh') or {}).items()}
    k = pd.Series({m: led[m] / base.loc[m, 'fc'] for m in has_fc if m in led and base.loc[m, 'fc'] > 1e-9}, dtype=float)
    if len(k):
        kq = float(k.mean())
        kk = pd.Series({m: float(k.get(m, kq)) for m in has_fc}, dtype=float)
        calib = {'mode': '台账逐月校准', 'k': {m: round(v, 3) for m, v in kk.items()},
                 'k_from_ledger_months': sorted(k.index), 'k_mean_used_for_others': round(kq, 3)}
    else:
        kk = pd.Series({m: 1.0 for m in has_fc}, dtype=float)
        calib = {'mode': '未校准 (k=1)', 'k': {m: 1.0 for m in has_fc}}
        if cfg['_fc'] and has_fc:
            warns.append('没给台账 ledger_fc_mwh: 预测偏差考核用模型原始量 (高唐模型原始量比台账高 14~117%, 校准系数 0.46~0.88), 减免可能偏高')
    fc0 = base.loc[has_fc, 'fc'] * kk if has_fc else pd.Series(dtype=float)
    if no_fc and cfg['_fc']:
        led_nf = [m for m in no_fc if m in led]
        src = led_nf or [m for m in led if m in base.index]
        if src:
            rpe = float(np.mean([led[m] / base.loc[m, 'E'] for m in src]))
            fcb_no = pd.Series({m: led.get(m, rpe * base.loc[m, 'E']) for m in no_fc}, dtype=float)
            calib['no_fc_months'] = {'months': no_fc, '基数来源': '台账' if led_nf else '台账平均 考核量/上网电量 × 当月电量',
                                     'rate_per_energy': round(rpe, 5)}
        else:
            fcb_no = pd.Series({m: 0.0 for m in no_fc}, dtype=float)
            warns.append(f'这些月份没有预测数据也没有台账, 预测偏差减免按 0 计: {no_fc}')
    else:
        fcb_no = pd.Series(dtype=float)
    base_month = pd.DataFrame({
        '上网电量MWh': base['E'], '计划曲线考核万(无储能,封顶后)': kh0 / 1e4,
        '预测偏差考核MWh(模型原始)': base['fc'] if cfg['_fc'] else 0.0,
        '预测偏差考核MWh(校准/外推后)': pd.concat([fc0, fcb_no]).reindex(base.index) if cfg['_fc'] else 0.0,
        '有预测数据': [m in has_fc for m in base.index],
    })
    lp = cfg.get('ledger_plan_mwh') or {}
    if lp:
        base_month['台账计划曲线考核MWh'] = pd.Series({str(m): float(v) for m, v in lp.items()}).reindex(base.index)
        base_month['模型计划曲线考核MWh(无储能)'] = kh0 / cm
    rows = []
    fc0_sum = float(fc0.sum()) if len(fc0) else 0.0
    for s in cfg['strategies']:
        ca, ck = cfg['capture_mpc'] if s == 'mpc' else cfg['capture_track']
        for P in cfg['sizes_mw']:
            E = P * cfg['hours']
            r = recs[(s, float(P))]
            kh1 = np.minimum(r['kh'], capE)
            arb = float((r['rev'] - r['cost']).sum()) * ann
            energy = arb + float((r['net'] * mech).sum()) * ann + float(r['soc_adj'].sum()) * ann
            pred = float((kh0 - kh1).sum()) * ann
            if cfg['_fc'] and has_fc:
                fred_has = float(((base.loc[has_fc, 'fc'] - r.loc[has_fc, 'fc']) * kk).sum())
                ratio = fred_has / fc0_sum if fc0_sum > 1e-9 else 0.0
            else:
                fred_has, ratio = 0.0, 0.0
            fred_has *= ann
            fred_no = float(fcb_no.sum()) * ratio * ann
            fred = (fred_has + fred_no) * cm
            F = (energy * ca + (pred + fred) * ck) * cfg['share']
            dis_y = float(r['dis'].sum()) * ann
            cyc = dis_y / E
            ind = _npv(F, cyc, E, cfg['hours'], cfg)
            row = {'策略': NAME.get(s, s), 'strategy': s, 'P(MW)': P, 'E(MWh)': E,
                   '年循环': dis_y / (E * cfg['dod'] * cfg['eta_d']),
                   '充弃电MWh': float(r['cc'].sum()) * ann, '转移充电MWh': float(r['cn'].sum()) * ann,
                   '电能量万': energy / 1e4, '计划曲线减免万': pred / 1e4, '预测偏差减免万': fred / 1e4,
                   '其中无预测月外推万': fred_no * cm / 1e4, '预测偏差减免率%': ratio * 100,
                   'F首年万': F / 1e4, '总造价万': cfg['cost_yuan_per_wh'] * E * 100,
                   'NPV万': ind['NPV_quan'], 'IRR%': (ind['IRR_quan'] or 0) * 100, '回收期': ind['PB_quan'],
                   'MPC失败': int(r['fails'].sum())}
            if cfg['subsidy_yuan_per_mwh']:
                sub = cfg['subsidy_yuan_per_mwh'] * float(r['net'].sum()) * ann * ca * cfg['share']
                ind2 = _npv(F + sub, cyc, E, cfg['hours'], cfg)
                row['含补贴NPV万'] = ind2['NPV_quan']
                row['含补贴IRR%'] = (ind2['IRR_quan'] or 0) * 100
            rows.append(row)
    t = pd.DataFrame(rows)
    rec_out = {}
    for s, g in t.groupby('strategy', sort=False):
        best = g.loc[g['NPV万'].idxmax()]
        band = g[g['NPV万'] >= best['NPV万'] * 0.95] if best['NPV万'] > 0 else g.iloc[0:0]
        rec_out[s] = {'P_mw': float(best['P(MW)']), 'E_mwh': float(best['E(MWh)']), 'NPV万': round(float(best['NPV万']), 1),
                      'IRR%': round(float(best['IRR%']), 2), 'F首年万': round(float(best['F首年万']), 1),
                      '平台(NPV≥峰值95%)_MW': [float(x) for x in band['P(MW)']]}
    summ = {
        '数据天数': round(n_days, 1), '年化系数': round(ann, 4),
        '无储能计划曲线考核万/年': round(float(kh0.sum()) * ann / 1e4, 1),
        '无储能预测偏差考核万/年': round((fc0_sum + float(fcb_no.sum())) * ann * cm / 1e4, 1) if cfg['_fc'] else None,
        '其中无预测月外推基数万': round(float(fcb_no.sum()) * ann * cm / 1e4, 1) if cfg['_fc'] else None,
        '机制补差元/MWh': round(mech, 2),
    }
    return t, base_month, rec_out, summ, calib, warns


# ───────────────────────────── 主流程 ─────────────────────────────
def _clean_nan(o):
    """NaN/inf → None (API 的 JSONResponse 不收 NaN, 会 500)"""
    if isinstance(o, float):
        return None if (o != o or o in (float('inf'), float('-inf'))) else o
    if isinstance(o, dict):
        return {k: _clean_nan(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean_nan(v) for v in o]
    if isinstance(o, (np.floating,)):
        return _clean_nan(float(o))
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    return o


def _resolve_cfg(raw):
    cfg = dict(DEFAULTS)
    cfg.update({k: v for k, v in (raw or {}).items() if k in DEFAULTS and v is not None})
    cfg['rule'] = str(cfg['rule']).lower()
    if cfg['rule'] not in ('new', 'old'):
        raise InputError("rule 只能是 new (非限电段免考) 或 old")
    cfg['strategies'] = [s for s in cfg['strategies'] if s in NAME] or ['mpc']
    cfg['sizes_mw'] = sorted({float(x) for x in cfg['sizes_mw'] if float(x) > 0})
    if not cfg['sizes_mw'] or len(cfg['sizes_mw']) > 12:
        raise InputError('sizes_mw 要 1~12 个正数 (MW)')
    if cfg['fc_weight'] not in ('open', 'cap'):
        raise InputError("fc_weight 只能是 open 或 cap")
    cfg['_mech'] = float(cfg['mech_yuan_per_mwh']) if cfg['mech_yuan_per_mwh'] is not None \
        else cfg['mech_ratio'] * (cfg['mech_price'] - cfg['ref_price']) * 1000
    # 发电能力优化方案 出清预测下调情景
    from plan_compress import SCENARIOS as _SC
    sc = str(cfg['compress_scenario']).strip()
    if sc != COMPRESS_OFF and sc not in _SC:
        raise InputError(f"compress_scenario 只能是 {COMPRESS_OFF} 或 {'/'.join(_SC)}; 收到 {sc!r}")
    ov = {k: cfg[f'compress_{k}'] for k in ('theta', 'alpha', 'beta', 'gamma') if cfg[f'compress_{k}'] is not None}
    if ov and sc == COMPRESS_OFF:
        raise InputError('θ/α/β/γ 覆写要配合 compress_scenario=场景一~七 使用 (不压降 = 不计入, 覆写无意义)')
    if 'theta' in ov and not 0 < float(ov['theta']) < 1:
        raise InputError('compress_theta 要在 (0, 1)')
    if 'beta' in ov and not 0 < float(ov['beta']) <= 5:
        raise InputError('compress_beta 要在 (0, 5]')
    for k in ('alpha', 'gamma'):
        if k in ov:
            if float(ov[k]) != int(ov[k]) or not 1 <= int(ov[k]) <= 96:
                raise InputError(f'compress_{k} 要是 1~96 的整数 (周期数)')
            ov[k] = int(ov[k])
    cfg['compress_scenario'] = sc
    if sc == COMPRESS_OFF:
        cfg['_sc_key'], cfg['_compress'] = COMPRESS_OFF, None
    else:
        base = dict(_SC[sc])
        base.update({k: (float(v) if k in ('theta', 'beta') else v) for k, v in ov.items()})
        cfg['_compress'] = base
        cfg['_sc_key'] = sc if not ov else f"{sc}+覆写(θ{base['theta']:g} α{base['alpha']} β{base['beta']:g} γ{base['gamma']})"
    return cfg


def _compress_desc(cfg):
    if cfg['_compress'] is None:
        return '未计入发电能力优化方案出清预测下调 (不压降)'
    c = cfg['_compress']
    return (f"计入《山东电网新能源发电能力优化试运行方案》出清预测下调: {cfg['_sc_key']} "
            f"(θ={c['theta']:g} α={c['alpha']} β={c['beta']:g} γ={c['gamma']})")


def run(cfg_raw, out_dir, data_path):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    cfg = _resolve_cfg(cfg_raw)
    _emit('load', msg='读取输入')
    df, notes = load_input(data_path, cfg.get('no_fc_months'))
    cap = cfg['station_cap_mw'] or float(np.nanmax(np.r_[df['avail_mw'].to_numpy(), df['act'].to_numpy()]))
    cfg['_cap'] = float(cap)
    if cfg['band_pct'] is None:
        cfg['_band_pct'] = 0.03 if cap < 100 else (0.02 if cap < 1000 else 0.01)
    else:
        cfg['_band_pct'] = float(cfg['band_pct'])
    cfg['_fc'] = bool(cfg['fc']) and notes['has_forecast']
    if cfg['fc'] and not notes['has_forecast']:
        notes['warnings'].append('数据没有超短期/短期预测列, 预测偏差考核不算 (只算计划曲线考核)')
    inp = out / '_mpc_input.parquet'
    df.to_parquet(inp, index=False)
    mon = df['month'].to_numpy()
    bm = max(1, int(cfg['block_months']))
    grp = pd.Series(mon).map(lambda m: f"{m[:4]}-{(int(m[5:]) - 1) // bm * bm + 1:02d}").to_numpy()
    blocks = []
    for gname in pd.unique(grp):
        idx = np.nonzero(grp == gname)[0]
        blocks.append((gname, int(idx[0]), int(idx[-1]) + 1))
    tasks = [(b, i0, i1, s, P, P * cfg['hours']) for s in cfg['strategies'] for P in cfg['sizes_mw'] for b, i0, i1 in blocks]
    tasks += [(b, i0, i1, 'none', 0.0, 2.0) for b, i0, i1 in blocks]
    tasks.sort(key=lambda x: (x[3] == 'none', -x[4]))          # 大容量先跑 (最慢), 无储能最后
    workers = int(cfg['workers'] or max(1, min(6, (os.cpu_count() or 4) - 2)))
    workers = max(1, min(workers, 8, len(tasks)))
    est = len(tasks) * 90 * (bm / 2) / workers   # 经验 (Mac M 系列): 10MW 一个两月段 ≈ 1~2 分钟, 大容量更慢
    _emit('slow_mode', reason=f'MPC 闭环逐 15 分钟 MILP: {len(tasks)} 段任务, {workers} 路并行',
          timeout_hint_s=7200, n_tasks=len(tasks), workers=workers, est_s=int(est))
    recs_raw = {}
    t0 = time.time()
    ctx = get_context('spawn')
    with ctx.Pool(workers, initializer=_init_worker, initargs=(str(inp), cfg)) as pool:
        for i, (key, m, sec) in enumerate(pool.imap_unordered(_run_task, tasks), 1):
            recs_raw.setdefault(key[:2], []).append(pd.DataFrame(m))
            _emit('progress', done=i, total=len(tasks), pct=round(i / len(tasks) * 100, 1),
                  task=f'{key[0]} {key[1]:g}MW {key[2]}', sec=round(sec, 1), elapsed_s=round(time.time() - t0))
    recs = {k: pd.concat(v).groupby('month').sum().sort_index() for k, v in recs_raw.items()}
    _emit('summarize', msg='汇总与经评')
    t, base_month, rec_out, summ, calib, warns = summarize(recs, cfg, notes)
    notes['warnings'] += warns
    used = {k: v for k, v in cfg.items() if not k.startswith('_')}
    used.update(station_cap_mw=cfg['_cap'], band_pct=cfg['_band_pct'], mech_yuan_per_mwh=round(cfg['_mech'], 3),
                fc=cfg['_fc'], workers=workers)
    if cfg['_compress'] is not None:
        used.update(compress_params=dict(cfg['_compress']), compress_scenario_key=cfg['_sc_key'])
    rule_txt = {'new': '新规: 非限电段全部免考 (2026-10 起)', 'old': '2026 年 1~9 月实际规则 (非限电段照常考核)'}[cfg['rule']]
    if cfg['_compress'] is not None:               # 不压降时 rule 文字保持原样 (向后相容)
        rule_txt += '; ' + _compress_desc(cfg)
    result = {
        'model': '考核定容 MPC 闭环版 (乳山 MPC 新规版 gapadjn 口径)',
        'rule': rule_txt,
        'compress': _compress_desc(cfg),
        'input': notes, 'params_used': used, 'baseline': summ, 'calibration': calib,
        'recommendation': rec_out, 'table': t.drop(columns='strategy').round(3).to_dict('records'),
        'monthly_baseline': base_month.round(3).reset_index().rename(columns={'index': '月份', 'month': '月份'}).to_dict('records'),
        'elapsed_s': round(time.time() - t0, 1),
        'notes': ['收益 F = (电能量 × 捕获率 + (计划曲线减免 + 预测偏差减免) × 考核捕获率) × 分成',
                  '完全信息 MPC 的高估由捕获率折算 (联合优化 0.85 / 0.8, 跟曲线 1.0)',
                  '年循环未加日 1 循环约束 (daily_one_cycle=false, 乳山口径), 偏乐观'],
    }
    (out / 'mpc_result.json').write_text(json.dumps(_clean_nan(result), ensure_ascii=False, indent=1, default=str),
                                         encoding='utf-8')
    with pd.ExcelWriter(out / '考核定容_MPC.xlsx', engine='openpyxl') as w:
        t.drop(columns='strategy').round(2).to_excel(w, sheet_name='定容扫描', index=False)
        base_month.round(2).to_excel(w, sheet_name='无储能月度考核')
        pd.DataFrame([{'项': k, '值': json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v}
                      for k, v in used.items()]).to_excel(w, sheet_name='口径参数', index=False)
        pd.DataFrame({'提示': notes['warnings'] or ['无']}).to_excel(w, sheet_name='提示', index=False)
    try:
        inp.unlink()
    except OSError:
        pass
    files = [q.name for q in out.iterdir() if q.is_file() and q.suffix in ('.xlsx', '.json')]
    best = rec_out.get('mpc') or next(iter(rec_out.values()), {})
    _emit('done', result_json='mpc_result.json', files=files, best=best)
    return result


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == '--selftest':
        g, n = load_input(sys.argv[2])
        print(json.dumps(n, ensure_ascii=False, indent=1, default=str))
        print(g.head(3).T)
        return
    if len(sys.argv) < 3:
        print(__doc__)
        sys.exit(2)
    cfg = json.loads(Path(sys.argv[1]).read_text(encoding='utf-8'))
    data_path = cfg.get('data_path')
    if not data_path:
        print('config 缺 data_path', flush=True)
        sys.exit(2)
    try:
        run(cfg, sys.argv[2], data_path)
    except InputError as e:
        print(f'[输入错误] {e}', flush=True)
        _emit('error', error=str(e))
        sys.exit(3)


if __name__ == '__main__':
    main()
