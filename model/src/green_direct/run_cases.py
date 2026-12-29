# -*- coding: utf-8 -*-
"""绿电直连定容优化 · 主运行入口

用法（Python）:
    from model_package.run_cases import run_from_config
    from model_package.config_example import CONFIG
    results = run_from_config(CONFIG)

命令行:
    python run_cases.py config_example.py

模式说明
────────
  定容模式（LP）  pv_fixed_kw=None  → LP 自动优化光伏 / 储能装机
  仿真模式（Sim） pv_fixed_kw=X     → 固定光伏容量，直接仿真出力曲线
                  batt_fixed_kwh=Y  → 同时固定储能容量（可选）

输出
────
  {output_dir}/
    {project}_业主自投.xlsx          业主自投汇总表
    {project}_售电合同.xlsx          售电合同汇总表
    {project}_报告.html              HTML 综合报告
"""

import sys
import pickle
import hashlib
import os
from pathlib import Path

import numpy as np
import pandas as pd

# ── 包路径 ───────────────────────────────────────────────────────────────────
_PKG = Path(__file__).parent
sys.path.insert(0, str(_PKG))

from core import data as _data
from core import lp as _lp
from core import pgrid as _pgrid
from core.finance import (
    crf as _crf,
    compute_irr,
    static_payback,
    compute_lcoe,
    compute_user_price_breakdown,
)

HOURS_PER_MONTH = [744, 672, 744, 720, 744, 720, 744, 744, 720, 744, 720, 744]


# ══════════════════════════════════════════════════════════════════════════════
# 1. 数据准备
# ══════════════════════════════════════════════════════════════════════════════

def _load_prices(config: dict, months_0idx: np.ndarray, hours: np.ndarray,
                 months_1idx: np.ndarray, days: np.ndarray) -> dict:
    """从 config 加载并展开中长期 / 现货 / 替代电价向量（8760h）。"""

    # ── 中长期价格矩阵 ─────────────────────────────────────────────────────
    lt_8760 = None
    avoided_base_8760 = None
    avg_lt = config.get('avg_lt_proxy')

    lt_path = config.get('lt_xlsx_path')
    if lt_path and Path(lt_path).exists():
        try:
            pm = _data.load_price_matrices(lt_path)
            lt_8760 = _data.expand_to_8760(pm['lt'], months_0idx, hours)
            avoided_base_8760 = _data.expand_to_8760(pm['avoided_base'], months_0idx, hours)
            if avg_lt is None:
                avg_lt = float(lt_8760.mean())
            print(f'  [中长期] 加载 {Path(lt_path).name}  均值={lt_8760.mean():.4f} 元/kWh')
        except Exception as e:
            print(f'  [中长期] 加载失败（{e}），改用常数均值')

    if lt_8760 is None:
        if avg_lt is None:
            avg_lt = 0.3728
            print(f'  [中长期] 无价格文件，使用默认均值 {avg_lt} 元/kWh')
        else:
            print(f'  [中长期] 使用配置均值 {avg_lt} 元/kWh')
        lt_8760 = np.full(8760, avg_lt, dtype=float)
        sys_op = config.get('sys_op_fee', 0.035)
        avoided_base_8760 = lt_8760 + sys_op

    # ── 现货价格 ───────────────────────────────────────────────────────────
    spot_8760 = config.get('spot_8760')
    avg_spot  = config.get('avg_spot')

    if spot_8760 is not None:
        spot_8760 = np.asarray(spot_8760, dtype=float)
        if avg_spot is None:
            avg_spot = float(spot_8760.mean())
        print(f'  [现货] 使用外部数组  均值={avg_spot:.4f} 元/kWh')
    else:
        clr_path = config.get('clearing_xlsx_path')
        if clr_path and Path(clr_path).exists():
            try:
                lookup = _data.load_clearing_lookup(clr_path)
                spot_8760 = _data.build_spot_8760(lookup, months_1idx, days, hours)
                if avg_spot is None:
                    avg_spot = float(spot_8760.mean())
                print(f'  [现货] 加载 {Path(clr_path).name}  均值={avg_spot:.4f} 元/kWh')
            except Exception as e:
                print(f'  [现货] 加载失败（{e}），改用常数均值')

        if spot_8760 is None:
            if avg_spot is None:
                avg_spot = 0.365
                print(f'  [现货] 使用默认均值 {avg_spot} 元/kWh')
            else:
                print(f'  [现货] 使用配置均值 {avg_spot} 元/kWh')
            spot_8760 = np.full(8760, avg_spot, dtype=float)

    # ── 替代电价（业主侧完整可避免成本，作为 LP 收益信号）─────────────────
    line_loss_rate = config.get('line_loss_rate', 0.0164)
    avoided_8760 = avoided_base_8760 + line_loss_rate

    print(f'  [替代电价] 均值={avoided_8760.mean():.4f} 元/kWh  '
          f'(=中长期+系统运行费+线损={avg_lt:.4f}+'
          f'{config.get("sys_op_fee", 0.035):.4f}+{line_loss_rate:.4f})')

    return {
        'lt_8760':           lt_8760,
        'spot_8760':         spot_8760,
        'avoided_base_8760': avoided_base_8760,
        'avoided_8760':      avoided_8760,
        'avg_lt':            avg_lt,
        'avg_spot':          avg_spot,
    }


# ══════════════════════════════════════════════════════════════════════════════
# 1b. 风电出力曲线加载 (修 Bug 1)
# ══════════════════════════════════════════════════════════════════════════════

