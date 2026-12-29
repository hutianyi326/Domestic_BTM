# -*- coding: utf-8 -*-
"""标准数据读取 (自 主工程 src/core_lp.py 内联)

返回 (df, days, actual, curt, theo)。兼容多种历史列名, 详见函数 docstring。
"""
import numpy as np
import pandas as pd


def _build_time_axis(dates, t_num):
    """由「日期」+「时」构造逐槽时间戳(同 src/core_lp._build_time_axis, 本模块自包含故复制一份)。
    返回 (datetime Series, 每天槽数, 步长小时)。
    旧写法 日期 + 时×1小时 把 15min 槽序号 0~95 当小时, 溢出到后 3 天, 天数/步长/每天槽数全部算歪。
    「时」三种编码: ① 槽序号 → 时×每槽分钟; ② 小时+每小时重复行 → 时×60+小时内序号×每槽分钟; ③ 小数小时 → 时×60。
    """
    d = pd.to_datetime(dates).dt.normalize()
    t = pd.to_numeric(t_num, errors='coerce').astype(float)
    counts = d.value_counts()
    spd = int(counts.mode().iloc[0]) if len(counts) else 24
    if spd <= 0 or 1440 % spd != 0:
        spd = 24
    step_min = 1440 // spd
    if ((t % 1).abs() > 1e-9).any():
        off_min = t * 60.0
    elif spd > 24 and t.max() < 24:
        k = pd.Series(range(len(t)), index=t.index).groupby([d.values, t.values]).cumcount()
        off_min = t * 60.0 + k * step_min
    else:
        off_min = t * step_min
    return d + pd.to_timedelta(off_min, unit='m'), spd, 24.0 / spd


class DataError(ValueError):
    """用户数据本身的问题(同 src/core_lp.DataError, 本模块自包含故另定义一个)。
    run_from_json 捕获后只报中文说明、不打 traceback, 按 [PROGRESS] stage=error 上报。"""


def _excel_rows(pos, limit=5):
    """行位置(0 基) → 'Excel 第 1842~1848、3361 行 等'(同 src/core_lp._excel_rows)。+2 = 1 基 + 表头行。"""
    runs = []
    for p in np.asarray(pos, dtype=int):
        if runs and p == runs[-1][1] + 1:
            runs[-1][1] = p
        else:
            runs.append([p, p])
    txt = '、'.join(f'{a + 2}' if a == b else f'{a + 2}~{b + 2}' for a, b in runs[:limit])
    return f'Excel 第 {txt} 行{" 等" if len(runs) > limit else ""}'


def check_blank_cells(df, cols, label='标准数据', raw=None, shown=None):
    """数值列中间有空单元格(或非数字)就报错, 不替用户填 0(同 src/core_lp.check_blank_cells)。
    考核模块原来不崩, 但更糟: data_adapter 把实发/弃电/计划曲线的空格填 0、电价前值填充, 静默算出错的考核。
    raw: {列名: 转数字之前的原始列}, 区分「空」和「不是数字」; shown: {内部列名: 用户表头}。"""
    lines, total = [], 0
    for c in cols:
        if c not in df.columns:
            continue
        bad = pd.to_numeric(df[c], errors='coerce').isna().to_numpy()
        n = int(bad.sum())
        if not n:
            continue
        total += n
        name = (shown or {}).get(c, c)
        if n == len(bad):
            lines.append(f'  · 「{name}」整列为空 —— 用不到这一列就整列删掉, 否则请填满')
            continue
        msg = f'  · 「{name}」{n} 个: {_excel_rows(np.flatnonzero(bad))}'
        r = (raw or {}).get(c)
        r = df[c] if r is None else r.reindex(df.index)
        txt = r[bad & r.notna().to_numpy()]
        if len(txt):
            msg += f' (其中 {len(txt)} 个不是数字, 如 {str(txt.iloc[0])!r})'
        lines.append(msg)
    if lines:
        raise DataError(f'{label}有 {total} 个空单元格(或非数字), 模型不会替你填 0 —— 请补齐后再上传:\n'
                        + '\n'.join(lines))


