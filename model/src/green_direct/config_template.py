# -*- coding: utf-8 -*-
"""绿电直连定容优化 · 标准输入配置模板

使用方法：
    复制本文件为 config_{项目名}.py，按注释填写参数，
    然后将 CONFIG 传入 run_cases.py 运行。

字段说明参见本文件注释及 README.md。
"""

CONFIG = {

    # ── 1. 项目基本信息 ──────────────────────────────────────────────────
    'project_name':   '示例项目',          # 项目名称（用于报告标题）
    'province':       '河北',              # 省份
    'city':           '沧州',              # 城市
    'latitude':       38.30,              # 纬度（用于 renewables.ninja 拉数据）
    'longitude':      116.80,             # 经度

    # ── 2. 负荷数据 ──────────────────────────────────────────────────────
    # 月度用电量（万kWh），1月~12月顺序排列
    # 注：模型假设月内逐时负荷均匀（平坦负荷）
    'monthly_kwh': [
        3000, 2800, 3100, 3000, 3200, 3100,
        3300, 3300, 3000, 3100, 2900, 3000,
    ],
    'peak_load_kw':      5000,            # 厂区最大负荷 (kW)
    'transformer_kva':   6000,            # 变压器容量 (kVA)

    # ── 3. 光伏参数 ──────────────────────────────────────────────────────
    'pv_max_kw':         10000,           # 光伏最大装机上限 (kW)，受场地限制
    'pv_target_hours':   1350,            # 目标等效利用小时数 (h/yr)
    # 光伏出力时序数据：
    #   方式A：提供 pv_csv_path（renewables.ninja 下载的 CSV 文件路径）
    #   方式B：提供 pv_cf_8760（(8760,) numpy 数组，容量因子）
    'pv_csv_path':       None,            # e.g. 'data/ninja_pv_38.3_116.8.csv'
    'pv_cf_8760':        None,            # 直接提供 8760h 容量因子数组

    # ── 4. 储能参数 ──────────────────────────────────────────────────────
    'batt_max_kwh':      None,            # 储能最大容量上限 (kWh)，None=不限
    'batt_duration_h':   4.0,            # 储能时长（h），用于计算功率上限
    'storage_eff':       0.92,            # 储能充放电效率（往返）
    'dod':               0.95,            # 放电深度

    # ── 5. 价格数据 ──────────────────────────────────────────────────────
    # 中长期合同价矩阵（12×24，行=月份0-11，列=小时0-23，单位：元/kWh）
    # 可通过 Excel 加载（见 data.py::load_price_matrices）
    'lt_xlsx_path':      'data/价格矩阵.xlsx',   # Excel 文件路径

    # 实时出清价（现货价格）
    #   方式A：提供 clearing_xlsx_path（逐时出清数据文件）
    #   方式B：提供 spot_8760（(8760,) numpy 数组，元/kWh）
    'clearing_xlsx_path':'data/clearing.xlsx',
    'spot_8760':         None,

    # 其他费率
    'line_loss_rate':    0.0164,          # 上网线损率（默认冀南 1.64%）
    'td_volumetric':     0.15,            # 输配电量电价（元/kWh）
    'cap_demand_rate':   21.6,            # 需量电价（元/kW/月）
    # 以下两项为参考值，须按实际省份政策文件填写：
    'sys_op_fee':        0.035,           # 系统运行费（元/kWh，1192号文口径，仅适用于电网购电）
    'gov_surcharge':     0.028,           # 政府性基金及附加（元/kWh，含可再生能源附加等）
    'avg_lt_proxy':      None,            # 代理购电价均值（元/kWh）；None→从价格矩阵自动计算
    'avg_spot':          None,            # 现货均价（元/kWh）；None→从 spot_8760 自动计算

    # ── 6. 经济参数 ──────────────────────────────────────────────────────
    'pv_cost_per_kw':    2800,            # 光伏单位造价（元/kW，含安装）
    'storage_cost_per_kwh': 700,          # 储能单位造价（元/kWh）
    'om_rate':           0.02,            # 年运维费率（占总投资）
    'discount_rate':     0.06,            # 折现率
    'project_years':     15,              # 财务计算年限（年）
    'pv_life_years':     20,              # 光伏寿命（年），用于 CRF 年化
    'batt_life_years':   12,              # 储能寿命（年），用于 CRF 年化

    # ── 7. 政策约束（1192号文 + 650号文）────────────────────────────────
    'absorption_ratio':  0.60,            # 绿电消纳率下限（绿电直供/总发电 ≥ 60%）
    'green_ratio':       0.30,            # 绿电电量比例下限（绿电/总用电 ≥ 30%）
    'export_limit':      0.20,            # 余电上网上限（上网/总发电 ≤ 20%）

    # ── 8. 合同结构（售电模式）──────────────────────────────────────────
    # 合同电价公式：合同电价 = (1-λ)×固定价 + λ×[(1-ω)×中长期 + ω×现货]
    # 下面的 anchor_points 可自定义，也可直接使用默认四种合同
    'anchor_points': {
        '①固定一口价': (0.00, 0.00),
        '②中长期传导': (1.00, 0.00),
        '③现货传导':   (1.00, 1.00),
        '④综合传导':   (1.00, 0.08),
    },
    'refusal_margin': 0.001,             # 用户拒绝保护边距（元/kWh）

    # ── 9. renewables.ninja 数据拉取（可选，留给后续实现）──────────────
    # 当 pv_csv_path=None 且 pv_cf_8760=None 时，
    # 系统可调用 ninja API 自动下载：
    #   https://www.renewables.ninja/api/data/pv?lat=...&lon=...
    # 需要配置 API token（在 ninja 官网注册后获取）
    'ninja_api_token':   None,            # e.g. 'your_token_here'
    'ninja_year':        2019,            # 拉取哪一年的气象数据
    'ninja_tilt':        35,              # 光伏倾角（度）
    'ninja_azim':        180,             # 方位角（正南=180）
    'ninja_system_loss': 0.10,            # 系统损耗率
}
