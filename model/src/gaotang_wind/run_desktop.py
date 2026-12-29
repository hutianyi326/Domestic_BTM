"""Adapt the Gaotang delivery model to user-uploaded files and desktop jobs."""
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, replace
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

import run_wanghai as engine
from settings import ASSESSMENT, FINANCE, OPERATION, defaults

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
from finance_py import ALL_MODES
from npv import _python_npv_one


DT = 0.25
CAPTURE = {"mpc": (0.85, 0.8), "track": (1.0, 1.0)}
STRATEGY = {"mpc": "联合优化", "track": "跟曲线"}
# Delivery summarize2.py calibrates these specific inputs against Gaotang's ledger.
DELIVERY_INPUTS = {
    "598316e10620b6f5c76f97aba9c995e05deaabb7ba68eb66276de79ba10d580a",
    "526e80a5b6213ad817951c637b04020595c47a0f838fec4146b62a622c34894e",
    "51623448174f4e8e661315627eb2f730ba24101bca1ff2967100e0d1e508af09",
    "1c4d32bc308c07964635d21d21c3021f1f58b28036d9462cad9274f98b910ca6",
}
LEDGER = pd.Series({
    "2026-01": 1692.2, "2026-02": 1546.5, "2026-03": 2446.9,
    "2026-04": 2314.2, "2026-05": 2259.6, "2026-06": 2128.3, "2026-07": 1913.4,
})
HEADERS = {
    "时间(段末)": "t", "发电计划(MW)": "plan", "实发(MW)": "act",
    "模型可用=实发+弃电(MW)": "avail_model", "弃电(MW)": "curt_mw",
    "实时节点电价(元/MWh)": "price", "免考": "exempt", "限电段": "curtailed",
    "可用功率(MW)": "avail_mw", "超短期预测(MW)": "us_fc_mw", "短期预测(MW)": "st_fc_mw",
}


def load_input(path, assessment, forecast_enabled=True):
    if path.suffix.lower() == ".xlsx":
        data = pd.read_excel(path, sheet_name="15分钟数据").rename(columns=HEADERS)
    else:
        data = pd.read_parquet(path)
    if data.columns.duplicated().any():
        raise ValueError("输入包含重复字段。")
    required = ["t", "plan", "act", "price"]
    numeric = required[1:]
    if "avail_model" not in data and "curt_mw" not in data:
        raise ValueError("请提供模型可用功率或弃电功率。")
    numeric += [key for key in ("avail_model", "curt_mw") if key in data]
    flags = ["exempt", "curtailed"]
    if assessment:
        required += flags
        if forecast_enabled:
            numeric += ["avail_mw", "us_fc_mw", "st_fc_mw"]
    missing = set(required + numeric) - set(data)
    if missing:
        names = {value: key for key, value in HEADERS.items()}
        raise ValueError("缺少字段：" + "、".join(names[k] for k in sorted(missing)))
    data = data.copy()
    data["t"] = pd.to_datetime(data["t"], errors="raise")
    if data["t"].dt.tz is not None:
        raise ValueError("请使用无时区的场站本地段末时间。")
    data = data.sort_values("t").reset_index(drop=True)
    if (data.empty or data["t"].isna().any() or len(data) % 96
            or data["t"].iloc[0].time().isoformat() != "00:15:00"
            or not data["t"].diff().iloc[1:].eq(pd.Timedelta(minutes=15)).all()):
        raise ValueError("时序须以 00:15 为首个段末，连续覆盖完整天数，每天 96 段。")
    for name in numeric:
        data[name] = pd.to_numeric(data[name], errors="raise")
        if not np.isfinite(data[name]).all():
            raise ValueError(f"输入字段 {name} 含空值或无效数值。")
    if "avail_model" not in data:
        data["avail_model"] = data["act"].clip(lower=0) + data["curt_mw"]
    if (data["avail_model"] < 0).any() or ("curt_mw" in data and (data["curt_mw"] < 0).any()):
        raise ValueError("模型可用功率和弃电量须为非负。")
    for key in flags:
        if assessment:
            values = data[key].astype(str).str.strip().str.lower().map({
                "true": True, "false": False, "1": True, "0": False, "是": True, "否": False,
            })
            if values.isna().any():
                raise ValueError(f"字段 {key} 须填写 True/False、1/0 或是/否。")
            data[key] = values.astype(bool)
        else:
            data[key] = False
    data["month"] = (data["t"] - pd.Timedelta(minutes=15)).dt.strftime("%Y-%m")
    return data


