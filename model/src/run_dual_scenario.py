# -*- coding: utf-8 -*-
"""
run_dual_scenario.py  ─  双情景定容优化

情景 A 「完全无约束」 :
    threshold=0, block_during_curt=False, daily_lp_mode=False, daily_one_cycle=False
    跨月 LP, 跨日 SOC 连续, 无价差门槛, 无弃电禁放 — 上帝收益上限

情景 B 「一天一充一放 + 0.2 元/kWh 门槛」 :
    threshold=0.20, block_during_curt=True, daily_lp_mode=True
    365 次日 LP, 每天首尾 SOC 闭环回到 soc_min — 实际可执行口径

环境变量:
    DUR (h)              默认 2
    DOD                  默认 0.90
    K26 (元/Wh)          默认 0.70
    CHG_EFF / DIS_EFF    默认 0.92 / 0.92
    CAPTURE / SHARE      默认 0.90 / 0.90
    THRESHOLD_B          默认 0.20  (情景 B 的价差门槛)
    CAP_GRID             "60,80,100,120,150,180,200,240,300,360"
    PHASE2_RANGE         默认 5
    DATA_FILE            标准数据 xlsx 全路径
    TEMPLATE_FILE        经评模板 xlsm 全路径
    SCENARIOS            "A,B" / "A" / "B"  默认 A,B
"""
import os, sys, io, time, glob, json
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')


def _emit(stage, **kw):
    """结构化进度行: API parser 用正则抽取 [PROGRESS] ... 这一前缀"""
    payload = {'stage': stage, **kw}
    print(f'[PROGRESS] {json.dumps(payload, ensure_ascii=False)}', flush=True)


def _to_jsonable(obj):
    """pandas Series / numpy → 原生类型"""
    import numpy as np, pandas as pd
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, pd.Series):
        return _to_jsonable(obj.to_dict())
    if isinstance(obj, pd.DataFrame):
        return [_to_jsonable(r) for r in obj.to_dict('records')]
    if isinstance(obj, (np.integer, np.int64, np.int32)): return int(obj)
    if isinstance(obj, (np.floating, np.float64, np.float32)):
        v = float(obj); return v if v == v else None  # NaN → None
    if isinstance(obj, float):
        return obj if obj == obj else None
    if obj is None: return None
    return obj

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT     = os.path.dirname(THIS_DIR)
sys.path.insert(0, THIS_DIR)

from datetime import datetime
import pandas as pd
import numpy as np
from capacity_opt_core import (
    lp_scan, npv_batch, npv_batch_phase2,
    gen_log, plateau, capex_back, write_xlsx, CAPEX_TARGETS
)
from core_lp import load_standard_data, DataError


# ── 参数读取 ──
def _f(k, d): return float(os.environ.get(k, d))
def _i(k, d): return int(os.environ.get(k, d))

DUR     = _f('DUR', 2.0)
DOD     = _f('DOD', 0.90)
# 总造价不给时按时长取平台默认 (风控口径: 4h 0.80 / 2h 0.83 元/Wh, 用户 10-28)
from finance_v342 import k26_for_duration
K26     = _f('K26', round(k26_for_duration(DUR), 4))
CHG_EFF = _f('CHG_EFF', 0.92)
DIS_EFF = _f('DIS_EFF', 0.92)
CAPTURE = _f('CAPTURE', 0.90)
SHARE   = _f('SHARE', 0.90)
THRESHOLD_B = _f('THRESHOLD_B', 0.20)
PHASE2_RANGE = _i('PHASE2_RANGE', 5)
PHASE2_STEP = _f('PHASE2_STEP', 0.0)   # 加密步长 MWh; 0/未设 = 自动取网格最小间隔
RTE = CHG_EFF * DIS_EFF
CURT_RATE = _f('CURT_RATE', 0.20)
MISC_FEE = _f('MISC_FEE', 0.0)                # 杂费 元/kWh (按放电)
# 情景A(上帝收益/理论上限)阈值: 默认=杂费(MISC_FEE), 而非 0.
#   道理: 阈值=0 会让 LP 吃进"毛利赚了但不够付杂费"的薄利循环, 那些循环净值为负,
#   反而拉低 F 折算收益(实测: A情景过去F常常低于B情景, 说明阈值=0 不是真上限, 是被杂费吃穿的假上限).
#   阈值=杂费 才是"经济上限"(净赚>0 才交易); 杂费=0(风储一体默认)时自动退化为 0, 完全向后兼容.
_THRESHOLD_A_ENV = os.environ.get('THRESHOLD_A', '').strip()
THRESHOLD_A = float(_THRESHOLD_A_ENV) if _THRESHOLD_A_ENV else MISC_FEE
CAPACITY_REVENUE_YR = _f('CAPACITY_REVENUE_YR', 0.0)  # 容量电价 元/年
STANDALONE_MODE = os.environ.get('STANDALONE_MODE', '0') in ('1', 'true', 'True')
# 独储: 上下网电价列名 (空 = 用旧默认)
CHG_PRICE_COL = os.environ.get('CHG_PRICE_COL', '').strip() or None
DIS_PRICE_COL = os.environ.get('DIS_PRICE_COL', '').strip() or None

# 充电通道开关 (默认都 True 保旧基线)
ALLOW_CHG_CURT = os.environ.get('ALLOW_CHG_CURT', '1') in ('1', 'true', 'True')
ALLOW_CHG_NONC = os.environ.get('ALLOW_CHG_NONC', '1') in ('1', 'true', 'True')
CURT_THRESHOLD = _f('CURT_THRESHOLD', 0.0)    # 弃电价差下限 元/kWh (0=老行为)
# 场站厂用电两个口径选项 (默认都关 = 全时段按经济性优化)
AUX_ONLY_WHEN_NO_GEN = os.environ.get('AUX_ONLY_WHEN_NO_GEN', '0') == '1'
AUX_FORCE_STORAGE    = os.environ.get('AUX_FORCE_STORAGE', '0') == '1'
# 时间步长 (None 字符串 → None, 让 load_standard_data 自动检测)
_dt_env = os.environ.get('DT_HOURS', '').strip()
DT_HOURS = float(_dt_env) if _dt_env else None
# 并网功率上限 (内置 1.1, 由 core_lp.run_one_point 默认值控制, 不外露)

# 时段允许列表 (空 = 不限制)
def _parse_hours(s):
    s = (s or '').strip()
    if not s: return None
    try:
        out = [int(x) for x in s.split(',') if x.strip() != '']
        return [h for h in out if 0 <= h <= 23] or None
    except Exception:
        return None
ALLOWED_CHARGE_HOURS    = _parse_hours(os.environ.get('ALLOWED_CHARGE_HOURS'))
ALLOWED_DISCHARGE_HOURS = _parse_hours(os.environ.get('ALLOWED_DISCHARGE_HOURS'))

# MILP 充放最小间隔 (0=不约束)
try:
    MIN_CHG_DIS_GAP_H = int(os.environ.get('MIN_CHG_DIS_GAP_H', '0'))
except ValueError:
    MIN_CHG_DIS_GAP_H = 0

# 经评 14 边界条件 (None=不覆盖, 用 finance_py 默认值)
def _opt_f(k):
    v = os.environ.get(f'FIN_{k}')
    return float(v) if v not in (None, '') else None
def _opt_i(k):
    v = os.environ.get(f'FIN_{k}')
    return int(float(v)) if v not in (None, '') else None
FINANCE_OVERRIDES = {k: v for k, v in {
    'income_tax_rate':       _opt_f('INCOME_TAX_RATE'),
    'surcharge_rate':        _opt_f('SURCHARGE_RATE'),
    'vat_main':              _opt_f('VAT_MAIN'),
    'vat_opex':              _opt_f('VAT_OPEX'),
    'discount_rate':         _opt_f('DISCOUNT_RATE'),
    'annual_operating_days': _opt_f('ANNUAL_OPERATING_DAYS'),
    'loan_ratio':            _opt_f('LOAN_RATIO'),
    'loan_years':            _opt_i('LOAN_YEARS'),
    'loan_rate':             _opt_f('LOAN_RATE'),
    'construction_years':    _opt_f('CONSTRUCTION_YEARS'),
    'opex_total_per_wh':     _opt_f('OPEX_TOTAL_PER_WH'),
    'opex_labor_per_wh':     _opt_f('OPEX_LABOR_PER_WH'),
    'opex_growth':           _opt_f('OPEX_GROWTH'),
    'opex_insurance_rate':   _opt_f('OPEX_INSURANCE_RATE'),
}.items() if v is not None}

