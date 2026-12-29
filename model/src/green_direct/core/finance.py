# -*- coding: utf-8 -*-
"""绿电直连定容优化 · 财务计算模块

提供三类计算：
  1. CRF / IRR / 回收期  —— 通用财务工具
  2. LCOE（平准化度电成本）
  3. 用户侧电价构成分解（参照 1192号文 格式）

所有函数均为纯函数，无副作用，可单独调用。
"""

__all__ = [
    'crf', 'compute_irr', 'static_payback',
    'compute_lcoe',
    'compute_user_price_breakdown',
    'compute_factory_cap_charge_per_kwh',
]


# ══════════════════════════════════════════════════════════════════════════════
# 1. 通用财务工具
# ══════════════════════════════════════════════════════════════════════════════

def crf(n: int, r: float) -> float:
    """
    Capital Recovery Factor（年化资本回收系数）

    CRF(n, r) = r·(1+r)^n / ((1+r)^n − 1)

    Args:
        n: 寿命年数
        r: 折现率（小数，如 0.06）

    Returns:
        float: CRF 系数（每元投资对应的年化偿还额）
    """
    return r * (1 + r) ** n / ((1 + r) ** n - 1)


def compute_irr(cash_flows: list, guess: float = 0.08,
                max_iter: int = 400, tol: float = 1e-7) -> float | None:
    """
    牛顿法求解内部收益率（IRR）

    Args:
        cash_flows: 现金流序列，cash_flows[0] 为初始投资（负数），
                    cash_flows[1:] 为各年净收益（正数）
        guess:      初始猜测值
        max_iter:   最大迭代次数
        tol:        收敛精度

    Returns:
        float | None: IRR（小数），无法收敛时返回 None
    """
    r = guess
    for _ in range(max_iter):
        npv  = sum(cf / (1 + r) ** t for t, cf in enumerate(cash_flows))
        dnpv = sum(-t * cf / (1 + r) ** (t + 1) for t, cf in enumerate(cash_flows))
        if abs(dnpv) < 1e-12:
            break
        r_new = r - npv / dnpv
        if abs(r_new - r) < tol:
            return r_new
        r = max(r_new, -0.99)   # 防止负值发散
    return r if abs(r) < 2 else None


def static_payback(invest: float, annual_cf: float) -> float | None:
    """
    静态投资回收期（年）= 总投资 / 年净现金流

    Args:
        invest:    总投资（万元）
        annual_cf: 年净现金流（万元）

    Returns:
        float | None: 回收期（年），现金流 ≤ 0 时返回 None
    """
    if not invest or not annual_cf or annual_cf <= 0:
        return None
    return invest / annual_cf


# ══════════════════════════════════════════════════════════════════════════════
# 2. LCOE（平准化度电成本）
# ══════════════════════════════════════════════════════════════════════════════

def compute_lcoe(
    pv_mwp:       float,
    batt_mwh:     float,
    pv_gen_yi:    float,          # 年总发电量（亿 kWh，含弃光）
    pv_cost_kw:   float = 2800,
    batt_cost_kwh:float = 700,
    om_rate:      float = 0.02,
    discount_rate:float = 0.06,
    pv_life:      int   = 20,
    batt_life:    int   = 12,
    other_capex_wan: float = 0.0,
) -> float:
    """
    平准化度电成本（Levelized Cost of Energy）

    LCOE = (年化 CAPEX + O&M) / 年发电量  [元/kWh]

    Args:
        pv_mwp:       光伏装机（MWp）
        batt_mwh:     储能容量（MWh）
        pv_gen_yi:    年总发电量（**亿 kWh**，含弃光；来自 metrics['pv_gen_yi']）
        pv_cost_kw:   光伏单价（元/kW）
        batt_cost_kwh:储能单价（元/kWh）
        om_rate:      运维费率（占总投资）
        discount_rate:折现率
        pv_life:      光伏寿命（年）
        batt_life:    储能寿命（年）
        other_capex_wan: 其他投资（万元）

    Returns:
        float: LCOE（元/kWh）
    """
    pv_kw      = (pv_mwp or 0) * 1000
    batt_kwh   = (batt_mwh or 0) * 1000
    pv_gen_kwh = (pv_gen_yi or 0) * 1e8      # 亿kWh → kWh
    if pv_kw < 1 or pv_gen_kwh < 1:
        return 0.0

    crf_pv   = crf(pv_life,   discount_rate)
    crf_batt = crf(batt_life, discount_rate)

    other_invest = other_capex_wan * 10000.0
    invest_元  = pv_kw * pv_cost_kw + batt_kwh * batt_cost_kwh + other_invest
    annual_cap = crf_pv * pv_kw * pv_cost_kw + crf_batt * batt_kwh * batt_cost_kwh + crf_pv * other_invest
    annual_om  = invest_元 * om_rate

    return (annual_cap + annual_om) / pv_gen_kwh


