# -*- coding: utf-8 -*-
"""LP 求解器: case_id=6 (1192 号文, 绿电直连)

与 pipeline/green_direct/lp.py 对齐，适配本项目场景:
  - case_id=6（业主自投 / 售电合同），而非 pipeline 的 case_id=5
  - 无四档自洽搜索（合同价已确定，无需收敛搜索）
  - 三字段后处理: 绿电售电收入 / 上网套利 / 企业省钱

两种运行模式:
  run_self_invest_lp  -- 业主自投（P_avoided 作为收益信号）
  run_seller_lp       -- 售电合同（P_sell 合同价作为收益信号）
"""
import sys
from pathlib import Path
import numpy as np
import pandas as pd

# 引用包根目录的 LP 内核（自包含，不依赖外部 shared/）
_PKG_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(_PKG_ROOT))
from green_direct_optimizer import GreenDirectOptimizer, load_data_from_df, DEFAULT_PARAMS as _CORE_DEFAULTS


# ── 默认 LP 参数（1192 号文 case_id=6）──────────────────────────────────
DEFAULT_PARAMS = {
    'costs': 2500, 'costb': 500, 'costw': 0,
    'LINE_COST_万元': 0,
    'om_rate': 0.02, 'discount_rate': 0.06,
    'project_years': 15, 'sim_years': 3,
    'cycle_life': 10000, 'EOL': 0.70, 'DOD': 0.95,
    'storage_eff': 0.92, 'discharge_limit': 0.25,
    'replace_battery': False,
    # 1192 号文费率（系统运行费和线损已分别内嵌进价格向量，不在 LP 内重复叠加）
    'SYS_OP_RATE':    0.0,
    'LINE_LOSS_RATE': 0.0,
    # 约束（650号文 + 1192号文）
    'absorption_ratio':   0.60,    # 自发自用 ≥ 60%
    'ABSORPTION_MAX':     0.80,
    'TARGET_GREEN_RATIO': 0.35,    # 绿电占比 ≥ 35% (2030年起新增项目口径, 默认按此更实际)
    'EXPORT_LIMIT_RATIO': 0.20,    # 余电上网 ≤ 20%
    'AVG_LOAD_FACTOR':    0.65,
    'CAP_DEMAND_RATE':    0.0,
    'CAP_FIXED_RATE':     0.0,
    # ── 电网只补负荷, 禁止储能从电网充电 (= allow_grid_charge 0 / case7 口径) ──
    #   默认开: 否则储能会从电网谷电大功率充电套利, 使电网买电峰值(申报需量 C_grid)
    #   远超负荷峰值(实测某平负荷100MW场景爆到471MW). 开后源→汇分解令"电网→储能"无路径,
    #   Xg≤负荷 ⇒ 申报需量=负荷峰值, 与定容反价(case7)一致. 需要允许网充储时显式传 False.
    'grid_serve_load_only': True,
    'forbid_night_grid_charge': False,
    'night_hours':        [22, 23, 0, 1, 2, 3, 4, 5, 6, 7],
}

CASE_ID = 6


# ── DataFrame 构建（对标 pipeline/lp.py::make_data_base）────────────────

def make_lp_data(pv_times, pv_cf, load_8760, p_buy_8760, p_sell_8760, p_spot_8760,
                  wind_cf=None, grid_limit_kw=None):
    """构造 LP 输入 DataFrame.

    列名与 GreenDirectOptimizer.load_data_from_df 约定一致:
      时间            -- datetime, 8760行
      光伏容量因子    -- 光伏 CF（已缩放）
      风电容量因子    -- 风电 CF (可选, None=无风电)
      负荷(kW)        -- 逐时负荷
      购电价          -- 内部参考价（中长期+运行费），LP 内部基准
      现货售电价(元/kWh) -- 上网套利价（余电上网）
      代理购电价(元/kWh) -- 绿电直供收益信号（业主自投=P_avoided，售电=P_sell）
      电网限额(kW)    -- 并网限制容量 (可选)
    """
    data = {
        '时间':              pv_times,
        '光伏容量因子':      pv_cf,
        '负荷(kW)':         load_8760,
        '购电价':            p_buy_8760,
        '现货售电价(元/kWh)': p_spot_8760,
        '代理购电价(元/kWh)': p_sell_8760,
    }
    if wind_cf is not None and len(wind_cf) == len(pv_cf):
        data['风电容量因子'] = wind_cf
    if grid_limit_kw is not None and len(grid_limit_kw) == len(pv_cf):
        data['电网限额(kW)'] = grid_limit_kw
    df = pd.DataFrame(data)
    return load_data_from_df(df)


# ── LP 运行核心 ────────────────────────────────────────────────────────────

def run_lp(params_base, data, assets_config, scenario='ts', transformer_kva=None):
    """运行单个 LP（case_id=6），返回 optimizer 原始结果 dict.

    对标 pipeline/lp.py::run_single_tier，去掉分档逻辑（本项目合同价已确定）。
    """
    p = {**_CORE_DEFAULTS, **DEFAULT_PARAMS, **params_base}
    if transformer_kva is not None:
        p['DEFAULT_TRANSFORMER_CAP'] = transformer_kva
    res = GreenDirectOptimizer(p, data).run(
        case_id=CASE_ID, assets_config=assets_config, scenario=scenario)
    return res


