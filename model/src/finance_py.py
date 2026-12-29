# -*- coding: utf-8 -*-
"""
finance_py.py — Excel 经评模板的纯 Python 移植

目标: 输入 LP 算出来的 (F, cycles, cap, P, K26) + 模式开关, 输出 12 个核心指标
     (NPV / IRR / 回收期 × 全投/资本金 × 税前/税后), 与 Excel 模板误差 < 0.1%.

设计原则:
  - 每个阶段对应一组 numpy ndarray, 长度 = years+1 (索引 0=建设期, 1..N=运营期)
  - 内部默认值与 经评模板.xlsm 的 核心输入 sheet 完全一致
  - 模式差异 (10/15-NO/15-YES/20-YES) 通过 ModeConfig 参数化, 不复制代码
  - 每个阶段都 expose 中间值, 便于 AB test 逐行对齐 Excel
"""
from dataclasses import dataclass, field
from typing import Optional
import numpy as np
import numpy_financial as npf


# ════════════════════════════════════════════════════════════
# 模式配置
# ════════════════════════════════════════════════════════════
@dataclass
class ModeConfig:
    """4 种模式的差异点"""
    name: str
    years: int                    # 运营期长度
    eol: float                    # 电池寿命终止时的容量比例 (0.7 不换 / 0.8 换)
    replace_year: Optional[int]   # 换电年 (None=不换)
    cycle_life: float             # 电池循环寿命 (来自 结果输出-1!C12 等)
    depr_years_battery: int = 10  # F65 旧电池折旧年限 (15-YES=8, 其他=10)
    depr_years_replace: int = 10  # F86 换电池折旧年限 (15-YES=8, 20-YES=10)
    # 10年模式 R178 是 =R177*0.25 (无 IF 钳位), 其他模式有 IF
    clamp_income_tax_quan: bool = True   # True = IF(R177>0, ...), False = R177*0.25
    # PB 公式 style:
    #   simple   : 不换电模式 (10y, 15-NO). 转正小数 无 CF>0 检查
    #   twostage : 换电模式 (15-YES, 20-YES). 在 (replace_year-1) 处分两段
    #              前段 H..(replace_year-1) 用 H34/H35 ; 后段 用 H35
    #              转正小数 IF(CF>0, -prev/CF, 0)
    payback_style: str = 'simple'


MODE_10Y     = ModeConfig('10年',     years=10, eol=0.8, replace_year=None, cycle_life=7000,
                          depr_years_battery=10, depr_years_replace=10,
                          clamp_income_tax_quan=False)   # 10y R178 = R177*0.25 无钳位
MODE_15Y_NO  = ModeConfig('15年-NO',  years=15, eol=0.7, replace_year=None, cycle_life=10000,
                          depr_years_battery=10, depr_years_replace=10)
MODE_15Y_YES = ModeConfig('15年-YES', years=15, eol=0.8, replace_year=8,    cycle_life=7000,
                          depr_years_battery=8,  depr_years_replace=8,
                          payback_style='twostage')
MODE_20Y_YES = ModeConfig('20年-YES', years=20, eol=0.8, replace_year=11,   cycle_life=7000,
                          depr_years_battery=10, depr_years_replace=10,
                          payback_style='twostage')

ALL_MODES = {
    '10y':       MODE_10Y,
    '15y-NO':    MODE_15Y_NO,
    '15y-YES':   MODE_15Y_YES,
    '20y-YES':   MODE_20Y_YES,
}


# ════════════════════════════════════════════════════════════
# 输入参数
# ════════════════════════════════════════════════════════════
@dataclass
class FinanceInputs:
    """输入: 5 个 LP 提供的核心 + 一堆模板默认值"""
    # ── LP 提供 ──
    F_yr0: float        # 首年 F 折算收益 (元) — Excel 写入 AP4
    cycles_per_yr: float  # 每年循环次数 — Excel 写入 AU4/AV4
    cap_kwh: float      # 储能容量 (kWh) — Excel 写入 AB4
    p_kw: float         # 额定功率 (kW) — Excel 写入 AA4
    K26: float          # 总造价 (元/Wh) — Excel 写入 K26

    # 可选: 直接用 Excel 计算后的有效套利收入(万元), 跳过 Excel 的 cycles 缩放
    # 默认 None = 从 F_yr0/10000 自动算; AB test 时填 baseline['基本参数']['E52']
    annual_revenue_wan: Optional[float] = None

    # ── 多资产 CAPEX 覆盖 (绿电直连用, PV+Batt 混合) ──────────────────
    # 若设置, 跳过 K26 × cap_kwh × 0.1 的"总固投" 推导, 直接使用此值.
    # 这让 finance_py 能算 PV+Batt 混合资产的 4 模式 NPV/IRR/PB.
    #
    # ⚠️ 接口契约 (Patch 3, 2026-05-27):
    #   total_capex_wan_override 仅含"建设期一次性固投" (对应 xlsm G60):
    #     = 主设备 (F62) + 建安 (F71) + 咨询 (F76)
    #   **不含**第 11 年/第 8 年换电池支出 — 换电由 SDK 内部用
    #     replace_battery_price × cap_kwh × 0.1 自动加.
    #   xlsm F60 = SUM(G60:AA60) 是含换电的累计值, 不要传 F60 否则换电会重复计.
    #
    # 注意: 残值/折旧的分项 (battery vs other) 仍按 battery_unit_price 推算,
    #   想精确控制电池部分残值, 顺手设 battery_capex_wan_override.
    total_capex_wan_override:   Optional[float] = None    # F60 / total_fixed_wan
    battery_capex_wan_override: Optional[float] = None    # L7 / battery_cost_wan

    # 年运营天数 (核心输入!K23 / Q16), 默认 330 = Excel 模板默认值
    # F 与 cycles 实际都按 (annual_operating_days / 365) 缩放
    # 设为 365 = 不缩放 (LP 原值)
    annual_operating_days: float = 330.0

    # ── 模板默认参数 (与 核心输入 sheet 一致) ──
    # 容量
    initial_soh_ratio: float = 0.95   # 核心输入!B14 → 基本参数!E74 → 建设期容量乘子
    # 单价 (元/Wh, Excel 模板里都是独立输入)
    main_unit_price:       float = 0.77  # 核心输入!K27 → H5 主设备总价
    battery_unit_price:    float = 0.68  # 核心输入!H7  电池单价 — L7 派生
    consulting_unit_price: float = 0.0   # 核心输入!H19 咨询费单价
    replace_battery_price: float = 0.40  # 核心输入!B23 换电池单价
    # 残值率
    battery_residual_rate: float = 0.05  # B20
    other_residual_rate:   float = 0.05  # B21
    # 折旧年限
    depr_years_battery:    int   = 10    # F65
    depr_years_other:      int   = 10    # F68
    depr_years_civil:      int   = 10    # F74 (= SUM(G74:V74), 即 R74 = 1 in years 1..10)
    depr_years_consulting: int   = 10    # F79
    # 增值税率
    vat_main:              float = 0.13  # 核心输入!N5  主设备/电池/换电 增值税
    vat_civil:             float = 0.09  # 核心输入!N14 建安
    vat_consulting:        float = 0.06  # 核心输入!N19 咨询
    # 占比 (历史保留, Phase2.2 残值已用 battery_unit_price)
    battery_share:         float = 0.68
    other_dc_share:        float = 0.35

    # 运维 (万元 / 元/Wh)
    # 模板 H21 = 总单位运维, H22 = 人工, H24 = 保险 = K26 × 0.0015
    # H23 维护 = H21 - H22 - H24 (随 K26 动态)
    opex_total_per_wh:   float = 0.01    # 核心输入!H21 (总运维 元/Wh, 默认 0.01)
    opex_labor_per_wh:   float = 0.014   # 核心输入!H22 (人工 元/Wh)
    # 设备维护费基数: None ⇒ 动态算 = (H21 - H22 - H24) × cap × 0.1
    # 显式赋值则跳过 (AB test 用)
    opex_maint_per_wh:   Optional[float] = None  # H23
    # 保险费率: L24 = L4 × insurance_rate = K26·cap·100 × 0.0015
    opex_insurance_rate: float = 0.0015  # = H24 / K26
    opex_growth:         float = 0.01    # H25 年均增长 (线性)
    vat_opex:            float = 0.06    # N22

    # 融资
    loan_ratio:         float = 0.80     # H30 融资比例 (核心输入!H30 默认 1-H28 = 0.8)
    loan_years:         int   = 10       # H40
    loan_rate:          float = 0.05     # H37 运营期利率
    loan_vat_dedu:      float = 0.13     # H38
    construction_years: float = 0.25     # H35 建设期长度 (年)
    construction_loan_rate:    float = 0.05  # H32 建设期利率
    construction_loan_vat:     float = 0.13  # H33 建设期抵扣率

    # EMC 分成 (默认 100%, Excel 模板里 AI10=1.0 是因为有上层 Q14='1.粗算' 触发)
    emc_share_yr1:      float = 1.0      # AI10..BB10
    emc_share_decay:    float = 0.0      # 每年变化, 默认 0 (全年同值)

    # 税率
    vat_emc:            float = 0.06     # Q34 EMC 收入增值税
    vat_other_income:   float = 0.13     # AA36 其他收入增值税
    vat_main:           float = 0.13     # N5 主设备增值税
    vat_battery:        float = 0.13     # 电池增值税 (与主设备同)
    vat_opex:           float = 0.06     # N22 运维增值税
    income_tax_rate:    float = 0.25     # 所得税率
    surcharge_rate:     float = 0.10     # 税金及附加 (城建+教育+地方教育) = VAT × 10%

    # 折现率 (F231)
    discount_rate:      float = 0.06

    # 补贴模式 (默认无补贴)
    subsidy_mode:       int   = 0        # AG11: 0=无, 1=度电, 2=投资, 3=自定义
    subsidy_per_kwh:    float = 0.0
    subsidy_invest:     float = 0.0      # 万元
    subsidy_custom:     list  = field(default_factory=list)  # 各年自定义补贴

    # 印花税
    stamp_tax_rate:     float = 0.0003   # 0.03%