def _load_wind_cf(config: dict, pv_times) -> np.ndarray:
    """加载风电容量因子 8760 序列.

    优先级:
      1. config['wind_cf_8760']: numpy 数组 (8760)
      2. config['wind_data_file']: CSV/xlsx, 第二列为容量因子
      3. ninja API: 自动按 lat/lon 拉 (need NINJA_API_TOKEN)
      4. 都没有 → 返回全 0 (风电相当于禁用)

    缩放到 config['wind_target_hours'] (默认 2200 h/yr).
    """
    import pandas as pd
    n = len(pv_times)
    raw = None

    # 1. 显式数组
    if config.get('wind_cf_8760') is not None:
        raw = np.asarray(config['wind_cf_8760'], dtype=float)[:n]

    # 2. 本地文件
    if raw is None and config.get('wind_data_file'):
        fn = config['wind_data_file']
        # API 把文件名 → 绝对路径; 兜底相对 data/
        if not os.path.isabs(fn):
            for base in (os.environ.get('DATA_DIR'),
                         str(Path(__file__).resolve().parents[2] / 'data')):
                if base and os.path.exists(os.path.join(base, fn)):
                    fn = os.path.join(base, fn); break
        try:
            df = (pd.read_csv(fn) if fn.endswith('.csv')
                   else pd.read_excel(fn))
            # 取最后一列数值列
            num_cols = [c for c in df.columns
                         if pd.api.types.is_numeric_dtype(df[c])]
            if num_cols:
                raw = df[num_cols[-1]].values[:n].astype(float)
                print(f'  [wind] 从文件读取: {os.path.basename(fn)} '
                      f'({len(raw)} 行)')
        except Exception as e:
            print(f'  [wind] 读取 {fn} 失败: {e}')

    # 3. ninja API 拉风电
    if raw is None:
        token = (config.get('ninja_api_token')
                  or os.environ.get('NINJA_API_TOKEN', ''))
        if token:
            try:
                lat = config.get('latitude')
                lon = config.get('longitude')
                if lat is None or lon is None:
                    from core.geo import CITY_LATLON
                    prov = config.get('province'); city = config.get('city')
                    if prov in CITY_LATLON and city in CITY_LATLON[prov]:
                        lat, lon = CITY_LATLON[prov][city]
                if lat is not None and lon is not None:
                    raw = _ninja_fetch_wind(lat, lon, token,
                                             year=config.get('ninja_year', 2019))
                    print(f'  [wind] ninja API 拉成功: lat={lat} lon={lon}')
            except Exception as e:
                print(f'  [wind] ninja API 拉失败: {e}')

    if raw is None or np.all(raw == 0):
        return None

    raw = np.nan_to_num(raw, nan=0.0).clip(0)
    # 缩放到目标小时
    target_h = float(config.get('wind_target_hours', 2200))
    cur_h = float(raw.sum())
    if cur_h > 0 and abs(cur_h - target_h) > 1:
        raw = raw * (target_h / cur_h)
        # 截顶 1.0
        raw = np.minimum(raw, 1.0)
    return raw


def _ninja_fetch_wind(lat, lon, token, year=2019):
    """从 renewables.ninja 拉风电小时容量因子."""
    import requests
    url = 'https://www.renewables.ninja/api/data/wind'
    headers = {'Authorization': f'Token {token}'}
    params = {
        'lat': lat, 'lon': lon,
        'date_from': f'{year}-01-01', 'date_to': f'{year}-12-31',
        'capacity': 1.0, 'height': 100, 'turbine': 'Vestas V90 2000',
        'format': 'csv',
    }
    r = requests.get(url, headers=headers, params=params, timeout=60)
    r.raise_for_status()
    from io import StringIO
    df = pd.read_csv(StringIO(r.text), skiprows=3)
    return df['electricity'].values.astype(float)


# ══════════════════════════════════════════════════════════════════════════════
# 2. LP 参数 & 容量配置
# ══════════════════════════════════════════════════════════════════════════════

def _build_lp_params(config: dict) -> dict:
    """从 CONFIG 提取 LP 覆盖参数。"""
    return {
        'costs':              config.get('pv_cost_per_kw',      2800),
        'costb':              config.get('storage_cost_per_kwh',  700),
        'costw':              config.get('wind_cost_per_kw',    6000),  # 修 Bug 1.5: 之前丢这一行
        'om_rate':            config.get('om_rate',              0.02),
        'discount_rate':      config.get('discount_rate',        0.06),
        'project_years':      config.get('project_years',          15),
        'storage_eff':        config.get('storage_eff',          0.92),
        'DOD':                config.get('dod',                  0.95),
        'absorption_ratio':   config.get('absorption_ratio',     0.60),
        'TARGET_GREEN_RATIO': config.get('green_ratio',          0.35),
        'EXPORT_LIMIT_RATIO': config.get('export_limit',         0.20),
        'life_pv':            config.get('pv_life_years',          20),
        'life_batt':          config.get('batt_life_years',        12),
        'life_wind':          config.get('wind_life_years',        20),
        # 放电率 C = 1 / 时长（4h 电池 → 0.25C）
        'discharge_limit':    1.0 / config.get('batt_duration_h', 4.0),
        # 费率已内嵌进价格向量，不在 LP 内重复叠加
        'SYS_OP_RATE':    0.0,
        'LINE_LOSS_RATE': 0.0,
        'CAP_DEMAND_RATE': 0.0,
        'CAP_FIXED_RATE':  0.0,
        'other_capex_wan':    config.get('other_capex_wan',      0.0),
        'forbid_night_grid_charge': config.get('forbid_night_grid_charge', False),
        'night_hours':        config.get('night_hours', [22, 23, 0, 1, 2, 3, 4, 5, 6, 7]),
    }


def _make_ac(config: dict, pv_fixed_kw, batt_fixed_kwh, pv_only: bool) -> dict:
    """
    构造 assets_config。

    定容模式（pv_fixed_kw=None）：min=0, max=上限，LP 自由优化
    仿真模式（pv_fixed_kw=X）：min=max=X，固定容量
    风电同理: wind_fixed_kw=None 走 wind_max_kw 上限优化;
              wind_fixed_kw=0   禁风电 (默认无风电场景);
              wind_fixed_kw>0   固定风电装机
    """
    pv_min   = config.get('pv_min_kw', 0) or 0
    pv_max   = config.get('pv_max_kw', 100_000)
    batt_min = config.get('batt_min_kwh', 0) or 0
    batt_max = config.get('batt_max_kwh') or 1e9
    wind_min = config.get('wind_min_kw', 0) or 0
    wind_max = config.get('wind_max_kw', 0) or 0
    wind_fixed_kw = config.get('wind_fixed_kw')

    if pv_fixed_kw is not None:
        pv_cfg = {'min': float(pv_fixed_kw), 'max': float(pv_fixed_kw)}
    else:
        pv_cfg = {'min': float(pv_min), 'max': pv_max}

    # 储能: pv_only=True 时 (case 0 "纯光伏" 基线) 一律 batt=0,
    # 不论 batt_fixed_kwh 给没给 (修 Bug 2: case 0 与 case 1 之前装机相同)
    if pv_only:
        batt_cfg = {'min': 0, 'max': 0}
    elif batt_fixed_kwh is not None:
        batt_cfg = {'min': float(batt_fixed_kwh), 'max': float(batt_fixed_kwh)}
    else:
        batt_cfg = {'min': float(batt_min), 'max': batt_max}

    if wind_fixed_kw is not None:
        wind_cfg = {'min': float(wind_fixed_kw), 'max': float(wind_fixed_kw)}
    else:
        wind_cfg = {'min': float(wind_min), 'max': float(wind_max)}

    return {
        'wind': wind_cfg,
        'pv':   pv_cfg,
        'batt': batt_cfg,
    }


# ══════════════════════════════════════════════════════════════════════════════
# 3. 缓存工具
# ══════════════════════════════════════════════════════════════════════════════

def _cache_key(*args) -> str:
    return hashlib.md5(pickle.dumps(args)).hexdigest()[:12]


def _load_or_run(cache_path: Path, fn):
    if cache_path.exists():
        with open(cache_path, 'rb') as f:
            return pickle.load(f)
    result = fn()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cache_path, 'wb') as f:
        pickle.dump(result, f)
    return result