# ── 财评引擎 ──
FINANCE_ENGINE = os.environ.get('FINANCE_ENGINE', 'excel').lower()  # 'excel' / 'python'
FINANCE_MODE   = os.environ.get('FINANCE_MODE',   'v342')           # v342(V3.4.2 默认) / 10y/15y-NO/15y-YES/20y-YES(老模板)
if FINANCE_MODE == 'v342':
    # V3.4.2 专有边界条件 (finance_v342; 老模式的 FinanceInputs 不认这些键, 只在 v342 下加)
    _other_list = os.environ.get('FIN_OTHER_INCOME_WAN', '').strip()
    FINANCE_OVERRIDES.update({k: v for k, v in {
        'availability':             _opt_f('AVAILABILITY'),
        'opex_out_warranty_per_wh': _opt_f('OPEX_OUT_WARRANTY_PER_WH'),
        'warranty_years':           _opt_i('WARRANTY_YEARS'),
        'grace_quarters':           _opt_i('GRACE_QUARTERS'),
        'replace_price':            _opt_f('REPLACE_PRICE'),
        'revenue_vat':              _opt_f('REVENUE_VAT'),
        'other_income_yr1_wan':     _opt_f('OTHER_INCOME_YR1_WAN'),
        'other_income_growth':      _opt_f('OTHER_INCOME_GROWTH'),
        'other_income_wan':         ([float(x) for x in _other_list.split(',') if x.strip()]
                                     if _other_list else None),
    }.items() if v is not None})
    # 收入增值税: 独储 13%(售电) / 风光储 6%(沿用 EMC 分成口径), 用户 10-28 确认
    FINANCE_OVERRIDES.setdefault('revenue_vat', 0.13 if STANDALONE_MODE else 0.06)
    # 容量电价单列: 不衰减、不乘运营天数 (F 里含它, finance_v342 从 F 里拆出来)
    FINANCE_OVERRIDES['cap_comp_yuan'] = CAPACITY_REVENUE_YR
# V3.4.2 独储: 杂费全额扣, 捕获率/分成只打在电能量收益上
MISC_AFTER_CAPTURE = STANDALONE_MODE and FINANCE_MODE == 'v342'

# 光储一体投资 (2026-10-29): 光伏经评(可研口径) + 储能(V3.4.2) 合在一张现金流, 见 pv_integrated.py
PV_INTEGRATED = os.environ.get('PV_INTEGRATED', '0') == '1' and not STANDALONE_MODE
if PV_INTEGRATED:
    import pv_integrated as PVI
    PVI_CFG = PVI.settings()
PV_IN = PV_BASE = PV_PREM = None
INPUT_CHECK = None          # 输入校核结果 (input_check.check_standard_data)

# 空串(env 存在但为空, 如 worker 传了空 cap_grid)也回退默认; 过滤空 token 防 float('')
_CAP_GRID_RAW = os.environ.get('CAP_GRID', '').strip() or '60,80,100,120,150,180,200,240,300,360'
CAP_GRID = [float(x) for x in _CAP_GRID_RAW.split(',') if x.strip()]

SCENARIOS = [s.strip() for s in os.environ.get('SCENARIOS', 'A,B').split(',') if s.strip()]

# ── 一次性合规/行政成本 (可选) ──────────────────────────────
#   行业通用: 储能功率 > 场站额定容量 × 比例(默认5%) 时, 一次性计列一笔固定成本。
#   判据看【功率】且【严格大于】。三个 env 都给全才生效, 否则整项关闭。
_fee_wan   = os.environ.get('COMPLIANCE_FEE_WAN', '').strip()
_fee_ratio = os.environ.get('COMPLIANCE_TRIGGER_RATIO', '').strip()
_stn_mw    = os.environ.get('STATION_CAP_MW', '').strip()
COMPLIANCE_FEE_WAN = float(_fee_wan) if _fee_wan else 0.0
COMPLIANCE_TRIGGER_MW = (float(_stn_mw) * float(_fee_ratio)
                         if (_stn_mw and _fee_ratio) else None)
if COMPLIANCE_FEE_WAN and COMPLIANCE_TRIGGER_MW is not None:
    print(f'[合规成本] 场站额定 {float(_stn_mw):.1f}MW × {float(_fee_ratio)*100:.1f}% '
          f'= 触发点 {COMPLIANCE_TRIGGER_MW:.3f}MW; 储能功率严格大于时一次性计列 '
          f'{COMPLIANCE_FEE_WAN:.1f} 万元')
else:
    COMPLIANCE_FEE_WAN, COMPLIANCE_TRIGGER_MW = 0.0, None

def _finance_notes():
    """边界条件里的经评口径行 (v342 时列出与老模板不同的关键假设)"""
    if FINANCE_MODE != 'v342':
        return [('财评', '经评模式', FINANCE_MODE, '', '老经评模板 (finance_py)')]
    from finance_v342 import inputs_from_platform, MODE_LABEL
    d = inputs_from_platform(0.0, 0.0, 1.0, max(DUR, 1e-9), K26, FINANCE_OVERRIDES)
    rows = [
        ('财评', '经评模式', MODE_LABEL, '', '对照 docs/经评标准/ V3.4.2 样例; 原直流侧第 11–15 年多提的折旧已修掉'),
        ('财评', '运营天数 × 可利用率', f'{d.annual_operating_days:g}/365 × {d.availability:g}', '',
         '可衰减收入按此折算; 衰减按年份查曲线(年循环 >365 次向两充两放过渡)'),
        ('财评', '收入增值税', d.revenue_vat, '', '独储 13% / 风光储 6%'),
        ('财评', '容量电价', round(FINANCE_OVERRIDES.get('cap_comp_yuan', 0) / 1e4, 1), '万元/年',
         '单列, 不随衰减, 不乘运营天数, 增值税 13%'),
        ('财评', '换直流侧', f'第 {d.replace_year} 年 {d.replace_price} 元/Wh', '', f'回收 {d.recover_rate:.0%}'),
        ('财评', '运维', f'{d.opex_per_wh} + 质保 {d.warranty_years} 年后 {d.opex_out_warranty_per_wh}', '元/Wh·年',
         f'年增 {d.opex_growth:.0%}'),
        ('财评', '融资租赁', f'{d.loan_ratio:.2%} · {d.loan_rate:.2%} · {d.loan_years:g} 年', '',
         f'按季等额本金, 宽限 {d.grace_quarters} 期, 建设期 {d.build_years} 年'),
        ('财评', '折现率', d.discount_rate, '', 'NPV 按 Excel NPV() 口径(建设期也折现一期)'),
    ]
    if d.other_income_wan:
        rows.append(('财评', '其他收入(调频/调峰等)', round(d.other_income_wan[0], 1), '万元/首年',
                     f'第 20 年 {d.other_income_wan[-1]:.1f} 万, 增值税 {d.other_income_vat:.0%}'))
    if MISC_AFTER_CAPTURE:
        rows.append(('财评', '杂费口径', '全额扣', '', '捕获率只打在电能量收益上 (V3.4.2)'))
    return rows


def _auto_data():
    p = os.environ.get('DATA_FILE', '').strip()
    if p and os.path.exists(p): return p
    cands = sorted(glob.glob(os.path.join(ROOT, 'data', '*.xlsx')))
    cands = [c for c in cands if '经评' not in os.path.basename(c)]
    if not cands: raise FileNotFoundError('未找到 data/*.xlsx 标准数据')
    return cands[-1]


def _auto_tpl():
    p = os.environ.get('TEMPLATE_FILE', '').strip()
    if p and os.path.exists(p): return p
    cands = sorted(glob.glob(os.path.join(ROOT, 'data', '敏感性分析用经评测算模板*.xlsm')))
    if not cands:
        cands = sorted(glob.glob(os.path.join(ROOT, 'data', '*经评*模板*.xlsm')))
    # 排除 capex_back 残留的临时副本 (_cx_*)
    cands = [c for c in cands if '_cx_' not in os.path.basename(c)]
    if not cands: raise FileNotFoundError('未找到经评模板 xlsm')
    return cands[-1]


DATA_FILE = _auto_data()
TEMPLATE  = _auto_tpl()
PROJECT   = os.environ.get('PROJECT_NAME',
            os.path.splitext(os.path.basename(DATA_FILE))[0])
# 产物平铺在 output/ 根目录, 文件名只到分钟会互相覆盖: 排队任务背靠背启动, 同一分钟很常见
#   (线上实测: 历史 38 个文件名被 ≥2 单共用, 69 单的结果被后来的任务覆盖, 下载拿到的是别人的表)。
#   API 任务带任务号; 命令行直跑没有任务号则精确到秒。
_JOB_ID = os.environ.get('JOB_ID', '').strip()
_NOW = datetime.now()
DATE_TAG  = _NOW.strftime('%m%d_%H%M') + (f'_{_JOB_ID[:6]}' if _JOB_ID else _NOW.strftime('%S'))
OUT_DIR   = os.path.join(ROOT, 'output')
os.makedirs(OUT_DIR, exist_ok=True)


