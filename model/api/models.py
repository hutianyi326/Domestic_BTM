# -*- coding: utf-8 -*-
"""api/models.py — pydantic schemas (req/resp)"""
from typing import Optional, Literal, Any
from pydantic import BaseModel, Field, model_validator


# ══════════════════════════════════════════════════════════════
class ScenarioCfg(BaseModel):
    key:           str = Field(..., description='A / B / 自定义')
    name:          Optional[str] = None
    threshold:     float = 0.0
    block_curt:    bool  = False
    daily_lp_mode: bool  = False
    daily_one_cycle: bool = False
    forbid_simul:  bool  = False


class SizingCfg(BaseModel):
    dur:          float = 2.0
    DOD:          float = 0.90
    K26:          float = 0.70
    chg_eff:      float = 0.92
    dis_eff:      float = 0.92
    capture:      float = 0.90
    share:        float = 0.90
    # cap_grid 单位 MWh, 支持小数 (例如 6.25 MWh 标准柜).
    # list[float] 向后兼容: 老调用方传 [60, 80, 100] 仍可, 新调用方可传 [6.25, 12.5, ...]
    cap_grid:     list[float] = [60, 80, 100, 120, 150, 180, 200, 240, 300, 360]
    phase2_range: int = 5
    # phase2 加密步长 MWh. 0 = 自动 (取网格最小间隔). >0 = 显式细化步长
    #   默认网格 [60,80,...] 间隔 20 → 自动步长 20 (看着不够细); 想细化设 5/6.25/10
    phase2_step: float = 0.0
    lp_solver:    Literal['cbc', 'highs'] = 'cbc'   # 'highs' MILP/365日LP 加速 1.8×
    misc_fee:     float = 0.0   # 杂费 元/kWh (按放电量) — 独储用, 风储一体默认 0
    capacity_revenue_yr: float = 0.0   # 容量电价 元/年 (补贴, 加项) — 独储用
    standalone_mode: bool = False      # 独储模式: 把 sell_ess<0 替换为 sell_pv (电网随时收)
    # 独储: 上下网电价**数据集** (xlsx 文件名, 取该 xlsx 的 '储能售电价' 列覆盖主数据集对应价格)
    # None = 用主数据集自己的默认 (充=售电价 / 放=储能售电价 if exists)
    chg_price_dataset: Optional[str] = None   # 充电价: 另一个 xlsx, 取 chg_price_col 列(该表有这列时), 否则"储能售电价"列; 按时间戳对齐(粗→细摊开, 交集外截掉, 交集内缺价报错) 2026-11-24
    dis_price_dataset: Optional[str] = None   # 放电价: 同上取 dis_price_col 或"储能售电价"; 主数据的 −1 禁放标记照样生效
    # 高级: 直接指定主数据集中的列名 (通常不用)
    chg_price_col: Optional[str] = None
    dis_price_col: Optional[str] = None

    # ── 充电通道开关 (光储一体 / 独储) ──
    allow_chg_curt: bool = True   # 允许"充弃电" (chg_c). False = LP 该通道恒 0
    allow_chg_nonc: bool = True   # 允许"充转移电" (chg_n). False = LP 该通道恒 0
    # 弃电价差下限 (元/kWh): chg_c 虚拟成本. 0 = 弃电免费充无门槛 (老行为).
    #   >0 → 仅当 η_rt×放电价 ≥ 此值才充弃电 (避免弃电填满挤掉更值钱循环)
    curt_threshold: float = 0.0
    # ── 场站厂用电两个口径选项 (数据里填了 负荷(kW)+购电价 才生效, 默认都关) ──
    #   都关 = 全时段把厂用电当可优化负荷 (弃电/实发/储能/买网电 按经济性选)
    aux_only_when_no_gen: bool = False   # True = 风光有出力的时段不计厂用电(认为场站自供)
    aux_force_storage:    bool = False   # True = 风光不发电的时段厂用电强制场内供(储能兜底),
                                         #        供不上的量在结果里单列, 不会让求解失败
    # 时间步长 (h). None = 从数据自动检测 (8760 行/年 → 1.0, 35040 行/年 → 0.25).
    # 也可显式传 1.0 / 0.5 / 0.25. 数据列名 / 行数不限, 只看 datetime.normalize().nunique().
    dt_hours:       Optional[float] = None
    # 注: 风光储一体并网上限 (风光实发 + dis ≤ 1.1 × max(实发)) 已内置默认开启,
    # 无 API 字段, 客户端无需关心. 独储模式自动忽略.

    # ── 时段禁充/禁放 (用价格覆盖实现, 不动 LP) ──
    # None / 全 24 小时 = 不限制. 列出的小时之外: 充电价 +999 / 放电价 -1
    allowed_charge_hours:    Optional[list[int]] = None    # 允许充电的小时 (0-23 子集)
    allowed_discharge_hours: Optional[list[int]] = None    # 允许放电的小时

    # ── 充放最小间隔 (MILP 开关, 默认关) ──
    min_chg_dis_gap_h: int = 0   # 0=不约束 (纯 LP); >0=MILP, 充放动作必须间隔 ≥ N 小时

    # ── 一次性合规/行政成本 (可选, 默认关) ──
    #   行业通用: 储能功率 > 场站额定 × 比例(默认5%) 时一次性计列一笔固定成本。
    #   判据看【功率】且【严格大于】(P 恰好等于触发点不计)。
    #   三项都给全才生效; 计入总造价并反映到 CAPEX 列与 NPV/IRR/回收期。
    compliance_fee_wan:       float = 0.0    # 一次性合规成本 万元, 0=不计
    compliance_trigger_ratio: float = 0.05   # 触发比例 (储能功率 / 场站额定)
    station_cap_mw:  Optional[float] = None  # 场站额定容量 MW (触发判据基数)


