# -*- coding: utf-8 -*-
"""数据加载: 价格矩阵 + 实时出清价 + 光伏时序

接口设计与 pipeline/green_direct/data.py 对齐，扩展支持本项目特有格式：
  河北南网_加系统运行费.xlsx  (sheet[0]=中长期, sheet[中长期加运行费]=LT+运行费)
  clearing.xlsx              (冀南实时出清价, 15min→1h 均值, 8760h)
  ninja_pv_*.csv             (renewables.ninja 光伏容量因子, 自动缩放等效利用小时)
"""
from pathlib import Path
import numpy as np
import pandas as pd

# 目标等效利用小时（本地实测）
DEFAULT_TARGET_PV_HOURS = 1350

# 月小时数
HOURS_PER_MONTH = [744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744]

# ── 价格矩阵加载 ──────────────────────────────────────────────────────────

def load_price_matrices(xlsx_path):
    """从 河北南网_加系统运行费.xlsx 加载两套 12×24 矩阵.

    Returns
    -------
    dict
        'lt'          : (12, 24) 中长期合同价（不含系统运行费），对应 pipeline sheet[0]
        'avoided_base': (12, 24) 中长期 + 系统运行费（不含上网线损），对应 '中长期加运行费' sheet
    """
    xl = pd.ExcelFile(xlsx_path)
    lt           = pd.read_excel(xl, sheet_name=0, header=None).iloc[1:, 1:].astype(float).values
    avoided_base = pd.read_excel(xl, sheet_name='中长期加运行费', header=None).iloc[1:, 1:].astype(float).values
    assert lt.shape == (12, 24) and avoided_base.shape == (12, 24), "价格矩阵形状必须为 (12, 24)"
    return {'lt': lt, 'avoided_base': avoided_base}


def expand_to_8760(matrix_12x24, months_0idx, hours):
    """将 12×24 矩阵按 (month_0idx, hour) 展开为 8760h 数组.

    与 pipeline/data.py::expand_to_8760 等价，接口略有不同（接受 numpy 索引而非 times）。
    """
    return matrix_12x24[months_0idx, hours]


def build_avoided_8760(price_matrices, months_0idx, hours, line_loss_rate=0.0164):
    """构建 8760h 避免成本向量 P_avoided = LT + 系统运行费 + 上网线损.

    Parameters
    ----------
    price_matrices : dict  (load_price_matrices 输出)
    months_0idx    : (8760,) 0-indexed 月份
    hours          : (8760,) 小时 0-23
    line_loss_rate : 上网线损率（默认 0.0164）

    Returns
    -------
    avoided_base_8760 : (8760,) 不含线损
    avoided_8760      : (8760,) 含线损 = P_avoided（1192号文完整避免成本）
    """
    avoided_base = expand_to_8760(price_matrices['avoided_base'], months_0idx, hours)
    return avoided_base, avoided_base + line_loss_rate


# ── 实时出清价 ────────────────────────────────────────────────────────────

def load_clearing_lookup(clearing_path):
    """从 clearing.xlsx 读取冀南实时出清价，返回 {(month, day, hour): price} 查找表.

    数据覆盖 2025-03 ~ 2026-02，15min → 小时均值。
    """
    xl   = pd.ExcelFile(clearing_path)
    _col = ['date', 'time_str', 'slot', 'slot2', 'da_mwh', 'rt_mwh', 'rt_kwh']

    def _parse_sheet(xl, sheet_name, year_filter=None, month_filter=None):
        df = pd.read_excel(xl, sheet_name=sheet_name, header=0)
        df.columns = _col + [f'x{i}' for i in range(len(df.columns) - 7)]
        df['rt_v'] = pd.to_numeric(df['rt_kwh'], errors='coerce')
        df['date'] = pd.to_datetime(df['date'])
        df['hour'] = pd.to_datetime(df['time_str'].astype(str),
                                    format='%H:%M:%S', errors='coerce').dt.hour
        mask = pd.Series([True] * len(df))
        if year_filter:
            mask &= df['date'].dt.year == year_filter
        if month_filter:
            mask &= df['date'].dt.month.isin(month_filter)
        return df[mask][['date', 'hour', 'rt_v']]

    jf26 = _parse_sheet(xl, '2026年',    month_filter=[1, 2])
    md25 = _parse_sheet(xl, '2503-2603', year_filter=2025,
                        month_filter=list(range(3, 13)))

    raw    = pd.concat([jf26, md25], ignore_index=True)
    hourly = raw.groupby(['date', 'hour'])['rt_v'].mean().reset_index()
    hourly['month'] = hourly['date'].dt.month
    hourly['day']   = hourly['date'].dt.day
    return hourly.set_index(['month', 'day', 'hour'])['rt_v'].to_dict()


