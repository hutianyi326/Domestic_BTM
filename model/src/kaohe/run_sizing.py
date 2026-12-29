# -*- coding: utf-8 -*-
"""考核感知储能定容 · 主入口

在电能量套利定容的基础上, 把山东两个细则的偏差考核减免计入收益口径, 输出三段定容表:
  A  固定时长 · 容量扫描 · 计列合规成本
  B  固定功率 · 各时长   · 计列合规成本
  C  固定时长 · 容量扫描 · 不计合规成本 (对照 A, 隔离合规成本影响)

用法:
  python run_sizing.py
  python run_sizing.py --data data/xxx.xlsx --out out/定容表.xlsx
  python run_sizing.py --cache out/_scan_cache      # 复用上次扫描结果, 只重出表
  LP_SOLVER=highs python run_sizing.py              # 用 HiGHS 求解, 快 1.5~2x

全部口径参数见 config.py。
"""
import argparse
import os
import sys
import time

import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import config as C
import data_adapter as DA
import kaohe_lp as KL
import kaohe_rules as KR
from npv import _python_npv_one

FILL_HDR = PatternFill("solid", fgColor="BDD7EE")
FILL_SEC = PatternFill("solid", fgColor="D9E1F2")
FILL_PEAK = PatternFill("solid", fgColor="C6EFCE")     # 绿 = 峰值
FILL_PLAT = PatternFill("solid", fgColor="FFEB9C")     # 黄 = 平台期
BOLD = Font(bold=True)

NPVC = "全投资NPV(万元)"
COLS = ["时长(h)", "P(MW)", "E(MWh)", "年循环", "年放电(MWh)", "年充弃电(MWh)",
        "年化电能量收益(万元)", "原本考核量(万元)", "残余考核(万元)", "年化偏差考核减免(万元)",
        "F首年收益(万元)", "总造价(万元)", NPVC, "全投资IRR(%)", "全投资回收期(年)", "标注"]


# ══════════════════════════════════════════════════════════════════
# 计算
# ══════════════════════════════════════════════════════════════════
def make_ctx(data, e_mwh, p_mw):
    """按 config 构造一个 LP 上下文"""
    return KL.Ctx(data, e_mwh * 1000.0, p_mw * 1000.0,
                  threshold=C.THRESHOLD, curt_threshold=C.CURT_THRESHOLD, DOD=C.DOD, cm=C.cm_value(),
                  block_during_curt=C.BLOCK_DURING_CURT, block_by_curt=C.BLOCK_BY_CURT,
                  daily_one_cycle=C.DAILY_ONE_CYCLE,
                  allow_chg_nonc=C.ALLOW_CHG_NONC,
                  exempt_curt=C.EXEMPT_CURT, exempt_drop=C.exempt_drop(),
                  exempt_marked=C.EXEMPT_MARKED, exempt_zero_plan=C.EXEMPT_ZERO_PLAN,
                  cc_in_dev=C.CC_IN_DEV, plan_net_ratio=C.PLAN_NET_RATIO,
                  aux_only_when_no_gen=C.AUX_ONLY_WHEN_NO_GEN,
                  aux_force_storage=C.AUX_FORCE_STORAGE,
                  inject_max_ratio=None, inject_cap_kw=C.INJECT_CAP_KW)


