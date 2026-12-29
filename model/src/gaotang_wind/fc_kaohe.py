# -*- coding: utf-8 -*-
"""预测偏差考核 (两个细则 2026 修订版 第三十四条(一)) —— 15 分钟逐段 + 月度封顶 (2026-10-23)

公式照搬 prior_model_wanghai/forecast_check.py (docs/10, 2026-04~06 复现: 4、6 月 0.0%, 5 月 +2.4%) 与 docs/04 规则卡:
  逐段考核电量 = α × (|P_M − P_P| − ΔP)⁺ × 0.25h
  P_M  非受限 = 场站实际功率 (有储能时 + 储能净出力 放电 − 转移充电; 充弃电在表后, 不改并网点);
       受限   = 场站可用功率 (不含储能, 储能改变不了)
  P_P  上报预测 (超短期 / 日前); 储能有日前申报时申报计入预测 (照申报执行不算预测偏差, 同 kaohe_lp_ext 09-15 口径)
  ΔP   max(带宽 × |P_M|, 1MW); 超短期 25% (受限 28%), 日前 30% (受限 33%)
  α    |P_M−P_P|/P_M < 50% → 0.1; < 100% → 0.3; 其余 (含 P_M ≤ 0) → 0.7
  月度: 超短期、日前各封顶当月上网电量 8%, 合计封顶 10% (日内预测没有收资, 不算; 细则日内单项 5%)
  费用 = 考核电量 × C_m (0.3236 元/kWh), 不乘 0.30 (月报预测偏差考核 = 本公式直接值)
另: 发电计划曲线考核月度净值封顶当月上网电量 10% (docs/04, 全省横截面实测; 2026-02 停运月 342 = 10% × 3,417 正好顶到)。
"""
import numpy as np

DT = 0.25
BANDS = {"us": (0.25, 0.28), "da": (0.30, 0.33)}
CAP_ITEM, CAP_TOTAL, CAP_PLAN = 0.08, 0.10, 0.10
MIN_BAND_MW = 1.0
RATIO_LOW, RATIO_MID = .5, 1.0
ALPHA_LOW, ALPHA_MID, ALPHA_HIGH = .1, .3, .7


def band_and_alpha(pm, pp, curt, item):
    bf, bc = BANDS[item]
    dev = pm - pp
    band = np.maximum(np.where(curt, bc, bf) * np.abs(pm), MIN_BAND_MW)
    ratio = np.where(pm > 0, np.abs(dev) / np.where(pm > 0, pm, 1.0), np.inf)
    a = np.where(ratio < RATIO_LOW, ALPHA_LOW, np.where(ratio < RATIO_MID, ALPHA_MID, ALPHA_HIGH))
    return band, a


def slot_penalty(pm, pp, curt, item):
    """逐段考核电量 MWh 与方向 (+1 = 实际高于预测, −1 = 低于)"""
    dev = pm - pp
    band, a = band_and_alpha(pm, pp, curt, item)
    exc = np.clip(np.abs(dev) - band, 0.0, None)
    return exc * a * DT, np.sign(dev), a, band


def monthly_cap(us, da, energy):
    """分项 8% + 合计 10% 封顶后的月度考核电量"""
    return np.minimum(np.minimum(us, energy * CAP_ITEM) + np.minimum(da, energy * CAP_ITEM), energy * CAP_TOTAL)


def attribute(raw0, raw1, energy):
    """封顶后的月度减免按方向拆分.
    raw0 / raw1: dict item -> dict(o=超发(实际高于预测)考核, u=欠发考核), 无储能 / 有储能, 均为未封顶 MWh
    返回 (封顶后 无储能, 封顶后 有储能, 减免, 超发减免, 欠发减免):
    只有在两种状态下都没顶到分项上限的分项才有边际; 各方向的未封顶减免按比例缩放到封顶后的实际减免"""
    t0 = {k: v["o"] + v["u"] for k, v in raw0.items()}
    t1 = {k: v["o"] + v["u"] for k, v in raw1.items()}
    f0 = float(monthly_cap(t0["us"], t0["da"], energy))
    f1 = float(monthly_cap(t1["us"], t1["da"], energy))
    red = f0 - f1
    do = du = 0.0
    for k in ("us", "da"):
        if t0[k] < energy * CAP_ITEM or t1[k] < energy * CAP_ITEM:
            do += raw0[k]["o"] - raw1[k]["o"]
            du += raw0[k]["u"] - raw1[k]["u"]
    s = do + du
    if abs(red) < 1e-9 or abs(s) < 1e-9:
        return f0, f1, red, 0.0, 0.0
    return f0, f1, red, red * do / s, red * du / s
