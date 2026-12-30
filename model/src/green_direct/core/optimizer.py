# -*- coding: utf-8 -*-
"""
绿电直连定容优化器
版本: v1.0  日期: 20260323

商业模式 (case_id):
  1 = 新政合规 EMC + 新两部制 (1192号文)
  2 = 避险保留 EMC + 老两部制
  3 = EMC 商务博弈 (第三方分润)
  4 = 固定PPA全额托管
  5 = 售电公司，默认锁定项目收益后优化工厂电费

支持四种情景 (scenario):
  baseline         = 35% 绿电渗透
  data_center      = 80% 绿电渗透 (算力集群)
  zero_carbon_park = 90% 绿电渗透 (零碳园区)
  green_hydrogen   = 100% 绿电 (绿氢/绿氨)
"""

import sys
import os
import numpy as np
import pandas as pd
import pulp as pl

try:
    import numpy_financial as npf
except ImportError:
    npf = None


def _make_cbc_solver(**kwargs):
    """PyInstaller 兼容：frozen 时显式传入 cbc.exe 路径"""
    if getattr(sys, 'frozen', False):
        cbc = os.path.join(sys._MEIPASS, 'pulp', 'solverdir', 'cbc', 'win', 'i64', 'cbc.exe')
        if os.path.exists(cbc):
            return pl.PULP_CBC_CMD(path=cbc, **kwargs)
    return pl.PULP_CBC_CMD(**kwargs)


# ─────────────────────────────────────────────────────────────
def _solve_dispatch(prob, gap):
    """两阶段使用相同求解器策略，拒绝仅有可行解的超时结果。"""
    threads = int(os.environ.get('HIGHS_THREADS', os.cpu_count() or 4))
    options = dict(timeLimit=600, gapRel=gap, msg=False, threads=threads)
    for factory in (pl.HiGHS, _make_cbc_solver):
        try:
            prob.solve(factory(**options))
        except pl.PulpSolverError:
            continue
        if prob.status in (pl.LpStatusInfeasible, pl.LpStatusUnbounded):
            return False
        if prob.status == pl.LpStatusOptimal and prob.sol_status == pl.LpSolutionOptimal:
            return True
    return False


def _optimize_factory(prob, assets, grid, load, sell, buy, demand_rate, gap,
                      timestamps=None):
    """锁定第一阶段装机和卖方收益，以工厂实际支付为第二目标。"""
    primary = prob.objective
    target = primary.valueOrDefault()
    # 保存第一阶段完整解快照，供非零 MIP 间隙回退或校验兜底
    snapshot = {v: v.value() for v in prob.variables()}
    for asset in assets:
        asset.fixValue()
    # 卖方目标为最小化 (-利润)，使用带数值容差的不等式锁定收益不劣化，避免精确浮点等式触发数值不可行
    tol = max(1e-8, min(1e-3, abs(target) * 1e-10))
    prob += primary <= target + tol, 'LockSellerObjective'

    # Constant capacity fees do not affect dispatch. Include contract payments even
    # when the seller also exports or the direct price varies between hours.
    bill = pl.lpSum((float(b) - float(a)) * x for x, a, b in zip(grid, sell, buy))
    bill += float(np.dot(load, sell))
    first_grid = np.array([x.value() for x in grid])
    first_bill = pl.value(bill)
    if demand_rate:
        if timestamps is not None and len(timestamps) == len(grid):
            months = pd.DatetimeIndex(timestamps).to_period('M')
        else:
            months = pd.date_range('2025-01-01', periods=len(grid), freq='h').to_period('M')
        for month in months.unique():
            idx = np.flatnonzero(months == month)
            peak = pl.LpVariable(f'FactoryPeak_{idx[0]}', lowBound=0)
            for t in idx:
                prob += grid[t] <= peak
            bill += demand_rate * peak
            first_bill += demand_rate * max(first_grid[idx])

    prob.setObjective(bill)
    try:
        solved = _solve_dispatch(prob, gap)
        actual = primary.valueOrDefault() if solved else None
        final_bill = bill.valueOrDefault() if solved else None
        # 若因非零 MIP 间隙(无热启动)导致第二阶段未优于第一阶段，则以 gap=0 重算一次；
        # 若仍无改进则回退至第一阶段解，避免误抛 RuntimeError。
        if (not solved or final_bill > first_bill + 0.01) and gap > 0:
            solved = _solve_dispatch(prob, 0.0)
            actual = primary.valueOrDefault() if solved else None
            final_bill = bill.valueOrDefault() if solved else None
        if not solved:
            raise RuntimeError('工厂节费阶段未取得最优解')
        if actual > target + max(0.01, tol):
            raise RuntimeError('项目收益锁定校验失败')
        if final_bill > first_bill + 0.01:
            for v, val in snapshot.items():
                v.varValue = val
            actual = target
            final_bill = first_bill
        return {
            '一阶段项目目标值(元)': -target,
            '二阶段项目目标值(元)': -actual,
            '一阶段工厂可变电费(元)': first_bill,
            '二阶段工厂可变电费(元)': final_bill,
            '工厂增量节费(元)': first_bill - final_bill,
        }, first_grid
    finally:
        # Downstream financial calculations must never read the buyer objective.
        prob.setObjective(primary)


DEFAULT_PARAMS = {
    'seller_two_stage': True,    # Case 5；False 仅计算第一阶段
    'seller_mip_gap': 0.005,     # 求解器相对间隙；不用于放宽收益等式
    # 成本参数
    'costw': 4000,          # 风电单位成本 (元/kW)
    'costs': 2850,          # 光伏单位成本 (元/kW)
    'costb': 800,           # 储能单位成本 (元/kWh) — 单一口径(optimize_duration=False 时用)
    # ── 交直流分开定容 (optimize_duration=True): 储能拆能量(电芯,元/kWh) + 功率(PCS,元/kW) ──
    'optimize_duration': False,  # 开=优化时长系统(Pb自由), 关=固定C比(dl)按单一costb
    'costb_dc': 500,        # 电芯(直流/能量) 元/kWh
    'costb_ac': 200,        # PCS(交流/功率)  元/kW
    'duration_min_h': 2.0,  # 时长下限 h (Cb ≥ 2·Pb)
    'duration_max_h': 10.0, # 时长上限 h (Cb ≤ 10·Pb)
    'duration_integer': True,   # 时长只能取整数小时(2,3,…,10); False=连续
    # 降申报需量·边际递减(单独开关): 削减深度分档、credit 递减(占峰值的档位边界+各档credit)
    'demand_reduction_diminishing': False,
    'demand_band_edges':   [1.0, 0.95, 0.85, 0.70],  # 各档边界(占峰值), 末=floor
    'demand_band_credits': [1.0, 0.60, 0.30],         # 各档 credit(容量费省钱折算)
    # ── 衰减模型（对齐经评）──
    'cycle_life':        10000,  # 循环寿命（次）；经评15年无换电池场景=10000
    'EOL':               0.70,   # 寿命终止容量保持率；经评15年无换=0.70
    'DOD':               0.95,   # 放电深度；经评B14=0.95，用于推算可用容量基准
    'replace_battery':   False,  # 是否更换电池
    'replace_cost_ratio':0.60,   # 换电池成本 = 初始电池成本 × 此系数（无BOS）
    'sim_years':         20,     # 逐年模拟年数
    'life_wind': 15,
    'life_pv': 15,
    'life_batt': 12,
    'discount_rate': 0.06,
    'om_rate': 0.02,
    'project_years': 20,
    # 技术参数
    'storage_eff': 0.92,
    'discharge_limit': 0.25,    # 最大放电率 (C) — 4h系统
    'absorption_ratio': 0.60,   # 最低自消纳比例
    'round_trip_eff': 0.85,
    'DEFAULT_MAX_CYCLES': 700,  # 年循环次数上限(模板口径: 年放电量 ÷ (容量×DOD×放电效率))
    # 商务参数
    'EMC_DISCOUNT': 0.60,       # EMC给业主的折扣
    'EMC_SHARE': 1.0,           # EMC承担容量费比例
    'COAL_PRICE_RATIO': 0.35,   # 余电上网 = 市场价 × 此系数
    'PPA_PRICE': 0.53,          # 固定PPA电价
    # 费率（1192号文：冀北 110kV 两部制，来源：冀北202601代理购电价格表）
    # ── 两部制基本电费: 容量制/需量制 二选一, 费率口径不同不可混用 ──
    'PRICE_CAP_OLD': 21.6,      # 容量电价 元/kVA·月 → 乘【变压器/接入容量】, 与调度无关
    'PRICE_DEMAND':  32.4,      # 需量电价 元/kW·月  → 乘【申报需量】, 削峰可压低 (常规=容量×1.5)
    'BASIC_FEE_BASIS': 'demand',  # 'demand'(按需量, 默认) / 'capacity'(按容量)
    'PRICE_TD_VOL': 0.0972,     # 电度输配电价 元/kWh（1192下折入容量费）
    'AVG_LOAD_FACTOR': 0.5,     # 省级平均负荷率（冀北暂未公布，项目可覆盖）
    'HOURS_MONTH': 730,
    # 1192号文新增费率（冀北 110kV，2026年1月）
    'SYS_OPS_FEE': 0.037,       # 系统运行费 元/kWh（仅下网电量）
    'LINE_LOSS_FEE': 0.016433,  # 上网环节线损费 元/kWh（下网+上网电量）
    'GOV_FUND_FEE': 0.024069,   # 政府性基金及附加 元/kWh（所有电量）
    'HIST_DEV_FEE': -0.016618,  # 历史偏差电费 元/kWh
    # 资产上限
    'MAX_CAPACITY_KW_w': 1_000_000,
    'MAX_CAPACITY_KW_s': 1_000_000,
    'MAX_CAPACITY_KW_b': 1_000_000,
    # 电网
    'DEFAULT_TRANSFORMER_CAP': 63_000,
    # 上网比例
    'EXPORT_LIMIT_RATIO': 0.20,
    # 不优化下网电: 储能放电不得顶替下网电量(s2l=0, 放电只能上网)。
    #   语义 = 下网侧属于用户原有供电合同, 绿电直连项目不计这部分降本;
    #   下网电 = 负荷 − 风光直供, 完全被动。会显著改变定容(储能通常变小)。
    'NO_STORAGE_TO_LOAD': False,
}

SCENARIO_RATIO = {
    'baseline':         0.35,
    'data_center':      0.80,
    'zero_carbon_park': 0.90,
    'green_hydrogen':   1.00,
}

CASE_NAMES = {
    1: '新政合规(1192)',
    2: '老政避险',
    3: 'EMC博弈',
    4: '固定PPA托管',
    5: '纯绿电直供(分档)',
    6: '业主自投(1192)',
    7: '业主自投·自发自用降本',
}

# ─────────────────────────────────────────────────────────────
# 数据加载
# ─────────────────────────────────────────────────────────────
COLUMN_ALIASES = {
    'time':        ['时间', 'Time', 'Datetime', 'datetime', '日期', 'Date'],
    'load_kw':     ['负荷(kW)', 'Load_kW', '负荷', '用电负荷', '负荷功率', 'load_kw'],
    'wind_cf':     ['风电容量因子', 'Wind_CF', '风电CF', '风电出力系数', 'wind_cf', 'WindCF'],
    'pv_cf':       ['光伏容量因子', 'PV_CF', '光伏CF', '光伏出力系数', 'pv_cf', 'PVCF'],
    'grid_price':  ['电网购电价(元/kWh)', 'Grid_Price', '购电价', '电网电价', 'grid_price'],
    'spot_sell':   ['现货售电价(元/kWh)', 'Spot_Price_Sell', '现货价', '售电价', 'spot_sell'],
    'proxy_price': ['代理购电价(元/kWh)', 'Proxy_Price', '代理购电价', 'proxy_price'],
    'grid_limit':  ['电网限额(kW)', 'Grid_Limit_kW', '并网限制', '上网限制', 'grid_limit'],
}


def load_data_from_df(df: pd.DataFrame) -> dict:
    """
    从 DataFrame 加载绿电直连所需数据。
    返回 data dict: T, D_u, p, alpha_wind, alpha_pv, spot_sell_array, grid_limit_profile
    """
    # 标准化列名
    col_map = {}
    for field, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            for col in df.columns:
                if col.strip() == alias:
                    col_map[field] = col
                    break
            if field in col_map:
                break

    def get_col(field, default=None):
        c = col_map.get(field)
        if c and c in df.columns:
            return df[c].values.astype(float)
        return default

    T = len(df)
    D_u = get_col('load_kw', np.zeros(T))
    p   = get_col('grid_price', np.ones(T) * 0.6)

    alpha_wind_raw = get_col('wind_cf')
    alpha_pv_raw   = get_col('pv_cf', np.zeros(T))

    # Wind_CF: 全NaN -> 关闭风电
    if alpha_wind_raw is None or np.all(np.isnan(alpha_wind_raw)):
        alpha_wind = np.zeros(T)
        has_wind = False
    else:
        alpha_wind = np.nan_to_num(alpha_wind_raw, nan=0.0).clip(0)
        has_wind = True

    alpha_pv = np.nan_to_num(alpha_pv_raw, nan=0.0).clip(0)
    has_pv   = not np.all(alpha_pv == 0)

    spot_sell_raw = get_col('spot_sell')
    if spot_sell_raw is not None and not np.all(np.isnan(spot_sell_raw)):
        spot_sell = np.nan_to_num(spot_sell_raw, nan=0.0)
        has_spot  = True
    else:
        spot_sell = None
        has_spot  = False

    proxy_price_raw = get_col('proxy_price')
    if proxy_price_raw is not None and not np.all(np.isnan(proxy_price_raw)):
        proxy_price = np.nan_to_num(proxy_price_raw, nan=0.0)
        has_proxy   = True
    else:
        proxy_price = None
        has_proxy   = False

    grid_limit_raw = get_col('grid_limit')
    if grid_limit_raw is not None and not np.all(np.isnan(grid_limit_raw)):
        grid_limit_profile = np.nan_to_num(grid_limit_raw, nan=DEFAULT_PARAMS['DEFAULT_TRANSFORMER_CAP'])
    else:
        grid_limit_profile = None

    return {
        'T': T,
        'D_u': D_u,
        'p': p,
        'alpha_wind': alpha_wind,
        'alpha_pv': alpha_pv,
        'spot_sell': spot_sell,
        'has_spot': has_spot,
        'proxy_price': proxy_price,
        'has_proxy': has_proxy,
        'has_wind': has_wind,
        'has_pv': has_pv,
        'grid_limit_profile': grid_limit_profile,
    }