def configure_assessment(cfg):
    model, forecast = engine.M, engine.FK
    model.BAND_PCT, model.PLAN_MIN_BAND = cfg["plan_band_pct"], cfg["plan_band_mw"]
    model.NEG_LE, model.NEG_THR, model.HIGH_THR = cfg["negative_inclusive"], cfg["negative_threshold"], cfg["high_threshold"]
    model.NEG_GAMMA, model.HIGH_GAMMA, model.NORMAL_GAMMA = (
        cfg["negative_gamma"], cfg["high_gamma"], cfg["normal_gamma"],
    )
    forecast.BANDS = {
        "us": (cfg["forecast_us_normal"], cfg["forecast_us_limited"]),
        "da": (cfg["forecast_da_normal"], cfg["forecast_da_limited"]),
    }
    forecast.MIN_BAND_MW = cfg["forecast_band_mw"]
    forecast.RATIO_LOW, forecast.RATIO_MID = cfg["forecast_ratio_low"], cfg["forecast_ratio_mid"]
    forecast.ALPHA_LOW, forecast.ALPHA_MID, forecast.ALPHA_HIGH = (
        cfg["forecast_alpha_low"], cfg["forecast_alpha_mid"], cfg["forecast_alpha_high"],
    )
    forecast.CAP_ITEM, forecast.CAP_TOTAL = cfg["forecast_cap_item"], cfg["forecast_cap_total"]


def run_block(task):
    block, power, strategy, cfg = task
    assessment = cfg["assessment"]
    policy, operation = cfg["assessment_options"], cfg["operation"]
    configure_assessment(policy)
    forecast_enabled = assessment and policy["forecast_enabled"]
    data = engine.chunk(block, np.arange(len(block)), cfg["nonlimit_exempt"] and assessment)
    if forecast_enabled:
        data["fc"] = {
            "us": block["us_fc_mw"].to_numpy(), "da": block["st_fc_mw"].to_numpy(),
            "curt": block["curtailed"].to_numpy(),
            "w_us": np.full(len(block), policy["cm"]), "w_da": np.full(len(block), policy["cm"]),
        }
    prm = engine.params(
        P=power, E=power * cfg["duration"], cap=cfg["station_mw"], mech=cfg["mechanism"],
        dod=cfg["dod"], eta_c=cfg["eta_c"], eta_d=cfg["eta_d"],
        threshold=cfg["threshold"], curt_threshold=cfg["curt_threshold"],
        daily_one_cycle=cfg["daily_one_cycle"],
        plan_bound=operation["plan_bound"],
        kh_price=policy["plan_multiplier"] * policy["cm"] if assessment and policy["plan_enabled"] else 0.0,
        storage_rule="only_reduce" if assessment and policy["only_reduce"] else "off",
        viol_pen=policy["viol_pen"],
        soc0=operation["initial_soc"] * power * cfg["duration"],
        mpc_hours=(operation["mpc_start"], operation["mpc_end"]),
        **{key: operation[key] for key in (
            "block_dis_in_curt", "curt_eps", "track_db", "F", "tail", "horizon_h", "time_limit",
            "decl_cyc_frac", "eps",
        )},
    )
    if assessment and policy["pressure_enabled"]:
        prm.update({key: policy[key] for key in ("theta", "alpha", "beta", "gamma", "r_est")})
    model = engine.M
    declare = model.declare_kh if assessment and operation["declare_with_assessment"] else model.declare
    declaration = declare(data, prm) if strategy == "mpc" else None
    rec = model.backtest(data, strategy, prm, declaration)
    price, curtailed, month = data["price"], block["curtailed"].to_numpy(), block["month"].to_numpy()
    net = rec["d"] - rec["cn"]
    frame = pd.DataFrame({
        "month": month, "dis": rec["d"] * DT, "cn": rec["cn"] * DT, "cc": rec["cc"] * DT,
        "spot": net * price * DT, "net": net * DT, "kh": rec["kh"],
        "pressure_loss": rec["lost"] * (price + prm["mech"]) * DT,
        "energy": block["act"].clip(lower=0).to_numpy() * DT,
    })
    for item, column in (("us", "us_fc_mw"), ("da", "st_fc_mw")):
        if forecast_enabled:
            measured = np.where(curtailed, block["avail_mw"].to_numpy(), rec["a"])
            forecast = block[column].to_numpy() + rec["p"] - rec["pl_eff"]
            frame[item] = engine.FK.slot_penalty(measured, forecast, curtailed, item)[0]
        else:
            frame[item] = 0.0
    monthly = frame.groupby("month").sum()
    monthly["soc_adj"] = 0.0
    soc0 = prm["soc0"]
    monthly.loc[month[-1], "soc_adj"] = (rec["soc"][-1] - soc0) * prm["eta_d"] * (price + prm["mech"]).mean()
    return power, strategy, monthly, rec["fails"]