def _solve_one_job(args):
    """模块级 worker (能 pickle) — 子进程跑单个 LP."""
    import time as _t
    from core import lp as _lp_inner
    lp_params, j_payload, transformer_kva = args
    t0 = _t.time()
    res = _load_or_run(
        Path(j_payload['cache']),
        lambda: _lp_inner.run_lp(
            lp_params, j_payload['data'], j_payload['ac'],
            scenario=j_payload['scenario'],
            transformer_kva=transformer_kva))
    return (j_payload['_idx'], res, _t.time() - t0)


# ══════════════════════════════════════════════════════════════════════════════
# 4. 后处理：财务指标 + 用户电价
# ══════════════════════════════════════════════════════════════════════════════

def _post_process(res: dict, config: dict, prices: dict,
                  p_sell_arr: np.ndarray = None, mode: str = 'A') -> dict:
    """
    在 LP 结果上追加财务指标和用户电价分解（原地修改 res，同时返回）。

    mode='A'  业主自投  → 绿电成本 = 平准化度电成本
    mode='B'  售电合同  → 绿电成本 = 合同均价
    """
    if res.get('状态') != 'Optimal':
        return res

    df_h = res['logs']['hourly']
    curtail_col = '弃光(kW)' if '弃光(kW)' in df_h.columns else None

    green_kwh  = float(df_h['绿电直供(kW)'].sum())
    grid_kwh   = float(df_h['电网买电(kW)'].sum())
    pv_out_kwh = float(df_h['光伏出力(kW)'].sum())
    curtail_kwh = float(df_h[curtail_col].sum()) if curtail_col else 0.0
    pv_gen_yi  = (pv_out_kwh + curtail_kwh) / 1e8   # 亿kWh（含弃光）

    pv_kw    = res['光伏容量(kW)']
    batt_kwh = res['储能容量(kWh)']
    pv_mwp   = pv_kw  / 1000
    batt_mwh = batt_kwh / 1000

    invest_万    = res['总投资(万元)']
    annual_cf_万 = res['年运营现金流(万元)']

    # ── 平准化度电成本 ─────────────────────────────────────────────────────
    lcoe = compute_lcoe(
        pv_mwp, batt_mwh, pv_gen_yi,
        pv_cost_kw    = config.get('pv_cost_per_kw',      2800),
        batt_cost_kwh = config.get('storage_cost_per_kwh',  700),
        om_rate       = config.get('om_rate',              0.02),
        discount_rate = config.get('discount_rate',        0.06),
        pv_life       = config.get('pv_life_years',          20),
        batt_life     = config.get('batt_life_years',        12),
        other_capex_wan = config.get('other_capex_wan',    0.0),
    )

    # ── 内部收益率 / 静态回收期 ────────────────────────────────────────────
    proj_years = config.get('project_years', 15)
    cash_flows = [-invest_万 * 1e4] + [annual_cf_万 * 1e4] * proj_years
    irr     = compute_irr(cash_flows)
    payback = static_payback(invest_万, annual_cf_万)

    # ── 用户侧电价分解 ────────────────────────────────────────────────────
    monthly_kwh = config.get('monthly_kwh', [])
    avg_lt      = prices.get('avg_lt', 0.3728)

    # 业主自投：绿电"成本"= 平准化度电成本
    # 售电合同：绿电"成本"= 合同均价
    p_sell_for_user = lcoe if mode == 'A' else float(p_sell_arr.mean()) if p_sell_arr is not None else lcoe

    # 从 LP 结果取申报需量（C_grid）和变压器容量——用于 1192号文两部制容量费
    declared_kw     = res.get('申报需量(kW)')    # LP 求解的 C_grid
    transformer_kva = config.get('transformer_kva')
    avg_load_factor = config.get('avg_load_factor', 0.5)  # 省级公布值，暂用 0.5

    bd = compute_user_price_breakdown(
        green_kwh, grid_kwh,
        p_sell          = p_sell_for_user,
        monthly_kwh     = monthly_kwh,
        hours_per_month = HOURS_PER_MONTH,
        td_volumetric   = config.get('td_volumetric',  0.15),
        sys_op_fee      = config.get('sys_op_fee',    0.035),
        gov_surcharge   = config.get('gov_surcharge', 0.028),
        line_loss_rate  = config.get('line_loss_rate', 0.0164),
        avg_lt_proxy    = avg_lt,
        cap_demand_rate = config.get('cap_demand_rate', 21.6),
        # 1192号文两部制容量费参数
        declared_kw     = declared_kw,
        transformer_kva = transformer_kva,
        avg_load_factor = avg_load_factor,
    )

    # 写回
    res['_lcoe']           = round(lcoe, 4)
    res['_irr_pct']        = round(irr * 100, 2) if irr is not None else None
    res['_payback']        = round(payback, 1)   if payback else None
    res['_price_bd']       = bd
    res['_p_sell_user']    = round(p_sell_for_user, 4)
    res['_green_kwh']      = green_kwh
    res['_grid_kwh']       = grid_kwh
    res['_pv_gen_yi']      = round(pv_gen_yi, 4)

    return res


# ══════════════════════════════════════════════════════════════════════════════
# 5. 主运行函数
# ══════════════════════════════════════════════════════════════════════════════

