# -*- coding: utf-8 -*-
"""绿电直连定容优化 · 样例配置（河北沧州 · 某工业用户）

使用方法：
    python run_cases.py --config config_example.py

定容模式 vs 固定容量模式：
    - 不填 pv_fixed_kw / batt_fixed_kwh   → LP 自动定容（推荐）
    - 填写 pv_fixed_kw  （同时可填 batt_fixed_kwh） → 跳过 LP，直接仿真出力曲线
      适合用于对标第三方已知方案，或敏感性分析时固定某一维度
"""

import os

# ── ninja API Token ──────────────────────────────────────────────────────────
# 在 https://www.renewables.ninja/ 注册后获取，推荐通过环境变量 NINJA_API_TOKEN 注入
# 填入后系统自动拉取 PV 出力曲线；也可手动填 pv_csv_path 跳过 API
NINJA_TOKEN = os.environ.get('NINJA_API_TOKEN') or None

CONFIG = {

    # ── 1. 项目基本信息 ──────────────────────────────────────────────────────
    'project_name': '沧州某工业园区',
    'province':     '河北',
    'city':         '沧州',
    # 不填 latitude/longitude 则自动从省市查表
    # 'latitude':  38.30,
    # 'longitude': 116.84,

    # ── 2. 负荷数据 ──────────────────────────────────────────────────────────
    # 月度用电量（kWh），1月~12月
    # 注：模型假设月内负荷均匀（平坦），后续可扩展为逐时负荷曲线
    'monthly_kwh': [
        4_600_558, 3_974_866, 5_445_128, 4_267_573,
        3_255_357, 2_552_720, 2_916_027, 2_679_840,
        3_067_386, 2_933_047, 3_155_631, 3_403_975,
    ],
    'peak_load_kw':    8_000,     # 厂区最大负荷（kW），用于需量电费计算
    'transformer_kva': 8_000,     # 变压器容量（kVA）

    # ── 3. PV 出力数据 ───────────────────────────────────────────────────────
    # 三选一，优先级从高到低：
    #   A. 直接传 numpy 数组（最高优先级）
    #   B. 本地 CSV 文件（手动从 ninja 下载）
    #   C. ninja API 自动拉取（填 ninja_api_token 即可）

    'pv_cf_8760':   None,                    # A: 直接传 (8760,) 容量因子数组
    'pv_csv_path':  None,                    # B: 本地 CSV 路径
    'ninja_api_token': NINJA_TOKEN,          # C: ninja token

    'pv_target_hours': 1350,     # 目标等效利用小时（h/yr），ninja 曲线按此压缩
    'ninja_year':       2019,    # 气象数据年份
    'ninja_tilt':       35,      # 光伏倾角（度）
    'ninja_azim':       180,     # 方位角（正南=180）
    'ninja_system_loss':0.10,    # 系统损耗率

    # ── 4. 配储参数（定容 or 固定容量）────────────────────────────────────────
    # 不填（None）→ LP 自动定容
    # 填入具体数值 → 固定该维度，直接仿真（适合对标第三方方案）
    'pv_fixed_kw':    None,      # e.g. 50000  → 固定 50MWp，不优化
    'batt_fixed_kwh': None,      # e.g. 200000 → 固定 200MWh，不优化

    'pv_max_kw':      70_000,    # 光伏装机上限（kW），受场地限制
    'batt_max_kwh':   None,      # 储能容量上限（kWh），None=不限
    'batt_duration_h': 4.0,      # 储能时长（h），用于计算功率上限
    'storage_eff':    0.92,      # 储能充放效率（往返）
    'dod':            0.95,      # 放电深度

    # ── 5. 价格数据 ──────────────────────────────────────────────────────────
    'lt_xlsx_path':       'data/价格矩阵.xlsx',    # 中长期合同价矩阵（12×24）
    'clearing_xlsx_path': 'data/clearing.xlsx',   # 现货出清价数据
    'spot_8760':           None,                  # 或直接传 (8760,) 现货价数组

    # 电价构成参数（参照 1192号文）
    'avg_lt_proxy':   None,      # 代理购电价均值（None→从矩阵自动计算）
    'avg_spot':       None,      # 现货均价（None→从 clearing 自动计算）
    'td_volumetric':  0.15,      # 输配电量电价标准（元/kWh）
                                 #   1192号文：不再按电量计收，改为计入固定容量费：
                                 #   固定容量费 = 变压器容量 × 此值 × avg_load_factor × 730h × 12
    'line_loss_rate': 0.0164,    # 上网线损率（冀南 1.64%）
    'sys_op_fee':     0.035,     # 系统运行费（元/kWh）①参考值，仅按下网电量缴纳
    'gov_surcharge':  0.028,     # 政府性基金及附加（元/kWh）①参考值
    'cap_demand_rate':21.6,      # 需量电价（元/kW/月）
    # 1192号文 固定容量费参数
    'avg_load_factor': 0.5,      # 省级平均负荷率 ①参考值（冀南暂无官方值，暂用0.5）
                                 #   须以省级价格主管部门公布值替换
                                 #   固定容量费 = transformer_kva × td_volumetric
                                 #               × avg_load_factor × 730h × 12

    # ── 6. 经济参数 ──────────────────────────────────────────────────────────
    'pv_cost_per_kw':       2800,  # 光伏单价（元/kW）
    'storage_cost_per_kwh':  700,  # 储能单价（元/kWh）
    'om_rate':              0.02,  # 年运维费率（占总投资）
    'discount_rate':        0.06,  # 折现率
    'project_years':          15,  # 财务计算年限（年）
    'pv_life_years':          20,  # 光伏寿命（年）
    'batt_life_years':        12,  # 储能寿命（年）

    # ── 7. 政策约束（1192号文 + 650号文）────────────────────────────────────
    'absorption_ratio': 0.60,   # 绿电消纳率下限（绿电直供/总发电 ≥ 60%）
    'green_ratio':      0.30,   # 绿电电量比例下限（绿电/总用电 ≥ 30%）
    'export_limit':     0.20,   # 余电上网上限（上网/总发电 ≤ 20%）

    # ── 8. 合同结构（售电模式）──────────────────────────────────────────────
    'anchor_points': {
        '①固定一口价': (0.00, 0.00),
        '②中长期传导': (1.00, 0.00),
        '③现货传导':   (1.00, 1.00),
        '④综合传导':   (1.00, 0.08),
    },
    'refusal_margin': 0.001,    # 用户拒绝保护边距（元/kWh）
}