class FinanceCfg(BaseModel):
    template_file: Optional[str] = None    # data/ 下文件名; None = 自动
    curt_rate:     float = 0.20
    capex_targets: list[int] = [8, 10, 15]
    engine:        Literal['python'] = 'python'
    # 唯一引擎: finance_py, 与 Excel 模板 0 误差对齐 (1483 样本验证), 快 1500×.
    # Excel/LibreOffice 引擎评估过, Mac 上 TCC/Office 授权 + 部署沙盒限制导致不实用, 已砍掉.
    mode:          Literal['v342', '10y', '15y-NO', '15y-YES', '20y-YES'] = 'v342'
    # v342 = V3.4.2 经评标准 (src/finance_v342.py, 20 年·第 11 年换直流侧, 2026-10-28 起默认);
    #   其余 4 个是老经评模板 (finance_py)。

    # ── 经评边界条件 (None = 用所选引擎的默认值) ──
    # 税率
    income_tax_rate:     Optional[float] = None   # 0.25
    surcharge_rate:      Optional[float] = None   # 0.10 (VAT × 10%)
    vat_main:            Optional[float] = None   # 0.13 主设备/电池
    vat_opex:            Optional[float] = None   # 0.06 运维
    # 折现 + 项目
    discount_rate:       Optional[float] = None   # 0.06
    annual_operating_days: Optional[float] = None # 330
    # 融资
    loan_ratio:          Optional[float] = None   # 0.80
    loan_years:          Optional[int]   = None   # 10
    loan_rate:           Optional[float] = None   # 0.05
    construction_years:  Optional[float] = None   # 0.25
    # 运维
    opex_total_per_wh:   Optional[float] = None   # 0.01
    opex_labor_per_wh:   Optional[float] = None   # 0.014
    opex_growth:         Optional[float] = None   # 0.01
    opex_insurance_rate: Optional[float] = None   # 0.0015 (v342 不用: 保险已含在 0.006 元/Wh 运维里)

    # ── 仅 v342 (V3.4.2) ── 上面 14 个里 v342 认: 税率/折现/运营天数/融资比例·年限·利率/建设期/opex_total_per_wh(=运维)/增长;
    #   v342 默认: 折现 0.04, 运营天数 330, 融资 0.9474 / 10 年(含建设期) / 3.5%, 建设期 0.5, 运维 0.006, 增长 0.01
    availability:             Optional[float] = None  # 设备可利用率 0.99
    opex_out_warranty_per_wh: Optional[float] = None  # 质保期外加收运维 元/Wh 0.003
    warranty_years:           Optional[int]   = None  # 质保年限 5
    grace_quarters:           Optional[int]   = None  # 融资租赁宽限期(季度) 3
    replace_price:            Optional[float] = None  # 第 11 年换直流侧单价 元/Wh 0.20
    revenue_vat:              Optional[float] = None  # 可衰减收入增值税; 不传 = 独储 0.13 / 风光储 0.06
    other_income_yr1_wan:     Optional[float] = None  # 调频/调峰等其他收入 首年 万元 (增值税 13%)
    other_income_growth:      Optional[float] = None  # 其他收入年变化率, 如 -0.10
    other_income_wan:         Optional[list[float]] = None  # 或直接给逐年(第 1..20 年)万元, 优先于上两项


# ── 提交 ──
class JobSubmit(BaseModel):
    dataset:   str = Field(..., description='data/ 下的标准数据 xlsx 文件名')
    project:   Optional[str] = None
    sizing:    SizingCfg = SizingCfg()
    scenarios: list[ScenarioCfg] = []      # 留空 = A+B 默认
    finance:   FinanceCfg = FinanceCfg()
    # 光储一体投资 (2026-10-29, 风光储一体才生效): 给了就把光伏经评(可研口径)和储能合在一张现金流,
    #   按光储一体全投资税后 NPV(6%) 推荐储能容量, 并出 docx 经评报告。数据文件的 出力 = 光伏实发(已扣弃电)。键:
    #   pv_dc_kw / pv_ac_kw, pv_capex_per_w(元/W, 直流), degr_first(0.01) / degr_annual(0.004),
    #   mech_price / mech_ref_price / mech_ratio(0.8) / mech_years(10) — 机制电价补差 = 比例 × (机制价 − 参考结算均价),
    #   post_mech_factor(1.0): 机制期满后光伏、储能市场收入 × 此系数 (0.8 = 打八折; 期满后补差停发, 储能那份也停),
    #   mech_to_storage(bool): 储能多上网的电是否也拿补差(限电严重、光伏填不满机制电量时为 True),
    #   可选 land_rent_wan / staff / equity_ratio / loan_rate / loan_years / vat_credit_ratio,
    #   project_title(报告标题用的正式项目名)。见 src/pv_integrated.py
    #   pv_cost_span / st_cost_span(0 / 0.05 / 0.10 / 0.15): 光伏(元/W)、储能(元/Wh, 以 K26 为中心)造价区间 基准 ± span,
    #   步长 0.05; 每组造价反求 6% 最低机制电价并出「前线报价速查」(xlsx 页 + docx 一节)。缺省 0 = 只算基准造价。见 src/pv_quote_grid.py
    #   storage_mode: custom25_y13_dc(缺省, 运营 25 年·第 13 个运营年换整个直流侧) / legacy20_y11_dc(原 20 年·第 11 年换);
    #   25 年模式可选 storage_replace_price(元/Wh, 0.20) / storage_replace_downtime_days(0) / storage_soh_tail(第11~13年末保持率3个小数, 缺省自动延伸)。见 src/storage_lifecycle.py
    pv:        Optional[dict] = None