def run_from_config(config: dict, output_dir=None, cache_dir=None) -> dict:
    """
    从 CONFIG 字典运行完整分析流程。

    Parameters
    ----------
    config     : CONFIG 字典（参见 config_template.py / config_example.py）
    output_dir : 输出目录（默认 output/{project_name}）
    cache_dir  : LP 结果缓存目录（默认 output/{project_name}/.cache）

    Returns
    -------
    dict 含:
        'mode_a'  : list[dict]   业主自投各场景 LP 结果
        'mode_b'  : list[dict]   售电合同各场景 LP 结果
        'prices'  : dict         价格向量及均值
        'pv_cf'   : np.ndarray   PV 容量因子曲线
        'config'  : dict         原始配置
    """
    project = config.get('project_name', 'project')
    print(f'\n{"═"*60}')
    print(f'  绿电直连定容优化  ·  {project}')
    print(f'{"═"*60}')

    # ── 输出 / 缓存目录 ───────────────────────────────────────────────────
    if output_dir is None:
        output_dir = _PKG / 'output' / project.replace(' ', '_')
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if cache_dir is None:
        cache_dir = output_dir / '.cache'
    Path(cache_dir).mkdir(parents=True, exist_ok=True)

    # ── Step 0: 检查是否有标准输入 CSV (一站式数据源) ────────────────────
    standard_csv = config.get('standard_input_csv_path')
    _using_standard_csv = False
    grid_limit_kw = None

    if standard_csv and Path(standard_csv).exists():
        print(f'\n[0] 检测到标准输入 CSV: {Path(standard_csv).name}')
        from core.data import load_standard_input_csv, monthly_kwh_from_8760
        std = load_standard_input_csv(standard_csv)
        _using_standard_csv = True

        # 应用从 CSV 解析到的配置更新 (造价、边界、储能C值等)
        config_updates = std.get('config_updates', {})
        if config_updates:
            print("  [参数更新] 从标准 CSV 加载并覆盖以下参数:")
            for k, v in config_updates.items():
                print(f"    - {k}: {config.get(k)} -> {v}")
                config[k] = v

        # 从 CSV 取全部数据
        load_8760   = std['load_8760']
        pv_cf       = std['pv_cf']
        wind_cf_raw = std['wind_cf']
        wind_cf     = wind_cf_raw if np.any(wind_cf_raw > 0) else None
        pv_times    = std['pv_times']
        grid_limit_kw = std.get('grid_limit_kw')
        if not isinstance(pv_times, pd.DatetimeIndex):
            pv_times = pd.DatetimeIndex(pv_times)

        # transformer_kva: CSV 优先, 否则 config, 否则默认
        if std['transformer_kva'] > 0:
            config.setdefault('transformer_kva', std['transformer_kva'])

        # 价格: 从 CSV 列取
        grid_price_8760  = std['grid_price']
        spot_8760        = std['spot_price']
        green_price_8760 = std['green_price']

        # 构建与原有 pipeline 兼容 of prices dict
        # grid_price ≈ avoided_base (中长期+系统运行费), avoided = grid_price + line_loss (含线损)
        line_loss_rate    = config.get('line_loss_rate', 0.0164)
        avoided_base_8760 = grid_price_8760
        avoided_8760      = grid_price_8760 + line_loss_rate
        lt_8760           = grid_price_8760 - config.get('sys_op_fee', 0.035)

        prices = {
            'lt_8760':           lt_8760,
            'spot_8760':         spot_8760,
            'avoided_base_8760': avoided_base_8760,
            'avoided_8760':      avoided_8760,
            'avg_lt':            float(lt_8760.mean()),
            'avg_spot':          float(spot_8760.mean()),
        }

        # 按月聚合 monthly_kwh (供下游 compute_user_price_breakdown 用)
        monthly_kwh = monthly_kwh_from_8760(load_8760, HOURS_PER_MONTH)
        config['monthly_kwh'] = monthly_kwh

        # 时间索引
        months_0  = (pv_times.month.values - 1).astype(int)
        months_1  = pv_times.month.values.astype(int)
        days_arr  = pv_times.day.values.astype(int)
        hours_arr = pv_times.hour.values.astype(int)

        print(f'  负荷: 年总={load_8760.sum()/1e6:.2f} GWh  峰值={load_8760.max():.0f} kW')
        print(f'  PV CF: 等效利用小时={pv_cf.sum():.0f} h/yr')
        if wind_cf is not None:
            print(f'  风电 CF: 等效利用小时={wind_cf.sum():.0f} h/yr')
        print(f'  购电价均值={grid_price_8760.mean():.4f}  '
              f'现货均值={spot_8760.mean():.4f}  '
              f'绿电价均值={green_price_8760.mean():.4f}')
        print(f'  变压器容量: {config.get("transformer_kva", 8000):.0f} kVA')

    if not _using_standard_csv:
        # ── Step 1: 加载 PV 出力曲线 ──────────────────────────────────────
        print(f'\n[1/4] 加载 PV 出力曲线...')
        from core.data import load_pv_from_config
        pv_cf, lat, lon, raw_hours, final_hours = load_pv_from_config(config)

        year     = config.get('ninja_year', 2019)
        pv_times = pd.date_range(f'{year}-01-01', periods=8760, freq='h')
        months_0 = (pv_times.month.values - 1).astype(int)   # 0-indexed
        months_1 = pv_times.month.values.astype(int)           # 1-indexed
        days_arr  = pv_times.day.values.astype(int)
        hours_arr = pv_times.hour.values.astype(int)

        print(f'  等效利用小时: {pv_cf.sum():.0f} h/yr  '
              f'{"(已缩放)" if raw_hours and abs(raw_hours - final_hours) > 1 else ""}')

        # ── Step 1b: 加载风电出力曲线 (修 Bug 1) ─────────────────────────
        wind_cf = None
        if (config.get('wind_max_kw', 0) > 0
                or (config.get('wind_fixed_kw') or 0) > 0
                or config.get('wind_data_file')):
            wind_cf = _load_wind_cf(config, pv_times)
            if wind_cf is not None:
                print(f'  风电等效利用小时: {wind_cf.sum():.0f} h/yr')

        # ── Step 2: 加载价格数据 ──────────────────────────────────────────
        print(f'\n[2/4] 加载价格数据...')
        prices = _load_prices(config, months_0, hours_arr, months_1, days_arr)

        lt_8760           = prices['lt_8760']
        spot_8760         = prices['spot_8760']
        avoided_base_8760 = prices['avoided_base_8760']
        avoided_8760      = prices['avoided_8760']

        # ── Step 3: 负荷曲线 ──────────────────────────────────────────────
        print(f'\n[3/4] 构建负荷曲线...')
        from core.data import build_load_8760 as _build_load_8760, monthly_kwh_from_8760
        load_8760 = _build_load_8760(config, HOURS_PER_MONTH)

        # 确保 monthly_kwh 存在 (供下游 compute_user_price_breakdown 用)
        monthly_kwh = config.get('monthly_kwh')
        if not monthly_kwh:
            monthly_kwh = monthly_kwh_from_8760(load_8760, HOURS_PER_MONTH)
            config['monthly_kwh'] = monthly_kwh

    annual_load_kwh = float(load_8760.sum())
    print(f'  年总负荷: {annual_load_kwh/1e8:.4f} 亿kWh  '
          f'峰值: {load_8760.max():.0f} kW')

    # ── 合同价格 ──────────────────────────────────────────────────────────
    anchor_points  = config.get('anchor_points', _pgrid.ANCHOR_POINTS)
    refusal_margin = config.get('refusal_margin', 0.001)
    effective_contracts, raw_contracts = _pgrid.build_all_contracts(
        lt_8760, spot_8760, avoided_8760,
        anchor_points=anchor_points,
        refusal_margin=refusal_margin,
    )

    # ── Step 4: LP 参数 ───────────────────────────────────────────────────
    lp_params       = _build_lp_params(config)
    transformer_kva = config.get('transformer_kva', 10_000)
    pv_fixed_kw     = config.get('pv_fixed_kw')
    batt_fixed_kwh  = config.get('batt_fixed_kwh')
    wind_fixed_kw   = config.get('wind_fixed_kw')
    is_sim          = (pv_fixed_kw is not None or
                       batt_fixed_kwh is not None or
                       wind_fixed_kw is not None)

    mode_str = '仿真模式（固定容量）' if is_sim else '定容模式（LP 自动优化）'
    print(f'\n[4/4] 运行 LP  [{mode_str}]')
    if is_sim:
        # 仿真模式放宽 "强制底线" 类政策约束 (绿电消纳率下限 / 绿电比例下限).
        # 装机给死时这俩硬约束容易让 LP Infeasible.
        # 但 EXPORT_LIMIT_RATIO 是"政策上限" (650 号文 上网比例 ≤ 20%), 不放宽,
        # 多余 PV 走弃光变量 cur_s (自由变量, 永远 feasible).
        # 5/25 之前曾把 EXPORT_LIMIT_RATIO 也设成 1.0, 导致大装机时上网突破政策上限,
        # 已修正.
        lp_params['absorption_ratio']    = 0.0
        lp_params['TARGET_GREEN_RATIO']  = 0.0
        # EXPORT_LIMIT_RATIO 保留默认 0.2 (政策上限不放宽), 用户传值优先
        print(f'  仿真模式放宽消纳率/绿电比下限 (0/0), 上网比例上限保留 '
              f'({lp_params.get("EXPORT_LIMIT_RATIO", 0.2):.2f}, 650 号文政策)')
        if pv_fixed_kw is not None:
            print(f'  固定光伏: {pv_fixed_kw/1000:.2f} MWp')
        if wind_fixed_kw is not None:
            print(f'  固定风电: {wind_fixed_kw/1000:.2f} MW')
        if batt_fixed_kwh is not None:
            print(f'  固定储能: {batt_fixed_kwh/1000:.2f} MWh')

    # ── 性能开关 ───────────────────────────────────────────────
    # quick_mode (默认 True): 只跑 mode A 业主自投 (2 LP), 跳过 mode B 售电合同 (8 LP).
    # max_parallel_lp (默认 4): 多 LP 并行跑, 把 wall time 从 N×单 LP 压到 max
    quick_mode      = bool(config.get('quick_mode', True))
    max_parallel_lp = max(1, int(config.get('max_parallel_lp', 4)))

    # ── 业主自投 ──────────────────────────────────────────────────────────
    print('\n  ── 业主自投 ──')
    mode_a = []
    mode_b = []
    data_a_base = _lp.make_lp_data(
        pv_times, pv_cf, load_8760,
        p_buy_8760   = avoided_base_8760,
        p_sell_8760  = avoided_8760,    # 自投收益信号 = 完整避免成本
        p_spot_8760  = spot_8760,
        wind_cf      = wind_cf,
        grid_limit_kw = grid_limit_kw,
    )

    # 收集 mode A 的 2 个 LP job
    _jobs_a = []
    for pv_only, label in [(True, '纯光伏'), (False, '光储')]:
        ac = _make_ac(config, pv_fixed_kw, batt_fixed_kwh, pv_only)
        ck = _cache_key('A', label, pv_cf.tobytes(), load_8760.tobytes(),
                        avoided_8760.tobytes(), lp_params, ac)
        cp = Path(cache_dir) / f'A_{label[:2]}_{ck}.pkl'
        _jobs_a.append({
            'mode':'A', 'label':label, 'pv_only':pv_only, 'ac':ac,
            'cache':cp, 'data':data_a_base, 'scenario':label, 'p_sell_eff':None,
        })

    # 收集 mode B 的 8 个 LP job (除非 quick_mode)
    _jobs_b = []
    if not quick_mode:
        for contract_name, p_sell_eff in effective_contracts.items():
            data_b = _lp.make_lp_data(
                pv_times, pv_cf, load_8760,
                p_buy_8760   = avoided_base_8760,
                p_sell_8760  = p_sell_eff,
                p_spot_8760  = spot_8760,
                wind_cf      = wind_cf,
                grid_limit_kw = grid_limit_kw,
            )
            for pv_only, label in [(True, '纯光伏'), (False, '光储')]:
                ac = _make_ac(config, pv_fixed_kw, batt_fixed_kwh, pv_only)
                ck = _cache_key('B', contract_name, label,
                                pv_cf.tobytes(), load_8760.tobytes(),
                                p_sell_eff.tobytes(), lp_params, ac)
                cp = Path(cache_dir) / f'B_{contract_name[:2]}_{label[:2]}_{ck}.pkl'
                _jobs_b.append({
                    'mode':'B', 'label':label, 'pv_only':pv_only, 'ac':ac,
                    'cache':cp, 'data':data_b, 'scenario':contract_name,
                    'p_sell_eff':p_sell_eff, '_contract':contract_name,
                })

    # ── 并行执行 ──
    _all_jobs = _jobs_a + _jobs_b
    print(f'\n  [LP] {len(_all_jobs)} 个 LP, 并发 {max_parallel_lp} '
          f'(quick_mode={quick_mode})')

    # 把 cache Path → str 让 pickle 跨进程
    for _i, _j in enumerate(_all_jobs):
        _j['_idx'] = _i
        _j['cache'] = str(_j['cache'])

    if max_parallel_lp <= 1 or len(_all_jobs) <= 1:
        _solved = [_solve_one_job((lp_params, j, transformer_kva))
                    for j in _all_jobs]
    else:
        import multiprocessing as _mp
        from concurrent.futures import ProcessPoolExecutor
        try:
            _ctx = _mp.get_context('fork')   # macOS: fork 比 spawn 快, data 不用 pickle
        except ValueError:
            _ctx = _mp.get_context('spawn')
        with ProcessPoolExecutor(
                max_workers=min(max_parallel_lp, len(_all_jobs)),
                mp_context=_ctx) as pool:
            _solved = list(pool.map(
                _solve_one_job,
                [(lp_params, j, transformer_kva) for j in _all_jobs]))

    # idx → job 反查
    _job_by_idx = {j['_idx']: j for j in _all_jobs}
    for _idx, res, dt in _solved:
        j = _job_by_idx[_idx]
        if True:
            if res.get('状态') != 'Optimal':
                print(f'    [{j["mode"]} {j["label"]}] FAIL — '
                      f'{res.get("error", "未知错误")} ({dt:.1f}s)')
                continue
            if j['mode'] == 'A':
                _post_process(res, config, prices, mode='A')
                res.update({'_label': j['label'], '_mode': 'A',
                            '_pv_only': j['pv_only']})
                mode_a.append(res)
                bd = res.get('_price_bd', {})
                print(f'    [A {j["label"]}] {dt:.1f}s  '
                      f'光伏 {res["光伏容量(kW)"]/1000:.2f} MWp  '
                      f'储能 {res["储能容量(kWh)"]/1000:.2f} MWh  '
                      f'LCOE {res["_lcoe"]:.4f}  '
                      f'综合电价 {bd.get("p_comprehensive","—")}  '
                      f'IRR {res["_irr_pct"]}%')
            else:
                p_sell_eff = j['p_sell_eff']
                _post_process(res, config, prices, p_sell_arr=p_sell_eff, mode='B')
                res.update({
                    '_label': j['label'], '_mode': 'B',
                    '_pv_only': j['pv_only'], '_contract': j['_contract'],
                    '_p_sell_mean': round(float(p_sell_eff.mean()), 4),
                })
                mode_b.append(res)
                bd = res.get('_price_bd', {})
                print(f'    [B {j["_contract"]} {j["label"]}] {dt:.1f}s  '
                      f'光伏 {res["光伏容量(kW)"]/1000:.2f} MWp  '
                      f'储能 {res["储能容量(kWh)"]/1000:.2f} MWh  '
                      f'合同价 {res["_p_sell_mean"]:.4f}  '
                      f'综合电价 {bd.get("p_comprehensive","—")}  '
                      f'IRR {res["_irr_pct"]}%')

    # ── 保存 Excel ────────────────────────────────────────────────────────
    _save_excel(project, mode_a, mode_b, output_dir)

    # ── 保存小时级调度日志 (每个方案一个 csv) ────────────────────────────
    _hourly_dir = output_dir / 'hourly_logs'
    _hourly_dir.mkdir(exist_ok=True)
    _hourly_files = []
    for src_tag, items in (('A', mode_a), ('B', mode_b)):
        for r in items:
            logs = r.get('logs') or {}
            df_h = logs.get('hourly') if isinstance(logs, dict) else None
            if df_h is None or len(df_h) == 0:
                continue
            label = r.get('_label', '?')
            contract = r.get('_contract', '')
            safe_name = f'{src_tag}_{contract}_{label}'.replace(' ', '').replace('/', '-')
            fn = _hourly_dir / f'{safe_name}_hourly.csv'
            df_h.to_csv(fn, encoding='utf-8-sig', index=True)
            r['_hourly_csv'] = str(fn.relative_to(output_dir))
            _hourly_files.append(fn.name)
            # 把 df_h/daily/monthly 从 result 里剔掉 (太大不进 result.json)
            logs.pop('hourly', None)
            logs.pop('daily', None)
            logs.pop('monthly', None)
    if _hourly_files:
        print(f'  [小时日志] {len(_hourly_files)} 个 csv 落到 {_hourly_dir.name}/')

    # ── 生成 HTML 报告 ────────────────────────────────────────────────────
    html_path = output_dir / f'{project}_报告.html'
    _save_html(project, config, mode_a, mode_b, prices, html_path)

    print(f'\n[OK] 完成！输出目录: {output_dir.resolve()}')

    return {
        'mode_a': mode_a,
        'mode_b': mode_b,
        'prices': prices,
        'pv_cf':  pv_cf,
        'config': config,
    }


