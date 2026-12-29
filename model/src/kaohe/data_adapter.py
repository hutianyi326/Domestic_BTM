# -*- coding: utf-8 -*-
"""标准数据 → 考核定容模型输入

复用同目录 stdio.load_standard_data, 在其之上补四件事:
  ① 计划曲线列: 优先用数据里的预测列; 没有则用"实发前瞻平移 30min"代理 (并显式告警)
  ② 场站装机: 从 配置参数 sheet 读, 否则由实发峰值反推
  ③ 运行窗口切分: 默认 09:00 → 次日 09:00 (让傍晚高峰与次日凌晨落在同一窗口)
  ④ 系统免考标记列 (可选): 调度系统标记免考的槽
"""
import os
import sys
import numpy as np
import pandas as pd

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src')
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

PLAN_COL_CANDIDATES = [
    '发电计划曲线(kW)', '发电计划(kW)', '风光预测功率(kW)',
    '超短期预测功率(kW)', '短期预测功率(kW)', '预测功率(kW)',
]
# 系统免考标记: 1/是/True = 该槽调度系统已标免考
EXEMPT_COL_CANDIDATES = ['免考标记', '系统免考标记', '免考(系统标记)', '_免考(系统标记)']
PLAN_PROXY_LEAD_H = 0.5    # 无计划曲线时的代理: 实发前瞻平移 30min (15min 数据 2 槽 / 5min 数据 6 槽)