# ── 状态/结果 ──
class JobStatus(BaseModel):
    job_id:     str
    status:     Literal['queued', 'running', 'done', 'error', 'cancelled']
    progress:   dict[str, Any] = {}        # 最新 [PROGRESS] 行解析结果
    created_at: str
    started_at: Optional[str] = None
    ended_at:   Optional[str] = None
    error:      Optional[str] = None
    files:      list[str] = []
    result_json: Optional[str] = None


class DatasetInfo(BaseModel):
    name:       str
    size_kb:    int
    mtime:      str


class MPCAction(BaseModel):
    chg_kw: float = Field(0.0, ge=0)
    dis_kw: float = Field(0.0, ge=0)


class MPCStorageParams(BaseModel):
    cap_kwh:    float = Field(..., gt=0)
    p_rated_kw: float = Field(..., gt=0)
    DOD:        float = Field(0.95, gt=0, le=1)
    CHG_EFF:    float = Field(0.92, gt=0, le=1)
    DIS_EFF:    float = Field(0.92, gt=0, le=1)
    dt_hours:   float = Field(0.25, gt=0, le=1)
    # 价差门槛 (元/kWh): LP 选 chg_n>0 ⇔ η_rt × 放电价 − 节点价 > threshold
    #   主项目 A 情景=0, B 情景=0.20. chg_n 付门槛, 弃电免费充 chg_c 不付.
    threshold:  float = Field(0.0, ge=0)
    # 同一 slot 禁止同时充放 (MILP 互斥). 默认 True 与主项目对齐.
    #   线性套利下本就不会同时充放, 大回测可设 False 提速 (结果一致).
    forbid_simul: bool = True
    # 弃电价差下限 (元/kWh): chg_c 虚拟成本. 0 = 弃电免费充无门槛.
    #   >0 → 仅当 η_rt×放电价 ≥ 此值才充弃电
    curt_threshold: float = Field(0.0, ge=0)


class MPCStepReq(BaseModel):
    """单步 MPC 请求 — SCADA 每 15min 调一次, 同步 <1s."""
    soc_now_kwh:          float = Field(..., ge=0)
    t_now_in_day:         int   = Field(..., ge=0)        # 0..slots_per_day-1
    committed_queue:      list[MPCAction]                  # 长度必须 = decision_lag
    daily_dis_so_far_kwh: float = Field(0.0, ge=0)
    price_forecast:       list[float]                      # 元/kWh
    storage_params:       MPCStorageParams
    decision_lag:         int = Field(3, ge=0, le=8)


class MPCTentativePlan(BaseModel):
    slots:   list[int]
    chg_kw:  list[float]
    dis_kw:  list[float]
    soc_kwh: list[float]


class MPCStepResp(BaseModel):
    next_action:       MPCAction
    projected_soc_kwh: float
    tentative_plan:    MPCTentativePlan
    expected_revenue:  float
    lp_status:         str
    solve_ms:          int


class MPCBacktestReq(BaseModel):
    """异步多日回测请求, 走 /jobs 队列.

    两种数据 schema 兼容:
      legacy_daily (默认, 老调用方完全不变):
        predictions_csv 单 CSV (date,slot,price_pred,price_real,price_l1,...)
        每天独立 96 slot LP, daily_one_cycle 每天独立.
      v2 跨天连续 (mode = 'pure_da' / 'da_intraday' / 'all_v2'):
        3 个 CSV: real_prices_csv + da_forecasts_csv + (intraday_forecasts_csv)
        SoC 跨天严格传递, 自动报 Oracle 上限 + Oracle-Global.
        日前 LP horizon = 192 slot (D+1 + D+2), 只 commit 前 96.
    """
    mode: Literal['legacy_daily', 'pure_da', 'da_intraday', 'all_v2'] = 'legacy_daily'
    # ── legacy_daily 路径用 ──
    predictions_csv:   Optional[str] = None
    strategies:        list[Literal['oracle','day_ahead','mpc']] = ['oracle','day_ahead','mpc']
    # ── v2 路径用 ──
    real_prices_csv:        Optional[str] = None
    da_forecasts_csv:       Optional[str] = None
    intraday_forecasts_csv: Optional[str] = None
    intraday_horizon_slots: int = 8        # 日内预出清前瞻 (15min ×8 = 2h)
    # 光储一体模式 (2026-06 新增): True = 复刻主项目 Mode A 语义
    #   - 需要 real_prices_csv 含 curt_kw + pv_actual_kw 列
    #   - LP 自动开 allow_chg_curt (chg_c 蹭弃电免费) + block_during_curt (弃电禁放)
    #   - oracle_global + 所有 v2 策略均设 daily_one_cycle=False (Mode A 上限)
    # 默认 False, 老调用方零影响
    pv_storage_integrated:  bool = False
    # ── 通用 ──
    price_unit:        Literal['yuan_per_kwh', 'yuan_per_mwh'] = 'yuan_per_kwh'
    start_date:        Optional[str] = None
    end_date:          Optional[str] = None
    storage_params:    MPCStorageParams
    decision_lag:      int = 3              # = 3 slot = 45 min (覆盖"40 min 硬约束")


class HealthResp(BaseModel):
    mode:        str
    queue_size:  int
    running:     Optional[str] = None
    excel_ok:    bool = True


