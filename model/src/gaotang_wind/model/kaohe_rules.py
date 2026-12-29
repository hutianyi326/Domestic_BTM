# -*- coding: utf-8 -*-
"""两个细则 · 发电计划曲线考核规则引擎 (山东《电力并网运行管理实施细则》2026-01-06 修订稿)

条款对应
  第二十九条  发电计划曲线考核: 允许偏差 / γ电网需求系数 / 免考
  第三十二条  有功变化率考核 (本模块不建模, 需 1min 数据)
  第九十四条(二) 考核费用 = 考核电量 × C_m
                C_m = 机制电量比例相同的同类场站考核月份结算价格(含机制电费)加权平均
                近似: C_m = 机制比例 × 机制电价 + (1-机制比例) × 结算参考价
  第九十八条  配建储能视为场站一部分, 场站发电功率 = 集电线功率 + 配建储能功率
              → 合并申报口径: 上网偏差 = 风光偏差 + (储能实际 - 储能申报)

2026-09-15 按 900MW 风电场 5min 考核明细逐槽反推的结果修正 (26096 槽与省级月度结果表 100% 吻合):
  · γ 负价档不分方向: 节点价 ≤ 0 时多发、少发都取 3 (原实现只给 负价·多发)
  · 零计划槽: 计划 = 0 且实发 < 0 (厂用电) 系统记 0 考核
  · 系统免考标记(数据提供时)直接免考
  · 月度净值 = 5min 毛值 × 计划曲线考核结算系数 (2026 年全省统一 0.30), 由 kaohe_lp.Ctx 乘进考核单价

单位约定: 功率 kW, 电量 kWh, 电价 元/kWh, 费用 元
"""
import numpy as np


# ══════════════════════════════════════════════════════════════════
# 允许偏差带 (第二十九条(二))
# ══════════════════════════════════════════════════════════════════
def allow_band(plan_kw, station_cap_kw, min_band_kw=1000.0):
    """允许偏差 = pct × |计划|, 且不低于 min_band_kw
    pct 按场站容量分档: ≥1000MW→1%, 100~1000MW→2%, <100MW→3%
    """
    cap_mw = station_cap_kw / 1000.0
    pct = 0.01 if cap_mw >= 1000 else (0.02 if cap_mw >= 100 else 0.03)
    return np.maximum(pct * np.abs(np.asarray(plan_kw, dtype=float)), min_band_kw)


def allow_pct(station_cap_kw):
    """允许偏差百分比 (供边界条件页展示)"""
    cap_mw = station_cap_kw / 1000.0
    return 0.01 if cap_mw >= 1000 else (0.02 if cap_mw >= 100 else 0.03)


# ══════════════════════════════════════════════════════════════════
# γ 电网需求系数 (第二十九条(三))
# ══════════════════════════════════════════════════════════════════
def gamma_coef(node_price, over, neg_thr=0.0, hi_thr=0.5,
               g_neg=3.0, g_hi_under=5.0, g_base=1.0, g_neg_over=None):
    """γ: 节点价 ≤ neg_thr (零价/负价) → 3, 多发少发都算; 节点价 > hi_thr 且少发 → 5; 其余 = 1
    node_price: 节点电价 元/kWh
    over:       bool 数组, True=实际多发(向上偏差)
    g_neg_over: 旧参数名, 兼容保留 (等同 g_neg)
    2026-09-15 前负价档只给 (p<0 且多发), 与逐槽反推不符 (细则原文负价档亦未分方向)。
    """
    if g_neg_over is not None:
        g_neg = g_neg_over
    p = np.asarray(node_price, dtype=float)
    over = np.asarray(over, dtype=bool)
    g = np.full(p.shape, g_base, dtype=float)
    g[p <= neg_thr] = g_neg
    g[(p > hi_thr) & (~over)] = g_hi_under
    return g


def gamma_split(node_price, **kw):
    """返回 (向上偏差用的γ, 向下偏差用的γ) —— 供 LP 线性化时分方向取系数"""
    n = len(np.asarray(node_price))
    g_over = gamma_coef(node_price, np.ones(n, dtype=bool), **kw)
    g_under = gamma_coef(node_price, np.zeros(n, dtype=bool), **kw)
    return g_over, g_under


