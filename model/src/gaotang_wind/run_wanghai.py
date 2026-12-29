# 高唐副本 (2026-11-06): 输入/输出目录走环境变量 GT_INPUT/GT_OUT; 额定 100MW; 机制参考价 GT_REF
# -*- coding: utf-8 -*-
"""新版考核模型 (压降规则 + 储能 MPC, raw/补充_20261023/新版考核模型) 跑望海 → work/compress_mpc_wanghai/out/ (2026-10-23)

用户 10-23: 用完整数据跑偏差考核减免, 假设 2025 年也有 (2026 修订版细则), 得出有代表性的全年配储价值;
            主要比 联合优化 (模型的 mpc 策略) 和 傻瓜策略 (跟曲线)。
模型代码: model/ 是原包 src/kaohe 的副本, 只加了开关 (默认 = 原包口径): BAND_PCT、NEG_LE、跟曲线策略 track / track_thr。
望海口径 (本脚本设置):
  允许偏差 2% (900MW 属 100~1000MW 档; 原包 3% 是临清光伏的档) ; γ 负价档 电价 ≤ 0 → 3 (望海逐槽反推)
  考核单价 kh_price = 0.30 × C_m = 0.30 × 323.6 = 97.08 元/MWh —— 模型按 5/15 分钟毛考核电量计费, 月度净值 = 毛值 × 0.30
  额定 900MW; 储能 80MW / 160MWh (现行定容峰值); 效率、DOD、价差门槛 (转移充电 0.10、弃电 0.10)、收益折算均用模型默认
  机制补差 mech = 0.8 × (0.3949 − 2026 年 1~9 月结算参考价均值) 元/MWh (储能放电同样拿, 模型口径)
  压降规则: 默认不压降 (试运行只在 2026-10-10~12-10, 不代表全年); 场景 '不压降' = θ 取 9.9 永不触发
策略: none 无储能 / track 跟曲线 (欠发补到零、超发吸收、有弃电就充) / track_thr 跟曲线 + 同门槛 / decl 按日前申报 / mpc 联合优化
按自然年切块 (2025 / 2026-01~09; 每块 SOC 从中点起步, 视野截到块末; 期末电量差在汇总里按块均价折回套利), 块 × 策略并行, 各存逐段记录。
敏感性 --nonlimit-exempt: 2026-10-01 起「非限电时段系数取0」, 非限电段 (AGC 指令 ≥ 可用 − 30MW) 全部免考。
用法: python run_wanghai.py --test            # 2 天测速
      python run_wanghai.py --workers 8        # 全量
"""
import argparse
import os
import sys
import time
from multiprocessing import Pool
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "model"))
import mpc_compress as M  # noqa: E402
sys.path.insert(0, str(HERE))
import fc_kaohe as FK  # noqa: E402
import plan_compress as PC  # noqa: E402

M.BAND_PCT = 0.02
M.NEG_LE = True
M.PV_OVER = True
PC.SCENARIOS["不压降"] = dict(theta=9.9, alpha=4, beta=1.5, gamma=2)
OUT = HERE / os.environ.get("GT_OUT", "out")
REF_2026 = {"2026-01": 0.205529, "2026-02": 0.171324, "2026-03": 0.329116, "2026-04": 0.330743, "2026-05": 0.328589,
            "2026-06": 0.356807, "2026-07": 0.363676, "2026-08": 0.358276, "2026-09": 0.367143}  # 账单结算参考价 元/kWh (机制电价 0.3949、比例 0.8 账单核过)
CM = 0.3236
GT_REF = 0.287018   # 高唐: 机制结算参考价 (同仁 v11 口径, 待账单核), 机制电价 0.3949、比例 0.8


def params(**kw):
    ref = float(np.mean(list(REF_2026.values())))
    base = dict(P=20.0, E=40.0, cap=100.0, kh_price=0.30 * CM * 1000, mech=0.8 * (394.9 - GT_REF * 1000), scenario="不压降")
    base.update(kw)
    return M.default_params(**base)


def energy_by_month():
    """高唐: 月度上网电量 MWh = 输入实发合计 (实发已与账单核过 ±0.3%)"""
    d = pd.read_parquet(HERE / os.environ.get("GT_INPUT", "input_15min.parquet"))
    return d.assign(e=d["act"].clip(lower=0) * 0.25).groupby("month")["e"].sum()


def fc_frame(df):
    """预测偏差考核要素 (逐段): P_M 基准 (非受限 = 实发, 受限 = 可用功率)、两条预测、受限标记、月度边际权重 元/MWh.
    权重按无储能状态定: 当月合计顶到 10% → 两项都 0; 否则分项未顶到 8% 的取 C_m, 顶到的取 0 (储能改变不了封顶后的值)"""
    curt = df["curtailed"].to_numpy(bool)
    pm = np.where(curt, df["avail_mw"], df["act"])
    us, _, _, _ = FK.slot_penalty(pm, df["us_fc_mw"].to_numpy(), curt, "us")
    da, _, _, _ = FK.slot_penalty(pm, df["st_fc_mw"].to_numpy(), curt, "da")
    m = pd.DataFrame({"month": df["month"], "us": us, "da": da}).groupby("month").sum()
    m["E"] = energy_by_month()
    tot = FK.monthly_cap(m["us"], m["da"], m["E"])
    open_ = tot < m["E"] * FK.CAP_TOTAL - 1e-6
    w = pd.DataFrame({f"w_{k}": np.where(open_ & (m[k] < m["E"] * FK.CAP_ITEM), CM * 1000, 0.0) for k in ("us", "da")}, index=m.index)
    if os.environ.get("GT_FC_OPEN") == "1":
        # 高唐: 全省台账 2026-01~07 预测偏差考核都没顶到 10% (模型原始量偏高 2~52%, 会误判顶格) → 两项都按 C_m 边际进目标
        w[:] = CM * 1000
    f = pd.DataFrame({"us": df["us_fc_mw"].to_numpy(), "da": df["st_fc_mw"].to_numpy(), "curt": curt})
    f = f.join(w.reindex(df["month"].to_numpy()).reset_index(drop=True))
    return f, w