def make_assets_config(pv_max_kw, batt_max_kwh=None, wind_max_kw=0):
    """构造 assets_config dict.

    batt_max_kwh / wind_max_kw 语义:
        None  → 不限 (LP 自由优化, 用 1e9 当哨兵), 跟 run_cases.py::_make_ac 一致
        0     → 显式禁用该资产
        >0    → 上限

    旧版 (< 2026-05-20): batt_max_kwh=None 静默变 0 → 储能被禁用,
        调用方很容易踩坑. 现已修正为 None → 1e9 (无限).
        要显式禁用储能请传 batt_max_kwh=0.
    """
    return {
        'wind': {'min': 0, 'max': wind_max_kw if wind_max_kw is not None else 1e9},
        'pv':   {'min': 0, 'max': pv_max_kw},
        'batt': {'min': 0, 'max': batt_max_kwh if batt_max_kwh is not None else 1e9},
    }


# ── 结果后处理 ─────────────────────────────────────────────────────────────

def _hourly_arrays(res):
    """从 LP 结果提取 hourly DataFrame 中的关键列."""
    df_h = res['logs']['hourly']
    green   = df_h['绿电直供(kW)'].values
    export  = df_h['电网卖电(kW)'].values  if '电网卖电(kW)'  in df_h.columns else np.zeros(len(green))
    curtail = df_h['弃光(kW)'].values      if '弃光(kW)'      in df_h.columns else np.zeros(len(green))
    pv_out  = df_h['光伏出力(kW)'].values
    load    = df_h['负荷(kW)'].values
    return green, export, curtail, pv_out, load


def extract_rates(res):
    """计算消纳率 / 绿电占比 / 上网率（与 pipeline/lp.py::abs_rate_from_res 对齐）."""
    green, export, curtail, pv_out, load = _hourly_arrays(res)
    pv_gen     = float((pv_out + curtail).sum())
    abs_rate   = float(green.sum()) / pv_gen if pv_gen > 0 else 0.0
    green_ratio= float(green.sum()) / float(load.sum())
    export_rate= float(export.sum()) / pv_gen if pv_gen > 0 else 0.0
    return abs_rate, green_ratio, export_rate


def extract_self_invest_result(res, label):
    """业主自投结果后处理.

    对标 pipeline/lp.py::extract_breakdown，简化为业主视角:
    收益信号 = P_avoided，LP 直接优化消纳价值。
    """
    if res.get('状态') != 'Optimal':
        return None
    abs_rate, green_ratio, export_rate = extract_rates(res)
    return {
        'label':            label,
        '光伏(MWp)':        round(res['光伏容量(kW)'] / 1000, 2),
        '储能(MWh)':        round(res['储能容量(kWh)'] / 1000, 2),
        '消纳率':           f'{abs_rate:.1%}',
        '绿电占比':         f'{green_ratio:.1%}',
        '上网率':           f'{export_rate:.1%}',
        '年收益(万元)':     round(res['年运营现金流(万元)'], 1),
        '总投资(万元)':     round(res['总投资(万元)'], 0),
        # IRR/NPV 由 xlwings 经评模板填入
        '全投资IRR(%)':     None, '全投资NPV(万元)': None, '全投资回收期(年)': None,
        '资本金IRR(%)':     None, '资本金NPV(万元)': None, '资本金回收期(年)': None,
        '_res':             res,
    }


def extract_seller_result(res, contract_name, p_sell_8760, spot_8760, avoided_8760,
                           factory_name, pv_only=False):
    """售电合同结果后处理（对标 pipeline/lp.py::extract_breakdown）.

    三字段拆解:
      绿电售电收入 = Σ green[t] × P_sell[t]       (卖方主要收入)
      上网套利     = Σ export[t] × Spot[t]         (余电上网套利)
      企业省钱     = Σ green[t] × (P_avoided[t] − P_sell[t])  (用户侧节省)
    """
    if res.get('状态') != 'Optimal':
        return None
    green, export, curtail, pv_out, load = _hourly_arrays(res)
    abs_rate, green_ratio, export_rate = extract_rates(res)

    # 万元/年
    sell_rev   = float((green * p_sell_8760).sum()) / 1e4
    export_rev = float((export * spot_8760).sum())  / 1e4
    ent_save   = float((green * (avoided_8760 - p_sell_8760)).sum()) / 1e4

    return {
        '厂区':               factory_name,
        '方案':               '纯光伏' if pv_only else '光储',
        '合同':               contract_name,
        'P_sell均价':         round(float(p_sell_8760.mean()), 4),
        '光伏(MWp)':          round(res['光伏容量(kW)'] / 1000, 2),
        '储能(MWh)':          round(res['储能容量(kWh)'] / 1000, 2),
        '消纳率':             f'{abs_rate:.1%}',
        '绿电占比':           f'{green_ratio:.1%}',
        '上网率':             f'{export_rate:.1%}',
        '绿电售电收入(万)':   round(sell_rev, 1),
        '上网套利(万)':       round(export_rev, 1),
        '售电方年CF(万)':     round(res['年运营现金流(万元)'], 1),
        '企业省钱(万)':       round(ent_save, 1),
        '总投资(万)':         round(res['总投资(万元)'], 0),
        '全投资IRR(%)':       None, '全投资NPV(万)': None, '全投资回收期(年)': None,
        '资本金IRR(%)':       None, '资本金NPV(万)': None, '资本金回收期(年)': None,
        '_res':               res,
    }
