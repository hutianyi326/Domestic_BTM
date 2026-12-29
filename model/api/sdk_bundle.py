# -*- coding: utf-8 -*-
"""api/sdk_bundle.py — 网页「API 接入」下载的 notebook 包 (2026-10-27)

用户在网页上选功能 → 签发一个绑定其邮箱的个人 token (api/tokens.py) → 这里拼一个 zip:
    <功能名>/
      <功能名>.ipynb   token 内建, 从上到下运行即可: 上传参考输入 → 提交测算 → 等结果 → 下载结果表
      参考输入/...      平台自带的已验证样例, 照着格式换成自己的数据
      README.md / requirements.txt

参数默认值与网页对应页面一致 (改网页默认值时这里同步改):
  standalone   ← app.py 「独立储能」tab
  kaohe        ← app.py render_kaohe_option (风光储一体 · 考核模拟)
  green_direct ← app.py 「绿电直连 · 定容反价」(参数默认全按标准输入文件)
"""
import io
import json
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

_DATA = Path(__file__).resolve().parent.parent / 'data'

KINDS = {
    'kaohe': {
        'title': '风电配储定容测算（含免考核）',
        'blurb': '风电场配储，按山东两个细则把偏差考核减免计入收益，扫描一组容量给出定容表和经评。',
        'endpoint': '/kaohe/sizing',
        'area': 'storage',
        'sample': _DATA / 'kaohe' / '峨山盛荣_风电49.9MW_15min_v11弃电.xlsx',
        'runtime': '约 2~5 分钟',
    },
    'standalone': {
        'title': '独立储能单点测算',
        'blurb': '给定一个储能容量/时长，按独储口径（节点价充放、杂费按充电量、容量电价补贴）算收益和经评。',
        'endpoint': '/jobs',
        'area': 'storage',
        'sample': _DATA / '_samples' / '样例数据_风光储一体_100MW风电场.xlsx',
        'runtime': '约 1~6 分钟（数据带厂用电列时生成逐时底稿较慢）',
    },
    'green_direct': {
        'title': '绿电直连测算',
        'blurb': '绿电直连（风光储一体直供）定容，并按目标 IRR 反求直供电价，出现金流与测算报告。',
        'endpoint': '/green-direct/standard-size-reverse',
        'area': 'green_direct',
        'sample': _DATA / '_samples' / '样例数据_绿电直连.xlsx',
        'runtime': '指定容量约 1 分钟；自动定容约 3~5 分钟',
    },
}