def scan(data, yr, points, tag, keep=False):
    """points: [(P_MW, E_MWh), ...] -> 每点的年化 LP 结果
    keep=True: 每点另存 run_year 原始结果到 '_r'(含逐槽 series), 供 daily_log 直接复用最优点,
      不必再解一遍全年 —— 厂用电(MILP)时一点要几十秒~几分钟, 重解曾把整单拖过 20 分钟超时"""
    out = []
    for p_mw, e_mwh in points:
        t0 = time.time()
        r = KL.run_year(make_ctx(data, e_mwh, p_mw), mode=C.LP_MODE)
        out.append(dict(P=p_mw, E=e_mwh,
                        cyc=r["cycles"] * yr, dis=r["dis_kwh"] * yr,
                        chgc=r["chg_c_kwh"] * yr, pl=r["annual_arb_yuan"] * yr,
                        ks=r["kaohe_saving_yuan"] * yr,
                        bl=r["baseline_kaohe_yuan"] * yr,
                        rs=r["residual_kaohe_yuan"] * yr))
        if keep:
            out[-1]["_r"] = r
        print("    [%s] P=%6.2f E=%6.1f (%.1fh) 循环%6.1f 套利%7.1f万 减免%6.1f万 (%.0fs)"
              % (tag, p_mw, e_mwh, e_mwh / p_mw, out[-1]["cyc"],
                 out[-1]["pl"] / 1e4, out[-1]["ks"] / 1e4, time.time() - t0))
    return out


def row_of(b, fee_wan):
    """一条扫描结果 -> 定容表的一行"""
    p_mw, e_mwh = b["P"], b["E"]
    F = C.first_year_revenue(b["pl"], b["ks"])
    cw = C.COST_PER_MWH * e_mwh + fee_wan
    ind = _python_npv_one(F, b["cyc"], e_mwh, e_mwh / p_mw,
                          cw / (e_mwh * 100.0), C.FINANCE_MODE)
    npv = ind["NPV_quan"] or 0
    irr = (ind["IRR_quan"] or 0) * 100
    pb = ind["PB_quan"]
    return {"时长(h)": round(e_mwh / p_mw, 2), "P(MW)": round(p_mw, 2),
            "E(MWh)": round(e_mwh, 2), "年循环": round(b["cyc"], 1),
            "年放电(MWh)": round(b["dis"] / 1000, 0),
            "年充弃电(MWh)": round(b["chgc"] / 1000, 0),
            "年化电能量收益(万元)": round(b["pl"] / 1e4, 1),
            "原本考核量(万元)": round(b["bl"] / 1e4, 1),
            "残余考核(万元)": round(b["rs"] / 1e4, 1),
            "年化偏差考核减免(万元)": round(b["ks"] / 1e4, 1),
            "F首年收益(万元)": round(F / 1e4, 1),
            "总造价(万元)": round(cw, 0), NPVC: round(npv, 1),
            "全投资IRR(%)": round(irr, 2),
            "全投资回收期(年)": round(pb, 2) if pb else None, "标注": ""}


def mark_plateau(df, pct=None):
    """标注 NPV 峰值与平台期 (NPV ≥ pct × 峰值)"""
    pct = C.PLATEAU_PCT if pct is None else pct
    df = df.copy()
    mx = df[NPVC].max()
    th = pct * mx if mx >= 0 else mx * (2 - pct)
    df.loc[df[NPVC] >= th, "标注"] = "平台期"
    df.loc[df[NPVC].idxmax(), "标注"] = "★峰值"
    return df