def chunk(df, rows, nonlimit_exempt=False, fc=False):
    s = df.iloc[rows]
    n = len(s)
    ex = s["exempt"].to_numpy(bool)
    if nonlimit_exempt:
        ex = ex | ~s["curtailed"].to_numpy(bool)
    d = dict(t=s["t"].values, pv_plan=s["plan"].to_numpy(float), pv_act=s["act"].to_numpy(float),
             avail=s["avail_model"].to_numpy(float), price=s["price"].to_numpy(float),
             exempt=ex, stor_hist=np.zeros(n))
    if fc:
        f = fc_frame(df)[0].iloc[rows]
        d["fc"] = {k: f[k].to_numpy(bool if k == "curt" else float) for k in ("us", "da", "curt", "w_us", "w_da")}
    return d


def run_block(args):
    label, rows, strategies, extra = args
    extra = dict(extra)
    tag = extra.pop("tag", "base")
    nle = extra.pop("nonlimit_exempt", False)
    fc = extra.pop("fc", False)
    df = pd.read_parquet(HERE / os.environ.get("GT_INPUT", "input_15min.parquet"))
    data = chunk(df, rows, nle, fc)
    prm = params(**extra)
    t0 = time.time()
    need = any(s in ("decl", "rule", "mpc") for s in strategies)
    dec = (M.declare_kh(data, prm) if prm.get("decl_kh") else M.declare(data, prm)) if need else None
    out = {}
    for s in strategies:
        t1 = time.time()
        rec = M.backtest(data, s, prm, dec)
        out[s] = rec
        print(f"    [{label}] {s}: {time.time() - t1:.0f}s, MPC 失败 {rec.get('fails', 0)}", flush=True)
    OUT.mkdir(exist_ok=True)
    name = f"rec_{tag}_{label}" + ("" if len(strategies) > 1 else f"_{strategies[0]}")
    np.savez_compressed(OUT / f"{name}.npz", exempt=data["exempt"], soc0=(prm['smin'] + prm['smax']) / 2, t=data["t"], **{f"{s}__{k}": v for s, r in out.items() for k, v in r.items()
                                                                       if isinstance(v, np.ndarray)},
                        fails=np.array([out[s].get("fails", 0) for s in strategies]), strategies=np.array(strategies))
    return f"{tag} {label} {','.join(strategies)}", time.time() - t0


def blocks(df):
    m = df["month"].str[:4].to_numpy()
    out = []
    for mon in pd.unique(m):
        rows = np.where(m == mon)[0]
        assert len(rows) % 96 == 0
        out.append((mon, rows))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--strategies", default="none,track,track_thr,decl,mpc")
    ap.add_argument("--tag", default="base")
    ap.add_argument("--blocks", default="")
    ap.add_argument("--nonlimit-exempt", action="store_true")
    ap.add_argument("--fc", action="store_true", help="预测偏差考核进 MPC 目标")
    a = ap.parse_args()
    df = pd.read_parquet(HERE / os.environ.get("GT_INPUT", "input_15min.parquet"))
    strategies = a.strategies.split(",")
    prm = params()
    print(f"参数: P {prm['P']}MW E {prm['E']}MWh 额定 {prm['cap']}MW 考核单价 {prm['kh_price']:.2f} 元/MWh 机制补差 {prm['mech']:.2f} 元/MWh "
          f"门槛 {prm['threshold']}/{prm['curt_threshold']} 允许偏差 {M.BAND_PCT:.0%} 场景 {prm['scenario']} θ={prm['theta']}")
    if a.test:
        rows = np.arange(96 * 31, 96 * 33)                      # 2025-02-01 ~ 02-02
        label, sec = run_block(("test", rows, strategies, {"tag": "test", "nonlimit_exempt": a.nonlimit_exempt, "fc": a.fc}))
        print(f"测速 2 天: {sec:.0f}s")
        return
    bl = blocks(df)
    if a.blocks:
        want = set(a.blocks.split(","))
        bl = [b for b in bl if b[0] in want]
    jobs = [(blk, rows, [s], {"tag": a.tag, "nonlimit_exempt": a.nonlimit_exempt, "fc": a.fc}) for s in strategies[::-1] for blk, rows in bl]
    t0 = time.time()
    with Pool(min(a.workers, len(jobs))) as pool:
        for label, sec in pool.imap_unordered(run_block, jobs):
            print(f"  完成 {label}: {sec / 60:.1f} 分钟 (累计 {(time.time() - t0) / 60:.1f} 分钟)", flush=True)


if __name__ == "__main__":
    main()