# ════════════════════════════════════════════════════════════
# 现金流引擎
# ════════════════════════════════════════════════════════════
@dataclass
class CashflowResult:
    """所有中间值 + 最终 12 指标"""
    # 阶段 1: 衰减
    cycles_per_yr_arr: np.ndarray   # R3 [N+1]
    cum_cycles:        np.ndarray   # R4
    cycle_life_arr:    np.ndarray   # R5
    eol_arr:           np.ndarray   # R6
    decay_ratio:       np.ndarray   # R7
    soh:               np.ndarray   # R8 当年容量 (MWh)
    soh_ratio:         np.ndarray   # SOH[t] / SOH[0]

    # 阶段 2: 收入
    arbitrage_revenue: np.ndarray   # R12  套利总收入 (万元, 含税)
    emc_share_arr:     np.ndarray   # R22  EMC 分成比例
    emc_revenue:       np.ndarray   # R21  EMC 收入 (万元, 含税)
    emc_revenue_net:   np.ndarray   # R24  EMC 收入净额 (万元)
    emc_revenue_tax:   np.ndarray   # R25  EMC 收入税金 (万元)
    owner_share:       np.ndarray   # R23  业主分成 (万元)

    subsidy_total:        np.ndarray   # R26 补贴合计(含税)
    subsidy_total_net:    np.ndarray   # R28+R31+R34
    subsidy_total_tax:    np.ndarray   # R29+R32+R35

    battery_residual:     np.ndarray   # R37 电池残值 (含税)
    battery_residual_net: np.ndarray   # R38
    battery_residual_tax: np.ndarray   # R39
    other_residual:       np.ndarray   # R40 其他设备残值
    other_residual_net:   np.ndarray   # R41
    other_residual_tax:   np.ndarray   # R42

    other_income:         np.ndarray   # R36 其他收入合计(含税)
    other_income_net:     np.ndarray   # R44+R47+R50+R53+R56
    other_income_tax:     np.ndarray   # R45+R48+R51+R54+R57

    # 阶段 3: 投资折旧
    total_construction_wan: float  # 建设期固投 (不含换电池, 用于融资/保险基数)
    main_cost_wan:        float   # F62 主设备含税总额 (万元)
    main_cost_net_wan:    float   # F63
    main_cost_tax_wan:    float   # F64
    civil_cost_wan:       float   # F71
    civil_cost_net_wan:   float   # F72
    civil_cost_tax_wan:   float   # F73
    consulting_cost_wan:  float   # F76
    consulting_cost_net_wan: float # F77
    consulting_cost_tax_wan: float # F78
    replace_cost_wan:     float   # F82 (换电池含税, 仅 YES)
    replace_cost_net_wan: float   # F83
    replace_cost_tax_wan: float   # F84
    total_fixed_wan:      float   # F60 = F62+F71+F76+F82

    depr_battery:         np.ndarray   # R67 电池折旧 (年)
    depr_other:           np.ndarray   # R70 其他设备折旧
    depr_civil:           np.ndarray   # R75 建安折旧
    amort_consulting:     np.ndarray   # R80 咨询摊销
    depr_replace:         np.ndarray   # R87 换电池折旧 (仅 YES)
    fixed_invest_yearly:  np.ndarray   # R60 各年固投支出 (建设期一次 + 换电年)

    # 阶段 4: 运维 + 融资
    opex_total:           np.ndarray   # R89 运维含税
    opex_labor:           np.ndarray   # R90
    opex_labor_net:       np.ndarray   # R91
    opex_labor_tax:       np.ndarray   # R92
    opex_maint:           np.ndarray   # R94
    opex_maint_net:       np.ndarray   # R95
    opex_maint_tax:       np.ndarray   # R96
    opex_insurance:       np.ndarray   # R98
    opex_insurance_net:   np.ndarray   # R99
    opex_insurance_tax:   np.ndarray   # R100

    loan_amount_wan:      float        # F107 融资金额
    loan_repay_total:     np.ndarray   # R104 融资还款
    loan_year_flag:       np.ndarray   # R105
    loan_principal:       np.ndarray   # R106 本金还款
    loan_balance_start:   np.ndarray   # R108 年初剩余
    loan_balance_end:     np.ndarray   # R109 年末剩余
    loan_interest:        np.ndarray   # R110 利息
    loan_interest_net:    np.ndarray   # R113 利息净额
    loan_interest_tax:    np.ndarray   # R114 利息可抵扣税

    # 阶段 5: 增值税 + 利润表
    vat_output:          np.ndarray   # R118 当期销项汇总
    vat_input_zibj:      np.ndarray   # R130 当期进项汇总(资本金口径,含融资)
    vat_input_quan:      np.ndarray   # 全投资口径 = R130 - R138(融资税)
    cum_output:          np.ndarray   # R139
    cum_input_zibj:      np.ndarray   # R141
    cum_input_quan:      np.ndarray   # R145
    refundable_zibj:     np.ndarray   # R142 留抵进项(资本金)
    refundable_quan:     np.ndarray   # R146
    offset_zibj:         np.ndarray   # R143 冲抵销项
    offset_quan:         np.ndarray   # R147
    paid_vat_zibj:       np.ndarray   # R140 实际缴纳增值税(资本金) = R117
    paid_vat_quan:       np.ndarray   # R144 实际缴纳增值税(全投资)

    stamp_tax:           np.ndarray   # R162 印花税 (建设期一次)
    revenue_total_net:   np.ndarray   # R151 营业总收入(不含税)
    depreciation_total:  np.ndarray   # R157 固定资产折旧合计
    opex_cost:           np.ndarray   # R158+R159+R160 运维成本净额
    interest_cost:       np.ndarray   # R161 财务费用(利息净)
    surcharge_zibj:      np.ndarray   # R167 税金及附加(资本金)
    surcharge_quan:      np.ndarray   # R168 税金及附加(全投资)
    op_cost_zibj:        np.ndarray   # R164 营业总成本(资本金)
    op_cost_quan:        np.ndarray   # R165 营业总成本(全投资)
    op_profit_zibj:      np.ndarray   # R170
    op_profit_quan:      np.ndarray   # R171
    cum_profit_zibj:     np.ndarray   # R173 累计营业利润
    cum_profit_quan:     np.ndarray   # R176
    taxable_zibj:        np.ndarray   # R174 应纳税利润
    taxable_quan:        np.ndarray   # R177
    income_tax_zibj:     np.ndarray   # R175 所得税(资本金)
    income_tax_quan:     np.ndarray   # R178
    net_profit_zibj:     np.ndarray   # R180
    net_profit_quan:     np.ndarray   # R181

    # 阶段 6: 现金流 + 指标
    cf_op_inflow:        np.ndarray   # R186
    cf_op_outflow_zibj:  np.ndarray   # R187
    cf_op_outflow_quan:  np.ndarray   # R188
    cf_op_net:           np.ndarray   # R185
    cf_inv_inflow:       np.ndarray   # R190
    cf_inv_outflow:      np.ndarray   # R191
    cf_inv_net:          np.ndarray   # R189
    cf_fin_net:          np.ndarray   # R192
    cf_zibj_pretax:      np.ndarray   # R198 资本金净CF 税前
    cf_zibj_aftertax:    np.ndarray   # R199 资本金净CF 税后
    cf_zibj_cum_pretax:  np.ndarray   # R200
    cf_zibj_cum_aftertax: np.ndarray  # R201
    cf_quan_pretax:      np.ndarray   # R205 全投资净CF 税前
    cf_quan_aftertax:    np.ndarray   # R206 税后
    cf_quan_cum_pretax:  np.ndarray   # R207
    cf_quan_cum_aftertax: np.ndarray  # R208

    indicators:        dict = field(default_factory=dict)