# ══════════════════════════════════════════════════════════════
# 纯经评 quick endpoint: 跳过 LP, 直接给 finance_py 喂 5 + 14 参数
# ══════════════════════════════════════════════════════════════
class FinanceQuickReq(BaseModel):
    """纯经评请求 — 用户在 GUI 上输 F首年/容量/功率/循环, 跳过 LP."""
    # ── LP 提供的 5 个核心 ──
    F_yr0:         float = Field(..., description='首年 F 折算收益, 单位: 元')
    cycles_per_yr: float = Field(..., description='年循环次数')
    cap_kwh:       float = Field(..., description='储能容量 kWh')
    p_kw:          float = Field(..., description='额定功率 kW')
    K26:           float = Field(..., description='总造价 元/Wh')

    # ── 模式 ── v342 = V3.4.2 经评标准 (finance_v342); 其余 4 个老模板 (finance_py)
    mode: Literal['v342', '10y', '15y-NO', '15y-YES', '20y-YES'] = '15y-NO'
    cap_comp_yuan: Optional[float] = Field(None, description='仅 v342: F 里含的容量电价 元/年, 拆出来单列(不衰减)')

    # ── 14 经评边界条件 (None = 所选引擎默认; v342 认其中语义一致的, 见 FinanceCfg) ──
    income_tax_rate:       Optional[float] = None
    surcharge_rate:        Optional[float] = None
    vat_main:              Optional[float] = None
    vat_opex:              Optional[float] = None
    discount_rate:         Optional[float] = None
    annual_operating_days: Optional[float] = None
    loan_ratio:            Optional[float] = None
    loan_years:            Optional[int]   = None
    loan_rate:             Optional[float] = None
    construction_years:    Optional[float] = None
    opex_total_per_wh:     Optional[float] = None
    opex_labor_per_wh:     Optional[float] = None
    opex_growth:           Optional[float] = None
    opex_insurance_rate:   Optional[float] = None
    # ── 仅 v342 ── (含义同 FinanceCfg)
    availability:             Optional[float] = None
    opex_out_warranty_per_wh: Optional[float] = None
    warranty_years:           Optional[int]   = None
    grace_quarters:           Optional[int]   = None
    replace_price:            Optional[float] = None
    revenue_vat:              Optional[float] = None
    other_income_yr1_wan:     Optional[float] = None
    other_income_growth:      Optional[float] = None
    other_income_wan:         Optional[list[float]] = None


# ══════════════════════════════════════════════════════════════
# 绿电直连 (1192/650 号文) — 定容 + 一口价反求
# ══════════════════════════════════════════════════════════════
class GreenDirectCfg(BaseModel):
    """绿电直连定容请求体. 跟工具包 config dict 几乎 1:1, 字段命名沿用."""
    # ── 必填 ──
    project_name:   str
    province:       str
    city:           str
    monthly_kwh:    Optional[list[float]] = Field(None, description='12 个月用电量 (kWh)')
    load_8760:      Optional[list[float]] = Field(None, description='8760 小时用电曲线 (kW)')
    standard_input_file: Optional[str] = Field(None, description='标准输入 CSV 文件名')
    peak_load_kw:   float
    transformer_kva: float
    pv_max_kw:      float
    wind_max_kw:    float = 0       # 0 = 不上风电 (默认), >0 = 解锁
    batt_max_kwh:   Optional[float] = None   # None = 不限
    batt_duration_h: float = 4.0

    # ── 位置 (可选, 不给从省市表查) ──
    latitude:       Optional[float] = None
    longitude:      Optional[float] = None

    # ── 数据源 (xlsx/csv 文件名, 在 data/ 下; 留空 = ninja API / 默认) ──
    pv_data_file:    Optional[str] = None   # 8760h CF CSV/xlsx
    wind_data_file:  Optional[str] = None
    lt_price_file:   Optional[str] = None   # 12×24 中长期价格矩阵
    spot_price_file: Optional[str] = None   # 现货逐时

    # ── ninja API (pv_data_file 留空时启用) ──
    ninja_api_token:    Optional[str] = None
    ninja_year:         int = 2019
    ninja_tilt:         float = 35
    ninja_azim:         float = 180
    ninja_system_loss:  float = 0.10
    pv_target_hours:    float = 1350

    # ── 储能技术参数 ──
    storage_eff: float = 0.92
    dod:         float = 0.95

    # ── 价格 / 费率 (1192号文) ──
    line_loss_rate:  float = 0.0164
    td_volumetric:   float = 0.15
    cap_demand_rate: float = 21.6      # 元/kW/月
    sys_op_fee:      float = 0.035
    gov_surcharge:   float = 0.028
    avg_lt_proxy:    Optional[float] = None
    avg_spot:        Optional[float] = None
    avg_load_factor: float = 0.5

    # ── 经济参数 ──
    pv_cost_per_kw:        float = 2800
    storage_cost_per_kwh:  float = 700
    wind_cost_per_kw:      float = 6000
    om_rate:               float = 0.02
    discount_rate:         float = 0.06
    project_years:         int = 15
    pv_life_years:         int = 20
    batt_life_years:       int = 12

    # ── 政策约束 (1192/650 号文) ──
    absorption_ratio: float = 0.60
    green_ratio:      float = 0.30
    export_limit:     float = 0.20

    # ── 合同 anchor points (4 个) ──
    anchor_points: Optional[dict] = None    # 不传用默认 4 种
    refusal_margin: float = 0.001

    # ── 模式开关 ──
    optimize_cap_demand: bool = True       # 申报需量进 LP objective (新)
    pv_fixed_kw:    Optional[float] = None   # 锁光伏装机 (kW). 给值 = 仿真模式 (跟小程序对标用)
    batt_fixed_kwh: Optional[float] = None   # 锁储能容量 (kWh)
    wind_fixed_kw:  Optional[float] = None   # 锁风电装机 (kW). 0=禁风, >0=固定, None=LP 自由
    pv_min_kw:      Optional[float] = None   # 光伏装机下限 (kW)
    batt_min_kwh:   Optional[float] = None   # 储能装机下限 (kWh)
    wind_min_kw:    Optional[float] = None   # 风电装机下限 (kW)

    # ── 性能开关 (2026-05-20 加) ──
    quick_mode:       bool = True          # True = 跳过 mode B 售电合同 (4 合同 × 2 方案=8 LP), 仅跑 mode A 业主自投 (2 LP). 默认 True, 12 秒内出结果
    max_parallel_lp:  int  = 4             # 多 LP 进程并行数, CPU >= 该数, IPM 算法已开

    @model_validator(mode='after')
    def validate_load_sources(self) -> 'GreenDirectCfg':
        if not self.monthly_kwh and not self.load_8760 and not self.standard_input_file:
            raise ValueError("至少提供 monthly_kwh, load_8760, 或 standard_input_file 之一")
        return self