def build_spot_8760(clearing_lookup, months1_idx, days, hours):
    """将 clearing lookup 展开为 8760h 数组（1-indexed 月份）."""
    return np.array(
        [clearing_lookup[(m, d, h)] for m, d, h in zip(months1_idx, days, hours)],
        dtype=float
    )


# ── 光伏时序 ──────────────────────────────────────────────────────────────

def load_pv_timeseries(csv_path, target_hours=DEFAULT_TARGET_PV_HOURS):
    """加载 renewables.ninja 光伏容量因子 CSV，缩放到目标等效利用小时.

    Returns
    -------
    pv_raw  : DataFrame (含 local_time, electricity 列, 8760 行)
    pv_cf   : (8760,) 缩放后容量因子
    scale   : 缩放系数
    """
    df = pd.read_csv(csv_path, comment='#')
    df['local_time'] = pd.to_datetime(df['local_time'])
    df = df.sort_values('local_time').reset_index(drop=True)
    assert len(df) == 8760, f"PV CSV 应为 8760 行，实际 {len(df)} 行"
    raw_hours = float(df['electricity'].sum())
    scale     = target_hours / raw_hours
    pv_cf     = df['electricity'].values * scale
    print(f'  PV等效小时: {raw_hours:.0f}h → {target_hours}h  (缩放系数={scale:.4f})')
    return df, pv_cf, scale


def time_indices(pv_raw):
    """从 pv_raw DataFrame 提取时间索引数组.

    Returns
    -------
    dict
        'hours'      : (8760,) 小时 0-23
        'months_0'   : (8760,) 月份 0-indexed（矩阵行索引）
        'months_1'   : (8760,) 月份 1-indexed（clearing lookup 键）
        'days'       : (8760,) 日 1-31
    """
    t = pv_raw['local_time']
    return {
        'hours':    t.dt.hour.values,
        'months_0': (t.dt.month.values - 1),
        'months_1': t.dt.month.values,
        'days':     t.dt.day.values,
    }


# ── 负荷构建 ──────────────────────────────────────────────────────────────

def build_monthly_flat_load(monthly_kwh, hours_per_month=None):
    """将月度电量扩展为逐时 8760h 平坦负荷 (kW).

    与 pipeline/data.py::load_load_weight 不同：直接返回 8760h 功率数组，
    而非 12×24 加权矩阵（因为我们的负荷模式为月均值恒定）。
    """
    hpm = hours_per_month or HOURS_PER_MONTH
    arr = []
    for kwh, hrs in zip(monthly_kwh, hpm):
        arr.extend([kwh / hrs] * hrs)
    return np.array(arr, dtype=float)


# ── 标准输入 CSV 加载 ─────────────────────────────────────────────────────

STANDARD_INPUT_COLUMNS = [
    'datetime', 'load_kw', 'wind_cf', 'pv_cf',
    'grid_price', 'spot_price', 'green_price', 'transformer_kva',
]