def load(file_path, plan_col=None, plan_lag_slots=None, station_cap_kw=None,
         window_start_hour=9, verbose=True):
    """返回 dict: df / 各 numpy 列 / 窗口索引 / dt_hours / station_cap_kw / plan_source / exempt_marked
    plan_lag_slots: 计划曲线代理的平移槽数; None = 按步长折成 30min"""
    from stdio import load_standard_data, check_blank_cells, DataError
    df, days, *_ = load_standard_data(file_path)      # 注: 后三个返回值是标量总量, 序列从 df 取
    # stdio 已查过 实发/弃电/理论/售电价/储能售电价 的空格; 这里只补查本模块才用到的列(计划曲线/节点电价/厂用电)。
    #   原来空格一律 fillna(0)/前值填充: 计划曲线空 = 计划 0 → 整槽实发都算偏差考核, 静默算错
    # dt 从每日行数众数推 (主工程 attrs['dt_hours']=24×days/T, 数据有缺日时会偏)
    _spd = int(df.groupby(df['日期'].astype(str)).size().mode().iloc[0]) if '日期' in df.columns else 24
    dt_h = 24.0 / _spd

    def _col(*names, default=None):
        for nm in names:
            if nm in df.columns:
                return pd.to_numeric(df[nm], errors='coerce').fillna(0.0).values
        if default is not None:
            return default
        raise KeyError(f"标准数据缺列, 尝试过: {names}")

    actual = _col('风光实发功率(kW)', '光伏出力(kW)', '风光出力(kW)', '出力(kW)', '光伏实发功率(kW)')
    curt = np.clip(_col('弃电量(kW)', default=np.zeros(len(df))), 0, None)
    theo = _col('风光理论功率(kW)', default=actual + curt)

    # ── 时间轴: 直接用 stdio 按「日期+时」构造的逐槽时间戳 (兼容槽序号 / 小时+重复行 / 小数小时) ──
    if 'datetime' in df.columns:
        ts = pd.to_datetime(df['datetime'])
    elif '日期' in df.columns and '时' in df.columns:
        base = pd.to_datetime(df['日期'])
        ts = base + pd.to_timedelta(pd.to_numeric(df['时']) * (dt_h * 60), unit='m')
    else:
        raise KeyError("标准数据缺少 '日期'/'时' 列")

    # ── 计划曲线 ──
    # 用到的计划曲线列 + 节点电价 一次查完空格(免得用户补完一列再撞下一列); 没用到的候选列不查
    _plan_c = plan_col if (plan_col and plan_col in df.columns) else \
        next((c for c in PLAN_COL_CANDIDATES if c in df.columns), None)
    check_blank_cells(df, [c for c in (_plan_c, '节点电价(元/kWh)') if c])
    src = None
    if plan_col and plan_col in df.columns:
        plan = pd.to_numeric(df[plan_col], errors='coerce').fillna(0).values
        src = f"数据列 '{plan_col}'"
    else:
        for c in PLAN_COL_CANDIDATES:
            if c in df.columns:
                plan = pd.to_numeric(df[c], errors='coerce').fillna(0).values
                src = f"数据列 '{c}'"
                break
        else:
            lag = int(plan_lag_slots) if plan_lag_slots is not None else max(1, int(round(PLAN_PROXY_LEAD_H / dt_h)))
            plan = np.empty_like(actual, dtype=float)
            plan[:lag] = actual[0] if len(actual) else 0.0
            plan[lag:] = actual[:-lag] if lag > 0 else actual
            src = f"代理: 实发前瞻平移 {lag} 槽 ({lag*dt_h*60:.0f}min)"
            if verbose:
                print(f"  [!] 数据集无预测/计划列, 使用{src}")
                print(f"      峨山标定: 该代理月度考核对日报 0.93~0.97, 逐日相关仅 0.42")
                print(f"      → 年度/月度量级可信, 逐日结果不可用于核对")

    # ── 系统免考标记 (可选列) ──
    ex_col = next((c for c in EXEMPT_COL_CANDIDATES if c in df.columns), None)
    exempt_marked = None
    if ex_col:
        _raw = df[ex_col]
        _num = pd.to_numeric(_raw, errors='coerce').fillna(0).to_numpy(float) > 0
        _txt = _raw.astype(str).str.strip().isin(['是', 'Y', 'y', 'True', 'TRUE', 'true']).to_numpy()
        exempt_marked = _num | _txt

    # ── 场站装机 ──
    if station_cap_kw is None:
        try:
            cfg = pd.read_excel(file_path, sheet_name='配置参数')
            cfg.columns = [str(c).strip() for c in cfg.columns]
            row = cfg[cfg.iloc[:, 0].astype(str).str.contains('存量|装机', na=False)]
            station_cap_kw = float(row.iloc[0, 1]) if len(row) else None
        except Exception:
            station_cap_kw = None
    if not station_cap_kw or station_cap_kw <= 0:
        station_cap_kw = float(np.nanmax(theo if theo is not None else actual)) * 1.02
        if verbose:
            print(f"  [!] 未取到装机, 按理论功率峰值反推 = {station_cap_kw/1000:.1f} MW")

    # ── 运行窗口 (09:00 → 次日 09:00) ──
    spd = _spd
    key = (ts - pd.Timedelta(hours=int(window_start_hour))).dt.date
    wins, groups = [], {}
    for i, d in enumerate(key):
        groups.setdefault(d, []).append(i)
    for d in sorted(groups):
        idx = np.array(groups[d])
        if len(idx) == spd:
            wins.append(idx)

    out = dict(
        df=df, ts=ts, dt_hours=dt_h, slots_per_day=spd,
        actual=np.asarray(actual, dtype=float),
        theo=np.asarray(theo, dtype=float),
        curt=np.clip(np.asarray(curt, dtype=float), 0, None),
        plan=np.asarray(plan, dtype=float),
        werr=np.asarray(actual, dtype=float) - np.asarray(plan, dtype=float),
        price_sell=pd.to_numeric(df['售电价(元/kWh)'], errors='coerce').ffill().bfill().values,
        price_node=pd.to_numeric(
            df['节点电价(元/kWh)'] if '节点电价(元/kWh)' in df.columns else df['售电价(元/kWh)'],
            errors='coerce').ffill().bfill().values,          # γ判据用裸节点价(细则C实时)
        price_ess=pd.to_numeric(
            df['储能售电价(元/kWh)'] if '储能售电价(元/kWh)' in df.columns else df['售电价(元/kWh)'],
            errors='coerce').ffill().bfill().values,
        windows=wins, station_cap_kw=float(station_cap_kw),
        plan_source=src, days=days,
        exempt_marked=exempt_marked, exempt_marked_col=ex_col,
    )
    # 场站厂用电(关口表内): 填了「负荷(kW)」+ 购电价 就带上, 由 LP 决定谁来供
    _ld = pd.to_numeric(df['负荷(kW)'], errors='coerce').fillna(0).clip(lower=0) \
        if '负荷(kW)' in df.columns else None
    if _ld is not None and float(_ld.sum()) > 1e-9:
        _bcol = next((c for c in ('购电价(元/kWh)', '负荷电价(元/kWh)') if c in df.columns), None)
        if not _bcol:
            raise DataError('填了「负荷(kW)」但找不到购电价列 (购电价(元/kWh) 或 负荷电价(元/kWh))')
        check_blank_cells(df, ['负荷(kW)', _bcol])       # 启用了厂用电才查(留空或全 0 = 不算, 见数据说明)
        out['aux_load'] = _ld.values.astype(float)
        out['aux_buy_price'] = pd.to_numeric(df[_bcol], errors='coerce').ffill().bfill().values
        out['aux_buy_col'] = _bcol
        if verbose:
            print(f"  场站厂用电: {out['aux_load'].sum() * dt_h / 1e4:.1f} 万kWh"
                  f" | 买网电价列 '{_bcol}' 均值 {out['aux_buy_price'].mean():.4f} 元/kWh")
    if verbose:
        print(f"  数据: {len(df)} 点 | dt={dt_h:.4g}h | {len(wins)} 个完整窗口"
              f"(起 {window_start_hour:02d}:00) | 装机 {station_cap_kw/1000:.1f} MW")
        print(f"  计划曲线来源: {src}")
        if ex_col:
            print(f"  系统免考标记列 '{ex_col}': {int(exempt_marked.sum())} 槽 ({exempt_marked.mean():.1%})")
        print(f"  偏差 std = {out['werr'].std()/1000:.2f} MW"
              f" | 弃电槽占 {(out['curt'] > 1e-6).mean()*100:.1f}%")
    return out


def check_resolution(data, require_15min=True):
    """考核建模的分辨率校验: 小时级会因组内正负抵消而严重低估偏差"""
    dt_h = data['dt_hours']
    if require_15min and dt_h > 0.25 + 1e-9:
        raise ValueError(
            f"当前数据 dt={dt_h}h. 两个细则考核按 5min/15min 结算, "
            f"小时级数据会因组内抵消严重低估偏差 (实测低估 50%+). "
            f"请改用 96 点/日 或 288 点/日 数据集, 或显式传 require_15min=False 接受低估.")
    return True