class QuoteBackReq(GreenDirectCfg):
    """一口价反求请求体 (继承所有定容字段, 加反求专属参数)."""
    target_irr_pct: float = 8.0          # 目标售电方 IRR (%)
    user_price_cap: Optional[float] = None  # 双约束: 用户综合电价上限 (元/kWh), None = 单约束
    p_sell_lo:     float = 0.20          # 二分下界 (元/kWh)
    p_sell_hi:     float = 0.80          # 二分上界
    tol_irr_pct:   float = 0.05          # 收敛容差 (IRR 绝对差 %)
    max_iter:      int = 15


# ══════════════════════════════════════════════════════════════
# 绿电直连 · 标准输入 (单 xlsx 自包含: 时序 + 参数表)
#   正向: 给绿电直供价(逐时) → 最优容量配比
#   反向: 给容量配比 → 反求绿电直供价 (卡 IRR/回收期)
# ══════════════════════════════════════════════════════════════
class StandardSizingReq(BaseModel):
    """标准输入 · 正向定容. xlsx 自带 时序 + 风/光/储 上下界 + 费用 + 650 约束 + 经评."""
    standard_input_file: str = Field(..., description='data/ 下标准输入 xlsx 文件名')
    project_name: Optional[str] = '标准绿电直连'
    # 政策约束覆盖 (None = 用 xlsx 参数表里的值)
    target_green_ratio:  Optional[float] = None   # 650: 自发自用占负荷 ≥
    absorption_ratio:    Optional[float] = None   # 650: 自发自用占发电 ≥
    export_limit_ratio:  Optional[float] = None   # 650: 上网占发电 ≤


class StandardPriceReq(BaseModel):
    """标准输入 · 反向反求绿电直供价 (给容量配比, 卡 IRR/回收期)."""
    standard_input_file: str = Field(..., description='data/ 下标准输入 xlsx 文件名')
    project_name: Optional[str] = '标准绿电直连反求'
    # 锁定容量配比 (kW / kWh). None = 用 xlsx 参数表的"上限"作给定配比
    fixed_caps: Optional[dict] = Field(None, description="{'wind':kW,'pv':kW,'batt':kWh}")
    # 目标档: [[type,val],...]; type='irr'(%) | 'pb'(年). None = IRR8/IRR10/PB10 三档
    targets: Optional[list] = None


class StandardJointReq(BaseModel):
    """标准输入 · 联合求解 (容量自由 + 卡 IRR/回收期 → 同时出最优配比 + 绿电直供价).

    无目标时容量+价格联合优化无界(价可无限抬高); 卡 IRR/PB 后价被锁成容量的函数,
    问题 well-posed. 二分搜价, 每价下 LP 自由优化容量, 命中目标 → 该价是"达标最低价",
    对应容量是该价位最优配比.
    """
    standard_input_file: str = Field(..., description='data/ 下标准输入 xlsx 文件名')
    project_name: Optional[str] = '标准绿电直连联合'
    # 容量上下界. None = 用 xlsx 参数表的上下界 (容量自由)
    caps_bounds: Optional[dict] = Field(None, description="{'wind':{'min','max'},'pv':...,'batt':...}")
    # 目标档: [[type,val],...]; type='irr'(%) | 'pb'(年). None = IRR8/IRR10/PB10 三档
    targets: Optional[list] = None


class StandardSelfInvestReq(BaseModel):
    """标准输入 · 业主自投·自发自用降本 (取代 IRR 联合反求).

    无绿电结算; 目标 = 最小化 [下网电成本 + 容量电费 + 新建电源年化 − 余电上网].
    产出: 最优容量 + 调度 + 等效电价(基线/自投后/降幅) + 新建电源后税经济性.
    其余政策约束(消纳/上网上限/渗透) 与绿电直供模式共用, 不变.
    """
    standard_input_file: str = Field(..., description='data/ 下标准输入 xlsx 文件名')
    project_name: Optional[str] = '业主自投降本'
    # 政策约束覆盖 (None = 用 xlsx 参数表里的值)
    target_green_ratio:  Optional[float] = None
    absorption_ratio:    Optional[float] = None
    export_limit_ratio:  Optional[float] = None
    # 卡回收期定容: 给定(如 10)→ 二分储能配比使全投资后税回收期=此值(精到0.1MWh);
    # None → 按后税成本最优定容
    target_payback:      Optional[float] = Field(None, description='目标全投资后税回收期(年), 如 10')
    # 经评模块边界条件 (造价/融资/运维/降申报需量/交直流分开定容/省份平均负荷率等)。
    # 与 standard-size-reverse 共用同一套键, 见 run_size_reverse._apply_finance_cfg。键包括:
    #   换电(对齐储能, 资本化+折旧抵税): cell_replace_frac + cell_replace_year(0=不换) +
    #     batt_replace_deprec_years(新电池折旧年限, 0=自动取剩余年限); irr_basis='equity'|'quan'
    #   结算制式(三选一, 互斥): single_tariff(bool,单一制,删容量电费) /
    #     legacy_two_part_tariff(bool,传统两部制,自发自用也缴电量电费) / 都不传=新两部制(默认)
    #   到户电价组成(元/kWh): retail_energy_price/td_price/gov_fund/sys_op_fee/line_loss
    #   平均负荷率: AVG_LOAD_FACTOR (1192号文容量电费固定部分用, 默认0.5)
    finance:              Optional[dict] = None