def daily_log(data, p_mw, e_mwh, r=None):
    """最优点的日度调度明细 (逐槽算完再按日聚合)
    r: 该点 scan(keep=True) 已算好的 run_year 结果; 给了就不再重解 (p_mw/e_mwh 须与之同一点)"""
    ctx = make_ctx(data, e_mwh, p_mw)
    if r is None:
        r = KL.run_year(ctx, mode=C.LP_MODE)
    s = r["series"]
    dt = data["dt_hours"]
    idx = np.concatenate(data["windows"])

    off = s["s_act"] - s["s_dec"]                       # 储能偏离申报
    dev = data["werr"] + off                            # 上网偏差 (第九十八条合并计量)
    ex = np.clip(np.abs(dev) - ctx.allow, 0, None) * (~ctx.exempt)
    kh_res = ex * np.where(dev > 0, ctx.g_over, ctx.g_under) * dt * ctx.cm
    ex0 = np.clip(np.abs(data["werr"]) - ctx.allow, 0, None) * (~ctx.exempt)
    kh_base = ex0 * np.where(data["werr"] > 0, ctx.g_over, ctx.g_under) * dt * ctx.cm

    ts = pd.to_datetime(pd.Series(np.asarray(data["ts"])))
    d = pd.DataFrame({
        "日期": ts.dt.strftime("%Y-%m-%d").values,
        "风电发电量(MWh)": data["actual"] * dt / 1000,
        "弃电量(MWh)": data["curt"] * dt / 1000,
        "储能充电量(MWh)": (s["chg_c"] + s["chg_n"]) * dt / 1000,
        "储能放电量(MWh)": s["dis"] * dt / 1000,
        "放电收入(元)": s["dis"] * data["price_ess"] * dt,
        "原本考核(元)": kh_base, "残余考核(元)": kh_res,
        "偏差考核减免(元)": kh_base - kh_res,
        "_dev": np.abs(dev) * dt / 1000, "_off": np.abs(off) * dt / 1000,
        "_dis_aux": s["aux_dis"] * dt / 1000,
    }).iloc[idx]
    gp = d.groupby("日期", as_index=False).sum(numeric_only=True)
    # 模板口径: 放电量(含供厂用) ÷ (装机 × DOD × 放电效率)。按自然日汇总, 而一天一循环约束按
    #   09:00→次日 09:00 运行日 —— 一个自然日跨两个运行日, 这里最多可到 ~2, 不是越限
    _dod = (ctx.smax - ctx.smin) / ctx.cap
    gp["日等效循环"] = ((gp["储能放电量(MWh)"] + gp.pop("_dis_aux"))
                        / (e_mwh * _dod * ctx.eff_d)).round(3)
    gp["上网偏差电量(MWh)"] = gp.pop("_dev").round(2)
    gp["储能偏离申报电量(MWh)"] = gp.pop("_off").round(2)
    for c in gp.columns:
        if gp[c].dtype.kind == "f":
            gp[c] = gp[c].round(2)
    return gp[["日期", "风电发电量(MWh)", "弃电量(MWh)", "储能充电量(MWh)", "储能放电量(MWh)",
               "日等效循环", "放电收入(元)", "上网偏差电量(MWh)", "储能偏离申报电量(MWh)",
               "原本考核(元)", "残余考核(元)", "偏差考核减免(元)"]]


# ══════════════════════════════════════════════════════════════════
# 边界条件页
# ══════════════════════════════════════════════════════════════════
_MODE_TXT = {
    "joint": ("兼顾电能量套利和偏差考核(套利优先)",
              "日前按纯套利出储能申报并锁死; 日内在申报基础上兼顾降低偏差考核"),
    "zero": ("偏差考核减免优先",
             "储能不做日前申报; 日内按全天偏差分布同时优化套利与考核, 减免乘减免捕获率计入"),
    "pure": ("纯电能量套利(对照)", "储能按申报执行, 不产生考核减免"),
    "god": ("完全信息上界(仅作参考)", "申报与实际均用完全信息优化, 不可落地"),
}


