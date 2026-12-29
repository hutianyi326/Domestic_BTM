from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

class PVConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    pv_ac_kw: float = Field(100000, gt=0)
    pv_dc_kw: float = Field(130000, gt=0)
    pv_capex_per_w: float = Field(2.8, gt=0, le=100)
    pv_vat_credit_ratio: float = Field(.1, ge=0, lt=1)
    degr_first: float = Field(.01, ge=0, lt=1)
    degr_annual: float = Field(.004, ge=0, lt=.04)
    mech_ref: float = Field(.11063, ge=0)
    mech_ratio: float = Field(.8, ge=0, le=1)
    mech_years: int = Field(10, ge=0, le=25)
    post_mech_factor: float = Field(1., ge=0, le=1)
    mech_to_storage: bool = False
    land_rent_wan: float = Field(35.47, ge=0)
    staff: int = Field(4, ge=0)
    equity_ratio: float = Field(.2, gt=0, le=1)
    loan_rate: float = Field(.035, ge=0, le=1)
    loan_years: int = Field(15, ge=1, le=25)
    project_title: str = Field('光储报价敏感性分析', max_length=200)
    storage_mode: Literal['legacy20_y11_dc','custom25_y13_dc'] = 'legacy20_y11_dc'
    storage_replace_price: float = Field(.20, ge=0, le=10)
    storage_soh_tail: list[float] | None = Field(None, min_length=3, max_length=3)
    storage_replace_downtime_days: float = Field(0., ge=0, le=330)

    @model_validator(mode='after')
    def lifecycle(self):
        if self.storage_soh_tail is not None:
            if any(not 0<=v<=1 for v in self.storage_soh_tail) or any(b>a for a,b in zip(self.storage_soh_tail,self.storage_soh_tail[1:])):
                raise ValueError('第11～13年末保持率须在0至1之间且不递增')
        return self

class SensitivityRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    dataset: str
    pv: PVConfig = Field(default_factory=PVConfig)
    cap_mwh: float = Field(100, gt=0, le=100000)
    capacities_mwh: list[float] = Field(default_factory=list, max_length=7)
    compare_mechanism_modes: bool = False
    duration_h: float = Field(2, gt=0, le=24)
    storage_cost: float = Field(.83, gt=0, le=10)
    dod: float = Field(.95, gt=0, le=1)
    charge_eff: float = Field(.92, gt=0, le=1)
    discharge_eff: float = Field(.92, gt=0, le=1)
    capture: float = Field(.85, gt=0, le=1)
    threshold: float = Field(.2, ge=0, le=5)
    forbid_simultaneous: bool = False
    target_irr: float = Field(.06, ge=0, le=1)
    recommended_irr: float = Field(.07, ge=0, le=1)
    price_low: float = Field(.0, ge=0, le=10)
    price_high: float = Field(1., gt=0, le=10)
    current_price: float = Field(.3168, ge=0, le=10)
    price_tick: float = Field(.0001, ge=.000001, le=.01)
    curve_points: int = Field(21, ge=3, le=101)
    pv_costs: list[float] = Field(default_factory=lambda: [2.6,2.8,3.0], max_length=7)
    storage_costs: list[float] = Field(default_factory=lambda: [.73,.83,.93], max_length=7)

    @model_validator(mode='after')
    def check(self):
        if any(not 0 < x <= 100000 for x in self.capacities_mwh):
            raise ValueError('候选容量须大于0且不超过100000 MWh')
        if (self.pv.mech_to_storage or self.compare_mechanism_modes) and len(set(self.pv_costs+[self.pv.pv_capex_per_w]))*len(set(self.storage_costs+[self.storage_cost]))>9:
            raise ValueError('逐电价调度较慢，拿补差模式的造价组合请限制在9组内（包含当前造价）')
        if self.price_high <= self.price_low:
            raise ValueError('报价上限必须大于下限')
        if self.recommended_irr < self.target_irr:
            raise ValueError('推荐收益目标不能低于底线收益目标')
        if any(not 0 < x <= 100 for x in self.pv_costs):
            raise ValueError('光伏造价须大于 0 且不超过 100 元/W')
        if any(not 0 < x <= 10 for x in self.storage_costs):
            raise ValueError('储能造价须大于 0 且不超过 10 元/Wh')
        if self.pv.degr_first + 24*self.pv.degr_annual >= 1:
            raise ValueError('衰减参数会导致运营期发电量小于等于零')
        return self