def load_standard_input_csv(csv_path):
    """加载绿电直连标准输入 CSV.

    CSV 格式: 8760 行 × 多列:
        datetime, load_kw, wind_cf, pv_cf,
        grid_price, spot_price, green_price, transformer_kva, grid_limit
        右侧可能包含配置参数对。

    Returns
    -------
    dict
        'load_8760'         : (8760,) 逐时负荷功率 (kW)
        'pv_cf'             : (8760,) 光伏容量因子 (0-1)
        'wind_cf'           : (8760,) 风电容量因子 (0-1), 可能全零
        'grid_price'        : (8760,) 购电价/结算电价 (元/kWh)
        'spot_price'        : (8760,) 现货售电价 (元/kWh)
        'green_price'       : (8760,) 绿电价格/代理购电价 (元/kWh)
        'grid_limit_kw'     : (8760,) 电网限额 (kW) 或 None
        'transformer_kva'   : float   变压器容量 (kVA), 取首行值
        'pv_times'          : DatetimeIndex (8760,) 时间索引
        'config_updates'    : dict    右侧列解析出来的参数更新
    """
    try:
        df = pd.read_csv(csv_path, comment='#')
    except UnicodeDecodeError:
        df = pd.read_csv(csv_path, comment='#', encoding='gbk')
    n = len(df)
    if n != 8760:
        raise ValueError(f"标准输入 CSV 必须为 8760 行, 实际 {n} 行")

    # 列名模糊匹配 (兼容中英文)
    col_map = {}
    alias_map = {
        'datetime':        ['datetime', '时间', 'time', 'Datetime', 'Time'],
        'load_kw':         ['load_kw', '负荷(kW)', '负荷', 'Load_kW', '用电负荷'],
        'wind_cf':         ['wind_cf', '风电容量因子', 'Wind_CF', '风电CF', '风电出力'],
        'pv_cf':           ['pv_cf', '光伏容量因子', 'PV_CF', '光伏CF', '光伏出力'],
        'grid_price':      ['grid_price', '购电价', '结算电价', 'Price_Sell',
                            '电网购电价(元/kWh)', '负荷下网电价'],
        'spot_price':      ['spot_price', '现货价', '现货售电价', 'Spot_Price', 'Grid_Price',
                            '现货售电价(元/kWh)', '节点电价'],
        'green_price':     ['green_price', '绿电价格', '代理购电价', 'Green_Price',
                            '代理购电价(元/kWh)', '绿电直供价'],
        'transformer_kva': ['transformer_kva', '变压器容量', 'Transformer_kVA',
                            '变压器容量(kVA)'],
        'grid_limit':      ['grid_limit', 'Grid_Limit_kW', '电网限额(kW)', '上网限制'],
    }
    for field, aliases in alias_map.items():
        for alias in aliases:
            for col in df.columns:
                if col.strip() == alias:
                    col_map[field] = col
                    break
            if field in col_map:
                break

    def _get(field, default=None):
        c = col_map.get(field)
        if c and c in df.columns:
            return df[c].values.astype(float)
        if default is not None:
            return np.full(n, default, dtype=float)
        raise ValueError(f"标准输入 CSV 缺少必要列 '{field}'")

    load_8760   = _get('load_kw')
    pv_cf       = np.nan_to_num(_get('pv_cf', 0.0), nan=0.0).clip(0)
    wind_cf     = np.nan_to_num(_get('wind_cf', 0.0), nan=0.0).clip(0)
    grid_price  = _get('grid_price', 0.4074)
    spot_price  = _get('spot_price', 0.365)

    # green_price: 若缺省，则复制 grid_price
    if 'green_price' in col_map:
        green_price = _get('green_price')
    else:
        green_price = grid_price

    # grid_limit_kw
    grid_limit_kw = None
    if 'grid_limit' in col_map:
        grid_limit_kw = _get('grid_limit')

    # transformer_kva: 取首行非 NaN 值
    tx_col = col_map.get('transformer_kva')
    if tx_col and tx_col in df.columns:
        tx_vals = df[tx_col].dropna()
        transformer_kva = float(tx_vals.iloc[0]) if len(tx_vals) > 0 else 8000.0
    else:
        transformer_kva = 8000.0

    # 解析时间
    time_col = col_map.get('datetime')
    if time_col and time_col in df.columns:
        pv_times = pd.to_datetime(df[time_col])
    else:
        pv_times = pd.date_range('2025-01-01', periods=8760, freq='h')

    # 提取参数 (右侧两列，通常是倒数第二列和最后一列)
    config_updates = {}
    if len(df.columns) >= 2:
        col_key = df.columns[-2]
        col_val = df.columns[-1]
        params = {}
        # 将列头也作为键值对参数
        try:
            params[str(col_key).strip()] = float(col_val)
        except (ValueError, TypeError):
            pass
        # 遍历各行提取参数
        for k, v in zip(df[col_key], df[col_val]):
            if pd.notna(k) and pd.notna(v):
                k_str = str(k).strip()
                try:
                    params[k_str] = float(v)
                except (ValueError, TypeError):
                    params[k_str] = v

        # 映射到标准配置参数
        param_map = {
            'PV_bound':        'pv_max_kw',
            '光伏上限':        'pv_max_kw',
            'PV_bound_min':    'pv_min_kw',
            '光伏下限':        'pv_min_kw',
            '光伏下界':        'pv_min_kw',
            'BESS_bound':      'batt_max_kwh',
            '储能上限':        'batt_max_kwh',
            'BESS_bound_min':  'batt_min_kwh',
            '储能下限':        'batt_min_kwh',
            '储能下界':        'batt_min_kwh',
            'Wind_bound':      'wind_max_kw',
            '风电上限':        'wind_max_kw',
            'Wind_bound_min':  'wind_min_kw',
            '风电下限':        'wind_min_kw',
            '风电下界':        'wind_min_kw',
            'PV_cost':         'pv_cost_per_kw',
            '光伏成本':        'pv_cost_per_kw',
            'BESS_cost':       'storage_cost_per_kwh',
            '储能成本':        'storage_cost_per_kwh',
            'Wind_cost':       'wind_cost_per_kw',
            '风电成本':        'wind_cost_per_kw',
            'transformer_kva': 'transformer_kva',
            'Transformer_kVA': 'transformer_kva',
            '变压器容量':      'transformer_kva',
            'other_capex_wan': 'other_capex_wan',
            '其他投资':        'other_capex_wan',
            '其它投资':        'other_capex_wan',
            'other_investment': 'other_capex_wan',
        }
        for csv_k, config_k in param_map.items():
            if csv_k in params:
                config_updates[config_k] = params[csv_k]

        # BESS_C / 储能效率 换算为 batt_duration_h
        c_rate = None
        for csv_c_key in ('BESS_C', '储能效率', '储能C值'):
            if csv_c_key in params:
                c_rate = params[csv_c_key]
                break
        if c_rate is not None:
            if isinstance(c_rate, (int, float)) and c_rate > 0:
                config_updates['batt_duration_h'] = round(1.0 / c_rate, 4)

    # 如果 config_updates 里有覆盖 transformer_kva，则以覆盖后的为准
    if 'transformer_kva' in config_updates:
        transformer_kva = float(config_updates['transformer_kva'])

    # 自动保障变压器容量不低于最大负荷，防止 LP 求解 infeasible
    peak_load = np.max(load_8760)
    if transformer_kva < peak_load:
        transformer_kva = float(peak_load)
        config_updates['transformer_kva'] = transformer_kva

    return {
        'load_8760':       load_8760,
        'pv_cf':           pv_cf,
        'wind_cf':         wind_cf,
        'grid_price':      grid_price,
        'spot_price':      spot_price,
        'green_price':     green_price,
        'grid_limit_kw':   grid_limit_kw,
        'transformer_kva': transformer_kva,
        'pv_times':        pv_times,
        'config_updates':  config_updates,
    }