class StandardSizeReverseReq(BaseModel):
    """绿电直供(风光储一体) · 定容 → 反求三档直供电价 流水线.

    默认【区间模式】: 一次储能扫描 → 双边际阈值带出容量区间, 两端各反求直供电价(卡资本金IRR 6/7/8%).
      下端 = 紧阈值(marginal_threshold, 默认4.0e-5) 边际首次跌破(小储能);
      上端 = 松阈值(marginal_threshold_loose, 默认3.75e-5) 边际首次跌破(大储能).
    fixed_caps 给定时【指定容量模式】: 跳过定容, 单点反价.
    收入 = 余电上网(节点价) + 直供电价×绿电直供量(含储能保供).
    """
    standard_input_file: str = Field(..., description='data/ 下标准输入 xlsx 文件名')
    project_name: Optional[str] = '绿电直供_定容反价'
    # 目标档: [[type,val],...]. None = irr_equity 6/7/8 三档. type 取值:
    #   'irr_equity'  — 目标后税IRR(%), 反求绿电直供价(口径由 finance.irr_basis 定: 资本金/全投资)
    #   'price'       — 指定【绿电直供到户价】(元/kWh), 正向评估 IRR/回收期/NPV
    #   'price_blend' — 指定【用户综合到户电价】(元/kWh, 绿电直供+网购电按电量加权), 反解绿电直供价
    #                   后评估经济性。业主/招标常按此口径给上限。
    #                   反解式: 绿电到户价 = (综合价×年用电量 − 网购到户价×网购电量) / 绿电直供电量
    #                   若目标低于"绿电免费"时的理论下限, 该档返回 error 并给出下限值。
    targets: Optional[list] = None
    target_green_ratio:  Optional[float] = None
    absorption_ratio:    Optional[float] = None
    export_limit_ratio:  Optional[float] = None
    # 定容参数 (区间模式 · 双边际阈值带)
    marginal_threshold:        Optional[float] = None   # 紧阈值(下端), 默认 4.0e-5
    marginal_threshold_loose:  Optional[float] = None   # 松阈值(上端), 默认 3.75e-5
    # 指定容量模式: {'wind':kW, 'pv':kW, 'batt':kWh}; 给定即跳过自动定容
    fixed_caps:             Optional[dict] = None
    # 逐年模拟 (反价/现金流): 评价年限(默认=项目年限) + 发电年衰减率(0=不衰减)
    sim_years:          Optional[int] = None
    gen_degradation:    Optional[float] = None
    # 经评模块边界条件 (造价/融资/运维/衰减/利用小时/电芯更换)。键见 run_size_reverse._apply_finance_cfg:
    #   按价定容(2026-10-29): price_sizing={'price': 绿电直供到户价(元/kWh), 'metric': 'irr'|'npv'} —
    #     不走边际阈值区间, 储能扫描里取该价下 IRR/NPV 最高的容量(口径随 irr_basis); 给了 fixed_caps 时不起作用
    #   costw_per_w/costs_per_w/costb_per_wh, fixed_capex_wan, equity_ratio, loan_rate, sim_years,
    #   wind_om_per_kw/pv_om_per_kw, fixed_om_wan, extra_fixed_cost_wan,
    #   IRR目标口径: irr_basis='equity'(资本金,默认)|'quan'(全投资); 三档 targets 值锁在该口径后税IRR上
    #   换电(对齐储能, 资本化+折旧抵税): cell_replace_frac(占储能造价) + cell_replace_year(换电年,0=不换)
    #     + batt_replace_deprec_years(新电池折旧年限, 0=自动取剩余年限); 储能预设:15y-YES→(Y8,8) 20y-YES→(Y11,10)
    #   wind_degr/pv_degr, wind_hours/pv_hours
    #   结算制式(三选一, 互斥): single_tariff(bool,单一制,删容量电费) /
    #     legacy_two_part_tariff(bool,传统两部制,自发自用也缴电量电费) / 都不传=新两部制(默认)
    #   到户电价组成(元/kWh): retail_energy_price/td_price/gov_fund/sys_op_fee/line_loss
    #   平均负荷率: AVG_LOAD_FACTOR (1192号文容量电费固定部分用, 默认0.5)
    #   降申报需量: optimize_declared_demand/declared_demand_floor_ratio/demand_reduction_diminishing
    #   交直流分开定容: optimize_duration/costb_dc/costb_ac/duration_min_h/duration_max_h/duration_integer
    finance:            Optional[dict] = None


class FinanceQuickResp(BaseModel):
    mode:            str
    # 4 个 NPV (万元)
    NPV_quan_pre:    float
    NPV_quan_after:  float
    NPV_zibj_pre:    float
    NPV_zibj_after:  float
    # 4 个 IRR (小数, 不是 %)
    IRR_quan_pre:    Optional[float] = None
    IRR_quan_after:  Optional[float] = None
    IRR_zibj_pre:    Optional[float] = None
    IRR_zibj_after:  Optional[float] = None
    # 4 个 PB (年)
    PB_quan_pre:     Optional[float] = None
    PB_quan_after:   Optional[float] = None
    PB_zibj_pre:     Optional[float] = None
    PB_zibj_after:   Optional[float] = None


