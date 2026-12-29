"""Editable assumptions for the H2Integrate PEM adapter."""

PEM = {
    "water_kg_per_kg": ("单位产氢耗水（kg/kg）", 10.0, "float", 0, None),
    "startup_seconds": ("每次启动的产氢损失时长（秒）", 600, "int", 0, 3600),
    "include_degradation_penalty": ("用衰减修正逐时产氢及年度产氢", True, "bool", None, None),
    "use_uptime_deg": ("启用运行时长衰减", True, "bool", None, None),
    "use_onoff_deg": ("启用启停衰减", True, "bool", None, None),
    "use_fatigue_deg": ("启用负荷波动疲劳衰减", True, "bool", None, None),
    "onoff_deg_rate": ("单次停机电压衰减（V）", 1.47821515e-4, "float", 0, None),
    "rate_fatigue": ("疲劳衰减系数", 3.33330244e-7, "float", 0, None),
    "stack_temperature_c": ("电堆温度（°C）", 80, "float", 40, 95),
    "cell_active_area": ("单片活性面积（cm²）", 1949, "float", 1, 10000),
    "n_cells": ("单堆电解单元数", 135, "int", 1, 1000),
    "membrane_thickness": ("膜厚（cm）", .0077, "float", .00001, 1),
    "cell_max_current_density": ("最大电流密度（A/cm²）", 2, "float", .1, 10),
    "curve_coeff": ("自定义 I–V 拟合系数（5 项 JSON 数组，null 自动拟合）", None, "?list", None, None),
}

COST = {
    "power_loss": ("电解槽前供电损耗率（0–1）", 0, "float", 0, .99),
    "other_capex": ("其他一次性投资（元）", 0, "float", 0, None),
    "other_fixed_om": ("其他固定运营成本（元/年）", 0, "float", 0, None),
    "variable_om_per_kg": ("其他可变成本（元/kg）", 0, "float", 0, None),
    "electricity_growth": ("电价年变化率（比例）", 0, "float", -.99, 1),
    "water_growth": ("水价年变化率（比例）", 0, "float", -.99, 1),
    "om_growth": ("运维费年变化率（比例）", 0, "float", -.99, 1),
    "replacement_growth": ("换堆成本年变化率（比例）", 0, "float", -.99, 1),
    "residual_pct": ("期末残值占电解槽投资比例（0–1）", 0, "float", 0, 1),
}