# ── 情景定义 ──
FORBID_SIMUL = os.environ.get('FORBID_SIMUL', '0') == '1'   # 默认关 (LP 最优自然不会同时充放)

# ── 自定义情景 C 参数 (从 env, 默认 = "无 1充1放限制 + 0.2 门槛") ──
CUSTOM_THRESHOLD       = _f('CUSTOM_THRESHOLD', 0.20)
CUSTOM_DAILY_ONE_CYCLE = os.environ.get('CUSTOM_DAILY_ONE_CYCLE', '0') == '1'  # 一充一放开关
CUSTOM_BLOCK_CURT      = os.environ.get('CUSTOM_BLOCK_CURT', '1') == '1'       # 弃电禁放

SCENARIO_DEFS = {
    'A': {
        'name':           '上帝收益',
        'threshold':      THRESHOLD_A,   # 默认=杂费(MISC_FEE), 净赚>0才交易 → 真正的经济上限
        'block_curt':     True,
        'daily_one_cycle': False,
        'daily_lp_mode':  False,
        'full_year_lp':   True,    # 全年 8760 小时一个 LP, SOC 全年连续 (真理论上限)
        'daily_anchor_soc': False,
        'forbid_simul':   FORBID_SIMUL,
        'desc':           f'threshold=杂费({THRESHOLD_A:.4f}), 全年 LP (跨日 SOC 连续), 弃电禁放 → 经济上限(净赚才交易)',
    },
    'B': {
        'name':           f'1充1放_{THRESHOLD_B}门槛',
        'threshold':      THRESHOLD_B,
        'block_curt':     True,
        'daily_one_cycle': True,    # 每日总放电 ≤ 1 等效循环
        'daily_lp_mode':  False,    # 不再用 365 独立日 LP
        'full_year_lp':   True,    # 全年 LP
        'daily_anchor_soc': True,  # 每日午夜 SOC = 同一锚点 S* (物理可行)
        'forbid_simul':   FORBID_SIMUL,
        'desc':           f'threshold={THRESHOLD_B}, 全年 LP + 日 SOC 锚点 S* + 1充1放, 弃电禁放',
    },
    # 自定义情景: 门槛自取 + 一充一放开关独立 (一充一放=False → 不限充放次数)
    'C': {
        'name':           ('1充1放_自定义' if CUSTOM_DAILY_ONE_CYCLE
                            else '不限次数_自定义') + f'_{CUSTOM_THRESHOLD}门槛',
        'threshold':      CUSTOM_THRESHOLD,
        'block_curt':     CUSTOM_BLOCK_CURT,
        'daily_one_cycle': CUSTOM_DAILY_ONE_CYCLE,
        'daily_lp_mode':  False,
        'full_year_lp':   True,    # 全年 LP, 跨日 SOC 连续
        # 日锚只在限 1 充 1 放时有物理意义; 不限次数时关锚 (否则反而约束了)
        'daily_anchor_soc': CUSTOM_DAILY_ONE_CYCLE,
        'forbid_simul':   FORBID_SIMUL,
        'desc':           (f'threshold={CUSTOM_THRESHOLD}, 全年 LP, '
                           + ('1充1放 + 日锚' if CUSTOM_DAILY_ONE_CYCLE else '不限充放次数')
                           + (', 弃电禁放' if CUSTOM_BLOCK_CURT else ', 不禁放')),
    },
}


def _discharge_block_mask(df_data, sc):
    """复刻 core_lp 的弃电禁放掩码: 只认「储能售电价<0」; 没有任何标记 = 不禁放(完全允许放电)。"""
    import pandas as pd
    return pd.to_numeric(df_data['储能售电价(元/kWh)'], errors='coerce').fillna(0).to_numpy(float) < 0


def _data_notes(df_data, sc):
    """边界条件里的数据口径披露行 —— 读表/数据层面会让人"算不过来账"的情况, 如实写出, 不给建议。
    坑(线上真实反馈, 高唐 1-5 月): 同一项目几份文件弃电量口径不同、禁放标记有无不同, 模型又把「弃电量」
      换成「理论−实发」—— 报告不写, 用户只能对着不同的数干瞪眼。"""
    import pandas as pd
    rows = []
    dt = float(df_data.attrs.get('dt_hours', 1.0))
    ov = df_data.attrs.get('curt_override')
    if ov:
        rows.append(('项目', '弃电量口径', '已改用 理论−实发', '',
                     f"文件「弃电量」合计 {ov['file_kw_sum']*dt/1e3:,.0f} MWh 与「理论−实发」相差超过 5%, "
                     f"模型实际使用 {ov['used_kw_sum']*dt/1e3:,.0f} MWh ({ov['slots_changed']} 个时段数值变化)"))
    if sc.get('block_curt') and not STANDALONE_MODE and {'弃电量(kW)', '储能售电价(元/kWh)'} <= set(df_data.columns):
        mask = _discharge_block_mask(df_data, sc)
        T = len(df_data); nb = int(mask.sum())
        if nb == 0:
            basis = '文件没有任何「储能售电价<0」标记, 不禁放(完全允许放电)'
        else:
            curt = pd.to_numeric(df_data['弃电量(kW)'], errors='coerce').clip(lower=0).to_numpy(float)
            basis = '按「储能售电价<0」禁放'
            _ess = pd.to_numeric(df_data['储能售电价(元/kWh)'], errors='coerce').fillna(0).to_numpy(float)
            n_price = int(((_ess < 0) & (_ess > -0.999)).sum())
            if n_price:
                basis += f'; 其中 {n_price} 个时段是真实负电价(不是 -1 标记), 负价放电本身亏钱'
            unmarked = int(((curt > 0.1) & ~mask).sum())
            if unmarked:
                basis += f'; 另有 {unmarked} 个时段弃电量>0 但未标 -1, 不禁放'
        rows.append(('项目', '弃电禁放时段', f'{nb}/{T} ({nb/T:.0%})', '', basis))
    # 负电价: 充电价为负的时段按原价计(充电即有收益); 2026-09-15 前被裁成 0, 负价时段的充电收益整段丢失
    _chg_col = globals().get('CHG_PRICE_COL') or '售电价(元/kWh)'
    if _chg_col in df_data.columns:
        _cp = pd.to_numeric(df_data[_chg_col], errors='coerce').fillna(0).to_numpy(float)
        _neg = (_cp < 0) & (_cp > -0.999)
        if _neg.any():
            rows.append(('项目', '负电价时段', f'{int(_neg.sum())}/{len(df_data)}', '',
                         f'充电价为负的时段按原价计入收益(最低 {_cp[_neg].min():.4f} 元/kWh)'))

    # 场站厂用电(关口表内): 填了「负荷(kW)」就自动启用, 这里把口径写清楚, 免得看表的人
    #   把"没有电池也能省的那部分"当成储能收益
    if '负荷(kW)' in df_data.columns:
        _ld = pd.to_numeric(df_data['负荷(kW)'], errors='coerce').fillna(0).clip(lower=0)
        _dt = float(getattr(df_data, 'attrs', {}).get('dt_hours', 1.0))
        if float(_ld.sum()) > 1e-9:
            _bcol = next((c for c in ('购电价(元/kWh)', '负荷电价(元/kWh)')
                          if c in df_data.columns), None)
            _bp = pd.to_numeric(df_data[_bcol], errors='coerce').mean() if _bcol else float('nan')
            rows.append(('项目', '场站厂用电', f'{_ld.sum() * _dt / 1e4:.1f} 万kWh', '',
                         f'关口表内自用; 负荷取「负荷(kW)」列, 买网电价取「{_bcol}」'
                         f'(均值 {_bp:.4f} 元/kWh)'))
            _opt = []
            if AUX_ONLY_WHEN_NO_GEN:
                _opt.append('有发电时段不计厂用电(认为场站自供)')
            if AUX_FORCE_STORAGE:
                _opt.append('不发电时段强制场内供应(储能兜底)')
            rows.append(('项目', '厂用电口径', '、'.join(_opt) if _opt else '全时段按经济性优化', '',
                         '两个选项都没开: 发电时段的厂用电也当可优化负荷, 会用弃电/实发直供 —— '
                         '这部分降本多数项目本来就已经实现了, 看「无储基线」那一列; '
                         '若场站有发电时厂用电本来就自供, 建议开第一个选项'
                         if not _opt else ''))
            rows.append(('项目', '自用降本计入口径', '储能增量', '',
                         '计入 F 的是「自用净降本 − 无储基线」; 无储基线 = 没有电池时弃电/实发'
                         '本来就能直供的那部分, 不算储能的功劳。供厂用的放电不计杂费(不过网), '
                         '禁放时段仍可供厂用(不倒送电网)'))
        else:
            rows.append(('项目', '场站厂用电', '未启用', '',
                         '数据里有「负荷(kW)」列但全为 0 —— 填了才算自用降本'))
    return rows