# ─────────────────────────────────────────────────────────────
# 核心优化器
# ─────────────────────────────────────────────────────────────
class GreenDirectOptimizer:
    """
    绿电直连定容优化器

    用法::

        opt = GreenDirectOptimizer(params, data)
        res = opt.run(case_id=1, assets_config={...}, scenario='baseline')
    """

    def __init__(self, params: dict, data: dict, callback=None):
        self.p = {**DEFAULT_PARAMS, **params}
        self.data = data
        self.cb = callback or (lambda m: None)

        # 预计算年化成本系数
        dr = self.p['discount_rate']

        def crf(life):
            if dr == 0 or life == 0:
                return 1.0 / max(life, 1)
            return dr / (1 - (1 + dr) ** (-life))

        self.p['cost_wind_annual'] = self.p['costw'] * crf(self.p['life_wind'])
        self.p['cost_pv_annual']   = self.p['costs'] * crf(self.p['life_pv'])
        self.p['cost_batt_annual'] = self.p['costb'] * crf(self.p['life_batt'])
        # 交直流分开定容: 电芯(能量)/PCS(功率) 各自年化
        self.p['cost_batt_dc_annual'] = self.p.get('costb_dc', self.p['costb']) * crf(self.p['life_batt'])
        self.p['cost_batt_ac_annual'] = self.p.get('costb_ac', 0.0) * crf(self.p['life_batt'])

        # 1192号文容量费拆分：
        #   月度容量电费 = 基本电费(可变/固定, 见下) + 变压器容量 × 电量电价×负荷率×730
        #   第二项按变压器容量固定(1192新增, 与调度无关)
        #
        # 基本电费第一项按【计费方式】二选一 —— 这两个费率口径不同, 历史上曾共用一个数导致混淆:
        #   demand(按需量)   : 申报需量(kW)   × 需量电价(元/kW·月)   ← LP 可削峰压低
        #   capacity(按容量) : 变压器容量(kVA) × 容量电价(元/kVA·月) ← 常数, 削峰无用
        _basis = str(self.p.get('BASIC_FEE_BASIS', 'demand')).lower()
        if _basis == 'capacity':
            # 按容量计费: 基本电费与申报需量无关 → 关掉降申报需量(削峰省不到钱)
            self.p['CAP_DEMAND_RATE'] = 0.0
            self.p['CAP_BY_CAPACITY_RATE'] = float(self.p['PRICE_CAP_OLD'])
            self.p['optimize_declared_demand'] = False
            self.p['count_demand_saving'] = False
        else:
            # 按需量计费: 用需量电价; 未显式给出时回退容量电价并告警(口径不同, 会低估约1/3)
            _dr = self.p.get('PRICE_DEMAND')
            if _dr is None:
                _dr = float(self.p['PRICE_CAP_OLD'])
                print(f"  [!] 未给需量电价, 暂用容量电价 {_dr} 顶替 —— 两者口径不同"
                      f"(常规 需量≈容量×1.5), 按需量计费会低估基本电费, 建议显式填写")
            self.p['CAP_DEMAND_RATE'] = float(_dr)      # 元/kW·月, 可变部分
            self.p['CAP_BY_CAPACITY_RATE'] = 0.0
        self.p['CAP_FIXED_RATE'] = (                          # 元/kVA/月，固定部分
            self.p['PRICE_TD_VOL'] * self.p['AVG_LOAD_FACTOR'] * self.p['HOURS_MONTH']
        )
        # 兼容旧接口
        if 'MONTHLY_CAP_PRICE_NEW' not in params:
            self.p['MONTHLY_CAP_PRICE_NEW'] = self.p['CAP_DEMAND_RATE'] + self.p['CAP_FIXED_RATE']

        # 单一制(vs 1192 新两部制): 项目按单一电量电价结算, 删掉容量电费(需量可变+固定)在优化与经评中的全部角色.
        #   两部制 = 电量价 + 申报需量×需量电价×12; 单一制 = 只有电量价, 无容量电费.
        if bool(self.p.get('single_tariff', False)):
            self.p['CAP_DEMAND_RATE'] = 0.0
            self.p['CAP_BY_CAPACITY_RATE'] = 0.0              # 单一制无基本电费(容量制口径也清零)
            self.p['CAP_FIXED_RATE'] = 0.0
            self.p['cap_fixed_on_transformer'] = False        # 不计固定容量费
            self.p['count_demand_saving'] = False             # 无需量费可省
            self.p['optimize_declared_demand'] = False        # 无容量费可削, 关掉降申报需量
            self.p['MONTHLY_CAP_PRICE_NEW'] = 0.0
            self.p['legacy_two_part_tariff'] = False          # 单一制压制两部制(新/传统)全部逻辑, 三选一互斥

        # 降申报需量特性: 开后必须把削峰省的需量容量费计入年降本(否则LP削了峰但财评不认账).
        if bool(self.p.get('optimize_declared_demand', False)):
            self.p['count_demand_saving'] = True

    # ------------------------------------------------------------------
    def run(self, case_id: int = 1, assets_config: dict = None,
            scenario: str = 'baseline') -> dict:
        """
        运行优化。

        assets_config 格式::

            {
                'wind': {'min': 200000, 'max': 200000},  # 固定存量风电
                'pv':   {'min': 0,      'max': 500000},
                'batt': {'min': 0,      'max': 1_000_000},
            }

        返回包含 状态, 风电容量(kW), 光伏容量(kW), 储能容量(kWh),
        IRR(%), NPV(万元), logs 等字段的 dict.
        """
        p   = self.p
        data = self.data
        T   = data['T']
        D_u = data['D_u']
        gp  = data['p']                   # grid purchase price

        # TARGET_GREEN_RATIO 可由 params 直接覆盖（0 = 关闭此约束）
        if 'TARGET_GREEN_RATIO' in p and p['TARGET_GREEN_RATIO'] >= 0:
            target_green_ratio = float(p['TARGET_GREEN_RATIO'])
        else:
            target_green_ratio = SCENARIO_RATIO.get(scenario, 0.35)

        # ABSORPTION_RATIO 允许 0 以关闭消纳约束
        absorption_ratio = float(p.get('absorption_ratio', 0.60))

        self.cb(f"Case {case_id} ({CASE_NAMES.get(case_id,'?')}) | 情景: {scenario} | 绿电目标: {target_green_ratio*100:.0f}% | 消纳下限: {absorption_ratio*100:.0f}%")

        # ── 资产边界 ──
        if assets_config is None:
            assets_config = {
                'wind': {'min': 0, 'max': p['MAX_CAPACITY_KW_w']},
                'pv':   {'min': 0, 'max': p['MAX_CAPACITY_KW_s']},
                'batt': {'min': 0, 'max': p['MAX_CAPACITY_KW_b']},
            }
        min_w = assets_config.get('wind', {}).get('min', 0)
        max_w = assets_config.get('wind', {}).get('max', p['MAX_CAPACITY_KW_w'])
        min_s = assets_config.get('pv', {}).get('min', 0)
        max_s = assets_config.get('pv', {}).get('max', p['MAX_CAPACITY_KW_s'])
        min_b = assets_config.get('batt', {}).get('min', 0)
        max_b = assets_config.get('batt', {}).get('max', p['MAX_CAPACITY_KW_b'])

        self.cb(f"  资产边界 风:{min_w}-{max_w}kW 光:{min_s}-{max_s}kW 储:{min_b}-{max_b}kWh")

        alpha_wind = data['alpha_wind']
        alpha_pv   = data['alpha_pv']

        # 卖电价格向量
        # 优先级: params['P_SELL']（固定绿电售价）> spot_sell列 > COAL_PRICE_RATIO×购电价
        _p_sell_fixed = float(p.get('P_SELL', 0))
        if _p_sell_fixed > 0:
            p_sell_arr = np.full(len(gp), _p_sell_fixed)
            self.cb(f"  使用固定绿电售价 {_p_sell_fixed:.4f} 元/kWh")
        elif data['has_spot'] and data['spot_sell'] is not None:
            p_sell_arr = np.asarray(data['spot_sell'], dtype=float)
            self.cb(f"  使用现货售电价 (均值 {np.mean(p_sell_arr):.4f} 元/kWh)")
        else:
            p_sell_arr = np.array(gp) * p['COAL_PRICE_RATIO']
            self.cb(f"  使用固定回售电价 ({p['COAL_PRICE_RATIO']}×市场价)")
        # ── 上网折扣系数(交易能力受限, 经评可调) ──
        #   设计约定: 标准输入传【原始/未处理节点电价】(真实市场出清价), log 亦显示原始值, 不误导.
        #   上网(卖侧)结算价 = 原始节点 × SPOT_EXPORT_FACTOR(默认1.0; 秦淮等市场化口径设0.7, 反映交易能力受限).
        #   买侧(代购/下网 gp)不打折(全额市场电量价 + 杂费), 由标准输入 gp 列直接给.
        p_sell_raw = np.asarray(p_sell_arr, dtype=float).copy()   # 原始节点(市场出清)价, 供 log/展示
        _spot_factor = float(p.get('SPOT_EXPORT_FACTOR', 1.0) or 1.0)
        if _spot_factor != 1.0:
            p_sell_arr = p_sell_arr * _spot_factor               # 上网结算价 = 原始 × 折扣
            self.cb(f"  上网折扣系数 {_spot_factor} → 上网结算价均值 {np.mean(p_sell_arr):.4f} (原始节点均值 {np.mean(p_sell_raw):.4f})")

        p_energy_only = np.asarray(gp, dtype=float) - p['PRICE_TD_VOL']   # 下网电量价; 负电价按原值(2026-09-15 前裁 0)

        transformer_cap = p['DEFAULT_TRANSFORMER_CAP']
        grid_limit_profile = data.get('grid_limit_profile')

        # ── LP 问题 ──
        prob = pl.LpProblem(f"GreenDirect_Case{case_id}", pl.LpMinimize)

        Cw = pl.LpVariable("Cw", min_w, max_w)
        Cs = pl.LpVariable("Cs", min_s, max_s)
        Cb = pl.LpVariable("Cb", min_b, max_b)
        C_grid = pl.LpVariable("C_grid", 0, transformer_cap)
        # 交直流分开定容: 储能功率 Pb(kW) 自由; 关时 Pb 隐含 = dl×Cb(固定C比)
        _opt_dur = bool(p.get('optimize_duration', False))
        _dur_int = bool(p.get('duration_integer', True))   # 时长只能取整数小时(默认)
        _durs = list(range(int(p.get('duration_min_h', 2)), int(p.get('duration_max_h', 10)) + 1))
        if _opt_dur:
            Pb = pl.LpVariable("Pb", 0, transformer_cap)
            if _dur_int and len(_durs) >= 1:
                # 整数时长: 功率按档位拆 Pbk, 恰选一档 → Cb=k·Pb 只能整数 k(单系统离散选择).
                Pbk = {k: pl.LpVariable(f"Pbk_{k}", 0, transformer_cap) for k in _durs}
                ydur = {k: pl.LpVariable(f"ydur_{k}", cat='Binary') for k in _durs}

        # 降申报需量·边际递减(可选, 单独开关): 削减深度分档, 档位 credit 递减 → 深削边际价值下降,
        #   反映不可断电数据中心对深削的风险厌恶. 概念 concave, 纯 LP(credit 递减 ⇒ LP 自然先填浅档).
        _dd_on   = bool(p.get('optimize_declared_demand', False))
        _dd_dim  = bool(p.get('demand_reduction_diminishing', False)) and _dd_on
        if _dd_dim:
            _peak_load = float(np.max(D_u))
            _edges   = list(p.get('demand_band_edges',   [1.0, 0.95, 0.85, 0.70]))  # 占峰值; 首=1.0
            _credits = list(p.get('demand_band_credits', [1.0, 0.60, 0.30]))         # 各档 credit
            _bands = []   # (变量, 容量kW, credit)
            for _i in range(len(_credits)):
                _cap_i = (_edges[_i] - _edges[_i + 1]) * _peak_load
                _dvar = pl.LpVariable(f"dshave_{_i}", 0, max(0.0, _cap_i))
                _bands.append((_dvar, _cap_i, float(_credits[_i])))

        Xw    = [pl.LpVariable(f"Xw_{t}",    0) for t in range(T)]
        cur_w = [pl.LpVariable(f"cur_w_{t}", 0) for t in range(T)]  # 弃风量
        Xs    = [pl.LpVariable(f"Xs_{t}",    0) for t in range(T)]
        cur_s = [pl.LpVariable(f"cur_s_{t}", 0) for t in range(T)]  # 弃光量
        Xg    = [pl.LpVariable(f"Xg_{t}",    0) for t in range(T)]
        Dg    = [pl.LpVariable(f"Dg_{t}",    0) for t in range(T)]
        rel   = [pl.LpVariable(f"rel_{t}",   0) for t in range(T)]
        inj   = [pl.LpVariable(f"inj_{t}",   0) for t in range(T)]
        S     = [pl.LpVariable(f"S_{t}",     0) for t in range(T)]

        # ── 年化投资（仅增量） ──
        inv_wind = (Cw - min_w) * p['cost_wind_annual']
        inv_pv   = (Cs - min_s) * p['cost_pv_annual']
        if _opt_dur:
            inv_batt = (Cb - min_b) * p['cost_batt_dc_annual'] + Pb * p['cost_batt_ac_annual']
        else:
            inv_batt = (Cb - min_b) * p['cost_batt_annual']
        cost_invest = (inv_wind + inv_pv + inv_batt) * T / 8760

        # ── 目标函数 ──
        eff = p['storage_eff']

        if case_id == 1:
            revenue_load    = sum(D_u[t] * p['EMC_DISCOUNT'] * gp[t] for t in range(T))
            cost_grid_e     = sum(Xg[t] * p_energy_only[t] for t in range(T))
            cost_grid_cap   = C_grid * p['MONTHLY_CAP_PRICE_NEW'] * 12 * (T / 8760)
            revenue_out     = sum(Dg[t] * p_sell_arr[t] for t in range(T))
            prob += -(revenue_load - (cost_grid_e + cost_grid_cap) + revenue_out - cost_invest)

        elif case_id == 2:
            revenue_load    = sum(D_u[t] * p['EMC_DISCOUNT'] * gp[t] for t in range(T))
            cost_grid_e     = sum(Xg[t] * p_energy_only[t] for t in range(T))
            cost_td         = sum(D_u[t] * p['PRICE_TD_VOL'] for t in range(T))
            cost_grid_cap   = C_grid * p['PRICE_CAP_OLD'] * 12 * (T / 8760)
            revenue_out     = sum(Dg[t] * p_sell_arr[t] for t in range(T))
            prob += -(revenue_load - (cost_grid_e + cost_td + cost_grid_cap) + revenue_out - cost_invest)

        elif case_id == 3:
            revenue_client  = sum((D_u[t] - Xg[t]) * gp[t] * p['EMC_DISCOUNT'] for t in range(T))
            revenue_out     = sum(Dg[t] * p_sell_arr[t] for t in range(T))
            cost_cap_share  = C_grid * p['MONTHLY_CAP_PRICE_NEW'] * 12 * (T / 8760) * p['EMC_SHARE']
            prob += -(revenue_client + revenue_out - cost_cap_share - cost_invest)

        elif case_id == 4:
            ppa = p['PPA_PRICE']
            revenue_load    = sum(D_u[t] * ppa for t in range(T))
            cost_grid_e     = sum(Xg[t] * p_energy_only[t] for t in range(T))
            cost_grid_cap   = C_grid * p['MONTHLY_CAP_PRICE_NEW'] * 12 * (T / 8760)
            revenue_out     = sum(Dg[t] * p_sell_arr[t] for t in range(T))
            prob += -(revenue_load + revenue_out - (cost_grid_e + cost_grid_cap) - cost_invest)

        elif case_id == 5:
            # 纯绿电直供：按分档电价收费。1192 费用分摊口径可配 (见下两开关)。
            #
            # ── 1192 费用归属 (2026-06-27, 山西可研口径为准) ──
            # 可研 §9.2 用户购电价格对比表铁证: 绿电直供 系统运行费=0、线损=0 (全豁免);
            # 输配+政府基金是用户过网费(收用户、缴电网/政府, 项目不留); 项目只留电源价.
            #   cap_fee_to_project   容量费(申报需量) 是否算项目头上.
            #       True  = 旧口径, C_grid×需量电价×12 进项目成本 (压利润)
            #       False = 可研口径, 容量费归用户(并网容量本就用户的), 项目不背;
            #               仅用极小 pin 让 C_grid 落到 max(Xg) 以正确上报申报需量.
            #   proj_per_kwh_fee_basis  项目侧"每kWh过网费"计费基数:
            #       'none'          = 可研口径(默认标准流程), 绿电直供豁免, 项目 0 元/kWh
            #       'grid_import'   = 旧口径, 系统运行费按【下网电量 Xg】算项目头上
            #       'storage_charge'= 系统运行费+政府基金按【储能充电 Σinj】算项目头上
            sys_op_rate   = float(p.get('SYSTEM_OP_RATE', 0.0))   # 元/kWh
            gov_fund_rate = float(p.get('GOV_FUND_FEE', 0.0))     # 元/kWh
            cap_fixed_include = bool(p.get('CAP_FIXED_INCLUDE', False))  # 是否扣电量折入容量
            cap_fee_to_project = bool(p.get('cap_fee_to_project', True))
            fee_basis = str(p.get('proj_per_kwh_fee_basis', 'grid_import'))
            # 绿电直供价: 优先逐时数组 (标准输入), 否则标量 P_SELL (老调用)
            _gd_arr = data.get('green_direct_price')
            if _gd_arr is not None and len(_gd_arr) == T:
                sell_vec = np.asarray(_gd_arr, dtype=float)
            else:
                sell_vec = np.full(T, float(p.get('P_SELL', 0.40)))
            if p.get('SELL_FLOOR_GRID', False):
                # 用户拒绝时按当期代理购电价成交，有效售价 = min(售价, grid_price[t])
                sell_vec = np.minimum(sell_vec, np.array(gp))
            revenue_green = sum((D_u[t] - Xg[t]) * float(sell_vec[t]) for t in range(T))
            revenue_out   = sum(Dg[t] * p_sell_arr[t] for t in range(T))
            # 容量费
            if cap_fee_to_project:
                cost_cap_demand = C_grid * p['CAP_DEMAND_RATE'] * 12 * (T / 8760)
                cost_cap_fixed  = (C_grid * p['CAP_FIXED_RATE'] * 12 * (T / 8760)
                                   if cap_fixed_include else 0)
            else:
                # 用户承担的费用不进入项目收益；申报峰值从最终下网序列读取。
                cost_cap_demand = 0
                cost_cap_fixed  = 0
            # 项目侧每 kWh 过网费 (可研: 绿电直供豁免 → 0)
            if fee_basis == 'storage_charge':
                cost_sys_op = sum(inj[t] * (sys_op_rate + gov_fund_rate) for t in range(T))
            elif fee_basis == 'none':
                cost_sys_op = 0
            else:  # 'grid_import' 旧口径
                cost_sys_op = sum(Xg[t] * sys_op_rate for t in range(T))
            prob += -(revenue_green + revenue_out
                      - cost_cap_demand - cost_cap_fixed - cost_sys_op
                      - cost_invest)

        elif case_id == 6:
            # 业主自投/1192号文：自发自用节省购电成本 + 余电上网
            # 避免成本 = 代理购电价格（含输配、政府基金等综合到户电价）
            #           若未传入代理价则退回 clearing + sys_op + line_loss
            # 上网收益 = 实时节点电价（p_sell_arr，含 spot_sell 列时自动使用）
            if data.get('has_proxy') and data['proxy_price'] is not None:
                _eff_buy = data['proxy_price']
                self.cb(f"  case6: 使用代理购电价 (均值 {np.mean(_eff_buy):.4f} 元/kWh)")
            else:
                sys_op_rate   = float(p.get('SYS_OP_RATE',   0.0401))
                line_loss_rate= float(p.get('LINE_LOSS_RATE', 0.0164))
                _eff_buy = np.array(gp) + sys_op_rate + line_loss_rate
                self.cb(f"  case6: 代理购电价未传入，使用 clearing+fees (均值 {np.mean(_eff_buy):.4f} 元/kWh)")
            revenue_self = sum((D_u[t] - Xg[t]) * float(_eff_buy[t]) for t in range(T))
            revenue_out  = sum(Dg[t] * float(p_sell_arr[t]) for t in range(T))
            # 申报需量成本 (1192 号文可变部分): 默认关 (兼容旧基线)
            # 开关 optimize_cap_demand=True 后 LP 会主动削峰压低 C_grid
            if p.get('optimize_cap_demand', False) and p.get('CAP_DEMAND_RATE', 0) > 0:
                cost_cap_demand_obj = C_grid * float(p['CAP_DEMAND_RATE']) * 12 * (T / 8760)
                self.cb(f"  case6: 申报需量进 objective (rate={p['CAP_DEMAND_RATE']} 元/kW/月)")
            else:
                cost_cap_demand_obj = 0
            prob += -(revenue_self + revenue_out - cost_cap_demand_obj - cost_invest)

        elif case_id == 7:
            # ── 业主自投·自发自用降本 (取代 IRR 联合反求, 无绿电结算) ──
            # 用户掏钱建风/光/储, 只为压自己电费: 没有绿电售价/结算.
            # 目标 = 最小化 [下网电成本 + 容量电费(需量,可削峰) + 新建电源年化造价 − 余电上网收入]
            #   下网电价 gp = 标准输入"负荷下网电价" = 到户综合价(含全栈), 直接用, 不再叠系统运行费/线损.
            #   余电上网 = 节点价 (算降本); 固定容量费(按变压器,常数)不进 LP, 后处理里加.
            #   其余政策约束(消纳/上网上限/渗透/铁律)全与 case5 共用, 不变.
            # ── 稳定供应保障费用制式 (2026-07 新规, 二选一) ──
            #   新两部制(默认): 下网电量不再交 per-kWh 输配(改 730 固定), 下网/自用避免按 (gp−输配电价) 计,
            #     输配只以 730 CAP_FIXED 出现一次(常数, 按接入容量×平均负荷率×730h折算, 不随调度变化,
            #     不影响 LP 决策), 杜绝双算. 开关 self_invest_strip_td 默认 True.
            #   传统两部制(可选, 给"可靠性要求高、需容量备份"的项目): 电量电费改为按【实际用电量(含
            #     自发自用)】× 电压等级电量电价标准整体缴纳, 即①下网电费不再豁免输配电度价(全额收 gp)
            #     ②自发自用电量(D_u−Xg)也要按 PRICE_TD_VOL 补收一笔"电量电费"(这是 Xg 的函数, 真正
            #     进 LP 目标, 会削弱自建绿电的边际经济性, 与新两部制"自发自用完全免这块钱"形成对比)
            #     ③不再收 CAP_FIXED_RATE 那个固定容量部分(逻辑上被电量电费取代, 避免双算).
            _legacy_two_part = bool(p.get('legacy_two_part_tariff', False))
            _strip_td = (not _legacy_two_part) and p.get('self_invest_strip_td', True)
            _td = float(p.get('PRICE_TD_VOL', 0.0)) if _strip_td else 0.0
            _gp_e = np.asarray(gp, dtype=float) - _td                         # 下网电量价(扣输配, 新两部制); 负电价按原值
            cost_grid_energy = sum(Xg[t] * float(_gp_e[t]) for t in range(T)) # 下网电费
            if _legacy_two_part:
                # 传统两部制: 自发自用电量(D_u−Xg)也按输配电度价补收电量电费(削弱自建绿电边际价值)
                _td_full = float(p.get('PRICE_TD_VOL', 0.0))
                cost_self_use_td = sum((D_u[t] - Xg[t]) * _td_full for t in range(T))
            else:
                cost_self_use_td = 0
            # ── 买卖互斥(绿电优先自用) 纯 LP 实现 ──
            #   套利时段(节点价 > 扣输配到户价 _gp_e)把【目标函数内】上网价置 -1, 使该时段上网严格
            #   无利可图 ⇒ LP 令 Dg=0(改自用/充储/弃电) ⇒ 不会又买又卖. 等价于 0/1 互斥, 但保持纯 LP(免 MILP, 快).
            #   注意: 仅目标函数用惩罚价; p_sell_arr(真实节点价)不动, 供日志/后处理结算 —— 日志绝不输出 -1.
            _p_sell_lp = np.asarray(p_sell_arr, dtype=float).copy()
            if bool(p.get('no_simul_import_export', False)):
                # 2026-11-25 改: 原来把套利时段上网价置 -1 —— 连【满足负荷后的真实余电】也宁可弃掉不上网,
                #   被上网/弃电约束逼着上网时后处理又按真实节点价记收入, 口径不一(卡弃电率反而"更省")。
                #   现改为: 套利时段 LP 内上网价封顶 = 下网边际成本 − ε。
                #   ⇒ 又买又卖每度净亏 ε, LP 不会做; 真实余电照样上网(LP 内按封顶价计, 偏保守), 不再白白弃电。
                #   下网边际成本 = _gp_e(新两部制) / _gp_e − 输配电度价(传统两部制: 多买 1 度少缴 1 度自用电量电费)。
                _buy_mc = _gp_e - (float(p.get('PRICE_TD_VOL', 0.0)) if _legacy_two_part else 0.0)
                _eps = 1e-4
                _arb_mask = _p_sell_lp > (_buy_mc - _eps)
                _p_sell_lp[_arb_mask] = _buy_mc[_arb_mask] - _eps
                self.cb(f"  买卖互斥(LP封顶): {int(_arb_mask.sum())} 个套利时段上网价封顶为下网边际成本−{_eps:g} (余电照常上网)")
            revenue_export   = sum(Dg[t] * float(_p_sell_lp[t]) for t in range(T))   # 余电上网(降本, 套利时段惩罚)
            # ── 真实风光储投资成本: 后税年化 (替代简单 CRF), 与 8% LCOE 同口径 ──
            # 简单 CRF 会低估投资(税前 1:1 比), 让 LP 过度建设、LCOE 贴到户价.
            # 后税年化系数 = 净投资现值占比 × CRF(目标IRR,年限)/(1−税) + 运维率, 把投资还原成
            # 税前收入口径(因运营省钱/上网都要交税), 投资相对更贵 ⇒ 定容更克制、LCOE 留出合理margin.
            _tgt = float(p.get('lcoe_target_irr', 0.08))     # 卡的全投资后税 IRR
            _tax = float(p.get('income_tax', 0.25))
            _yrs = int(p.get('project_years', 20))
            _dep = int(p.get('deprec_years', 15))
            _res = float(p.get('residual_rate', 0.05))
            _crf = _tgt / (1 - (1 + _tgt) ** (-_yrs)) if _tgt > 0 else 1.0 / max(_yrs, 1)
            _pv_shield = sum(((1 - _res) / max(_dep, 1)) * _tax / ((1 + _tgt) ** y)
                             for y in range(1, _dep + 1))
            _pv_res = _res / ((1 + _tgt) ** _yrs)
            _at_mult = (1 - _pv_shield - _pv_res) * _crf / (1 - _tax) + float(p.get('om_rate', 0.02))
            if _opt_dur:
                _batt_capex_raw = (Cb - min_b) * p.get('costb_dc', p['costb']) + Pb * p.get('costb_ac', 0.0)
            else:
                _batt_capex_raw = (Cb - min_b) * p['costb']
            cost_invest_at = ((Cw - min_w) * p['costw'] + (Cs - min_s) * p['costs']
                              + _batt_capex_raw) * _at_mult * (T / 8760)
            # 申报需量处理: 默认极小 pin 仅让 C_grid 落到 max(Xg) 上报峰值(不计经济性);
            #   optimize_declared_demand=True 时改成真实需量容量费 C_grid×需量电价×12,
            #   LP 会主动放储削电网尖峰、压低申报需量以省容量费(下限见 DeclaredDemandFloor).
            if _dd_dim:
                # 边际递减: 申报需量费按"峰值费 − 分档credit×削减量"计, 深档credit低 ⇒ 深削边际省钱少.
                _cdr_lp = float(p.get('CAP_DEMAND_RATE', 0.0) or 0.0)
                _credited_shave = pl.lpSum(_c * _dv for (_dv, _cap, _c) in _bands)
                cost_cgrid_pin = (_peak_load - _credited_shave) * _cdr_lp * 12 * (T / 8760)
            elif _dd_on:
                _cdr_lp = float(p.get('CAP_DEMAND_RATE', 0.0) or 0.0)   # 元/kW·月 (=容量电价)
                cost_cgrid_pin = C_grid * _cdr_lp * 12 * (T / 8760)
            else:
                cost_cgrid_pin = C_grid * 1e-3 * (T / 8760)
            _target_pb = p.get('target_payback')
            if _target_pb and float(_target_pb) > 0:
                # ── 内生卡回收期 (一次 LP): 最小化总投资, 约束 PB ≤ N ──
                # 等价"后税动态回收期=N"(N<折旧年限、项目盈利时精确): 第N年折现累计CF≥0
                #   ⟺ [S(1−税) − om(1−税) + dep×税] × 年金系数(r,N) ≥ 总造价 (PB≤N)
                # 为什么 min 总投资 而非 max S: PB≤N 下要"花最少钱按期回本"⇒ LP 被迫用最优调度
                # (次优调度降本少→需更多投资才回本→与 min投资 矛盾), 容量顶到刚好 PB=N 的最小值.
                # (反例: max S + PB≥N 会让 LP 灌大储能+次优调度卡 PB, 实测跑到上限, 错.)
                _N = float(_target_pb); _r = float(p.get('discount_rate', 0.06))
                _af = (1 - (1 + _r) ** (-_N)) / _r if _r > 0 else _N
                _batt_capex_e = (Cb * p.get('costb_dc', p['costb']) + Pb * p.get('costb_ac', 0.0)) if _opt_dur else Cb * p['costb']
                _capex_e = (Cw * p['costw'] + Cs * p['costs'] + _batt_capex_e
                            + float(p.get('other_capex_wan', 0.0)) * 1e4)
                _S = (float(sum(D_u[t] * float(_gp_e[t]) for t in range(T)))   # baseline 电量价(常数)
                      - cost_grid_energy + revenue_export - cost_self_use_td)   # − 下网 + 上网 − 自用电量电费 = 年降本
                _om = _capex_e * float(p.get('om_rate', 0.02)) + float(p.get('FIXED_ANNUAL_COST', 0)) * 1e4
                _dp = _capex_e * (1 - float(p.get('residual_rate', 0.05))) / max(int(p.get('deprec_years', 15)), 1)
                _cf = _S * (1 - _tax) - _om * (1 - _tax) + _dp * _tax    # 年后税现金流(全投资)
                prob += (_capex_e + cost_cgrid_pin)             # min 总投资 (+申报需量pin)
                prob += (_cf * _af >= _capex_e), "Payback_target"   # PB ≤ N
            else:
                # _MIN_STORAGE_FIRST(内部开关, 弃电率对比用): 储能容量加大权重 ⇒ LP 先求满足约束的最小储能, 其次才看成本
                _ms_w = float(p.get('_MIN_STORAGE_FIRST', 0) or 0)
                prob += (cost_grid_energy - revenue_export + cost_invest_at + cost_cgrid_pin + cost_self_use_td
                         + (_ms_w * Cb if _ms_w > 0 else 0))

        else:
            return {'状态': 'Error', 'error': f'未知 case_id={case_id}'}

        # ── 约束 ──
        self.cb("  构建约束...")

        # 变压器硬约束
        prob += C_grid <= transformer_cap, "Transformer_Cap"

        dl = p['discharge_limit']
        max_cyc = p['DEFAULT_MAX_CYCLES']

        # ── 完整能量流分解 (杜绝网充储 + 可审计) ──
        # 把每条 源→汇 路径拆成显式变量, 电网只进负荷等式(被动), 物理上不存在"电网→储能"路径:
        #   风光 → r2l(负荷) / r2c(储能充电) / r2g(上网)
        #   电网 Xg → 只供负荷;   储能放电 rel → 只供负荷;   上网 Dg → 只来自风光
        # ⇒ 储能充电 inj = r2c 必全部来自风光; 申报需量 Xg≤负荷 自动成立.
        # 仅在 grid_serve_load_only(默认开, 由"允许储能购网充电"控制) 时启用.
        _gslo = bool(p.get('grid_serve_load_only', False))
        _no_s2l = bool(p.get('NO_STORAGE_TO_LOAD', False))     # 不优化下网电: 储能放电不得顶替下网电
        if _no_s2l:
            self.cb('  [不优化下网电] 储能放电不得供负荷(只能上网); 下网电 = 负荷 − 风光直供, 完全被动')
        if _gslo:
            r2l = [pl.LpVariable(f"r2l_{t}", 0) for t in range(T)]  # 风光→负荷
            r2c = [pl.LpVariable(f"r2c_{t}", 0) for t in range(T)]  # 风光→储能充电
            r2g = [pl.LpVariable(f"r2g_{t}", 0) for t in range(T)]  # 风光→上网
            s2l = [pl.LpVariable(f"s2l_{t}", 0) for t in range(T)]  # 储能→负荷
            s2g = [pl.LpVariable(f"s2g_{t}", 0) for t in range(T)]  # 储能→上网

        # 储能充放电互斥 (0/1, 同一时刻不可同时充放). 默认关: LP 天然 0 同时充放(纯损耗无收益),
        # 开了变 MILP(慢). 仅在 forbid_simul 显式开时启用.
        _fsim = bool(p.get('forbid_simul', False))
        if _fsim:
            _Mdis = dl * max_b                # 最大放电功率 big-M
            _Mchg = dl * (eff ** 2) * max_b   # 最大充电功率 big-M
            b_su = [pl.LpVariable(f"bsu_{t}", cat='Binary') for t in range(T)]  # 1=放电时段

        # 固定风光装机、禁网充且禁反送时，可按合同指定风光优先直供。
        priority = (case_id == 5 and p.get('renewable_first', False) and _gslo
                    and min_w == max_w and min_s == max_s
                    and p.get('EXPORT_LIMIT_RATIO', 0.20) == 0)
        soc_max = Cb
        if case_id == 5:
            # 容量衰减仅约束可用能量，不降低额定功率或投资。
            usable = float(p.get('seller_usable_fraction', 1.0))
            if not 0 < usable <= 1:
                raise ValueError("储能可用容量比例须在 (0,1] 内")
            soc_max = usable * Cb
            prob += S[0] <= soc_max, "SOC_Initial_Up"
        for t in range(T):
            if priority:
                available = alpha_wind[t] * min_w + alpha_pv[t] * min_s
                prob += r2l[t] == min(available, D_u[t]), f"DirectFirst_{t}"
            # 出力等式：实际利用 + 弃电 = 理论最大出力（与notebook一致）
            prob += Xw[t] + cur_w[t] == alpha_wind[t] * Cw, f"Wind_{t}"
            prob += Xs[t] + cur_s[t] == alpha_pv[t]   * Cs, f"PV_{t}"
            # 储能功率: 交直流分开时受 Pb 限(时长自由); 否则固定C比 dl×Cb
            if _opt_dur:
                prob += rel[t] <= Pb,             f"Dis_P_{t}"
                prob += inj[t] <= (eff**2) * Pb,  f"Chg_P_{t}"
            else:
                prob += rel[t] <= dl * Cb,             f"Dis_P_{t}"
                prob += inj[t] <= dl * (eff**2) * Cb,  f"Chg_P_{t}"
            # 充放电互斥 (开关): 放电时 b=1→充电=0; 充电时 b=0→放电=0
            if _fsim:
                prob += rel[t] <= _Mdis * b_su[t],       f"SimDis_{t}"
                prob += inj[t] <= _Mchg * (1 - b_su[t]), f"SimChg_{t}"
            # 能量守恒
            if _gslo:
                # 完整流分解: 电网只供负荷(被动), 储能只由风光充; 风光与储能都可上网(受 20% 红线).
                #   下面 6 式蕴含聚合平衡, 且"电网→储能"无路径 ⇒ 网充储=0 (建模层面铁定).
                prob += r2l[t] + r2c[t] + r2g[t] == Xw[t] + Xs[t], f"RenSplit_{t}"   # 风光去向: 负荷/充储/上网
                prob += s2l[t] + s2g[t]          == rel[t],        f"DisSplit_{t}"   # 放电去向: 负荷/上网
                prob += r2l[t] + Xg[t] + s2l[t]  == D_u[t],        f"LoadBal_{t}"    # 负荷=风光+电网+储能放电
                prob += inj[t] == r2c[t],                          f"ChgRenOnly_{t}"  # 储能充电=风光→储能
                prob += Dg[t]  == r2g[t] + s2g[t],                 f"ExpRenStor_{t}"  # 上网=风光上网+储能上网
                if _no_s2l:
                    prob += s2l[t] == 0, f"NoStor2Load_{t}"           # 不优化下网电: 放电不得顶替下网
            else:
                prob += D_u[t] + Dg[t] + inj[t] == Xw[t] + Xs[t] + Xg[t] + rel[t], f"Balance_{t}"
                if _no_s2l:
                    # 聚合口径下的等价写法: 放电量必须全部由上网吸收 ⇒ 放电不参与供负荷
                    prob += rel[t] <= Dg[t], f"NoStor2Load_{t}"
            # 需量
            prob += Xg[t] <= C_grid, f"Demand_{t}"
            # 夜间禁网充 (老开关, 仅在未启用流分解时生效)
            if (not _gslo) and p.get('forbid_night_grid_charge', False) and (t % 24) in p.get('night_hours', [22, 23, 0, 1, 2, 3, 4, 5, 6, 7]):
                prob += Xg[t] <= D_u[t], f"Forbid_Night_Grid_Charge_{t}"
            # 逐时上网限制（变压器 / 电网限额）
            export_limit = transformer_cap
            if grid_limit_profile is not None and len(grid_limit_profile) == T:
                cmd = grid_limit_profile[t]
                if 0 <= cmd < transformer_cap:
                    export_limit = cmd
            prob += Dg[t] <= export_limit, f"Export_{t}"
            # SOC
            if t < T - 1:
                prob += S[t + 1] == S[t] + eff * inj[t] - (1 / eff) * rel[t], f"SOC_{t}"
                prob += S[t + 1] <= soc_max, f"SOC_Up_{t}"
                prob += S[t + 1] >= 0,  f"SOC_Lo_{t}"

        # 初末SOC闭环 (修正: 必须把 t=T-1 这一小时的 inj/rel 计入,
        #   否则最后一小时充放电不进 SOC 平衡, LP 可凭空充放)
        prob += S[0] == S[T - 1] + eff * inj[T - 1] - (1 / eff) * rel[T - 1], "SOC_Wrap"

        # 年循环寿命: 循环按经评模板口径 = 放电量 ÷ (容量 × DOD × 放电效率) (2026-10-14 统一)
        prob += pl.lpSum(rel) <= Cb * p['DOD'] * eff * max_cyc, "Cycle_Life"

        # 交直流分开定容: 时长护栏
        if _opt_dur and _dur_int and len(_durs) >= 1:
            # 整数时长: 恰选一档; Pb=ΣPbk; Cb=Σk·Pbk ⇒ Cb=k*·Pb, 时长=k*(整数)
            prob += pl.lpSum(ydur.values()) == 1, "DurPickOne"
            prob += Pb == pl.lpSum(Pbk.values()), "DurPowerSum"
            prob += Cb == pl.lpSum(k * Pbk[k] for k in _durs), "DurEnergySum"
            for k in _durs:
                prob += Pbk[k] <= transformer_cap * ydur[k], f"DurLink_{k}"
        elif _opt_dur:
            # 连续时长: dmin·Pb ≤ Cb ≤ dmax·Pb
            _dmin = float(p.get('duration_min_h', 2.0)); _dmax = float(p.get('duration_max_h', 10.0))
            prob += Cb >= _dmin * Pb, "DurationMin"
            prob += Cb <= _dmax * Pb, "DurationMax"

        # 申报需量下限 (降申报需量特性): 不得压到 0.
        if _dd_dim:
            # 边际递减: 申报需量 = 峰值 − Σ分档削减; 各档有容量上限 ⇒ 最深只能削到末档下沿(=floor).
            prob += C_grid == _peak_load - pl.lpSum(_dv for (_dv, _cap, _c) in _bands), "DemandBandLink"
        elif _dd_on:
            # 线性: 保底 = 0.7 × 平均负荷. C_grid ≥ Xg[t] 已保证 C_grid=下网峰值.
            _dd_floor = float(p.get('declared_demand_floor_ratio', 0.7)) * float(np.mean(D_u))
            prob += C_grid >= _dd_floor, "DeclaredDemandFloor"

        # 注: 买卖互斥(绿电优先自用) 已改为 case7 目标函数内"套利时段上网价置-1"的纯 LP 惩罚实现(见上),
        #     不再用 0/1 互斥约束, 免 MILP、更快; 语义等价(套利时段 Dg=0 ⇒ 不同时买卖).

        # 理论总发电量（含弃电，与notebook保持一致）
        total_gen_theo = pl.lpSum(Xw) + pl.lpSum(cur_w) + pl.lpSum(Xs) + pl.lpSum(cur_s)
        total_gen_used = pl.lpSum(Xw) + pl.lpSum(Xs)

        # 消纳约束：绿电直供 / 光伏总发电 >= absorption_ratio（0 = 关闭）
        # 等价于 (实际利用 - 上网) >= absorption_ratio × 理论发电
        if absorption_ratio > 0:
            prob += (total_gen_used - pl.lpSum(Dg)) >= absorption_ratio * total_gen_theo, "Absorption"

        # 消纳上限约束：绿电直供 / 光伏总发电 <= ABSORPTION_MAX（1.0 = 关闭）
        absorption_max = float(p.get('ABSORPTION_MAX', 1.0))
        if absorption_max < 1.0:
            prob += (total_gen_used - pl.lpSum(Dg)) <= absorption_max * total_gen_theo, "AbsorptionMax"

        # 年上网电量含风光直接上网和储能放电上网，分母为含弃电的理论总发电量。
        export_ratio = float(p.get('EXPORT_LIMIT_RATIO', 0.20))
        annual_export = pl.lpSum(Dg)
        if p.get('fix_export_ratio', False):
            if not 0.0 <= export_ratio <= 1.0:
                raise ValueError('固定上网率必须在 0% 到 100% 之间')
            prob += annual_export == export_ratio * total_gen_theo, "ExportRatio"
        else:
            prob += annual_export <= export_ratio * total_gen_theo, "ExportRatio"

        # 综合弃电率上限 (可选): Σ(弃风+弃光) <= CURTAIL_MAX × 理论总发电 (1.0 = 关闭)
        #   风光装机是变量时理论发电 = 容量 × 出力系数, 仍是线性约束(不会变 MILP).
        curtail_max = float(p.get('CURTAIL_MAX', 1.0) or 1.0)
        if curtail_max < 1.0:
            prob += (pl.lpSum(cur_w) + pl.lpSum(cur_s)) <= curtail_max * total_gen_theo, "CurtailMax"
            self.cb(f"  [弃电率上限] 综合弃电率 ≤ {curtail_max*100:.2f}%")

        # 绿电渗透约束：绿电直供 >= target × 总负荷（0 = 关闭）
        # 注：这是政策硬约束(35%)，与消纳率分档无关
        total_load_val = float(np.sum(D_u))
        if target_green_ratio > 0:
            prob += (total_load_val - pl.lpSum(Xg)) >= target_green_ratio * total_load_val, "GreenPct"

        # ── 用户拒绝约束 ──────────────────────────────────────
        # 当代理购电价 < 分档售电价时，用户不愿买绿电 → 强制下网
        # 传入 user_refusal_grid_prices: 8760h 代理购电价数组
        _refusal_prices = p.get('user_refusal_grid_prices')
        if _refusal_prices is not None:
            _sell_price = float(p.get('P_SELL', 0.40))
            _n_refuse = 0
            for t in range(T):
                if float(_refusal_prices[t]) < _sell_price:
                    # 用户拒绝: 绿电直供=0 → Xg[t] >= D_u[t]
                    prob += Xg[t] >= D_u[t], f"UserRefuse_{t}"
                    _n_refuse += 1
            self.cb(f"  用户拒绝约束: {_n_refuse}/{T}h 代理购电价<{_sell_price:.3f}")

        stage_info = {}
        if case_id == 5:
            self.cb("第一阶段：最大化售电公司收益")
            gap = float(p.get('seller_mip_gap', 0.005))
            if not _solve_dispatch(prob, gap):
                return {'状态': 'Failed', 'error': f'售电公司求解失败: {pl.LpStatus[prob.status]}'}
            prices = data.get('grid_buy_price')
            buy_vec = np.asarray(gp if prices is None else prices, dtype=float)
            if p.get('seller_strip_td', False):
                buy_vec = buy_vec - p['PRICE_TD_VOL']
            if p.get('seller_two_stage', True):
                if not _gslo:
                    return {
                        '状态': 'Failed',
                        'error': 'Case 5 售电两阶段优化要求禁止储能购网充电(允许储能购网充电=0)，以保证下网电量与直供电量边界清晰',
                    }
                self.cb("第二阶段：锁定装机与项目收益，最小化工厂电费")
                demand_rate = (p['CAP_DEMAND_RATE'] if not cap_fee_to_project
                               and p.get('count_demand_saving', False) else 0.0)
                first_discharge = np.array([v.value() for v in rel])
                try:
                    stage_info, first_grid = _optimize_factory(
                        prob, [Cw, Cs, Cb] + ([Pb] if _opt_dur else []), Xg,
                        D_u, sell_vec, buy_vec, demand_rate, gap,
                        timestamps=data.get('timestamps'))
                except RuntimeError as exc:
                    return {'状态': 'Failed', 'error': str(exc)}
        else:
            # ── 求解 ──
            self.cb("  调用求解器...")
            # 优先 HiGHS（纯Python，PyInstaller 友好）；失败才退到 CBC
            # threads: HiGHS 内部多线程; ipm + parallel='on' 8760×多变量 LP 比 simplex 快 3-5×
            _solved = False
            _hi_threads = int(os.environ.get('HIGHS_THREADS', os.cpu_count() or 4))
            # 算法选择: 'ipm' (interior-point) 对大规模 LP 通常快, 'simplex' 适小
            _hi_algo = os.environ.get('HIGHS_ALGO', 'ipm')
            try:
                prob.solve(pl.HiGHS(
                    timeLimit=600, gapRel=0.005, msg=False,
                    threads=_hi_threads,
                    solverParams={
                        'solver': _hi_algo,    # 'ipm' / 'simplex' / 'choose'
                        'parallel': 'on',
                        'presolve': 'on',
                        'run_crossover': 'on',
                        'primal_feasibility_tolerance': 1e-9,
                        'dual_feasibility_tolerance': 1e-9,
                    }
                ))
                if prob.status == pl.LpStatusOptimal:
                    _solved = True
            except Exception:
                pass
            if not _solved:
                # 试一次 simplex 备选
                try:
                    prob.solve(pl.HiGHS(
                        timeLimit=600, gapRel=0.005, msg=False,
                        threads=_hi_threads,
                    ))
                    if prob.status == pl.LpStatusOptimal:
                        _solved = True
                except Exception:
                    pass
            if not _solved:
                prob.solve(_make_cbc_solver(msg=0, timeLimit=600, gapRel=0.02,
                                             threads=_hi_threads))

            if prob.status != pl.LpStatusOptimal:
                return {
                    '状态': 'Infeasible',
                    'error': f'求解失败: {pl.LpStatus[prob.status]}',
                }

        self.cb("  求解成功，后处理...")

        # ── 提取结果 ──
        val = lambda v: pl.value(v) or 0.0
        cap_pb = (val(Pb) if _opt_dur else dl * val(Cb))   # 储能功率(kW): 优化时=Pb解, 否则=dl×Cb
        val_arr = lambda lst: np.array([val(v) for v in lst])

        cap_w  = val(Cw)
        cap_s  = val(Cs)
        cap_b  = val(Cb)
        cap_g  = val(C_grid)

        v_Xw    = val_arr(Xw)
        v_cur_w = val_arr(cur_w)
        v_Xs    = val_arr(Xs)
        v_cur_s = val_arr(cur_s)
        v_Xg    = val_arr(Xg)
        v_Dg    = val_arr(Dg)
        v_rel   = val_arr(rel)
        v_inj   = val_arr(inj)
        v_S     = val_arr(S)
        # 能量流分解结果 (仅 _gslo 启用时存在)
        v_r2l = val_arr(r2l) if _gslo else None   # 风光→负荷
        v_r2c = val_arr(r2c) if _gslo else None   # 风光→储能
        v_r2g = val_arr(r2g) if _gslo else None   # 风光→上网
        v_s2l = val_arr(s2l) if _gslo else None   # 储能→负荷
        v_s2g = val_arr(s2g) if _gslo else None   # 储能→上网

        # ── 弃电率（直接用 LP 变量，与 notebook 一致）──
        theo_wind = v_Xw.sum() + v_cur_w.sum()
        theo_pv   = v_Xs.sum() + v_cur_s.sum()
        rate_cur_w = v_cur_w.sum() / theo_wind if theo_wind > 0 else 0
        rate_cur_s = v_cur_s.sum() / theo_pv   if theo_pv   > 0 else 0
        rate_cur_all = ((v_cur_w.sum() + v_cur_s.sum()) / (theo_wind + theo_pv)
                        if (theo_wind + theo_pv) > 0 else 0)

        # ── 消纳率：绿电直供 / 新能源理论总发电 (PV+风, 跟 LP 约束端 absorption_ratio 同口径) ──
        green_supply_kwh = float(np.sum(D_u) - np.sum(v_Xg))
        total_gen_val    = float(theo_wind + theo_pv)
        abs_rate_result  = green_supply_kwh / total_gen_val if total_gen_val > 0 else 0.0

        # ── 年化收益 ──
        if case_id == 5 and not cap_fee_to_project:
            cap_g = float(max(v_Xg))
        obj_val = -prob.objective.valueOrDefault() if case_id == 5 else -pl.value(prob.objective)

        # ── 财务 ──
        # LP 目标中实际扣减的年化资本 = (cap - min) × cost_annual（LP变量边界）
        lp_new_w = max(0, cap_w - min_w)
        lp_new_s = max(0, cap_s - min_s)
        lp_new_b = max(0, cap_b - min_b)
        lp_annualized_capex = (
            lp_new_w * p['cost_wind_annual'] +
            lp_new_s * p['cost_pv_annual']  +
            lp_new_b * p['cost_batt_annual']
        )

        # 财务报告投资 = (cap - existing) × 单价（区分存量与新建）
        exist_w = (assets_config or {}).get('wind', {}).get('existing', min_w)
        exist_s = (assets_config or {}).get('pv',   {}).get('existing', min_s)
        exist_b = (assets_config or {}).get('batt', {}).get('existing', min_b)
        new_w = max(0, cap_w - exist_w)
        new_s = max(0, cap_s - exist_s)
        new_b = max(0, cap_b - exist_b)
        # 财务总投：新建量 × 单价 + 存量资产 × 单价 (3 类资产对称, 修 Bug 3)
        # 之前 batt 漏算 exist_b * costb → 锁定容量时 (min=max=fixed) exist_b=fixed, new_b=0,
        # 整个储能投资归零. wind/pv 之前就对称.
        other_capex = float(p.get('other_capex_wan', 0.0)) * 10000.0
        # 储能财务总投: 交直流分开时 = 能量×电芯 + 功率×PCS; 否则 = 能量×单一costb
        if _opt_dur:
            _batt_capex_total = (new_b + exist_b) * p.get('costb_dc', p['costb']) + cap_pb * p.get('costb_ac', 0.0)
            _batt_annualized  = ((new_b + exist_b) * p['cost_batt_dc_annual'] + cap_pb * p['cost_batt_ac_annual'])
        else:
            _batt_capex_total = (new_b + exist_b) * p['costb']
            _batt_annualized  = (new_b + exist_b) * p['cost_batt_annual']
        capex_total = (
            (new_w + exist_w) * p['costw'] +
            (new_s + exist_s) * p['costs'] +
            _batt_capex_total +
            other_capex
        )

        # 年化资本成本（财务口径，含存量资产，用于 OM 和 IRR 展示）— 3 类对称 (修 Bug 3)
        annualized_capex = (
            (new_w + exist_w) * p['cost_wind_annual'] +
            (new_s + exist_s) * p['cost_pv_annual']  +
            _batt_annualized
        )

        # 纯运营利润：obj_val + LP实际扣减的年化资本 还原回全年
        # 当 min=max（固定容量）时 lp_annualized_capex=0，obj_val 即为运营利润，不重复加
        operating_revenue_ann = (obj_val + lp_annualized_capex * T / 8760) * (8760 / T)

        # 年运营现金流：运营利润 - 年运维费 - 年固定成本（不含投资年化摊销，与 IRR CF 一致）
        om_cost_ann = capex_total * p['om_rate']
        fixed_ann_cost = p.get('FIXED_ANNUAL_COST', 0) * 10000   # 万元/年 → 元/年
        annual_profit = operating_revenue_ann - om_cost_ann - fixed_ann_cost

        irr_val = 0.0
        npv_val = 0.0
        if npf is not None and capex_total > 0:
            proj_yrs = p['project_years']
            # 正确现金流：CF[0] = 初始投资；CF[y] = 运营利润 - 运维费
            cfs = [-capex_total] + [annual_profit] * proj_yrs
            try:
                irr_val = npf.irr(cfs)
                if np.isnan(irr_val) or np.isinf(irr_val):
                    irr_val = 0.0
            except Exception:
                pass
            try:
                npv_val = npf.npv(p['discount_rate'], cfs)
            except Exception:
                pass

        # ── case 7 业主自投: 用"年降本额"做运营收益, 覆盖税前 IRR/NPV ──
        # 经济性 = 新建电源投资 vs 它带来的年降本 (省下的下网电费 + 余电上网).
        # 申报需量削峰省的容量费 "现在不考虑" (count_demand_saving 默认 False) → 不计入降本.
        # 等效电价(基线/自投后/降幅) 与后税经评由 run_self_invest 在此基础上做.
        _self_invest = {}
        if case_id == 7:
            # 1192: 下网/自用避免按 (gp − 输配电价) 计 (扣 per-kWh 输配, 输配只在 730 出现) — 新两部制
            _legacy_e = bool(p.get('legacy_two_part_tariff', False))
            _strip_td_e = (not _legacy_e) and p.get('self_invest_strip_td', True)
            _td_e     = float(p.get('PRICE_TD_VOL', 0.0)) if _strip_td_e else 0.0
            _gp_arr   = np.asarray(gp, dtype=float) - _td_e                   # 下网电量价(扣输配, 新两部制); 负电价按原值, 与 LP 同口径
            _node_arr = np.asarray(p_sell_arr, dtype=float)
            _cd_rate  = p['CAP_DEMAND_RATE']           # 需量电价 元/kVA/月
            _cf_rate  = p['CAP_FIXED_RATE']            # 电量折入(固定) 元/kVA/月
            _peak     = float(np.max(D_u))
            _grid_cost   = float(np.sum(v_Xg * _gp_arr))           # 下网电费 元/年
            _export_rev  = float(np.sum(v_Dg * _node_arr))         # 余电上网 元/年
            _self_avoid  = float(np.sum((D_u - v_Xg) * _gp_arr))   # 自用避免电费 元/年(扣输配, 新两部制口径)
            # 传统两部制: 自发自用电量也按输配电度价补收"电量电费"(实际用电量含自发自用口径)
            _self_use_td_fee = (float(np.sum((D_u - v_Xg) * p.get('PRICE_TD_VOL', 0.0)))
                                 if _legacy_e else 0.0)
            # 需量容量费: 默认不考虑削峰省的那部分 → 基线/自投后都不计需量费 (相互抵消)
            _count_dem = bool(p.get('count_demand_saving', False))
            if _count_dem:
                _cap_after  = float(cap_g) * _cd_rate * 12
                _cap_base   = _peak * _cd_rate * 12
            else:
                _cap_after  = 0.0
                _cap_base   = 0.0
            _cap_saving  = _cap_base - _cap_after                  # 容量费节省(默认0)
            # 固定容量费(按变压器, 常数; 新两部制专属, 逻辑上被"传统两部制电量电费"取代, 二选一不双算)
            _cap_fixed   = (0.0 if _legacy_e else
                            (transformer_cap * _cf_rate * 12
                             if p.get('cap_fixed_on_transformer', True) else 0.0))
            # 两制式静态对比(与当前选择无关, 双算出来供决策参考): 定容/降本额不受制式选择影响
            #   (两者数学上只差一个不随调度变化的常数, 详见目标函数注释), 但总成本不同, 该选哪种是
            #   纯账务比较: 新两部制固定容量费(按接入容量×负荷率×730折算) vs 传统两部制总电量电费(按D_u全额).
            _new_regime_fixed_fee  = (transformer_cap * _cf_rate * 12
                                       if p.get('cap_fixed_on_transformer', True) else 0.0)
            _legacy_regime_energy_fee = float(np.sum(D_u)) * float(p.get('PRICE_TD_VOL', 0.0))
            _baseline_cost = float(np.sum(D_u * _gp_arr)) + _cap_base + _cap_fixed
            _project_opcost = _grid_cost + _cap_after + _cap_fixed + _self_use_td_fee - _export_rev
            _saving_ann = _baseline_cost - _project_opcost   # 年降本额(毛, 税前, 未扣运维)
            # 覆盖运营口径: operating_revenue = 年降本额
            operating_revenue_ann = _saving_ann
            annual_profit = _saving_ann - om_cost_ann - fixed_ann_cost
            if npf is not None and capex_total > 0:
                _cfs = [-capex_total] + [annual_profit] * p['project_years']
                try:
                    _iv = npf.irr(_cfs)
                    irr_val = 0.0 if (np.isnan(_iv) or np.isinf(_iv)) else _iv
                except Exception:
                    irr_val = 0.0
                try:
                    npv_val = npf.npv(p['discount_rate'], _cfs)
                except Exception:
                    npv_val = 0.0
            _self_invest = {
                '基线下网电费(万元/年)':  round(float(np.sum(D_u * _gp_arr)) / 1e4, 2),
                '自投下网电费(万元/年)':  round(_grid_cost / 1e4, 2),
                '自用避免电费(万元/年)':  round(_self_avoid / 1e4, 2),
                '余电上网收入(万元/年)':  round(_export_rev / 1e4, 2),
                '基线需量容量费(万元/年)': round(_cap_base / 1e4, 2),
                '自投需量容量费(万元/年)': round(_cap_after / 1e4, 2),
                '容量费节省(万元/年)':     round(_cap_saving / 1e4, 2),
                '固定容量费(万元/年)':     round(_cap_fixed / 1e4, 2),
                '自发自用电量电费(万元/年)': round(_self_use_td_fee / 1e4, 2),  # 传统两部制专属, 新两部制恒0
                '结算制式': ('传统两部制' if _legacy_e else '新两部制'),
                # 两制式静态对比(决策参考, 不受当前选择影响; 定容/降本额两制式下相同, 仅此处成本不同):
                '两制式对比_新两部制固定容量费(万元/年)':   round(_new_regime_fixed_fee / 1e4, 2),
                '两制式对比_传统两部制总电量电费(万元/年)': round(_legacy_regime_energy_fee / 1e4, 2),
                '基线总成本(万元/年)':     round(_baseline_cost / 1e4, 2),
                '自投运营成本(万元/年)':   round(_project_opcost / 1e4, 2),
                '年降本额(万元/年)':       round(_saving_ann / 1e4, 2),
                '基线峰值需量(kW)':        round(_peak, 1),
                '自投后申报需量(kW)':      round(float(cap_g), 1),
                '总负荷(GWh)':             round(float(np.sum(D_u)) / 1e6, 3),
                # 验证: 储能充电中来自电网的部分 (受 inj≤风光 约束保证=0)
                '储能下网充电量(GWh)':     round(float(np.sum(np.maximum(0.0, v_inj - (v_Xw + v_Xs)))) / 1e6, 4),
                '储能充电量(GWh)':         round(float(np.sum(v_inj)) / 1e6, 3),
                # ── 完整能量流分解 (审计: 电网→储能 建模层面=0) ──
                '流_风光→负荷(GWh)':       round(float(np.sum(v_r2l)) / 1e6, 3) if v_r2l is not None else None,
                '流_风光→储能(GWh)':       round(float(np.sum(v_r2c)) / 1e6, 3) if v_r2c is not None else None,
                '流_风光→上网(GWh)':       round(float(np.sum(v_r2g)) / 1e6, 3) if v_r2g is not None else None,
                '流_储能→负荷(GWh)':       round(float(np.sum(v_s2l)) / 1e6, 3) if v_s2l is not None else None,
                '流_储能→上网(GWh)':       round(float(np.sum(v_s2g)) / 1e6, 3) if v_s2g is not None else None,
                '流_电网→负荷(GWh)':       round(float(np.sum(v_Xg)) / 1e6, 3),
                '流_电网→储能(GWh)':       0.0,   # 模型无此路径
                # ── 自发自用拆解: 看是不是真供到负荷 (消纳口径 vs 真实供负荷) ──
                # 消纳口径(650 ≥60%发电) = 用−上网 = r2l+r2c−s2g, 含"充进储能"和往返损耗, 非全部到负荷.
                # 真实供负荷 = 风光→负荷(r2l) + 储能→负荷(s2l) = 负荷−下网, 这才是真自发供到负荷的电.
                '自发供负荷_风光直供(GWh)':  round(float(np.sum(v_r2l)) / 1e6, 3) if v_r2l is not None else None,
                '自发供负荷_经储能(GWh)':    round(float(np.sum(v_s2l)) / 1e6, 3) if v_s2l is not None else None,
                '真实自发供负荷(GWh)':       round(float(np.sum(D_u - v_Xg)) / 1e6, 3),
                '真实自发供负荷占负荷%':     round(float(np.sum(D_u - v_Xg)) / max(float(np.sum(D_u)), 1) * 100, 2),
                '消纳口径自发自用占发电%':   round((float(np.sum(v_Xw + v_Xs)) - float(np.sum(v_Dg)))
                                              / max(float(theo_wind + theo_pv), 1) * 100, 2),
                '储能放电量(GWh)':          round(float(np.sum(v_rel)) / 1e6, 3),
                '储能往返损耗(GWh)':        round(float(np.sum(v_inj - v_rel)) / 1e6, 3),
            }

        # ── 收益/成本明细（1192号文双表拆分） ──
        # 量纲统一：元/年
        _sell_price_scalar = float(p.get('P_SELL', 0.40))
        _green_supply_total = float(np.sum(D_u) - np.sum(v_Xg))       # kWh
        _export_total       = float(np.sum(v_Dg))                      # kWh
        _grid_buy_total     = float(np.sum(v_Xg))                      # kWh
        _load_total         = float(np.sum(D_u))                       # kWh

        # 1192容量费（拆分可变+固定）
        _cap_demand_rate = p['CAP_DEMAND_RATE']   # 需量电价 元/kVA/月（可变）
        _cap_fixed_rate  = p['CAP_FIXED_RATE']    # 电量折入 元/kVA/月（固定）
        _load_peak       = float(np.max(D_u))
        # 基本电费第一项: 按需量 → 随申报需量变(可削峰); 按容量 → 变压器容量常数(削峰无用)
        _cap_by_cap_rate = float(p.get('CAP_BY_CAPACITY_RATE', 0.0) or 0.0)
        _basic_by_capacity = transformer_cap * _cap_by_cap_rate * 12
        _cap_demand_actual = float(cap_g) * _cap_demand_rate * 12 + _basic_by_capacity
        _cap_demand_base   = _load_peak * _cap_demand_rate * 12 + _basic_by_capacity
        _cap_demand_saving = _cap_demand_base - _cap_demand_actual   # 按容量制时恒为 0
        # 固定部分：按变压器容量，是园区已有资产的费用（仅参考，不计入项目损益）
        _cap_fixed_total   = transformer_cap * _cap_fixed_rate * 12
        # 合计（IDC视角参考值）
        _cap_fee_actual = _cap_demand_actual + _cap_fixed_total   # 有PV时IDC总容量费
        _cap_fee_full   = _cap_demand_base + _cap_fixed_total     # 无PV时IDC总容量费
        _cap_fee_saving = _cap_demand_saving                      # 项目节省=仅需量可变部分delta

        # 1192下网电量附加费率
        _sys_ops_fee  = p.get('SYS_OPS_FEE', 0.037)
        _line_loss_fee = p.get('LINE_LOSS_FEE', 0.016433)
        _gov_fund_fee = p.get('GOV_FUND_FEE', 0.024069)

        # IDC 侧 1192 费用节省（下网电量减少 → 系统运行费+线损费节省）
        _grid_displaced = _load_total - _grid_buy_total - _export_total  # 被绿电替代的网电量
        _sys_ops_saving = _grid_displaced * _sys_ops_fee
        _line_loss_saving = _grid_displaced * _line_loss_fee

        # 光伏理论发电
        _pv_theo_total   = float(theo_pv)                              # kWh（含弃光）
        _pv_used_total   = float(v_Xs.sum())                           # kWh（实际利用）
        _wind_theo_total = float(theo_wind)                            # kWh（含弃风）
        _wind_used_total = float(v_Xw.sum())                           # kWh（实际利用）
        _total_theo      = _pv_theo_total + _wind_theo_total           # 新能源理论总发电

        # 储能相关
        _batt_chg_total = float(v_inj.sum())
        _batt_dis_total = float(v_rel.sum())
        # 经评模板口径(核心输入 Q33): 放电量 ÷ (容量 × DOD × 放电效率)
        _batt_cycles    = _batt_dis_total / (cap_b * p['DOD'] * p['storage_eff']) if cap_b > 0 else 0

        # 投资拆分 (修 Bug 4 报告: batt/wind 跟 pv 对称, 都用 new + exist; 锁定时 exist=fixed)
        _capex_pv_exist    = exist_s * p['costs']
        _capex_pv_new      = new_s   * p['costs']
        _capex_batt_exist  = exist_b * p['costb']
        _capex_batt_new    = new_b   * p['costb']
        _capex_batt        = _capex_batt_exist + _capex_batt_new
        _capex_wind_exist  = exist_w * p['costw']
        _capex_wind_new    = new_w   * p['costw']
        _capex_line        = p.get('LINE_COST_万元', 0) * 10000  # 元

        revenue_breakdown = {
            # ── EMC（场站）收入 ──
            '绿电直供收入':         round(float(pl.value(revenue_green)) if case_id == 5 else _green_supply_total * _sell_price_scalar, 2),
            '余电上网收入':         round(float(np.sum(v_Dg * p_sell_arr)), 2),
            '容量费节省(归场站)':   round(_cap_fee_saving, 2),
            '系统运行费节省':       round(_sys_ops_saving, 2),
            '线损费节省':           round(_line_loss_saving, 2),
            # ── EMC 成本 ── (3 类对称, 都用 new + exist; 锁定容量也算钱)
            '光伏存量投资年化':     round(_capex_pv_exist * p['cost_pv_annual'] / p['costs'], 2) if exist_s > 0 else 0,
            '光伏新建投资年化':     round(_capex_pv_new * p['cost_pv_annual'] / p['costs'], 2) if new_s > 0 else 0,
            '风电存量投资年化':     round(_capex_wind_exist * p['cost_wind_annual'] / p['costw'], 2) if exist_w > 0 else 0,
            '风电新建投资年化':     round(_capex_wind_new * p['cost_wind_annual'] / p['costw'], 2) if new_w > 0 else 0,
            '储能存量投资年化':     round(_capex_batt_exist * p['cost_batt_annual'] / p['costb'], 2) if exist_b > 0 else 0,
            '储能新建投资年化':     round(_capex_batt_new * p['cost_batt_annual'] / p['costb'], 2) if new_b > 0 else 0,
            '储能投资年化':         round((_capex_batt_exist + _capex_batt_new) * p['cost_batt_annual'] / p['costb'], 2) if (exist_b + new_b) > 0 else 0,  # 兼容旧调用方
            '运维费':               round(om_cost_ann, 2),
            # ── IDC 费用明细（参考，非LP变量）──
            'IDC_容量费(有PV)':     round(_cap_fee_actual, 2),
            'IDC_容量费(无PV)':     round(_cap_fee_full, 2),
            'IDC_下网电量费':       round(_grid_buy_total * (_sys_ops_fee + _line_loss_fee + _gov_fund_fee), 2),
            'IDC_自用电量政府基金': round(_green_supply_total * _gov_fund_fee, 2),
            # ── 量纲指标 ──
            '绿电直供量(GWh)':      round(_green_supply_total / 1e6, 3),
            '余电上网量(GWh)':      round(_export_total / 1e6, 3),
            '电网购电量(GWh)':      round(_grid_buy_total / 1e6, 3),
            '总负荷(GWh)':          round(_load_total / 1e6, 3),
            '光伏理论发电(GWh)':    round(_pv_theo_total / 1e6, 3),
            '光伏实际利用(GWh)':    round(_pv_used_total / 1e6, 3),
            '风电理论发电(GWh)':    round(_wind_theo_total / 1e6, 3),
            '风电实际利用(GWh)':    round(_wind_used_total / 1e6, 3),
            '新能源理论发电(GWh)':  round(_total_theo / 1e6, 3),
            '绿电占比(%)':          round(_green_supply_total / _load_total * 100, 2) if _load_total > 0 else 0,
            # 消纳率 = 绿电直供 / 新能源理论总发电 (PV+风, 跟 LP 约束端 absorption_ratio 同口径)
            # 修前: 分母只算光伏理论, 风电场景下消纳率会 >100% (5/25 bug)
            '消纳率(%)':            round(_green_supply_total / _total_theo * 100, 2) if _total_theo > 0 else 0,
            '上网比例(%)':          round(_export_total / _total_theo * 100, 2) if _total_theo > 0 else 0,
            '储能年循环(次)':       round(_batt_cycles, 1),
            # ── 投资拆分（万元）── (3 类全列, 锁定容量进 exist)
            '光伏存量投资(万元)':    round(_capex_pv_exist / 10000, 2),
            '光伏新建投资(万元)':    round(_capex_pv_new / 10000, 2),
            '风电存量投资(万元)':    round(_capex_wind_exist / 10000, 2),
            '风电新建投资(万元)':    round(_capex_wind_new / 10000, 2),
            '储能存量投资(万元)':    round(_capex_batt_exist / 10000, 2),
            '储能新建投资(万元)':    round(_capex_batt_new / 10000, 2),
            '储能投资(万元)':       round(_capex_batt / 10000, 2),
            '线路投资(万元)':       round(_capex_line / 10000, 2),
            # ── 1192费率参数（注明来源） ──
            '1192_需量电价(元/kVA/月)':   round(_cap_demand_rate, 2),
            '1192_电量折入(元/kVA/月)':   round(_cap_fixed_rate, 2),
            '1192_容量费合计(元/kVA/月)': round(_cap_demand_rate + _cap_fixed_rate, 2),
            '1192_固定容量费(万元/年)':   round(_cap_fixed_total / 10000, 2),
            '1192_系统运行费(元/kWh)':    _sys_ops_fee,
            '1192_线损费(元/kWh)':        _line_loss_fee,
            '1192_政府基金(元/kWh)':      _gov_fund_fee,
            # ── 汇总 ──
            '运营净收益(万元/年)':   round(operating_revenue_ann / 10000, 2),
            '年运营现金流(万元/年)': round(annual_profit / 10000, 2),
        }
        # case 7 业主自投: 并入降本/等效电价明细
        if _self_invest:
            revenue_breakdown.update(_self_invest)

        # ── 小时财务列（按 case 逻辑） ──
        # 每小时售电收入：各 case 的收入计算基准
        if case_id == 1:
            # 向业主收取折扣电费（以负荷侧计）；买电用纯能量价
            sell_price_vec = np.array(gp) * p['EMC_DISCOUNT']
            buy_price_vec  = p_energy_only
        elif case_id == 2:
            sell_price_vec = np.array(gp) * p['EMC_DISCOUNT']
            buy_price_vec  = np.array(gp)           # 含输配费
        elif case_id == 3:
            sell_price_vec = np.array(gp) * p['EMC_DISCOUNT']
            buy_price_vec  = np.array(gp) * p['EMC_DISCOUNT']
        elif case_id == 5:
            sell_price_vec = sell_vec
            buy_price_vec = buy_vec
        elif case_id == 6:
            # 业主自投：自用按代理购电价计，上网按节点实时价计
            if data.get('has_proxy') and data['proxy_price'] is not None:
                sell_price_vec = data['proxy_price']
                buy_price_vec  = data['proxy_price']
            else:
                _sys_op   = float(p.get('SYS_OP_RATE',   0.0401))
                _line_loss= float(p.get('LINE_LOSS_RATE', 0.0164))
                sell_price_vec = np.array(gp) + _sys_op + _line_loss
                buy_price_vec  = np.array(gp) + _sys_op + _line_loss
        elif case_id == 7:
            # 业主自投·降本: 自用避免成本 与 下网成本 都按到户综合价(gp), 不叠费
            sell_price_vec = np.asarray(gp, dtype=float)
            buy_price_vec  = np.asarray(gp, dtype=float)
        else:  # case 4: 固定PPA
            sell_price_vec = np.full(T, p['PPA_PRICE'])
            buy_price_vec  = p_energy_only

        green_supply = D_u - v_Xg          # 绿电直供 = 负荷 - 下网
        sell_rev  = green_supply * sell_price_vec        # 每小时售电收入
        buy_cost  = v_Xg * buy_price_vec                 # 每小时购电成本
        export_rev = v_Dg * p_sell_arr                   # 余电上网收入
        # 容量费逐小时分摊（仅需量可变部分，固定部分是园区资产不计入项目）
        cap_fee_hr = (float(cap_g) * p['CAP_DEMAND_RATE'] * 12) / 8760
        net_rev_hr = sell_rev + export_rev - buy_cost - cap_fee_hr

        # ── 小时日志 ──
        # 售电价忠实标准输入: case7 自投的"卖电/上网价"= 节点(储能卖电)价 p_sell_arr(≠购电价, 免"购=售"误解);
        #   其余 case 保持各自 sell_price_vec(绿电直供售价等). 恒用真实 p_sell_arr, 绝不写入 -1 惩罚价.
        _disp_sell = np.asarray(p_sell_arr, dtype=float) if case_id == 7 else sell_price_vec
        _ts = data.get('timestamps')
        date_range = (pd.DatetimeIndex(_ts) if _ts is not None and len(_ts) == T
                      else pd.date_range('2025-01-01', periods=T, freq='h'))
        df_h = pd.DataFrame({
            '购电价(元/kWh)': gp,                       # 下网购电/到户综合价(标准输入"负荷下网电价/到户综合价")
            '节点电价(原始,元/kWh)': p_sell_raw,        # 真实市场节点(出清)价, 未打折 —— 供审阅, 不误导
            '售电价(元/kWh)': _disp_sell,               # 上网【结算】价 = 原始节点×折扣(交易能力); 用于上网收入/核算
            '负荷(kW)': D_u,
            '绿电直供(kW)': green_supply,
            '风电出力(kW)': v_Xw,
            '弃风(kW)': v_cur_w,
            '光伏出力(kW)': v_Xs,
            '弃光(kW)': v_cur_s,
            '电网买电(kW)': v_Xg,
            '电网卖电(kW)': v_Dg,
            '储能充电(kW)': v_inj,
            '储能放电(kW)': v_rel,
            '电池SOC(kWh)': v_S,
            '售电收入(元)': sell_rev,
            '购电成本(元)': buy_cost,
            '上网收入(元)': export_rev,
            '净收益(元)': net_rev_hr,
        }, index=date_range)
        if stage_info:
            df_h['一阶段下网(kW)'] = first_grid
            df_h['工厂结算下网价(元/kWh)'] = buy_vec
            df_h['一阶段放电(kW)'] = first_discharge
            df_h['工厂电量费节省(元)'] = (first_grid - v_Xg) * (buy_vec - sell_vec)
        if case_id == 5:
            # Case 5 的净收益只扣项目承担的费用。
            net = sell_rev + export_rev
            if cap_fee_to_project:
                net = net - (pl.value(cost_cap_demand) + pl.value(cost_cap_fixed)) / T
            if fee_basis == 'storage_charge':
                net = net - v_inj * (sys_op_rate + gov_fund_rate)
            elif fee_basis != 'none':
                net = net - v_Xg * sys_op_rate
            df_h['净收益(元)'] = net
        # 能量流分解逐时列 (审计: 电网→储能 恒为 0)
        if _gslo:
            df_h['流_风光→负荷(kW)'] = v_r2l
            df_h['流_风光→储能(kW)'] = v_r2c
            df_h['流_风光→上网(kW)'] = v_r2g
            df_h['流_储能→负荷(kW)'] = v_s2l
            df_h['流_储能→上网(kW)'] = v_s2g
            df_h['流_电网→负荷(kW)'] = v_Xg
            df_h['流_电网→储能(kW)'] = 0.0

        # 聚合规则
        agg_mean = {'购电价(元/kWh)', '节点电价(原始,元/kWh)', '售电价(元/kWh)'}
        agg_mean.add('工厂结算下网价(元/kWh)')
        agg_rules = {c: ('mean' if c in agg_mean else 'sum') for c in df_h.columns}
        df_d = df_h.resample('D').agg(agg_rules)
        df_m = df_h.resample('ME').agg(agg_rules)

        # 每日派生指标
        load_d = df_h['负荷(kW)'].resample('D').sum()
        grid_d = df_h['电网买电(kW)'].resample('D').sum()
        df_d['绿电率(%)']   = ((load_d - grid_d) / load_d.replace(0, np.nan) * 100).round(2).fillna(0)
        df_d['容量费(元)']  = cap_fee_hr * 24

        # 月度派生指标
        load_m = df_h['负荷(kW)'].resample('ME').sum()
        grid_m = df_h['电网买电(kW)'].resample('ME').sum()
        df_m['绿电率(%)']   = ((load_m - grid_m) / load_m.replace(0, np.nan) * 100).round(2).fillna(0)
        df_m['容量费(元)']  = cap_fee_hr * df_m.index.days_in_month * 24

        # ── 汇总表 ──
        df_summary = pd.DataFrame([{
            '案例': CASE_NAMES.get(case_id, str(case_id)),
            '情景': scenario,
            '绿电渗透目标(%)': round(target_green_ratio * 100, 1),
            '风电装机(MW)': round(cap_w / 1000, 2),
            '光伏装机(MW)': round(cap_s / 1000, 2),
            '储能容量(MWh)': round(cap_b / 1000, 2),
            '申报需量(kW)': round(cap_g, 1),
            '弃风率(%)': round(rate_cur_w * 100, 2),
            '弃光率(%)': round(rate_cur_s * 100, 2),
            '绿电直供量(万kWh)': round((np.sum(D_u) - np.sum(v_Xg)) / 10000, 2),
            '上网电量(万kWh)': round(np.sum(v_Dg) / 10000, 2),
            '下网电量(万kWh)': round(np.sum(v_Xg) / 10000, 2),
            '年运营现金流(万元)': round(annual_profit / 10000, 2),
            '总投资(万元)': round(capex_total / 10000, 2),
            '项目IRR(%)': round(irr_val * 100, 2),
            '项目NPV(万元)': round(npv_val / 10000, 2),
        }])

        # ── 财务年化现金流分析表 ──
        proj_yrs    = p['project_years']
        # annual_profit 已含 om + fixed_ann_cost 扣除，财务表直接用
        net_cf_ann  = annual_profit
        _fixed_label = f'-固定成本{fixed_ann_cost/10000:.1f}万' if fixed_ann_cost > 0 else ''
        rows_fin = [{'年份': 0, '现金流(万元)': round(-capex_total / 10000, 2),
                     '累计现金流(万元)': round(-capex_total / 10000, 2), '说明': '初始投资'}]
        cum = -capex_total / 10000
        for yr in range(1, proj_yrs + 1):
            cum += net_cf_ann / 10000
            rows_fin.append({'年份': yr,
                             '现金流(万元)': round(net_cf_ann / 10000, 2),
                             '累计现金流(万元)': round(cum, 2),
                             '说明': f'运营收益-运维费{_fixed_label}'})
        df_fin = pd.DataFrame(rows_fin)

        # ── 经评输入参数表 ──
        rows_capex = [
            ['建设规模', '风电装机', round(cap_w / 10000, 2), '万kW'],
            ['',         '光伏装机', round(cap_s / 10000, 2), '万kW'],
            ['',         '储能容量', round(cap_b / 10000, 2), '万kWh'],
            ['投资估算', '风电投资', round(max(0, cap_w - min_w) * p['costw'] / 10000, 2), '万元'],
            ['',         '光伏投资', round(max(0, cap_s - min_s) * p['costs'] / 10000, 2), '万元'],
            ['',         '储能投资', round(max(0, cap_b - min_b) * p['costb'] / 10000, 2), '万元'],
            ['',         '静态总投资', round(capex_total / 10000, 2), '万元'],
            ['生产指标', '风电年发电量', round(v_Xw.sum() / 10000, 2), '万kWh'],
            ['',         '光伏年发电量', round(v_Xs.sum() / 10000, 2), '万kWh'],
            ['',         '弃风率',       round(rate_cur_w * 100, 2), '%'],
            ['',         '弃光率',       round(rate_cur_s * 100, 2), '%'],
            ['交易指标', '绿电直供量',   round((np.sum(D_u) - v_Xg.sum()) / 10000, 2), '万kWh'],
            ['',         '上网电量',     round(v_Dg.sum() / 10000, 2), '万kWh'],
            ['',         '下网电量',     round(v_Xg.sum() / 10000, 2), '万kWh'],
            ['财务指标', '年运维费',     round(capex_total * p['om_rate'] / 10000, 2), '万元/年'],
            ['',         '年固定成本',   round(fixed_ann_cost / 10000, 2), '万元/年'],
            ['',         '年运营现金流', round(annual_profit / 10000, 2), '万元'],
            ['',         '项目IRR',      round(irr_val * 100, 2), '%'],
            ['',         '项目NPV',      round(npv_val / 10000, 2), '万元'],
        ]
        df_capex = pd.DataFrame(rows_capex, columns=['类别', '项目', '数值', '单位'])

        return {
            '状态': 'Optimal',
            **({'两阶段优化': stage_info} if stage_info else {}),
            'case_id': case_id,
            'case_name': CASE_NAMES.get(case_id, str(case_id)),
            'scenario': scenario,
            '风电容量(kW)': round(cap_w, 1),
            '光伏容量(kW)': round(cap_s, 1),
            '储能容量(kWh)': round(cap_b, 1),
            '储能功率(kW)': round(cap_pb, 1),
            '储能时长(h)': round(cap_b / cap_pb, 2) if cap_pb > 1e-6 else None,
            '申报需量(kW)': round(cap_g, 1),
            '弃风率(%)': round(rate_cur_w * 100, 2),
            '弃光率(%)': round(rate_cur_s * 100, 2),
            '综合弃电率(%)': round(rate_cur_all * 100, 2),
            '消纳率(%)': round(abs_rate_result * 100, 2),
            '年运营现金流(万元)': round(annual_profit / 10000, 2),
            '总投资(万元)': round(capex_total / 10000, 2),
            'IRR(%)': round(irr_val * 100, 2),
            'NPV(万元)': round(npv_val / 10000, 2),
            'obj_val': obj_val,
            'revenue_breakdown': revenue_breakdown,
            'logs': {
                'hourly':    df_h,
                'daily':     df_d,
                'monthly':   df_m,
                'summary':   df_summary,
                'financial': df_fin,
                'capex':     df_capex,
            }
        }

    # ------------------------------------------------------------------
    def simulate_20yr(self, case_id: int = 1, assets_config: dict = None,
                      scenario: str = 'baseline',
                      explicit_capex: float = None) -> dict:
        """
        20年逐年LP模拟（每年按经评衰减公式计算剩余容量，重新求解LP）

        衰减模型（对齐经评第7/8行）：
            累计循环 += annual_cycles_y1  （经评假设恒定）
            deg = min( (1-EOL)×累计/cycle_life,  1-EOL )  # 经评第7行
            cap_end  = C0 × (1 - deg)
            cap_year = (cap_prev + cap_end) / 2            # 经评第8行（年均）
            → 将 cap_year 作为当年 LP 电池容量下界=上界（固定）

        收益来自真实LP解，不做线性缩放——捕捉绿电约束失效、弃风弃光
        非线性等真实影响。
        """
        p = self.p
        sim_years        = int(p.get('sim_years', 20))
        cycle_life       = float(p.get('cycle_life', 10000))
        EOL              = float(p.get('EOL', 0.70))
        DOD              = float(p.get('DOD', 0.95))
        replace_battery  = bool(p.get('replace_battery', False))
        replace_cost_r   = float(p.get('replace_cost_ratio', 0.60))
        max_deg          = 1.0 - EOL

        # ── Step 0：定容优化，确定最优装机容量 & 总投资 ──────────
        self.cb("[20yr] Step0: 定容优化LP求解中…")
        res_opt = self.run(case_id=case_id, assets_config=assets_config, scenario=scenario)
        if res_opt.get('状态') != 'Optimal':
            return {'状态': 'Error',
                    'error': f"定容优化失败: {res_opt.get('error', 'Infeasible')}",
                    'df_yearly': None}

        cap_b_y1  = res_opt['储能容量(kWh)']          # 最优额定容量 kWh
        C0        = cap_b_y1 * DOD                    # 经评可用容量基准

        # explicit_capex：当 min=max（固定容量）导致 res_opt capex=0 时，
        # 由调用方传入实际投资额（例如 Banner①：只算电池投资，光伏视为存量）
        if explicit_capex is not None:
            capex_y1 = float(explicit_capex)
        else:
            capex_y1 = res_opt['总投资(万元)'] * 10000   # 元（Year 0 投资）
        om_annual = capex_y1 * p.get('om_rate', 0.02)

        # 换电池参数（换电池只针对新建电池，不含存量）
        _ac = assets_config or {}
        exist_b_orig = _ac.get('batt', {}).get('existing', _ac.get('batt', {}).get('min', 0))
        new_b_kwh    = max(0.0, cap_b_y1 - exist_b_orig)
        replace_cost = new_b_kwh * p.get('costb', 800) * replace_cost_r   # 元

        # ── Step 1：以固定容量重跑 Y1，获取纯运营利润（无投资成本）──
        # 目的：统一口径。所有年份（Y1…YN）的 LP 均不含投资成本，
        # 投资仅在 Year0 现金流 -capex 中体现，避免双重扣除。
        ac_fixed_y1 = dict(assets_config) if assets_config else {}
        ac_fixed_y1['batt'] = {'min': cap_b_y1, 'max': cap_b_y1}
        self.cb(f"[20yr] Step1: Y1固定容量={cap_b_y1/1000:.2f}MWh，重跑LP取运营利润…")
        res_y1 = self.run(case_id=case_id, assets_config=ac_fixed_y1, scenario=scenario)
        if res_y1.get('状态') != 'Optimal':
            # 回退：用定容结果估算运营利润（加回年化投资成本）
            self.cb("[20yr] Y1固定容量求解失败，回退估算")
            res_y1 = res_opt

        # 年等效循环次数（经评 Q33 驱动变量，来自 Y1 调度结果）
        df_h_y1       = res_y1['logs']['hourly']
        total_dis_y1  = float(df_h_y1['储能放电(kW)'].sum())   # kWh（1h步长）
        #   C0 = 容量 × DOD, 再除放电效率才是 Q33 口径
        annual_cycles = total_dis_y1 / (C0 * float(p['storage_eff'])) if C0 > 0 else 0.0

        self.cb(f"[20yr] C0={C0/1000:.2f}MWh  年循环={annual_cycles:.1f}次  "
                f"Y1运营收益={res_y1['年运营现金流(万元)']:.1f}万元  "
                f"总投资={capex_y1/10000:.1f}万元")

        # ── 逐年循环 ─────────────────────────────────────────────
        rows         = []
        cumulative   = 0.0
        cap_prev     = C0        # 经评：建设期末容量 = C0
        replaced     = []

        # Y1 入表（固定容量运营结果）
        _y1_deg = max_deg * annual_cycles / cycle_life if annual_cycles < cycle_life else max_deg
        _y1_cap_end  = C0 * (1.0 - _y1_deg)
        _y1_cap_year = (C0 + _y1_cap_end) / 2.0
        rows.append(self._sim_row(
            year=1, cumulative=annual_cycles, deg=_y1_deg,
            cap_end=_y1_cap_end, cap_year=_y1_cap_year,
            C0=C0, res=res_y1, om=om_annual, rep=0.0,
        ))
        cap_prev   = _y1_cap_year
        cumulative = annual_cycles

        for yr in range(2, sim_years + 1):
            cumulative += annual_cycles

            # 换电池判断（经评 YES 场景：循环数达到寿命上限时换）
            replace_this = 0.0
            if replace_battery and cumulative >= cycle_life:
                cumulative  = annual_cycles  # 重置为当年新增循环
                cap_prev    = C0
                replace_this = replace_cost
                replaced.append(yr)
                self.cb(f"[20yr] 第{yr}年更换电池")

            # 经评第7行：衰减比例
            deg = max_deg * cumulative / cycle_life if cumulative < cycle_life else max_deg

            # 经评第8行：年均容量
            cap_end  = C0 * (1.0 - deg)
            cap_year = (cap_prev + cap_end) / 2.0

            # 固定本年电池容量，重跑LP
            ac_yr = dict(assets_config) if assets_config else {}
            ac_yr['batt'] = {'min': cap_year, 'max': cap_year}

            self.cb(f"[20yr] Year {yr}  衰减={deg*100:.1f}%  容量={cap_year/1000:.2f} MWh  LP求解中…")
            res_yr = self.run(case_id=case_id, assets_config=ac_yr, scenario=scenario)

            # 若约束不可行（电池衰减后绿电/消纳约束过紧），放宽约束重试
            if res_yr.get('状态') != 'Optimal':
                _saved_tgr = self.p.get('TARGET_GREEN_RATIO', None)
                _saved_abs = self.p.get('absorption_ratio', 0.60)
                self.p['TARGET_GREEN_RATIO'] = 0
                self.p['absorption_ratio']   = 0
                self.cb(f"[20yr] Year {yr} 约束不可行，放宽绿电/消纳约束后重试…")
                res_yr = self.run(case_id=case_id, assets_config=ac_yr, scenario=scenario)
                # 恢复原参数
                if _saved_tgr is None:
                    self.p.pop('TARGET_GREEN_RATIO', None)
                else:
                    self.p['TARGET_GREEN_RATIO'] = _saved_tgr
                self.p['absorption_ratio'] = _saved_abs
                if res_yr.get('状态') == 'Optimal':
                    self.cb(f"[20yr] Year {yr} 放宽约束后求解成功（绿电率不保证≥目标）")

            rows.append(self._sim_row(
                year=yr, cumulative=cumulative, deg=deg,
                cap_end=cap_end, cap_year=cap_year, C0=C0,
                res=res_yr, om=om_annual, rep=replace_this,
            ))
            cap_prev = cap_year

        df_yearly = pd.DataFrame(rows)

        # ── 全生命周期 NPV / IRR ──────────────────────────────────
        cfs = [-capex_y1 / 10000] + df_yearly['净现金流(万元)'].tolist()
        irr_life = npv_life = 0.0
        if npf is not None and capex_y1 > 0:
            try:
                v = npf.irr(cfs)
                irr_life = float(v) if not (np.isnan(v) or np.isinf(v)) else 0.0
            except Exception:
                pass
            try:
                npv_life = float(npf.npv(p.get('discount_rate', 0.06), cfs))
            except Exception:
                pass

        payback = None
        cum_cf  = -capex_y1 / 10000
        for r in rows:
            cum_cf += r['净现金流(万元)']
            if cum_cf >= 0 and payback is None:
                payback = r['年份']

        summary = {
            '储能额定容量(MWh)':      round(cap_b_y1 / 1000, 2),
            '储能可用容量(MWh,DOD)':  round(C0 / 1000, 2),
            'Y1年等效循环次数':        round(annual_cycles, 1),
            'Y1年运营现金流(万元)':    res_y1['年运营现金流(万元)'],
            f'第{sim_years}年容量保持率(%)': round(df_yearly.iloc[-1]['容量保持率(%)'], 2),
            '换电池次数':              len(replaced),
            '换电池年份':              replaced if replaced else '无',
            '生命周期总投资(万元)':    round((capex_y1 + len(replaced) * replace_cost) / 10000, 2),
            '静态回收期(年)':          payback if payback else f'>{sim_years}',
            '全周期IRR(%)':            round(irr_life * 100, 2),
            '全周期NPV(万元)':         round(npv_life, 2),
        }
        self.cb(f"[20yr] 完成！IRR={irr_life*100:.2f}%  NPV={npv_life:.1f}万元")

        return {
            '状态':      'Optimal',
            'df_yearly': df_yearly,
            'summary':   summary,
            'res_y1':    res_y1,    # Y1 固定容量运营结果（含小时日志）
            'res_opt':   res_opt,   # 定容优化结果（含最优装机量）
        }

    @staticmethod
    def _sim_row(year, cumulative, deg, cap_end, cap_year, C0,
                 res, om, rep):
        """构造逐年模拟结果行（辅助函数）"""
        if res.get('状态') == 'Optimal':
            # 用运营净收益（LP收入-容量费，不含OM），避免与外部om双重扣减
            rb = res.get('revenue_breakdown', {})
            rev = rb.get('运营净收益(万元/年)', 0) * 10000
            curt_w = res.get('弃风率(%)', 0)
            curt_s = res.get('弃光率(%)', 0)
            irr    = res.get('IRR(%)', 0)
            status = 'Optimal'
        else:
            rev = curt_w = curt_s = irr = 0.0
            status = res.get('error', 'Infeasible')[:20]

        ncf = rev - om - rep
        return {
            '年份':            year,
            '累计循环次数':     round(cumulative, 1),
            '衰减比例(%)':      round(deg * 100, 2),
            '年均容量(MWh)':    round(cap_year / 1000, 3),
            '容量保持率(%)':    round(cap_year / C0 * 100, 2) if C0 > 0 else 100.0,
            '年毛收益(万元)':   round(rev / 10000, 2),
            '运维成本(万元)':   round(om / 10000, 2),
            '换电池支出(万元)': round(rep / 10000, 2),
            '净现金流(万元)':   round(ncf / 10000, 2),
            '弃风率(%)':        curt_w,
            '弃光率(%)':        curt_s,
            '单年IRR(%)':       irr,
            '求解状态':         status,
        }