# ══════════════════════════════════════════════════════════════════════════════
# 6. Excel 输出
# ══════════════════════════════════════════════════════════════════════════════

def _save_excel(project: str, mode_a: list, mode_b: list, output_dir: Path):
    """保存业主自投 / 售电合同汇总 Excel。"""
    out = output_dir

    # ── 业主自投 ──────────────────────────────────────────────────────────
    rows_a = []
    for r in mode_a:
        bd = r.get('_price_bd', {})
        rows_a.append({
            '方案':              r['_label'],
            '光伏(MWp)':         round(r['光伏容量(kW)'] / 1000, 2),
            '储能(MWh)':         round(r['储能容量(kWh)'] / 1000, 2),
            '年总发电(亿kWh)':   r.get('_pv_gen_yi', ''),
            '绿电直供(亿kWh)':   round(r.get('_green_kwh', 0) / 1e8, 4),
            '电网购电(亿kWh)':   round(r.get('_grid_kwh', 0) / 1e8, 4),
            '绿电占比(%)':       bd.get('green_share', ''),
            '平准化度电成本(元/kWh)': r.get('_lcoe', ''),
            '用户综合电价(元/kWh)':   bd.get('p_comprehensive', ''),
            '年运营现金流(万元)':      r.get('年运营现金流(万元)', ''),
            '总投资(万元)':           r.get('总投资(万元)', ''),
            '全投资内部收益率(%)':     r.get('_irr_pct', ''),
            '全投资回收期(年)':        r.get('_payback', ''),
            '消纳率(%)':         r.get('消纳率(%)', ''),
            '弃光率(%)':         r.get('弃光率(%)', ''),
        })
    df_a = pd.DataFrame(rows_a)
    path_a = out / f'{project}_业主自投.xlsx'
    df_a.to_excel(path_a, index=False)
    print(f'  [Excel] {path_a.name}')

    # ── 售电合同 ──────────────────────────────────────────────────────────
    rows_b = []
    for r in mode_b:
        bd = r.get('_price_bd', {})
        rows_b.append({
            '合同':              r['_contract'],
            '方案':              r['_label'],
            '绿电合同均价(元/kWh)': r.get('_p_sell_mean', ''),
            '光伏(MWp)':         round(r['光伏容量(kW)'] / 1000, 2),
            '储能(MWh)':         round(r['储能容量(kWh)'] / 1000, 2),
            '年总发电(亿kWh)':   r.get('_pv_gen_yi', ''),
            '绿电直供(亿kWh)':   round(r.get('_green_kwh', 0) / 1e8, 4),
            '电网购电(亿kWh)':   round(r.get('_grid_kwh', 0) / 1e8, 4),
            '绿电占比(%)':       bd.get('green_share', ''),
            '用户综合电价(元/kWh)': bd.get('p_comprehensive', ''),
            '售电方年现金流(万元)':  r.get('年运营现金流(万元)', ''),
            '总投资(万元)':          r.get('总投资(万元)', ''),
            '全投资内部收益率(%)':   r.get('_irr_pct', ''),
            '全投资回收期(年)':       r.get('_payback', ''),
            '消纳率(%)':         r.get('消纳率(%)', ''),
            '弃光率(%)':         r.get('弃光率(%)', ''),
        })
    df_b = pd.DataFrame(rows_b)
    path_b = out / f'{project}_售电合同.xlsx'
    df_b.to_excel(path_b, index=False)
    print(f'  [Excel] {path_b.name}')