def run_one_scenario(sc_key, df_data, data_days, curt, theo):
    sc = SCENARIO_DEFS[sc_key]
    print('=' * 78)
    print(f'  情景 {sc_key} 「{sc["name"]}」  {sc["desc"]}')
    print('=' * 78)
    _emit('scenario_start', scenario=sc_key, name=sc['name'])

    # Step 1: LP 扫描
    print(f'\n[1/4] LP 扫描 {len(CAP_GRID)} 点  dur={DUR}h  K26={K26}元/Wh')
    _emit('lp_scan', scenario=sc_key, total=len(CAP_GRID))
    df_scan = lp_scan(
        df_data, curt, data_days, CAP_GRID, DUR, DOD,
        CHG_EFF, DIS_EFF, sc['threshold'],
        sc['block_curt'], sc['forbid_simul'],
        sc['daily_one_cycle'], sc['daily_lp_mode'],
        CAPTURE, SHARE, K26,
        full_year_lp=sc.get('full_year_lp', False),
        daily_anchor_soc=sc.get('daily_anchor_soc', False),
        misc_fee=MISC_FEE, capacity_revenue_yr=CAPACITY_REVENUE_YR,
        standalone_mode=STANDALONE_MODE,
        chg_price_col=CHG_PRICE_COL, dis_price_col=DIS_PRICE_COL,
        allow_chg_curt=ALLOW_CHG_CURT, allow_chg_nonc=ALLOW_CHG_NONC,
        min_chg_dis_gap_h=MIN_CHG_DIS_GAP_H,
        curt_threshold=CURT_THRESHOLD,
        aux_only_when_no_gen=AUX_ONLY_WHEN_NO_GEN, aux_force_storage=AUX_FORCE_STORAGE,
        dt_hours=DT_HOURS, misc_after_capture=MISC_AFTER_CAPTURE,
        fee_wan=COMPLIANCE_FEE_WAN, fee_trigger_mw=COMPLIANCE_TRIGGER_MW)

    # Step 2: NPV 批量
    print(f'\n[2/4] {FINANCE_ENGINE.title()} NPV/IRR 计算  (mode={FINANCE_MODE})...')
    _emit('npv_batch', scenario=sc_key, total=len(df_scan),
          engine=FINANCE_ENGINE, finance_mode=FINANCE_MODE)
    t0 = time.time()
    df_scan = npv_batch(df_scan, TEMPLATE, DUR, K26, CURT_RATE,
                        engine=FINANCE_ENGINE, finance_mode=FINANCE_MODE,
                        finance_overrides=FINANCE_OVERRIDES,
                        fee_wan=COMPLIANCE_FEE_WAN, fee_trigger_mw=COMPLIANCE_TRIGGER_MW)
    print(f'  完成 {time.time()-t0:.2f}s')

    # Phase 2 加密 (边界扩张迭代):
    #   每轮在当前 best ± PHASE2_RANGE 加密;
    #   如果新 best 落在已扫区间的边界 ±1 MWh 内, 说明真最优可能在外侧 → 再扩一轮;
    #   直到新 best 不再贴边或撞到下界 (cap=1) / 达到 PHASE2_MAX_ITERS 上限.
    PHASE2_MAX_ITERS = 6   # 安全栓: 最多迭代 6 轮 (= 6 × PHASE2_RANGE = 30 MWh 扩张范围)
    rnd = 0
    # 加密步长:
    #   PHASE2_STEP > 0 → 用户显式指定 (可比网格更细, 真正"加密"细化最优点附近);
    #   否则自动取初始 CAP_GRID 相邻点差最小值 (柜子粒度; 整数网格→1 MWh; 单点→1 MWh).
    # ⚠ 默认网格 [60,80,...] 最小间隔=20, 自动步长就是 20, 看起来"没加密细";
    #   想细化最优点请把 加密步长 设小 (如 5 / 6.25 / 10).
    if PHASE2_STEP > 0:
        CAP_STEP = round(PHASE2_STEP, 6)
    else:
        _sorted_init = sorted(CAP_GRID)
        if len(_sorted_init) >= 2:
            _step_cand = min(round(_sorted_init[i+1] - _sorted_init[i], 6)
                              for i in range(len(_sorted_init) - 1))
            CAP_STEP = _step_cand if _step_cand > 0 else 1.0
        else:
            CAP_STEP = 1.0
    print(f'  [phase2] 加密步长 CAP_STEP={CAP_STEP} MWh '
          f'({"用户指定" if PHASE2_STEP > 0 else "自动=网格最小间隔"}), '
          f'范围 ±{PHASE2_RANGE} 步')

    def _round_cap(v: float) -> float:
        """归一到 CAP_STEP 网格 + 4 位小数, 避免浮点累积"""
        return round(round(v / CAP_STEP) * CAP_STEP, 4)

    while rnd < PHASE2_MAX_ITERS:
        rnd += 1
        q_best = float(df_scan.loc[df_scan['全投资NPV(万元)'].idxmax(), 'cap(MWh)'])
        z_best = float(df_scan.loc[df_scan['资本金NPV(万元)'].idxmax(), 'cap(MWh)'])
        scanned = set(round(float(v), 4) for v in df_scan['cap(MWh)'].values)

        extra_caps = sorted({
            _round_cap(ctr + off * CAP_STEP)
            for ctr in {q_best, z_best}
            for off in range(-PHASE2_RANGE, PHASE2_RANGE + 1)
            if _round_cap(ctr + off * CAP_STEP) > 0
               and _round_cap(ctr + off * CAP_STEP) not in scanned
        })
        if not extra_caps:
            break

        center_disp = sorted({round(q_best, 4), round(z_best, 4)})
        print(f'\n  Phase 2 第{rnd}轮: ±{PHASE2_RANGE}×{CAP_STEP}MWh '
               f' 中心={center_disp}  ({len(extra_caps)}点)')
        _emit('phase2_round', scenario=sc_key, round=rnd,
              center=center_disp, step_mwh=CAP_STEP,
              new_caps=extra_caps, total_scanned=len(df_scan)+len(extra_caps))
        extra_lp = lp_scan(
            df_data, curt, data_days, extra_caps, DUR, DOD,
            CHG_EFF, DIS_EFF, sc['threshold'],
            sc['block_curt'], sc['forbid_simul'],
            sc['daily_one_cycle'], sc['daily_lp_mode'],
            CAPTURE, SHARE, K26, verbose=False,
            full_year_lp=sc.get('full_year_lp', False),
            daily_anchor_soc=sc.get('daily_anchor_soc', False),
            misc_fee=MISC_FEE, capacity_revenue_yr=CAPACITY_REVENUE_YR,
        standalone_mode=STANDALONE_MODE,
        chg_price_col=CHG_PRICE_COL, dis_price_col=DIS_PRICE_COL,
        allow_chg_curt=ALLOW_CHG_CURT, allow_chg_nonc=ALLOW_CHG_NONC,
        min_chg_dis_gap_h=MIN_CHG_DIS_GAP_H,
        curt_threshold=CURT_THRESHOLD,
        aux_only_when_no_gen=AUX_ONLY_WHEN_NO_GEN, aux_force_storage=AUX_FORCE_STORAGE,
        dt_hours=DT_HOURS, misc_after_capture=MISC_AFTER_CAPTURE,
        fee_wan=COMPLIANCE_FEE_WAN, fee_trigger_mw=COMPLIANCE_TRIGGER_MW)
        extra_rows = extra_lp.to_dict('records')
        extra_rows = npv_batch_phase2(extra_rows, TEMPLATE, DUR, CURT_RATE,
                                      k26_override_fn=lambda r: K26,
                                      engine=FINANCE_ENGINE,
                                      finance_mode=FINANCE_MODE,
                                      finance_overrides=FINANCE_OVERRIDES,
                                      fee_wan=COMPLIANCE_FEE_WAN,
                                      fee_trigger_mw=COMPLIANCE_TRIGGER_MW)
        df_scan = pd.concat([df_scan, pd.DataFrame(extra_rows)], ignore_index=True)
        df_scan = df_scan.sort_values('cap(MWh)').reset_index(drop=True)

        # 边界检测: 新 best 是否贴在已扫区间 lo/hi 1 步长内?
        new_q = float(df_scan.loc[df_scan['全投资NPV(万元)'].idxmax(), 'cap(MWh)'])
        new_z = float(df_scan.loc[df_scan['资本金NPV(万元)'].idxmax(), 'cap(MWh)'])
        scanned_now = sorted(float(v) for v in df_scan['cap(MWh)'].values)
        cap_lo, cap_hi = scanned_now[0], scanned_now[-1]
        on_edge = False
        # 阈值 = 1 步长 (整数网格 → 1 MWh, 6.25 网格 → 6.25 MWh)
        edge_thresh = CAP_STEP + 1e-6
        for nb in (new_q, new_z):
            if (nb - cap_lo) <= edge_thresh and cap_lo > CAP_STEP:
                on_edge = True
                print(f'    ⚠ best={nb}MWh 贴下边界 {cap_lo} → 继续向下扩张')
            elif (cap_hi - nb) <= edge_thresh:
                on_edge = True
                print(f'    ⚠ best={nb}MWh 贴上边界 {cap_hi} → 继续向上扩张')
        if not on_edge:
            break
    if rnd >= PHASE2_MAX_ITERS:
        print(f'    ⚠ Phase2 达上限 {PHASE2_MAX_ITERS} 轮, best 仍贴边, 建议手动扩 CAP_GRID')

    print(f'\n  总扫描点={len(df_scan)}')
    print(df_scan[['cap(MWh)', 'CAPEX(万元)', 'F_折算收益(元)',
                   '全投资NPV(万元)', '全投资IRR(%)', '全投资回收期(年)',
                   '资本金NPV(万元)', '资本金IRR(%)', '资本金回收期(年)']].to_string(index=False))

    # Step 3: 平台期
    _, _, pq_lo, pq_hi = plateau(df_scan, '全投资NPV(万元)')
    _, _, pz_lo, pz_hi = plateau(df_scan, '资本金NPV(万元)')

    # 单调性检测: 若 NPV 在扫描区间内单调, 当前 best 必落在端点 → 真最优在区间外
    def _detect_monotone(col):
        vals = df_scan.sort_values('cap(MWh)')[col].values
        if len(vals) < 3: return None
        diffs = np.diff(vals)
        if (diffs <= 1e-6).all():    return 'down'  # cap↑ → NPV↓
        if (diffs >= -1e-6).all():   return 'up'    # cap↑ → NPV↑
        return None
    mono_q = _detect_monotone('全投资NPV(万元)')
    mono_z = _detect_monotone('资本金NPV(万元)')
    if mono_q == 'down' or mono_z == 'down':
        print(f'\n  ⚠⚠⚠ NPV 在 [{int(df_scan["cap(MWh)"].min())},{int(df_scan["cap(MWh)"].max())}] '
              f'单调递减 → 经济不可行, 真最优在扫描区间外侧 (容量越小越好). '
              f'请参考造价上限或调低 K26.')
    elif mono_q == 'up' or mono_z == 'up':
        print(f'\n  ⚠ NPV 单调递增 → 真最优在扫描区间右侧, 建议扩 CAP_GRID 上限')
    best_q = df_scan.loc[df_scan['全投资NPV(万元)'].idxmax()]
    best_z = df_scan.loc[df_scan['资本金NPV(万元)'].idxmax()]
    def _f(v, fmt='.2f'):
        return format(v, fmt) if v is not None and (isinstance(v, (int, float))) else '—'
    print(f'\n★ 全投NPV最优: {best_q["cap(MWh)"]}MWh / NPV={_f(best_q["全投资NPV(万元)"], ".1f")}万 '
          f'IRR={_f(best_q["全投资IRR(%)"])}% 回收={_f(best_q["全投资回收期(年)"])}年  '
          f'平台期=[{pq_lo},{pq_hi}]MWh')
    print(f'★ 资金NPV最优: {best_z["cap(MWh)"]}MWh / NPV={_f(best_z["资本金NPV(万元)"], ".1f")}万 '
          f'IRR={_f(best_z["资本金IRR(%)"])}% 回收={_f(best_z["资本金回收期(年)"])}年  '
          f'平台期=[{pz_lo},{pz_hi}]MWh')

    # 光储一体: 扫描表每行叠加光伏, 按光储一体全投资税后 NPV 推荐容量
    pvi = None
    if PV_INTEGRATED:
        df_scan, _pv_only, _pv_res = PVI.integrate_scan(df_scan, PV_IN, DUR, K26, cfg=PVI_CFG,
                                                        premium=PV_PREM['premium'])
        _best_pv = PVI.pick_best(df_scan, _pv_only)
        pvi = dict(pv_only=_pv_only, res=_pv_res, best=_best_pv, quote=None)
        # 造价区间 × 6% 最低机制电价反求 × 前线报价速查 (pv_quote_grid, 2026-11-13); 失败不影响主结果
        try:
            import pv_quote_grid as PQG
            _q = PQG.run(df_scan, PV_BASE, PVI_CFG, DUR, K26, PV_PREM['premium'])
            PQG.add_floor_column(df_scan, _q)
            pvi['quote'] = _q
            _qb = next((r for r in _q['rows'] if r['is_base']), None)
            print(f'  ★ 6%最低机制电价: {len(_q["rows"])} 组造价; 基准造价 '
                  + (f'{_qb["quote"]:.4f} 元/kWh @ {_qb["cap"]:g}MWh' if _qb and _qb['quote'] is not None else '无解'))
        except Exception as _e:
            import traceback; traceback.print_exc()
            print(f'  ⚠ 最低机制电价反求失败(主结果照出): {_e}')
        _po = _pv_only['indicators']
        print(f'\n★ 光储一体: 纯光伏 全投资IRR税后 {_po["IRR_after"]*100:.2f}% NPV {_po["NPV_after"]:.1f}万; '
              + (f'推荐储能 {_best_pv["cap(MWh)"]}MWh → 光储一体 IRR {_best_pv["光储一体全投资IRR税后(%)"]}% '
                 f'NPV {_best_pv["光储一体全投资NPV税后(万元)"]}万 (储能增量 IRR {_best_pv["储能增量IRR税后(%)"]}%)'
                 if _best_pv is not None else '所有储能容量都不如纯光伏 → 不配储'))

    # Step 4: 造价反求
    print(f'\n[3/4] 造价反求 (8/10/15 年)...')
    _emit('capex_back', scenario=sc_key)
    df_cx_q = capex_back(f'全投@{best_q["cap(MWh)"]}MWh', best_q['cap(MWh)'],
                         best_q['F_折算收益(元)'], best_q['年循环'],
                         DUR, DOD, RTE, CURT_RATE, TEMPLATE,
                         engine=FINANCE_ENGINE, finance_mode=FINANCE_MODE,
                         finance_overrides=FINANCE_OVERRIDES)
    df_cx_z = capex_back(f'资金@{best_z["cap(MWh)"]}MWh', best_z['cap(MWh)'],
                         best_z['F_折算收益(元)'], best_z['年循环'],
                         DUR, DOD, RTE, CURT_RATE, TEMPLATE,
                         engine=FINANCE_ENGINE, finance_mode=FINANCE_MODE,
                         finance_overrides=FINANCE_OVERRIDES)

    # Step 5: 推荐点 log (光储一体时用光储一体推荐容量)
    # 2026-11-24: 原来取 95% 平台期上界(pq_hi), 与汇总表/边界条件「★全投资最优」(best_q) 对不上
    #   (临清 9f1d270f9262: ★推荐 页 320/140MWh vs 全投资最优 260/120)。改为与汇总同口径: 全投资 NPV 最高点。
    _log_cap = float(best_q['cap(MWh)'])
    if pvi and pvi['best'] is not None:
        _log_cap = float(pvi['best']['cap(MWh)'])
    print(f'\n[4/4] 生成 {_log_cap}MWh 小时级 log...')
    _emit('gen_log', scenario=sc_key, cap=int(_log_cap))
    log_df = gen_log(df_data, _log_cap, DUR, DOD, CHG_EFF, DIS_EFF,
                     sc['threshold'], sc['block_curt'], sc['forbid_simul'],
                     sc['daily_one_cycle'], sc['daily_lp_mode'],
                     full_year_lp=sc.get('full_year_lp', False),
                     daily_anchor_soc=sc.get('daily_anchor_soc', False),
                     aux_only_when_no_gen=AUX_ONLY_WHEN_NO_GEN,
                     aux_force_storage=AUX_FORCE_STORAGE,
                     # 以下与 lp_scan 同参: 底稿就是扫描表那一点的调度(独储变换/价格列/禁充禁放都要一致)
                     standalone_mode=STANDALONE_MODE,
                     chg_price_col=CHG_PRICE_COL, dis_price_col=DIS_PRICE_COL,
                     allow_chg_curt=ALLOW_CHG_CURT, allow_chg_nonc=ALLOW_CHG_NONC,
                     min_chg_dis_gap_h=MIN_CHG_DIS_GAP_H,
                     curt_threshold=CURT_THRESHOLD,
                     dt_hours=DT_HOURS)

    # 边界条件
    soc_lo = round((1 - DOD) / 2 * 100, 1); soc_hi = round((1 + DOD) / 2 * 100, 1)
    bc_rows = [
        ('项目', '数据文件', os.path.basename(DATA_FILE), '', PROJECT),
        # curt 是逐槽 kW 求和, 必须 × 步长才是电量; 15min 数据不乘会显示成 4 倍(高唐 1-5 月: 181 GWh vs 真实 45 GWh)
        ('项目', '数据天数', f'{data_days:.1f}', 'd',
         f'弃电={curt*float(df_data.attrs.get("dt_hours", 1.0))/1e6:.2f}GWh 弃电率={curt/theo:.1%}'),
        *_data_notes(df_data, sc),
        *[('数据', '外挂电价对齐', '', '', n) for n in PRICE_ALIGN_NOTES],
        ('推荐', '推荐口径', '全投资NPV最高', '',
         '「★推荐」逐时 log 页 = 汇总表 ★全投资最优 容量(全投资 NPV 最高点); '
         '95%平台期 = NPV ≥ 最高值 95% 的容量区间, 仅供取舍参考, 不是推荐点; 光储一体投资时 log 页 = 光储一体推荐容量'),
        ('情景', '名称',     sc['name'],            '', sc_key),
        ('情景', '描述',     sc['desc'],            '', ''),
        ('储能', 'K26',      K26,                   '元/Wh', ''),
        ('储能', 'DOD',      DOD,                   '', f'SOC [{soc_lo}%,{soc_hi}%]'),
        ('储能', '充放效率', f'{CHG_EFF}/{DIS_EFF}', '', f'RTE={RTE:.4f}'),
        ('储能', '时长',     DUR,                   'h', ''),
        ('LP',   '价差门槛', sc['threshold'],       '元/kWh', ''),
        ('LP',   '弃电禁放', sc['block_curt'],      '', ''),
        ('LP',   '日LP模式', sc['daily_lp_mode'],   '', '365日独立LP, 日首尾SOC闭环' if sc['daily_lp_mode'] else '跨月LP'),
        ('LP',   '互斥充放', sc['forbid_simul'],    '', ''),
        ('财评', '捕获率',   CAPTURE,               '', ''),
        ('财评', '分成比例', SHARE,                 '', ''),
        *_finance_notes(),
    ]
    title_extra = f'情景{sc_key}「{sc["name"]}」 dur={DUR}h DOD={DOD} K26={K26} thr={sc["threshold"]}'

    out_file = os.path.join(OUT_DIR,
        f'光储优化_{int(DUR)}h_情景{sc_key}_{sc["name"]}_{DATE_TAG}.xlsx')
    out_path = write_xlsx(
        out_file, PROJECT, title_extra, bc_rows,
        df_scan, best_q, best_z, pq_lo, pq_hi, pz_lo, pz_hi,
        df_cx_q, df_cx_z, log_df, _log_cap, DUR, curt, theo,
        finance_mode=FINANCE_MODE, finance_overrides=FINANCE_OVERRIDES, k26=K26)
    pvi_out, pvi_files = None, []
    if pvi:
        _b = pvi['best']
        _bres = pvi['res'][float(_b['cap(MWh)'])] if _b is not None else None
        _summ = PVI.summary_rows(PV_BASE, PVI_CFG, pvi['pv_only'], _b, _bres, PV_PREM)
        _ann_pv = PVI.annual_table(pvi['pv_only'])
        _ann_best = PVI.annual_table(_bres, pvi['pv_only']) if _bres else None
        PVI.write_sheets(out_path, _summ, df_scan, _ann_best, _ann_pv)
        if pvi.get('quote'):
            import pv_quote_grid as PQG
            PQG.write_sheets(out_path, pvi['quote'])
        _rep = os.path.join(OUT_DIR, f'光储一体经评报告_{int(DUR)}h_情景{sc_key}_{DATE_TAG}.docx')
        PVI.write_report(_rep, PROJECT, sc, DUR, K26, PV_BASE, PVI_CFG, PV_PREM, pvi['pv_only'],
                         df_scan, _b, _bres, _summ, bc_rows, quote=pvi.get('quote'))
        pvi_files.append(os.path.basename(_rep))
        _po = pvi['pv_only']['indicators']
        pvi_out = {
            'settings': PVI_CFG, 'premium_per_kwh': PV_PREM['premium'],
            'pv_baseline': PV_BASE,
            'pv_only': {k: _to_jsonable(v) for k, v in _po.items()},
            'best_cap_mwh': (float(_b['cap(MWh)']) if _b is not None else 0.0),
            'best': (_to_jsonable(_bres['indicators']) if _bres else None),
            'report': os.path.basename(_rep),
            'quote': (_to_jsonable(PQG.to_json(pvi['quote'])) if pvi.get('quote') else None),
        }
    print(f'\n✓ 情景{sc_key} 完成: {os.path.basename(out_path)}')
    _emit('scenario_done', scenario=sc_key, file=os.path.basename(out_path))

    # 提取造价反求结果为 dict
    def _cx_dict(df):
        if df is None: return {}
        row = df.iloc[0]
        return {f'{tgt}y': _to_jsonable(row.get(f'造价_{tgt}年(元/Wh)'))
                for tgt in CAPEX_TARGETS}

    warnings = []
    if mono_q == 'down' or mono_z == 'down':
        warnings.append({
            'level': 'critical',
            'code':  'monotone_down',
            'msg':   'NPV 在扫描区间内单调递减; 经济不可行, 真最优容量在扫描下界外侧, 请参考造价上限或下调 K26',
        })
    elif mono_q == 'up' or mono_z == 'up':
        warnings.append({
            'level': 'warning',
            'code':  'monotone_up',
            'msg':   'NPV 单调递增, 建议扩大 CAP_GRID 上限',
        })

    return {
        'key':    sc_key,
        'name':   sc['name'],
        'config': {k: v for k, v in sc.items() if k != 'desc'},
        'desc':   sc['desc'],
        'scan':   _to_jsonable(df_scan),
        'best_q': _to_jsonable(best_q.to_dict()),
        'best_z': _to_jsonable(best_z.to_dict()),
        'plateau_q': {'lo': int(pq_lo), 'hi': int(pq_hi)},
        'plateau_z': {'lo': int(pz_lo), 'hi': int(pz_hi)},
        'monotone': {'q': mono_q, 'z': mono_z},
        'warnings': warnings,
        'capex_back': {'best_q': _cx_dict(df_cx_q), 'best_z': _cx_dict(df_cx_z)},
        'file':   os.path.basename(out_path),
        **({'pv_integrated': pvi_out, 'extra_files': pvi_files} if pvi_out else {}),
    }