def assessment_amounts(base, storage, gaotang_ledger, policy):
    cm = policy["cm"]
    plan_cap = policy["plan_cap"] * base["energy"] * cm
    plan0, plan1 = np.minimum(base["kh"], plan_cap), np.minimum(storage["kh"], plan_cap)
    projected = pd.Series(0.0, index=base.index)
    if gaotang_ledger:
        observed = base.index < "2026-06"
        raw0, raw1 = base["us"] + base["da"], storage["us"] + storage["da"]
        k = LEDGER.loc["2026-01":"2026-05"] / raw0.loc["2026-01":"2026-05"]
        weights = k.reindex(raw0.index[observed], fill_value=k.mean())
        baseline = raw0[observed] * weights
        adjusted = raw1[observed] * weights
        late = raw0.index[~observed]
        late_rate = (LEDGER.loc["2026-06":"2026-07"] / base.loc["2026-06":"2026-07", "energy"]).mean()
        late_base = LEDGER.reindex(late).fillna(late_rate * base.loc[late, "energy"])
        late_actual = late_base * adjusted.sum() / baseline.sum()
        fc0, fc1 = pd.concat([baseline, late_base]), pd.concat([adjusted, late_actual])
        projected.loc[late] = (late_base - late_actual) * cm
    else:
        fc0 = engine.FK.monthly_cap(base["us"], base["da"], base["energy"])
        fc1 = engine.FK.monthly_cap(storage["us"], storage["da"], base["energy"])
    return plan0, plan1, fc0 * cm, fc1 * cm, projected


def resolve_finance_mode(cfg):
    mode = ALL_MODES[cfg["finance_mode"]]
    overrides = {key: value for key, value in cfg.get("mode_overrides", {}).items() if value is not None}
    if "replace_year" in overrides:
        overrides["replace_year"] = overrides["replace_year"] or None
        overrides["payback_style"] = "twostage" if overrides["replace_year"] else "simple"
    if overrides:
        mode = replace(mode, **overrides)
    if mode.replace_year is not None and not 2 <= mode.replace_year <= mode.years:
        raise ValueError("换电年份须在第 2 年至运营期末之间，填 0 表示不换电。")
    if cfg["finance_overrides"].get("loan_years", 10) > mode.years:
        raise ValueError("贷款年限不能超过经评运营期。")
    ALL_MODES["desktop-custom"] = mode
    return mode