# ══════════════════════════════════════════════════════════════════════════════
# 7. HTML 报告
# ══════════════════════════════════════════════════════════════════════════════

_CSS = """
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Microsoft YaHei',Arial,sans-serif;font-size:13px;
     background:#EEF2F7;color:#2c3e50}
.topbar{background:#1a3a5c;color:#fff;padding:14px 36px;
        font-size:17px;font-weight:700;letter-spacing:.5px}
.subbar{background:#2d5a8e;color:#c8daf0;padding:6px 36px;font-size:12px}
.container{max-width:1400px;margin:0 auto;padding:24px 20px}
h2{font-size:15px;color:#1a3a5c;border-left:5px solid #2980b9;
   padding-left:12px;margin:28px 0 14px;font-weight:700}
.card-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(640px,1fr));gap:18px;margin-bottom:8px}
.card{background:#fff;border-radius:10px;box-shadow:0 2px 10px rgba(0,0,0,.08);
      padding:18px 20px}
.card-title{font-size:13.5px;font-weight:700;color:#1a3a5c;
            border-left:4px solid currentColor;padding-left:10px;margin-bottom:12px}
/* 电价构成表 */
.pc-table{width:100%;border-collapse:collapse;font-size:12.5px;margin-bottom:12px}
.pc-table th{background:#e8eef6;color:#334;padding:6px 10px;text-align:left;font-weight:600}
.pc-table td{padding:5px 10px;border-bottom:1px solid #eee}
.pc-table tr.section-head td{background:#f5f8fd;font-weight:600;color:#1d4ed8;
                               border-top:2px solid #c5d6f0;padding-top:7px}
.pc-table tr.subtotal td{font-weight:600;background:#fafbff;
                           border-top:1px solid #cde;color:#222}
.pc-table tr.total td{font-weight:700;background:#e8f0fe;color:#1a3a5c;
                        border-top:2px solid #90b4e0;font-size:13px}
/* 财务指标 */
.fi-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px}
.fi-item{background:#f5f8fd;border-radius:6px;padding:10px 12px;text-align:center}
.fi-label{font-size:11px;color:#666;margin-bottom:4px}
.fi-value{font-size:16px;font-weight:700;color:#1a3a5c}
.fi-value.good{color:#16a34a}
.fi-value.warn{color:#d97706}
.fi-value.bad {color:#dc2626}
.tag{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;
     font-weight:600;margin-right:6px}
.tag-a{background:#dbeafe;color:#1d4ed8}
.tag-b{background:#dcfce7;color:#166534}
.sep{height:1px;background:#e5eaf2;margin:10px 0}
</style>
"""