class KaoheSizingReq(BaseModel):
    """考核感知储能定容 (山东《电力并网运行管理实施细则》偏差考核减免纳入收益口径).

    与常规储能定容的区别: 收益 = 电能量套利 + 偏差考核减免。默认 joint 两阶段 LP —— 日前纯套利出
    储能申报曲线并锁死, 日内在申报已定前提下最大化 (套利 − 考核); zero 为不申报、减免优先。
    数据必须是 15min(一天96槽) 或 5min(一天288槽) 逐槽, 且比常规标准数据多两列:
      发电计划曲线(kW)  ← 考核基准曲线
      节点电价(元/kWh)  ← 裸节点价, 仅供 γ 判据(与结算价 售电价/购电价/储能售电价 不同)
    """
    data_file:    str = Field(..., description='data/ 下 15min 或 5min 标准数据 xlsx 文件名(常规储能标准数据即可)')
    incr_file:    Optional[str] = Field(None, description=
        '考核增量数据 xlsx (data/ 下相对路径, 网页上传落 kaohe_incr/)。只需含 '
        '日期/时/发电计划曲线(kW)/节点电价(元/kWh), 按 (日期,时) 逐槽左连接并进主数据。'
        '⚠️ 时间区间必须覆盖主数据: 主数据有而增量没有的槽会退回 t-2 代理曲线(口径不同), '
        '增量多出的槽被忽略 —— 多了无害、少了有害。未匹配比例见结果里的 merge_stat。'
        '主数据若已含这两列可不传。')
    project_name: Optional[str] = '考核感知定容'
    mode:         Optional[str] = Field('sizing', description="sizing(定容扫描) / dispatch(指定容量出调度底稿)")
    # dispatch 模式必填
    e_mwh:        Optional[float] = Field(None, description='dispatch: 储能容量 MWh')
    p_mw:         Optional[float] = Field(None, description='dispatch: 储能功率 MW')
    no_slot:      Optional[bool]  = Field(False, description='dispatch: 只出小时表, 不出逐槽表')
    skip_log:     Optional[bool]  = Field(False, description='sizing: 跳过最优点日度明细(省一次全年LP)')
    # 口径参数 (全部可选, 不传即用 src/kaohe/config.py 默认)。键名与 config.py 一致:
    #   场站: STATION_NAME/STATION_SITE/STATION_TYPE/STATION_CAP_KW/INJECT_CAP_KW/DATA_PERIOD
    #   LP:   THRESHOLD(套利价差门槛 元/kWh)/DOD/DAILY_ONE_CYCLE/
    #         BLOCK_BY_CURT(弃电量>0 也禁放, 默认关: 风电弃电数据不准; 储能售电价 -1 的时段一律不放电, 无开关)/
    #         ALLOW_CHG_NONC(False=只充弃电,风储口径; True=允许转移充电,光储口径)/EXEMPT_CURT/
    #         LP_MODE(joint 套利优先,默认 / zero 减免优先 / pure 对照 / god 理论上界)/LP_TIME_LIMIT
    #   考核: MECH_PRICE/MECH_RATIO/REF_PRICE/CM(留空由前三项算)/
    #         PLAN_NET_RATIO(计划曲线考核结算系数, 默认 0.30)/EXEMPT_DROP(资源骤降免考代理, 留空=结算系数<1 时关)/
    #         EXEMPT_MARKED(按数据「免考标记」列免考)/EXEMPT_ZERO_PLAN(计划为 0 且实发为负不考核)
    #   收益: CAPTURE_RATE(乘电能量套利)/KAOHE_CAPTURE_RATE(减免捕获率, 默认 0.8)/SHARE_RATIO
    #   造价: COST_PER_WH/FEE_WAN/FEE_TRIGGER_RATIO/FINANCE_MODE
    #   扫描: DUR_MAIN/CAPS_MAIN/POWER_FIXED_MW/HOURS_FIXED/PLATEAU_PCT
    # ⚠️ LP_SOLVER 不可覆盖: Stage1 纯套利高度退化, CBC 与 HiGHS 的减免差约 11%,
    #    属口径而非性能选项, 已钉死 highs。
    params:       Optional[dict] = None

from typing import Optional as _Opt, Literal as _Lit
from pydantic import BaseModel as _BM, Field as _F


class DatasetPrecheckReq(_BM):
    """/datasets/precheck 请求体 (2026-11-24: 原来是 dict, OpenAPI 里没有字段, gw/模型看不到参数)"""
    data_file: str = _F(..., description='data/ 下相对路径, 如 xx.xlsx 或 line_hub_xxx/xx.xlsx')
    station_cap_mw: _Opt[float] = _F(None, description='场站装机 MW (校核容量/利用小时/弃电口径用)')
    station_type: _Opt[_Lit['风电', '光伏']] = _F(None, description='风电 / 光伏; 不给按夜间出力推断')
    task: _Lit['storage', 'standalone', 'kaohe'] = _F('storage', description='storage=风光储一体 / standalone=独储 / kaohe=考核模拟')
    storage_p_mw: _Opt[float] = _F(None, description='储能功率 MW (与场站容量比对)')
    chg_price_dataset: _Opt[str] = _F(None, description='另给的充电价数据集; 给了就不把主数据售电价全 0 当 error')
    dis_price_dataset: _Opt[str] = _F(None, description='另给的放电价数据集; 同上')


class KaohePrecheckReq(_BM):
    """/kaohe/precheck 请求体"""
    data_file: str = _F(..., description='考核主数据 (data/ 下相对路径, 15min 标准数据)')
    incr_file: _Opt[str] = _F(None, description='增量数据 (kaohe_incr/xx.xlsx, 先用 POST /kaohe/datasets 上传), 算逐槽覆盖率')
    station_cap_mw: _Opt[float] = _F(None, description='场站装机 MW (附带一般输入校核)')
    station_type: _Opt[_Lit['风电', '光伏']] = None


