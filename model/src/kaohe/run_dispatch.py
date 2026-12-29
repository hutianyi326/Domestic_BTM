# -*- coding: utf-8 -*-
"""指定配置的调度底稿 (8760 小时表 + 逐槽表, 15min / 5min 数据均可)

用法:
  python run_dispatch.py --e 10 --p 5
  python run_dispatch.py --e 10 --p 5 --out out/调度底稿.xlsx --no-slot

口径参数取自 config.py, 与 run_sizing.py 完全一致 —— 底稿的数必须能和定容表对上。
"""
import argparse
import os
import sys

import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import config as C
import data_adapter as DA
import kaohe_lp as KL
from run_sizing import make_ctx

FILL_HDR = PatternFill("solid", fgColor="BDD7EE")


def build(data, e_mwh, p_mw):
    ctx = make_ctx(data, e_mwh, p_mw)
    r = KL.run_year(ctx, mode=C.LP_MODE)
    s = r["series"]
    dt = data["dt_hours"]
    n = len(data["actual"])

    # LP 未覆盖的槽(首尾不完整窗口)补 0, 保证 8760 完整
    covered = np.zeros(n, dtype=bool)
    covered[np.concatenate(data["windows"])] = True
    covf = covered.astype(float)

    off = (s["s_act"] - s["s_dec"]) * covf              # 储能偏离申报
    dev = data["werr"] + off                           # 上网偏差
    ex = np.clip(np.abs(dev) - ctx.allow, 0, None) * (~ctx.exempt)
    g = np.where(dev > 0, ctx.g_over, ctx.g_under)
    kh_res = ex * g * dt * ctx.cm
    ex0 = np.clip(np.abs(data["werr"]) - ctx.allow, 0, None) * (~ctx.exempt)
    g0 = np.where(data["werr"] > 0, ctx.g_over, ctx.g_under)
    kh_base = ex0 * g0 * dt * ctx.cm

    ts = pd.to_datetime(pd.Series(np.asarray(data["ts"])))
    node = data.get("price_node", data["price_sell"])
    q = pd.DataFrame({
        "日期": ts.dt.strftime("%Y-%m-%d").values,
        "时刻": ts.dt.strftime("%H:%M").values,
        "_hour": ts.dt.hour.values,
        "场站实发(kW)": data["actual"],
        "场站理论(kW)": data["actual"] + data["curt"],
        "弃电量(kW)": data["curt"],
        "发电计划(kW)": data["plan"],
        "场站偏差(kW)": data["werr"],
        "节点电价(元/kWh)": node,
        "结算电价(元/kWh)": data["price_ess"],
        "弃电充电(kW)": s["chg_c"] * covered,
        "转移充电(kW)": s["chg_n"] * covered,
        "总充电(kW)": (s["chg_c"] + s["chg_n"]) * covered,
        "放电(kW)": s["dis"] * covered,
        "SOC(kWh)": s["soc"],
        "储能申报(kW)": s["s_dec"] * covf,
        "储能实际(kW)": s["s_act"] * covered,
        "偏离申报(kW)": off,
        "上网偏差(kW)": np.where(covered, dev, data["werr"]),
        "允许带(kW)": ctx.allow,
        "免考": np.where(ctx.exempt, "是", ""),
        "γ": g,
        "放电收入(元)": s["dis"] * data["price_ess"] * dt * covered,
        "充电成本(元)": s["chg_n"] * ctx.p_pv * dt * covered,          # 与 LP 同口径: 负电价按原值
        "原本考核(元)": kh_base,
        "残余考核(元)": np.where(covered, kh_res, kh_base),
        "偏差考核减免(元)": np.where(covered, kh_base - kh_res, 0.0),
    })
    q["净现金流(元)"] = (q["放电收入(元)"] - q["充电成本(元)"] + q["偏差考核减免(元)"]).round(2)

    POWER = ["场站实发(kW)", "场站理论(kW)", "弃电量(kW)", "发电计划(kW)",
             "弃电充电(kW)", "转移充电(kW)", "总充电(kW)", "放电(kW)",
             "节点电价(元/kWh)", "结算电价(元/kWh)", "储能实际(kW)", "上网偏差(kW)"]
    MONEY = ["放电收入(元)", "充电成本(元)", "原本考核(元)", "残余考核(元)",
             "偏差考核减免(元)", "净现金流(元)"]
    agg = {c: (c, "mean") for c in POWER}          # 功率/电价列取小时均值
    agg.update({c: (c, "sum") for c in MONEY})     # 金额列求和
    agg["SOC(kWh)"] = ("SOC(kWh)", "last")
    agg["免考槽数"] = ("免考", lambda x: (x == "是").sum())
    h = (q.groupby(["日期", "_hour"], as_index=False).agg(**agg)
           .rename(columns={"_hour": "时"})
           .sort_values(["日期", "时"]).reset_index(drop=True))
    h = h[["日期", "时"] + POWER + ["SOC(kWh)", "免考槽数"] + MONEY]

    for d in (h, q):
        for c in d.columns:
            if d[c].dtype.kind == "f":
                d[c] = d[c].round(2)
    return h, q.drop(columns=["_hour"]), dt