def build_load_8760(config, hours_per_month=None):
    """从 config 构建 8760h 负荷曲线，按优先级:

    1. config['load_8760']       — 直接传入 numpy 数组 (最高优先级)
    2. config['load_csv_path']   — 从 CSV 读取逐时负荷列
    3. config['monthly_kwh']     — 旧路径: 月内平坦

    Returns
    -------
    load_8760 : (8760,) numpy 数组, 单位 kW
    """
    # 优先级 1: 直接传入数组
    if config.get('load_8760') is not None:
        arr = np.asarray(config['load_8760'], dtype=float)
        assert len(arr) == 8760, f"load_8760 长度必须为 8760, 实际 {len(arr)}"
        print(f'  [负荷] 使用外部传入数组  年总={arr.sum()/1e6:.2f} GWh  '
              f'峰值={arr.max():.0f} kW')
        return arr

    # 优先级 2: CSV 文件 (仅读负荷列)
    load_csv = config.get('load_csv_path')
    if load_csv:
        from pathlib import Path
        p = Path(load_csv)
        if p.exists():
            try:
                df = pd.read_csv(p, comment='#')
            except UnicodeDecodeError:
                df = pd.read_csv(p, comment='#', encoding='gbk')
            # 尝试找负荷列
            load_col = None
            for c in df.columns:
                if c.strip() in ('load_kw', '负荷(kW)', '负荷', 'Load_kW', '用电负荷'):
                    load_col = c
                    break
            if load_col:
                arr = df[load_col].values.astype(float)[:8760]
                if len(arr) == 8760:
                    print(f'  [负荷] 从 CSV 加载: {p.name}  年总={arr.sum()/1e6:.2f} GWh  '
                          f'峰值={arr.max():.0f} kW')
                    return arr
                print(f'  [负荷] CSV {p.name} 行数={len(arr)}, 期望 8760, 跳过')
            else:
                print(f'  [负荷] CSV {p.name} 无负荷列, 跳过')
        else:
            print(f'  [负荷] CSV 文件不存在: {load_csv}, 跳过')

    # 优先级 3: 月度电量 (旧路径)
    monthly_kwh = config.get('monthly_kwh')
    if monthly_kwh:
        arr = build_monthly_flat_load(monthly_kwh, hours_per_month)
        print(f'  [负荷] 月度电量 → 月内平坦  年总={arr.sum()/1e6:.2f} GWh  '
              f'峰值={arr.max():.0f} kW')
        return arr

    raise ValueError(
        "CONFIG 缺少负荷数据。请提供以下任一:\n"
        "  A) config['load_8760']:    8760h numpy 数组\n"
        "  B) config['load_csv_path']: 含 load_kw 列的 CSV\n"
        "  C) config['monthly_kwh']:  12 个月用电量列表"
    )


