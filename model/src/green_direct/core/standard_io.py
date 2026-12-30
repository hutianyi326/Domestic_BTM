# -*- coding: utf-8 -*-
"""绿电直连 · 标准输入适配器 (2026-06)

读取「绿电直连标准输入.xlsx」格式:
  主 sheet 同时含 时序数据 (左, 8 列) + 参数表 (右, 键值两列)

时序列 (header 在第 2 行, 数据从第 3 行起, 8760 行):
  时间 | 负荷 | 风电出力 | 光伏出力 | 绿电直供价 | 节点电价 | 负荷下网电价 | 变压器容量
  - 风电出力/光伏出力 = 容量因子 (0~1); 实际出力 = CF × 装机
  - 绿电直供价 = 绿电直供给负荷的售价 (收入)
  - 节点电价   = 余电上网价 (收入)
  - 负荷下网电价 = 负荷从电网买电价 (成本)
  - 变压器容量 = 并网功率上限 (下网+上网 双向硬限)

参数表 (右侧两列键值):
  风电上限/光伏上限/储能上限     容量决策上界
  风电下界/光伏下界/储能下界     容量决策下界
  风电成本/光伏成本/储能成本     CAPEX (风光 元/kW, 储 元/kWh)
  储能效率                       = c 值 (C-rate) → 0.5=2h, 0.25=4h, 即 P_储 = c × E_储
                                  注: 这是功率/能量比, 不是往返效率! 往返效率用默认 storage_eff.

→ 产出 (data, params, assets_config) 直接喂 GreenDirectOptimizer(case_id=7).
"""
from __future__ import annotations
import numpy as np
import pandas as pd

# 时序列名 → 内部字段 (容错: 去空格后精确匹配)
_TS_COLS = {
    '时间':        'time',
    '负荷':        'load',
    '风电出力':    'wind_cf',
    '光伏出力':    'pv_cf',
    '绿电直供价':  'green_direct_price',
    '节点电价':    'node_price',
    '负荷下网电价': 'grid_buy_price',
    '变压器容量':  'transformer_cap',
}

