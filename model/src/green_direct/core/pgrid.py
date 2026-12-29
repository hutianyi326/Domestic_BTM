# -*- coding: utf-8 -*-
"""合同价格三组分加权公式 (固定 / 中长期 / 现货)

与 pipeline/green_direct/pgrid.py 完全对齐，额外定义本项目的四种合同锚点。

公式:
    P_sell[h, m] = (1−λ) × P_FIX + λ × [(1−ω) × LT[h, m] + ω × Spot[h, m]]

三组分权重（相加 = 1）:
    固定一口价:  1−λ
    中长期 LT:   λ(1−ω)
    现货 Spot:   λω

本项目四种合同 → (λ, ω) 锚点:
    ①固定一口价 → (λ=0.00, ω=any)   纯固定锚点
    ②中长期传导 → (λ=1.00, ω=0.00)  纯中长期锚点
    ③现货传导   → (λ=1.00, ω=1.00)  纯现货锚点
    ④综合传导   → (λ=1.00, ω=0.08)  政策标准（92%LT+8%Spot）

端点验证:
    λ=0        → P_sell = P_FIX（恒定）
    λ=1, ω=0   → P_sell = LT
    λ=1, ω=1   → P_sell = Spot
    λ=1, ω=0.08→ P_sell = 0.92×LT + 0.08×Spot
"""
import numpy as np

# ── 四种合同 (λ, ω) 锚点 ──────────────────────────────────────────────────
ANCHOR_POINTS = {
    '①固定一口价': (0.00, 0.00),   # λ=0 → 纯固定，ω 无效
    '②中长期传导': (1.00, 0.00),   # λ=1, ω=0 → 纯中长期
    '③现货传导':   (1.00, 1.00),   # λ=1, ω=1 → 纯现货
    '④综合传导':   (1.00, 0.08),   # λ=1, ω=0.08 → 政策标准
}

# ── 核心公式（与 pipeline 完全一致）──────────────────────────────────────

def build_transmit(lt_8760, spot_8760, omega):
    """传导价 = (1−ω) × LT + ω × Spot, shape=(8760,)"""
    return (1 - omega) * lt_8760 + omega * spot_8760


def build_pgrid(lam, omega, p_fix_const, lt_8760, spot_8760):
    """构造 8760h 合同价格向量 P_sell.

    Parameters
    ----------
    lam        : float  联动比例 ∈ [0, 1]
    omega      : float  现货占比 ∈ [0, 1]
    p_fix_const: float  固定一口价常数（元/kWh）
    lt_8760    : (8760,) 中长期价格向量
    spot_8760  : (8760,) 现货价格向量

    Returns
    -------
    (8760,) P_sell 向量（元/kWh）
    """
    transmit = build_transmit(lt_8760, spot_8760, omega)
    return (1 - lam) * p_fix_const + lam * transmit


def auto_p_fix(lt_8760, spot_8760):
    """计算"纯固定"一口价 = (LT 年均 + Spot 年均) / 2（等权重）."""
    return (float(lt_8760.mean()) + float(spot_8760.mean())) / 2.0


def apply_refusal_cap(p_sell_8760, p_avoided_8760, margin=0.001):
    """用户拒绝上限: P_sell ≤ P_avoided − margin.

    若 P_sell[t] > P_avoided[t]，企业拒绝购买绿电，
    卖方退让至 P_avoided[t] − margin，保证企业每度至少省 margin 元。

    与 pipeline 的 user_refusal_grid_prices LP 参数等价（均保证用户不吃亏），
    本项目采用预处理方式（np.minimum），计算量更小。
    """
    return np.minimum(p_sell_8760, p_avoided_8760 - margin)


def build_all_contracts(lt_8760, spot_8760, p_avoided_8760,
                        anchor_points=None, refusal_margin=0.001):
    """一次性生成四种合同价格（已施加用户拒绝上限）.

    Parameters
    ----------
    lt_8760, spot_8760, p_avoided_8760 : (8760,) arrays
    anchor_points : dict | None  默认 ANCHOR_POINTS
    refusal_margin : float       用户拒绝保护边距（默认 0.001 元/kWh）

    Returns
    -------
    dict
        {合同名: (8760,) 有效 P_sell 数组}  # 已施加用户拒绝上限
    raw_contracts : dict
        {合同名: (8760,) 原始 P_sell 数组}  # 未施加上限，供统计对比
    """
    anchors = anchor_points or ANCHOR_POINTS
    p_fix   = auto_p_fix(lt_8760, spot_8760)
    _cap    = p_avoided_8760 - refusal_margin

    raw_contracts = {}
    for name, (lam, omega) in anchors.items():
        raw_contracts[name] = build_pgrid(lam, omega, p_fix, lt_8760, spot_8760)

    effective_contracts = {k: np.minimum(v, _cap) for k, v in raw_contracts.items()}

    print(f'\n合同电价（逐时定价公式，用户拒绝上限后）:')
    for name, (lam, omega) in anchors.items():
        raw = raw_contracts[name]
        eff = effective_contracts[name]
        clipped = int((raw > _cap).sum())
        print(f'  {name} (λ={lam:.2f},ω={omega:.2f}): '
              f'原始均={raw.mean():.4f}  有效均={eff.mean():.4f}  裁剪={clipped}h')
    print(f'  参考替代电价: {p_avoided_8760.mean():.4f} 元/kWh')

    return effective_contracts, raw_contracts


# ── 扫描工具（保留 pipeline 接口，供扩展分析用）──────────────────────────
DEFAULT_LAMBDA_VALUES = [0.00, 0.25, 0.50, 0.75, 1.00]
DEFAULT_OMEGA_VALUES  = [0.00, 0.08, 0.20]


def gen_regions(lambdas=None, omegas=None):
    """生成 (λ, ω) 扫描点列表（与 pipeline/pgrid.py::gen_regions 完全相同）."""
    lambdas = lambdas if lambdas is not None else DEFAULT_LAMBDA_VALUES
    omegas  = omegas  if omegas  is not None else DEFAULT_OMEGA_VALUES
    return [(lam, omega) for omega in omegas for lam in lambdas]


def region_label(region):
    """(λ, ω) → 'λ=0.50, ω=0.08'"""
    lam, omega = region
    return f'λ={lam:.2f}, ω={omega:.2f}'