def boundary(baseline_wan, data=None):
    fee_mw = C.FEE_TRIGGER_MW
    mode_txt, mode_note = _MODE_TXT.get(C.LP_MODE, (C.LP_MODE, ""))
    dt_min = int(round(float(data["dt_hours"]) * 60)) if data else 15
    n_days = int(round(float(data.get("days") or 0))) if data else 365
    pct = KR.allow_pct(C.STATION_CAP_KW)
    # 场站厂用电(关口表内): 填了「负荷(kW)」才出现这两行, 把口径写清楚
    _aux_rows = []
    if data is not None and data.get('aux_load') is not None:
        import numpy as _np
        _lk = float(_np.asarray(data['aux_load']).sum()) * float(data['dt_hours']) / 1e4
        _bp = float(_np.nanmean(_np.asarray(data['aux_buy_price'])))
        _aux_rows = [
            ("场站厂用电", "%.1f 万kWh/期间" % _lk, "",
             "关口表内自用; 负荷取「负荷(kW)」列, 买网电价取「%s」均值 %.4f 元/kWh"
             % (data.get('aux_buy_col', '购电价(元/kWh)'), _bp)),
            ("厂用电口径",
             ("仅不发电时段" if C.AUX_ONLY_WHEN_NO_GEN else "全时段")
             + ("; 不发电时段强制场内供应" if C.AUX_FORCE_STORAGE else ""), "",
             ("" if (C.AUX_ONLY_WHEN_NO_GEN or C.AUX_FORCE_STORAGE) else
              "两个选项都没开: 发电时段的厂用电也当可优化负荷(用弃电/实发直供) —— "
              "这部分降本多数项目本来就已经实现了, 看「自用降本_无储基线」; "
              "若场站有发电时厂用电本来就自供, 建议开「有发电时不计厂用电」")),
            ("厂用电计量口径", "储能/弃电供厂用不上网", "",
             "并网点计量 = 实发 − 实发直供厂用 − 买网电 + 储能上网放电 − 转移充电; "
             "动用实发去供厂用与买网电会改变计量, 计入偏差考核。同一块电池: 供厂用与上网放电"
             "共用功率与 SOC, 且充放互斥(0/1)。计入收益的是【储能增量】= 自用净降本 − 无储基线"),
        ]
    ex_items = []
    if C.EXEMPT_CURT:
        ex_items.append("限电时段")
    if C.exempt_drop():
        ex_items.append("资源骤降(欠发且偏差超过装机 8%)")
    if C.EXEMPT_MARKED and data is not None and data.get("exempt_marked_col"):
        ex_items.append("数据中的系统免考标记")
    if C.EXEMPT_ZERO_PLAN:
        ex_items.append("计划为 0 且实发为负(厂用电)")
    blk_txt, blk_note = "不禁放", "储能全时段可放电"
    if C.BLOCK_DURING_CURT or C.BLOCK_BY_CURT:
        blk_note = "按「储能售电价」-1 标记禁放" if C.BLOCK_DURING_CURT else ""
        blk_note += ("; " if blk_note else "") + ("弃电量>0 的时段也禁放" if C.BLOCK_BY_CURT
                                                  else "弃电量不作禁放依据")
        if data is not None:
            _m = np.zeros(len(data["actual"]), dtype=bool)
            if C.BLOCK_DURING_CURT:
                _m |= np.asarray(data["price_ess"], dtype=float) < 0
            if C.BLOCK_BY_CURT:
                _m |= np.asarray(data["curt"], dtype=float) > 1e-6
            blk_txt = "%d/%d (%.0f%%)" % (_m.sum(), len(_m), _m.mean() * 100)
        else:
            blk_txt = "见说明"
    R = [
        ("【工程边界】", "", "", ""),
        ("模型", "兼容偏差收益回收的风光储定容模型", "",
         "在电能量套利定容基础上, 纳入两个细则偏差考核的减免收益"),
        ("调度口径", mode_txt, "", mode_note),
        ("项目", C.STATION_NAME, "", C.STATION_SITE),
        ("数据期间", C.DATA_PERIOD, "", "%d 天, %d 分钟粒度" % (n_days, dt_min)),
        ("时间粒度", "%d 分钟" % dt_min, "", "两个细则计划曲线考核按 5 分钟周期计量"),
        ("循环约束", "每日放电 ≤ 1 等效循环" if C.DAILY_ONE_CYCLE else "不限日循环", "", ""),
        ("DOD / 充放效率", "%.2f / 0.92·0.92" % C.DOD, "", "往返效率 0.8464"),
        ("价差门槛", C.THRESHOLD, "元/kWh", "过滤薄价差循环 (转移充电付 电价 + 门槛)"),
        ("弃电价差下限", C.CURT_THRESHOLD, "元/kWh", "充弃电也要价差够大才充 (η_rt×放电价 ≥ 此值); 只影响决策, 不进收入"),
        ("充电通道", "仅充弃电" if not C.ALLOW_CHG_NONC else "弃电 + 转移充电", "",
         "储能不转移风电原本可上网的电" if not C.ALLOW_CHG_NONC else "负电价时段充电按原价计(充电即有收益)"),
        ("禁放时段", blk_txt, "", blk_note),
        ("合功率约束", "%s实发 + 储能放电 ≤ %.1f MW" % (C.STATION_TYPE, C.INJECT_CAP_KW / 1000.0), "",
         "细则第九十八条 配储合并计量; 按场站核准容量硬约束"),
        *_aux_rows,
        ("", "", "", ""),
        ("【考核规则 · 山东电力并网运行管理实施细则(2026-01-06 修订)】", "", "", ""),
        ("第二十九条 允许偏差", "±%d%% × |计划|, 最小 ±1MW" % round(pct * 100), "",
         "按场站装机分档: ≥1000MW 1% / 100~1000MW 2% / <100MW 3%"),
        ("第二十九条 γ电网需求", "节点价≤0(多发少发)=3 / 节点价>0.5元且少发=5 / 其余=1", "", "按最终偏差方向取值"),
        ("第二十九条 免考", "、".join(ex_items) if ex_items else "无", "", "其余时段全部计入"),
        ("计划曲线考核结算系数", C.PLAN_NET_RATIO, "",
         "月度净值 = 5 分钟毛值 × 此值; 1.0 = 按细则原文全额结算"),
        ("第三十二条 变化率考核", "数据输入不足, 暂不考虑", "", ""),
        ("第三十四条 预测偏差考核", "未纳入", "", "需场站超短期/日前功率预测曲线"),
        ("第九十四条 考核单价",
         ("%.1f×机制电价 + %.1f×结算参考价" % (C.MECH_RATIO, 1 - C.MECH_RATIO)) if C.CM is None else "直接指定",
         "元/kWh", "本次取 %.4f" % C.cm_value()),
        ("第九十八条 合并申报", "上网偏差 = 场站偏差 + (储能实际 − 储能申报)", "",
         "储能出力 = 放电 − 转移充电; 充弃电不改变并网点出力, 不计入" if not C.CC_IN_DEV
         else "储能出力 = 放电 − 充弃电 − 转移充电"),
        ("机制电价 / 比例", "%.4f / %.1f" % (C.MECH_PRICE, C.MECH_RATIO), "元/kWh", ""),
        ("原本考核量(无储能)", round(baseline_wan, 0), "万元/年",
         "已乘计划曲线考核结算系数" if float(C.PLAN_NET_RATIO) != 1.0 else ""),
        ("", "", "", ""),
        ("【收益结算】", "", "", ""),
        ("F 首年收益", "(电能量收益×捕获率 + 偏差考核减免×减免捕获率) × 分成比例", "元", ""),
        ("电能量捕获率", C.CAPTURE_RATE, "", "现货交易达成率"),
        ("减免捕获率", C.kaohe_capture(), "", "偏差考核减免计入收益的比例"),
        ("分成比例", C.SHARE_RATIO, "", "场站分成"),
        ("", "", "", ""),
        ("【造价】", "", "", ""),
        ("储能总造价", C.COST_PER_WH, "元/Wh", "= %.0f 万元/MWh" % C.COST_PER_MWH),
        ("合规成本", C.FEE_WAN, "万元",
         "《关于加快推动新能源场站配建储能市场化高质量发展的通知》; "
         "储能功率超过场站额定容量的 %.0f%%(%.3fMW) 时一次性计入总造价"
         % (C.FEE_TRIGGER_RATIO * 100, fee_mw)),
        ("造价口径说明", "按容量平铺计价, 不单列功率成本", "",
         "同一容量下短时长(高功率)方案造价相同而调度能力更强, 故经济性占优; "
         "若需比较时长优劣, 需另计功率侧成本"),
    ]
    return pd.DataFrame(R, columns=["项目", "取值", "单位", "说明"])