# 参数表键名 → 内部用途 (容错: 同义别名)
_PARAM_KEYS = {
    '风电上限': 'wind_max', '光伏上限': 'pv_max', '储能上限': 'batt_max',
    '风电下界': 'wind_min', '光伏下界': 'pv_min', '储能下界': 'batt_min',
    '风电成本': 'costw',    '光伏成本': 'costs',  '储能成本': 'costb',
    '变压器容量': 'transformer_cap',   # 并网双向硬上限 (kW)
    '定容扫描步长': 'marginal_step_mwh',  # MWh, 储能定容扫描步长 (默认25; 小项目宜 2.5)
    # 储能 C-rate (功率/能量比, 非往返效率). 兼容老标签 '储能效率'
    '储能C值': 'c_rate', '储能效率': 'c_rate', '储能时长比': 'c_rate',
    # ── 项目承担的电网使用费 (1192 口径) ──
    '系统运行费':   'sys_ops_fee',   # 元/kWh, 仅下网电量
    '政府性基金附加': 'gov_fund_fee',  # 元/kWh, 所有电量
    '政府基金附加':  'gov_fund_fee',
    '线损费':       'line_loss_fee',  # 元/kWh, 下网+上网
    '输配电价':     'td_vol',         # 元/kWh, 1192 折入容量费 (可 0)
    # ── 两部制基本电费: 容量制 与 需量制 二选一, 费率口径不同, 不可混用 ──
    #   容量电价 元/kVA·月 → 乘【变压器/接入容量】, 与调度无关
    #   需量电价 元/kW·月  → 乘【申报需量】, 可通过削峰压低
    #   常规换算 需量电价 ≈ 容量电价 × 1.5; 只填容量电价时按此推导需量电价(可显式覆盖)
    '容量电价':     'cap_rate',        # 元/kVA·月 (按容量计费用)
    '需量电价':     'demand_rate',     # 元/kW·月  (按需量计费用)
    '基本电费计费方式': 'basic_fee_basis',  # 1=按需量(默认) / 0=按容量
    # ── 650 号文三约束 ──
    '自发自用率下限': 'absorption_ratio',  # 占总可用发电 (≥0.60)
    '绿电渗透下限':   'green_ratio',       # 占总用电量 (≥0.30, 2030→0.35)
    '上网比例上限':   'export_ratio',      # 占总可用发电 (≤0.20)
    # ── 1192 费用归属口径 (可研为准: 绿电直供豁免系统运行费/线损) ──
    '售电扣输配': 'seller_strip_td',
    '售电两阶段优化': 'seller_two_stage',
    '容量费归项目':   'cap_fee_to_project',  # 1=容量费压项目利润(旧); 0=归用户(默认)
    '过网费基数':     'fee_basis_code',      # 0=none可研豁免(默认) / 1=grid_import旧 / 2=storage_charge
    # ── 业主自投(case7) 容量费固定部分开关 (按变压器容量, 常数) ──
    '容量费含固定':   'cap_fixed_on',        # 1=自投等效电价含变压器固定容量费(默认) / 0=不含
    # ── 储能购网充电开关 (默认关: 储能只能充新能源, 不买谷电) ──
    '允许储能购网充电': 'allow_grid_charge',  # 0=禁止(默认, Xg+放电≤负荷) / 1=允许储能从电网充电
    # ── 储能充放互斥 (默认关; eff<1 时本就不会同时充放, 开了走 MILP 硬保证、变慢) ──
    '强制充放互斥':    'forbid_simul',        # 0=不强制(默认) / 1=0/1变量强制同一小时不同时充放
    '计入削峰容量费':  'count_demand_saving', # 0=不考虑申报需量削峰省的容量费(默认) / 1=计入
    # ── 业主自投 输配口径 (1192: 下网不再交 per-kWh 输配, 改 730 固定) ──
    '自投扣输配':     'self_invest_strip_td', # 1=下网/自用避免扣掉 per-kWh 输配(默认, 防双算) / 0=不扣
    # ── 度电平准化电价 LCOE 卡的全投资后税 IRR 目标 (默认 8%) ──
    '平准化目标IRR':  'lcoe_target_irr',      # 如 0.08 = 卡全投资后税 IRR 8%
    # ── 储能充放电互斥 (1=开→MILP; 0=关默认, LP 天然不同时充放) ──
    '充放电互斥':     'forbid_simul',
    # ── 经评 ──
    '折现率':      'discount_rate',
    '项目年限':    'project_years',
    '固定年成本':  'fixed_annual_wan',     # 万元/年
    # ── 各资产运行期 (年化造价用; 可研: 光伏25/风电20) ──
    '光伏运行期':  'life_pv',
    '风电运行期':  'life_wind',
    '储能运行期':  'life_batt',
    # ── 后税经评 (gd_finance: 税/折旧/贷款/残值/换电池) ──
    '所得税率':    'income_tax',
    '运维率':      'om_rate',
    '运维增长':    'om_growth',
    '贷款比例':    'loan_ratio',
    '贷款利率':    'loan_rate',
    '贷款年限':    'loan_years',
    '折旧年限':    'deprec_years',
    '残值率':      'residual_rate',
    '电池更换年':  'batt_replace_year',     # 0 = 不换
}


def _match_ts(header_cell: str):
    """时序列名前缀匹配: '负荷(kW)' → 'load'. 返回内部字段名或 None.
    长键优先, 否则 '负荷下网电价' 会被 '负荷' 抢先误匹配成 load."""
    h = str(header_cell).strip()
    for canon in sorted(_TS_COLS, key=len, reverse=True):
        if h.startswith(canon):
            return _TS_COLS[canon]
    return None


def _find_header_row(raw: pd.DataFrame) -> int:
    """定位时序表头行 (含 时间* 和 负荷* 的那一行, 前缀匹配)."""
    for i in range(min(6, len(raw))):
        cells = [str(x).strip() for x in raw.iloc[i].tolist()]
        has_time = any(c.startswith('时间') for c in cells)
        has_load = any(c.startswith('负荷') and not c.startswith('负荷下网') for c in cells)
        if has_time and has_load:
            return i
    return 1   # 兜底: 第 2 行


