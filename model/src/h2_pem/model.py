"""Off-grid wind/PV to hydrogen using the H2Integrate ECO PEM simulation."""
from io import BytesIO
import warnings

import numpy as np
import pandas as pd

from .upstream.run_PEM_main import run_PEM_clusters
from .settings import COST, PEM


SAMPLE_COLUMNS = ("时间", "风电功率(kW)", "光伏功率(kW)")


def load_power(source):
    with pd.ExcelFile(source, engine="openpyxl") as workbook:
        sheet = "逐时曲线" if "逐时曲线" in workbook.sheet_names else 0
        data = workbook.parse(sheet)
    time_col = next((k for k in ("时间", "北京时间", "UTC") if k in data), None)
    combined = next((k for k in ("绿电功率(kW)", "风光实发功率(kW)") if k in data), None)
    source_columns = [combined] if combined else [k for k in SAMPLE_COLUMNS[1:] if k in data]
    if time_col is None or not source_columns:
        raise ValueError("需提供时间列及绿电功率，或分别提供风电和光伏功率（kW）。")
    stamp = pd.DatetimeIndex(pd.to_datetime(data[time_col], errors="raise"), name=time_col)
    if (len(stamp) < 2 or stamp.hasnans or stamp.tz is not None
            or not (stamp[1:] - stamp[:-1] == pd.Timedelta(hours=1)).all()
            or not (stamp == stamp.floor("h")).all()):
        raise ValueError("请使用连续的 1 小时整点数据，时间列须无时区、无重复。")
    source_power = data[source_columns].apply(pd.to_numeric, errors="raise").to_numpy(dtype=float)
    if not np.isfinite(source_power).all() or np.any(source_power < 0):
        raise ValueError("功率须为非负数，且不能留空。")
    return pd.Series(source_power.sum(axis=1), index=stamp, name="可用绿电(kW)")