PRICE_ALIGN_NOTES = []      # 外挂电价对齐说明, 写进边界条件


def _ranges_text(ts, dt_h, limit=6):
    """时间戳 → '2025-06-01 00:00~2025-06-03 23:45、…' (连续格并成一段)"""
    ts = pd.Series(pd.to_datetime(ts)).sort_values().reset_index(drop=True)
    if ts.empty:
        return ''
    step = pd.Timedelta(hours=float(dt_h))
    brk = ts.diff() > step * 1.01
    seg = brk.cumsum()
    parts = [f'{g.iloc[0]:%Y-%m-%d %H:%M}~{g.iloc[-1]:%Y-%m-%d %H:%M}' for _, g in ts.groupby(seg)]
    return '、'.join(parts[:limit]) + (f' 等 {len(parts)} 段' if len(parts) > limit else '')


def _align_ext_price(df_main, path, kind, col):
    """外挂电价数据集按时间戳对齐到主数据。返回 (逐格价格 ndarray, 在电价范围内 bool ndarray, 说明)。
    交集内缺价 → DataError; 交集外的格由调用方截掉。"""
    ext, *_ = load_standard_data(path)
    name = os.path.basename(path)
    if col not in ext.columns:
        raise DataError(f'{kind}数据集 {name} 没有 "{col}" 列, 有: {[c for c in ext.columns if "价" in str(c)]}')
    ts_m = pd.to_datetime(df_main['datetime']).reset_index(drop=True)
    ts_e = pd.to_datetime(ext['datetime']).reset_index(drop=True)
    dt_m = float(df_main.attrs.get('dt_hours', 1.0)); dt_e = float(ext.attrs.get('dt_hours', 1.0))
    step_m = pd.Timedelta(hours=dt_m); step_e = pd.Timedelta(hours=dt_e)
    if len(ext) == len(df_main) and (ts_e.values == ts_m.values).all():
        return ext[col].to_numpy(dtype=float), np.ones(len(df_main), dtype=bool), f'{kind}: {name} 与主数据逐格同时间, 直接用'
    if ts_e.duplicated().any():
        raise DataError(f'{kind}数据集 {name} 有 {int(ts_e.duplicated().sum())} 个重复时间戳, 无法对齐')
    s = pd.Series(pd.to_numeric(ext[col], errors='coerce').to_numpy(dtype=float), index=ts_e).sort_index()
    if step_e > step_m:                       # 粗 → 细: 取所在时段
        key = ts_m.dt.floor(step_e)
        v = s.reindex(key.values).to_numpy()
        how = f'{dt_e:g}h 价摊到 {dt_m * 60:g}min'
    elif step_e < step_m:                     # 细 → 粗: 均值, 有禁放标记整格 −1
        g = s.groupby(s.index.floor(step_m))
        agg = g.mean().where(g.min() >= 0, -1.0)
        v = agg.reindex(ts_m.values).to_numpy()
        how = f'{dt_e * 60:g}min 价取 {dt_m:g}h 均值'
    else:
        v = s.reindex(ts_m.values).to_numpy()
        how = '同粒度按时间戳'
    lo = max(ts_m.min(), ts_e.min()); hi = min(ts_m.max() + step_m, ts_e.max() + step_e)
    cov = ((ts_m >= lo) & (ts_m < hi)).to_numpy()
    hole = cov & np.isnan(v)
    rng = (f'主数据 {ts_m.min():%Y-%m-%d %H:%M}~{ts_m.max():%Y-%m-%d %H:%M} ({len(ts_m)} 格, {dt_m * 60:g}min), '
           f'{kind}数据集 {name} {ts_e.min():%Y-%m-%d %H:%M}~{ts_e.max():%Y-%m-%d %H:%M} ({len(ts_e)} 格, {dt_e * 60:g}min)')
    if hole.any():
        raise DataError(f'{kind}对不上: {rng}; 交集内有 {int(hole.sum())} 格找不到电价 '
                        f'(缺 {int(hole.sum()) * dt_m:g} 小时), 缺的时段: {_ranges_text(ts_m[hole], dt_m)}。'
                        f'请补齐电价数据集这几段, 或换一份覆盖主数据期间的电价')
    note = f'{kind}: {rng}; {how}; 交集内 {int(cov.sum())} 格全部对上'
    return v, cov, note