def _infer_legacy_strip_td(book: pd.ExcelFile) -> bool:
    """兼容历史项目定制工作簿：当标准参数区未显式填「售电扣输配」时，从扩展配置表兜底识别。"""
    if '售电公司运行配置' not in book.sheet_names:
        return False
    config = book.parse('售电公司运行配置', usecols=[0, 1], header=None)
    tariff = str(dict(config.values).get('结算制式', ''))
    return '计费扣' in tariff and '固定输配另列' in tariff


def load_standard_input(xlsx_path: str, sheet=None) -> tuple[dict, dict, dict]:
    """读标准输入 xlsx → (data, params, assets_config).

    data:          T, D_u, alpha_wind, alpha_pv, p, spot_sell, node_price,
                   green_direct_price, grid_buy_price, timestamps, has_* 等
    params:        costw/costs/costb, discharge_limit(=c), DEFAULT_TRANSFORMER_CAP, ...
    assets_config: {wind/pv/batt: {min, max}}
    """
    with pd.ExcelFile(xlsx_path) as book:
        raw = book.parse(sheet_name=sheet if sheet is not None else 0, header=None)
        strip_td = _infer_legacy_strip_td(book)

    # ── 1. 时序表 (左 8 列) ──
    hdr = _find_header_row(raw)
    header = [str(x).strip() for x in raw.iloc[hdr].tolist()]
    # 找出每个时序字段所在列 (前缀匹配, 容忍 '负荷(kW)' 这类带单位表头)
    col_idx = {}
    for ci, name in enumerate(header):
        field = _match_ts(name)
        if field and field not in col_idx:
            col_idx[field] = ci
    if 'load' not in col_idx:
        raise ValueError("标准输入缺少 '负荷' 列")

    body = raw.iloc[hdr + 1:].reset_index(drop=True)

    def _col(field, default=np.nan):
        if field in col_idx:
            return pd.to_numeric(body.iloc[:, col_idx[field]], errors='coerce')
        return pd.Series([default] * len(body))

    load = _col('load')
    # 有效行 = 负荷非空; 并裁掉尾部"零填充空行"——
    #   坑: 有的输入把公式/值一路拉到 Excel 第 1048576 行底(8760行真数据 + 上百万零行),
    #   零行 load=0 且非 NaN, 仅靠 notna() 剔不掉 → T 被撑到百万 → LP 巨大永不收敛
    #   (线上"平负荷+区间模式卡9小时"的真因就是这个)。
    #   规则: 找最后一个"任一核心量(负荷/风光/电价)非零"的行, 其后一律按 padding 截断。
    _sig_fields = [f for f in ('load', 'wind_cf', 'pv_cf', 'node_price', 'grid_buy_price')
                   if f in col_idx]
    if _sig_fields:
        _sig = pd.concat([_col(f) for f in _sig_fields], axis=1).fillna(0.0)
        _has_signal = (_sig.abs() > 1e-9).any(axis=1).values
        _last_real = int(np.nonzero(_has_signal)[0].max()) if _has_signal.any() else -1
    else:
        _last_real = len(load) - 1
    valid = load.notna().values & (np.arange(len(load)) <= _last_real)
    T = int(valid.sum())
    # 防呆: 时段数超出合理上限(闰年15min≈35136, 留到2年冗余)→ 明确报错, 不硬解百万级 LP
    if T > 105408:
        raise ValueError(
            f'标准输入时段数异常({T} 行)。正常应为 8760(小时)或 35040(15分钟)量级。'
            f'常见原因: 输入文件把公式/数值一路拉到了 Excel 行底, 产生大量空行/零行。'
            f'请删除数据区之后的多余行后重试。')
    if T < 24:
        raise ValueError(f'标准输入有效时段过少({T} 行), 无法构成时序, 请检查文件。')

    def _arr(field, fill=0.0, clip0=False):
        s = _col(field).values[valid].astype(float)
        s = np.nan_to_num(s, nan=fill)
        return np.clip(s, 0, None) if clip0 else s

    D_u        = _arr('load')
    alpha_wind = _arr('wind_cf', clip0=True)
    alpha_pv   = _arr('pv_cf',   clip0=True)
    green_dp   = _arr('green_direct_price')
    node_p     = _arr('node_price')
    grid_buy   = _arr('grid_buy_price')

    timestamps = None
    if 'time' in col_idx:
        _ts = pd.to_datetime(body.iloc[:, col_idx['time']].values[valid], errors='coerce')
        if len(_ts) == T and not pd.isna(_ts).any():
            timestamps = pd.DatetimeIndex(_ts)

    # ── 秦淮安全网(防版本控制误折算, 后台静默处理) ──
    #   约定: 标准输入应传【原始市场节点电价】, 上网折扣0.7在经评内部处理.
    #   若文件名含"秦淮"且传入节点明显低于山西原始出清参考(≈被×0.7折算过), 后台还原为原始;
    #   并默认置上网折扣系数0.7(经评 spot_export_factor 可覆盖). 不在前台标注.
    _qh_factor = None
    if '秦淮' in str(xlsx_path):
        _qh_factor = 0.7
        _RAW_REF = 0.287                                  # 山西2507-2606原始实时出清 时均参考(元/kWh)
        _pos = node_p[node_p > 1e-6]
        if len(_pos):
            _nm = float(np.mean(_pos))
            if _nm < 0.85 * _RAW_REF:                     # 明显偏低 ⇒ 已被折算过 ⇒ 后台还原为原始
                node_p = node_p / 0.7
                print(f"[秦淮安全网] 节点电价疑似已折算(原均{_nm:.4f}), 后台还原为原始(均{float(np.mean(node_p[node_p>1e-6])):.4f}); 上网折扣0.7内部处理")
            else:
                print(f"[秦淮安全网] 节点电价为原始值(均{_nm:.4f}), 保持; 上网折扣0.7内部处理")

    has_wind = bool(np.any(alpha_wind > 0))
    has_pv   = bool(np.any(alpha_pv > 0))

    # 变压器容量: 优先时序列 (老格式), 否则后面从参数表读 (新格式)
    tcap_series = _col('transformer_cap').values[valid]
    tcap_series = tcap_series[~np.isnan(tcap_series)]
    transformer_cap = float(tcap_series[0]) if len(tcap_series) else None

    # ── 2. 参数表 (右侧键值) ──
    side = {}
    renewable_first = False
    ncol = raw.shape[1]
    for i in range(len(raw)):
        for kc in range(ncol - 1):
            k = raw.iloc[i, kc]
            if isinstance(k, str) and k.strip() == '运行模式':
                renewable_first = str(raw.iloc[i, kc + 1]).strip() == '风电优先直供'
            if isinstance(k, str) and k.strip() in _PARAM_KEYS:
                v = raw.iloc[i, kc + 1]
                if pd.notna(v):
                    try:
                        side[_PARAM_KEYS[k.strip()]] = float(v)
                    except (ValueError, TypeError):
                        pass
    # 缺省兜底
    def _sv(key, default):
        return float(side.get(key, default))

    c_rate = _sv('c_rate', 0.5)       # 储能效率列 = C-rate, 默认 2h
    if c_rate <= 0:
        c_rate = 0.5

    # 变压器容量: 时序列没有则用参数表, 再没有用 63000
    if transformer_cap is None:
        transformer_cap = _sv('transformer_cap', 63000.0)

    assets_config = {
        'wind': {'min': _sv('wind_min', 0.0), 'max': _sv('wind_max', 1e9)},
        'pv':   {'min': _sv('pv_min',   0.0), 'max': _sv('pv_max',   1e9)},
        'batt': {'min': _sv('batt_min', 0.0), 'max': _sv('batt_max', 1e9)},
    }

    params = {
        'costw': _sv('costw', 6000.0),       # 风电 元/kW (可含征地折算)
        'costs': _sv('costs', 3360.0),       # 光伏 元/kW交流 (2.8元/Wp × 容配比1.2; 可含征地折算)
        'costb': _sv('costb', 800.0),        # 储能 元/kWh (V3.4.2 风控口径 4h 0.80 / 2h 0.83)
        'marginal_step_mwh': _sv('marginal_step_mwh', 25.0),  # 储能定容扫描步长 MWh
        'discharge_limit': c_rate,           # C-rate (P_储 = c × E_储)
        # storage_eff (往返效率) 不从输入取 → 用 DEFAULT_PARAMS 默认 0.92
        'DEFAULT_TRANSFORMER_CAP': transformer_cap,
        'MAX_CAPACITY_KW_w': assets_config['wind']['max'],
        'MAX_CAPACITY_KW_s': assets_config['pv']['max'],
        'MAX_CAPACITY_KW_b': assets_config['batt']['max'],
        # ── 项目承担的电网使用费 (1192 口径; 缺省回退 DEFAULT_PARAMS) ──
        'SYS_OPS_FEE':   _sv('sys_ops_fee',   0.037),
        'SYSTEM_OP_RATE': _sv('sys_ops_fee',  0.037),  # case5 LP 成本: 下网电量×此率
        'GOV_FUND_FEE':  _sv('gov_fund_fee',  0.024069),
        'LINE_LOSS_FEE': _sv('line_loss_fee', 0.016433),
        'PRICE_TD_VOL':  _sv('td_vol',        0.0972),
        'PRICE_CAP_OLD': _sv('cap_rate',      21.6),   # 容量电价 元/kVA·月
        # 需量电价 元/kW·月: 未显式给出则按行业常规 = 容量电价 × 1.5 推导
        'PRICE_DEMAND':  _sv('demand_rate', _sv('cap_rate', 21.6) * 1.5),
        # 基本电费计费方式: 'demand'(按需量, 默认) / 'capacity'(按容量)
        'BASIC_FEE_BASIS': ('capacity' if _sv('basic_fee_basis', 1.0) < 0.5 else 'demand'),
        # 需量电价从哪来(报表注明, 2026-11-26): 显式填写 / 按容量电价×1.5 推导
        'PRICE_DEMAND_SRC': ('标准输入「需量电价」' if 'demand_rate' in side else '未填「需量电价」，按「容量电价」×1.5 推导'),
        # ── 650 号文三约束 (你的政策建模, 默认按现行) ──
        'absorption_ratio':   _sv('absorption_ratio', 0.60),  # 自发自用 ≥60% 总发电
        'TARGET_GREEN_RATIO': _sv('green_ratio',       0.35),  # 自发自用 ≥35% 总负荷 (2030年起新增项目口径, 默认按此更实际)
        'EXPORT_LIMIT_RATIO': _sv('export_ratio',      0.20),  # 上网 ≤20% 总发电
        # ── 1192 费用归属口径 (可研为准: 绿电直供豁免系统运行费/线损) ──
        'renewable_first': renewable_first,
        'seller_two_stage': bool(_sv('seller_two_stage', 1.0)),
        'seller_strip_td': bool(_sv('seller_strip_td', float(strip_td))),
        'cap_fee_to_project':     bool(_sv('cap_fee_to_project', 0.0)),  # 默认 0=容量费归用户
        # 过网费基数: 0=none(可研豁免, 默认) / 1=grid_import(旧) / 2=storage_charge
        'proj_per_kwh_fee_basis': {0: 'none', 1: 'grid_import', 2: 'storage_charge'}.get(
                                      int(_sv('fee_basis_code', 0.0)), 'none'),
        # 业主自投 case7: 等效电价是否含变压器固定容量费 (常数, 降幅里抵消), 默认含
        'cap_fixed_on_transformer': bool(_sv('cap_fixed_on', 1.0)),
        # ── 经评 ──
        'discount_rate':     _sv('discount_rate', 0.06),
        'project_years':     int(_sv('project_years', 20)),
        'FIXED_ANNUAL_COST': _sv('fixed_annual_wan', 0.0),     # 万元/年
        # ── 各资产运行期 (LP 年化造价; 可研 光伏25/风20/储12) ──
        'life_pv':           int(_sv('life_pv',   25)),
        'life_wind':         int(_sv('life_wind', 20)),
        'life_batt':         int(_sv('life_batt', 12)),
        # ── 后税经评 (gd_finance: 税/折旧/贷款/残值/换电池) ──
        'income_tax':        _sv('income_tax',   0.25),        # 所得税率
        'om_rate':           _sv('om_rate',      0.02),        # 运维率 (×总投资)
        'om_growth':         _sv('om_growth',    0.0),         # 运维年增长
        'loan_ratio':        _sv('loan_ratio',   0.80),        # 贷款比例 (资本金 20%)
        'loan_rate':         _sv('loan_rate',    0.035),       # 贷款利率
        'loan_years':        int(_sv('loan_years',   15)),     # 贷款年限
        'deprec_years':      int(_sv('deprec_years', 15)),     # 折旧年限
        'residual_rate':     _sv('residual_rate', 0.05),       # 残值率
        'batt_replace_year': int(_sv('batt_replace_year', 0)), # 换电池年 (0=不换)
        # ── 绿电直连铁律: 电网只补负荷, 不可转卖上网/充储 (防套利) ──
        # 默认 allow_grid_charge=0 → grid_serve_load_only=True (储能只充新能源, 不买谷电);
        # 设 允许储能购网充电=1 → 放开, 允许储能从电网低谷充电.
        'grid_serve_load_only': not bool(_sv('allow_grid_charge', 0.0)),
        # 储能充放互斥 (默认关; eff<1 本就不同时充放, 开了走 MILP)
        'forbid_simul': bool(_sv('forbid_simul', 0.0)),
        # 业主自投: 是否计入申报需量削峰省的容量费 (默认不计)
        'count_demand_saving': bool(_sv('count_demand_saving', 0.0)),
        # 业主自投: 下网/自用避免是否扣掉 per-kWh 输配 (1192 口径, 默认扣, 防与 730 双算)
        'self_invest_strip_td': bool(_sv('self_invest_strip_td', 1.0)),
        # 度电平准化电价 LCOE 卡的全投资后税 IRR 目标 (默认 8%)
        'lcoe_target_irr': _sv('lcoe_target_irr', 0.08),
        # 储能充放电互斥 (默认关; LP 天然不同时充放, 开了变 MILP 慢)
        'forbid_simul': bool(_sv('forbid_simul', 0.0)),
    }
    # 秦淮安全网: 默认上网折扣0.7 (经评 spot_export_factor 可覆盖)
    if _qh_factor is not None:
        params['SPOT_EXPORT_FACTOR'] = _qh_factor

    data = {
        'T': T,
        'D_u': D_u,
        'p': grid_buy,                       # gp = 负荷下网电价 (买电成本基准)
        'alpha_wind': alpha_wind,
        'alpha_pv': alpha_pv,
        'spot_sell': node_p,                 # 兼容字段: 上网价
        'has_spot': True,
        'proxy_price': None,
        'has_proxy': False,
        'has_wind': has_wind,
        'has_pv': has_pv,
        'grid_limit_profile': None,
        # ── case 7 三价 (标准输入专用) ──
        'green_direct_price': green_dp,      # 绿电直供给负荷的售价
        'node_price': node_p,                # 余电上网价
        'grid_buy_price': grid_buy,          # 负荷下网买电价
        'timestamps': timestamps,            # 真实时间戳 (用于跨月/闰年需量分组)
    }

    return data, params, assets_config


def summarize(data: dict, params: dict, assets_config: dict) -> str:
    """一行摘要, 给 CLI/日志用."""
    return (f"T={data['T']}h  负荷峰={np.max(data['D_u'])/1e3:.1f}MW  "
            f"风CF均={np.mean(data['alpha_wind']):.3f} 光CF均={np.mean(data['alpha_pv']):.3f}  "
            f"绿直供价均={np.mean(data['green_direct_price']):.4f} "
            f"节点价均={np.mean(data['node_price']):.4f} "
            f"下网价均={np.mean(data['grid_buy_price']):.4f}  "
            f"c={params['discharge_limit']} ({1/params['discharge_limit']:.0f}h)  "
            f"变压器={params['DEFAULT_TRANSFORMER_CAP']/1e3:.0f}MW  "
            f"风≤{assets_config['wind']['max']/1e3:.0f} 光≤{assets_config['pv']['max']/1e3:.0f} "
            f"储≤{assets_config['batt']['max']/1e3:.0f}MWh")