class KaoheMpcSizingReq(_BM):
    """/kaohe/mpc_sizing 请求体 —— 考核定容 MPC 闭环版 (乳山 MPC 新规版 gapadjn 口径, 高唐三自 11-06 交付算法)。
    全部口径参数可选, 不给 = 高唐交付默认 (src/kaohe/mpc_sizing.py DEFAULTS)。"""
    data_file: str = _F(..., description='data/ 下相对路径: ① yzs 15 分钟标准数据(最好带 发电计划曲线(kW)/超短期预测功率(kW)/'
                                         '短期预测功率(kW), green /standardize 加 kaohe_cols=auto 产出) 或 ② 引擎原生表 '
                                         '(列 t/plan/act/price, MW 段末时标; xlsx/csv/parquet)')
    project_name: _Opt[str] = '考核定容MPC'
    rule: _Lit['new', 'old'] = _F('new', description='new=新规 非限电段全部免考(2026-10 起, 主口径); old=2026 年 1~9 月实际规则')
    sizes_mw: _Opt[list[float]] = _F(None, description='扫描储能功率 MW, 1~12 个; 默认 [5,10,15,20,30,40]')
    hours: _Opt[float] = _F(None, gt=0, le=8, description='储能时长 h, 默认 2')
    strategies: _Opt[list[_Lit['mpc', 'track']]] = _F(None, description='mpc=联合优化(默认); track=跟曲线对照(跑时翻倍)')
    station_cap_mw: _Opt[float] = _F(None, gt=0, description='场站额定 MW; 不给取数据 可用/实发 峰值')
    band_pct: _Opt[float] = _F(None, gt=0, lt=0.2, description='计划曲线允许偏差; 不给按装机分档 <100MW 3% / 100~1000MW 2% / ≥1000MW 1%')
    cm: _Opt[float] = _F(None, gt=0, description='考核单价 C_m 元/kWh, 默认 0.3236')
    plan_net_ratio: _Opt[float] = _F(None, ge=0, le=1, description='计划曲线考核结算系数, 默认 0.30')
    mech_price: _Opt[float] = _F(None, description='机制电价 元/kWh, 默认 0.3949')
    mech_ratio: _Opt[float] = _F(None, ge=0, le=1, description='机制电量比例, 默认 0.8')
    ref_price: _Opt[float] = _F(None, description='机制结算参考价 元/kWh, 默认 0.287018 (高唐)')
    mech_yuan_per_mwh: _Opt[float] = _F(None, description='直接给机制补差 元/MWh, 覆盖上面三项')
    fc: _Opt[bool] = _F(None, description='预测偏差考核(第三十四条)进目标与收益, 默认开; 数据无预测列时自动关')
    fc_weight: _Opt[_Lit['open', 'cap']] = _F(None, description='open=两项都按 C_m 边际(默认, 高唐); cap=按无储能是否顶到 8%/10% 定')
    ledger_fc_mwh: _Opt[dict[str, float]] = _F(None, description='全省台账 预测偏差考核电量 MWh/月, 如 {"2026-01":1692.2}; 用来逐月校准模型原始量, 并外推无预测月份')
    ledger_plan_mwh: _Opt[dict[str, float]] = _F(None, description='台账 计划曲线考核电量 MWh/月, 只做核对')
    no_fc_months: _Opt[list[str]] = _F(None, description='没有预测数据的月份 YYYY-MM; 不给自动判')
    capture_mpc: _Opt[list[float]] = _F(None, description='联合优化 [电能量, 考核减免] 捕获率, 默认 [0.85, 0.8]')
    capture_track: _Opt[list[float]] = _F(None, description='跟曲线 捕获率, 默认 [1.0, 1.0]')
    share: _Opt[float] = _F(None, gt=0, le=1, description='分成比例, 默认 1.0')
    cost_yuan_per_wh: _Opt[float] = _F(None, gt=0, description='储能造价 元/Wh, 默认 0.80')
    finance_mode: _Opt[_Lit['15y-NO', '15y-YES', '10y', '20y-YES', 'v342']] = _F(None, description='经评模式, 默认 15y-NO (高唐交付口径)')
    subsidy_yuan_per_mwh: _Opt[float] = _F(None, ge=0, description='补贴 元/MWh(按净上网), 给了另出含补贴 NPV/IRR; 高唐敏感性 205.1')
    threshold: _Opt[float] = _F(None, ge=0, description='转移充电价差门槛 元/kWh, 默认 0.10')
    curt_threshold: _Opt[float] = _F(None, ge=0, description='弃电价差下限 元/kWh, 默认 0.10')
    daily_one_cycle: _Opt[bool] = _F(None, description='每天 ≤1 等效循环, 默认关 (乳山口径, 年循环偏乐观)')
    workers: _Opt[int] = _F(None, ge=1, le=8, description='并行进程数, 默认 min(6, CPU−2)')
    # 2026-11-25: 《山东电网新能源发电能力优化试运行方案》(2026-10-10) 附件1《调整原则(试行)》出清预测下调
    compress_scenario: _Lit['不压降', '场景一', '场景二', '场景三', '场景四', '场景五', '场景六', '场景七'] = _F(
        '不压降', description='发电能力优化方案出清预测下调情景: 不压降=不计入(默认, 与 11-25 前结果相同); '
                           '场景一~七 见附件1 (场景五 θ0.1 α4 β1.5 γ2 = 乳山望海本地模型口径)。只影响调度与考核计算, 不另加收益项')
    compress_theta: _Opt[float] = _F(None, gt=0, lt=1, description='覆写 θ 欠发比例阈值 (需配合场景一~七)')
    compress_alpha: _Opt[int] = _F(None, ge=1, le=96, description='覆写 α 下调持续周期数 (15 分钟周期)')
    compress_beta: _Opt[float] = _F(None, gt=0, le=5, description='覆写 β 下调放大系数')
    compress_gamma: _Opt[int] = _F(None, ge=1, le=96, description='覆写 γ 恢复批数')