# ══════════════════════════════════════════════════════════════
# notebook 各格
# ══════════════════════════════════════════════════════════════
_HELPERS = r'''# 工具函数（一般不用改）
import base64, json, time
from pathlib import Path
from urllib.parse import quote

import requests
import pandas as pd

pd.set_option('display.max_rows', 200)
pd.set_option('display.max_columns', 50)
S = requests.Session()
S.headers.update({'X-API-Token': TOKEN})


def api(method, path, **kw):
    """调接口; 出错时把服务器给的原因直接抛出来。"""
    kw.setdefault('timeout', 180)
    r = S.request(method, BASE_URL.rstrip('/') + path, **kw)
    if r.status_code >= 400:
        try:
            msg = r.json().get('detail', r.text)
        except Exception:
            msg = r.text
        raise RuntimeError(f'{method} {path} → HTTP {r.status_code}: {msg}')
    return r


def upload(local_path, area):
    """把本地文件传到你自己的用户空间, 返回提交测算时用的 path。
    同名同内容直接复用; 同名但内容不同不会覆盖, 服务器自动另存为 xxx_2.xlsx。"""
    p = Path(local_path)
    r = api('POST', '/me/files', json={'area': area, 'name': p.name,
                                       'content_b64': base64.b64encode(p.read_bytes()).decode()}).json()
    note = ('（服务器上已有同一份文件, 直接复用）' if r['reused']
            else (f"（服务器上已有同名但内容不同的文件, 这份另存为 {r['name']}）" if r['renamed'] else ''))
    print(f"已上传 {p.name} → {r['path']} {note}")
    return r['path']


def wait(job_id, every=5, timeout_min=120):
    """轮询直到任务结束, 进度有变化才打印一行。"""
    t0, last = time.time(), None
    while True:
        j = api('GET', f'/jobs/{job_id}').json()
        pg = {k: v for k, v in (j.get('progress') or {}).items() if v not in (None, '', [], {})}
        msg = f"{j['status']}  " + json.dumps(pg, ensure_ascii=False)[:160]
        if msg != last:
            print(f'[{time.time() - t0:5.0f}s] {msg}')
            last = msg
        if j['status'] in ('done', 'error', 'cancelled'):
            break
        if time.time() - t0 > timeout_min * 60:
            raise TimeoutError(f'等了 {timeout_min} 分钟还没完, 任务号 {job_id}, 稍后可用 wait("{job_id}") 接着等')
        time.sleep(every)
    if j['status'] != 'done':
        raise RuntimeError(f"任务 {job_id} 结束状态 = {j['status']}:\n{(j.get('error') or '')[-2000:]}")
    print(f'完成, 用时 {time.time() - t0:.0f}s')
    return j


def download_all(job_id, out_dir=None):
    """把任务产出的文件全部下载到 结果/<任务号>/ 。"""
    out = Path(out_dir or Path('结果') / job_id)
    names = api('GET', f'/jobs/{job_id}/files').json()['files']
    for n in names:
        dst = out / n
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(api('GET', f'/jobs/{job_id}/files/{quote(n)}').content)
    print(f'已下载 {len(names)} 个文件到 {out.resolve()}')
    for n in names:
        print('  ', n)
    return out


def _fmt(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, float):
        return f'{v:,.0f}' if abs(v) >= 1000 else f'{v:.4g}'
    return v


def kv(d, title=None):
    """dict → 两列表格, 方便看。"""
    df = pd.DataFrame({'项目': list(d.keys()), '值': [_fmt(v) for v in d.values()]})
    if title:
        print(title)
    return df
'''

_CHECK = r'''# 检查连接和 token
me = api('GET', '/me').json()
print(f"已连接 {BASE_URL}  ·  身份 {me['email']}  ·  token 有效期至 {me['expires_at'][:10]}")
'''

_SUBMIT = r'''# 提交测算并等待结果（运行时间 {runtime}）
job = api('POST', '{endpoint}', json=payload).json()
JOB_ID = job['job_id']
print('已提交, 任务号', JOB_ID)
job = wait(JOB_ID)
'''

_DOWNLOAD = r'''# 下载全部结果文件（xlsx 表格 / 报告 / 原始 json）
OUT_DIR = download_all(JOB_ID)
'''