def monthly_kwh_from_8760(load_8760, hours_per_month=None):
    """从 8760h 负荷曲线按月聚合出月度电量 (kWh).

    用于下游 compute_user_price_breakdown() 等需要 monthly_kwh 的函数。

    Returns
    -------
    list[float]  12 个月的电量 (kWh), 与 HOURS_PER_MONTH 一致
    """
    hpm = hours_per_month or HOURS_PER_MONTH
    result = []
    offset = 0
    for hrs in hpm:
        month_kwh = float(load_8760[offset:offset + hrs].sum())
        result.append(month_kwh)
        offset += hrs
    return result


def summarize_prices(price_matrices, spot_8760, avoided_8760):
    """打印价格向量摘要（对标 pipeline/data.py::summarize_prices）."""
    lt_8760 = price_matrices['lt']
    print(f'  中长期合同价:                    均={lt_8760.mean():.4f}')
    print(f'  中长期+系统运行费（基础避免成本）: 均={price_matrices["avoided_base"].mean():.4f}')
    print(f'  替代电价（含线损）:              均={avoided_8760.mean():.4f}  '
          f'min={avoided_8760.min():.4f}  max={avoided_8760.max():.4f}')
    print(f'  实时出清价:                      均={spot_8760.mean():.4f}  '
          f'std={spot_8760.std():.4f}')


# ── renewables.ninja 一键拉取 ────────────────────────────────────────────────