def run(config_path):
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    cfg = {
        "duration": 2.0, "dod": 0.95, "eta_c": 0.92, "eta_d": 0.92,
        "threshold": 0.10, "curt_threshold": 0.10, "daily_one_cycle": False,
        "mpc_energy_capture": CAPTURE["mpc"][0], "mpc_assessment_capture": CAPTURE["mpc"][1],
        "finance_mode": "15y-NO", "finance_overrides": {},
        **cfg,
    }
    cfg["operation"] = {**defaults(OPERATION), **cfg.get("operation", {})}
    cfg["assessment_options"] = {**defaults(ASSESSMENT), **cfg.get("assessment_options", {})}
    cfg["finance_overrides"] = {**defaults(FINANCE), **cfg["finance_overrides"]}
    operation, policy = cfg["operation"], cfg["assessment_options"]
    configure_assessment(policy)
    finance_mode = resolve_finance_mode(cfg)
    if not (1 - cfg["dod"]) / 2 <= operation["initial_soc"] <= (1 + cfg["dod"]) / 2:
        raise ValueError("初始 SOC 须在放电深度确定的可运行区间内。")
    if operation["mpc_start"] >= operation["mpc_end"]:
        raise ValueError("MPC 开始时刻须早于结束时刻。")
    if policy["negative_threshold"] >= policy["high_threshold"] or policy["forecast_ratio_low"] >= policy["forecast_ratio_mid"]:
        raise ValueError("山东考核的低档阈值须小于对应的高档阈值。")
    directory = config_path.parent
    source = directory / cfg["input"]
    df = load_input(source, cfg["assessment"], policy["forecast_enabled"])
    ledger = (cfg["assessment"] and policy["forecast_enabled"] and policy["use_delivery_ledger"]
              and hashlib.sha256(source.read_bytes()).hexdigest() in DELIVERY_INPUTS)
    annual = len(df) in (365 * 96, 366 * 96)
    month = df["month"]
    block_months = operation["block_months"]
    groups = month.str[:4] + "-" + ((month.str[5:].astype(int) - 1) // block_months * block_months + 1).astype(str).str.zfill(2)
    blocks = [block.reset_index(drop=True) for _, block in df.groupby(groups, sort=False)]
    cases = [(0.0, "none")] + [(float(p), s) for p in cfg["sizes"] for s in cfg["strategies"]]
    tasks = [(block, p, s, cfg) for p, s in cases for block in blocks]
    totals = {key: [] for key in cases}
    failures = dict.fromkeys(cases, 0)
    print(f"有效输入 {len(df):,} 段，正在计算 {len(tasks)} 个回测任务。", flush=True)
    with ProcessPoolExecutor(max_workers=min(cfg["workers"], len(tasks))) as pool:
        futures = [pool.submit(run_block, task) for task in tasks]
        for i, future in enumerate(as_completed(futures), 1):
            p, s, monthly, failed = future.result()
            totals[p, s].append(monthly)
            failures[p, s] += failed
            print(f"[{i}/{len(tasks)}] {STRATEGY.get(s, '无储能')} {p:g} MW", flush=True)
    base = pd.concat(totals[0.0, "none"]).groupby(level=0).sum()
    if ledger:
        calibration = (base["us"] + base["da"]).loc["2026-01":"2026-05"]
        ledger = bool(calibration.gt(0).all() and base.loc["2026-06":"2026-07", "energy"].gt(0).all())
    rows, monthly_tables = [], []
    for p, strategy in cases[1:]:
        r = pd.concat(totals[p, strategy]).groupby(level=0).sum()
        pressure_gain = base["pressure_loss"] - r["pressure_loss"]
        energy = r["spot"] + r["net"] * cfg["mechanism"] + r["soc_adj"] + pressure_gain
        plan0, plan1, fc0, fc1, projected = assessment_amounts(base, r, ledger, policy)
        plan, forecast = plan0 - plan1, fc0 - fc1
        capture_energy, capture_penalty = (
            (cfg["mpc_energy_capture"], cfg["mpc_assessment_capture"]) if strategy == "mpc"
            else (operation["track_energy_capture"], operation["track_assessment_capture"])
        )
        value = (energy.sum() * capture_energy + (plan.sum() + forecast.sum()) * capture_penalty) * cfg["share"]
        subsidy = r["net"].sum() * cfg["subsidy"] * capture_energy * cfg["share"]
        e = p * cfg["duration"]
        summary = {
            "策略": STRATEGY[strategy], "功率(MW)": p, "容量(MWh)": e,
            "等效循环(测算期)": r["dis"].sum() / (e * cfg["dod"] * cfg["eta_d"]),
            "充弃电(MWh)": r["cc"].sum(), "转移充电(MWh)": r["cn"].sum(),
            "放电(MWh)": r["dis"].sum(), "电能量收益(万元)": energy.sum() / 1e4,
            "计划曲线考核减免(万元)": plan.sum() / 1e4, "预测偏差考核减免(万元)": forecast.sum() / 1e4,
            "其中预测外推(万元)": projected.sum() / 1e4, "测算期折算收益(万元)": value / 1e4,
            "其中压降损失减少(万元)": pressure_gain.sum() / 1e4,
            "补贴(万元)": subsidy / 1e4, "总造价(万元)": cfg["cost"] * e * 100,
            "MPC回退次数": failures[p, strategy],
        }
        if annual:
            finance_args = (r["dis"].sum() / e, e, cfg["duration"], cfg["cost"], "desktop-custom")
            indicators = _python_npv_one(value, *finance_args, finance_overrides=cfg["finance_overrides"])
            subsidy_options = cfg["finance_overrides"].copy()
            if subsidy_options["annual_revenue_wan"] is not None:
                subsidy_options["annual_revenue_wan"] += subsidy / 1e4
            with_subsidy = _python_npv_one(value + subsidy, *finance_args, finance_overrides=subsidy_options)
            summary.update({
                "全投资税后NPV(万元)": indicators["NPV_quan"],
                "全投资税后IRR(%)": 100 * indicators["IRR_quan"] if indicators["IRR_quan"] is not None else None,
                "全投资回收期(年)": indicators["PB_quan"],
                "含补贴全投资税后NPV(万元)": with_subsidy["NPV_quan"],
                "含补贴全投资税后IRR(%)": 100 * with_subsidy["IRR_quan"] if with_subsidy["IRR_quan"] is not None else None,
            })
        rows.append(summary)
        monthly_tables.append(pd.DataFrame({
            "月份": r.index, "策略": STRATEGY[strategy], "功率(MW)": p,
            "充弃电(MWh)": r["cc"], "转移充电(MWh)": r["cn"], "放电(MWh)": r["dis"],
            "电能量收益(万元)": energy / 1e4, "无储能计划曲线考核(万元)": plan0 / 1e4,
            "配储后计划曲线考核(万元)": plan1 / 1e4, "无储能预测偏差考核(万元)": fc0 / 1e4,
            "配储后预测偏差考核(万元)": fc1 / 1e4, "其中预测外推减免(万元)": projected / 1e4,
        }))
    summary = pd.DataFrame(rows)
    if annual:
        summary = summary.sort_values("全投资税后NPV(万元)", ascending=False)
    method = {
        "测算模式": "考虑偏差考核（仅适用于山东省）" if cfg["assessment"] else "不考虑偏差考核",
        "计划曲线考核": ("非限电时段免考" if cfg["nonlimit_exempt"] else "非限电时段照常考核")
        if cfg["assessment"] and policy["plan_enabled"] else "关闭",
        "预测偏差考核": ("高唐台账校准和缺测月份外推" if ledger else "按上传预测数据和交付包月度封顶规则")
        if cfg["assessment"] and policy["forecast_enabled"] else "关闭",
        "起止段末": f"{df['t'].iloc[0]} 至 {df['t'].iloc[-1]}",
        "数据量": f"{len(df):,} 段 / {len(df)//96} 天",
        "经评": cfg["finance_mode"] + "，按完整代表年测算" if annual else "部分年度，仅给出测算期结果",
        "风场额定功率(MW)": cfg["station_mw"], "储能时长(h)": cfg["duration"],
        "放电深度(%)": cfg["dod"] * 100, "充电效率(%)": cfg["eta_c"] * 100,
        "放电效率(%)": cfg["eta_d"] * 100,
        "转移充电价差门槛(元/kWh)": cfg["threshold"], "充弃电价差门槛(元/kWh)": cfg["curt_threshold"],
        "每日最多一次等效循环": "是" if cfg["daily_one_cycle"] else "否",
        "联合优化电能量收益捕获率(%)": cfg["mpc_energy_capture"] * 100,
        "联合优化考核收益捕获率(%)": cfg["mpc_assessment_capture"] * 100,
        "储能造价(元/Wh)": cfg["cost"], "机制补差(元/MWh)": cfg["mechanism"],
        "另计补贴(元/MWh)": cfg["subsidy"], "分成比例": cfg["share"],
    }
    finance = cfg["finance_overrides"]
    method.update({
        "折现率(%)": finance.get("discount_rate", 0.06) * 100,
        "所得税率(%)": finance.get("income_tax_rate", 0.25) * 100,
        "融资比例(%)": finance.get("loan_ratio", 0.80) * 100,
        "贷款年利率(%)": finance.get("loan_rate", 0.05) * 100,
        "贷款年限(年)": finance.get("loan_years", 10),
        "总运维单价(元/Wh)": finance.get("opex_total_per_wh", 0.01),
    })
    for specs, values in ((OPERATION, operation), (ASSESSMENT, policy), (FINANCE, finance)):
        method.update({spec[0]: json.dumps(values[key], ensure_ascii=False) for key, spec in specs.items()})
    method["经评方案实际参数"] = json.dumps(asdict(finance_mode), ensure_ascii=False)
    with pd.ExcelWriter(directory / "风储定容结果.xlsx", engine="openpyxl") as report:
        summary.to_excel(report, sheet_name="定容扫描", index=False)
        pd.concat(monthly_tables).to_excel(report, sheet_name="月度明细", index=False)
        pd.DataFrame(method.items(), columns=["项目", "口径"]).to_excel(report, sheet_name="测算口径", index=False)
    summary.to_json(directory / "result.json", orient="records", force_ascii=False)
    print("测算完成。", flush=True)


if __name__ == "__main__":
    try:
        run(Path(sys.argv[1]).resolve())
    except ValueError as exc:
        print(f"输入或参数有误：{exc}", flush=True)
        sys.exit(2)