def main():
    ap = argparse.ArgumentParser(description="调度底稿导出")
    ap.add_argument("--data", default=C.DEFAULT_DATA)
    ap.add_argument("--out", default=C.DEFAULT_OUT_DISPATCH)
    ap.add_argument("--e", type=float, required=True, help="储能容量 MWh")
    ap.add_argument("--p", type=float, required=True, help="储能功率 MW")
    ap.add_argument("--no-slot", action="store_true",
                    help="只出小时表, 不出逐槽表(对外交付建议加此项)")
    a = ap.parse_args()

    from solver import active_name
    slv = active_name()
    print("  求解器: %s%s" % (slv, "" if slv == C.LP_SOLVER
                              else "  ⚠️ 与 config.LP_SOLVER=%s 不符, 减免口径会变" % C.LP_SOLVER))
    data = DA.load(a.data, station_cap_kw=C.STATION_CAP_KW, verbose=True)
    h, q, dt = build(data, a.e, a.p)

    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    with pd.ExcelWriter(a.out, engine="openpyxl") as w:
        h.to_excel(w, sheet_name="8760小时调度底稿", index=False)
        if not a.no_slot:
            q.to_excel(w, sheet_name="%dmin逐槽底稿" % int(round(dt * 60)), index=False)
    wb = openpyxl.load_workbook(a.out)
    for sn in wb.sheetnames:
        ws = wb[sn]
        for j in range(1, ws.max_column + 1):
            c = ws.cell(1, j)
            c.fill = FILL_HDR; c.font = Font(bold=True)
            ws.column_dimensions[get_column_letter(j)].width = \
                max(11, min(20, len(str(c.value)) + 3))
        ws.freeze_panes = "C2"
    wb.save(a.out)

    # ── 自检: 这三条不过就别发出去 ──
    tot = q["场站实发(kW)"] + q["放电(kW)"]
    cap = C.INJECT_CAP_KW
    print("\n配置 %.2f MWh / %.2f MW" % (a.e, a.p))
    print("年度: 放电 %.0f MWh | 充电 %.0f MWh | 放/充 %.4f | 放电收入 %.1f万 | 减免 %.1f万"
          % (q["放电(kW)"].sum() * dt / 1000, q["总充电(kW)"].sum() * dt / 1000,
             q["放电(kW)"].sum() / max(q["总充电(kW)"].sum(), 1),
             q["放电收入(元)"].sum() / 1e4, q["偏差考核减免(元)"].sum() / 1e4))
    print("自检: 逐槽合功率 max %.0f kW / 上限 %.0f kW → 越界 %d 槽"
          % (tot.max(), cap, (tot > cap + 1).sum()))
    _blk = np.zeros(len(q), dtype=bool)                   # 与 LP 同口径: -1 标记; 可选再加 弃电量>0
    if C.BLOCK_DURING_CURT:
        _blk |= q["结算电价(元/kWh)"].to_numpy() < 0
    if C.BLOCK_BY_CURT:
        _blk |= q["弃电量(kW)"].to_numpy() > 1e-6
    print("      禁放时段放电: %d 槽 (应为 0)" % (_blk & (q["放电(kW)"].to_numpy() > 0.5)).sum())
    print("已写出: %s%s" % (a.out, "  (仅小时表)" if a.no_slot else "  (小时表 + 逐槽表)"))


if __name__ == "__main__":
    main()