# ── 独立储能单点 ──
_SA_PARAMS = r'''# ── 测算参数（默认值与网页「独立储能」页一致）──
CAP_MWH   = 100.0     # 储能容量 MWh（单点）
DUR_H     = 2         # 系统时长 h：2 或 4；功率 = 容量 / 时长
K26       = {2: 0.83, 4: 0.80}[DUR_H]       # 总造价 元/Wh：默认风控口径（4h 0.80，2h 贵 3 分），可直接改成数字
DOD       = 0.95
CHG_EFF   = 0.92      # 充电效率
DIS_EFF   = 0.92      # 放电效率
CAPTURE   = 0.90      # 捕获率：储能实际能捕获多少节点电价价差
SCENARIO  = 'B'       # 'B' = 每天 1 充 1 放 + 价差门槛；'A' = 上帝收益（门槛 = 杂费, 理论上限）
THRESHOLD = 0.20      # B 情景价差门槛 元/kWh
BLOCK_CURT = False    # True = 「储能售电价」< 0 的时段禁止放电（限电模式）；独储默认全天可放
FIN_MODE  = 'v342'    # 经评模式：'v342' = V3.4.2 经评标准（20 年、第 11 年换直流侧，默认）；
                      #   老模板 '10y' / '15y-NO' / '15y-YES' / '20y-YES' 留作对照（下面 FINANCE 要换成老模板的键）

# 杂费（元/kWh, 按年充电量计；默认 = 山西 两部制220kV, 与网页默认一致）
MISC_TD_PRICE  = 0.029        # 输配电费：只按充放电损耗那部分电量收
MISC_LINE_LOSS = 0.0118532    # 上网线损：全额
MISC_SYS_OP    = 0.0643141    # 系统运行费：全额
MISC_GOV_FUND  = 0.0370611    # 政府基金附加：只按损耗电量收（V3.4.2）

# 容量电价 = 标准 × (时长 / 折算时长) × 功率 × 保守系数（默认新疆口径；没有容量电价就把标准设 0）
CAP_PRICE_STD    = 165.0      # 元/kW·年
CAP_PRICE_HOURS  = 11.0       # 折算时长 h
CAP_PRICE_DERATE = 0.9        # 保守系数

# 经评边界条件（V3.4.2 默认值, 与网页「独立储能」页一致）
FINANCE = {
    'income_tax_rate': 0.25, 'discount_rate': 0.04, 'surcharge_rate': 0.10,
    'revenue_vat': 0.13,                       # 电能量收益增值税（独储售电 13%）
    'loan_ratio': 0.9474, 'loan_years': 10,    # 融资租赁: 比例 / 期限(含建设期)
    'loan_rate': 0.035, 'grace_quarters': 3, 'construction_years': 0.5,
    'opex_total_per_wh': 0.006,                # 运维 元/Wh·年（含人工/设备费/保险）
    'opex_out_warranty_per_wh': 0.003, 'warranty_years': 5, 'opex_growth': 0.01,
    'annual_operating_days': 330.0, 'availability': 0.99,
    'replace_price': 0.20,                     # 第 11 年换直流侧 元/Wh
    # 'other_income_yr1_wan': 0, 'other_income_growth': 0,   # 调频/调峰等其他收入(万元/首年, 年变化率)
}

# ── 以下按上面的参数拼请求, 一般不用改 ──
P_KW = CAP_MWH / DUR_H * 1000
misc_fee = MISC_LINE_LOSS + MISC_SYS_OP + (MISC_TD_PRICE + MISC_GOV_FUND) * max(0.0, 1 - CHG_EFF * DIS_EFF)
cap_rev_yuan = CAP_PRICE_STD * (DUR_H / CAP_PRICE_HOURS) * P_KW * CAP_PRICE_DERATE
scenario = ({'key': 'A', 'name': '上帝收益', 'threshold': misc_fee, 'block_curt': BLOCK_CURT,
             'daily_lp_mode': False, 'forbid_simul': False} if SCENARIO == 'A' else
            {'key': 'B', 'name': f'1充1放_{THRESHOLD}门槛', 'threshold': THRESHOLD, 'block_curt': BLOCK_CURT,
             'daily_lp_mode': True, 'forbid_simul': False})
payload = {
    'dataset': DATA_PATH,
    'project': f'{Path(INPUT_FILE).stem}_独储_{CAP_MWH}MWh',
    'sizing': {
        'dur': float(DUR_H), 'DOD': DOD, 'K26': K26, 'chg_eff': CHG_EFF, 'dis_eff': DIS_EFF,
        'capture': CAPTURE, 'share': 1.0,
        'cap_grid': [float(CAP_MWH)], 'phase2_range': 0, 'lp_solver': 'highs',
        'misc_fee': misc_fee, 'capacity_revenue_yr': cap_rev_yuan,
        'standalone_mode': True,
    },
    'scenarios': [scenario],
    'finance': {'capex_targets': [8, 10, 15], 'engine': 'python', 'mode': FIN_MODE, **FINANCE},
}
print(f'{CAP_MWH} MWh / {P_KW/1000:g} MW / {DUR_H}h · 等效杂费 {misc_fee:.4f} 元/kWh · 容量电价 {cap_rev_yuan/1e4:,.1f} 万元/年')
'''