def main():
    global CHG_PRICE_COL, DIS_PRICE_COL   # 可能被价格数据集覆盖逻辑改写
    global PV_IN, PV_BASE, PV_PREM
    t_start = time.time()
    print('▌ 双情景定容优化')
    print(f'  DATA_FILE = {DATA_FILE}')
    print(f'  TEMPLATE  = {TEMPLATE}')
    print(f'  PROJECT   = {PROJECT}')
    print(f'  情景      = {SCENARIOS}')
    print(f'  cap 网格  = {CAP_GRID}')
    _emit('boot', scenarios=SCENARIOS, cap_grid=CAP_GRID,
          data_file=os.path.basename(DATA_FILE), project=PROJECT)

    df_data, data_days, actual, curt, theo = load_standard_data(DATA_FILE)
    # 厂用电模式要走 MILP(充放互斥), 单点从 ~1s 涨到 ~8s, 整轮扫描可能超过默认 20 分钟超时。
    #   这里先告诉 worker 放宽超时, 免得算到一半被强杀。
    if '负荷(kW)' in df_data.columns:
        try:
            import pandas as _pd
            if float(_pd.to_numeric(df_data['负荷(kW)'], errors='coerce').fillna(0).clip(lower=0).sum()) > 1e-9:
                _emit('slow_mode', reason='场站厂用电 → MILP 充放互斥', timeout_hint_s=5400)
        except Exception:
            pass
    _dt_show = float(df_data.attrs.get('dt_hours', 1.0))      # curt 是 kW 求和, × 步长才是电量
    print(f'\n  行数={len(df_data)}  天数={data_days:.1f}  弃电={curt*_dt_show/1e6:.2f}GWh  弃电率={curt/theo:.1%}')
    _emit('data_loaded', rows=len(df_data), days=float(data_days),
          curt_gwh=float(curt*_dt_show/1e6), curt_rate=float(curt/theo) if theo else None)

    # ── 输入校核 (只读诊断, 不改数据; 校核本身出错不影响测算) ──
    global INPUT_CHECK
    try:
        import input_check as _IC
        INPUT_CHECK = _IC.check_standard_data(
            df_data, station_cap_kw=(float(_stn_mw) * 1000 if _stn_mw else None),
            task='standalone' if STANDALONE_MODE else 'storage')
        if os.environ.get('CHG_PRICE_DATASET', '').strip() or os.environ.get('DIS_PRICE_DATASET', '').strip():
            INPUT_CHECK = _IC.ext_price_given(INPUT_CHECK)
        print('\n' + _IC.format_report(INPUT_CHECK))
        _emit('input_check', n_error=INPUT_CHECK['n_error'], n_warning=INPUT_CHECK['n_warning'],
              items=[{'level': d['level'], 'code': d['code'], 'title': d['title']} for d in INPUT_CHECK['findings']])
    except Exception as _e:
        INPUT_CHECK = None
        print(f'  [输入校核] 跳过 (校核出错, 不影响测算): {_e!r}')

    # ── 独储: 上下网电价 可以从另一个 xlsx 的'储能售电价'列拼进来 ──
    # CHG_PRICE_DATASET / DIS_PRICE_DATASET 是文件绝对路径 (worker 已 resolve)
    _CHG_PRICE_DATASET = os.environ.get('CHG_PRICE_DATASET', '').strip()
    _DIS_PRICE_DATASET = os.environ.get('DIS_PRICE_DATASET', '').strip()
    _ESS_COL = '储能售电价(元/kWh)'
    # 2026-11-24: 外挂电价数据集按时间戳对齐 (原来要求行数完全相同: 峨山 15min 20,544 格 vs 山东逐时 3,528 小时直接失败)
    #   粗→细: 主数据每格取所在的电价时段 (逐时价摊到 4 个 15min); 细→粗: 取均值, 时段内有 −1 禁放标记就整格 −1。
    #   时间范围取两者交集, 主数据在交集外的部分截掉并明说; 交集内对不上的格直接报错 (写明缺几格、哪几段)。
    global PRICE_ALIGN_NOTES
    _ext = {}
    for _kind, _path in (('充电价', _CHG_PRICE_DATASET), ('放电价', _DIS_PRICE_DATASET)):
        if _path:
            # 请求里给了 chg/dis_price_col 且外挂数据集有这一列 → 用它; 否则沿用老口径取「储能售电价」
            #   (外挂表的「储能售电价」带的是别的场站的 −1 禁放标记, 峨山借山东电价时 36% 时段被误禁)
            _want = CHG_PRICE_COL if _kind == '充电价' else DIS_PRICE_COL
            _cols = list(load_standard_data(_path)[0].columns)
            _use = _want if (_want and _want in _cols) else _ESS_COL
            _v, _cov, _note = _align_ext_price(df_data, _path, _kind, _use)
            _note += f'; 取列「{_use}」'
            _ext[_kind] = (_v, _cov, _path, _use)
            PRICE_ALIGN_NOTES.append(_note)
    if _ext:
        _keep = np.ones(len(df_data), dtype=bool)
        for _v, _cov, *_ in _ext.values():
            _keep &= _cov
        if not _keep.any():
            raise DataError('外挂电价数据集与主数据时间完全不重叠: ' + '; '.join(PRICE_ALIGN_NOTES))
        if not _keep.all():
            _ts = df_data['datetime']
            _cut = int((~_keep).sum())
            _msg = (f'主数据 {_ts.min():%Y-%m-%d %H:%M}~{_ts.max():%Y-%m-%d %H:%M} 中 {_cut} 格不在外挂电价范围内, '
                    f'已按交集截取为 {_ts[_keep].min():%Y-%m-%d %H:%M}~{_ts[_keep].max():%Y-%m-%d %H:%M} ({int(_keep.sum())} 格); '
                    f'截掉: {_ranges_text(_ts[~_keep], df_data.attrs.get("dt_hours", 1.0))}')
            print('  ⚠ ' + _msg)
            PRICE_ALIGN_NOTES.append(_msg)
            _attrs = dict(df_data.attrs)
            df_data = df_data.loc[_keep].reset_index(drop=True)
            df_data.attrs.update(_attrs)
            for _k in list(_ext):
                _v, _cov, _pth, _u = _ext[_k]
                _ext[_k] = (_v[_keep], _cov[_keep], _pth, _u)
            data_days = float(df_data['日期'].dt.normalize().nunique())
            actual = df_data['风光实发功率(kW)'].clip(lower=0).sum()
            curt = df_data['弃电量(kW)'].clip(lower=0).sum()
            theo = (df_data['风光理论功率(kW)'].clip(lower=0).sum() if '风光理论功率(kW)' in df_data.columns
                    else actual + curt)
            _emit('price_align_trim', rows=len(df_data), days=data_days, cut=_cut)
        for _kind, (_v, _cov, _pth, _use) in _ext.items():
            _col = '_chg_price_override' if _kind == '充电价' else '_dis_price_override'
            if _kind == '放电价' and _ESS_COL in df_data.columns:
                # 禁放标记属于本场站: 主数据「储能售电价」−1 的格, 外挂放电价也置 −1
                _blk = (pd.to_numeric(df_data[_ESS_COL], errors='coerce') < 0).to_numpy()
                if _blk.any():
                    _v = np.where(_blk, -1.0, _v)
                    PRICE_ALIGN_NOTES.append(f'放电价: 沿用主数据 {int(_blk.sum())} 格禁放标记(−1)')
            df_data[_col] = _v
            if _kind == '充电价':
                CHG_PRICE_COL = _col
            else:
                DIS_PRICE_COL = _col
            print(f'  ⚡ {_kind}: 用 {os.path.basename(_pth)} 的 "{_use}" 列 (按时间戳对齐)')
        _emit('price_align', notes=PRICE_ALIGN_NOTES)

    # ── 需求 3: 时段禁充/禁放 (用 ±999 改价格列实现, 不动 LP) ──
    # 不在允许列表里的小时: 充电列 += +999 (LP 不会去买), 放电列 = -1 (LP 不会去卖)
    if ALLOWED_CHARGE_HOURS is not None or ALLOWED_DISCHARGE_HOURS is not None:
        _hour = df_data['datetime'].dt.hour.values if 'datetime' in df_data.columns \
                else np.arange(len(df_data)) % 24
        # 充电列名 (默认 售电价, 或 CHG_PRICE_COL 已设的覆盖列)
        _chg_target = CHG_PRICE_COL or '售电价(元/kWh)'
        _dis_target = DIS_PRICE_COL or ('储能售电价(元/kWh)'
                       if '储能售电价(元/kWh)' in df_data.columns else '售电价(元/kWh)')
        if ALLOWED_CHARGE_HOURS is not None:
            _allowed_chg = set(ALLOWED_CHARGE_HOURS)
            _ban_mask = np.array([h not in _allowed_chg for h in _hour])
            if _ban_mask.any() and _chg_target in df_data.columns:
                # 拷一份再改, 不动主数据
                df_data['_chg_with_ban'] = df_data[_chg_target].values.copy()
                df_data.loc[_ban_mask, '_chg_with_ban'] = 999.0
                CHG_PRICE_COL = '_chg_with_ban'
                print(f'  ⏰ 充电时段限制: 仅允许 {sorted(_allowed_chg)} 时, '
                      f'禁充 {_ban_mask.sum()} 小时 (充电价 +999)')
        if ALLOWED_DISCHARGE_HOURS is not None:
            _allowed_dis = set(ALLOWED_DISCHARGE_HOURS)
            _ban_mask = np.array([h not in _allowed_dis for h in _hour])
            if _ban_mask.any() and _dis_target in df_data.columns:
                df_data['_dis_with_ban'] = df_data[_dis_target].values.copy()
                df_data.loc[_ban_mask, '_dis_with_ban'] = -1.0
                DIS_PRICE_COL = '_dis_with_ban'
                print(f'  ⏰ 放电时段限制: 仅允许 {sorted(_allowed_dis)} 时, '
                      f'禁放 {_ban_mask.sum()} 小时 (放电价 -1)')

    # ── 光储一体: 光伏基线 + (场景二) 储能多上网的电也拿机制补差 ──
    if PV_INTEGRATED:
        _dtp = float(df_data.attrs.get('dt_hours', 1.0))
        PV_BASE = PVI.pv_baseline(df_data, data_days, _dtp)
        PV_IN, PV_PREM = PVI.pv_inputs(PV_BASE, PVI_CFG)
        print(f'  ☀ 光储一体: 光伏首年上网 {PV_BASE["gen_mwh"]:,.0f} MWh, 现货捕获价 {PV_BASE["capture_price"]:.4f}, '
              f'机制补差 {PV_PREM["premium"]:.4f} 元/kWh ({"储能也拿" if PVI_CFG["mech_to_storage"] else "储能不拿"}), '
              f'执行 {PVI_CFG["mech_years"]} 年, 期满后收入 × {PVI_CFG["post_mech_factor"]:g}')
        if PVI_CFG['mech_to_storage'] and PV_PREM['premium'] > 0:
            _prem = PV_PREM['premium']
            _ct = CHG_PRICE_COL or '售电价(元/kWh)'
            _dc = DIS_PRICE_COL or ('储能售电价(元/kWh)' if '储能售电价(元/kWh)' in df_data.columns else '售电价(元/kWh)')
            _c = df_data[_ct].values.astype(float); _d = df_data[_dc].values.astype(float)
            df_data['_chg_mech'] = np.where(_c < 900, _c + _prem, _c)        # 禁充哨兵 999 不动
            df_data['_dis_mech'] = np.where(_d > -0.999, _d + _prem, _d)     # 禁放标记 -1 不动
            CHG_PRICE_COL, DIS_PRICE_COL = '_chg_mech', '_dis_mech'
            print(f'    储能充/放电价都加 {_prem:.4f} (净上网每度拿补差)')

    # ── 需求 2/4: 通道开关 + 充放间隔的状态打印 ──
    if not ALLOW_CHG_CURT:
        print('  禁用充弃电通道 (chg_c)')
    if not ALLOW_CHG_NONC:
        print('  禁用充转移电通道 (chg_n)')
    if MIN_CHG_DIS_GAP_H > 0:
        print(f'  MILP 启用: 充放动作最小间隔 {MIN_CHG_DIS_GAP_H} 小时')

    results = {}
    for k in SCENARIOS:
        if k not in SCENARIO_DEFS:
            print(f'!! 未知情景 {k}, 跳过'); continue
        results[k] = run_one_scenario(k, df_data, data_days, curt, theo)

    if INPUT_CHECK:                       # 输入校核的错误/注意项并进每个情景的告警, 网页结果页直接显示
        import input_check as _IC
        for r in results.values():
            r['warnings'] = _IC.as_scenario_warnings(INPUT_CHECK) + list(r.get('warnings') or [])

    # ── 落 result.json (API 用) ──
    summary = {
        'project':   PROJECT,
        'date_tag':  DATE_TAG,
        'duration_s': round(time.time() - t_start, 1),
        'sizing': {
            'dur': DUR, 'DOD': DOD, 'K26': K26,
            'chg_eff': CHG_EFF, 'dis_eff': DIS_EFF,
            'capture': CAPTURE, 'share': SHARE,
            'cap_grid': CAP_GRID, 'phase2_range': PHASE2_RANGE,
            'curt_rate_template': CURT_RATE,
        },
        'dataset': {
            'name':       os.path.basename(DATA_FILE),
            'rows':       len(df_data),
            'days':       float(data_days),
            'curt_gwh':   float(curt/1e6),
            'curt_rate':  float(curt/theo) if theo else None,
        },
        'scenarios': results,
        'input_check': INPUT_CHECK,
        'files': [r['file'] for r in results.values()] + [f for r in results.values() for f in r.get('extra_files', [])],
    }
    result_path = os.path.join(OUT_DIR, f'result_{DATE_TAG}.json')
    with open(result_path, 'w', encoding='utf-8') as fp:
        json.dump(summary, fp, ensure_ascii=False, indent=2)

    print('\n' + '=' * 78)
    print('全部情景完成. 输出:')
    for r in results.values(): print(f'  • {r["file"]}')
    print(f'  • {os.path.basename(result_path)}')
    _emit('done', duration_s=summary['duration_s'],
          result_json=os.path.basename(result_path),
          files=summary['files'])


if __name__ == '__main__':
    try:
        main()
    except DataError as e:
        # 用户数据问题(空单元格/缺日期时等): 只报中文说明, 不打 traceback —— traceback 用户看不懂,
        #   还会把说明挤出网页错误框(网页只显示日志末尾 30 行的前 1500 字)
        print(f'\n✗ 数据有误, 已停止计算:\n{e}', flush=True)
        _emit('error', error=str(e))
        sys.exit(1)
    except Exception as e:
        import traceback
        sys.stdout.flush()
        traceback.print_exc()
        sys.stderr.flush()
        _emit('error', error=f'{type(e).__name__}: {e}')
        sys.exit(1)
