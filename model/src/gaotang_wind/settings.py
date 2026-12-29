"""Editable defaults for the Gaotang wind-storage desktop model."""


def num(label, value, low=0, high=None):
    return label, value, "float", low, high


def integer(label, value, low=1, high=None):
    return label, value, "int", low, high


def flag(label, value):
    return label, value, "bool", None, None


OPERATION = {
    "initial_soc": num("每个回测块初始 SOC（0–1）", .5, 0, 1),
    "block_months": integer("回测块长度（月）", 2, 1, 12),
    "plan_bound": flag("并网出力受发电计划约束", True),
    "block_dis_in_curt": flag("弃电时段禁放", True),
    "curt_eps": num("禁放触发弃电功率（MW）", .1),
    "track_db": num("跟曲线策略偏差死区（MW）", .5),
    "F": integer("MPC 精细预测步数（15 分钟/步）", 16, 1, 288),
    "tail": flag("MPC 启用远期小时级预估", True),
    "horizon_h": num("MPC 远期视野（h）", 36, 1, 168),
    "time_limit": num("单次优化求解时限（秒）", 5, .1, 600),
    "mpc_start": integer("MPC 每日开始时刻（整点）", 0, 0, 23),
    "mpc_end": integer("MPC 每日结束时刻（整点）", 24, 1, 24),
    "declare_with_assessment": flag("联合优化的日前申报也考虑考核", False),
    "decl_cyc_frac": num("日前申报占每日等效循环比例（0–1）", 1, 0, 1),
    "eps": num("优化中的吞吐量惩罚系数", .001),
    "track_energy_capture": num("跟曲线电能量收益捕获率（0–1）", 1, 0, 1),
    "track_assessment_capture": num("跟曲线考核收益捕获率（0–1）", 1, 0, 1),
}

ASSESSMENT = {
    "plan_enabled": flag("计算发电计划曲线考核", True),
    "forecast_enabled": flag("计算预测偏差考核", True),
    "use_delivery_ledger": flag("原版高唐输入使用台账校准与缺测外推", True),
    "only_reduce": flag("储能只允许朝减少偏差的方向调整申报", True),
    "viol_pen": num("储能违反消偏方向的惩罚（元/MWh）", 20000),
    "cm": num("考核结算单价（元/MWh）", 323.6),
    "plan_multiplier": num("计划考核净额系数（0–1）", .30, 0, 1),
    "plan_band_pct": num("计划允许偏差比例（0–1）", .02, 0, 1),
    "plan_band_mw": num("计划允许偏差下限（MW）", 1),
    "negative_threshold": num("低价档电价阈值（元/MWh）", 0, None),
    "negative_inclusive": flag("低价档含等于阈值", True),
    "high_threshold": num("高价欠发档电价阈值（元/MWh）", 500, None),
    "negative_gamma": num("低价档考核系数", 3),
    "high_gamma": num("高价欠发档考核系数", 5),
    "normal_gamma": num("普通档考核系数", 1),
    "plan_cap": num("计划考核月度封顶比例（0–1）", .10, 0, 1),
    "forecast_cap_item": num("预测单项月度封顶比例（0–1）", .08, 0, 1),
    "forecast_cap_total": num("预测合计月度封顶比例（0–1）", .10, 0, 1),
    "forecast_us_normal": num("超短期预测偏差带·非限电（0–1）", .25, 0, 1),
    "forecast_us_limited": num("超短期预测偏差带·限电（0–1）", .28, 0, 1),
    "forecast_da_normal": num("短期预测偏差带·非限电（0–1）", .30, 0, 1),
    "forecast_da_limited": num("短期预测偏差带·限电（0–1）", .33, 0, 1),
    "forecast_band_mw": num("预测允许偏差下限（MW）", 1),
    "forecast_ratio_low": num("预测偏差低档上限（倍）", .5),
    "forecast_ratio_mid": num("预测偏差中档上限（倍）", 1),
    "forecast_alpha_low": num("预测偏差低档系数", .1),
    "forecast_alpha_mid": num("预测偏差中档系数", .3),
    "forecast_alpha_high": num("预测偏差高档系数", .7),
    "pressure_enabled": flag("启用计划压降情景", False),
    "theta": num("压降欠发触发比例（0–1）", .1, 0, 1),
    "alpha": integer("压降持续步数", 4, 1, 96),
    "beta": num("压降比例放大系数", 1.5),
    "gamma": integer("压降恢复步数", 2, 1, 96),
    "r_est": num("MPC 预估欠发比例（0–1）", .3, 0, 1),
}