# ══════════════════════════════════════════════════════════════════════════════
# 3. 用户侧电价构成分解
# ══════════════════════════════════════════════════════════════════════════════

def compute_factory_cap_charge_per_kwh(
    monthly_kwh:      list,
    hours_per_month:  list,
    annual_load_kwh:  float,
    cap_demand_rate:  float = 21.6,
    declared_kw:      float | None = None,
    transformer_kva:  float | None = None,
    td_vol_rate:      float = 0.15,
    avg_load_factor:  float = 0.5,
) -> tuple:
    """
    1192号文 两部制容量电费摊至每度电（元/kWh），返回 (可变需量, 固定容量, 合计)。

    1192号文将输配电费重构为两部分：
      ① 可变需量部分 = 申报需量(kW) × 需量电价(元/kW/月) × 12
          - 若传入 declared_kw（LP 求解的 C_grid）则用申报需量；
          - 否则退化为月平均功率，作为近似（适合无 LP 结果的场景）。
      ② 固定容量部分 = 变压器容量(kVA) × 电量电价标准 × 平均负荷率 × 730h × 12
          - 不随实际用电或申报需量变化，是新增的固定成本。
          - 若未传入 transformer_kva 则忽略此项。

    Args:
        monthly_kwh:      各月用电量（kWh × 12）
        hours_per_month:  各月小时数（× 12）
        annual_load_kwh:  年总用电量（kWh），用于摊度电
        cap_demand_rate:  需量电价（元/kW/月，默认 21.6）
        declared_kw:      LP 求解的申报需量 C_grid（kW）；None→按月平均功率近似
        transformer_kva:  接入公共电网变压器容量（kVA）；None→忽略固定容量项
        td_vol_rate:      所在电压等级电量电价标准（元/kWh，用于计算固定容量费）
        avg_load_factor:  省级平均负荷率（暂按省级公布值，默认 0.5）

    Returns:
        (p_cap_var, p_cap_fix, p_cap_total)  三者均为 元/kWh

    Notes:
        ① 平均负荷率须以省级价格主管部门公布值替换。冀南暂无官方值，暂用 0.5。
    """
    if annual_load_kwh < 1:
        return 0.0, 0.0, 0.0

    # ── ① 可变需量部分 ────────────────────────────────────────────────────
    if declared_kw is not None:
        # 用 LP 求解的申报需量（精确）
        var_元_年 = declared_kw * cap_demand_rate * 12
    else:
        # 无 LP 结果时，按月平均功率近似（低估：不含削峰效果）
        var_元_年 = sum(
            (kwh / hrs) * cap_demand_rate
            for kwh, hrs in zip(monthly_kwh, hours_per_month)
        )
    p_cap_var = var_元_年 / annual_load_kwh

    # ── ② 固定容量部分（基于变压器容量）─────────────────────────────────
    if transformer_kva is not None:
        # = 变压器容量 × 电量电价 × 负荷率 × 730h/月 × 12月
        fix_元_年 = transformer_kva * td_vol_rate * avg_load_factor * 730 * 12
        p_cap_fix = fix_元_年 / annual_load_kwh
    else:
        p_cap_fix = 0.0

    return p_cap_var, p_cap_fix, p_cap_var + p_cap_fix