# ══════════════════════════════════════════════════════════════════
# 免考 (第二十九条(七) 中可数据化的部分)
# ══════════════════════════════════════════════════════════════════
def exempt_mask(werr_kw, curtail_kw=None, station_cap_kw=None,
                drop_ratio=0.08, use_curtail=True, use_drop=True,
                marked=None, plan_kw=None, actual_kw=None):
    """免考掩码 (True = 该槽免考).
      ① 限电时段免考   —— (七)3 "局部限电…按调度指令调整出力时"; 用真实弃电量识别
      ② 资源骤降免考   —— 风速下降/辐照下降, 场站申请+调度裁量.
                          代理: 欠发 且 |偏差| > drop_ratio × 装机
                          (峨山 49.9MW 标定值 4MW ≈ 8% 装机, 月度对日报 0.93~0.97)
                          计划曲线考核按 0.30 结算时应关闭: 0.30 已是统一免考 70%, 再叠代理等于重复免考
      ③ 系统免考标记   —— marked: 数据里调度系统标记免考的槽 (bool 数组), 原样免考
      ④ 零计划槽       —— 计划 = 0 且实发 < 0 (厂用电), 系统记 0 考核; 传 plan_kw 与 actual_kw 即启用
    """
    werr = np.asarray(werr_kw, dtype=float)
    m = np.zeros(werr.shape, dtype=bool)
    if use_curtail and curtail_kw is not None:
        m |= np.asarray(curtail_kw, dtype=float) > 1e-6
    if use_drop and station_cap_kw:
        m |= (werr < 0) & (np.abs(werr) > drop_ratio * station_cap_kw)
    if marked is not None:
        m |= np.asarray(marked, dtype=bool)
    if plan_kw is not None and actual_kw is not None:
        m |= (np.abs(np.asarray(plan_kw, dtype=float)) < 1e-6) & (np.asarray(actual_kw, dtype=float) < 0)
    return m


# ══════════════════════════════════════════════════════════════════
# 考核单价 C_m (第九十四条(二))
# ══════════════════════════════════════════════════════════════════
def price_cm(mech_price=0.3949, ref_price=0.2870, mech_ratio=0.8, direct=None):
    """考核单价 元/kWh.
    direct 给定则直接用; 否则 C_m = 机制比例×机制电价 + (1-机制比例)×结算参考价
    峨山校验: 2026-04 账单反推 0.390 vs 本式 0.382 (差 2%)
    """
    if direct is not None:
        return float(direct)
    return mech_ratio * mech_price + (1.0 - mech_ratio) * ref_price


# ══════════════════════════════════════════════════════════════════
# 考核费用结算
# ══════════════════════════════════════════════════════════════════
def kaohe_fee(werr_kw, offset_kw, allow_kw, node_price, cm,
              exempt=None, dt_hours=0.25, use_gamma=True, **gkw):
    """考核费用 (元).
      上网偏差 dev = 风光偏差 werr + 储能偏离申报量 offset
      考核电量 = γ × (|dev| − 允许带)⁺ × dt        [kWh]
      费用     = 考核电量 × C_m
    offset_kw = 储能实际 − 储能申报 (kW). 全 0 即"按申报执行"→ 考核 = 基线
    cm 为有效单价 (调用方已乘计划曲线考核结算系数)
    """
    werr = np.asarray(werr_kw, dtype=float)
    dev = werr + np.asarray(offset_kw, dtype=float)
    ex = np.clip(np.abs(dev) - np.asarray(allow_kw, dtype=float), 0.0, None)
    if use_gamma:
        g = gamma_coef(node_price, dev > 0, **gkw)
    else:
        g = np.ones_like(ex)
    if exempt is not None:
        ex = ex * (~np.asarray(exempt, dtype=bool))
    return float((ex * g * dt_hours * cm).sum())


def baseline_fee(werr_kw, allow_kw, node_price, cm, exempt=None,
                 dt_hours=0.25, use_gamma=True, **gkw):
    """无储能(或储能按申报执行)时的基线考核费用 (元)"""
    return kaohe_fee(werr_kw, np.zeros_like(np.asarray(werr_kw, dtype=float)),
                     allow_kw, node_price, cm, exempt, dt_hours, use_gamma, **gkw)