FINANCE = {
    "annual_revenue_wan": ("年收益覆盖（万元，null 按回测结果）", None, "?float", None, None),
    "total_capex_wan_override": ("建设期固投覆盖（万元，null 按容量推算）", None, "?float", 0, None),
    "battery_capex_wan_override": ("电池固投覆盖（万元，null 按单价推算）", None, "?float", 0, None),
    "annual_operating_days": num("经评年运营天数（天）", 330, 1, 366),
    "initial_soh_ratio": num("初始 SOH（0–1）", .95, .01, 1),
    "main_unit_price": num("主设备单价（元/Wh）", .77),
    "battery_unit_price": num("电池单价（元/Wh）", .68),
    "consulting_unit_price": num("咨询费单价（元/Wh）", 0),
    "replace_battery_price": num("换电池单价（元/Wh）", .40),
    "battery_residual_rate": num("电池残值率（0–1）", .05, 0, 1),
    "other_residual_rate": num("其他设备残值率（0–1）", .05, 0, 1),
    "depr_years_other": integer("其他设备折旧年数", 10),
    "depr_years_civil": integer("建安折旧年数", 10),
    "depr_years_consulting": integer("咨询费折旧年数", 10),
    "vat_main": num("主设备增值税率（0–1）", .13, 0, 1),
    "vat_civil": num("建安增值税率（0–1）", .09, 0, 1),
    "vat_consulting": num("咨询费增值税率（0–1）", .06, 0, 1),
    "opex_labor_per_wh": num("运维人工单价（元/Wh）", .014),
    "opex_maint_per_wh": ("维护单价（元/Wh，null 按总运维推算）", None, "?float", None, None),
    "opex_insurance_rate": num("保险费率（0–1）", .0015, 0, 1),
    "opex_growth": num("运维年增长率（比例）", .01, -1, 1),
    "vat_opex": num("运维增值税率（0–1）", .06, 0, 1),
    "loan_vat_dedu": num("运营期贷款抵扣率（0–1）", .13, 0, 1),
    "construction_years": num("建设期（年）", .25),
    "construction_loan_rate": num("建设期贷款利率（0–1）", .05, 0, 1),
    "construction_loan_vat": num("建设期贷款抵扣率（0–1）", .13, 0, 1),
    "emc_share_yr1": num("首年 EMC 分成（0–1）", 1, 0, 1),
    "emc_share_decay": num("EMC 分成年变化（比例）", 0, -1, 1),
    "vat_emc": num("EMC 收入增值税率（0–1）", .06, 0, 1),
    "vat_other_income": num("其他收入增值税率（0–1）", .13, 0, 1),
    "surcharge_rate": num("税金及附加比例（0–1）", .1, 0, 1),
    "stamp_tax_rate": num("印花税率（0–1）", .0003, 0, 1),
    "subsidy_mode": integer("经评补贴模式（0 无 / 1 度电 / 2 投资 / 3 自定义）", 0, 0, 3),
    "subsidy_per_kwh": num("经评度电补贴（元/kWh）", 0),
    "subsidy_invest": num("经评投资补贴（万元）", 0),
    "subsidy_custom": ("自定义逐年经评补贴（万元，JSON 数组）", [], "list", None, None),
}

MODE = {
    "years": ("覆盖经评运营期（年，null 用所选方案默认）", None, "?int", 1, 40),
    "replace_year": ("覆盖换电年份（0 不换，null 用所选方案默认）", None, "?int", 0, 40),
    "cycle_life": ("覆盖电池循环寿命（次，null 用所选方案默认）", None, "?float", 1, None),
    "eol": ("覆盖电池寿命终点 SOH（0–1，null 用所选方案默认）", None, "?float", .01, 1),
    "depr_years_battery": ("覆盖原电池折旧年数（null 用所选方案默认）", None, "?int", 1, 40),
    "depr_years_replace": ("覆盖换电池折旧年数（null 用所选方案默认）", None, "?int", 1, 40),
    "clamp_income_tax_quan": ("覆盖所得税钳位（null 用所选方案默认）", None, "?bool", None, None),
}


def defaults(specs):
    return {key: spec[1] for key, spec in specs.items()}