_SA_RESULT = r'''# 看结果：单点的电能量收益 / 折算收益 F / 年循环 / NPV / IRR / 回收期 / 造价反求
res = api('GET', f'/jobs/{JOB_ID}/result').json()
for key, sc in res['scenarios'].items():
    print(f"== 情景 {key} · {sc.get('name')} · {sc.get('desc', '')}")
    for w in sc.get('warnings') or []:
        print('  ⚠', w)
    display(kv(sc['scan'][0]))
    if sc.get('capex_back'):
        print('造价反求：给定回收期能接受的最高总造价（元/Wh, 空 = 不可达）  best_q = 全投资口径, best_z = 资本金口径')
        display(pd.DataFrame(sc['capex_back']))
'''

# ── 考核模拟定容 ──
_KH_PARAMS = r'''# ── 测算参数（默认值与网页「风光储一体 · 考核模拟」一致；参考输入是 49.9MW 风电场）──
params = {
    # 场站
    'STATION_TYPE': '风电',          # '风电' / '光伏'
    'STATION_CAP_KW': 49.9 * 1000,   # 场站核准容量 kW（100MW 风电场填 100*1000）；并网点合功率硬上限, 也决定允许偏差档位
    # 'STATION_NAME': '', 'STATION_SITE': '',   # 选填, 写进结果表
    # 考核规则（山东细则 2026-01-06 修订）
    'MECH_PRICE': 0.3949,            # 机制电价 元/kWh
    'MECH_RATIO': 0.8,               # 机制电量比例
    'REF_PRICE': 0.2870,             # 结算参考价 元/kWh
    'PLAN_NET_RATIO': 0.30,          # 计划曲线考核结算系数（2026 山东统一 0.30；按细则全额填 1.0）
    'EXEMPT_DROP': False,            # 资源骤降免考代理（结算系数 < 1 时保持关闭, 否则重复免考）
    'EXEMPT_MARKED': True,           # 数据里有「免考标记」列时按标记免考
    'EXEMPT_CURT': False,            # 限电时段整体免考
    # LP / 调度
    'THRESHOLD': 0.10,               # 套利价差门槛 元/kWh（是电价不是功率）
    'CURT_THRESHOLD': 0.10,          # 弃电价差下限 元/kWh：η_rt×放电价 ≥ 此值才充弃电；0 = 弃电免费充
    'DOD': 0.95,
    'LP_MODE': 'joint',              # joint=套利优先(默认) / zero=减免优先 / pure=对照 / god=理论上界
    'ALLOW_CHG_NONC': False,         # False = 只充弃电(风储)；True = 允许转移充电(光储)
    'DAILY_ONE_CYCLE': False,        # True = 每日放电 ≤ 1 等效循环（默认不限, 只靠门槛）
    'BLOCK_BY_CURT': False,          # True = 弃电量 > 0 的时段也禁放（风电弃电量常不准, 默认关）
    # 收益结算 / 造价
    'CAPTURE_RATE': 0.85,            # 电能量捕获率
    'KAOHE_CAPTURE_RATE': 0.80,      # 减免捕获率
    'SHARE_RATIO': 0.8,              # 分成比例
    'COST_PER_WH': 0.83,             # 储能造价 元/Wh（默认风控口径 2h 值；4h 系统填 0.80）
    'FEE_WAN': 100.0,                # 合规成本 万元（一次性）
    'FEE_TRIGGER_RATIO': 0.05,       # 储能功率 > 场站额定 × 此值 时计列合规成本
    'FINANCE_MODE': 'v342',          # 'v342' = V3.4.2 经评标准(默认) / 老模板 '15y-NO' / '10y' / '15y-YES' / '20y-YES'
    # 扫描点位
    'DUR_MAIN': 2.0,                                                    # 主表固定时长 h
    'CAPS_MAIN': [2.5, 5, 7.5, 8.75, 10, 11.25, 12.5, 13.75, 15, 20, 30, 45],   # 主表容量 MWh
    'HOURS_FIXED': [0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0],          # 固定功率表的各时长 h
}
params['POWER_FIXED_MW'] = params['CAPS_MAIN'][len(params['CAPS_MAIN']) // 2] / params['DUR_MAIN']   # 网页同口径

payload = {'data_file': DATA_PATH, 'project_name': f'考核模拟_{Path(INPUT_FILE).name}',
           'mode': 'sizing', 'params': params}
if INCR_PATH:
    payload['incr_file'] = INCR_PATH
print(f"场站 {params['STATION_CAP_KW']/1000:g} MW · 扫描 {len(params['CAPS_MAIN'])} 个容量 × {params['DUR_MAIN']}h"
      f" + 固定 {params['POWER_FIXED_MW']:g} MW × {len(params['HOURS_FIXED'])} 个时长")
'''