def load_pv_from_config(config: dict) -> tuple:
    """
    根据 CONFIG 字典自动选择 PV 出力数据来源，按优先级：

      1. config['pv_cf_8760']  — 直接传入的 numpy 数组（最高优先级）
      2. config['pv_csv_path'] — 本地 CSV 文件（renewables.ninja 手动下载）
      3. ninja API 自动下载    — 需要 ninja_api_token + 省市信息（或 latitude/longitude）

    Args:
        config: CONFIG 字典（参见 config_template.py）

    Returns:
        (pv_cf_8760, lat, lon, raw_hours, final_hours)
          pv_cf_8760:  shape=(8760,) 容量因子数组（已缩放）
          lat, lon:    实际使用的坐标（来自 config 或地理查表）
          raw_hours:   ninja 原始等效利用小时（CSV/array 模式下为 None）
          final_hours: 最终等效利用小时数
    """
    target_hours = config.get('pv_target_hours', DEFAULT_TARGET_PV_HOURS)

    # 优先级 1：直接传入 numpy 数组
    if config.get('pv_cf_8760') is not None:
        cf = np.asarray(config['pv_cf_8760'], dtype=float)
        assert len(cf) == 8760, f"pv_cf_8760 长度必须为 8760，实际 {len(cf)}"
        actual = float(cf.sum())
        print(f'  [PV] 使用外部传入数组  等效利用小时={actual:.0f}h')
        lat = config.get('latitude')
        lon = config.get('longitude')
        return cf, lat, lon, actual, actual

    # 优先级 2：本地 CSV
    if config.get('pv_csv_path') is not None:
        csv_path = config['pv_csv_path']
        print(f'  [PV] 加载本地 CSV: {csv_path}')
        _, cf, _ = load_pv_timeseries(csv_path, target_hours=target_hours)
        lat = config.get('latitude')
        lon = config.get('longitude')
        return cf, lat, lon, None, float(cf.sum())

    # 优先级 3：ninja API 自动下载 (或本地 ninja_cache 命中)
    # token 优先级: config 显式 > NINJA_API_TOKEN 环境变量 > 空 (走本地 cache 或报错)
    import os
    token = (config.get('ninja_api_token') or
             os.environ.get('NINJA_API_TOKEN', '') or '')

    # ── 即使没有 token, 也先看本地 .ninja_cache 是否有匹配的缓存 ──
    if not token:
        from .ninja import _CACHE_DIR
        import hashlib as _h
        # 复算 cache_key (跟 ninja.fetch_pv_cf 一样的算法)
        _lat = config.get('latitude')
        _lon = config.get('longitude')
        if _lat is None or _lon is None:
            from .geo import get_latlon
            _lat, _lon = get_latlon(config.get('province',''), config.get('city',''))
        if _lat is not None and _lon is not None:
            year = config.get('ninja_year', 2019)
            tilt = config.get('ninja_tilt', 35)
            azim = config.get('ninja_azim', 180)
            sloss = config.get('ninja_system_loss', 0.10)
            key = _h.md5(f"{_lat:.4f}_{_lon:.4f}_{year}_{tilt}_{azim}_{sloss:.3f}".encode()).hexdigest()[:12]
            if (_CACHE_DIR / f'pv_{key}.json').exists():
                print(f'  [ninja] 无 token, 但本地 cache 命中 (pv_{key}.json) → 继续')
                # fall through 走 ninja 路径, fetch_pv_cf 内部 cache hit 不要 token
            else:
                raise ValueError(
                    "PV 出力数据未配置。请选择以下任一方式：\n"
                    "  A) 设置 config['pv_cf_8760'] 传入 numpy 数组\n"
                    "  B) 设置 config['pv_csv_path'] 指向本地 CSV 文件\n"
                    "  C) 设置 config['ninja_api_token'] 启用 API 自动下载\n"
                    f"  (本地 .ninja_cache 未命中 lat={_lat:.4f} lon={_lon:.4f} year={year})\n"
                    "  ninja Token 获取：https://www.renewables.ninja/"
                )
        else:
            raise ValueError(
                "PV 出力数据未配置, 且无 latitude/longitude 也无省市可查表"
            )

    from .ninja import get_pv_cf_by_location

    # 坐标：优先用 config 中手动指定的经纬度
    lat = config.get('latitude')
    lon = config.get('longitude')
    province = config.get('province', '')
    city     = config.get('city', '')

    if lat is None or lon is None:
        # 通过省市查表
        from .geo import get_latlon
        lat, lon = get_latlon(province, city)
        if lat is None:
            raise ValueError(
                f"无法确定坐标：province='{province}', city='{city}'。"
                "请在 config 中手动设置 latitude / longitude。"
            )

    cf, lat, lon = get_pv_cf_by_location(
        province     = province,
        city         = city,
        target_hours = target_hours,
        year         = config.get('ninja_year',        2019),
        tilt         = config.get('ninja_tilt',        35),
        azim         = config.get('ninja_azim',        180),
        system_loss  = config.get('ninja_system_loss', 0.10),
        token        = token,
        use_cache    = True,
    )
    raw_hours   = float(cf.sum())   # 缩放后即为 target_hours
    final_hours = target_hours
    return cf, lat, lon, raw_hours, final_hours