def simulate(power, *, clusters, cluster_mw, min_load, stack_hours, eol_loss_pct, years,
             capex_per_kw, fixed_om_pct, electricity_price, water_price_per_t,
             replacement_pct, discount, pem_options=None, cost_options=None):
    """Apply upstream off-grid allocation and PEM stack performance to an hourly series."""
    if not (clusters > 0 and cluster_mw >= 1 and int(cluster_mw) == cluster_mw):
        raise ValueError("PEM 模型按 1 MW 电堆组装，单簇容量须为正整数 MW。")
    rating_kw = clusters * cluster_mw * 1000
    pem = {**{key: spec[1] for key, spec in PEM.items()}, **(pem_options or {})}
    costs = {**{key: spec[1] for key, spec in COST.items()}, **(cost_options or {})}
    if pem["curve_coeff"] is not None:
        if len(pem["curve_coeff"]) != 5:
            raise ValueError("自定义 I–V 拟合系数须包含 5 项。")
        # The upstream signature has an unused sixth slot.
        pem["curve_coeff"] = [*pem["curve_coeff"], 0]
    fit_points = (1 - min_load) * pem["cell_active_area"] * pem["cell_max_current_density"] / 10
    if pem["curve_coeff"] is None and fit_points < 6:
        raise ValueError("当前最小负荷与电堆参数组合不足以拟合 I–V 曲线。请降低最低运行负荷或提供可信的拟合系数。")
    water_kg_per_kg = pem.pop("water_kg_per_kg")
    if not pem["include_degradation_penalty"]:
        pem.update(use_uptime_deg=False, use_onoff_deg=False, use_fatigue_deg=False)
    params = {
        "eol_eff_percent_loss": eol_loss_pct,
        "uptime_hours_until_eol": stack_hours,
        "turndown_ratio": min_load,
        "water_usage_gal_pr_kg": water_kg_per_kg / 3.79,
        **pem,
    }
    available = power.to_numpy(dtype=float)
    upstream_eff = 1 - costs["power_loss"]
    supply = np.minimum(available * upstream_eff, rating_kw)
    dispatched = np.where(supply >= cluster_mw * 1000 * min_load, supply, 0)
    allocated = dispatched / upstream_eff
    full_year = len(power) in (8760, 8784)
    model_years = years if full_year else 1
    hydrogen = water = oxygen = stack_energy = np.zeros(len(power))
    projected = np.zeros((3, model_years))
    if dispatched.any():
        with warnings.catch_warnings():
            # Upstream operates on idle hours, whose efficiency ratios are undefined.
            warnings.filterwarnings("ignore", category=RuntimeWarning, message=".*(divide by zero|invalid value).*")
            try:
                ts, sums = run_PEM_clusters(
                    dispatched, clusters * cluster_mw, clusters, capex_per_kw,
                    model_years, params, verbose=False,
                ).run()
            except (RuntimeError, FloatingPointError, OverflowError, ZeroDivisionError) as exc:
                raise ValueError("当前 PEM 参数组合无法生成有效的电堆性能曲线。") from exc
        hydrogen, water, oxygen, stack_energy = (
            ts.loc[key].sum() for key in (
                "hydrogen_hourly_production", "water_hourly_usage_kg",
                "oxygen_hourly_production", "Power Consumed [kWh]",
            )
        )
        for result in sums.loc["Performance By Year"]:
            for index, key in enumerate((
                "Annual H2 Production [kg/year]", "Annual Energy Used [kWh/year]",
                "Refurbishment Schedule [MW replaced/year]",
            )):
                projected[index] += list(result[key].values())
    hourly = pd.DataFrame({
        "可用绿电(kW)": available,
        "电解槽供电(kW)": dispatched,
        "制氢侧取电(kW)": allocated,
        "制氢前供电损耗(kW)": allocated - dispatched,
        "未用于制氢的绿电(kW)": np.maximum(0, available - allocated),
        "模型电堆耗电(kWh)": stack_energy,
        "产氢(kg)": hydrogen,
        "模型耗水(kg)": water,
        "副产氧(kg)": oxygen,
    }, index=power.index)
    if not np.isfinite(hourly.to_numpy()).all() or (hourly["产氢(kg)"] < 0).any():
        raise ValueError("PEM 模型返回无效数值，请检查工况后重试。")
    annual = None
    lcoh = None
    if full_year:
        year = np.arange(1, years + 1)
        annual_h2, annual_power, refurbished_mw = projected
        if not np.isfinite(projected).all():
            raise ValueError("PEM 模型返回无效的年度结果。")
        capex = rating_kw * capex_per_kw
        annual_water_t = annual_h2 * water_kg_per_kg / 1000
        electricity = annual_power / upstream_eff * electricity_price * (1 + costs["electricity_growth"]) ** (year - 1)
        water = annual_water_t * water_price_per_t * (1 + costs["water_growth"]) ** (year - 1)
        om = (capex * fixed_om_pct + costs["other_fixed_om"] + annual_h2 * costs["variable_om_per_kg"])
        om *= (1 + costs["om_growth"]) ** (year - 1)
        replacement = refurbished_mw * 1000 * capex_per_kw * replacement_pct * (1 + costs["replacement_growth"]) ** (year - 1)
        annual_cost = electricity + water + om + replacement
        residual = np.zeros(years)
        residual[-1] = capex * costs["residual_pct"]
        discount_factors = (1 + discount) ** -year
        discounted_h2 = np.dot(annual_h2, discount_factors)
        if discounted_h2 > 0:
            lcoh = (capex + costs["other_capex"] + np.dot(annual_cost - residual, discount_factors)) / discounted_h2
        annual = pd.DataFrame({
            "运营年": year, "产氢(kg)": annual_h2, "电解槽供电(kWh)": annual_power,
            "制氢侧取电(kWh)": annual_power / upstream_eff,
            "耗水(t)": annual_water_t, "电堆更换(MW)": refurbished_mw,
            "用电成本(元)": electricity, "用水成本(元)": water, "运维成本(元)": om,
            "换堆成本(元)": replacement, "运营与更换成本(元)": annual_cost, "期末残值(元)": residual,
        })
    return hourly, annual, lcoh


def export_results(hourly, annual, summary):
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        hourly.reset_index().to_excel(writer, sheet_name="逐时制氢", index=False)
        if annual is not None:
            annual.to_excel(writer, sheet_name="逐年经评", index=False)
        pd.DataFrame(summary.items(), columns=["项目", "值"]).to_excel(writer, sheet_name="测算口径", index=False)
    return output.getvalue()