def _pct_class(irr) -> str:
    if irr is None:
        return ''
    return 'good' if irr >= 8 else ('warn' if irr >= 5 else 'bad')


def _build_price_table(bd: dict, mode: str) -> str:
    """生成 1192号文 输配费结构电价分解表（HTML）。

    1192号文关键变化：
      ① 自发自用：不再叠加输配电量电价（改为容量制）
      ② 下网电量：取消输配环节电量电费、系统备用费
      ③ 容量费拆分：可变需量（申报需量×21.6×12）+ 固定容量（变压器×电量电价×负荷率×730h×12）
    """
    if not bd:
        return '<p style="color:#999">（无电价数据）</p>'

    p_sell   = bd.get('p_sell', 0)
    gov      = bd.get('gov_surcharge', 0)
    p_green  = bd.get('p_green_vol', 0)

    lt_prx   = bd.get('p_grid_proxy', 0)
    sysop    = bd.get('sys_op_fee', 0)
    lloss    = bd.get('line_loss_cost', 0)
    p_grid   = bd.get('p_grid_vol', 0)

    p_cap_var = bd.get('p_cap_var', 0)   # 可变需量部分
    p_cap_fix = bd.get('p_cap_fix', 0)   # 固定容量部分（变压器）
    p_cap     = bd.get('p_cap', 0)        # 合计
    p_comp    = bd.get('p_comprehensive', 0)
    gshare    = bd.get('green_share', 0)

    sell_label = '平准化度电成本' if mode == 'A' else '绿电合同电价'

    # 固定容量行：若为 0 则提示"未配置变压器容量"
    if p_cap_fix > 0:
        cap_fix_row = (
            f'<tr><td style="padding-left:20px">固定容量费（变压器×电量电价×负荷率×730h）①</td>'
            f'<td style="text-align:right">{p_cap_fix:.4f}</td></tr>'
        )
    else:
        cap_fix_row = (
            '<tr><td style="padding-left:20px;color:#aaa">固定容量费（未配置 transformer_kva，暂略）</td>'
            '<td style="text-align:right;color:#aaa">—</td></tr>'
        )

    rows = f"""
    <tr class="section-head"><td colspan="2">① 自发自用（绿电直供，占比 {gshare:.1f}%）
      <span style="font-size:11px;font-weight:400;color:#888">——1192号文：输配改容量制，不再按电量计收</span></td></tr>
    <tr><td style="padding-left:20px">{sell_label}</td><td style="text-align:right">{p_sell:.4f}</td></tr>
    <tr><td style="padding-left:20px">政府性基金及附加 ①</td><td style="text-align:right">{gov:.4f}</td></tr>
    <tr class="subtotal"><td style="padding-left:10px">自发自用综合单价</td>
        <td style="text-align:right">{p_green:.4f}</td></tr>

    <tr class="section-head"><td colspan="2">② 下网部分（电网购电，占比 {100-gshare:.1f}%）
      <span style="font-size:11px;font-weight:400;color:#888">——1192号文：取消输配环节电量电费</span></td></tr>
    <tr><td style="padding-left:20px">代理购电价（中长期均价）①</td><td style="text-align:right">{lt_prx:.4f}</td></tr>
    <tr><td style="padding-left:20px">系统运行费（仅下网电量）①</td><td style="text-align:right">{sysop:.4f}</td></tr>
    <tr><td style="padding-left:20px">政府性基金及附加 ①</td><td style="text-align:right">{gov:.4f}</td></tr>
    <tr><td style="padding-left:20px">上网线损费</td><td style="text-align:right">{lloss:.4f}</td></tr>
    <tr class="subtotal"><td style="padding-left:10px">下网综合单价</td>
        <td style="text-align:right">{p_grid:.4f}</td></tr>

    <tr class="section-head"><td colspan="2">③ 容量/需量电费（1192号文两部制）</td></tr>
    <tr><td style="padding-left:20px">可变需量费（申报需量×21.6元/kW/月×12）</td>
        <td style="text-align:right">{p_cap_var:.4f}</td></tr>
    {cap_fix_row}
    <tr class="subtotal"><td style="padding-left:10px">容量费合计（摊至度电）</td>
        <td style="text-align:right">{p_cap:.4f}</td></tr>

    <tr class="total"><td>用户综合到户电价（元/kWh）</td>
        <td style="text-align:right">{p_comp:.4f}</td></tr>
    """

    return f"""
<table class="pc-table">
  <thead><tr><th>电价构成项目（依据 1192号文）</th><th style="text-align:right">金额（元/kWh）</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
<p style="color:#888;font-size:11px;margin-top:2px">
① 标注项为参考值，须按实际省份政策文件替换。
系统运行费仅按下网电量缴纳；自发自用电量暂免缴纳政策性交叉补贴新增损益。
</p>
"""