_KH_RESULT = r'''# 看结果：定容表（各容量的 套利 / 考核减免 / F / NPV / IRR）与推荐容量
res = api('GET', f'/jobs/{JOB_ID}/result').json()
tables = {k: v for k, v in res.items() if isinstance(v, list) and v and isinstance(v[0], dict)}
scalars = {k: v for k, v in res.items() if not isinstance(v, (list, dict))}
if scalars:
    display(kv(scalars, '概要'))
for k, v in res.items():
    if isinstance(v, dict) and v and not any(isinstance(x, (dict, list)) for x in v.values()):
        display(kv(v, k))
for k, rows in tables.items():
    print(f'== {k}（{len(rows)} 行）')
    display(pd.DataFrame(rows))
print('完整表格见下载的「配储定容表.xlsx」')
'''

# ── 绿电直连 ──
_GD_PARAMS = r'''# ── 测算参数：大部分边界条件（造价/融资/运维/650 约束/电价组成…）都写在标准输入文件右侧「参数」表里,
#    这里留空 = 全按文件；只有要临时覆盖时才填（与网页「定容反价」边界条件面板同一套键）──
TARGETS = [['irr_equity', 6.0], ['irr_equity', 7.0], ['irr_equity', 8.0]]
#   每档 [类型, 值]：'irr_equity' = 目标后税 IRR(%) 反求直供电价；'price' = 指定直供到户价(元/kWh) 正算 IRR；
#   'price_blend' = 指定用户综合到户电价(元/kWh) 反解直供价
FIXED_CAPS = None
#   None = 自动定容（区间模式, 一次扫描给出容量区间上下端, 两端各反价）
#   指定容量 = {'wind': 风电 kW, 'pv': 光伏 kW, 'batt': 储能 kWh}, 例 {'wind': 300000, 'pv': 100000, 'batt': 101500}
PRICE_SIZING = None
#   None = 不按价定容
#   按指定绿电直供到户价定容 = {'price': 到户价(元/kWh), 'metric': 'irr' 或 'npv'}, 例 {'price': 0.32, 'metric': 'irr'}
#   在储能扫描里取该价下 IRR/NPV 最高的容量(资本金/全投资跟 FINANCE['irr_basis'] 走, 默认资本金);
#   给了 FIXED_CAPS 时不起作用(只把该价附加一档)
OVERRIDES = {}
#   例 {'target_green_ratio': 0.35, 'absorption_ratio': 0.6, 'export_limit_ratio': 0.2}
FINANCE = {}
#   例 {'loan_rate': 0.035, 'loan_years': 15, 'income_tax': 0.25, 'discount_rate': 0.06, 'project_years': 25,
#       'irr_basis': 'quan'}

payload = {'standard_input_file': DATA_PATH, 'project_name': Path(INPUT_FILE).name,
           'targets': TARGETS, **OVERRIDES}
if FIXED_CAPS:
    payload['fixed_caps'] = FIXED_CAPS
fin = dict(FINANCE)
if PRICE_SIZING:
    fin['price_sizing'] = PRICE_SIZING
if fin:
    payload['finance'] = fin
print('模式:', '指定容量' if FIXED_CAPS else ('按价定容' if PRICE_SIZING else '自动定容(区间)'), ' · 目标档:', TARGETS)
'''