def compute_user_price_breakdown(
    green_kwh:        float,
    grid_kwh:         float,
    p_sell:           float,
    monthly_kwh:      list,
    hours_per_month:  list,
    td_volumetric:    float = 0.15,
    sys_op_fee:       float = 0.035,
    gov_surcharge:    float = 0.028,
    line_loss_rate:   float = 0.0164,
    avg_lt_proxy:     float = 0.3728,
    cap_demand_rate:  float = 21.6,
    # 1192号文新增参数
    declared_kw:      float | None = None,
    transformer_kva:  float | None = None,
    avg_load_factor:  float = 0.5,
) -> dict:
    """
    用户侧综合到户电价分解（1192号文 绿电直连 模式）

    1192号文关键变化（相比传统两部制）：
      • 下网电量不再缴纳"输配环节电量电费"（td_volumetric），改为按容量缴纳
      • 输配费 = 需量电价（可变）+ 电量电价×负荷率×730h×变压器容量（固定）
      • 系统运行费仅按下网电量缴纳（自发自用免征）
      • 自发自用电量免缴政策性交叉补贴新增损益

    电价构成（三块）：
      ① 自发自用（绿电直供）：p_sell + 政府附加
          注：输配已含入容量费，不再单独计量电费
      ② 下网部分（电网购电）：代理购电价 + 系统运行费 + 政府附加 + 上网线损
          注：不含 td_volumetric（已改为容量制）
      ③ 容量/需量：
          可变部分：申报需量(kW) × 21.6元/kW/月 × 12 / 年用电量
          固定部分：变压器容量(kVA) × td_vol × 负荷率 × 730h × 12 / 年用电量

    Args:
        green_kwh:       年绿电直供量（kWh）
        grid_kwh:        年电网购电量（kWh）
        p_sell:          绿电购电价 或 业主自投的平准化度电成本（元/kWh）
        monthly_kwh:     各月用电量（kWh × 12）
        hours_per_month: 各月小时数（× 12）
        td_volumetric:   输配电量电价标准（元/kWh）①；用于计算固定容量费，不再计入电量电价
        sys_op_fee:      系统运行费（元/kWh，仅下网电量）①
        gov_surcharge:   政府性基金及附加（元/kWh）①
        line_loss_rate:  上网线损率
        avg_lt_proxy:    代理购电价（元/kWh，中长期均价）
        cap_demand_rate: 需量电价（元/kW/月，默认 21.6）
        declared_kw:     LP 申报需量 C_grid（kW）；None→按月均功率近似
        transformer_kva: 变压器容量（kVA）；None→不计固定容量费
        avg_load_factor: 省级平均负荷率（默认 0.5）①

    Returns:
        dict 含：
          p_sell, p_green_vol, p_grid_proxy, p_grid_vol,
          p_cap_var（可变需量）, p_cap_fix（固定容量）, p_cap（合计）,
          p_comprehensive, green_share(%), td_volumetric, sys_op_fee,
          gov_surcharge, line_loss_cost

    Notes:
        ① 标注的参数为参考值，须按实际省份政策文件替换。
    """
    E_load = green_kwh + grid_kwh
    if E_load < 1:
        return {}

    line_loss_cost = line_loss_rate * avg_lt_proxy

    # ── ① 自发自用综合价（1192号文：输配改为容量制，不再按电量计）─────────
    p_green_vol = p_sell + gov_surcharge
    # 注：原来此处有 + td_volumetric，1192号文取消，已移入容量费固定部分

    # ── ② 下网部分综合价（1192号文：取消输配电量电费）─────────────────────
    p_grid_vol = avg_lt_proxy + sys_op_fee + gov_surcharge + line_loss_cost
    # 注：原来此处有 + td_volumetric，1192号文"下网电量不再缴纳输配环节电量电费"

    # ── ③ 容量/需量电费（两部分）─────────────────────────────────────────
    p_cap_var, p_cap_fix, p_cap = compute_factory_cap_charge_per_kwh(
        monthly_kwh, hours_per_month, E_load,
        cap_demand_rate = cap_demand_rate,
        declared_kw     = declared_kw,
        transformer_kva = transformer_kva,
        td_vol_rate     = td_volumetric,
        avg_load_factor = avg_load_factor,
    )

    green_share = green_kwh / E_load
    p_comprehensive = green_share * p_green_vol + (1 - green_share) * p_grid_vol + p_cap

    return {
        'p_sell':           round(p_sell, 4),
        'p_green_vol':      round(p_green_vol, 4),
        'p_grid_proxy':     round(avg_lt_proxy, 4),
        'p_grid_vol':       round(p_grid_vol, 4),
        'p_cap_var':        round(p_cap_var, 4),    # 可变需量部分
        'p_cap_fix':        round(p_cap_fix, 4),    # 固定容量部分
        'p_cap':            round(p_cap, 4),         # 合计
        'p_comprehensive':  round(p_comprehensive, 4),
        'green_share':      round(green_share * 100, 1),
        'td_volumetric':    td_volumetric,
        'sys_op_fee':       sys_op_fee,
        'gov_surcharge':    gov_surcharge,
        'line_loss_cost':   round(line_loss_cost, 4),
    }