# ══════════════════════════════════════════════════════════════════
# Excel 输出
# ══════════════════════════════════════════════════════════════════
def write_excel(path, bnd, blocks, log):
    rows, meta = [], []
    for title, df in blocks:
        rows.append({c: (title if c == COLS[0] else "") for c in COLS}); meta.append("title")
        for _, r in df.iterrows():
            rows.append({c: r[c] for c in COLS}); meta.append(r["标注"] or "data")
        for _ in range(3):                                  # 块间留空行
            rows.append({c: "" for c in COLS}); meta.append("blank")
    sheet02 = pd.DataFrame(rows)[COLS]

    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        bnd.to_excel(w, sheet_name="01 边界条件", index=False)
        sheet02.to_excel(w, sheet_name="02 定容表", index=False)
        log.to_excel(w, sheet_name="03 最优点日度调度明细", index=False)

    wb = openpyxl.load_workbook(path)
    for sn in wb.sheetnames:                     # 防 Excel 把文本误判为公式而弹修复
        for row in wb[sn].iter_rows():
            for c in row:
                if isinstance(c.value, str) and c.value[:1] in ("=", "+", "-", "@"):
                    c.value = "'" + c.value

    ws = wb["02 定容表"]
    n = len(COLS)
    for j in range(1, n + 1):
        c = ws.cell(1, j)
        c.fill = FILL_HDR; c.font = BOLD
        c.alignment = Alignment(horizontal="center", wrap_text=True)
        ws.column_dimensions[get_column_letter(j)].width = max(10, min(18, len(str(c.value)) + 2))
    for i, m in enumerate(meta):
        r = i + 2
        if m == "title":
            for j in range(1, n + 1):
                ws.cell(r, j).fill = FILL_SEC
            ws.cell(r, 1).font = BOLD
        elif m not in ("data", "blank") and m:
            peak = "峰值" in str(m)
            for j in range(1, n + 1):
                ws.cell(r, j).fill = FILL_PEAK if peak else FILL_PLAT
                if peak:
                    ws.cell(r, j).font = BOLD
    ws.freeze_panes = "A2"

    for sn in ("01 边界条件", "03 最优点日度调度明细"):
        w2 = wb[sn]
        for j in range(1, w2.max_column + 1):
            c = w2.cell(1, j)
            c.fill = FILL_HDR; c.font = BOLD
            w2.column_dimensions[get_column_letter(j)].width = \
                max(12, min(32, len(str(c.value)) + 4))
        w2.freeze_panes = "A2"
    wb.save(path)