_GD_RESULT = r'''# 看结果：定容结论 + 各目标档的直供电价 / IRR / 回收期
res = api('GET', f'/jobs/{JOB_ID}/result').json()
eps = res.get('端点') or {}
print('状态:', res.get('状态'), ' · 模式:', res.get('模式'), ' · 端点:', '、'.join(eps))
if res.get('按价定容扫描'):
    rng = res.get('定容区间') or {}
    print(f"按价定容: 到户价 {rng.get('指定到户价(元/kWh)')} 元/kWh 下 {rng.get('评价指标')} 最高 → 储能 {rng.get('按价定容MWh')} MWh")
    display(pd.DataFrame(res['按价定容扫描']))

# 一眼看结论: 每个端点的容量/投资 + 各目标档的直供电价与 IRR / 回收期
rows = []
for name, ep in eps.items():
    cap = ep.get('容量') or {}
    for tk, t in (ep.get('三档反求') or {}).items():
        rows.append({'端点': name, '风电(MW)': (cap.get('wind') or 0) / 1000, '光伏(MW)': (cap.get('pv') or 0) / 1000,
                     '储能(MWh)': (cap.get('batt') or 0) / 1000, '总投资(万元)': ep.get('总投资(万元)'),
                     '目标': t.get('label', tk), '直供电价(元/kWh)': t.get('直供电价(元/kWh)'),
                     '资本金IRR%': t.get('资本金IRR%'), '全投资IRR%': t.get('全投资IRR%'),
                     '资本金动态回收期(年)': t.get('资本金动态回收期年'), '全投资NPV(万元)': t.get('全投资NPV万')})
if rows:
    display(pd.DataFrame(rows))

# 明细 (逐年现金流、到户电价组成、敏感性 …)
for name, ep in eps.items():
    for k, v in ep.items():
        if k.startswith('_') or k == '三档反求':
            continue
        if isinstance(v, list) and v and isinstance(v[0], dict):
            print(f'-- {name} · {k}')
            display(pd.DataFrame(v))
        elif isinstance(v, dict) and v:
            display(kv(v, f'-- {name} · {k}'))
display(kv(res.get('边界条件') or {}, '== 边界条件（本次实际生效）'))
print('完整结果见下载的「定容反价结果.xlsx」「测算报告.docx」')
'''