def load_standard_data(file_or_path):
    """读取标准数据 sheet。返回 (df, days, actual, curt, theo)
    兼容: sheet 名 '标准数据' 或退回首个 sheet
          列名 '风光实发功率(kW)' 或 '光伏出力(kW)'/'出力(kW)'/'风光出力(kW)'/'光伏实发功率(kW)'
          缺 '风光理论功率(kW)' 时, theo = actual + curt
    """
    def _read(path_or_obj):
        try:
            return pd.read_excel(path_or_obj, sheet_name='标准数据', header=0)
        except (ValueError, KeyError):
            return pd.read_excel(path_or_obj, sheet_name=0, header=0)

    try:
        df = _read(file_or_path)
    except PermissionError:
        import shutil, tempfile, os as _os
        if isinstance(file_or_path, str):
            tmp = _os.path.join(tempfile.gettempdir(), '_temp_' + _os.path.basename(file_or_path))
            shutil.copy2(file_or_path, tmp)
            df = _read(tmp)
            try: _os.remove(tmp)
            except: pass
        else:
            raise
    # 列名归一: 兜底 str() — 有些 xlsx 表头单元格是纯数字, pandas 会读成 int
    df.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in df.columns]

    # 列别名归一: 统一到 '风光实发功率(kW)'
    _shown = {}                     # 内部列名 → 用户表头, 报错时报用户自己的列名
    if '风光实发功率(kW)' not in df.columns:
        for alias in ('光伏出力(kW)', '出力(kW)', '风光出力(kW)', '光伏实发功率(kW)'):
            if alias in df.columns:
                df = df.rename(columns={alias: '风光实发功率(kW)'})
                _shown['风光实发功率(kW)'] = alias
                break

    # 可选列: 超短期预测功率(kW)
    # 业务背景: 国网/调度对场站 D-1 报量 / D-0 超短期预测有考核, 储能可用来
    #   - 场站欠发 (实发 < 预测) → 中午放电拿"考核免罚"或"额外收益"
    #   - 场站超发 (实发 > 预测) → 充电相当于把"超发部分"吃下来, 成本接近 0
    # 此列**纯读入**, 当前不接 LP, 给后续策略迭代留接口.
    # 别名 → 归一到 '超短期预测功率(kW)'
    if '超短期预测功率(kW)' not in df.columns:
        for alias in ('超短期预测(kW)', '超短期出力(kW)', '超短期预测出力(kW)',
                      '超短期预测功率', '超短期预测出力', 'ultra_short_forecast_kw'):
            if alias in df.columns:
                df = df.rename(columns={alias: '超短期预测功率(kW)'})
                break

    _raw = {}                       # 转数字前的原值, 报错时区分「空」和「不是数字」
    for col in ['负荷(kW)', '弃电量(kW)', '风光实发功率(kW)', '风光理论功率(kW)',
                '超短期预测功率(kW)',
                '购电价(元/kWh)', '售电价(元/kWh)', '储能售电价(元/kWh)']:
        if col in df.columns:
            _raw[col] = df[col].copy()
            df[col] = pd.to_numeric(df[col], errors='coerce')

    # 末尾模板残留行(同 src/core_lp.load_standard_data): 删数据时只清了部分列 → 日期/时 读成 NaN → astype(int) 崩。
    #   只裁【末尾】连续缺时间戳的行; 中间缺时间戳说明数据断档, 静默删会让时序错位, 报出行号。
    import numpy as _np
    df['日期'] = pd.to_datetime(df['日期'], errors='coerce')
    _t_num = pd.to_numeric(df['时'], errors='coerce')
    _no_ts = (df['日期'].isna() | _t_num.isna()).to_numpy()
    if _no_ts.any():
        _ok = _np.flatnonzero(~_no_ts)
        if len(_ok) == 0:
            raise DataError('标准数据里没有任何带「日期」和「时」的有效行')
        _last = int(_ok[-1])
        _mid = _np.flatnonzero(_no_ts[:_last + 1])
        if len(_mid):
            _rows = '、'.join(str(int(i) + 2) for i in _mid[:5])       # +2 = Excel 行号(1 基, 含表头)
            raise DataError(f'标准数据中间有 {len(_mid)} 行缺「日期」或「时」(Excel 第 {_rows} 行'
                            f'{" 等" if len(_mid) > 5 else ""}), 其后还有正常数据 —— 请补齐或删掉这些行再上传')
        print(f'  [数据] 已裁掉末尾 {len(df) - (_last + 1)} 行无「日期/时」的模板残留行, 有效数据 {_last + 1} 行')
        df = df.iloc[:_last + 1].copy()
        _t_num = _t_num.iloc[:_last + 1]
    # 有日期/时、数值却留空的行一律报错(同 core_lp)。计划曲线/节点电价/厂用电两列由 data_adapter 按用到与否再查。
    check_blank_cells(df, ['风光实发功率(kW)', '弃电量(kW)', '风光理论功率(kW)',
                           '售电价(元/kWh)', '储能售电价(元/kWh)'], raw=_raw, shown=_shown)
    df['datetime'], _spd, _dt = _build_time_axis(df['日期'], _t_num)
    df['时']   = _t_num.astype(int)
    df['_ym'] = df['datetime'].dt.to_period('M')

    # PR-2 (2026-05-29): 通过唯一日期数推算 data_days, 兼容 1h / 30min / 15min
    # 旧版 days = len(df) / 24.0 仅在 1h 粒度下对; 15min 数据 (35040行) 会被算成 1460 天.
    # 天数 = 唯一日期数(不能数拼出来的时间戳, 15min 槽序号会溢出到后 3 天)
    days = float(df['日期'].dt.normalize().nunique())
    if days <= 0:
        days = max(1.0, len(df) / 24.0)
    # 步长 = 24h ÷ 每天槽数(众数), 与天数解耦
    df.attrs['dt_hours'] = round(_dt, 4) if len(df) > 0 else 1.0
    df.attrs['slots_per_day'] = _spd

    # 可选列诊断: 超短期预测功率(kW)
    if '超短期预测功率(kW)' in df.columns:
        s = df['超短期预测功率(kW)'].fillna(0)
        n_nonzero = int((s > 0).sum())
        df.attrs['has_ultra_short_forecast'] = True
        print(f"  [数据] 检测到可选列 '超短期预测功率(kW)': "
              f"非零行={n_nonzero}/{len(df)}, max={s.max():.0f}kW, mean={s.mean():.0f}kW")
    else:
        df.attrs['has_ultra_short_forecast'] = False

    # 弃电/出力/理论 都是 kW × dt 才是 kWh; 这里保持 kW-sum, 让 run_one_point 再 × DT
    actual = df['风光实发功率(kW)'].clip(lower=0).sum()
    curt   = df['弃电量(kW)'].clip(lower=0).sum()
    if '风光理论功率(kW)' in df.columns:
        theo = df['风光理论功率(kW)'].clip(lower=0).sum()
        ref  = (df['风光理论功率(kW)'] - df['风光实发功率(kW)']).clip(lower=0).sum()
        if abs(curt - ref) / max(curt, 1) > 0.05:
            df['弃电量(kW)'] = (df['风光理论功率(kW)'] - df['风光实发功率(kW)']).clip(lower=0)
            curt = df['弃电量(kW)'].sum()
    else:
        theo = actual + curt

    return df, days, actual, curt, theo