# ══════════════════════════════════════════════════════════════════
def main():
    ap = argparse.ArgumentParser(description="考核感知储能定容")
    ap.add_argument("--data", default=C.DEFAULT_DATA, help="标准数据 xlsx")
    ap.add_argument("--out", default=C.DEFAULT_OUT_SIZING, help="输出 xlsx")
    ap.add_argument("--cache", default=None,
                    help="扫描结果缓存前缀; 存在则复用(只重出表), 不存在则跑完写入")
    ap.add_argument("--skip-log", action="store_true", help="跳过最优点日度明细(省一次全年LP)")
    a = ap.parse_args()

    t0 = time.time()
    from solver import active_name
    slv = active_name()
    print("  求解器: %s%s" % (slv, "" if slv == C.LP_SOLVER
                              else "  ⚠️ 与 config.LP_SOLVER=%s 不符, 减免口径会变" % C.LP_SOLVER))
    data = DA.load(a.data, station_cap_kw=C.STATION_CAP_KW, verbose=True)
    yr = 365.0 / max(len(data["windows"]), 1)          # 不足整年时年化

    ca = a.cache + "_main.csv" if a.cache else None
    cb = a.cache + "_fixedP.csv" if a.cache else None
    if ca and os.path.exists(ca):
        print("[A/C] 复用缓存", ca)
        raw_a = pd.read_csv(ca).to_dict("records")
    else:
        print("[A/C] %.1f 小时系统 · 容量扫描" % C.DUR_MAIN)
        raw_a = scan(data, yr, [(e / C.DUR_MAIN, e) for e in C.CAPS_MAIN], "A/C")
        if ca:
            os.makedirs(os.path.dirname(os.path.abspath(ca)) or ".", exist_ok=True)
            pd.DataFrame(raw_a).to_csv(ca, index=False, encoding="utf-8-sig")
    if cb and os.path.exists(cb):
        print("[B] 复用缓存", cb)
        raw_b = pd.read_csv(cb).to_dict("records")
    else:
        print("[B] P=%.1fMW · 各时长扫描" % C.POWER_FIXED_MW)
        raw_b = scan(data, yr, [(C.POWER_FIXED_MW, C.POWER_FIXED_MW * h)
                                for h in C.HOURS_FIXED], "B")
        if cb:
            pd.DataFrame(raw_b).to_csv(cb, index=False, encoding="utf-8-sig")

    A = mark_plateau(pd.DataFrame([row_of(b, C.fee_for(b["P"])) for b in raw_a]))
    B = mark_plateau(pd.DataFrame([row_of(b, C.fee_for(b["P"])) for b in raw_b]))
    Cc = mark_plateau(pd.DataFrame([row_of(b, 0.0) for b in raw_a]))

    fee_txt = "储能功率超过场站额定 %.0f%%(%.3fMW)" % (C.FEE_TRIGGER_RATIO * 100, C.FEE_TRIGGER_MW)
    blocks = [
        ("A  %.0f 小时系统 · 合规成本按%s 计列" % (C.DUR_MAIN, fee_txt), A),
        ("B  储能功率 %.0fMW · 各时长 · 功率%s%.3fMW, %s合规成本"
         % (C.POWER_FIXED_MW,
            "均超 " if C.POWER_FIXED_MW > C.FEE_TRIGGER_MW else "未超 ",
            C.FEE_TRIGGER_MW,
            "计列" if C.POWER_FIXED_MW > C.FEE_TRIGGER_MW else "不计"), B),
        ("C  %.0f 小时系统 · 不计合规成本(对照 A, 隔离合规成本影响)" % C.DUR_MAIN, Cc),
    ]

    best = A.loc[A[NPVC].idxmax()]
    print("\n[最优点] %.2f MWh / %.2f MW (%.1fh) | 总造价 %.0f万 | NPV %.1f万 | IRR %.2f%%"
          % (best["E(MWh)"], best["P(MW)"], best["时长(h)"],
             best["总造价(万元)"], best[NPVC], best["全投资IRR(%)"]))

    if a.skip_log:
        log = pd.DataFrame({"说明": ["已用 --skip-log 跳过"]})
    else:
        log = daily_log(data, float(best["P(MW)"]), float(best["E(MWh)"]))

    write_excel(a.out, boundary(A["原本考核量(万元)"].iloc[0], data), blocks, log)
    print("\n已写出: %s  (%.0f s)\n" % (a.out, time.time() - t0))
    for t, d in blocks:
        b = d.loc[d[NPVC].idxmax()]
        print("  %s\n     → 峰值 %.2fMWh/%.2fMW (%.1fh) NPV %.1f万 IRR %.2f%% 回收期%.2f年"
              % (t, b["E(MWh)"], b["P(MW)"], b["时长(h)"], b[NPVC],
                 b["全投资IRR(%)"], b["全投资回收期(年)"]))
    print("\n" + A.to_string(index=False))


if __name__ == "__main__":
    main()