_INPUT = {
    'standalone': (
        '## 1. 输入数据\n'
        '独立储能复用风光储的**标准数据** xlsx（sheet「标准数据」，逐时 8760 行或 15 分钟 35040 行）。'
        '独储充电、放电都按「储能售电价(元/kWh)」列（节点价）结算；该列 < 0 的时段是禁放标记。\n\n'
        '参考输入 `参考输入/样例数据_风光储一体_100MW风电场.xlsx` 里有「填写说明」sheet，照着把自己的数据填进同样的列即可。',
        "INPUT_FILE = '参考输入/样例数据_风光储一体_100MW风电场.xlsx'   # ← 换成你自己的文件路径\n"
        "DATA_PATH = upload(INPUT_FILE, area='storage')\n"),
    'kaohe': (
        '## 1. 输入数据\n'
        '考核模拟要 **15 分钟（或 5 分钟）逐槽**的标准数据，并且比常规标准数据多两列：'
        '「发电计划曲线(kW)」与「节点电价(元/kWh)」（裸节点价，不是结算价）。'
        '这两列可以直接放在主数据里（参考输入就是这样），也可以单独做一份**增量数据**（日期、时、两列）用 `INCR_FILE` 传。\n\n'
        '- 「时」是当天第几个 15 分钟（0~95），不是小时；整年 35040 行。\n'
        '- 不要把小时数据复制 4 份当 15 分钟用：逐槽偏差会恒为 0，结果不可用。\n'
        '- 可选列「免考标记」（1 = 调度标记免考）、「负荷(kW)」+「购电价(元/kWh)」（场站厂用电）。\n\n'
        '参考输入 `参考输入/峨山盛荣_风电49.9MW_15min_v11弃电.xlsx`：49.9MW 风电场整年 15 分钟数据，两列都已含。',
        "INPUT_FILE = '参考输入/峨山盛荣_风电49.9MW_15min_v11弃电.xlsx'   # ← 换成你自己的 15min 标准数据\n"
        "INCR_FILE = None   # 计划曲线/节点电价单独成表时填它的路径, 例 '我的增量数据.xlsx'\n\n"
        "DATA_PATH = upload(INPUT_FILE, area='storage')\n"
        "INCR_PATH = upload(INCR_FILE, area='kaohe_incr') if INCR_FILE else None\n"),
    'green_direct': (
        '## 1. 输入数据\n'
        '绿电直连用一份**标准输入** xlsx（sheet「标准输入」）：左侧 8760 行逐时负荷、风/光出力（容量因子 0~1）、'
        '电价；右侧「参数 / 值 / 单位」表是造价、融资、运维、650 约束等边界条件。'
        '大部分参数直接在这份文件里改，比在 notebook 里覆盖更不容易出错。\n\n'
        '参考输入 `参考输入/样例数据_绿电直连.xlsx` 是平台已验证能跑通的样例。',
        "INPUT_FILE = '参考输入/样例数据_绿电直连.xlsx'   # ← 换成你自己的标准输入文件\n"
        "DATA_PATH = upload(INPUT_FILE, area='green_direct')\n"),
}

_PARAMS = {'standalone': _SA_PARAMS, 'kaohe': _KH_PARAMS, 'green_direct': _GD_PARAMS}
_RESULT = {'standalone': _SA_RESULT, 'kaohe': _KH_RESULT, 'green_direct': _GD_RESULT}
_TIPS = {
    'standalone': '- 想比较几个容量：改 `CAP_MWH` 重新运行「参数」和「提交」两格即可，每次一个任务号。\n'
                  '- 充电价和放电价要用不同文件的「储能售电价」列时，用网页「独立储能」页（notebook 暂不开放）。\n',
    'kaohe':      '- 只算一个容量的调度底稿：把 `payload` 里 `mode` 改成 `\'dispatch\'`，并加 `e_mwh`（MWh）和 `p_mw`（MW）。\n'
                  '- 数据粒度不对或增量数据覆盖不全，任务会报错或在结果警告里提示；先在网页上用「数据检查」看一遍也可以。\n',
    'green_direct': '- 自动定容遇到大数据可能较慢（任务上限 20 分钟）；先用 `FIXED_CAPS` 指定容量试算更快。\n'
                    '- 改参数优先改标准输入文件右侧「参数」表；`OVERRIDES` / `FINANCE` 只用于临时覆盖。\n',
}


def _md(src: str) -> dict:
    return {'cell_type': 'markdown', 'id': uuid.uuid4().hex[:8], 'metadata': {}, 'source': src}


def _code(src: str) -> dict:
    return {'cell_type': 'code', 'id': uuid.uuid4().hex[:8], 'metadata': {}, 'execution_count': None,
            'outputs': [], 'source': src}