class FinanceEngine:
    """单 case 的财评计算"""

    def __init__(self, inputs: FinanceInputs, mode: ModeConfig):
        self.inp = inputs
        self.mode = mode
        self.N = mode.years
        # 索引 0 = 建设期, 1..N = 运营期 → 共 N+1 个时点
        self.T = self.N + 1

    # ────────────────────────────────────────────────────
    # 阶段 1: 衰减系数 (R3-8)
    # ────────────────────────────────────────────────────
    def _phase1_decay(self) -> dict:
        """对应模板 R3-R8

        R3 每年循环次数:    cycles_per_year (常量)
        R4 累计循环次数:    cumsum, 在 replace_year 年初重置为当年
        R5 电池循环寿命:    常量 (来自 结果输出-1)
        R6 EOL:            常量
        R7 电池衰减比例:    if cum < life: (1-EOL) × cum/life  else: ?
        R8 电池剩余容量:    年初/年末平均 (MWh)
                         G8 = cap_mwh × initial_SOH        (建设期末容量)
                         H8 = (G8×(1-H7) + G8) / 2         (运营期 1 年的平均容量)

        注意: 读 Excel R8 公式 H8=($G$8*(1-H7)+G8)/2, 这 G8 是 t=0 (建设期) 容量,
              H7 是当年衰减比例. 即 H8 = G8 × (1 - H7/2)
              所以 SOH[t] = SOH_init × (1 - decay[t]/2)  作为 "年内平均"
        """
        N, T = self.N, self.T
        inp, mode = self.inp, self.mode
        cap_mwh = inp.cap_kwh / 1000.0
        # 建设期初始容量 = 名义容量 × 初始 SOH 比例 (核心输入!B14 默认 0.95)
        SOH_init = cap_mwh * inp.initial_soh_ratio

        # R3: 每年循环次数 (常量, 索引 0=建设期=0; 1..N=每年)
        # 应用 年运营天数 / 365 缩放 (Excel 模板默认 330/365 = 0.9041)
        scale_op = inp.annual_operating_days / 365.0
        cycles_arr = np.zeros(T)
        cycles_arr[1:] = inp.cycles_per_yr * scale_op

        # R4: 累计循环
        cum = np.zeros(T)
        for t in range(1, T):
            if mode.replace_year is not None and t == mode.replace_year:
                # 换电年初: 累计重置为当年
                cum[t] = cycles_arr[t]
            else:
                cum[t] = cum[t-1] + cycles_arr[t]

        # R5: 电池循环寿命
        life = np.full(T, mode.cycle_life)

        # R6: EOL
        eol = np.full(T, mode.eol)

        # R7: 衰减比例
        # IF(cum < life, (1-eol) × cum/life, ???)
        # 模板里超寿命部分公式被截了, 假设线性外推 — 实际上正常运营期不会超寿命
        # 第 0 年 = 0 (建设期不衰减)
        decay = np.zeros(T)
        for t in range(1, T):
            if cum[t] < life[t]:
                decay[t] = (1 - eol[t]) * cum[t] / life[t]
            else:
                # 超寿命后保持 EOL 衰减率 (待 baseline 验证)
                decay[t] = 1 - eol[t]

        # R8: 当年平均容量
        # Excel H8 = ($G$8 × (1 - H7) + G8) / 2
        #     I8 = ($G$8 × (1 - I7) + H8) / 2  (绝对引用 $G$8 + 相对引用 G8→H8)
        #     →  SOH[t] = (SOH_init × (1 - cum_decay[t]) + SOH[t-1]) / 2
        #        即: 初始容量 × (1 - 累计衰减) 视为"年末容量",
        #            与上一年平均容量取平均, 得当年平均容量
        soh = np.zeros(T)
        soh[0] = SOH_init
        for t in range(1, T):
            if mode.replace_year is not None and t == mode.replace_year:
                # 换电年: 容量重置回初始值 (新电池)
                soh[t] = SOH_init
            else:
                # SOH[t-1] 在换电后一年也应该用 SOH_init 起算
                # 实际 Excel 公式 N8 引用的是上一列 → 换电后一年 N+1 用 N8 = SOH_init
                soh[t] = (SOH_init * (1 - decay[t]) + soh[t-1]) / 2

        soh_ratio = soh / soh[0]

        return dict(
            cycles_per_yr_arr=cycles_arr,
            cum_cycles=cum,
            cycle_life_arr=life,
            eol_arr=eol,
            decay_ratio=decay,
            soh=soh,
            soh_ratio=soh_ratio,
        )

    # ────────────────────────────────────────────────────
    # 阶段 2: 收入分项 (R11-57)
    # ────────────────────────────────────────────────────
    def _phase2_revenue(self, s1: dict) -> dict:
        """对应模板 R11-R57

        R12 套利总收入  = E52(万元) × SOH_ratio[t]
        R22 EMC 分成    = AI10..BB10[t]
        R21 EMC 收入   = R12 × R22
        R23 业主分成   = R12 × (1 - R22)
        R24 EMC 净额   = R21 / (1 + vat_emc)
        R25 EMC 税金   = R21 - R24
        R26 补贴合计   = R27 + R30 + R33  (默认 AG11=0 → 全 0)
        R37 电池残值   = at year N (不换) 或 year=replace_year & year=N (换电)
        R40 其他残值   = at year N
        R36 其他收入合计 = R37+R40+R43+R46+R49+R52+R55 (后 5 项默认 0)
        """
        inp = self.inp
        mode = self.mode
        N, T = self.N, self.T
        soh_ratio = s1['soh_ratio']

        # ── R12 套利总收入 (万元) ──
        # 默认 F_yr0/10000 后再按 年运营天数/365 缩放 (Excel 内部 AP5 计算)
        # 显式提供 annual_revenue_wan 则跳过缩放 (AB test 直接读 baseline E52)
        if inp.annual_revenue_wan is not None:
            annual_rev_wan = inp.annual_revenue_wan
        else:
            scale_op = inp.annual_operating_days / 365.0
            annual_rev_wan = inp.F_yr0 / 10000.0 * scale_op
        arbitrage = np.zeros(T)
        arbitrage[1:] = annual_rev_wan * soh_ratio[1:]

        # ── R22 EMC 分成比例 (各年, 默认全 1.0) ──
        emc_share = np.zeros(T)
        emc_share[1:] = np.array([
            inp.emc_share_yr1 - inp.emc_share_decay * t for t in range(N)
        ])

        # ── R21 EMC 收入 = 套利 × 分成 ──
        emc_revenue = arbitrage * emc_share

        # ── R23 业主分成 = 套利 × (1 - 分成) ──
        owner_share = arbitrage * (1 - emc_share)

        # ── R24/R25 EMC 净额/税金 ──
        emc_revenue_net = emc_revenue / (1 + inp.vat_emc)
        emc_revenue_tax = emc_revenue - emc_revenue_net

        # ── R26 补贴合计 (默认 0) ──
        subsidy_total = np.zeros(T)
        if inp.subsidy_mode == 1:   # 度电补贴
            # R27 = annual_dis × subsidy_per_kwh
            #     = 基本参数!E60 × SOH_ratio × subsidy
            #     但 E60 是 Excel 算的, 用我们 LP 给的 cycles 反推:
            annual_dis_wan_kwh = inp.cap_kwh / 1000.0 * inp.cycles_per_yr * \
                                 inp.initial_soh_ratio * 0.92 * 0.1  # 经验公式, 待校验
            subsidy_total[1:] = annual_dis_wan_kwh * inp.subsidy_per_kwh * soh_ratio[1:]
        elif inp.subsidy_mode == 2:   # 投资补贴 (一次性, 第一年)
            subsidy_total[1] = inp.subsidy_invest
        elif inp.subsidy_mode == 3:   # 自定义
            for t, v in enumerate(inp.subsidy_custom[:N], 1):
                subsidy_total[t] = v
        subsidy_total_net = subsidy_total / (1 + inp.vat_other_income)
        subsidy_total_tax = subsidy_total - subsidy_total_net

        # ── R37 电池残值 ──
        # 不换电 (10y/15-NO): R37[N] = L7 × B20  (年末原电池残值)
        # 换电 (15-YES/20-YES):
        #   R37[replace_year] = L7 × B20   (换电年初, 旧电池残值)
        #   R37[N]            = F82 × B20  (年末, 换电池本身残值)
        # 注: F82 = 换电池含税总价 = replace_battery_price × cap_kWh × 0.1 万元
        # L7 (万元) = battery_unit_price × cap_kWh × 0.1
        # (绿电直连可用 battery_capex_wan_override 直接传入)
        if inp.battery_capex_wan_override is not None:
            battery_cost_wan = float(inp.battery_capex_wan_override)
        else:
            battery_cost_wan = inp.battery_unit_price * inp.cap_kwh * 0.1
        replace_battery_cost_wan = inp.replace_battery_price * inp.cap_kwh * 0.1

        battery_residual = np.zeros(T)
        if mode.replace_year is not None:
            battery_residual[mode.replace_year] = battery_cost_wan * inp.battery_residual_rate
            battery_residual[N] = replace_battery_cost_wan * inp.battery_residual_rate
        else:
            battery_residual[N] = battery_cost_wan * inp.battery_residual_rate

        battery_residual_net = battery_residual / (1 + inp.vat_main)  # N5=0.13
        battery_residual_tax = battery_residual - battery_residual_net

        # ── R40 其他设备残值 ──
        # =IF(H2<N, 0, (G60 - G82 - L7) × B21)
        # G60 = 建设期固投, G82 = 建设期换电(=0, 换电发生在 replace_year 不在建设期),
        # L7  = 电池成本
        # 总固投 = K26 × cap_kWh × 0.1, 或绿电直连传入的 total_capex_wan_override
        if inp.total_capex_wan_override is not None:
            total_fixed_wan = float(inp.total_capex_wan_override)
        else:
            total_fixed_wan = inp.K26 * inp.cap_kwh * 0.1
        other_cost_wan = total_fixed_wan - battery_cost_wan
        other_residual = np.zeros(T)
        other_residual[N] = other_cost_wan * inp.other_residual_rate
        other_residual_net = other_residual / (1 + inp.vat_main)
        other_residual_tax = other_residual - other_residual_net

        # ── R36 其他收入合计 (R37+R40+R43..R55, 后 5 项默认 0) ──
        other_income = battery_residual + other_residual
        other_income_net = battery_residual_net + other_residual_net
        other_income_tax = battery_residual_tax + other_residual_tax

        return dict(
            arbitrage_revenue=arbitrage,
            emc_share_arr=emc_share,
            emc_revenue=emc_revenue,
            emc_revenue_net=emc_revenue_net,
            emc_revenue_tax=emc_revenue_tax,
            owner_share=owner_share,
            subsidy_total=subsidy_total,
            subsidy_total_net=subsidy_total_net,
            subsidy_total_tax=subsidy_total_tax,
            battery_residual=battery_residual,
            battery_residual_net=battery_residual_net,
            battery_residual_tax=battery_residual_tax,
            other_residual=other_residual,
            other_residual_net=other_residual_net,
            other_residual_tax=other_residual_tax,
            other_income=other_income,
            other_income_net=other_income_net,
            other_income_tax=other_income_tax,
        )

    # ────────────────────────────────────────────────────
    # 阶段 3: 投资 + 折旧 (R60-87)
    # ────────────────────────────────────────────────────
    def _phase3_investment(self, s1: dict) -> dict:
        """对应模板 R60-R87

        建设期投资 (G 列, t=0):
            主设备含税 L5 = main_unit_price × cap × 100   (核心输入!L5, F62)
            电池含税 L7  = battery_unit_price × cap × 100  (核心输入!L7)
            建安含税 L14 = (K26 - main_unit_price) × cap × 100  (核心输入!L14)
            咨询含税 L19 = consulting_unit_price × cap × 100   (核心输入!L19, 默认 0)

        换电年投资 (col O for 15-YES y=8, col R for 20-YES y=11):
            F82 = replace_battery_price × cap × 100

        折旧总额 (F 列, 即累计 10 年):
            F67 电池折旧总额 = L7 / (1+vat_main) × (1-battery_residual_rate)
            F70 其他设备折旧总额 = (L5 - L7) / (1+vat_main) × (1-other_residual_rate)
            F75 建安折旧总额 = L14 / (1+vat_civil)
            F80 咨询摊销总额 = L19 / (1+vat_consulting)
            F87 换电池折旧总额 = F83 × (1-battery_residual_rate)
                              = replace_cost_wan/(1+vat_main) × (1-battery_residual_rate)

        各年:
            R67[t] = F67 / depr_years_battery if 1<=t<=depr_years_battery else 0
            R70[t] = F70 / depr_years_other   if 1<=t<=depr_years_other  else 0
            R75[t] = F75 / depr_years_civil   if 1<=t<=depr_years_civil  else 0
            R80[t] = F80 / depr_years_consulting if 1<=t<=depr_years_consulting else 0
            R87[t] = F87 / replace_depr_years if t >= replace_year       else 0
        """
        inp = self.inp
        mode = self.mode
        N, T = self.N, self.T
        cap_kwh = inp.cap_kwh

        # ── 含税总价 (万元) ──
        main_cost_wan        = inp.main_unit_price * cap_kwh * 0.1
        battery_cost_wan     = inp.battery_unit_price * cap_kwh * 0.1
        civil_cost_wan       = (inp.K26 - inp.main_unit_price) * cap_kwh * 0.1
        consulting_cost_wan  = inp.consulting_unit_price * cap_kwh * 0.1
        replace_cost_wan     = (inp.replace_battery_price * cap_kwh * 0.1
                                if mode.replace_year is not None else 0.0)

        # 不含税原值 + 税金
        main_cost_net_wan        = main_cost_wan / (1 + inp.vat_main)
        main_cost_tax_wan        = main_cost_wan - main_cost_net_wan
        civil_cost_net_wan       = civil_cost_wan / (1 + inp.vat_civil)
        civil_cost_tax_wan       = civil_cost_wan - civil_cost_net_wan
        consulting_cost_net_wan  = consulting_cost_wan / (1 + inp.vat_consulting)
        consulting_cost_tax_wan  = consulting_cost_wan - consulting_cost_net_wan
        replace_cost_net_wan     = replace_cost_wan / (1 + inp.vat_main)
        replace_cost_tax_wan     = replace_cost_wan - replace_cost_net_wan

        # 建设期投资 (不含换电池, 用于融资/保险基数)
        total_construction_wan = main_cost_wan + civil_cost_wan + consulting_cost_wan
        # 总固投 (含换电池, 用于 R60 和现金流支出)
        total_fixed_wan = total_construction_wan + replace_cost_wan
        # 绿电直连等多资产 CAPEX 场景: 整体覆盖
        if inp.total_capex_wan_override is not None:
            _override = float(inp.total_capex_wan_override)
            _scale = _override / total_construction_wan if total_construction_wan > 0 else 1.0
            # 按比例缩放各分项, 保持税/折旧逻辑
            main_cost_wan       *= _scale
            main_cost_net_wan   *= _scale
            main_cost_tax_wan   *= _scale
            civil_cost_wan      *= _scale
            civil_cost_net_wan  *= _scale
            civil_cost_tax_wan  *= _scale
            consulting_cost_wan *= _scale
            consulting_cost_net_wan *= _scale
            consulting_cost_tax_wan *= _scale
            total_construction_wan = _override
            total_fixed_wan = _override + replace_cost_wan
            fixed_yearly = np.zeros(T)
            fixed_yearly[0] = _override
            if mode.replace_year is not None:
                fixed_yearly[mode.replace_year] = replace_cost_wan

        # ── 各年投资支出 (R60) ──
        # G60 (t=0) = main + civil + consulting (建设期一次)
        # 换电年 (t = replace_year) = replace_cost_wan
        fixed_yearly = np.zeros(T)
        fixed_yearly[0] = main_cost_wan + civil_cost_wan + consulting_cost_wan
        if mode.replace_year is not None:
            fixed_yearly[mode.replace_year] = replace_cost_wan

        # ── 折旧总额 ──
        F67 = battery_cost_wan / (1 + inp.vat_main) * (1 - inp.battery_residual_rate)
        F70 = (main_cost_wan - battery_cost_wan) / (1 + inp.vat_main) * (1 - inp.other_residual_rate)
        F75 = civil_cost_wan / (1 + inp.vat_civil)
        F80 = consulting_cost_wan / (1 + inp.vat_consulting)
        F87 = replace_cost_net_wan * (1 - inp.battery_residual_rate)

        # ── 各年折旧 ──
        depr_battery = np.zeros(T)
        depr_other   = np.zeros(T)
        depr_civil   = np.zeros(T)
        amort_consulting = np.zeros(T)
        depr_replace = np.zeros(T)
        # 旧电池折旧年限 优先取 ModeConfig (15-YES = 8, 其他 = 10)
        depr_yrs_bat = mode.depr_years_battery
        for t in range(1, T):
            if t <= depr_yrs_bat:
                depr_battery[t] = F67 / depr_yrs_bat
            if t <= inp.depr_years_other:
                depr_other[t] = F70 / inp.depr_years_other
            if t <= inp.depr_years_civil:
                depr_civil[t] = F75 / inp.depr_years_civil
            if t <= inp.depr_years_consulting:
                amort_consulting[t] = F80 / inp.depr_years_consulting

        # 换电池折旧 (从 replace_year 开始, 取 mode.depr_years_replace 年)
        if mode.replace_year is not None:
            for t in range(mode.replace_year, min(mode.replace_year + mode.depr_years_replace, T)):
                depr_replace[t] = F87 / mode.depr_years_replace

        return dict(
            main_cost_wan=main_cost_wan,
            main_cost_net_wan=main_cost_net_wan,
            main_cost_tax_wan=main_cost_tax_wan,
            civil_cost_wan=civil_cost_wan,
            civil_cost_net_wan=civil_cost_net_wan,
            civil_cost_tax_wan=civil_cost_tax_wan,
            consulting_cost_wan=consulting_cost_wan,
            consulting_cost_net_wan=consulting_cost_net_wan,
            consulting_cost_tax_wan=consulting_cost_tax_wan,
            replace_cost_wan=replace_cost_wan,
            replace_cost_net_wan=replace_cost_net_wan,
            replace_cost_tax_wan=replace_cost_tax_wan,
            total_fixed_wan=total_fixed_wan,
            total_construction_wan=total_construction_wan,
            depr_battery=depr_battery,
            depr_other=depr_other,
            depr_civil=depr_civil,
            amort_consulting=amort_consulting,
            depr_replace=depr_replace,
            fixed_invest_yearly=fixed_yearly,
        )

    # ────────────────────────────────────────────────────
    # 阶段 4: 运维 + 融资 (R88-114)
    # ────────────────────────────────────────────────────
    def _phase4_opex_finance(self, s3: dict) -> dict:
        """对应模板 R88-R114

        运维 (线性增长):
            base_yr1: L22(人工) / L23(维护) / L24(保险) = 万元
            yearly[t] = base × (1 + growth × (t-1)),  t = 1..N
            R91 = R90 / (1+N22), R92 = R90 - R91 (同理 R94/R98)

        融资:
            F107 (融资金额) = total_fixed_wan × loan_ratio
            R105 年限标识: 1 if year ≤ loan_years else 0
            R106 本金还款 = F107 / loan_years if R105>0 else 0
            R108 年初剩余, R109 年末剩余 = G108 - cumulative principal
            R110 利息 = (start+end)/2 × loan_rate
            R113 净额 = R110/(1+vat), R114 税金 = R110 - R113
        """
        inp = self.inp
        mode = self.mode
        N, T = self.N, self.T

        cap_kwh = inp.cap_kwh
        # 用 建设期固投 (不含换电池) 算融资/保险基数
        construction_wan = s3['total_construction_wan']

        # ── 运维基数 (year 1) ──
        labor_base = inp.opex_labor_per_wh * cap_kwh * 0.1
        # 设备维护: 显式给 opex_maint_per_wh 优先, 否则用 H23 = H21 - H22 - H24 派生
        # H24 = H4_eff × 0.0015 (= L24 / (cap × 100) = 总投资 × 保险率 / cap × 100)
        # PATCH 1 (2026-05-27): 保险率 driver 修正
        #   原: h24 = K26 × 0.0015. K26 在很多 xlsm 里是派生值 (= J62), 可能为 0.
        #   现: H4_eff = 真实总单价 (元/Wh) = total_capex_wan_override / cap_mwh / 100 (优先)
        #                                     或 K26 (回退, 兼容老调用)
        cap_mwh = cap_kwh / 1000.0
        if inp.total_capex_wan_override is not None and cap_mwh > 0:
            h4_eff = float(inp.total_capex_wan_override) / cap_mwh / 100.0
        else:
            h4_eff = inp.K26
        if inp.opex_maint_per_wh is not None:
            maint_per_wh = inp.opex_maint_per_wh
        else:
            h22 = inp.opex_labor_per_wh
            h24 = h4_eff * inp.opex_insurance_rate
            maint_per_wh = inp.opex_total_per_wh - h22 - h24
        maint_base = maint_per_wh * cap_kwh * 0.1
        insurance_base = construction_wan * inp.opex_insurance_rate

        # ── 各年线性增长 ──
        # PATCH 2 (2026-05-27): 保险费每年恒定, 不随 opex_growth 涨价
        #   xlsm 经评_*年 sheet R98 (保险) 每年公式 =核心输入!L24 是常量引用, 无涨价系数.
        #   只有 R90 人工 / R94 维护乘 (1 + R93 × (t-1)).
        opex_labor     = np.zeros(T)
        opex_maint     = np.zeros(T)
        opex_insurance = np.zeros(T)
        for t in range(1, T):
            growth_factor = 1 + inp.opex_growth * (t - 1)
            opex_labor[t]     = labor_base * growth_factor
            opex_maint[t]     = maint_base * growth_factor
            opex_insurance[t] = insurance_base                    # 恒定, 不乘 growth_factor

        opex_labor_net     = opex_labor     / (1 + inp.vat_opex)
        opex_labor_tax     = opex_labor     - opex_labor_net
        opex_maint_net     = opex_maint     / (1 + inp.vat_opex)
        opex_maint_tax     = opex_maint     - opex_maint_net
        opex_insurance_net = opex_insurance / (1 + inp.vat_opex)
        opex_insurance_tax = opex_insurance - opex_insurance_net
        opex_total         = opex_labor + opex_maint + opex_insurance

        # ── 融资 ──
        # F107 (融资金额) = 建设期投资(不含换电) × 融资比例
        loan_amount_wan = construction_wan * inp.loan_ratio

        loan_repay_total   = np.zeros(T)
        loan_year_flag     = np.zeros(T)
        loan_principal     = np.zeros(T)
        loan_balance_start = np.zeros(T)
        loan_balance_end   = np.zeros(T)
        loan_interest      = np.zeros(T)
        loan_interest_net  = np.zeros(T)
        loan_interest_tax  = np.zeros(T)

        # 建设期 (t=0): G105 = 建设期长度(0.25), G108=G109=loan_amount, 利息按 0.25 年计
        loan_year_flag[0]     = inp.construction_years   # 0.25
        loan_balance_start[0] = loan_amount_wan
        loan_balance_end[0]   = loan_amount_wan          # 建设期不还本金
        loan_interest[0] = (loan_balance_start[0] + loan_balance_end[0]) / 2 \
                          * inp.construction_loan_rate * loan_year_flag[0]
        loan_interest_net[0] = loan_interest[0] / (1 + inp.construction_loan_vat)
        loan_interest_tax[0] = loan_interest[0] - loan_interest_net[0]
        # G104 = 0: 建设期利息被资本化, 不计入"还款"
        loan_repay_total[0]  = 0.0

        # 运营期
        for t in range(1, T):
            # R105 年限标识
            if inp.loan_years - t >= 0:
                loan_year_flag[t] = 1
            else:
                loan_year_flag[t] = 0

            # R106 本金
            if loan_year_flag[t] > 0:
                loan_principal[t] = loan_amount_wan / inp.loan_years
            # R108 年初剩余 = 上一年的年末剩余
            loan_balance_start[t] = loan_balance_end[t-1]
            # R109 年末剩余
            loan_balance_end[t] = loan_balance_start[t] - loan_principal[t]
            # R110 利息 = 平均余额 × 利率 × 标识
            loan_interest[t] = (loan_balance_start[t] + loan_balance_end[t]) / 2 \
                              * inp.loan_rate * loan_year_flag[t]
            # R113 R114
            loan_interest_net[t] = loan_interest[t] / (1 + inp.loan_vat_dedu)
            loan_interest_tax[t] = loan_interest[t] - loan_interest_net[t]
            # R104 融资还款合计
            loan_repay_total[t] = loan_principal[t] + loan_interest[t]

        return dict(
            opex_total=opex_total,
            opex_labor=opex_labor,
            opex_labor_net=opex_labor_net,
            opex_labor_tax=opex_labor_tax,
            opex_maint=opex_maint,
            opex_maint_net=opex_maint_net,
            opex_maint_tax=opex_maint_tax,
            opex_insurance=opex_insurance,
            opex_insurance_net=opex_insurance_net,
            opex_insurance_tax=opex_insurance_tax,

            loan_amount_wan=loan_amount_wan,
            loan_repay_total=loan_repay_total,
            loan_year_flag=loan_year_flag,
            loan_principal=loan_principal,
            loan_balance_start=loan_balance_start,
            loan_balance_end=loan_balance_end,
            loan_interest=loan_interest,
            loan_interest_net=loan_interest_net,
            loan_interest_tax=loan_interest_tax,
        )

    # ────────────────────────────────────────────────────
    # 阶段 5: 增值税 + 利润表 (R116-181)
    # ────────────────────────────────────────────────────
    def _phase5_tax_pl(self, s2: dict, s3: dict, s4: dict) -> dict:
        """对应模板 R116-R181

        增值税:
            R118 销项 = R25+R29+R32+R35+R39+R42+R45+R48+R51+R54+R57
            R130 进项 = R64+R73+R78+R84+R92+R96+R100+R114
            R139 累计销项 = cumsum(R118)
            R141 累计进项(资本金) = cumsum(R130)
            R145 累计进项(全投资) = cumsum(R130 - R114)   即不含融资税
            R142 留抵 = IF(累进 > 累销, 累销-累进, 0)   (负数, 倒挂)
            R146 同上 全投资口径
            R143 冲抵 = ΔR142
            R140 缴纳 = R118 - R130 - R143 (资本金)
            R144 缴纳 = R118 - R130 - R147 + R138 (全投资, 加回融资税不抵)
        利润:
            印花税 R162: 仅建设期 G162 = G61 × 0.03%
            R151 营业总收入 = EMC净 + 补贴净 + 残值净 + 其他收入净
            R157 折旧 = R67+R70+R75+R80+R87
            R161 利息净 = R113
            R167 税附加(资本金) = R140 × 0.1
            R168 税附加(全投资) = R144 × 0.1
            R164 营业成本(资本金) = R157+R158+R159+R160+R161+R162+R163
            R165 营业成本(全投资) = R164 - R161 - R167 + R168
            R170 营业利润(资本金) = R151 - R164 - R167
            R171 营业利润(全投资) = R151 - R165 - R168
            R173 累计利润(资本金) = cumsum(R170)  含G173 (建设期 = G170)
            R174 应纳税利润 (累计亏损弥补逻辑)
            R175 所得税(资本金) = R174 × 0.25
            R180 净利润(资本金) = R170 - R175
        """
        inp = self.inp
        N, T = self.N, self.T

        # ── R118 当期销项 ──
        vat_output = (
            s2['emc_revenue_tax']
            + s2['subsidy_total_tax']
            + s2['battery_residual_tax']
            + s2['other_residual_tax']
            # + 其他收入 1..5 税金 (默认 0)
        )

        # ── R130 当期进项 (资本金口径, 含融资税金) ──
        # R64 主设备 + R73 建安 + R78 咨询 + R84 换电 (仅 G/换电年, 这里建设期 G64)
        # + R92 人工 + R96 维护 + R100 保险 + R114 融资税
        # R64,73,78 在建设期(G); R84 在换电年; R92,96,100,114 是每年
        vat_input_zibj = np.zeros(T)
        vat_input_zibj[0] += s3['main_cost_tax_wan']
        vat_input_zibj[0] += s3['civil_cost_tax_wan']
        vat_input_zibj[0] += s3['consulting_cost_tax_wan']
        if self.mode.replace_year is not None:
            vat_input_zibj[self.mode.replace_year] += s3['replace_cost_tax_wan']
        for t in range(T):
            vat_input_zibj[t] += (
                s4['opex_labor_tax'][t]
                + s4['opex_maint_tax'][t]
                + s4['opex_insurance_tax'][t]
                + s4['loan_interest_tax'][t]    # 资本金口径含融资税
            )
        vat_input_quan = vat_input_zibj - s4['loan_interest_tax']  # 全投资排除融资税

        # ── 累计 ──
        cum_output      = np.cumsum(vat_output)
        cum_input_zibj  = np.cumsum(vat_input_zibj)
        cum_input_quan  = np.cumsum(vat_input_quan)

        # ── R142/R146 留抵 (倒挂时为负, 否则 0) ──
        # =IF(cum_input > cum_output, cum_output - cum_input, 0)
        refundable_zibj = np.where(cum_input_zibj > cum_output, cum_output - cum_input_zibj, 0)
        refundable_quan = np.where(cum_input_quan > cum_output, cum_output - cum_input_quan, 0)

        # ── R143/R147 冲抵销项 = ΔR142 (建设期 G143 硬编码 = 0) ──
        offset_zibj = np.zeros(T)
        offset_quan = np.zeros(T)
        for t in range(1, T):   # 跳过 t=0 (建设期 = 0)
            offset_zibj[t] = refundable_zibj[t] - refundable_zibj[t-1]
            offset_quan[t] = refundable_quan[t] - refundable_quan[t-1]

        # ── R140/R117 缴纳增值税(资本金) ──
        paid_vat_zibj = vat_output - vat_input_zibj - offset_zibj
        # ── R144 缴纳增值税(全投资) = vat_output - vat_input_zibj - offset_quan + 融资税 ──
        # = R118 - R130 - R147 + R138
        paid_vat_quan = vat_output - vat_input_zibj - offset_quan + s4['loan_interest_tax']
        # 建设期 (G140/G144) 硬编码 = 0 (Excel 不允许负缴税)
        paid_vat_zibj[0] = 0
        paid_vat_quan[0] = 0

        # ── 印花税 (R162): 仅建设期一次, = G61 × 0.03% ──
        # G61 = 主设备 + 建安 + 咨询 (= total_construction_wan)
        stamp_tax = np.zeros(T)
        stamp_tax[0] = s3['total_construction_wan'] * inp.stamp_tax_rate

        # ── R151 营业总收入(不含税) ──
        revenue_total_net = (
            s2['emc_revenue_net']
            + s2['subsidy_total_net']
            + s2['battery_residual_net']
            + s2['other_residual_net']
        )

        # ── R157 折旧合计 ──
        depreciation_total = (
            s3['depr_battery'] + s3['depr_other']
            + s3['depr_civil'] + s3['amort_consulting']
            + s3['depr_replace']
        )

        # ── R158-160 运维各净 ──
        opex_cost = s4['opex_labor_net'] + s4['opex_maint_net'] + s4['opex_insurance_net']
        # ── R161 利息净 ──
        interest_cost = s4['loan_interest_net']

        # ── R167/R168 税附加 ──
        surcharge_zibj = paid_vat_zibj * inp.surcharge_rate
        surcharge_quan = paid_vat_quan * inp.surcharge_rate

        # ── R164 营业成本(资本金) = R157+R158+R159+R160+R161+R162+R163 ──
        op_cost_zibj = depreciation_total + opex_cost + interest_cost + stamp_tax
        # ── R165 营业成本(全投资) = R164 - R161 - R167 + R168 ──
        op_cost_quan = op_cost_zibj - interest_cost - surcharge_zibj + surcharge_quan

        # ── R170/R171 营业利润 ──
        op_profit_zibj = revenue_total_net - op_cost_zibj - surcharge_zibj
        op_profit_quan = revenue_total_net - op_cost_quan - surcharge_quan

        # ── R173/R176 累计营业利润 (从 G173 = G170 开始) ──
        cum_profit_zibj = np.cumsum(op_profit_zibj)
        cum_profit_quan = np.cumsum(op_profit_quan)

        # ── R174/R177 应纳税利润 (累计亏损弥补) ──
        # Excel 公式 (year t):
        #   IF(profit_t > 0,
        #      IF(cum_prev < 0,                           ← 上年累计亏损
        #         IF(profit_t > SUMIF(profit_G..t,"<0"),  ← profit > 累计亏损 (恒为真)
        #            profit_t + SUMIF(<0)),               ← 可正可负, 不夹 0
        #         profit_t),                              ← 无累计亏损时全额纳税
        #      0)
        # SUMIF($G170:current170, "<0") = G..current 中所有负值之和 (累计亏损)
        # 注: profit_t > 0 时本身不计入 SUMIF
        def _taxable(profit_arr):
            out = np.zeros(T)
            for t in range(T):
                if profit_arr[t] <= 0:
                    out[t] = 0
                    continue
                neg_sum = sum(p for p in profit_arr[:t+1] if p < 0)  # 累计亏损 (负数)
                prev_cum = sum(profit_arr[:t])
                if prev_cum < 0:
                    out[t] = profit_arr[t] + neg_sum   # 可能为负, 表示仍不够抵
                else:
                    out[t] = profit_arr[t]
            return out

        taxable_zibj = _taxable(op_profit_zibj)
        taxable_quan = _taxable(op_profit_quan)

        # R175 = IF(R174 > 0, R174 × 0.25, 0)  — 所有模式都钳位
        income_tax_zibj = np.where(taxable_zibj > 0, taxable_zibj * inp.income_tax_rate, 0)
        # R178: 10y 模式 = R177 × 0.25 (无钳位, 可负值); 其他模式 = IF(R177>0, R177*0.25, 0)
        if self.mode.clamp_income_tax_quan:
            income_tax_quan = np.where(taxable_quan > 0, taxable_quan * inp.income_tax_rate, 0)
        else:
            income_tax_quan = taxable_quan * inp.income_tax_rate

        net_profit_zibj = op_profit_zibj - income_tax_zibj
        net_profit_quan = op_profit_quan - income_tax_quan

        return dict(
            vat_output=vat_output,
            vat_input_zibj=vat_input_zibj,
            vat_input_quan=vat_input_quan,
            cum_output=cum_output,
            cum_input_zibj=cum_input_zibj,
            cum_input_quan=cum_input_quan,
            refundable_zibj=refundable_zibj,
            refundable_quan=refundable_quan,
            offset_zibj=offset_zibj,
            offset_quan=offset_quan,
            paid_vat_zibj=paid_vat_zibj,
            paid_vat_quan=paid_vat_quan,
            stamp_tax=stamp_tax,
            revenue_total_net=revenue_total_net,
            depreciation_total=depreciation_total,
            opex_cost=opex_cost,
            interest_cost=interest_cost,
            surcharge_zibj=surcharge_zibj,
            surcharge_quan=surcharge_quan,
            op_cost_zibj=op_cost_zibj,
            op_cost_quan=op_cost_quan,
            op_profit_zibj=op_profit_zibj,
            op_profit_quan=op_profit_quan,
            cum_profit_zibj=cum_profit_zibj,
            cum_profit_quan=cum_profit_quan,
            taxable_zibj=taxable_zibj,
            taxable_quan=taxable_quan,
            income_tax_zibj=income_tax_zibj,
            income_tax_quan=income_tax_quan,
            net_profit_zibj=net_profit_zibj,
            net_profit_quan=net_profit_quan,
        )

    # ────────────────────────────────────────────────────
    # 阶段 6: 现金流 + 12 指标 (R183-236)
    # ────────────────────────────────────────────────────
    def _phase6_cashflow_indicators(self, s2, s3, s4, s5) -> dict:
        """对应模板 R183-R236

        R186 经营流入 = R11(EMC) + R26(补贴) + R36(其他) - R37(电池残值) - R40(其他残值)
        R187 经营流出(资本金) = 运维 + 缴增值税(资) + 印花税 + 所得税(资)  ( G 列 - 残值)
        R188 经营流出(全投资) = 运维 + 缴增值税(全) + 印花税 + 所得税(全)
        R189 投资净CF = R190 - R191
        R190 投资流入 = R37 + R40
        R191 投资流出 = R60 (固投)
        R192 筹资净CF = R193 + R194 - R195 - R196
        R193 资本金注入 = R191 - R194  (建设期一次)
        R194 借款 = R107  (建设期一次, 取自 fixed_invest_yearly 起?)
        R195 资本金流出 = 0
        R196 借款流出 = R104 (本金+利息还款)

        资本金净CF:
            G198 = G186 - G187 + G175 + G189 + G194 - G196   (建设期口径)
            H198 = H186 - H187 + H175 + H189 + H194 - H196   (运营期, 税前)
            G199 = G186 - G187 + G189 + G194 - G196          (建设期, 税后)
            H199 = H186 - H187 + H189 + H194 - H196          (运营期, 税后)

        全投资净CF:
            G205 = G186 - G187 + G178 + G189   (建设期, 用 R187 资本金成本)
            H205 = H186 - H188 + H178 + H189   (运营, 用 R188 全投资成本)
            G206 = G186 - G187 + G189          (建设期, 税后)
            H206 = H186 - H188 + H189          (运营, 税后)

        R200/201 累计 CF (从 G200 = G198, 然后逐年加)
        R207/208 全投资累计

        指标:
            F214-217 IRR = IRR(对应CF列)
            F219-222 PB = COUNTIF(<0) + 转正小数 + 建设期长度
            F232-235 NPV = NPV(rate, 运营期 CF) + 建设期 CF
        """
        inp = self.inp
        N, T = self.N, self.T

        # ── R186 经营流入 ──
        cf_op_inflow = (
            s2['emc_revenue'] + s2['subsidy_total'] + s2['other_income']
            - s2['battery_residual'] - s2['other_residual']
        )
        # ── R187 经营流出 (资本金) ──
        # G187 = G89 + G140 + G162 + G175 - G37 - G40
        # H187+ = H89 + H140 + H162 + H175
        cf_op_outflow_zibj = (
            s4['opex_total'] + s5['paid_vat_zibj'] + s5['stamp_tax'] + s5['income_tax_zibj']
        )
        # 建设期 (t=0) 多减残值 (虽然 = 0, 但与 Excel 公式一致)
        cf_op_outflow_zibj[0] -= s2['battery_residual'][0] + s2['other_residual'][0]
        # ── R188 经营流出 (全投资) ──
        cf_op_outflow_quan = (
            s4['opex_total'] + s5['paid_vat_quan'] + s5['stamp_tax'] + s5['income_tax_quan']
        )
        cf_op_outflow_quan[0] -= s2['battery_residual'][0] + s2['other_residual'][0]

        cf_op_net = cf_op_inflow - cf_op_outflow_zibj   # R185 (资本金口径; quan用别处)

        # ── 投资活动 ──
        cf_inv_inflow  = s2['battery_residual'] + s2['other_residual']    # R190
        cf_inv_outflow = s3['fixed_invest_yearly']                        # R191 = R60
        cf_inv_net     = cf_inv_inflow - cf_inv_outflow                   # R189

        # ── 筹资活动 ──
        # R194 借款流入 = R107 = loan_amount, 仅建设期 t=0
        cf_loan_in = np.zeros(T); cf_loan_in[0] = s4['loan_amount_wan']
        # R193 资本金流入 = R191 - R194 (= fixed_invest - loan, 建设期一次)
        cf_capital_in = cf_inv_outflow - cf_loan_in
        # R196 借款流出 = R104 (融资还款)
        cf_loan_out = s4['loan_repay_total']
        # R195 资本金流出 = 0
        # R192 筹资净CF
        cf_fin_net = cf_capital_in + cf_loan_in - 0 - cf_loan_out

        # ── 资本金净CF ──
        # G198 = G186-G187+G175+G189+G194-G196
        # H198+= H186-H187+H175+H189+H194-H196
        cf_zibj_pretax = (cf_op_inflow - cf_op_outflow_zibj
                          + s5['income_tax_zibj']         # +R175 加回所得税 = 税前
                          + cf_inv_net
                          + cf_loan_in - cf_loan_out)
        # G199 = G186-G187+G189+G194-G196  (税后)
        cf_zibj_aftertax = (cf_op_inflow - cf_op_outflow_zibj
                            + cf_inv_net
                            + cf_loan_in - cf_loan_out)

        # ── 全投资净CF ──
        # G205 (建设期) = G186-G187+G178+G189  用 R187 (资本金成本), 加 R178 (全投所得税)
        # H205 (运营)  = H186-H188+H178+H189  用 R188 (全投资成本)
        # G206/H206 同理 但不加 R178
        # 用 numpy 处理: t=0 用 R187 路径, t>0 用 R188 路径
        cf_quan_pretax   = np.zeros(T)
        cf_quan_aftertax = np.zeros(T)
        cf_quan_pretax[0]   = (cf_op_inflow[0] - cf_op_outflow_zibj[0]
                               + s5['income_tax_quan'][0] + cf_inv_net[0])
        cf_quan_aftertax[0] = (cf_op_inflow[0] - cf_op_outflow_zibj[0]
                               + cf_inv_net[0])
        cf_quan_pretax[1:]  = (cf_op_inflow[1:] - cf_op_outflow_quan[1:]
                               + s5['income_tax_quan'][1:] + cf_inv_net[1:])
        cf_quan_aftertax[1:]= (cf_op_inflow[1:] - cf_op_outflow_quan[1:]
                               + cf_inv_net[1:])

        # ── 累计 ──
        cf_zibj_cum_pretax    = np.cumsum(cf_zibj_pretax)
        cf_zibj_cum_aftertax  = np.cumsum(cf_zibj_aftertax)
        cf_quan_cum_pretax    = np.cumsum(cf_quan_pretax)
        cf_quan_cum_aftertax  = np.cumsum(cf_quan_aftertax)

        # ── 12 指标 ──
        rate = inp.discount_rate
        # NPV: Excel NPV(rate, H..V) 把 H 视为 period 1; 我们加 G 即 t=0 不折现
        def excel_npv(cf_arr):
            # cf_arr[0] 是建设期 (不折现), cf_arr[1:] 折现到当期
            disc = sum(cf_arr[t] / (1 + rate) ** t for t in range(1, T))
            return cf_arr[0] + disc

        # IRR: numpy_financial.irr 加经济范围闸. Excel 在 #NUM! 时返 None.
        # 范围 [-0.2, 3.0]:
        #   < -20% 视为非经济意义 (Excel 一般 #NUM!)
        #   > 300% 覆盖极便宜 + 高循环 (K=0.22 cap=100 cyc=440 IRR=248%)
        def safe_irr(cf_arr):
            if not any(x > 0 for x in cf_arr) or not any(x < 0 for x in cf_arr):
                return None
            try:
                v = npf.irr(cf_arr)
                if v is None or v != v:
                    return None
                if not (-0.2 <= v <= 3.0):
                    return None
                return float(v)
            except Exception:
                return None

        npv_quan_pre   = excel_npv(cf_quan_pretax)
        npv_quan_after = excel_npv(cf_quan_aftertax)
        npv_zibj_pre   = excel_npv(cf_zibj_pretax)
        npv_zibj_after = excel_npv(cf_zibj_aftertax)

        irr_quan_pre   = safe_irr(cf_quan_pretax)
        irr_quan_after = safe_irr(cf_quan_aftertax)
        irr_zibj_pre   = safe_irr(cf_zibj_pretax)
        irr_zibj_after = safe_irr(cf_zibj_aftertax)

        # PB:
        #   simple 模式: COUNTIF(H..V累计<0) + SUM(转正小数) + 建设期
        #   twostage_at_year10 (20y-YES):
        #     IF(前10年负值数 < 10,
        #        前10年负值数 + 建设期 + SUM(前10年转正小数),
        #        10 + 后10年负值数 + 建设期 + SUM(后10年转正小数))
        #   转正小数 = IF(prev×this > 0, 0, IF(current_CF > 0, -prev/CF, 0))
        #   (20y-YES 用此, simple 模式无 current_CF>0 检查)
        def calc_fraction(prev, this, cf_t, check_positive_cf=False):
            if prev * this > 0:
                return 0.0
            if check_positive_cf and cf_t <= 0:
                return 0.0
            if cf_t == 0:
                return 0.0
            return -prev / cf_t

        # H34 = 建设期利息净率 = construction_loan_rate / (1 + construction_loan_vat)
        H34 = inp.construction_loan_rate / (1 + inp.construction_loan_vat)
        H35 = inp.construction_years

        def payback(cum_arr, yearly_arr, is_pretax):
            """is_pretax=True 时 twostage 模式第一段用 H34 offset; 否则 H35"""
            style = self.mode.payback_style
            if style == 'twostage':
                # 分界点 = replace_year - 1 (15-YES: 7, 20-YES: 10)
                split = self.mode.replace_year - 1
                offset_first = H34 if is_pretax else H35
                # 第一段 t = 1..split, 第二段 t = (split+1)..N
                count_neg_first = sum(1 for t in range(1, split + 1) if cum_arr[t] < 0)
                count_neg_second = sum(1 for t in range(split + 1, T) if cum_arr[t] < 0)
                fract_first = sum(
                    calc_fraction(cum_arr[t-1], cum_arr[t], yearly_arr[t],
                                  check_positive_cf=True)
                    for t in range(1, split + 1)
                )
                fract_second = sum(
                    calc_fraction(cum_arr[t-1], cum_arr[t], yearly_arr[t],
                                  check_positive_cf=True)
                    for t in range(split + 1, T)
                )
                if count_neg_first < split:
                    return count_neg_first + offset_first + fract_first
                else:
                    return split + count_neg_second + H35 + fract_second
            else:
                # simple (10y, 15-NO): 无 CF>0 检查
                count_neg = sum(1 for t in range(1, T) if cum_arr[t] < 0)
                fract = sum(
                    calc_fraction(cum_arr[t-1], cum_arr[t], yearly_arr[t],
                                  check_positive_cf=False)
                    for t in range(1, T)
                )
                return count_neg + fract + H35

        pb_quan_pre   = payback(cf_quan_cum_pretax,   cf_quan_pretax,   is_pretax=True)
        pb_quan_after = payback(cf_quan_cum_aftertax, cf_quan_aftertax, is_pretax=False)
        pb_zibj_pre   = payback(cf_zibj_cum_pretax,   cf_zibj_pretax,   is_pretax=True)
        pb_zibj_after = payback(cf_zibj_cum_aftertax, cf_zibj_aftertax, is_pretax=False)

        indicators = {
            'NPV_quan_pre':   npv_quan_pre,
            'NPV_quan_after': npv_quan_after,
            'NPV_zibj_pre':   npv_zibj_pre,
            'NPV_zibj_after': npv_zibj_after,
            'IRR_quan_pre':   irr_quan_pre,
            'IRR_quan_after': irr_quan_after,
            'IRR_zibj_pre':   irr_zibj_pre,
            'IRR_zibj_after': irr_zibj_after,
            'PB_quan_pre':    pb_quan_pre,
            'PB_quan_after':  pb_quan_after,
            'PB_zibj_pre':    pb_zibj_pre,
            'PB_zibj_after':  pb_zibj_after,
        }

        return dict(
            cf_op_inflow=cf_op_inflow,
            cf_op_outflow_zibj=cf_op_outflow_zibj,
            cf_op_outflow_quan=cf_op_outflow_quan,
            cf_op_net=cf_op_net,
            cf_inv_inflow=cf_inv_inflow,
            cf_inv_outflow=cf_inv_outflow,
            cf_inv_net=cf_inv_net,
            cf_fin_net=cf_fin_net,
            cf_zibj_pretax=cf_zibj_pretax,
            cf_zibj_aftertax=cf_zibj_aftertax,
            cf_zibj_cum_pretax=cf_zibj_cum_pretax,
            cf_zibj_cum_aftertax=cf_zibj_cum_aftertax,
            cf_quan_pretax=cf_quan_pretax,
            cf_quan_aftertax=cf_quan_aftertax,
            cf_quan_cum_pretax=cf_quan_cum_pretax,
            cf_quan_cum_aftertax=cf_quan_cum_aftertax,
            indicators=indicators,
        )

    # ────────────────────────────────────────────────────
    # 入口
    # ────────────────────────────────────────────────────
    def calc(self) -> CashflowResult:
        s1 = self._phase1_decay()
        s2 = self._phase2_revenue(s1)
        s3 = self._phase3_investment(s1)
        s4 = self._phase4_opex_finance(s3)
        s5 = self._phase5_tax_pl(s2, s3, s4)
        s6 = self._phase6_cashflow_indicators(s2, s3, s4, s5)
        return CashflowResult(
            **s1, **s2, **s3, **s4, **s5, **s6,
        )


# ════════════════════════════════════════════════════════════
# 顶层 API
# ════════════════════════════════════════════════════════════
def calc_one(inputs: FinanceInputs, mode_key: str = '15y-NO') -> CashflowResult:
    mode = ALL_MODES[mode_key]
    return FinanceEngine(inputs, mode).calc()