def _build_finance_block(r: dict) -> str:
    pv_mwp   = round(r['光伏容量(kW)'] / 1000, 2)
    batt_mwh = round(r['储能容量(kWh)'] / 1000, 2)
    invest   = r.get('总投资(万元)', 0)
    cf       = r.get('年运营现金流(万元)', 0)
    irr      = r.get('_irr_pct')
    payback  = r.get('_payback')
    lcoe     = r.get('_lcoe', '')

    irr_cls = _pct_class(irr)
    irr_str = f'{irr:.2f}%' if irr is not None else '—'
    pb_str  = f'{payback:.1f} 年' if payback else '—'

    return f"""
<div class="fi-grid">
  <div class="fi-item"><div class="fi-label">光伏装机</div>
    <div class="fi-value">{pv_mwp} <span style="font-size:12px;font-weight:400">MWp</span></div></div>
  <div class="fi-item"><div class="fi-label">储能容量</div>
    <div class="fi-value">{batt_mwh} <span style="font-size:12px;font-weight:400">MWh</span></div></div>
  <div class="fi-item"><div class="fi-label">总投资</div>
    <div class="fi-value">{invest:.0f} <span style="font-size:12px;font-weight:400">万元</span></div></div>
  <div class="fi-item"><div class="fi-label">年运营现金流</div>
    <div class="fi-value">{cf:.1f} <span style="font-size:12px;font-weight:400">万元</span></div></div>
  <div class="fi-item"><div class="fi-label">平准化度电成本</div>
    <div class="fi-value">{lcoe} <span style="font-size:12px;font-weight:400">元/kWh</span></div></div>
  <div class="fi-item"><div class="fi-label">全投资内部收益率</div>
    <div class="fi-value {irr_cls}">{irr_str}</div></div>
  <div class="fi-item"><div class="fi-label">静态回收期</div>
    <div class="fi-value">{pb_str}</div></div>
  <div class="fi-item"><div class="fi-label">消纳率</div>
    <div class="fi-value">{r.get("消纳率(%)", 0):.1f}%</div></div>
  <div class="fi-item"><div class="fi-label">绿电占比</div>
    <div class="fi-value">{r.get("_price_bd", {}).get("green_share", 0):.1f}%</div></div>
</div>
"""


def _build_card(r: dict) -> str:
    mode     = r.get('_mode', '?')
    label    = r.get('_label', '')
    contract = r.get('_contract', '')
    tag_cls  = 'tag-a' if mode == 'A' else 'tag-b'
    tag_text = '自投' if mode == 'A' else '售电'
    mode_tag = '业主自投' if mode == 'A' else '售电合同'
    title    = f'{mode_tag}  ·  {contract}  {label}' if mode == 'B' else f'{mode_tag}  ·  {label}'
    title_color = '#1d4ed8' if mode == 'A' else '#166534'

    price_tbl = _build_price_table(r.get('_price_bd', {}), mode)
    fin_block  = _build_finance_block(r)

    return f"""
<div class="card">
  <div class="card-title" style="color:{title_color}">
    <span class="tag {tag_cls}">{tag_text}</span>{title}
  </div>
  {price_tbl}
  <div class="sep"></div>
  {fin_block}
</div>"""


def _save_html(project: str, config: dict, mode_a: list, mode_b: list,
               prices: dict, html_path: Path):
    """生成综合 HTML 报告。"""
    province = config.get('province', '')
    city     = config.get('city', '')
    ann_load = sum(config.get('monthly_kwh', [])) / 1e8

    info_line = (f'省市: {province} {city}  |  '
                 f'年用电: {ann_load:.4f} 亿kWh  |  '
                 f'中长期均价: {prices.get("avg_lt", ""):,.4f}  |  '
                 f'现货均价: {prices.get("avg_spot", ""):,.4f}  |  '
                 f'替代电价均: {prices["avoided_8760"].mean():.4f} 元/kWh')

    # 业主自投卡片
    cards_a = ''.join(_build_card(r) for r in mode_a)

    # 售电合同卡片（按合同分组）
    from itertools import groupby
    cards_b = ''
    for contract, group in groupby(mode_b, key=lambda r: r.get('_contract', '')):
        cards_b += f'<h3 style="font-size:13px;color:#444;margin:16px 0 8px 4px">合同 {contract}</h3>'
        cards_b += f'<div class="card-grid">' + ''.join(_build_card(r) for r in group) + '</div>'

    # ── 附件下载区域 ──
    xls_a_name = f"{project}_业主自投.xlsx"
    xls_b_name = f"{project}_售电合同.xlsx"
    
    download_links = f'''
    <div class="card" style="margin-bottom: 20px; background: #e8f0fe; border: 1px solid #b4cde6;">
      <div class="card-title" style="color: #1a3a5c; border-left-color: #1a3a5c; margin-bottom: 8px;">附件及明细数据下载</div>
      <p style="font-size: 12.5px; color: #2c3e50; margin-bottom: 12px;">
        经济性评估明细与合同方案对比已生成 Excel 文件，与报告位于同一目录下。点击下方链接即可下载：
      </p>
      <div style="display: flex; gap: 24px; font-size: 13px;">
        <a href="./{xls_a_name}" download style="color: #1d4ed8; text-decoration: none; font-weight: bold;">
          业主自投经济性明细表.xlsx
        </a>
    '''
    if mode_b:
        download_links += f'''
        <a href="./{xls_b_name}" download style="color: #1d4ed8; text-decoration: none; font-weight: bold;">
          售电合同对比表.xlsx
        </a>
        '''
    download_links += '</div></div>'

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>绿电直连定容优化 · {project}</title>
{_CSS}
</head>
<body>
<div class="topbar">绿电直连定容优化 · {project}</div>
<div class="subbar">{info_line}</div>
<div class="container">
{download_links}
<h2>业主自投（自建光伏/储能，自发自用）</h2>
<div class="card-grid">{cards_a}</div>

<h2>售电合同（第三方场站向用户供绿电）</h2>
{cards_b}

<p style="color:#aaa;font-size:11px;text-align:right;margin-top:24px">
  绿电直连定容优化工具  ·  参照 1192号文/650号文  ·  数据仅供参考
</p>
</div>
</body>
</html>"""

    html_path.write_text(html, encoding='utf-8')
    print(f'  [HTML] {html_path.name}  ({html_path.stat().st_size // 1024} KB)')


# ══════════════════════════════════════════════════════════════════════════════
# 命令行入口
# ══════════════════════════════════════════════════════════════════════════════

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print('用法: python run_cases.py <config_file.py>')
        print('示例: python run_cases.py config_example.py')
        sys.exit(1)

    config_path = Path(sys.argv[1])
    if not config_path.exists():
        print(f'找不到配置文件: {config_path}')
        sys.exit(1)

    # 动态加载配置文件
    import importlib.util
    spec = importlib.util.spec_from_file_location('_cfg', config_path)
    mod  = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cfg = getattr(mod, 'CONFIG', None)
    if cfg is None:
        print(f'配置文件中未找到 CONFIG 字典: {config_path}')
        sys.exit(1)

    output_dir = Path(sys.argv[2]) if len(sys.argv) >= 3 else None
    run_from_config(cfg, output_dir=output_dir)