def build_notebook(kind: str, token: str, base_url: str, email: str, expires_at: str) -> dict:
    k = KINDS[kind]
    gen = datetime.now().strftime('%Y-%m-%d %H:%M')
    cells = [
        _md(f'# {k["title"]}\n\n'
            f'{k["blurb"]}\n\n'
            f'签发给 **{email}** · token 有效期至 **{expires_at[:10]}** · 生成于 {gen}\n\n'
            '**怎么跑**：装好 Python 3.9+，`pip install -r requirements.txt`，用 Jupyter / VS Code 打开本文件，'
            '从上到下逐格运行（或「全部运行」）。参考输入已放在 `参考输入/` 里，第一次直接跑就能看到完整结果。\n\n'
            '**token 就是你的身份**：只能读写你自己的数据和任务，网页上也能看到这些任务。不要把这个文件发给别人；'
            '泄露了或不再用，到网页「API 接入」吊销。过期后重新下载一个包即可。'),
        _code('# 连接配置\n'
              f'BASE_URL = {base_url!r}\n'
              f'TOKEN = {token!r}   # 个人 token: 绑定 {email}, {expires_at[:10]} 前有效\n'),
        _code(_HELPERS),
        _code(_CHECK),
        _md(_INPUT[kind][0]),
        _code(_INPUT[kind][1]),
        _md('## 2. 测算参数\n改下面的数值即可；注释里写了每一项的含义和网页上对应的名字。'),
        _code(_PARAMS[kind]),
        _md(f'## 3. 提交并等待\n服务器单任务排队执行，前面有别人的任务时会先排队。本功能{k["runtime"]}。'),
        _code(_SUBMIT.replace('{runtime}', k['runtime']).replace('{endpoint}', k['endpoint'])),
        _md('## 4. 结果'),
        _code(_RESULT[kind]),
        _code(_DOWNLOAD),
        _md('## 换成自己的数据 / 常见问题\n'
            '- 把第 1 步的 `INPUT_FILE` 改成你的文件路径，重新从第 1 步往下运行。\n'
            + _TIPS[kind] +
            '- 报 `HTTP 401`：token 过期或已吊销，到网页「API 接入」重新下载。\n'
            '- 报 `HTTP 403`：个人 token 只能用自己上传的文件、只开放本 notebook 用到的接口。\n'
            '- 任务失败时会把服务器日志末尾打印出来；看不懂就把任务号发给平台管理员。'),
    ]
    return {'cells': cells,
            'metadata': {'kernelspec': {'display_name': 'Python 3', 'language': 'python', 'name': 'python3'},
                         'language_info': {'name': 'python'}},
            'nbformat': 4, 'nbformat_minor': 5}


def build_bundle(kind: str, token: str, base_url: str, email: str, expires_at: str) -> tuple[str, bytes]:
    """返回 (zip 文件名, zip 字节)。"""
    k = KINDS[kind]
    root = k['title']
    nb = build_notebook(kind, token, base_url, email, expires_at)
    readme = (f'# {k["title"]}\n\n{k["blurb"]}\n\n'
              f'- 签发给：{email}\n- token 有效期至：{expires_at[:10]}\n- 平台地址：{base_url}\n\n'
              '## 三步跑通\n\n'
              '1. `pip install -r requirements.txt`\n'
              f'2. 用 Jupyter 或 VS Code 打开 `{root}.ipynb`\n'
              '3. 从上到下运行。第一次用 `参考输入/` 里的样例，跑通后把 `INPUT_FILE` 换成自己的数据。\n\n'
              '结果文件下载到 `结果/<任务号>/`。同一批任务在网页上登录同一邮箱也能看到。\n\n'
              '## 安全\n\n'
              'notebook 里内置的是**你个人的 token**：只能上传到你自己的空间、只能看你自己的任务、'
              '只开放这个 notebook 用到的几个接口。不要转发；泄露了到网页「API 接入」吊销即可，其他人不受影响。\n')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr(f'{root}/{root}.ipynb', json.dumps(nb, ensure_ascii=False, indent=1))
        z.writestr(f'{root}/README.md', readme)
        z.writestr(f'{root}/requirements.txt', 'requests>=2.28\npandas>=1.5\nopenpyxl>=3.0\n')
        z.write(k['sample'], f'{root}/参考输入/{k["sample"].name}')
    user = email.split('@')[0]
    return f'{root}_{user}_{datetime.now():%Y%m%d}.zip', buf.getvalue()
