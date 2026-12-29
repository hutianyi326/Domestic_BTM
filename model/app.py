# -*- coding: utf-8 -*-
"""
光储一体优化定容模型 — Streamlit 前端 (走 API)

启动:
    python -m streamlit run app.py --server.port 8888
或双击  启动Streamlit.bat
"""
import os
import time
import uuid
import base64
import datetime
import requests
from pathlib import Path
import pandas as pd
import streamlit as st

ROOT = Path(__file__).resolve().parent

# ── API 配置 ─────────────────────────────────────────────────
API_URL = os.environ.get('API_URL', 'http://127.0.0.1:18900').strip().rstrip('/')


def _read_token() -> str:
    if 'API_TOKEN' in os.environ and os.environ['API_TOKEN']:
        return os.environ['API_TOKEN']
    env = ROOT / '.env'
    if env.exists():
        for line in env.read_text(encoding='utf-8').splitlines():
            if line.strip().startswith('API_TOKEN='):
                return line.split('=', 1)[1].strip()
    return ''


API_TOKEN = _read_token()


# ══════════════════════════════════════════════════════════════
# 登录身份 (Cloudflare Access) + 按邮箱的数据/结果隔离
#   身份唯一来源: CF Access 注入的 Cf-Access-Authenticated-User-Email。
#   管理员名单: 环境变量 GD_ADMIN_EMAILS (逗号分隔), 全站共用。
# ══════════════════════════════════════════════════════════════
def _req_headers() -> dict:
    try:
        return st.context.headers or {}
    except Exception:
        return {}


def _login_email():
    """CF Access 登录邮箱; 未经网关/未注入身份时 None."""
    for k in _req_headers().keys():
        if str(k).lower() == 'cf-access-authenticated-user-email':
            return (_req_headers().get(k) or '').strip() or None
    return None


def _via_cf() -> bool:
    """是否经 Cloudflare 进来 (本地直连视为可信)."""
    return any(str(k).lower().startswith('cf-') for k in _req_headers().keys())


def _admin_emails() -> set:
    return {e.strip().lower() for e in os.environ.get('GD_ADMIN_EMAILS', '').split(',') if e.strip()}


def _is_admin() -> bool:
    e = _login_email()
    return bool(e) and e.lower() in _admin_emails()


def _user_key(email: str) -> str:
    """邮箱 → 目录名. 口径已锁定(线上已有用户空间按此命名), 不要改。"""
    import re as _re, hashlib as _hl
    return _re.sub(r'[^a-z0-9._-]+', '_', email.lower()) + '-' + _hl.sha1(email.encode()).hexdigest()[:8]


_SAMPLE_SEEDS = {                      # 各栏目首次进入时投给用户的【已验证可跑通】样例
    'storage':      ['样例数据_风光储一体_100MW风电场.xlsx'],
    'green_direct': ['样例数据_绿电直连.xlsx'],
}


def _seed_samples(target_dir: str, kind: str):
    """新建的用户空间投一份已验证样例进去 —— 隔离后新用户空间是空的, 只给下载链接
    等于逼用户"下载→再上传"两步; 直接投进去, 打开就能跑, 也省得怀疑引擎跑不通。
    .seeded 标记确保只投一次(用户删掉后不会又冒出来)。"""
    import shutil
    mark = os.path.join(target_dir, '.seeded')
    if os.path.exists(mark):
        return
    src_dir = str(ROOT / 'data' / '_samples')
    try:
        for fn in _SAMPLE_SEEDS.get(kind, []):
            src = os.path.join(src_dir, fn)
            dst = os.path.join(target_dir, fn)
            if os.path.exists(src) and not os.path.exists(dst):
                shutil.copy(src, dst)
        with open(mark, 'w') as f:
            f.write('1')
    except Exception:
        pass                            # 投样例失败不能挡住用户进页面


def _data_space(root_abs, iso_env: str, anon_state_key: str, seed_kind: str = ''):
    """按登录身份解析数据空间, 返回 (绝对目录, 提交给API的相对前缀, 空间标签, 是否无身份告警).

    规则(绿电直连与风光储共用一套):
      管理员 / 本地直连(未经CF) / 隔离关闭  → 根目录, 看到全部文件;
      其余登录用户                         → <root>/用户空间/<key>/, 只看只传自己的;
      经CF进来但没拿到邮箱                  → 临时隔离空间 + 告警(绝不落回共享根目录)。
    """
    import hashlib as _hl
    os.makedirs(root_abs, exist_ok=True)
    email = _login_email()
    if (os.environ.get(iso_env, '1') != '1') or _is_admin() or (not _via_cf()):
        label = ('管理员 · 可见全部文件' if _is_admin()
                 else ('本地直连 · 全部文件' if not _via_cf() else '隔离关闭 · 共享目录'))
        return root_abs, '', label, False
    if email:
        ukey, label, warn = _user_key(email), f'隔离空间 · {email}', False
    else:
        anon = st.session_state.setdefault(anon_state_key, uuid.uuid4().hex)
        ukey = '_anon-' + _hl.sha1(anon.encode()).hexdigest()[:8]
        label, warn = '未获取到登录身份 · 临时隔离空间', True
    d = os.path.join(root_abs, '用户空间', ukey)
    os.makedirs(d, exist_ok=True)
    if seed_kind:
        _seed_samples(d, seed_kind)
    return d, f'用户空间/{ukey}', label, warn


def _client_id() -> str:
    """结果(任务)归属标识 — 服务端存进 jobs.created_by, 列表/详情按 owner 过滤.
    登录用户按【邮箱】派生: 同一账号换标签页/刷新/换设备都能看到自己的历史任务,
    且看不到别人的; 无身份时退回每浏览器 session 一个 UUID(原行为)。"""
    e = _login_email()
    if e:
        import hashlib as _hl
        return 'u-' + _hl.sha1(e.encode()).hexdigest()[:16]
    if '_client_id' not in st.session_state:
        st.session_state['_client_id'] = uuid.uuid4().hex
    return st.session_state['_client_id']


def _headers() -> dict:
    h = {'X-Client-Id': _client_id()}
    if API_TOKEN:
        h['X-API-Token'] = API_TOKEN
    return h


# 兼容旧代码 (eg. EventSource 流式日志) 直接读 HEADERS 的场景
HEADERS = {'X-API-Token': API_TOKEN} if API_TOKEN else {}


# ══════════════════════════════════════════════════════════════
# 电价鸭窝(data.yazishen0536.blog)联动
#   鸭窝页面「用这段电价去光储测算」→ 跳到 app…/?dyw=票。这里用本人邮箱 + 两台服务器间的共享密钥
#   (环境变量 DYW_HANDOFF_KEY, 鸭窝那边是 logs/handoff_key.txt) 去兑票, 把标准数据 Excel 放进本人数据空间。
#   票 10 分钟内有效、只能兑一次、只认开票人的邮箱。鸭窝导出的 Excel 多一张「来源」表, 这里读它显示电价出处。
# ══════════════════════════════════════════════════════════════
DYW_URL = 'https://data.yazishen0536.blog'


def _dyw_source(path: str) -> dict:
    """鸭窝导出的 Excel 里的「来源」表 → dict; 不是鸭窝来的返回 {}。"""
    if not str(path).endswith('.xlsx') or not os.path.isfile(path):
        return {}
    try:
        import openpyxl
        wb = openpyxl.load_workbook(path, read_only=True)
        try:
            if '来源' not in wb.sheetnames:
                return {}
            return {str(r[0]): r[1] for r in wb['来源'].iter_rows(values_only=True) if r and r[0]}
        finally:
            wb.close()
    except Exception:
        return {}


def _dyw_caption(src: dict) -> str:
    if not src.get('数据集'):
        return ''
    return (f"电价来源：电价鸭窝 · {src.get('省份', '')} {src.get('节点', '')} {src.get('市场', '')} · "
            f"{src.get('起', '')} ~ {src.get('止', '')} · {src.get('颗粒度', '')} · 导出于 {src.get('导出时间', '')}"
            + (f" · [在电价鸭窝打开]({src['回链']})" if src.get('回链') else ''))


def _dyw_import(ticket: str, target_dir: str):
    """兑票 → 存进 target_dir; 返回 (文件名, 错误)。同名同内容直接复用, 同名不同内容另存 _2/_3…"""
    import requests, hashlib as _hl
    email, key = _login_email(), os.environ.get('DYW_HANDOFF_KEY', '')
    if not email:
        return None, '没取到登录邮箱(要从 http://127.0.0.1:18888 登录后打开这个跳转)'
    if not key:
        return None, '服务器没配 DYW_HANDOFF_KEY, 请联系管理员'
    try:
        r = requests.get(DYW_URL + '/api/v1/handoff', params={'t': ticket, 'email': email},
                         headers={'X-Handoff-Key': key}, timeout=60)
    except Exception as e:
        return None, f'连不上电价鸭窝: {e}'
    if r.status_code != 200:
        try:
            msg = r.json().get('error')
        except Exception:
            msg = r.text[:200]
        return None, f'电价鸭窝: {msg}'
    from urllib.parse import unquote
    cd = r.headers.get('Content-Disposition', '')
    name = unquote(cd.split("filename*=UTF-8''", 1)[1]) if "filename*=UTF-8''" in cd else 'dianjia_yawo.xlsx'
    name = os.path.basename(name).replace('\\', '_').replace('/', '_').lstrip('.') or 'dianjia_yawo.xlsx'
    stem, ext = os.path.splitext(name)
    digest = _hl.sha1(r.content).hexdigest()
    for i in range(1, 100):
        cand = name if i == 1 else f'{stem}_{i}{ext}'
        dst = os.path.join(target_dir, cand)
        if os.path.exists(dst):
            with open(dst, 'rb') as f:
                if _hl.sha1(f.read()).hexdigest() == digest:
                    return cand, None
            continue
        with open(dst, 'wb') as f:
            f.write(r.content)
        return cand, None
    return None, '同名文件太多, 请先移除一些'


def _archive_file(path: str, reason: str = '网页移除') -> str:
    """网页上的"移除"= 留档, 不真删。文件挪进 .archive/, 用户列表里看不到, 要得回来。

    走 api/archive.py 同一套逻辑; 导不进来就抛异常 —— 宁可移除失败, 也不能退化成真删。
    """
    from api.archive import archive_path          # 延迟导入: 这里失败不该拖垮整个页面
    return str(archive_path(path, reason=reason))


def _dup_upload_notice(name: str, path: str):
    """同名文件已存在时的醒目提示。平台不覆盖同名文件, 计算仍用旧文件 —— 必须让用户一眼看到,
    否则会以为新数据已经生效(线上常见: 改了数据用同一个文件名反复上传)。"""
    try:
        _mt = datetime.datetime.fromtimestamp(os.path.getmtime(path)).strftime('%Y-%m-%d %H:%M')
    except Exception:
        _mt = '未知'
    _nm = str(name).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    st.markdown(
        '<div style="border:3px solid #c62828;background:#ffebee;color:#b71c1c;border-radius:8px;'
        'padding:14px 18px;margin:8px 0 12px 0;line-height:1.7">'
        '<div style="font-size:20px;font-weight:800">同名文件已存在，本次没有上传</div>'
        f'<div style="font-size:15px;font-weight:600">服务器上已有「{_nm}」（上传于 {_mt}）。'
        '平台不覆盖同名文件，计算用的仍是原来那份。'
        '要用新文件，请先把文件改名（例如加上日期或版本号）再上传。</div></div>',
        unsafe_allow_html=True)


@st.cache_data(show_spinner=False)
def _gd_std_params(path: str, _mtime: float) -> dict:
    """读标准输入文件里【实际生效】的边界条件参数(经评/运行期/650 约束), 供界面预填。
    _mtime 只用于缓存失效(文件换了就重读)。"""
    import sys as _s
    for _p in (os.path.join(ROOT, 'src', 'green_direct'), os.path.join(ROOT, 'src')):
        if _p not in _s.path:
            _s.path.insert(0, _p)
    from core.standard_io import load_standard_input      # noqa: E402
    return dict(load_standard_input(path)[1])


def api_get(path, **kw):
    return requests.get(f'{API_URL}{path}', headers=_headers(), timeout=30, **kw)


def api_post(path, json_=None, **kw):
    return requests.post(f'{API_URL}{path}', json=json_, headers=_headers(), timeout=60, **kw)


def api_delete(path, **kw):
    return requests.delete(f'{API_URL}{path}', headers=_headers(), timeout=10, **kw)


# ════════════════════════════════════════════════════════════
st.set_page_config(
    page_title='多场景定容优化器',
    layout='wide',
    initial_sidebar_state='expanded',
)

# ── 视觉精修 CSS (2026-06 升级) ─────────────────────────────
# 1) 中英文字体栈: Inter (Latin) + 苹方/微软雅黑UI/思源黑体 (CJK)
# 2) 等宽数字 (tabular-nums) — 表格 / metric / code 全统一
# 3) 标题层级收紧: H1=1.7rem / H2=1.25rem / H3=1.0rem
# 4) tabs / buttons / expanders 跟主题色 (#0F766E Teal) 协调
st.markdown("""
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">

<style>
/* ════════════════════════════════════════════════════════════
   AURORA LIGHT  ·  Linear/Vercel/Stripe 派浅色高级版
   设计原则: 大白底, 极淡灰边, 微阴影分层, 渐变主色点缀,
            微交互 (hover lift), 玻璃 header.
   ════════════════════════════════════════════════════════════ */
:root {
  /* — 主色: 渐变 (薄荷 → 青) — */
  --brand: #0EA5A4;
  --brand-2: #06B6D4;                /* cyan-500, 用于渐变终点 */
  --brand-grad: linear-gradient(135deg, #0EA5A4 0%, #06B6D4 100%);
  --brand-grad-soft: linear-gradient(135deg, #F0FDFA 0%, #ECFEFF 100%);
  --brand-hover: #0F8786;
  --brand-soft: #F0FDFA;             /* teal-50 */
  --brand-line: rgba(14, 165, 164, 0.18);

  /* — 文字 / 边线 (Linear 同款数值) — */
  --ink: #0F172A;                    /* Slate-900 */
  --ink-2: #475569;                  /* Slate-600 */
  --ink-3: #94A3B8;                  /* Slate-400 */
  --line: rgba(15, 23, 42, 0.07);    /* hairline, rgba 更轻 */
  --line-strong: rgba(15, 23, 42, 0.12);

  /* — 卡片 / 背景 (微渐变让页面有空气感) — */
  --card: #FFFFFF;
  --bg: #FCFCFD;
  --bg-tint: linear-gradient(180deg, #FCFCFD 0%, #F5FBFA 100%);

  /* — 阴影 (Linear 同款 0/1px hairline + soft) — */
  --shadow-hair: 0 0 0 1px rgba(15, 23, 42, 0.04);
  --shadow-card: 0 1px 2px rgba(15, 23, 42, 0.04), 0 0 0 1px rgba(15, 23, 42, 0.04);
  --shadow-lift: 0 8px 24px -8px rgba(15, 23, 42, 0.12), 0 0 0 1px rgba(15, 23, 42, 0.06);
  --shadow-brand: 0 4px 14px -4px rgba(14, 165, 164, 0.35);

  --radius: 10px;
  --radius-lg: 14px;
}

/* === 0. 页面背景: 微渐变,有空气感 === */
.stApp {
  background: var(--bg-tint) !important;
}
.main .block-container {
  padding-top: 2rem;
  padding-bottom: 4rem;
  max-width: 1280px;
}

/* === 1. 字体栈 === */
html, body, [class*="css"], .stApp, .stMarkdown, .stTextInput, .stSelectbox,
.stNumberInput, .stButton, .stRadio, .stCheckbox, .stExpander, .stTabs,
.stDataFrame, .stTable, .stMetric, .stAlert {
  font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI',
               'PingFang SC', 'Microsoft YaHei UI', 'Hiragino Sans GB',
               'Source Han Sans CN', 'Noto Sans CJK SC', sans-serif !important;
  font-feature-settings: 'cv11', 'ss01', 'cv02';
  -webkit-font-smoothing: antialiased;
  -moz-osx-font-smoothing: grayscale;
  color: var(--ink);
  letter-spacing: -0.005em;
}
.stApp * { letter-spacing: -0.005em; }

/* === 2. 等宽数字 === */
.stDataFrame, .stTable, [data-testid="stMetricValue"],
[data-testid="stMetricDelta"], code, pre, .stCode,
input[type="number"], .stNumberInput input,
[data-testid="stDataFrameResizable"] {
  font-variant-numeric: tabular-nums;
  font-feature-settings: 'tnum';
}

/* === 3. 标题层级 === */
h1, .stMarkdown h1 {
  font-size: 1.65rem !important;
  font-weight: 700;
  letter-spacing: -0.025em;
  color: var(--ink);
  margin: 0.2em 0 0.4em 0;
  line-height: 1.2;
}
h2, .stMarkdown h2 {
  font-size: 1.2rem !important;
  font-weight: 600;
  color: var(--ink);
  margin: 1.4em 0 0.6em 0;
  padding-bottom: 0.4em;
  border-bottom: 1px solid var(--line);
  letter-spacing: -0.015em;
}
h3, .stMarkdown h3 {
  font-size: 1.0rem !important;
  font-weight: 600;
  color: var(--ink-2);
  margin: 1em 0 0.4em 0;
  text-transform: uppercase;          /* 副标题大写, 字距拉开 */
  letter-spacing: 0.04em;
  font-size: 0.78rem !important;
}
.stCaption, [data-testid="stCaptionContainer"] {
  color: var(--ink-3) !important;
  font-size: 0.83rem;
  line-height: 1.5;
}

/* === 4. Tabs: 玻璃质感 + 渐变下划线 === */
.stTabs [data-baseweb="tab-list"] {
  gap: 4px;
  border-bottom: 1px solid var(--line);
  padding-bottom: 0;
  background: rgba(255, 255, 255, 0.6);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
  position: sticky;
  top: 0;
  z-index: 10;
}
.stTabs [data-baseweb="tab"] {
  height: 44px;
  background: transparent !important;
  border-radius: 8px 8px 0 0;
  padding: 0 20px;
  font-weight: 500;
  font-size: 0.93rem;
  color: var(--ink-2);
  transition: all 0.18s cubic-bezier(0.4, 0, 0.2, 1);
}
.stTabs [data-baseweb="tab"]:hover {
  color: var(--brand);
  background: var(--brand-soft) !important;
}
.stTabs [aria-selected="true"] {
  color: var(--ink) !important;
  font-weight: 600;
  background: transparent !important;
}
.stTabs [data-baseweb="tab-highlight"] {
  background: var(--brand-grad) !important;
  height: 2.5px !important;
  border-radius: 2px;
  box-shadow: 0 0 8px rgba(14, 165, 164, 0.4);
}
.stTabs [data-baseweb="tab-border"] { display: none; }

/* === 5. Buttons: 主按钮渐变 + 微阴影 + hover lift === */
.stButton button {
  border-radius: 8px;
  font-weight: 500;
  font-size: 0.92rem;
  transition: all 0.18s cubic-bezier(0.4, 0, 0.2, 1);
  border: 1px solid var(--line-strong);
}
.stButton button[kind="primary"], button[data-testid="baseButton-primary"] {
  background: var(--brand-grad) !important;
  border: none !important;
  color: white !important;
  font-weight: 500;
  box-shadow: var(--shadow-brand);
}
.stButton button[kind="primary"]:hover, button[data-testid="baseButton-primary"]:hover {
  transform: translateY(-1px);
  box-shadow: 0 6px 20px -4px rgba(14, 165, 164, 0.5);
  filter: brightness(1.05);
}
.stButton button[kind="primary"]:active { transform: translateY(0); }

.stButton button[kind="secondary"], button[data-testid="baseButton-secondary"] {
  background: var(--card);
  color: var(--ink) !important;
  font-weight: 500;
  box-shadow: var(--shadow-hair);
}
.stButton button[kind="secondary"]:hover {
  border-color: var(--brand);
  color: var(--brand) !important;
  background: var(--brand-soft);
}

/* === 6. Expander · 卡片化 + hover lift === */
[data-testid="stExpander"] {
  border: none !important;
  border-radius: var(--radius) !important;
  background: var(--card);
  margin: 0.5em 0;
  box-shadow: var(--shadow-card);
  transition: box-shadow 0.2s cubic-bezier(0.4, 0, 0.2, 1);
  overflow: hidden;
}
[data-testid="stExpander"]:hover {
  box-shadow: var(--shadow-lift);
}
[data-testid="stExpander"] summary,
.streamlit-expanderHeader {
  font-weight: 500;
  font-size: 0.93rem;
  padding: 10px 16px !important;
  background: transparent !important;
}
[data-testid="stExpander"] summary:hover {
  background: var(--brand-soft) !important;
  color: var(--brand);
}

/* === 7. Metric · 高级卡片 === */
[data-testid="stMetric"] {
  background: var(--card);
  border: none;
  border-radius: var(--radius);
  padding: 14px 18px;
  box-shadow: var(--shadow-card);
  transition: all 0.2s cubic-bezier(0.4, 0, 0.2, 1);
  position: relative;
  overflow: hidden;
}
[data-testid="stMetric"]::before {
  content: '';
  position: absolute;
  top: 0; left: 0; right: 0;
  height: 2px;
  background: var(--brand-grad);
  opacity: 0;
  transition: opacity 0.2s;
}
[data-testid="stMetric"]:hover {
  box-shadow: var(--shadow-lift);
  transform: translateY(-1px);
}
[data-testid="stMetric"]:hover::before { opacity: 1; }
[data-testid="stMetricValue"] {
  font-size: 1.55rem !important;
  font-weight: 600;
  color: var(--ink);
  letter-spacing: -0.02em;
}
[data-testid="stMetricLabel"] {
  color: var(--ink-2);
  font-size: 0.78rem;
  font-weight: 500;
  text-transform: uppercase;
  letter-spacing: 0.05em;
}
[data-testid="stMetricDelta"] { font-size: 0.82rem; font-weight: 500; }

/* === 8. DataFrame · 圆角 + 阴影 === */
.stDataFrame, [data-testid="stDataFrame"], [data-testid="stTable"] {
  border-radius: var(--radius) !important;
  overflow: hidden;
  box-shadow: var(--shadow-card);
}

/* === 9. Code · JetBrains Mono === */
code, pre, .stCode {
  font-family: 'JetBrains Mono', 'SF Mono', Menlo, Consolas, monospace !important;
  font-size: 0.86em;
  font-feature-settings: 'liga', 'calt';
}
:not(pre) > code {
  background: linear-gradient(135deg, #F0FDFA, #ECFEFF);
  padding: 2px 7px;
  border-radius: 5px;
  color: var(--brand-hover);
  font-weight: 500;
  border: 1px solid var(--brand-line);
}
pre, .stCode {
  background: #FAFBFC !important;
  border-radius: var(--radius) !important;
  border: 1px solid var(--line) !important;
}

/* === 10. Sidebar · 半透明 + hairline === */
[data-testid="stSidebar"] {
  background: rgba(255, 255, 255, 0.85) !important;
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border-right: 1px solid var(--line);
}
[data-testid="stSidebar"] h2,
[data-testid="stSidebar"] h3 {
  border-bottom: none;
  margin-top: 0.7em;
}

/* === 11. Links · 主色 + 平滑下划线 === */
a, a:visited {
  color: var(--brand);
  text-decoration: none;
  background-image: linear-gradient(var(--brand), var(--brand));
  background-size: 0 1.5px;
  background-position: 0 100%;
  background-repeat: no-repeat;
  transition: background-size 0.25s cubic-bezier(0.4, 0, 0.2, 1);
}
a:hover {
  background-size: 100% 1.5px;
}

/* === 12. Alert · 高级状态条 === */
[data-testid="stAlert"] {
  border-radius: var(--radius);
  padding: 12px 16px;
  font-size: 0.9rem;
  border: none !important;
  box-shadow: var(--shadow-hair);
}
[data-testid="stAlert"][kind="success"],
.stSuccess {
  background: linear-gradient(90deg, #F0FDFA 0%, #ECFEFF 100%) !important;
  color: var(--brand-hover) !important;
}
[data-testid="stAlert"][kind="error"] {
  background: linear-gradient(90deg, #FEF2F2, #FFF5F5) !important;
  color: #B91C1C !important;
}
[data-testid="stAlert"][kind="info"] {
  background: linear-gradient(90deg, #EFF6FF, #F0F9FF) !important;
  color: #1E40AF !important;
}
[data-testid="stAlert"][kind="warning"] {
  background: linear-gradient(90deg, #FFFBEB, #FEFCE8) !important;
  color: #92400E !important;
}

/* === 13. Input · 微抬起的输入框 === */
.stTextInput input, .stNumberInput input, .stTextArea textarea,
.stSelectbox [data-baseweb="select"] > div,
.stMultiSelect [data-baseweb="select"] > div,
[data-testid="stFileUploader"] section {
  border-radius: 8px !important;
  border: 1px solid var(--line-strong) !important;
  transition: all 0.15s;
  background: var(--card) !important;
}
.stTextInput input:focus, .stNumberInput input:focus,
.stTextArea textarea:focus,
.stSelectbox [data-baseweb="select"] > div:focus-within {
  border-color: var(--brand) !important;
  box-shadow: 0 0 0 3px rgba(14, 165, 164, 0.15) !important;
  outline: none !important;
}

/* === 14. Radio · pill 风 === */
.stRadio [role="radiogroup"] {
  gap: 6px;
}
.stRadio [role="radiogroup"] label {
  padding: 6px 14px;
  border-radius: 999px;
  background: var(--card);
  border: 1px solid var(--line-strong);
  transition: all 0.15s;
  font-size: 0.88rem;
}
.stRadio [role="radiogroup"] label:hover {
  border-color: var(--brand);
  color: var(--brand);
}

/* === 15. Spinner · 主色 === */
.stSpinner > div { border-top-color: var(--brand) !important; }

/* === 16. 隐藏 Streamlit 自带的 toolbar 杂项 ("Made with Streamlit") === */
#MainMenu { visibility: hidden; }
footer { visibility: hidden; }
header[data-testid="stHeader"] {
  background: rgba(255, 255, 255, 0.7);
  backdrop-filter: blur(8px);
  -webkit-backdrop-filter: blur(8px);
}

/* === 17. Divider 收紧 === */
hr {
  border: none;
  border-top: 1px solid var(--line);
  margin: 1.4em 0;
}

/* === 18. Download button 与主按钮统一 === */
.stDownloadButton button {
  border-radius: 8px;
  font-weight: 500;
  background: var(--card);
  border: 1px solid var(--line-strong);
  transition: all 0.18s;
  box-shadow: var(--shadow-hair);
}
.stDownloadButton button:hover {
  border-color: var(--brand);
  color: var(--brand);
  background: var(--brand-soft);
  transform: translateY(-1px);
  box-shadow: 0 4px 12px -4px rgba(14, 165, 164, 0.25);
}
</style>
""", unsafe_allow_html=True)

# ── 页面 Hero ────────────────────────────────────────────────
st.markdown("""
<div class="yzs-hero">
  <div class="yzs-hero-title">多场景定容优化器</div>
</div>
<style>
.yzs-hero {
  position: relative;
  padding: 22px 28px;
  margin: 0 0 24px 0;
  background:
    radial-gradient(1200px 180px at 0% 0%, rgba(14, 165, 164, 0.08), transparent 60%),
    radial-gradient(800px 180px at 100% 100%, rgba(6, 182, 212, 0.08), transparent 60%),
    linear-gradient(135deg, #FFFFFF 0%, #FAFEFE 100%);
  border-radius: 16px;
  border: 1px solid rgba(15, 23, 42, 0.05);
  box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04), 0 0 0 1px rgba(15, 23, 42, 0.03);
  overflow: hidden;
}
.yzs-hero::before {
  content: '';
  position: absolute;
  left: 0; top: 0; bottom: 0;
  width: 3px;
  background: linear-gradient(180deg, #0EA5A4 0%, #06B6D4 100%);
}
.yzs-hero-title {
  font-size: 1.85rem;
  font-weight: 700;
  color: #0F172A;
  letter-spacing: -0.025em;
  line-height: 1.2;
  font-family: 'Inter', -apple-system, 'PingFang SC', 'Microsoft YaHei UI', sans-serif;
}
</style>
""", unsafe_allow_html=True)

# ── 健康检查 ──
try:
    h = api_get('/health').json()
    st.success(f"服务在线 · 模式={h.get('mode')} · 队列={h.get('queue_size')} · 当前任务={h.get('running') or '空闲'}")
except Exception as e:
    st.error(f'API 不可达 ({API_URL}): {e}')
    st.info('请先双击  启动API_B模式.bat  或 启动API.bat')
    st.stop()

# ════════════════════════════════════════════════════════════
# 顶层栏目切换:  储能优化  |  绿电直连 (标准输入, 独立流程)
# ════════════════════════════════════════════════════════════
# ── 从电价鸭窝带数据跳过来(?dyw=票): 兑完票就把参数清掉, 免得刷新再兑(票只能用一次) ──
_dyw_t = st.query_params.get('dyw')
if _dyw_t:
    _dyw_dir = _data_space(str(ROOT / 'data'), 'ST_USER_ISOLATION', '_st_anon', seed_kind='storage')[0]
    _fn, _err = _dyw_import(_dyw_t, _dyw_dir)
    st.query_params.clear()
    if _fn:
        st.session_state['_dyw_pick'] = _fn
        st.session_state['top_section'] = '储能优化'
        st.session_state['_dyw_msg'] = ('ok', _fn)
    else:
        st.session_state['_dyw_msg'] = ('err', _err)
    st.rerun()
_dm = st.session_state.pop('_dyw_msg', None)
if _dm and _dm[0] == 'ok':
    st.success(f'已从电价鸭窝带来 **{_dm[1]}**，已选为当前数据集。到下方「储能优化 → 独立储能」设好容量/时长后提交。')
elif _dm:
    st.error(f'从电价鸭窝带数据没成功：{_dm[1]}')

_section = st.radio('栏目', ['储能优化', '绿电直连', 'API 接入'], horizontal=True,
                    key='top_section', label_visibility='collapsed')

if _section == 'API 接入':
    # 选功能 → 下载 token 内建的 notebook 包 (个人 token, 见 api/tokens.py / api_access_page.py)
    from api_access_page import render as _render_api_access
    _render_api_access(login_email=_login_email(), is_admin=_is_admin(), via_cf=_via_cf(),
                       api_get=api_get, api_post=api_post, api_delete=api_delete)
    st.stop()

if _section == '绿电直连':
    # ── 绿电直连独立区 (标准输入驱动, 数据不与储能互通) ──
    import numpy as _np

    def _synth_cf(kind: str, target_hours: float,
                  lat=None, lon=None, ninja_token=None, year=2019):
        """返回 (cf[8760], 来源标签). 优先 ninja 现场抓, 失败用合成曲线; 末了等比例缩放到目标利用小时."""
        cf = None; src = '合成'
        if kind == 'pv' and lat is not None and lon is not None:
            try:
                import sys as _s
                _gd = os.path.join(ROOT, 'src', 'green_direct')
                if _gd not in _s.path:
                    _s.path.insert(0, _gd)
                from core.ninja import fetch_pv_cf  # type: ignore
                arr = fetch_pv_cf(lat=float(lat), lon=float(lon),
                                  token=ninja_token or None, year=int(year))
                cf = _np.asarray(arr, dtype=float)
                src = 'ninja'
            except Exception:
                cf = None
        if cf is None or len(cf) < 8760:
            t = _np.arange(8760); hod = t % 24
            doy = t // 24
            seas = 1 + 0.25 * _np.sin(2 * _np.pi * (doy - 80) / 365)   # 季节
            if kind == 'pv':
                base = _np.clip(_np.sin(_np.pi * (hod - 6) / 12), 0, None) * seas
            else:  # wind: 全天, 夜间略高
                rng = _np.random.RandomState(7)
                base = _np.clip(0.45 + 0.25 * _np.sin(2 * _np.pi * t / 240)
                                + 0.1 * _np.cos(2 * _np.pi * (hod - 3) / 24)
                                + rng.normal(0, 0.08, 8760), 0.02, 1.0) * seas
            cf = base.astype(float)
        cf = _np.clip(cf, 0, None)
        cur = float(cf.sum())
        if cur > 0 and target_hours and target_hours > 0:
            cf = cf * (float(target_hours) / cur)     # 等比例缩放到目标利用小时
        return cf, src

    def _build_std_xlsx(path, load_kw, pv_cf, wind_cf, gd_price, node_price,
                        grid_price, params):
        """合成标准输入 xlsx (时序 8760 + 参数表), standard_io 可直接读."""
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
        wb = Workbook(); ws = wb.active; ws.title = '标准输入'
        HF = PatternFill('solid', fgColor='0EA5A4'); HFONT = Font(bold=True, color='FFFFFF')
        cols = ['时间', '负荷(kW)', '风电出力(CF)', '光伏出力(CF)',
                '绿电直供价(元/kWh)', '节点电价(元/kWh)', '负荷下网电价(元/kWh)']
        for ci, c in enumerate(cols, 1):
            cc = ws.cell(1, ci, c); cc.fill = HF; cc.font = HFONT
        ts = pd.date_range('2019-01-01', periods=8760, freq='h')
        L = _np.full(8760, float(load_kw)) if _np.isscalar(load_kw) else _np.asarray(load_kw)
        for i in range(8760):
            ws.cell(i + 2, 1, ts[i].strftime('%Y/%m/%d %H:%M'))
            ws.cell(i + 2, 2, round(float(L[i]), 1))
            ws.cell(i + 2, 3, round(float(wind_cf[i]), 5) if wind_cf is not None else None)
            ws.cell(i + 2, 4, round(float(pv_cf[i]), 5))
            ws.cell(i + 2, 5, round(float(gd_price), 4))
            ws.cell(i + 2, 6, round(float(node_price), 4))
            ws.cell(i + 2, 7, round(float(grid_price), 4))
        PK = 9
        for j, t in enumerate(['参数', '值', '单位/说明']):
            cc = ws.cell(1, PK + j, t); cc.fill = HF; cc.font = HFONT
        rows = [
            ('风电上限', params['wind_max'], 'kW'), ('风电下界', params['wind_min'], 'kW'),
            ('光伏上限', params['pv_max'], 'kW'),   ('光伏下界', params['pv_min'], 'kW'),
            ('储能上限', params['batt_max'], 'kWh'),('储能下界', params['batt_min'], 'kWh'),
            ('变压器容量', params['transformer'], 'kW 双向硬限'),
            ('风电成本', params['costw'], '元/kW'), ('光伏成本', params['costs'], '元/kW'),
            ('储能成本', params['costb'], '元/kWh'),
            ('储能C值', params['c_rate'], 'P/E 0.5=2h'),
            ('系统运行费', params['sys_ops'], '元/kWh 仅下网'),
            ('政府性基金附加', params['gov_fund'], '元/kWh 全部'),
            ('线损费', params['line_loss'], '元/kWh'),
            ('输配电价', params['td_vol'], '元/kWh 可0'),
            ('容量电价', params['cap_rate'], '元/kVA月'),
            ('自发自用率下限', params['absorption'], '占发电≥'),
            ('绿电渗透下限', params['green_ratio'], '占负荷≥'),
            ('上网比例上限', params['export_ratio'], '占发电≤'),
            ('折现率', params['discount'], ''), ('项目年限', params['years'], '年'),
            ('固定年成本', params['fixed_cost'], '万元/年'),
            # ── 经评细项 (缺省即 standard_io 默认) ──
            ('所得税率', params.get('income_tax', 0.25), ''),
            ('运维率', params.get('om_rate', 0.02), '×总投资'),
            ('贷款比例', params.get('loan_ratio', 0.70), ''),
            ('贷款利率', params.get('loan_rate', 0.05), ''),
            ('贷款年限', params.get('loan_years', 15), '年'),
            ('折旧年限', params.get('deprec_years', 15), '年'),
            ('残值率', params.get('residual_rate', 0.05), ''),
            ('平准化目标IRR', params.get('lcoe_irr', 0.08), 'LCOE卡的全投资IRR'),
            ('光伏运行期', params.get('life_pv', 25), '年'),
            ('风电运行期', params.get('life_wind', 20), '年'),
            ('储能运行期', params.get('life_batt', 12), '年'),
            # ── 开关 ──
            ('允许储能购网充电', params.get('allow_grid_charge', 0), '0禁(默认)/1允'),
            ('强制充放互斥', params.get('forbid_simul', 0), '0关(默认)/1开MILP'),
            ('计入削峰容量费', params.get('count_demand_saving', 0), '0否(默认)/1是'),
            ('容量费含固定', params.get('cap_fixed_on', 1), '1含(默认)/0不含'),
            ('自投扣输配', params.get('self_invest_strip_td', 1), '1扣(默认)/0不扣'),
        ]
        for r, (k, v, u) in enumerate(rows, 2):
            ws.cell(r, PK, k); ws.cell(r, PK + 1, v); ws.cell(r, PK + 2, u)
        for c, w in {1: 16, 2: 11, 3: 13, 4: 13, 5: 14, 6: 13, 7: 15, 9: 16, 10: 11, 11: 18}.items():
            ws.column_dimensions[get_column_letter(c)].width = w
        wb.save(path)

    st.markdown(
        '<div class="yzs-hero"><div class="yzs-hero-title">绿电直连定容</div></div>'
        '<div style="color:#64748B;font-size:0.9rem;margin:-12px 0 12px">'
        '1192 / 650 号文 · 标准输入驱动 · 数据与储能栏目独立不互通</div>',
        unsafe_allow_html=True)

    # ── 绿电直连标准数据: 按登录身份做用户隔离(风控) ──
    #   身份取 CF Access 注入的邮箱头(Cf-Access-Authenticated-User-Email);
    #   管理员(环境变量 GD_ADMIN_EMAILS, 逗号分隔)看根目录全部文件;
    #   其他登录用户各自隔离到 data/green_direct/用户空间/<key>/, 只看/只传自己的;
    #   本地/调试无 CF 身份时可设 GD_USER_ISOLATION=0 关闭隔离(回到共享目录)。
    _gd_root = os.path.join(ROOT, 'data', 'green_direct')
    gd_data_dir, _gd_pfx, _iso_label, _warn_no_id = _data_space(
        _gd_root, 'GD_USER_ISOLATION', '_gd_anon', seed_kind='green_direct')
    GD_SUBDIR = f'green_direct/{_gd_pfx}' if _gd_pfx else 'green_direct'   # 提交给 API 的路径前缀

    st.caption(f'数据空间：{_iso_label}　（仅显示与提交本空间内的标准输入文件）')
    if _warn_no_id:
        st.warning('经网关访问但未取到登录邮箱，已落入**临时隔离空间**。请确认 Cloudflare Access 已开启并注入 '
                   '`Cf-Access-Authenticated-User-Email` 身份头。')

    def _gd_xlsx_list():
        try:
            return sorted(f for f in os.listdir(gd_data_dir) if f.endswith('.xlsx'))
        except Exception:
            return []

    with st.expander('使用教程 (怎么用 · 点开看)', expanded=True):
        st.markdown("""
**整体流程：① 准备标准输入 → ② 跑定容反价 → ③ 看结果/下载报告**。
换一个新项目，**只需要改「标准输入」这份数据文件**（8760h 风光出力、负荷、节点电价等）；
财务/造价/运维等边界在「② 定容反价 → 经评模块」里按项目填（默认值只是参考起点）。**不用改任何代码**。

> 注意：**经评模块的取值会覆盖标准输入文件里内嵌的造价/融资/运维等参数**——以经评模块为准。
> 所以标准输入即使内嵌了旧造价/融资也不影响结果，只要经评模块填对即可。

---
**第 1 步 · 准备标准输入 (在 `① 数据合成/上传`)**
- **已有数据** → 「上传 xlsx」，上传后在「② 定容反价」下拉框即可选到。
- **没有数据** → 用「现场合成」：填负荷(MW)、经纬度(留 0 走合成曲线)、目标利用小时、价格等，点「合成标准输入」自动抓风光曲线并生成 xlsx。
- **不知道格式** → 下方「样例/模板」按钮下载一份，照列填即可。标准输入的**列结构固定、不用改**，只改里面的数值。
- 标准输入负责“时序与电价”；**造价/融资/运维/衰减/利用小时/到户电价组成**这些边界在经评模块里填，不进标准输入。

**第 2 步 · 跑定容反价 (在 `② 定容反价`)**
- 选标准输入 → 选 **IRR 目标口径**(资本金/全投资) 与三档目标(默认 6/7/8%) → 展开「经评模块」核对/修改边界 → 点「开始定容反价」。
- **默认输出一个【储能容量区间】**（不是单个数）：一次扫描给两端——紧阈值→下端(较小储能)、松阈值→上端(较大储能)，阈值可调。
- **IRR 目标口径**（三档输入正上方，不在经评模块内）：资本金 IRR（默认）或全投资 IRR，切换后三档标签与报告同步改。
- **经评模块**（默认按集团标准填好，逐项可改）：
  - 造价（风/光/储 + 固定造价 + 光伏容配比）、自有资本金%/贷款利率、评价年限、**折旧年限**；
  - **换电模式**：自定义 或 照搬储能预设(10y/15y-NO/15y-YES/20y-YES)；换电按【资本化+折旧抵税】口径；
  - **分段运维**（风/光 元/kW·年，逗号分隔）、**大修**（分年段）、**储能运维**(元/Wh·年)、委托运维、用地租金；
  - 风电退役年 + 退役后光伏电价（尾段）、风光衰减、利用小时、电芯更换、到户电价组成五项。
- **想直接指定容量**：勾「指定风光储容量」→ 跳过定容、单点反价。

**第 3 步 · 看结果 + 下载**
- 提交后页面下方出任务卡（异步几分钟），点「刷新」看进度/结果。
- 结果含：**定容区间** + 每端 **到户综合电价组成对比** + **逐年绿电直供量与收益表(含风电退役尾段)** + 逐年现金流 + **日内24h平均出力堆积图**。
- 下方下载：**整合 xlsx**（汇总/边界条件/定容区间/三档反求/到户电价组成/逐年直供收益/能量流/现金流/日内24h曲线含堆积图/8760调度log）+ **公文式测算报告(.md，项目信息 xxxx 占位)**。

> 提示：绿电直连数据放在**独立目录**，与“储能优化”栏目不互通。
""")
        # 样例下载：标准输入样例 + 输出样例(xlsx + 报告)
        _sample_dir = os.path.join(ROOT, 'data', 'green_direct', 'samples')
        _sc = st.columns(3)
        for _i, (_fn, _lbl) in enumerate([
                ('绿电直连标准输入_v2.xlsx', '样例·标准输入'),
                ('定容反价结果_样例.xlsx', '样例·输出xlsx'),
                ('测算报告_样例.docx', '样例·公文报告')]):
            _fp = os.path.join(_sample_dir, _fn)
            if os.path.exists(_fp):
                with open(_fp, 'rb') as _f:
                    _sc[_i].download_button(_lbl, data=_f.read(), file_name=_fn, key=f'smpl_{_i}')

    with st.expander('模型与方法说明', expanded=False):
        st.markdown(
            '本项目测算采用融和元储海内经·投顾模型。模型以政策知识库、现货电价数据库及私有项目库为基础，'
            '获取项目所在节点全年逐时现货出清价格，对齐新能源出力及弃电数据，结合数据中心 24 小时不间断、'
            '负荷曲线平坦的用电特性，以用户用电综合成本最低为优化目标，构建混合整数线性规划（MILP）模型，'
            '对全年 8760 小时风、光、储与负荷的电力电量平衡及储能充放电行为进行全过程模拟。'
            '模型基于融和元储储能产品设计参数与电站实际运行数据，合理选取储能系统运行边界与全生命周期性能衰减特性，'
            '在满足绿电直连各项政策管控约束的前提下，统筹平衡绿色电力就地消纳与用户用电成本，'
            '优化储能充放电行为以获取项目全生命周期收益最优，进而求解得到经济最优的储能配置方案及绿电直供电价。')

    gt_syn, gt_sr = st.tabs(['① 数据合成/上传', '② 定容反价'])

    # ───────────────────────── ① 数据合成 / 上传 ─────────────────────────
    with gt_syn:
        # 直接上传做好的标准数据
        _up = st.file_uploader('直接上传做好的标准数据 xlsx (上传后到 ② 定容反价 选用)',
                               type=['xlsx'], key='gd_upload')
        if _up is not None and st.session_state.get('_gd_up_done') != (_up.name, _up.size):
            try:
                _safe_name = os.path.basename(str(_up.name)).replace('\\', '_').replace('/', '_').lstrip('.') or 'upload.xlsx'
                if not _safe_name.endswith('.xlsx'):
                    _safe_name += '.xlsx'
                _gd_dst = os.path.join(gd_data_dir, _safe_name)
                if os.path.exists(_gd_dst):
                    _dup_upload_notice(_safe_name, _gd_dst)        # 同名不覆盖
                else:
                    with open(_gd_dst, 'wb') as _fo:
                        _fo.write(_up.getbuffer())
                    st.session_state['_gd_up_done'] = (_up.name, _up.size)
                    st.success(f'已上传 {_safe_name} → 可在 ②~⑥ 选用')
            except Exception as _e:
                st.error(f'上传失败: {_e}')
        
        # ── 样例/模板数据下载 ──
        st.markdown('**样例/模板数据下载**')
        col1, col2 = st.columns(2)
        try:
            _samples_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'src', 'green_direct', 'samples')
            with col1, open(os.path.join(_samples_dir, '绿电直连标准输入_v2.xlsx'), 'rb') as _f:
                st.download_button('下载 绿电直连标准输入_v2.xlsx (模板)', data=_f.read(),
                                   file_name='绿电直连标准输入_v2.xlsx',
                                   mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                   key='dl_gd_std_v2')
            with col2, open(os.path.join(_samples_dir, '绿电直连标准输入_可行示例.xlsx'), 'rb') as _f:
                st.download_button('下载 绿电直连标准输入_可行示例.xlsx (已验证可跑通)', data=_f.read(),
                                   file_name='绿电直连标准输入_可行示例.xlsx',
                                   mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                   key='dl_gd_std_feas')
        except Exception as e:
            st.caption(f'样例文件下载暂不可用: {e}')

        st.markdown('---')
        st.caption('或现场合成: 风/光 CF 抓 (ninja, 失败自动合成曲线) → 缩放到目标等效利用小时 → 写标准输入 xlsx')
        sc1, sc2, sc3 = st.columns(3)
        with sc1:
            syn_name = st.text_input('项目名 (输出 绿直_<名>.xlsx)', value='示例', key='syn_name')
            syn_load_mw = st.number_input('负荷 (MW, 恒定)', value=30.0, step=1.0, key='syn_load')
        with sc2:
            syn_lat = st.number_input('纬度 (留 0 = 用合成曲线)', value=0.0, format='%.4f', key='syn_lat')
            syn_lon = st.number_input('经度', value=0.0, format='%.4f', key='syn_lon')
            syn_token = st.text_input('ninja token (留空走缓存/合成)', value='', type='password', key='syn_tok')
        with sc3:
            syn_pv_h = st.number_input('光伏目标利用小时', value=1350, step=50, key='syn_pvh')
            syn_use_wind = st.checkbox('含风电', value=False, key='syn_wind')
            syn_wind_h = st.number_input('风电目标利用小时', value=2800, step=100, key='syn_windh',
                                         disabled=not st.session_state.get('syn_wind'))
        st.markdown('**价格 (元/kWh, 恒定)**')
        pc1, pc2, pc3 = st.columns(3)
        with pc1: syn_gd = st.number_input('绿电直供价', value=0.45, step=0.01, format='%.4f', key='syn_gd')
        with pc2: syn_node = st.number_input('节点电价(上网/储能卖)', value=0.28, step=0.01, format='%.4f', key='syn_node')
        with pc3: syn_grid = st.number_input('负荷下网电价(到户综合价)', value=0.55, step=0.01, format='%.4f', key='syn_grid')

        with st.expander('容量边界 / 造价 / 1192费用 / 650约束 / 经评', expanded=False):
            e1, e2, e3, e4 = st.columns(4)
            with e1:
                p_pvmax = st.number_input('光伏上限MW', value=100.0, key='p_pvmax')
                p_battmax = st.number_input('储能上限MWh', value=100.0, key='p_battmax')
                p_windmax = st.number_input('风电上限MW', value=0.0, key='p_windmax')
                p_tcap = st.number_input('变压器容量MW', value=63.0, key='p_tcap')
            with e2:
                p_costs = st.number_input('光伏成本元/kW', value=2800.0, key='p_costs')
                p_costb = st.number_input('储能成本元/kWh', value=700.0, key='p_costb')
                p_costw = st.number_input('风电成本元/kW', value=6000.0, key='p_costw')
                p_crate = st.number_input('储能C值(0.5=2h)', value=0.5, step=0.05, key='p_crate')
            with e3:
                p_sys = st.number_input('系统运行费', value=0.037, format='%.4f', key='p_sys')
                p_gov = st.number_input('政府基金附加', value=0.024069, format='%.6f', key='p_gov')
                p_line = st.number_input('线损费', value=0.016433, format='%.6f', key='p_line')
                p_td = st.number_input('输配电价(可0)', value=0.0972, format='%.4f', key='p_td')
                p_caprate = st.number_input('容量电价元/kVA月', value=21.6, key='p_caprate')
            with e4:
                p_abs = st.number_input('自发自用率下限', value=0.60, format='%.2f', key='p_abs')
                p_green = st.number_input('绿电渗透下限', value=0.35, format='%.2f', key='p_green',
                                          help='650号文: 现行≥30%负荷, 2030年起新增项目≥35%。默认按35%(更实际)。')
                p_exp = st.number_input('上网比例上限(风光储合计)', value=0.20, format='%.2f', key='p_exp')
                p_disc = st.number_input('折现率', value=0.06, format='%.3f', key='p_disc')
                p_years = st.number_input('项目年限', value=20, key='p_years')
                p_fixed = st.number_input('固定年成本万元', value=0.0, key='p_fixed')

        with st.expander('经评细项 / 开关 (缺省即默认值, 业主自投/反价用)', expanded=False):
            f1, f2, f3 = st.columns(3)
            with f1:
                p_tax = st.number_input('所得税率', value=0.25, format='%.2f', key='p_tax')
                p_om = st.number_input('运维率(×总投资)', value=0.02, format='%.3f', key='p_om')
                p_resid = st.number_input('残值率', value=0.05, format='%.2f', key='p_resid')
                p_lcoeirr = st.number_input('平准化目标IRR(LCOE)', value=0.08, format='%.2f', key='p_lcoeirr')
            with f2:
                p_loanr = st.number_input('贷款比例', value=0.70, format='%.2f', key='p_loanr')
                p_loanrate = st.number_input('贷款利率', value=0.05, format='%.3f', key='p_loanrate')
                p_loany = st.number_input('贷款年限', value=15, key='p_loany')
                p_depy = st.number_input('折旧年限', value=15, key='p_depy')
            with f3:
                p_lpv = st.number_input('光伏运行期', value=25, key='p_lpv')
                p_lwind = st.number_input('风电运行期', value=20, key='p_lwind')
                p_lbatt = st.number_input('储能运行期', value=12, key='p_lbatt')
            g1, g2, g3, g4, g5 = st.columns(5)
            with g1: p_allowgc = st.checkbox('允许储能购网充电', value=False, key='p_allowgc')
            with g2: p_simul = st.checkbox('强制充放互斥(MILP)', value=False, key='p_simul')
            with g3: p_demsav = st.checkbox('计入削峰容量费', value=False, key='p_demsav')
            with g4: p_capfix = st.checkbox('容量费含固定', value=True, key='p_capfix')
            with g5: p_striptd = st.checkbox('自投扣输配', value=True, key='p_striptd')

        if st.button('合成标准输入', type='primary', key='syn_go'):
            with st.spinner('抓取/合成 CF + 写 xlsx...'):
                lat = syn_lat if abs(syn_lat) > 1e-6 else None
                lon = syn_lon if abs(syn_lon) > 1e-6 else None
                pv_cf, pv_src = _synth_cf('pv', syn_pv_h, lat, lon, syn_token)
                wind_cf, wind_src = (None, '—')
                if syn_use_wind:
                    wind_cf, wind_src = _synth_cf('wind', syn_wind_h, lat, lon, syn_token)
                params = dict(
                    wind_max=p_windmax*1e3, wind_min=0, pv_max=p_pvmax*1e3, pv_min=0,
                    batt_max=p_battmax*1e3, batt_min=0, transformer=p_tcap*1e3,
                    costw=p_costw, costs=p_costs, costb=p_costb, c_rate=p_crate,
                    sys_ops=p_sys, gov_fund=p_gov, line_loss=p_line, td_vol=p_td, cap_rate=p_caprate,
                    absorption=p_abs, green_ratio=p_green, export_ratio=p_exp,
                    discount=p_disc, years=int(p_years), fixed_cost=p_fixed,
                    # 经评细项 + 开关
                    income_tax=p_tax, om_rate=p_om, residual_rate=p_resid, lcoe_irr=p_lcoeirr,
                    loan_ratio=p_loanr, loan_rate=p_loanrate, loan_years=int(p_loany),
                    deprec_years=int(p_depy), life_pv=int(p_lpv), life_wind=int(p_lwind),
                    life_batt=int(p_lbatt),
                    allow_grid_charge=int(p_allowgc), forbid_simul=int(p_simul),
                    count_demand_saving=int(p_demsav), cap_fixed_on=int(p_capfix),
                    self_invest_strip_td=int(p_striptd))
                fname = f'绿直_{syn_name}.xlsx'
                fpath = os.path.join(gd_data_dir, fname)
                _build_std_xlsx(fpath, syn_load_mw*1e3, pv_cf, wind_cf,
                                syn_gd, syn_node, syn_grid, params)
            st.success(f'已合成 {fname}  (光伏CF来源={pv_src} 利用小时={pv_cf.sum():.0f}h'
                       + (f', 风电={wind_src} {wind_cf.sum():.0f}h' if wind_cf is not None else '') + ')')
            st.caption('到 ② 定容反价 选这个文件跑求解')

    _gd_files = _gd_xlsx_list()
    _gd_opts = ['(请选)'] + _gd_files

    def _gd_submit(endpoint, body, mode_tag):
        r = api_post(endpoint, json_=body)
        if r.status_code in (200, 201):
            st.session_state['gd_job_id'] = r.json()['job_id']
            st.session_state['gd_mode'] = mode_tag
            st.rerun()
        else:
            st.error(f'提交失败 ({r.status_code}): {r.text[:300]}')

    # ②正向定容 / ③反向反价 / ④联合求解 / ⑤业主自投 的 API 端点后台保留,
    # 前台按需求只展示 ①数据合成 与 ②定容反价 两个页签.

    # ───────────────────────── ② 定容反价 (流水线) ─────────────────────────
    with gt_sr:
        sr_file = st.selectbox('标准输入', _gd_opts, key='sr_file')
        sr_irr_basis = st.radio('三档反求的IRR目标口径', ['资本金IRR', '全投资IRR'], index=1,
                                key='sr_irr_basis', horizontal=True,
                                help='三档目标锁在哪个口径的后税IRR上反求直供价：资本金(股东,默认) 或 全投资(项目整体)。'
                                     '高杠杆下两者差别大。切换后下面三档输入与报告标签同步改为该口径。')
        _bl = '资本金' if sr_irr_basis == '资本金IRR' else '全投资'
        sr1, sr2, sr3 = st.columns(3)
        with sr1: sr_e1 = st.number_input(f'{_bl}IRR档1(%)', value=6.0, step=0.5, key='sr_e1')
        with sr2: sr_e2 = st.number_input(f'{_bl}IRR档2(%)', value=7.0, step=0.5, key='sr_e2')
        with sr3: sr_e3 = st.number_input(f'{_bl}IRR档3(%)', value=8.5, step=0.5, key='sr_e3')
        sn1, sn2, sn3 = st.columns(3)
        sr_rep = sn1.number_input('代表档 / 敏感性基准（IRR %）', value=6.0, step=0.5,
                                  min_value=0.0, max_value=30.0, key='sr_rep',
                                  help='用于：① 报告与 xlsx 里「度电平准化售价」的显示口径；'
                                       '② 末章「总造价敏感性分析」以哪一档为基准反求价格。'
                                       '会自动取三档中最接近的一档，并在标签上如实标注实际用的档位。')
        sr_sens_step = sn2.number_input('敏感性步长（万元/档）', value=2000.0, min_value=1.0,
                                        step=100.0, key='sr_sens_step',
                                        help='总造价敏感性分析每档的变动金额。'
                                             '按项目投资体量调——小项目 2000 万一档太粗，可改 200/500/1000。')
        sr_sens_lv = sn3.number_input('上下各几档', value=3, min_value=1, max_value=6,
                                      step=1, key='sr_sens_lv',
                                      help='基准之外上下各扫几档。默认 3（共 7 行）。')
        st.caption(f'敏感性范围：基准 ± {sr_sens_step * sr_sens_lv:,.0f} 万元'
                   f'（步长 {sr_sens_step:,.0f} 万 × 上下各 {int(sr_sens_lv)} 档，共 {int(sr_sens_lv)*2+1} 行）')
        sr_price_on = st.checkbox('额外指定绿电直供到户价（在三档反求之外附加算一档 IRR，不影响定容）',
                                  value=False, key='sr_price_on',
                                  help='填绿电直供【到户价】（已含输配电价+政府性基金、并豁免系统运行费与线损）。'
                                       '程序换算回成本价（到户价−输配−基金）后，附加计算该价下的资本金/全投资IRR、'
                                       '回收期、NPV；三档反求与定容结果均不改变。')
        if sr_price_on:
            sr_pp = st.number_input('绿电直供到户价(元/kWh)', value=0.3200, step=0.01, format='%.4f', key='sr_pp',
                                    help='到户口径：含输配0.029+政府基金0.0434、豁免系统运行费与线损。')

        sr_blend_on = st.checkbox('额外指定用户综合到户电价（绿电直供＋网购电加权，反解绿电直供价）',
                                  value=False, key='sr_blend_on',
                                  help='业主/招标常直接要求"综合到户电价不超过 X 元/kWh"。填目标综合价后，'
                                       '程序按 综合价×年用电量 = 绿电到户价×绿电量 + 网购到户价×网购量 反解出绿电直供价，'
                                       '再评估该价下的 IRR/回收期/NPV。附加一档，不影响定容与三档反求。')
        if sr_blend_on:
            sr_bp = st.number_input('用户综合到户电价(元/kWh)', value=0.3000, step=0.01, format='%.4f',
                                    key='sr_bp',
                                    help='含网购电在内的整体平均到户电价。注意存在理论下限：'
                                         '网购那部分电量的电费已经固定，即使绿电免费也降不到下限以下；'
                                         '若填得过低，该档会返回“不可达”并给出下限值。')

        sr_fixed_on = st.checkbox('指定风光储容量（跳过自动定容）', value=False, key='sr_fixed_on',
                                  help='勾选后直接锁定容量单点反价；不勾选则输出【定容区间】(效率拐点↔回收红线)两端各一套价。')
        sr_payload_extra = {}
        if sr_fixed_on:
            fc1, fc2, fc3 = st.columns(3)
            with fc1: sr_fw = st.number_input('风电(MW)', value=300.0, step=10.0, key='sr_fw')
            with fc2: sr_fp = st.number_input('光伏(MW)', value=100.0, step=10.0, key='sr_fp')
            with fc3: sr_fb = st.number_input('储能(MWh)', value=138.6, step=5.0, key='sr_fb')
            sr_payload_extra['fixed_caps'] = {'wind': sr_fw * 1e3, 'pv': sr_fp * 1e3, 'batt': sr_fb * 1e3}
        sr_ps = None
        if not sr_fixed_on:
            sr_ps_on = st.checkbox('按指定绿电直供到户价定容（取 IRR / NPV 最高的储能容量）', value=False, key='sr_ps_on',
                                   help='给定绿电直供【到户价】，在储能扫描范围内逐点做全年生产模拟，按该价算经济性，'
                                        '取指标最高的储能容量（粗扫后在最优点两侧按 1/5 步长细扫）。'
                                        '三档 IRR 反求仍在最优容量上算一遍，作参照。勾选后下面的边际阈值不起作用。')
            if sr_ps_on:
                _pc1, _pc2 = st.columns(2)
                sr_ps_price = _pc1.number_input('定容用绿电直供到户价(元/kWh)', value=0.3200, step=0.01, format='%.4f',
                                                key='sr_ps_price',
                                                help='到户口径：含输配电价与政府性基金、豁免系统运行费与线损；'
                                                     '项目实收成本价 = 到户价 − 输配 − 基金。')
                sr_ps_metric = _pc2.radio('选优指标', ['IRR 最高', 'NPV 最高'], horizontal=True, key='sr_ps_metric',
                                          help='资本金还是全投资，跟上面「三档反求的IRR目标口径」走。'
                                               'IRR 最高一般偏小储能，NPV 最高偏大储能。')
                sr_ps = {'price': float(sr_ps_price), 'metric': 'npv' if sr_ps_metric.startswith('NPV') else 'irr'}
                st.caption(f"选优口径：{sr_irr_basis.replace('IRR', '')}{'NPV' if sr_ps['metric'] == 'npv' else 'IRR'} 最高")
        if not sr_fixed_on and not sr_ps:
            st.caption('定容输出一个【区间】：双边际阈值带。边际 = 每再加 1MWh 储能、自投后综合电价再降多少(元/kWh)，'
                       '随储能单调下降；阈值越紧(高)→储能越小(下端)，阈值越松(低)→储能越大(上端)。曲线较平，阈值敏感。')
            sc1, sc2 = st.columns(2)
            with sc1:
                sr_thr_hi = st.number_input('紧阈值→下端 (×10⁻⁵)', value=3.15, step=0.25, key='sr_thr_hi',
                                            help='边际首次跌破此(较高)值 → 区间下端(较小储能)。')
            with sc2:
                sr_thr_lo = st.number_input('松阈值→上端 (×10⁻⁵)', value=3.0, step=0.25, key='sr_thr_lo',
                                            help='边际首次跌破此(较低)值 → 区间上端(较大储能)。')
            sr_payload_extra['marginal_threshold'] = sr_thr_hi * 1e-5
            sr_payload_extra['marginal_threshold_loose'] = sr_thr_lo * 1e-5
            sr_auto = st.checkbox('自动寻优阈值（免手动调，落到目标区间宽度）', value=False, key='sr_auto',
                                  help='勾选后忽略上面手填阈值，程序复用已扫的边际曲线自动搜双阈值(固定紧松差0.25×10⁻⁵)，'
                                       '使定容区间宽度(上端−下端)落入下方 MWh 窗口。曲线只扫一次，寻优几乎不额外耗时。')
            if sr_auto:
                ab1, ab2 = st.columns(2)
                sr_band_lo = ab1.number_input('区间宽度下限(MWh)', value=80, step=10, key='sr_band_lo')
                sr_band_hi = ab2.number_input('区间宽度上限(MWh)', value=120, step=10, key='sr_band_hi')
            sr_knee = st.checkbox('膝盖检测定容（锚“边际最陡拐点”、见好就收；输出单个推荐容量，曲线抬高/漂移自适应）',
                                  value=False, key='sr_knee',
                                  help='勾选后定容锚在边际单步降幅最大的拐点(高价值肩部末端)，输出单个推荐容量而非区间。'
                                       '适合特性开启后边际曲线被抬高、没有天然平台时。与自动寻优阈值同时勾选则以膝盖为准。')

        # ══ 结算制式(稳定供应保障费用) — 二选一, 单独列在经评模块之外, 是影响下网电费口径的第一决策点 ══
        st.markdown('#### 结算制式（稳定供应保障费用，1192号文）')
        sr_tariff = st.radio(
            '结算制式', ['新两部制（默认）', '传统两部制（可靠性要求高/需容量备份项目可选）'],
            index=0, key='sr_tariff', horizontal=True, label_visibility='collapsed')
        if sr_tariff.startswith('新两部制'):
            st.info('**新两部制**：下网电量不再缴纳系统备用费、输配环节电量电费；自发自用绿电免缴电量电费。'
                    '容（需）量电费 = 按现行政策缴纳的容（需）量电费 ＋ 电压等级电量电价标准×平均负荷率×730h×接入公共电网容量（固定，与调度无关）。')
        else:
            st.info('**传统两部制**：给可靠性要求高、需容量备份的项目。容（需）量电费按现行政策执行；'
                    '电量电费改按【实际用电量（含自发自用）】×电压等级电量电价标准整体缴纳，不再享受自发自用电量费豁免。')
        sr_single = False   # 单一制已撤(与新两部制沟通口径重合, 不再作为独立选项)
        sr_legacy = sr_tariff.startswith('传统两部制')

        # ── 经评模块（造价/融资/运维/衰减/利用小时/电芯更换；默认可作起点，按项目调）──
        with st.expander('经评模块（财务与边界条件，默认可作起点，按项目改）', expanded=False):
            st.warning('本模块的取值会**覆盖**标准输入文件里内嵌的造价/融资/运维等参数——'
                       '一切以本模块为准（标准输入只提供风光出力、负荷、节点电价等时序数据）。')

            st.markdown('#### 造价 / 融资 / 项目期')
            cc1, cc2, cc3, cc4 = st.columns(4)
            f_costw = cc1.number_input('风电造价(元/W)', value=4.4, step=0.1, key='f_costw',
                                       help='风电单位造价，按交流容量。')
            f_costs = cc2.number_input('光伏造价(元/Wp)', value=2.8, step=0.1, key='f_costs',
                                       help='光伏单位造价，按直流 Wp 计；下方容配比折算到交流容量。默认 2.8 元/Wp(平台光伏口径)。')
            f_costb = cc3.number_input('储能造价(元/Wh)', value=0.80, step=0.01, key='f_costb',
                                       help='储能系统单位造价(元/Wh)。默认按 V3.4.2 风控口径：4h 0.80、2h 0.83，其间线性。')
            f_fixcap = cc4.number_input('固定造价(万元)', value=11000.0, step=500.0, key='f_fixcap',
                                        help='与风光储容量无关的固定投资：升压站/送出线路/接入/平台等。')
            f_dcac = st.number_input('光伏容配比(DC/AC)', value=1.2, step=0.05, key='f_dcac',
                                     help='光伏直流:交流 容量比(如1.2)。造价按 Wp(直流)、发电按交流容量。纯交流填1.0。')
            fc1, fc2, fc3 = st.columns(3)
            f_equity = fc1.number_input('自有资本金(%)', value=20.0, step=5.0, key='f_equity',
                                        help='自有资本金占总投资比例，其余为贷款。')
            f_loanr = fc2.number_input('贷款利率(%)', value=3.5, step=0.1, key='f_loanr',
                                       help='长期贷款年利率。')
            f_simyr = fc3.number_input('评价年限(年)', value=25, min_value=5, max_value=40, step=1, key='f_simyr',
                                       help='财务评价计算期(含建设期)。选储能换电预设(下方)时此值被模式锁定。')
            dp1, dp2, dp3 = st.columns(3)
            f_deprec = dp1.number_input('折旧年限(年)', value=20, min_value=5, max_value=30, step=1, key='f_deprec',
                                        help='固定资产折旧年限(直线法)。折旧越短、前期税盾越大。')
            f_stom = dp2.number_input('储能运维(元/Wh·年)', value=0.006, min_value=0.0, max_value=0.05,
                                      step=0.001, format='%.3f', key='f_stom',
                                      help='储能系统年运维基础单价(元/Wh·年)。V3.4.2：0.006，质保期满后另加 0.003，年增 1%(线性)。')
            sw1, sw2, sw3 = st.columns(3)
            f_stom_pw = sw1.number_input('储能质保期满后运维加价(元/Wh·年)', value=0.003, min_value=0.0,
                                         max_value=0.05, step=0.001, format='%.3f', key='f_stom_pw',
                                         help='V3.4.2：质保期满后在基础单价上另加 0.003。填 0 = 旧口径单一单价。')
            f_stom_wy = sw2.number_input('储能质保年限(年)', value=5, min_value=0, max_value=20, step=1,
                                         key='f_stom_wy')
            f_stom_g = sw3.number_input('储能运维年增(%,线性)', value=1.0, min_value=0.0, max_value=10.0,
                                        step=0.5, key='f_stom_g',
                                        help='V3.4.2：第 t 年运维 = 单价 × (1 + 1% × (t−1))。')
            f_spotf = dp3.number_input('余电上网折算系数', value=1.0, min_value=0.1, max_value=1.5, step=0.05,
                                       format='%.2f', key='f_spotf',
                                       help='余电上网现货收益折算系数，在节点电价基础上再乘，反映实际市场交易能力。'
                                            '默认1.0；注意：若标准输入的节点电价已含0.7折(=实时出清×0.7−线损)，此处保持1.0即可，'
                                            '别再乘0.7重复；若节点电价是原始出清价，可填0.7。')
            f_nosimul = st.checkbox('买卖互斥·绿电优先自用（同一时刻不能既下网买电又余电上网）', value=True,
                                    key='f_nosimul',
                                    help='勾选(默认)=自发自用余电上网口径：绿电必须先满足负荷，同一小时不能一边从电网买电、'
                                         '一边把绿电/储能高价卖网。取消勾选=允许尖峰套利(全额上网+全额购电、分表结算)，'
                                         '储能会为吃尖峰节点价而大幅放大定容。两种口径的最优储能容量可差一个量级。')
            f_noexprev = st.checkbox('经评不计余电上网收入（上网电量照发，收入不归项目）', value=False,
                                     key='f_noexprev',
                                     help='勾选后：LP 照旧(仍允许上网、仍按上网收益定容，容量结果不变)，'
                                          '只是现金流/反价里把余电上网收入置 0 —— 适用于上网收益归电网或业主、不进项目损益的口径。'
                                          '直供价会相应抬高；报告「边界条件」会如实标注被剔除了多少万元。'
                                          '上网【电量】仍照常展示，因为电确实送出去了。')
            f_nostor2load = st.checkbox('不优化下网电（储能放电不得顶替下网电量，只能上网）', value=False,
                                        key='f_nostor2load',
                                        help='勾选后 LP 加约束 s2l=0：储能放电只能上网，不能用来减少下网电量；'
                                             '下网电 = 负荷 − 风光直供，完全被动。适用于下网侧属于用户原有供电合同、'
                                             '项目不计这部分降本的口径。注意：与「上网≤20%发电」红线叠加后储能出口很窄，'
                                             '定容通常明显变小甚至趋零 —— 这是口径的必然结果，不是算错。')
            if f_nostor2load:
                st.error('**不优化下网电 = 储能放电不得供负荷（只能上网），储能对消纳与绿电渗透率无效。**')

            st.markdown('#### 运维 / 衰减 / 电芯更换')
            st.caption('运维管理费按【分段】(元/kW·年，逗号分隔，每5年一档)；风电只到退役年，光伏全程。')
            oc1, oc2 = st.columns(2)
            f_wom_b = oc1.text_input('风电运维分段', value='26.76,44.61,49.07,53.53', key='f_wom_b',
                                     help='风电运维管理费逐段单价(元/kW·年)，每5年一档。')
            f_pom_b = oc2.text_input('光伏运维分段', value='30.4,45.2,59.3,59.3,59.3', key='f_pom_b',
                                     help='光伏运维逐段单价(元/kW交流·年)，每5年一档。默认按平台光伏经评口径折算：'
                                          '修理费 0.1%/0.3%/1%(运营1~4/5~8/9~25年, 按 2.8元/Wp 静态投资)+保险 0.05%+材料 10+其他 10 元/kWp，'
                                          '×容配比 1.2 折交流；人员与用地另在下方填。')
            ov1, ov2, ov3, ov4 = st.columns(4)
            f_ov1 = ov1.number_input('大修 6-10年(万/年)', value=350.0, step=10.0, key='f_ov1',
                                     help='风光大修/材料费(设备质保期后)。')
            f_ov2 = ov2.number_input('大修 11-20年(万/年)', value=500.0, step=10.0, key='f_ov2')
            f_ov3 = ov3.number_input('大修 退役后(万/年)', value=50.0, step=10.0, key='f_ov3',
                                     help='风电退役后仅剩光伏的大修/材料费。')
            f_stov = ov4.number_input('储能大修(万/年)', value=0.0, step=10.0, key='f_stov',
                                      help='储能大修/材料费(除电芯更换外)，按实际填。')
            fo1, fo2, fo3, fo4 = st.columns(4)
            f_staff = fo1.number_input('委托运维(万/年)', value=123.0, step=10.0, key='f_staff',
                                       help='委托运维/人员费(万/年)，风电退役后清零。')
            f_land = fo2.number_input('用地租金(万/年)', value=70.0, step=5.0, key='f_land',
                                      help='「直接填年总额」模式下生效；选「按占地推算」时忽略此值。')
            f_windlife = fo3.number_input('风电退役年', value=20, min_value=5, max_value=40, step=1, key='f_windlife',
                                          help='风电寿命截止年；之后仅剩光伏。')
            f_tailp = fo4.number_input('退役后光伏电价(元/kWh)', value=0.10, step=0.01, format='%.2f', key='f_tailp',
                                       help='风电退役后，仅剩光伏电量的上网折算电价(含税)。')
            # ── 用地租金填法: 直接填总额 / 按占地随定容结果推算 ──
            #   定容前不知道光伏做多大 → 也就不知道占多少亩 → 没法预先填年租金总额。
            st.markdown('*用地租金*')
            f_land_mode = st.radio('填法', ['直接填年总额（上方"用地租金"）', '按占地推算（亩/MW × 元/亩·年）'],
                                   index=0, horizontal=True, key='f_land_mode',
                                   help='做定容时光伏容量是算出来的，占地亩数事先不知道。'
                                        '选「按占地推算」后，用 LP 定出的容量现算租金，容量变租金跟着变。')
            f_land_cfg = {}
            if f_land_mode.startswith('按占地'):
                lm1, lm2, lm3 = st.columns(3)
                f_mu_pv = lm1.number_input('光伏占地(亩/MW)', value=25.0, min_value=0.0, step=1.0,
                                           key='f_mu_pv', help='地面光伏常用口径 25 亩/MW。')
                f_mu_wd = lm2.number_input('风电占地(亩/MW)', value=0.0, min_value=0.0, step=1.0,
                                           key='f_mu_wd',
                                           help='默认 0 = 不计。风电通常只算机位+道路永久占地，'
                                                '口径与光伏差别很大，按项目实际填。')
                f_rent_mu = lm3.number_input('租金单价(元/亩·年)', value=800.0, min_value=0.0, step=50.0,
                                             key='f_rent_mu')
                f_land_cfg = {'land_rent_per_mu': float(f_rent_mu),
                              'mu_per_mw_pv': float(f_mu_pv), 'mu_per_mw_wind': float(f_mu_wd)}
                st.caption(f'年租金 =（光伏MW × {f_mu_pv:g} + 风电MW × {f_mu_wd:g}）× {f_rent_mu:g} 元/亩·年。'
                           f'例：100 MW 光伏 → {100*f_mu_pv:,.0f} 亩 → '
                           f'{100*f_mu_pv*f_rent_mu/1e4:,.1f} 万元/年。'
                           f'实际亩数与租金按定容结果计算，并写入报告「边界条件」。')

            f_extra = st.number_input('额外固定成本(万元/年)', value=0.0, step=10.0, key='f_extra',
                                      help='上面没覆盖的其它逐年固定成本，自行测算后填。')
            dc1, dc2, dc3, dc4 = st.columns(4)
            f_wdegr = dc1.number_input('风电衰减(%/年)', value=0.3, step=0.1, key='f_wdegr')
            f_pdegr = dc2.number_input('光伏衰减(%/年)', value=0.4, step=0.1, key='f_pdegr',
                                       help='首年之后的逐年衰减。平台口径：首年 1%、之后 0.4%/年；'
                                            '首年 1% 应已含在光伏利用小时/出力曲线里(按首年发电填)。')
            f_whrs = dc3.number_input('风电利用小时(h)', value=1950, step=50, key='f_whrs')
            f_phrs = dc4.number_input('光伏利用小时(h)', value=1560, step=50, key='f_phrs')
            st.markdown('##### 换电模式（对齐储能：换电资本化 + 折旧抵税）')
            _GMODE = {   # 照搬储能: (评价年限, 换电年, 新电池折旧年限)
                '10y':     (10, 0,  0),
                '15y-NO':  (15, 0,  0),
                '15y-YES': (15, 8,  8),
                '20y-YES': (20, 11, 10),
            }
            g_replace_mode = st.radio(
                '换电模式', ['自定义', '10y', '15y-NO', '15y-YES', '20y-YES'],
                index=0, key='g_replace_mode', horizontal=True,
                format_func=lambda x: {'自定义': '自定义', '10y': '10年·不换', '15y-NO': '15年·不换',
                                       '15y-YES': '15年·Y8换', '20y-YES': '20年·Y11换'}[x],
                help='照搬储能4模式：选预设即锁定[评价年限+换电年+新电池折旧年限]并覆盖上方"评价年限"与下方"电芯更换年"；'
                     '自定义=用上方[评价年限]与下方[电芯更换占比/更换年]自由设。换电一律按【资本化+折旧抵税】口径(对齐储能)。')
            rc1, rc2 = st.columns(2)
            f_cellf = rc1.number_input('电芯更换占储能造价(%)', value=25.0, step=5.0, key='f_cellf',
                                       help='换电金额 = 此占比 × 储能造价。V3.4.2：第 11 年换直流侧 0.20 元/Wh，'
                                            '按 0.80 元/Wh 造价即 25%。储能预设模式也用此占比定换电金额。')
            f_celly = rc2.number_input('电芯更换年（自定义模式用）', value=11, min_value=0, max_value=40,
                                       step=1, key='f_celly',
                                       help='仅自定义模式生效(0=不换)；选储能预设时被模式的换电年覆盖。')
            if g_replace_mode == '自定义':
                _g_simyr, _g_celly, _g_repl_dep = int(f_simyr), int(f_celly), 0
                st.caption(f'自定义：评价年限 {int(f_simyr)} 年、电芯更换年 {int(f_celly)}(0=不换)、新电池折旧取剩余年限。')
            else:
                _g_simyr, _g_celly, _g_repl_dep = _GMODE[g_replace_mode]
                _txt = (f'Y{_g_celly} 换、新电池折旧 {_g_repl_dep} 年' if _g_celly else '不换电')
                st.caption(f'预设 {g_replace_mode}：评价年限锁 {_g_simyr} 年、{_txt}（覆盖上方"评价年限"与下方"电芯更换年"）。')
            st.markdown('#### 到户电价组成 / 省份负荷率')
            import sys as _s
            _gd = os.path.join(ROOT, 'src', 'green_direct')
            if _gd not in _s.path:
                _s.path.insert(0, _gd)
            from core.province_load_factor import (ALL_PROVINCES, get_load_factor,  # type: ignore
                                                     DEFAULT_PROVINCE, DEFAULT_LOAD_FACTOR)
            from core.province_misc_fee import (ALL_MISC_PROVINCES, get_misc_fee,  # type: ignore
                                                 DEFAULT_MISC_PROVINCE, DEFAULT_MISC_REGIME)
            st.caption('选省份 + 制式，自动带出该省真实杂费构成（输配/基金/系统运行费/线损）与平均负荷率，均可手动改。')
            pv1, pv2 = st.columns(2)
            _prov_opts = ['(不选省份，用默认值)'] + ALL_MISC_PROVINCES
            _prov_idx = _prov_opts.index(DEFAULT_MISC_PROVINCE) if DEFAULT_MISC_PROVINCE in _prov_opts else 0
            f_province = pv1.selectbox('省份', _prov_opts, index=_prov_idx, key='f_province')
            f_regime = pv2.radio('杂费制式', ['两部制220kV', '单一制35kV'], index=0, key='f_regime', horizontal=True)
            _misc_fee, _misc_hit = get_misc_fee(f_province, f_regime)
            if not _misc_hit:
                _misc_fee = {'line_loss': 0.0127, 'td_price': 0.0290, 'gov_fund': 0.0434, 'sys_op_fee': 0.1006}
                st.caption('[未匹配] 该省份/制式无内置数据，用通用默认值，建议手动核实。')
            else:
                _none_cols = [k for k, v in _misc_fee.items() if v is None]
                if _none_cols:
                    st.caption(f'[无此项] {f_province}/{f_regime} 不收 {"、".join(_none_cols)}，已按0处理。')
                    _misc_fee = {k: (0.0 if v is None else v) for k, v in _misc_fee.items()}

            st.caption('到户电价组成(元/kWh) — 用于「到户综合电价组成对比」表；绿电直供豁免系统运行费/线损。'
                       '网购电量价默认从标准输入的逐时下网电价自动推导（下网电价均值−杂费），无需手填。')
            f_tenergy_manual = st.checkbox('手动指定网购电量价（默认自动从标准输入下网电价推导）',
                                           value=False, key='f_tenergy_manual',
                                           help='不勾（推荐）：网购电量价 = 标准输入逐时下网电价均值 − 杂费(输配+基金+系统运行费+线损)，'
                                                '与文件实际购电价一致，仅用于到户组成对比展示。勾选后可手动覆盖。')
            tc1, tc2, tc3, tc4, tc5 = st.columns(5)
            if f_tenergy_manual:
                f_tenergy = tc1.number_input('网购电量价', value=0.2608, step=0.005, format='%.4f', key='f_tenergy')
            else:
                tc1.markdown('**网购电量价**')
                tc1.caption('自动推导')
                f_tenergy = None
            _misc_key = f'{f_province}_{f_regime}'   # 换省份/制式即刷新默认值(带出真实杂费)
            f_ttd = tc2.number_input('输配电价', value=round(_misc_fee['td_price'], 4), step=0.005,
                                     format='%.4f', key=f'f_ttd_{_misc_key}')
            f_tgov = tc3.number_input('政府性基金', value=round(_misc_fee['gov_fund'], 4), step=0.005,
                                      format='%.4f', key=f'f_tgov_{_misc_key}')
            f_tsys = tc4.number_input('系统运行费', value=round(_misc_fee['sys_op_fee'], 4), step=0.005,
                                      format='%.4f', key=f'f_tsys_{_misc_key}')
            f_tloss = tc5.number_input('线损/上网折价', value=round(_misc_fee['line_loss'], 4), step=0.005,
                                       format='%.4f', key=f'f_tloss_{_misc_key}')

            st.caption('平均负荷率(1192号文容量电费固定部分参数：容量电费 = 需量电费 ＋ 输配电价×平均负荷率×730h×接入容量) — '
                       '沿用上方选择的省份，自动带出公布值，可自行改。无官方公布数据的省份回退全国默认 50%。')
            if f_province in ALL_PROVINCES:
                _lf_val, _lf_official, _lf_note = get_load_factor(f_province)
                _lf_help = (f'{f_province}官方公布值' if _lf_official
                            else f'{f_province}无官方公布数据，定性方向"{_lf_note}"，暂用全国默认{DEFAULT_LOAD_FACTOR*100:.0f}%，建议核实当地最新公布值')
            else:
                _lf_val, _lf_official, _lf_help = DEFAULT_LOAD_FACTOR, False, '未选省份，用全国默认值'
            f_loadfactor = st.number_input('平均负荷率(%)', value=round(_lf_val * 100, 2), min_value=1.0,
                                           max_value=100.0, step=0.5, format='%.2f',
                                           key=f'f_loadfactor_{f_province}',   # 换省份即刷新默认值(带出公布值)
                                           help=_lf_help + '；可手动改。')
            st.caption(('[官方公布] ' if _lf_official else '[估算] ') + _lf_help)

            # ── 两部制基本电费: 容量制 / 需量制 二选一 ──
            #   历史上这两个费率共用一个字段(标准输入叫「容量电价」却拿去乘申报需量),
            #   口径不同会系统性少算约 1/3, 这里显式拆开。
            st.markdown('#### 两部制基本电费（容量制 / 需量制 二选一）')
            st.caption('两者是**互斥**的两种计费方式，费率口径也不同，不能混用：'
                       '**按容量** = 变压器（接入）容量 × 容量电价(元/kVA·月)，与调度无关、削峰省不到钱；'
                       '**按需量** = 申报需量 × 需量电价(元/kW·月)，可通过储能削峰压低。'
                       '国内常规换算 **需量电价 ≈ 容量电价 × 1.5**。'
                       '（这一项之外，1192 号文还有一笔"电量电价×平均负荷率×730h×接入容量"的固定部分，'
                       '由上面的输配电价与平均负荷率自动算出，不在此处填。）')
            bf1, bf2, bf3 = st.columns([1.2, 1, 1])
            f_basis = bf1.radio('计费方式', ['按需量（申报需量×需量电价）', '按容量（变压器容量×容量电价）'],
                                index=0, key='f_basic_basis',
                                help='负荷波动大、能靠储能削峰的选按需量；平负荷（如数据中心）'
                                     '通常按容量更划算，且此时"降申报需量"功能无效会自动关闭。')
            _is_demand = f_basis.startswith('按需量')
            f_cap_rate = bf2.number_input('容量电价(元/kVA·月)', value=21.6, min_value=0.0,
                                          step=0.5, format='%.2f', key='f_cap_rate',
                                          disabled=_is_demand,
                                          help='按容量计费时生效；乘变压器/接入容量。')
            f_dem_rate = bf3.number_input('需量电价(元/kW·月)', value=round(21.6 * 1.5, 2),
                                          min_value=0.0, step=0.5, format='%.2f', key='f_dem_rate',
                                          disabled=not _is_demand,
                                          help='按需量计费时生效；乘申报需量。常规 ≈ 容量电价×1.5。')
            if _is_demand:
                st.caption(f'当前：**按需量** {f_dem_rate:.2f} 元/kW·月 × 申报需量 × 12。'
                           f'（换算参考：容量电价 {f_cap_rate:.2f} × 1.5 = {f_cap_rate*1.5:.2f}）')
            else:
                st.caption(f'当前：**按容量** {f_cap_rate:.2f} 元/kVA·月 × 变压器容量 × 12（常数）。'
                           f'此方式下「降申报需量」不起作用，已自动关闭。')

            def _parse_bands(s):
                try:
                    return [float(x) for x in str(s).replace('，', ',').split(',') if x.strip()]
                except Exception:
                    return None
            _wl = int(f_windlife)
            st.markdown('#### 高级：需量管理 / 交直流分开定容')
            sr_dd = st.checkbox(
                                '允许降申报需量（储能削电网尖峰、压低申报需量省容量费）', value=False, key='sr_dd',
                                help='开后 LP 用储能削减电网下网尖峰，把申报需量从负荷峰值压低（下限=占平均负荷比），'
                                     '按容量电价省下容量费并计入年降本。会改变定容（储能变大）。关=申报需量钉在负荷峰值。')
            sr_dd_floor = 0.70; sr_dd_dim = False
            if sr_dd:
                sr_dd_floor = st.number_input('申报需量下限（×平均负荷）', value=0.70, min_value=0.10, max_value=1.00,
                                              step=0.05, format='%.2f', key='sr_dd_floor',
                                              help='申报需量不得低于此比例×平均负荷，防 LP 过度削峰。默认 0.7。')
                sr_dd_dim = st.checkbox('　└ 边际递减（深削风险厌恶：分档 credit 100/60/30%，末档 70%峰值封底）',
                                        value=False, key='sr_dd_dim',
                                        help='不可断电数据中心对深削申报需量有风险厌恶：开后削得越深、容量费 credit 越低'
                                             '（峰值→95%记100%，95→85%记60%，85→70%记30%），定容更保守；关=线性、按上面下限封底。')
            sr_od = st.checkbox('交直流分开定容（优化储能时长：电芯+PCS 分开算，护栏 2–10h）', value=False, key='sr_od',
                                help='开后储能能量(电芯,元/kWh)与功率(PCS,元/kW)分开定容，LP 优化最优时长；关=固定 4h、单一储能造价。')
            sr_costb_dc, sr_costb_ac, sr_dur_lo, sr_dur_hi, sr_dur_int = 500.0, 200.0, 2.0, 10.0, True
            if sr_od:
                _od1, _od2, _od3, _od4 = st.columns(4)
                sr_costb_dc = _od1.number_input('电芯(元/kWh)', value=500.0, step=10.0, key='sr_costb_dc')
                sr_costb_ac = _od2.number_input('PCS(元/kW)', value=200.0, step=10.0, key='sr_costb_ac')
                sr_dur_lo = _od3.number_input('时长下限(h)', value=2.0, min_value=0.5, max_value=24.0, step=0.5, key='sr_dur_lo')
                sr_dur_hi = _od4.number_input('时长上限(h)', value=10.0, min_value=0.5, max_value=24.0, step=0.5, key='sr_dur_hi')
                sr_dur_int = st.checkbox('　└ 时长取整数小时（2,3,…,10h）', value=True, key='sr_dur_int',
                                         help='勾选(推荐)：时长只能取整数小时，小数时长无物理意义。取消=连续时长。')
            st.markdown('#### 综合弃电率约束与对比')
            sr_curtail_on = st.checkbox('限制主方案综合弃电率', value=False, key='sr_curtail_on',
                help='综合弃电量除以风光理论发电量；启用后作为优化约束，可能导致原容量范围内无解。')
            sr_curtail_max = st.number_input('主方案综合弃电率上限（%）', min_value=0.01,
                max_value=99.99, value=8.0, step=0.5, key='sr_curtail_max', disabled=not sr_curtail_on)
            sr_curtail_caps = st.multiselect('额外对比的综合弃电率上限（%）',
                options=[1, 3, 5, 8, 10, 15, 20], default=[], key='sr_curtail_caps',
                help='锁定主方案风光容量，在输入的储能上限内比较配储及经济性，并写入报告。')
            sr_payload_extra['finance'] = {
                'curtail_max': (float(sr_curtail_max) / 100.0 if sr_curtail_on else None),
                'curtail_caps': [float(x) / 100.0 for x in sr_curtail_caps],
                'retail_energy_price': f_tenergy, 'td_price': f_ttd, 'gov_fund': f_tgov,
                'sys_op_fee': f_tsys, 'line_loss': f_tloss,
                'single_tariff': bool(sr_single),
                'legacy_two_part_tariff': bool(sr_legacy),
                'AVG_LOAD_FACTOR': float(f_loadfactor) / 100.0,
                # 两部制基本电费: 二选一, 费率口径不同不可混用
                'REPRESENTATIVE_IRR': float(sr_rep),
                'SENS_STEP_WAN': float(sr_sens_step), 'SENS_LEVELS': int(sr_sens_lv),
                'BASIC_FEE_BASIS': ('demand' if f_basis.startswith('按需量') else 'capacity'),
                'PRICE_CAP_OLD': float(f_cap_rate),
                'PRICE_DEMAND': float(f_dem_rate),
                'optimize_declared_demand': bool(sr_dd),
                'declared_demand_floor_ratio': float(sr_dd_floor),
                'demand_reduction_diminishing': bool(sr_dd_dim),
                'optimize_duration': bool(sr_od),
                'costb_dc': float(sr_costb_dc), 'costb_ac': float(sr_costb_ac),
                'duration_min_h': float(sr_dur_lo), 'duration_max_h': float(sr_dur_hi),
                'duration_integer': bool(sr_dur_int),
                'costw_per_w': f_costw, 'costs_per_w': f_costs, 'costb_per_wh': f_costb,
                'pv_dc_ac_ratio': f_dcac,
                'fixed_capex_wan': f_fixcap, 'equity_ratio': f_equity / 100.0, 'loan_rate': f_loanr / 100.0,
                'sim_years': int(_g_simyr), 'irr_basis': 'quan' if sr_irr_basis == '全投资IRR' else 'equity',
                'deprec_years': int(f_deprec), 'storage_om_per_wh': f_stom, 'spot_export_factor': f_spotf,
                'storage_om_post_warranty_per_wh': f_stom_pw, 'storage_warranty_years': int(f_stom_wy),
                'storage_om_growth': f_stom_g / 100.0,
                'no_simul_import_export': bool(f_nosimul),
                'EXCLUDE_EXPORT_REVENUE': bool(f_noexprev),      # 经评不计余电上网收入(LP 不变)
                'NO_STORAGE_TO_LOAD': bool(f_nostor2load),       # 不优化下网电(储能放电不得顶替下网)
                'auto_threshold': bool(locals().get('sr_auto', False)),
                'auto_band_mwh': ([float(locals().get('sr_band_lo', 80)), float(locals().get('sr_band_hi', 120))]
                                  if locals().get('sr_auto', False) else None),
                'auto_knee': bool(locals().get('sr_knee', False)),
                'wind_om_bands': _parse_bands(f_wom_b), 'pv_om_bands': _parse_bands(f_pom_b),
                'overhaul_bands': [[6, 10, f_ov1], [11, min(20, _wl), f_ov2], [_wl + 1, int(_g_simyr), f_ov3]],
                'storage_overhaul_wan': f_stov, 'staff_om_wan': f_staff, 'land_rent_wan': f_land,
                **f_land_cfg,
                'wind_life': _wl, 'tail_pv_price': f_tailp, 'extra_fixed_cost_wan': f_extra,
                'wind_degr': f_wdegr / 100.0, 'pv_degr': f_pdegr / 100.0,
                'wind_hours': int(f_whrs), 'pv_hours': int(f_phrs),
                'cell_replace_frac': f_cellf / 100.0, 'cell_replace_year': int(_g_celly),
                'batt_replace_deprec_years': int(_g_repl_dep),
            }

        # ── 边界条件活口: 默认就是标准输入文件里生效的值, 改了以界面为准 ──
        with st.expander('边界条件（税率 / 折现 / 残值 / 运行期 / 650 政策约束）', expanded=False):
            _bp, _bp_err = {}, ''
            if sr_file != '(请选)':
                try:
                    _bf = os.path.join(gd_data_dir, sr_file)
                    _bp = _gd_std_params(_bf, os.path.getmtime(_bf))
                except Exception as _e:
                    _bp_err = str(_e)[:160]
            st.caption('下面填的就是**这份标准输入文件里当前生效的值**（文件没填的按模型默认），可以直接改，改了以这里为准。'
                       + (f'　读文件参数失败，先用模型默认：{_bp_err}' if _bp_err else ''))
            _bk = '::' + sr_file          # 换文件要重新按新文件预填, 否则 Streamlit 会沿用上一份的控件状态
            def _bv(k, d):
                v = _bp.get(k)
                return float(d if v is None else v)
            t1, t2, t3, t4 = st.columns(4)
            b_tax = t1.number_input('所得税率(%)', value=_bv('income_tax', 0.25) * 100, min_value=0.0,
                                    max_value=50.0, step=1.0, format='%.2f', key=f'sr_b_tax{_bk}')
            b_disc = t2.number_input('折现率(%)', value=_bv('discount_rate', 0.06) * 100, min_value=0.0,
                                     max_value=20.0, step=0.5, format='%.2f', key=f'sr_b_disc{_bk}')
            b_res = t3.number_input('残值率(%)', value=_bv('residual_rate', 0.05) * 100, min_value=0.0,
                                    max_value=30.0, step=1.0, format='%.2f', key=f'sr_b_res{_bk}')
            b_loany = t4.number_input('贷款年限(年)', value=int(_bv('loan_years', 15)), min_value=1,
                                      max_value=30, step=1, key=f'sr_b_loany{_bk}')
            m1, m2, m3 = st.columns(3)
            b_omr = m1.number_input('运维率(%×总投资)', value=_bv('om_rate', 0.02) * 100, min_value=0.0,
                                    max_value=20.0, step=0.1, format='%.2f', key=f'sr_b_omr{_bk}',
                                    help='只有没填「运维分段」时才按这条算；填了分段就按分段走。')
            b_omg = m2.number_input('运维年增长(%)', value=_bv('om_growth', 0.0) * 100, min_value=0.0,
                                    max_value=20.0, step=0.5, format='%.2f', key=f'sr_b_omg{_bk}')
            b_proj = m3.number_input('项目年限(年)', value=int(_bv('project_years', 20)), min_value=1,
                                     max_value=40, step=1, key=f'sr_b_proj{_bk}',
                                     help='LP 侧口径；现金流按经评模块里的「评价年限」。')
            d1, d2, d3 = st.columns(3)
            b_lw = d1.number_input('风电运行期(年)', value=int(_bv('life_wind', 15)), min_value=1,
                                   max_value=40, step=1, key=f'sr_b_lw{_bk}')
            b_lp = d2.number_input('光伏运行期(年)', value=int(_bv('life_pv', 15)), min_value=1,
                                   max_value=40, step=1, key=f'sr_b_lp{_bk}')
            b_lb = d3.number_input('储能运行期(年)', value=int(_bv('life_batt', 12)), min_value=1,
                                   max_value=40, step=1, key=f'sr_b_lb{_bk}')
            st.caption('运行期只用于 LP 里把造价年化（资本回收系数），不是现金流年限。'
                       '储能没有逐年容量衰减这一项，电池衰减通过经评模块的「换电模式」体现。')
            export_mode = st.radio('上网率约束方式', ['上限', '固定比例'], horizontal=True,
                                   key=f'sr_export_mode{_bk}',
                                   help='上网率为全年上网电量除以风光理论发电量（含弃电）。固定比例要求实际值等于设定值。')
            p1, p2, p3 = st.columns(3)
            b_abs = p1.number_input('自发自用下限(%发电)', value=_bv('absorption_ratio', 0.60) * 100,
                                    min_value=0.0, max_value=100.0, step=5.0, format='%.1f', key=f'sr_b_abs{_bk}')
            b_grn = p2.number_input('绿电渗透下限(%负荷)', value=_bv('TARGET_GREEN_RATIO', 0.35) * 100,
                                    min_value=0.0, max_value=100.0, step=5.0, format='%.1f', key=f'sr_b_grn{_bk}')
            b_exp = p3.number_input('上网率（%理论发电量）', value=_bv('EXPORT_LIMIT_RATIO', 0.20) * 100,
                                    min_value=0.0, max_value=100.0, step=0.1, format='%.2f', key=f'sr_b_exp{_bk}')
            sr_payload_extra.setdefault('finance', {}).update({
                'fix_export_ratio': export_mode == '固定比例',
                'income_tax': b_tax / 100.0, 'discount_rate': b_disc / 100.0,
                'residual_rate': b_res / 100.0, 'loan_years': int(b_loany),
                'om_rate': b_omr / 100.0, 'om_growth': b_omg / 100.0, 'project_years': int(b_proj),
                'life_wind': int(b_lw), 'life_pv': int(b_lp), 'life_batt': int(b_lb),
            })
            sr_payload_extra['absorption_ratio'] = b_abs / 100.0
            sr_payload_extra['target_green_ratio'] = b_grn / 100.0
            sr_payload_extra['export_limit_ratio'] = b_exp / 100.0

        if sr_ps:
            sr_payload_extra.setdefault('finance', {})['price_sizing'] = sr_ps

        if st.button('开始定容反价', type='primary', key='sr_go'):
            if sr_file == '(请选)':
                st.error('请先选 / 上传标准输入')
            else:
                _targets = [['irr_equity', sr_e1], ['irr_equity', sr_e2], ['irr_equity', sr_e3]]
                if locals().get('sr_price_on') and locals().get('sr_pp', 0) and sr_pp > 0:
                    _targets.append(['price', float(sr_pp)])
                if locals().get('sr_blend_on') and locals().get('sr_bp', 0) and sr_bp > 0:
                    _targets.append(['price_blend', float(sr_bp)])
                _gd_submit('/green-direct/standard-size-reverse',
                           {'standard_input_file': f'{GD_SUBDIR}/{sr_file}', 'project_name': sr_file,
                            'targets': _targets, **sr_payload_extra}, 'gd_sr')

    # ───────────────────────── 任务结果 (自包含轮询) ─────────────────────────
    if 'gd_job_id' in st.session_state:
        gjid = st.session_state['gd_job_id']; gmode = st.session_state.get('gd_mode', '')
        st.markdown('---')
        try:
            grec = api_get(f'/jobs/{gjid}').json()
        except Exception as ex:
            grec = {'status': 'unknown', 'error': str(ex)}
        gstatus = grec.get('status', '?')
        cA, cB = st.columns([5, 1])
        cA.markdown(f'#### 绿电直连任务 `{gjid}` · {gstatus}')
        if cB.button('清除', key='gd_clear'):
            st.session_state.pop('gd_job_id', None); st.rerun()
        if gstatus in ('queued', 'running'):
            st.info('计算中… 正向~15s / 反向~110s / 联合~150-260s / 业主自投~60-150s / 定容反价~3-4min。点下面刷新。')
            prog = grec.get('progress') or {}
            for line in (api_get(f'/jobs/{gjid}/log').json().get('log', '') or '').splitlines()[-8:]:
                if any(k in line for k in ('绿电直供价', '最优配比', '情景', '储能', '直供电价',
                                           '内生', '回退', '回收期', 'LCOE', '等效')):
                    st.caption(line.strip()[:160])
            if st.button('刷新', key='gd_refresh'):
                st.rerun()
        elif gstatus == 'error':
            st.error(grec.get('error', '未知错误')[:500])
        elif gstatus == 'done':
            rj = grec.get('result_json')
            try:
                res = api_get(f'/jobs/{gjid}/files/{rj}').json() if rj else {}
            except Exception:
                res = {}
            if gmode == 'gd_sizing':
                m1, m2, m3, m4 = st.columns(4)
                m1.metric('光伏', f"{res.get('光伏容量(kW)',0)/1e3:.0f} MW")
                m2.metric('储能', f"{res.get('储能容量(kWh)',0)/1e3:.0f} MWh")
                m3.metric('NPV', f"{res.get('NPV(万元)',0):.0f} 万")
                m4.metric('IRR', f"{res.get('IRR(%)',0):.2f} %")
                rb = res.get('revenue_breakdown') or {}
                if rb:
                    st.markdown('**收益 / 用户省费 (元/年)**')
                    st.json({k: rb[k] for k in ['绿电直供收入', '余电上网收入', '系统运行费节省', '线损费节省']
                             if k in rb})
            elif gmode in ('gd_price', 'gd_joint'):
                rows = []
                for tag, r in (res.get('results') or {}).items():
                    if 'error' in r:
                        rows.append({'目标': tag, '结果': r['error']}); continue
                    row = {'目标': tag, '绿电直供价': round(r['price'], 4),
                           'IRR%': round(r['irr'], 2), '回收期(年)': round(r['pb'], 2) if r.get('pb') else None}
                    if 'caps' in r:
                        c = r['caps']
                        row['光MW'] = round(c['pv_kw']/1e3, 0); row['储MWh'] = round(c['batt_kwh']/1e3, 0)
                    rows.append(row)
                if rows:
                    st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
            elif gmode == 'gd_self':
                ev = res.get('等效电价') or {}; fin = res.get('经评后税') or {}
                rb = res.get('revenue_breakdown') or {}
                m1, m2, m3, m4 = st.columns(4)
                m1.metric('储能', f"{res.get('储能容量(kWh)',0)/1e3:.1f} MWh")
                m2.metric('等效电价降幅', f"{ev.get('降幅(%)','-')} %")
                m3.metric('度电平准化电价', f"{ev.get('度电平准化电价(元/kWh)','-')}")
                m4.metric('全投资IRR', f"{fin.get('全投资IRR%','-')} %")
                st.markdown(f"**等效电价**: 基线 {ev.get('基线等效电价(元/kWh)')} → 自投后 "
                            f"{ev.get('自投后等效电价(元/kWh)')} (降 {ev.get('降幅(元/kWh)')})  | "
                            f"LCOE {ev.get('度电平准化电价(元/kWh)')} [{ev.get('平准化口径','')}]")
                st.markdown(f"**经济性(静态/动态PB)**: 全投资 IRR {fin.get('全投资IRR%')}% NPV "
                            f"{fin.get('全投资NPV万')}万 PB {fin.get('全投资静态PB年')}/{fin.get('全投资PB年')}年 | "
                            f"资本金 IRR {fin.get('资本金IRR%')}% PB {fin.get('资本金静态PB年')}/{fin.get('资本金PB年')}年")
                st.caption(f"年降本 {rb.get('年降本额(万元/年)')}万 (自用避免 {rb.get('自用避免电费(万元/年)')}+"
                           f"余电上网 {rb.get('余电上网收入(万元/年)')}) | 储能下网充电量 {rb.get('储能下网充电量(GWh)')}GWh(应0)")
                # ── 能量流分解 + 自发供负荷拆解 ──
                if rb.get('流_风光→负荷(GWh)') is not None:
                    with st.expander('能量流分解 + 自发供负荷拆解 (审计: 电网→储能=0)'):
                        fc1, fc2 = st.columns(2)
                        with fc1:
                            st.markdown('**能量流 (GWh)**')
                            st.json({
                                '风光→负荷': rb.get('流_风光→负荷(GWh)'), '风光→储能': rb.get('流_风光→储能(GWh)'),
                                '风光→上网': rb.get('流_风光→上网(GWh)'), '储能→负荷': rb.get('流_储能→负荷(GWh)'),
                                '储能→上网': rb.get('流_储能→上网(GWh)'), '电网→负荷': rb.get('流_电网→负荷(GWh)'),
                                '电网→储能(应0)': rb.get('流_电网→储能(GWh)'),
                            })
                        with fc2:
                            st.markdown('**自发自用拆解**')
                            st.json({
                                '真实供负荷(GWh)': rb.get('真实自发供负荷(GWh)'),
                                '真实供负荷占负荷%': rb.get('真实自发供负荷占负荷%'),
                                '├风光直供(GWh)': rb.get('自发供负荷_风光直供(GWh)'),
                                '└经储能(GWh)': rb.get('自发供负荷_经储能(GWh)'),
                                '消纳口径自发自用占发电%': rb.get('消纳口径自发自用占发电%'),
                                '储能往返损耗(GWh)': rb.get('储能往返损耗(GWh)'),
                            })
                        st.caption('真供负荷=负荷−下网=风光直供+经储能(顶绿电渗透下限,默认≥35%负荷); '
                                   '消纳口径(≥60%发电)=用−上网, 多算了储能往返损耗那块。')
                cf = res.get('现金流拆分')
                if isinstance(cf, list) and cf:
                    with st.expander('逐年现金流拆分'):
                        st.dataframe(pd.DataFrame(cf), use_container_width=True, hide_index=True)
            elif gmode == 'gd_sr':
                bc = res.get('边界条件') or {}
                sr_mode = res.get('模式', '区间')
                endpoints = res.get('端点') or {}
                rng = res.get('定容区间') or {}
                _infeas = (res.get('状态') == '不可行')
                if _infeas:
                    # 约束物理上不可满足 —— 不是报错, 是一份"哪条约束不满足"的诊断
                    st.error('**本次未求解：政策约束在物理上无法同时满足**　'
                             f"不满足的是 **{('、'.join(res.get('不满足约束') or []))}**")
                    _rows = res.get('约束诊断') or []
                    if _rows:
                        st.markdown('**逐条约束体检**')
                        st.dataframe(pd.DataFrame(_rows), use_container_width=True, hide_index=True)
                    _kd = res.get('关键数据') or {}
                    if _kd:
                        st.markdown('**关键数据**')
                        st.dataframe(pd.DataFrame([{'项': k, '值': v} for k, v in _kd.items()]),
                                     use_container_width=True, hide_index=True)
                    if res.get('说明'):
                        st.caption(res['说明'])
                if bc:
                    with st.expander('本次用的边界条件（税率 / 折现 / 造价 / 运行期 / 650 约束…）', expanded=False):
                        st.dataframe(pd.DataFrame([
                            {'项': _k, '取值': ('　'.join(f'{_kk}={_vv}' for _kk, _vv in _v.items())
                                               if isinstance(_v, dict) else _v)}
                            for _k, _v in bc.items()]), use_container_width=True, hide_index=True)
                # ① 定容区间概览
                if _infeas:
                    pass
                elif sr_mode == '区间' and rng:
                    st.markdown(f"**① 定容区间**: `{rng.get('下端MWh')} ~ {rng.get('上端MWh')} MWh` "
                                f"(推荐中点 {rng.get('推荐中点MWh')} MWh)")
                    rc1, rc2 = st.columns(2)
                    rc1.metric(f"下端 (紧阈值 {rng.get('紧阈值(x1e-5)')}×10⁻⁵)", f"{rng.get('紧阈值→MWh')} MWh")
                    rc2.metric(f"上端 (松阈值 {rng.get('松阈值(x1e-5)')}×10⁻⁵)", f"{rng.get('松阈值→MWh')} MWh")
                elif sr_mode == '按价定容' and rng:
                    _mk = str(rng.get('评价指标', ''))
                    _ml, _mu = _mk.replace('万', '').replace('%', ''), ('%' if '%' in _mk else ' 万元')
                    st.markdown(f"**① 按价定容**: 到户价 `{rng.get('指定到户价(元/kWh)')}` 元/kWh 下 "
                                f"{_ml} 最高 → 储能 `{rng.get('按价定容MWh')} MWh`"
                                f"（{_ml} = {rng.get('最优值')}{_mu}，扫描 {rng.get('扫描范围MWh')} MWh）")
                    if rng.get('提示'):
                        st.warning(rng['提示'])
                    _psr = res.get('按价定容扫描') or []
                    if _psr:
                        _psdf = pd.DataFrame(_psr)
                        with st.expander('按价定容扫描（每个储能容量在该到户价下的经济性）', expanded=True):
                            st.line_chart(_psdf.set_index('储能(MWh)')[[rng.get('评价指标')]])
                            st.dataframe(_psdf, use_container_width=True, hide_index=True)
                else:
                    st.markdown('**① 指定容量模式**（跳过自动定容）')
                st.caption(f"定容判据: {bc.get('定容判据','-')} | 节点价均 {bc.get('节点价均元每kWh','-')} 元/kWh")
                # ② 每个端点: 容量 + 三档反求
                for nm, ep in endpoints.items():
                    cp = ep.get('容量') or {}; dc = ep.get('定容侧指标') or {}
                    _eq = dc.get('等效电价') or {}
                    st.markdown(f"---\n**【{nm}】** 风 {cp.get('wind',0)/1e3:.0f} / 光 {cp.get('pv',0)/1e3:.0f} MW / "
                                f"储 {cp.get('batt',0)/1e3:.2f} MWh | 总投资 {ep.get('总投资(万元)','-'):,.0f} 万")
                    st.caption(f"等效电价 基线 {_eq.get('基线')}→自投后 {_eq.get('自投后')} (降{_eq.get('降幅%')}%) "
                               f"LCOE {_eq.get('LCOE')} | 真供负荷 {dc.get('真实自发供负荷(GWh)')}GWh "
                               f"(占{dc.get('真实自发供负荷占负荷%')}%) 消纳{dc.get('消纳率%')}% 弃光{dc.get('弃光率%')}%")
                    rows = []
                    for tag, m in (ep.get('三档反求') or {}).items():
                        if 'error' in m:
                            rows.append({'目标': m.get('label', tag), '结果': m['error']}); continue
                        rows.append({'目标': m.get('label') + ('（定容价）' if m.get('是否定容价') else ''),
                                     '直供电价(元/kWh)': m.get('直供电价(元/kWh)'),
                                     '资本金IRR%': m.get('资本金IRR%'), '全投资IRR%': m.get('全投资IRR%'),
                                     '资本金静/动PB(年)': f"{m.get('资本金静态回收期年')}/{m.get('资本金动态回收期年')}",
                                     '全投资静/动PB(年)': f"{m.get('全投资静态回收期年')}/{m.get('全投资动态回收期年')}",
                                     '资本金NPV(万)': m.get('资本金NPV万'), '全投NPV(万)': m.get('全投资NPV万'),
                                     '首年毛收益(万)': m.get('首年毛收益(万元)')})
                    if rows:
                        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
                    # 到户综合电价组成对比
                    pr = ep.get('到户电价组成')
                    if isinstance(pr, list) and pr:
                        st.markdown('**到户综合电价组成对比（元/kWh）**')
                        st.dataframe(pd.DataFrame(pr), use_container_width=True, hide_index=True)
                    # 用户综合到户电价(绿电直供+网购电加权) — 多数项目按此口径考核上限
                    bl = ep.get('用户综合到户电价')
                    if isinstance(bl, list) and bl:
                        st.markdown('**用户综合到户电价（含网购电）**')
                        st.caption('绿电直供仅覆盖部分用电量，用户实际承担的是绿电+网购按电量加权后的综合到户电价。')
                        st.dataframe(pd.DataFrame(bl), use_container_width=True, hide_index=True)
                    # 逐年 绿电直供量 + 各档收益 表
                    yr = ep.get('逐年直供量与收益')
                    if isinstance(yr, list) and yr:
                        _ny = len(yr)
                        st.markdown(f"**逐年绿电直供量与收益（{_ny}年）**")
                        st.dataframe(pd.DataFrame(yr), use_container_width=True, hide_index=True)
                    if dc.get('能量流(GWh)'):
                        with st.expander(f'能量流分解 · {nm} (审计: 电网→储能=0)'):
                            st.json(dc.get('能量流(GWh)'))
                    for tag, m in (ep.get('三档反求') or {}).items():
                        cf = m.get('现金流拆分') if isinstance(m, dict) else None
                        if isinstance(cf, list) and cf:
                            with st.expander(f"现金流 · {nm} · {m.get('label', tag)}"):
                                st.dataframe(pd.DataFrame(cf), use_container_width=True, hide_index=True)
                # 日内24h平均出力 堆积柱状图
                prof = res.get('日内24h曲线')
                if isinstance(prof, list) and prof:
                    st.markdown('**日内24小时平均出力（堆积，MW）**')
                    _pdf = pd.DataFrame(prof)
                    if '时刻' in _pdf.columns:
                        _pdf = _pdf.set_index('时刻')
                    _stack = [c for c in ['风电出力(MW)', '光伏出力(MW)', '储能放电(MW)', '负荷下网(MW)', '储能充电(MW)'] if c in _pdf.columns]
                    st.bar_chart(_pdf[_stack], stack=True)
                    st.caption('储能充电为负(零轴下方)，放电为正；风光/储放/下网为供负荷侧。')
            # 产物下载 (定容反价整合成单个 xlsx + 测算报告; 跳过内部 json/config)
            _dl_files = [fn for fn in (grec.get('files') or [])
                         if not (os.path.basename(fn) in ('config.json',)
                                 or os.path.basename(fn).endswith('_result.json'))]
            if gmode == 'gd_sr':
                _dl_files = [fn for fn in _dl_files if fn.endswith(('.xlsx', '.docx', '.md'))] or _dl_files
            for fn in _dl_files:
                rf = api_get(f'/jobs/{gjid}/files/{fn}')
                if rf.status_code == 200:
                    st.download_button(f'下载 {os.path.basename(fn)}', data=rf.content,
                                       file_name=os.path.basename(fn), key=f'gddl_{fn}')

    st.stop()

# ════════════════════════════════════════════════════════════
# 标准数据管理
# ════════════════════════════════════════════════════════════
st.subheader('标准数据')
st.caption('经评模板内置在服务端，无需上传。这里只管标准数据 xlsx。')

# ── 样例数据 + SDK 离线包下载 ──
_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
_SAMPLE_PATH = os.path.join(_DATA_DIR, '_samples', '样例数据_风光储一体_100MW风电场.xlsx')
_SDK_ZIP_PATH = os.path.join(_DATA_DIR, '光储一体优化SDK.zip')

# SDK 离线包下载开关 (临时关闭 — 改 True 即恢复)
SHOW_SDK_DOWNLOAD = False

_dl_cols = st.columns(2) if SHOW_SDK_DOWNLOAD else [st.container()]
with _dl_cols[0]:
    try:
        with open(_SAMPLE_PATH, 'rb') as _f:
            _sample_bytes = _f.read()
        st.download_button(
            label='下载样例数据（已验证可跑通 · 100MW 风电场）',
            data=_sample_bytes,
            file_name='样例数据_风光储一体_100MW风电场.xlsx',
            mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            help='这份不只是格式参考 —— 已实测跑通网格扫描（cap=20/40/60/80 MWh，2h，HiGHS），'
                 '产出 边界条件/图表/定容扫描/现金流/调度log 五个 sheet。'
                 '首次进入本栏目时已自动放进你的数据空间，可直接在右侧下拉框选中开跑。'
                 '文件里第二页「填写说明」逐列讲了怎么填，含场站厂用电两列与充放互斥口径。',
            use_container_width=True,
        )
    except FileNotFoundError:
        st.caption('样例文件缺失 (data/_samples/样例数据_风光储一体_100MW风电场.xlsx)')

if SHOW_SDK_DOWNLOAD:
    with _dl_cols[1]:
        try:
            with open(_SDK_ZIP_PATH, 'rb') as _f:
                _sdk_bytes = _f.read()
            _sdk_kb = os.path.getsize(_SDK_ZIP_PATH) / 1024
            st.download_button(
                label=f'下载 SDK 离线包（{_sdk_kb:.0f} KB · 含 6 个 notebook）',
                data=_sdk_bytes,
                file_name='光储一体优化SDK.zip',
                mime='application/zip',
                help='解压即用的 Python SDK：核心模型 py + 日内 MPC v2 + 绿电直连 + 样例数据 + 6 个 Jupyter '
                     'notebook（网格扫描 / 单点优化 / 独立储能 / 经评测算 / 绿电直连 / 日内MPC v2）+ README。'
                     '所有 notebook 本地已验证可跑通。',
                use_container_width=True,
            )
        except FileNotFoundError:
            st.caption('SDK 包缺失 (data/光储一体优化SDK.zip)')

# ── 风光储标准数据: 按登录身份做用户隔离(风控) ──
#   与绿电直连同一套规则(_data_space): 管理员/本地直连/隔离关闭 看 data/ 根目录全部;
#   其余登录用户各自隔离到 data/用户空间/<key>/, 只看/只传/只删自己的。
#   关隔离: 环境变量 ST_USER_ISOLATION=0
_st_dir, _ST_PFX, _st_label, _st_warn = _data_space(str(ROOT / 'data'), 'ST_USER_ISOLATION', '_st_anon',
                                                    seed_kind='storage')


def _DS(name: str) -> str:
    """显示用的文件名 → 提交给 API 的 data/ 相对路径(带用户空间前缀)."""
    if not name:
        return name
    return f'{_ST_PFX}/{name}' if _ST_PFX else name


def _st_list():
    """本空间内的数据集(不再走 /datasets 端点 —— 那个只认根目录)."""
    out = []
    try:
        names = sorted(f for f in os.listdir(_st_dir) if f.endswith(('.xlsx', '.csv')))
    except Exception:
        names = []
    for n in names:
        if n.startswith('经评模板'):        # 只藏内置模板本体, 不用"含模板二字"这种宽泛规则
            continue
        try:
            stt = os.stat(os.path.join(_st_dir, n))
        except OSError:
            continue
        out.append({'name': n, 'size_kb': int(stt.st_size / 1024),
                    'mtime': datetime.datetime.fromtimestamp(stt.st_mtime).isoformat(timespec='seconds')})
    return out


st.caption(f'数据空间：{_st_label}　（仅显示与提交本空间内的数据集）')
st.caption('场站厂用电：标准数据里填了「负荷(kW)」+「购电价(元/kWh)」这两列, 就自动把厂用电一起算 '
           '（弃电/风光/储能供厂用 + 不够再买网电），结果在扫描表与底稿里单列，不混进套利收益。'
           '两列留空或全 0 = 不算，结果与以前完全一致。'
           '**计入收益的只有"储能增量"**（自用净降本 − 没有电池本来也能省的那部分）。'
           '填了厂用电会自动禁止同一时刻又充又放（转 MILP，单点约 8 秒）。'
           '详细口径见样例文件第二页「填写说明」或 data/数据说明.txt。')
if _st_warn:
    st.warning('经网关访问但未取到登录邮箱，已落入**临时隔离空间**。请确认 Cloudflare Access 已开启并注入 '
               '`Cf-Access-Authenticated-User-Email` 身份头。')

col_up, col_sel = st.columns([1, 2])
_st_dup_hit = None                       # 同名上传: 左栏太窄, 详细提示放到两栏下方整行显示

with col_up:
    st.markdown('**上传新数据**')
    uploaded = st.file_uploader('xlsx/csv 文件', type=['xlsx', 'csv'],
                                 accept_multiple_files=False,
                                 label_visibility='collapsed')
    if uploaded is not None:
        st.caption(f'{uploaded.name} · {uploaded.size/1024:.0f} KB')
        _safe = os.path.basename(str(uploaded.name)).replace('\\', '_').replace('/', '_').lstrip('.')
        _st_dst = os.path.join(_st_dir, _safe) if _safe else ''
        if _safe and st.session_state.get('_st_up_done') == (_safe, uploaded.size) and os.path.exists(_st_dst):
            st.success(f'{_safe} 已上传到本空间')
        elif _safe and os.path.exists(_st_dst):
            st.error('同名文件已存在，本次没有上传（说明见下方）')   # 同名不覆盖
            _st_dup_hit = (_safe, _st_dst)
        elif st.button('上传到服务器', use_container_width=True, type='primary'):
            if not _safe.endswith(('.xlsx', '.csv')):
                st.error('仅接受 .xlsx 或 .csv')
            else:
                try:
                    with open(_st_dst, 'wb') as _fo:
                        _fo.write(uploaded.getbuffer())
                    st.session_state['_st_up_done'] = (_safe, uploaded.size)
                    st.rerun()
                except Exception as _e:
                    st.error(f'上传失败: {_e}')

def _render_input_check_details(ic):
    """输入校核 (src/input_check.py) 的说明项与统计, 折叠显示; error/warning 已由调用方单独显示"""
    if not ic:
        return
    infos = [d for d in ic.get('findings') or [] if d.get('level') == 'info']
    stt = ic.get('stats') or {}
    with st.expander(f"输入校核明细（{ic.get('n_error', 0)} 个错误 · {ic.get('n_warning', 0)} 个注意项 · {len(infos)} 条说明）",
                     expanded=False):
        for d in ic.get('findings') or []:
            _ico = {'error': '✗', 'warning': '!', 'info': '·'}.get(d.get('level'), '·')
            st.markdown(f"{_ico} **{d.get('title')}**：{d.get('detail')}"
                        + (f"  \n　→ {d.get('hint')}" if d.get('hint') else ''))
        if stt:
            _k = {'days': '天数', 'slots_per_day': '每天槽数', 'max_output_kw': '最大出力(kW)',
                  'curt_mwh': '弃电(MWh)', 'curt_rate': '弃电率', 'curt_slot_share_when_gen': '发电时段有弃电占比',
                  'burr_energy_share': '小毛刺弃电占比', 'block_slots': '禁放(−1)时段数',
                  'ess_negative_non_flag': '储能售电价非−1负值时段数', 'station_type': '场站类型(推断)'}
            st.caption(' ｜ '.join(f'{v}: {stt[k]:.1%}' if isinstance(stt.get(k), float) and k in
                                   ('curt_rate', 'curt_slot_share_when_gen', 'burr_energy_share')
                                   else f'{v}: {stt[k]}' for k, v in _k.items() if stt.get(k) is not None))


def _render_dataset_check(name):
    """数据集下方「检查数据」: 调 /datasets/precheck, 提交前查常见填写错误 (弃电口径、禁放、单位、容量 ...)"""
    _key = f'_dsck::{name}'
    c1, c2, c3 = st.columns([1.2, 1, 1])
    _cap = c2.number_input('场站额定容量(MW, 选填)', value=0.0, min_value=0.0, step=10.0,
                           key=f'_dsck_cap::{name}', help='填了才查容量参数、利用小时、实发+弃电是否超装机；0 = 按数据推断')
    _typ = c3.selectbox('场站类型', ['自动判断', '风电', '光伏'], key=f'_dsck_typ::{name}')
    if c1.button('检查数据（常见填写错误）', key=f'_dsck_btn::{name}', use_container_width=True,
                 help='几秒出结果，不跑 LP：弃电口径、禁放标记、储能售电价混入负电价、出力/电价单位、时间轴、坏月份等'):
        with st.spinner('读取并校核数据中...'):
            _r = api_post('/datasets/precheck', json_={
                'data_file': _DS(name), 'station_cap_mw': (_cap or None),
                'station_type': (None if _typ == '自动判断' else _typ)})
        st.session_state[_key] = (_r.json() if _r.status_code == 200
                                  else {'_http': _r.status_code, '_msg': _r.text[:300]})
    _res = st.session_state.get(_key)
    if not _res:
        return
    if _res.get('_http'):
        st.error(f"数据检查失败 ({_res['_http']}): {_res['_msg']}")
        return
    for d in _res.get('findings') or []:
        _t = f"**{d['title']}**：{d['detail']}" + (f"  \n→ {d['hint']}" if d.get('hint') else '')
        if d['level'] == 'error':
            st.error(_t)
        elif d['level'] == 'warning':
            st.warning(_t)
    if not (_res.get('n_error') or _res.get('n_warning')):
        st.success('数据检查未发现常见问题。')
    _render_input_check_details(_res)


with col_sel:
    st.markdown('**选择数据集**')
    datasets = _st_list()

    if not datasets:
        st.warning('本空间还没有数据集，请先在左侧上传一个 xlsx 或 csv')
        st.stop()

    options = [d['name'] for d in datasets]
    _pick = st.session_state.get('_dyw_pick')       # 刚从电价鸭窝带过来的那份默认选中
    sel_dataset = st.selectbox('当前数据集', options,
                               index=options.index(_pick) if _pick in options else len(options) - 1)
    info = next(d for d in datasets if d['name'] == sel_dataset)
    cA, cB, cC = st.columns([1, 1, 1])
    cA.metric('大小', f'{info["size_kb"]} KB')
    cB.metric('上传时间', info['mtime'].split('T')[0])
    if cC.button('移除', use_container_width=True,
                 help='从本空间列表里移除, 移除后不再显示。需要找回请联系管理员。'):
        # 只允许移本空间内的文件(realpath 兜底, 防目录逃逸)
        _tgt = os.path.realpath(os.path.join(_st_dir, os.path.basename(sel_dataset)))
        if _tgt.startswith(os.path.realpath(_st_dir) + os.sep) and os.path.isfile(_tgt):
            try:
                _archive_file(_tgt, reason='网页移除 · 标准数据')
            except Exception as _e:
                st.error(f'移除失败, 文件没动: {_e}')
                st.stop()
        st.rerun()

_render_dataset_check(sel_dataset)

_sel_src = _dyw_caption(_dyw_source(os.path.join(_st_dir, sel_dataset)))
if _sel_src:
    st.caption(_sel_src)
st.caption(f'没有电价数据？到 [电价鸭窝]({DYW_URL}) 选好节点和时间段，点「用这段电价去光储测算」会直接带着数据回到这里。')
if _st_dup_hit:
    _dup_upload_notice(*_st_dup_hit)

st.divider()

# ════════════════════════════════════════════════════════════
# 情景说明
# ════════════════════════════════════════════════════════════
with st.expander('情景 A vs 情景 B 的区别', expanded=False):
    st.markdown('''
| 维度 | **情景 A · 无约束（理论上限）** | **情景 B · 1 充 1 放 + 价差门槛（实际可达）** |
|---|---|---|
| LP 模式 | **全年 8760h 一个 LP，SOC 全年连续** | 全年 LP，但加日 SOC 锚点约束 |
| 价差门槛 | 0（任何价差都套利）| ≥ 设定门槛才转移充电 |
| 日 SOC 锚点 | — | **每日午夜 SOC = 同一锚点 S\\*** (LP 自由选 S\\*) |
| 一天充放次数 | 不限（高峰多次） | **每天 ≤ 1 等效循环** |
| 弃电时段放电 | 禁止 | 禁止 |
| 物理含义 | **理论最优**，假设储能在 8760h 内自由调度 | **物理可执行**：每天回归同一 SOC 状态 |
''')

# ════════════════════════════════════════════════════════════
# 一次性合规/行政成本 · 可选功能 (网格扫描定容 / 单点优化 共用)
#   行业通用: 储能功率 > 场站额定 × 5% 时一次性计列固定行政成本。
#   判据看【功率比】且【严格大于】—— P 恰好等于触发点不计。
# ════════════════════════════════════════════════════════════
def render_compliance_fee(pfx: str) -> dict:
    """返回可直接并进 sizing payload 的 dict (不启用时为空 dict)。"""
    on = st.checkbox('计列一次性合规/行政成本（储能功率超过场站额定的一定比例时）',
                     value=False, key=f'{pfx}_cf_on',
                     help='行业通用做法：储能功率 > 场站额定容量 × 比例（通常 5%）时，'
                          '一次性计列一笔固定行政成本，计入总造价并反映到 NPV/IRR/回收期。'
                          '判据看【功率比】，且是【严格大于】——功率恰好等于触发点不计列。')
    if not on:
        return {}
    c1, c2, c3 = st.columns(3)
    _stn = c1.number_input('场站额定容量(MW)', value=100.0, min_value=0.1, step=10.0,
                           key=f'{pfx}_cf_stn', help='触发判据的基数（风电/光伏场站核准容量）。')
    _ratio = c2.number_input('触发比例(%)', value=5.0, min_value=0.1, max_value=100.0,
                             step=0.5, key=f'{pfx}_cf_ratio')
    _fee = c3.number_input('合规成本(万元, 一次性)', value=100.0, min_value=0.0, step=10.0,
                           key=f'{pfx}_cf_fee')
    _trig = _stn * _ratio / 100.0
    st.caption(f'触发点：储能功率 **> {_trig:.3f} MW** 时计列 {_fee:.0f} 万元'
               f'（{_stn:.0f} MW × {_ratio:.1f}%）。'
               f'判据为严格大于——功率恰好 {_trig:.3f} MW 不计列，'
               f'改比例后请回看最优点是否正好卡在边界上。')
    return {'compliance_fee_wan': float(_fee),
            'compliance_trigger_ratio': float(_ratio) / 100.0,
            'station_cap_mw': float(_stn)}


# ════════════════════════════════════════════════════════════
# 考核模拟 · 可选功能渲染器 (网格扫描定容 / 单点优化 共用)
#   勾选后把山东两个细则的偏差考核减免计入收益口径, 走 /kaohe/sizing 而非常规 /jobs。
#   数据只需在已选标准数据之外补传一份【增量数据】(发电计划曲线 + 裸节点价)。
# ════════════════════════════════════════════════════════════
def render_kaohe_option(pfx: str, main_dataset: str = '', dur: float = 2.0):
    """返回 (enabled, params dict, incr_file or None)。pfx 用于隔离 widget key。
    main_dataset: 当前选中的主数据集文件名, 供提交前预检用。"""
    _main_ds_for_kaohe = main_dataset
    # 增量数据区同样按登录身份隔离(和主数据集一套规则), 各自只看/只传自己的
    _kh_dir, _kh_pfx, _kh_label, _kh_warn = _data_space(
        str(ROOT / 'data' / 'kaohe_incr'), 'ST_USER_ISOLATION', '_st_anon')
    on = st.checkbox('启用考核模拟（把偏差考核减免计入收益口径）', value=False, key=f'{pfx}_kh_on',
                     help='山东《电力并网运行管理实施细则》：配储与场站合并计量，储能偏离自身申报即可'
                          '反向抵消场站偏差，形成考核减免。勾选后按 '
                          'F =（电能量套利×捕获率 ＋ 偏差考核减免×减免捕获率）× 分成比例 定容。'
                          '要求 15min 或 5min 逐槽数据，并补传一份增量数据。')
    if not on:
        return False, {}, None

    st.caption('收益口径：**F 首年 =（电能量套利 × 捕获率 ＋ 偏差考核减免 × 减免捕获率）× 分成比例**。')
    with st.expander('怎么用 / 增量数据要求', expanded=False):
        st.markdown('''
**原理**：细则第九十八条规定配储与场站**合并计量**，于是
`上网偏差 = 场站偏差 +（储能实际 − 储能申报）`。储能只要偏离自己的申报，
就能反向抵消场站偏差——这就是"考核减免"的来源。
调度口径可选：**joint（默认，套利优先）** 日前跑纯套利 LP 出储能申报曲线并锁死，日内在申报已定的前提下最大化 `套利 − 考核`；
**zero（减免优先）** 储能不做日前申报，日内按全天偏差分布同时优化套利与考核，减免乘「减免捕获率」计入。

考核按 2026 年实际结算口径：节点价 ≤ 0 时多发、少发 γ 都取 3；计划曲线考核按 5 分钟毛值 × **结算系数（默认 0.30）** 结算；
充弃电不改变并网点出力，不计入偏差。

**你要补的只有两列**（其余沿用已选的标准数据，不必重传）：

| 列名 | 含义 |
|---|---|
| `发电计划曲线(kW)` | 考核基准曲线；留空则自动用 t−2 超短期预测代理 |
| `节点电价(元/kWh)` | **裸节点价**，只用于 γ 判据 |
| `免考标记`（可选） | 调度系统标记免考的时段填 1，其余填 0 或留空 |

增量表另需 `日期` + `时` 两列做对齐（`时` 是槽序号：15min 数据 **0~95**、5min 数据 **0~287**，不是小时）。

**⚠️ 增量数据的时间区间必须覆盖主数据**——合并是以主数据为准逐槽左连接：
主数据有、增量没有的槽会**退回 t−2 代理曲线**（与你上传的计划曲线口径不同）；
增量有、主数据没有的槽则直接忽略。所以**多了无害、少了有害**。
例：主数据整年 365 天、增量只填 151 天 → 约 59% 的槽退回代理，运行后会弹告警，
届时请补齐增量数据，或把主数据裁到同一区间。

**⚠️ 价格口径别搞混**：标准数据里的 `售电价/购电价/储能售电价` 是**结算电价**
（= 节点价 + 机制比例 ×（机制电价 − 结算参考价））；这里补的 `节点电价` 是**裸价**，两者不同。
示例：同一槽结算价 0.4869 vs 裸节点价 0.4564，差的 0.0305 就是机制加成。
填反了会让收益虚高约一倍，或把基线考核抬高约 35%。

**数据粒度须为 15min（整年 35040 行）或 5min（整年 105120 行）**。小时粒度跑不了考核——逐槽越界会被小时聚合掩盖。
''')

    u1, u2 = st.columns([1, 1])
    with u1:
        st.markdown('**增量数据**（只含上面两列 + 日期/时）')
        _up = st.file_uploader('增量数据 xlsx', type=['xlsx'], key=f'{pfx}_kh_up',
                               label_visibility='collapsed')
        if _up is not None:
            st.caption(f'{_up.name} · {_up.size/1024:.0f} KB')
            _sf = os.path.basename(str(_up.name)).replace('\\', '_').replace('/', '_').lstrip('.')
            _kh_dst = os.path.join(_kh_dir, _sf) if _sf else ''
            if _sf and st.session_state.get(f'{pfx}_kh_up_done') == (_sf, _up.size) and os.path.exists(_kh_dst):
                st.success(f'{_sf} 已上传到本空间的增量数据区')
            elif _sf and os.path.exists(_kh_dst):
                _dup_upload_notice(_sf, _kh_dst)                 # 同名不覆盖
            elif st.button('上传到服务器', key=f'{pfx}_kh_upbtn', use_container_width=True):
                if not _sf.endswith('.xlsx'):
                    st.error('仅接受 .xlsx')
                else:
                    try:
                        with open(_kh_dst, 'wb') as _fo:
                            _fo.write(_up.getbuffer())
                        st.session_state[f'{pfx}_kh_up_done'] = (_sf, _up.size)
                        st.rerun()
                    except Exception as _e:
                        st.error(f'上传失败: {_e}')
    with u2:
        st.markdown('**增量数据样例**')
        st.caption('整年 35040 行（365天×96槽）真实样例，照着替换数值即可；'
                   '「填写说明」sheet 写了行数/口径/易错点。样例里还带了'
                   '**负荷(kW) + 购电价(元/kWh)** 两列（场站厂用电，关口表内）：'
                   '填了就把"弃电/风光/储能供厂用、不够再买网电"一起算，'
                   '结果单列自供率与自用降本；不用就把这两列删掉或填 0。')
        if st.button('下载整年样例 (xlsx, 约750KB)', key=f'{pfx}_kh_tpl', use_container_width=True):
            try:
                _t = api_get('/kaohe/template').json()
                st.download_button('点此保存模板', data=base64.b64decode(_t['content_b64']),
                                   file_name=_t['name'], key=f'{pfx}_kh_tpldl',
                                   mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                   use_container_width=True)
            except Exception as _e:
                st.error(f'模板生成失败: {_e}')

    _incr_ds = []
    try:
        for _n in sorted(f for f in os.listdir(_kh_dir) if f.endswith('.xlsx')):
            _stt = os.stat(os.path.join(_kh_dir, _n))
            _incr_ds.append({'name': _n, 'size_kb': int(_stt.st_size / 1024),
                             'mtime': datetime.datetime.fromtimestamp(_stt.st_mtime).isoformat(timespec='seconds')})
    except Exception as _e:
        st.error(f'读取增量数据区失败: {_e}')
    _all_ds = [d['name'] for d in (_incr_ds or [])]
    _incr = st.selectbox('选择增量数据文件', ['(主数据已含这两列，不需增量)'] + _all_ds,
                         key=f'{pfx}_kh_incr',
                         help='此处只列【增量数据区】的文件，与主数据集分开存放，不会混在一起。'
                              '若你的标准数据本身已含 发电计划曲线 与 节点电价 两列，可选第一项跳过。')
    if _all_ds:
        _m = {d['name']: d for d in _incr_ds}
        if _incr in _m:
            st.caption(f"已选：{_incr} · {_m[_incr]['size_kb']} KB · 上传于 {_m[_incr]['mtime'][:16].replace('T',' ')}")
    else:
        st.caption('增量数据区还是空的 —— 上传后会立即出现在这里。')
    # incr_file 要带上子目录前缀, 后端按 data/ 相对路径解析
    incr_file = None if _incr.startswith('(') else (
        f'kaohe_incr/{_kh_pfx}/{_incr}' if _kh_pfx else f'kaohe_incr/{_incr}')

    # ── 提交前预检: 粒度 + 增量覆盖率 (只读数据, 几秒出结果, 不跑 LP) ──
    st.markdown('**数据预检**')
    _pc_key = f'{pfx}_kh_pc'
    if st.button('检查数据是否可用', key=f'{pfx}_kh_pcbtn'):
        with st.spinner('读取数据中...'):
            _r = api_post('/kaohe/precheck',
                          json_={'data_file': _main_ds_for_kaohe, 'incr_file': incr_file,
                                 'station_cap_mw': st.session_state.get(f'{pfx}_kh_cap_mw', 49.9),
                                 'station_type': st.session_state.get(f'{pfx}_kh_typ', '风电')})
        st.session_state[_pc_key] = (_r.json() if _r.status_code == 200
                                     else {'_http': _r.status_code, '_msg': _r.text[:300]})
    _pc = st.session_state.get(_pc_key)
    if _pc:
        if _pc.get('_http'):
            st.error(f"预检失败 ({_pc['_http']}): {_pc['_msg']}")
        else:
            _m, _i, _c = _pc.get('main') or {}, _pc.get('incr') or {}, _pc.get('coverage') or {}
            q1, q2, q3 = st.columns(3)
            q1.metric('主数据', f"{_m.get('days')} 天",
                      f"{_m.get('slots_per_day')} 槽/天 · {(str(_m.get('granularity_min') or 15) + 'min ✓') if _m.get('is_15min') else '粒度不符 ✗'}")
            q2.metric('增量数据', (f"{_i.get('days')} 天" if _i else '未选'),
                      (f"{_i.get('rows')} 行" if _i else '主数据自带/兜底'))
            q3.metric('逐槽覆盖率', (f"{_c.get('ratio')*100:.1f}%" if _c else '—'),
                      (f"{_c.get('matched_slots')}/{_c.get('main_slots')} 槽" if _c else ''))
            if _m.get('date_from'):
                _t = f"主数据 {_m['date_from']} ~ {_m['date_to']}"
                if _i.get('date_from'):
                    _t += f" ｜ 增量 {_i['date_from']} ~ {_i['date_to']}"
                st.caption(_t)
            for _e in _pc.get('errors') or []:
                st.error(_e)
            for _w in _pc.get('warnings') or []:
                st.warning(_w)
            _render_input_check_details(_pc.get('input_check'))
            if _pc.get('can_submit') and not (_pc.get('warnings') or _pc.get('errors')):
                st.success('数据检查通过，可以提交。')

    st.markdown('**考核口径参数**')
    with st.expander('场站 / 考核规则 / 收益结算（默认可作起点，按项目改）', expanded=False):
        c1, c2, c3, c4 = st.columns(4)
        _nm = c1.text_input('场站名称', value='', key=f'{pfx}_kh_nm', placeholder='选填')
        _site = c2.text_input('场站地点', value='', key=f'{pfx}_kh_site', placeholder='选填')
        _typ = c3.selectbox('场站类型', ['风电', '光伏'], index=0, key=f'{pfx}_kh_typ')
        _cap = c4.number_input('场站核准容量(MW)', value=49.9, min_value=0.1, step=1.0, format='%.1f',
                               key=f'{pfx}_kh_cap_mw',
                               help='单位 MW（100MW 风电场填 100）。并网点合功率硬上限（细则第九十八条：'
                                    '场站实发＋储能放电 ≤ 核准容量），也决定允许偏差档位。填小了储能几乎放不了电。')
        st.markdown('*考核规则（山东细则 2026-01-06 修订）*')
        k1, k2, k3 = st.columns(3)
        _mp = k1.number_input('机制电价(元/kWh)', value=0.3949, step=0.01, format='%.4f', key=f'{pfx}_kh_mp')
        _mr = k2.number_input('机制电量比例', value=0.8, step=0.05, format='%.2f', key=f'{pfx}_kh_mr')
        _rp = k3.number_input('结算参考价(元/kWh)', value=0.2870, step=0.01, format='%.4f', key=f'{pfx}_kh_rp')
        st.caption(f'→ 考核单价 C_m = {_mr:.2f}×{_mp:.4f} + {1-_mr:.2f}×{_rp:.4f} '
                   f'= **{_mr*_mp + (1-_mr)*_rp:.4f}** 元/kWh')
        st.markdown('*LP / 调度约束*')
        l1, l2, l3, l4 = st.columns(4)
        _thr = l1.number_input('套利价差门槛(元/kWh)', value=0.10, step=0.01, format='%.2f', key=f'{pfx}_kh_thr',
                               help='是电价不是功率，用于过滤薄价差循环')
        _dod = l2.number_input('DOD', value=0.95, step=0.01, format='%.2f', key=f'{pfx}_kh_dod')
        _lm = l3.selectbox('调度口径', ['joint', 'zero', 'pure', 'god'], index=0, key=f'{pfx}_kh_lm',
                           help='joint=套利优先（日前按套利申报锁死，日内兼顾考核；默认）/ '
                                'zero=减免优先（不申报，按全天偏差分布优化，减免乘减免捕获率）/ '
                                'pure=实际=申报（减免恒0，对照）/ god=完全信息（理论上界，不可落地）')
        _chgn = l4.selectbox('充电通道', ['只充弃电(风储)', '允许转移充电(光储)'], index=0, key=f'{pfx}_kh_chgn')
        l5, l6, l7, l8 = st.columns(4)
        _cthr = l8.number_input('弃电价差下限(元/kWh)', value=0.10, min_value=0.0, step=0.05, format='%.2f',
                                key=f'{pfx}_kh_cthr',
                                help='充弃电也要求价差够大才充：η_rt×放电价 ≥ 此值。不限日循环时用来防止免费弃电把循环刷上去；'
                                     '0 = 弃电免费充、无门槛。只影响充放决策，不计入收入。')
        _1c = l5.checkbox('每日 ≤1 等效循环', value=False, key=f'{pfx}_kh_1c',
                          help='默认不限：考核模拟只靠套利价差门槛过滤薄利循环。勾选则每日放电 ≤ 1 个等效循环。')
        _bkc = l6.checkbox('弃电量>0 也禁止放电', value=False, key=f'{pfx}_kh_bkc',
                           help='默认不按弃电量禁放：风电弃电量数据普遍不准（常是理论功率−实发）。'
                                '只有弃电量确为调度限电时才勾选。')
        _ex = l7.checkbox('限电时段整体免考', value=False, key=f'{pfx}_kh_ex')
        g1, g3, g4 = st.columns(3)
        _pnr = g1.number_input('计划曲线考核结算系数', value=0.30, min_value=0.01, max_value=1.0, step=0.05,
                               format='%.2f', key=f'{pfx}_kh_pnr',
                               help='月度净值 = 5 分钟毛值 × 此值。2026 年山东全省新能源场站统一按 0.30 结算；'
                                    '按细则原文全额结算填 1.0。')
        _exd = g3.checkbox('资源骤降免考代理', value=(_pnr >= 1.0), key=f'{pfx}_kh_exd_{int(_pnr >= 1.0)}',
                           help='欠发且偏差超过装机 8% 视为资源骤降免考。结算系数小于 1 时默认关闭：'
                                '0.30 已含统一免考，再叠代理等于重复免考。')
        _exm = g4.checkbox('按数据中的免考标记免考', value=True, key=f'{pfx}_kh_exm',
                           help='主数据或增量数据含「免考标记」列（1 = 调度系统标记免考）时生效；没有该列则无影响。')
        st.markdown('*收益结算 / 造价*')
        r1, r1b, r2, r3, r4 = st.columns(5)
        _cr = r1.number_input('电能量捕获率', value=0.85, step=0.05, format='%.2f', key=f'{pfx}_kh_cr',
                              help='乘电能量套利收益')
        _kc = r1b.number_input('减免捕获率', value=0.80, min_value=0.0, max_value=1.0, step=0.05, format='%.2f',
                               key=f'{pfx}_kh_kc', help='乘偏差考核减免')
        _sr = r2.number_input('分成比例', value=0.8, step=0.05, format='%.2f', key=f'{pfx}_kh_sr')
        _cw = r3.number_input('储能造价(元/Wh)', value=_k26_default(dur), step=0.05, format='%.4f',
                              key=f'{pfx}_kh_cw_{dur}',
                              help='默认按主表时长取风控口径 (4h 0.80 / 2h 0.83); 固定功率表的各时长也按这一个单价平铺')
        _fm = r4.selectbox('经评模式', _FIN_MODES, index=0, format_func=_FIN_MODE_LABEL.get, key=f'{pfx}_kh_fm',
                           help='V3.4.2 = 现行经评标准(默认, 收入增值税按风光储 6%); 其余是老经评模板')
        f1, f2 = st.columns(2)
        _fw = f1.number_input('合规成本(万元, 一次性)', value=100.0, step=10.0, key=f'{pfx}_kh_fw')
        _ft = f2.number_input('合规成本触发比例', value=0.05, step=0.01, format='%.2f', key=f'{pfx}_kh_ft',
                              help=f'储能功率 > 场站额定×此值 时计列（判据为严格大于）。'
                                   f'当前触发点 {_cap*0.05:.3f} MW')

    # 场站厂用电两个口径选项 (数据里没填厂用电就不显示)
    _aux_opt = _aux_options_ui(
        f'{pfx}_kh',
        os.path.join(_st_dir, os.path.basename(main_dataset)) if main_dataset else '')

    _p = {
        'AUX_ONLY_WHEN_NO_GEN': bool(_aux_opt.get('aux_only_when_no_gen', False)),
        'AUX_FORCE_STORAGE':    bool(_aux_opt.get('aux_force_storage', False)),
        'STATION_TYPE': _typ, 'STATION_CAP_KW': float(_cap) * 1000.0,     # 界面 MW → 引擎 kW
        'MECH_PRICE': float(_mp), 'MECH_RATIO': float(_mr), 'REF_PRICE': float(_rp),
        'THRESHOLD': float(_thr), 'CURT_THRESHOLD': float(_cthr), 'DOD': float(_dod), 'LP_MODE': _lm,
        'ALLOW_CHG_NONC': _chgn.startswith('允许'),
        'DAILY_ONE_CYCLE': bool(_1c), 'BLOCK_BY_CURT': bool(_bkc),
        'EXEMPT_CURT': bool(_ex),
        'PLAN_NET_RATIO': float(_pnr), 'KAOHE_CAPTURE_RATE': float(_kc),
        'EXEMPT_DROP': bool(_exd), 'EXEMPT_MARKED': bool(_exm),
        'CAPTURE_RATE': float(_cr), 'SHARE_RATIO': float(_sr),
        'COST_PER_WH': float(_cw), 'FEE_WAN': float(_fw),
        'FEE_TRIGGER_RATIO': float(_ft), 'FINANCE_MODE': _fm,
    }
    if _nm: _p['STATION_NAME'] = _nm
    if _site: _p['STATION_SITE'] = _site
    return True, _p, incr_file


# ════════════════════════════════════════════════════════════
# 模式 Tab
# ════════════════════════════════════════════════════════════
tab_unified, tab_standalone, tab_finance, tab_mpc = st.tabs(
    ['风光储一体', '独立储能', '经评测算', '日内 MPC'])

# 风光储一体 tab 顶部子模式 radio (合并原网格扫描 + 单点优化)
with tab_unified:
    st.markdown(
        '<div style="background:linear-gradient(90deg,#e8f5e9,#f1f8e9);border-left:4px solid #43a047;'
        'padding:10px 14px;border-radius:6px;margin:4px 0 10px 0;">'
        '<span style="background:#43a047;color:#fff;font-size:11px;font-weight:700;'
        'padding:2px 8px;border-radius:10px;letter-spacing:.5px;">NEW</span>'
        '&nbsp;&nbsp;<b>已支持「考核模拟」</b> —— 山东《电力并网运行管理实施细则》两个细则的'
        '<b>偏差考核减免</b>可计入定容收益口径。'
        '在下方两个子模式里勾选启用，只需补传一份增量数据即可，无需重传整套标准数据。'
        '</div>', unsafe_allow_html=True)
    unified_mode = st.radio(
        '子模式',
        ['网格扫描定容', '单点优化'],
        horizontal=True, key='unified_mode',
        help='网格扫描定容: 扫多 cap 找 NPV/造价反求最优 (15-30 分钟); '
             '单点优化: 已知 cap/K26, 跑 1 个点 (1-2 分钟)。'
             '两者都可勾选「考核模拟」把偏差考核减免计入收益。')

# 两个子模式都用 tab_unified 别名 + 子模式守卫 (避免 800 行重缩进)
tab_grid   = tab_unified
tab_single = tab_unified
_is_grid   = (unified_mode == '网格扫描定容')
_is_single = (unified_mode == '单点优化')

# ── 共用参数构造器 ─────────────────────
def _k26_default(dur_h: float) -> float:
    """默认总造价 = 风控口径 (4h 0.80 / 2h 0.83 元/Wh, 用户 10-28 定), 见 finance_v342.k26_for_duration。"""
    global _k26_fn
    if _k26_fn is None:
        import importlib.util
        _spec = importlib.util.spec_from_file_location('_finance_v342_ui', ROOT / 'src' / 'finance_v342.py')
        _mod = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_mod)
        _k26_fn = _mod.k26_for_duration
    return round(float(_k26_fn(float(dur_h))), 4)


_k26_fn = None
_FIN_MODES = ['v342', '15y-NO', '15y-YES', '10y', '20y-YES']
_FIN_MODE_LABEL = {'v342': '20年·第11年换直流侧 (V3.4.2)', '10y': '10年 不换', '15y-NO': '15年 不换',
                   '15y-YES': '15年 换电(Y8)', '20y-YES': '20年 换电(Y11)'}


def _finance_fields_ui(sfx: str, mode: str, standalone: bool) -> dict:
    """经评边界条件输入框 → 请求体 finance 里的字段 (不含 engine/mode/capex_targets)。
    v342 = V3.4.2 经评标准 (src/finance_v342.py, 2026-10-28 起默认); 其余 4 个老模式沿用老模板的 14 项。"""
    if mode == 'v342':
        st.caption('V3.4.2 经评标准：20 年运营、第 11 年换直流侧，默认值照 docs/经评标准/ 潍坊版样例'
                   '（原直流侧第 11–15 年多提的折旧已修掉）。容量电价在经评里单列，不随电池衰减、不乘运营天数；'
                   '电池衰减按年份查曲线，年循环超过 365 次向「两充两放」曲线线性过渡。')
        st.markdown('**税率与折现**')
        c = st.columns(4)
        it = c[0].number_input('所得税率', value=0.25, step=0.01, format='%.3f', key=f'v3_it_{sfx}')
        dr = c[1].number_input('折现率', value=0.04, step=0.01, format='%.3f', key=f'v3_dr_{sfx}',
                               help='NPV 按 Excel NPV() 口径, 建设期也折现一期')
        sur = c[2].number_input('附加税率', value=0.10, step=0.01, format='%.3f', key=f'v3_sur_{sfx}',
                                help='= 实缴增值税 × 此值')
        rv = c[3].number_input('收入增值税', value=0.13 if standalone else 0.06, step=0.01, format='%.3f',
                               key=f'v3_rv_{sfx}_{int(standalone)}',
                               help='电能量收益的增值税：独储 13%（售电）/ 风光储 6%（EMC 分成口径）。'
                                    '容量电价、其他收入固定 13%')
        st.markdown('**融资租赁**')
        c = st.columns(5)
        lr = c[0].number_input('融资比例', value=0.9474, step=0.01, format='%.4f', key=f'v3_lr_{sfx}')
        ly = c[1].number_input('期限(年, 含建设期)', value=10, step=1, min_value=1, max_value=20, key=f'v3_ly_{sfx}')
        lir = c[2].number_input('利率', value=0.035, step=0.005, format='%.4f', key=f'v3_lir_{sfx}',
                                help='按季等额本金, 利息 = 上期余额 × 利率 / 360 × 实际天数')
        gq = c[3].number_input('宽限期(季)', value=3, step=1, min_value=0, max_value=12, key=f'v3_gq_{sfx}')
        cy = c[4].number_input('建设期(年)', value=0.5, step=0.25, format='%.2f', key=f'v3_cy_{sfx}')
        st.markdown('**运维 / 运营**')
        c = st.columns(5)
        ot = c[0].number_input('运维(元/Wh·年)', value=0.006, step=0.001, format='%.4f', key=f'v3_ot_{sfx}',
                               help='含人工、设备费、保险')
        ow = c[1].number_input('质保期外加收(元/Wh·年)', value=0.003, step=0.001, format='%.4f', key=f'v3_ow_{sfx}')
        wy = c[2].number_input('质保年限', value=5, step=1, min_value=0, max_value=20, key=f'v3_wy_{sfx}')
        og = c[3].number_input('运维年增长', value=0.01, step=0.005, format='%.4f', key=f'v3_og_{sfx}',
                               help='线性: 第 t 年 × (1 + 增长 × (t−1))')
        aod = c[4].number_input('年运营天数', value=330, step=5, min_value=300, max_value=365, key=f'v3_aod_{sfx}')
        c = st.columns(4)
        av = c[0].number_input('设备可利用率', value=0.99, step=0.01, format='%.3f', key=f'v3_av_{sfx}')
        rp = c[1].number_input('第 11 年换直流侧(元/Wh)', value=0.20, step=0.01, format='%.3f', key=f'v3_rp_{sfx}',
                               help='旧直流侧按含税原值 5% 回收; 新直流侧第 20 年 5% 残值')
        oi1 = c[2].number_input('其他收入首年(万元)', value=0.0, step=10.0, format='%.1f', key=f'v3_oi1_{sfx}',
                                help='调频 / 调峰等, 增值税 13%; 0 = 没有')
        oig = c[3].number_input('其他收入年变化率', value=0.0, step=0.05, format='%.3f', key=f'v3_oig_{sfx}',
                                help='例 -0.10 = 每年降 10%')
        d = {'income_tax_rate': float(it), 'discount_rate': float(dr), 'surcharge_rate': float(sur),
             'revenue_vat': float(rv), 'loan_ratio': float(lr), 'loan_years': int(ly), 'loan_rate': float(lir),
             'grace_quarters': int(gq), 'construction_years': float(cy), 'opex_total_per_wh': float(ot),
             'opex_out_warranty_per_wh': float(ow), 'warranty_years': int(wy), 'opex_growth': float(og),
             'annual_operating_days': float(aod), 'availability': float(av), 'replace_price': float(rp)}
        if oi1:
            d.update(other_income_yr1_wan=float(oi1), other_income_growth=float(oig))
        return d
    st.caption('老经评模板 (finance_py)：所有字段留默认 = 与老 Excel 模板对齐；改了即覆盖。')
    st.markdown('**税率与折现**')
    c = st.columns(5)
    it = c[0].number_input('所得税率', value=0.25, step=0.01, format='%.3f', key=f'it_{sfx}')
    dr = c[1].number_input('折现率', value=0.06, step=0.01, format='%.3f', key=f'dr_{sfx}')
    sur = c[2].number_input('附加税率', value=0.10, step=0.01, format='%.3f', key=f'sur_{sfx}',
                            help='= VAT × surcharge_rate, 默认 10%')
    vm = c[3].number_input('VAT-主设备', value=0.13, step=0.01, format='%.3f', key=f'vm_{sfx}')
    vo = c[4].number_input('VAT-运维', value=0.06, step=0.01, format='%.3f', key=f'vo_{sfx}')
    st.markdown('**融资**')
    c = st.columns(4)
    lr = c[0].number_input('融资比例', value=0.80, step=0.05, format='%.2f', key=f'lr_{sfx}')
    ly = c[1].number_input('贷款年限', value=10, step=1, min_value=1, max_value=30, key=f'ly_{sfx}')
    lir = c[2].number_input('运营期利率', value=0.05, step=0.005, format='%.4f', key=f'lir_{sfx}')
    cy = c[3].number_input('建设期长度(年)', value=0.25, step=0.05, format='%.2f', key=f'cy_{sfx}')
    st.markdown('**运维 / 项目期**')
    c = st.columns(5)
    ot = c[0].number_input('总运维(元/Wh)', value=0.01, step=0.001, format='%.4f', key=f'ot_{sfx}',
                           help='核心输入!H21')
    ol = c[1].number_input('人工(元/Wh)', value=0.014, step=0.001, format='%.4f', key=f'ol_{sfx}')
    og = c[2].number_input('年增长率', value=0.01, step=0.005, format='%.4f', key=f'og_{sfx}')
    oi = c[3].number_input('保险率', value=0.0015, step=0.0005, format='%.5f', key=f'oi_{sfx}')
    aod = c[4].number_input('年运营天数', value=330, step=5, min_value=300, max_value=365, key=f'aod_{sfx}')
    return {'income_tax_rate': float(it), 'discount_rate': float(dr), 'surcharge_rate': float(sur),
            'vat_main': float(vm), 'vat_opex': float(vo), 'loan_ratio': float(lr), 'loan_years': int(ly),
            'loan_rate': float(lir), 'construction_years': float(cy), 'opex_total_per_wh': float(ot),
            'opex_labor_per_wh': float(ol), 'opex_growth': float(og), 'opex_insurance_rate': float(oi),
            'annual_operating_days': float(aod)}


def _chg_dis_constraints_ui(key_prefix: str):
    """充放约束控件 (3 个 tab 共用). 返回 dict, 直接 spread 进 sizing body.

    包含: 充弃电/充转移开关 + 充放时段限制 + 充放最小间隔 (MILP).
    """
    with st.expander('充放约束 (高级, 留默认 = 无约束)', expanded=False):
        col_ch1, col_ch2 = st.columns(2)
        with col_ch1:
            allow_curt = st.checkbox(
                '允许充弃电 (chg_c 通道)', value=True,
                key=f'{key_prefix}_allow_curt',
                help='默认开. 关闭 = 储能不吸收弃电时段的弃电 (独储默认逻辑).')
            allow_nonc = st.checkbox(
                '允许充转移电 (chg_n 通道, 从风光出力转储)', value=True,
                key=f'{key_prefix}_allow_nonc',
                help='默认开. 关闭 = 储能不从正常风光出力中扣电充储.')
        with col_ch2:
            gap_h = st.number_input(
                '充放最小间隔 (小时, 0=不约束)', value=0, min_value=0,
                max_value=12, step=1, key=f'{key_prefix}_gap_h',
                help='>0 启用 MILP: 一次充电动作后至少 N 小时才能反向放电, '
                     '避免频繁切换损电池. 注意 MILP 比 LP 慢 5-10×.')

        st.markdown('**充放时段限制 (24 小时, 多选; 留空=全 24 小时, 不限制)**')
        hr_labels = [f'{h:02d}' for h in range(24)]
        col_hr1, col_hr2 = st.columns(2)
        with col_hr1:
            allowed_chg = st.multiselect(
                '允许充电的小时', hr_labels, default=[],
                key=f'{key_prefix}_allowed_chg',
                help='留空 = 24 小时都可充. 例: 选 22, 23, 00, 01, ..., 06 = 仅夜间充.')
        with col_hr2:
            allowed_dis = st.multiselect(
                '允许放电的小时', hr_labels, default=[],
                key=f'{key_prefix}_allowed_dis',
                help='留空 = 全时段可放 (除 弃电时段禁放 默认约束外). '
                     '例: 选 10..20 = 仅日间高峰放.')

    return {
        'allow_chg_curt': bool(allow_curt),
        'allow_chg_nonc': bool(allow_nonc),
        'min_chg_dis_gap_h': int(gap_h),
        'allowed_charge_hours':    [int(h) for h in allowed_chg] or None,
        'allowed_discharge_hours': [int(h) for h in allowed_dis] or None,
    }


@st.cache_data(show_spinner=False)
def _has_aux_load(path: str, _mtime: float) -> bool:
    """这份数据里「负荷(kW)」是不是真填了 (全 0 / 没这列 = 没填)"""
    try:
        import pandas as _pd
        try:
            _d = _pd.read_excel(path, sheet_name='标准数据', usecols=['负荷(kW)'])
        except Exception:
            _d = _pd.read_excel(path, sheet_name=0, usecols=['负荷(kW)'])
        return float(_pd.to_numeric(_d.iloc[:, 0], errors='coerce').fillna(0).clip(lower=0).sum()) > 1e-9
    except Exception:
        return False


def _aux_options_ui(key_prefix: str, data_path: str):
    """场站厂用电的两个口径选项。数据里没填厂用电就什么都不显示, 返回空 dict。"""
    try:
        if not data_path or not _has_aux_load(data_path, os.path.getmtime(data_path)):
            return {}
    except Exception:
        return {}
    st.markdown('**场站厂用电** (数据里填了「负荷(kW)」)')
    c1, c2 = st.columns(2)
    only_ng = c1.checkbox('有发电时不计厂用电', value=False, key=f'{key_prefix}_aux_ng',
                          help='勾上 = 认为场站发电时厂用电本来就由自己的发电供了, 模型只算不发电时段的厂用电。')
    force_s = c2.checkbox('不发电时储能兜底全部厂用电', value=False, key=f'{key_prefix}_aux_fs',
                          help='勾上 = 风光不发电的时段, 厂用电强制由场内供(不许买网电)。'
                               '电池不够时不会报错, 供不上的量会在结果里单列。')
    if not only_ng and not force_s:
        st.caption('两个都没勾: 发电时段的厂用电也会被当成可优化负荷(用弃电/实发直供)。'
                   '这部分降本多数项目本来就已经实现了 —— 看结果里「无储基线」那一列, '
                   '计入收益的只有「储能增量」。若场站有发电时厂用电本来就自供, 建议勾第一个。')
    return {'aux_only_when_no_gen': bool(only_ng), 'aux_force_storage': bool(force_s)}


def _scenarios_request(use_keys, threshold_B, block_curt=True, custom_cfg=None, misc_fee=0.0):
    """根据选中的情景 key 列表构造 API 请求中的 scenarios
    block_curt: 弃电时段是否禁放电 (独储默认 False, 风储一体 True)
    custom_cfg: 自定义情景 C 的参数 {threshold, daily_one_cycle, block_curt}
    misc_fee: 等效杂费(元/kWh) — 情景A"上帝收益"的门槛=杂费(净赚才交易的真经济上限),
              不是 0(阈值=0 会吃进赚不够付杂费的薄利循环, F 反而更低, 不是真上限)。"""
    sc = []
    for k in use_keys:
        if k == 'A':
            sc.append({
                'key': 'A', 'name': '上帝收益',
                'threshold': float(misc_fee), 'block_curt': bool(block_curt),
                'daily_lp_mode': False, 'forbid_simul': False,
            })
        elif k == 'B':
            sc.append({
                'key': 'B', 'name': f'1充1放_{threshold_B}门槛',
                'threshold': float(threshold_B), 'block_curt': bool(block_curt),
                'daily_lp_mode': True, 'forbid_simul': False,
            })
        elif k == 'C' and custom_cfg:
            oc = bool(custom_cfg.get('daily_one_cycle', False))
            sc.append({
                'key': 'C',
                'name': ('1充1放' if oc else '不限次数') + f"_{custom_cfg['threshold']}门槛",
                'threshold': float(custom_cfg['threshold']),
                'block_curt': bool(custom_cfg.get('block_curt', True)),
                'daily_one_cycle': oc,
                'daily_lp_mode': False, 'forbid_simul': False,
            })
    return sc


def _pv_integrated_ui(sfx: str):
    """光储一体投资 (2026-10-29): 勾上返回请求体 pv 字典, 否则 None。见 src/pv_integrated.py。"""
    on = st.checkbox('光储一体投资（光伏经评 + 储能合并评价，按一体 NPV 推荐储能容量）', value=False,
                     key=f'pv_on_{sfx}',
                     help='数据文件的「出力」要是光伏实发(已扣弃电)。光伏按可研口径做经评(已与尧都 100MW 可研附表逐年对账), '
                          '储能默认按 25 年·第 13 个运营年换直流侧(其余同 V3.4.2, 可切回原 20 年模式), 合在一张现金流里; 推荐 = 光储一体项目投资税后 NPV(6%) 最高的容量, '
                          '并给出储能增量 IRR/NPV(一体 − 纯光伏)。另出一份 docx 经评报告。')
    if not on:
        return None
    with st.container(border=True):
        st.caption('光伏收入 = 出力 × 售电价(逐时现货) + 机制电价补差；分成比例按 1.0（一体投资收益全归业主），'
                   '不做精细扫描，扫描网格建议覆盖 0.1~2 倍光伏交流容量（MWh）。')
        import importlib.util       # app.py 不改 sys.path, 照 finance_v342 的做法按文件加载
        _ls = importlib.util.spec_from_file_location('_storage_lifecycle_ui', ROOT / 'src' / 'storage_lifecycle_ui.py')
        _lm = importlib.util.module_from_spec(_ls); _ls.loader.exec_module(_lm)
        lifecycle = _lm.render_storage_lifecycle(f'pv_lifecycle_{sfx}')
        a1, a2, a3, a4, a5 = st.columns(5)
        ac = a1.number_input('光伏交流 (MW)', value=100.0, min_value=0.1, step=10.0, key=f'pv_ac_{sfx}')
        dc = a2.number_input('光伏直流 (MWp)', value=130.0, min_value=0.1, step=10.0, key=f'pv_dc_{sfx}')
        capex = a3.number_input('光伏造价 (元/W, 直流)', value=2.80, min_value=0.0, step=0.05, format='%.2f',
                                key=f'pv_capex_{sfx}')
        d1 = a4.number_input('首年衰减 (%)', value=1.0, min_value=0.0, step=0.1, format='%.2f', key=f'pv_d1_{sfx}',
                             help='数据文件里的出力视为首年(已含首年衰减), 这里只用来推算逐年电量')
        da = a5.number_input('之后每年衰减 (%)', value=0.4, min_value=0.0, step=0.05, format='%.2f', key=f'pv_da_{sfx}')
        m1, m2, m3, m4, m5 = st.columns(5)
        mp = m1.number_input('机制电价 (元/kWh)', value=0.3168, min_value=0.0, step=0.01, format='%.4f',
                             key=f'pv_mp_{sfx}', help='填 0 = 不计机制电价补差')
        mr = m2.number_input('参考结算均价 (元/kWh)', value=0.11063, min_value=0.0, step=0.01, format='%.5f',
                             key=f'pv_mr_{sfx}')
        mq = m3.number_input('机制电量比例', value=0.80, min_value=0.0, max_value=1.0, step=0.05, format='%.2f',
                             key=f'pv_mq_{sfx}', help='机制电量 = 光伏上网电量 × 此比例')
        my = m4.number_input('执行年限 (年)', value=10, min_value=0, max_value=25, step=1, key=f'pv_my_{sfx}',
                             help='山西 2025 年首轮增量竞价入选项目执行 10 年; 填 25 = 全运营期都拿机制电价')
        pmf = m5.number_input('期满后收入系数', value=1.00, min_value=0.0, max_value=1.0, step=0.05, format='%.2f',
                              key=f'pv_pmf_{sfx}',
                              help='机制期满后, 光伏和储能的市场收入 × 此系数 (0.8 = 打八折); 1 = 不打折。'
                                   '期满后补差本来就停了, 这里是在市场收入上再打折, 税和现金流跟着重算')
        prem = mq * max(mp - mr, 0.0) if mp > 0 else 0.0
        mts = st.radio('储能多上网的电拿不拿补差', ['不拿（光伏发电已填满机制电量）', '也拿（限电严重，光伏填不满机制电量）'],
                       horizontal=True, key=f'pv_mts_{sfx}')
        st.caption(f'每度上网电量补差 = {mq:.2f} × ({mp:.4f} − {mr:.5f}) = **{prem:.4f} 元/kWh**；'
                   + ('储能也拿：补差加到储能的充、放电价上。' if mts.startswith('也拿') else '储能不拿：储能多上网的电只按现货。')
                   + (f'第 {int(my) + 1} 年起补差停发' + (f'，光伏和储能收入按 {pmf * 100:.0f}% 计' if pmf < 1 else '') + '。'
                      if mp > 0 and my < 25 else ''))
        _spans = {'不做（只算基准造价）': 0.0, '± 0.05': 0.05, '± 0.10': 0.10, '± 0.15': 0.15}
        g1, g2 = st.columns(2)
        pvs = g1.selectbox('光伏造价区间 (元/W)', list(_spans), index=0, key=f'pv_cspan_{sfx}',
                           help='以上面的光伏造价为中心，按 0.05 元/W 一档上下展开')
        sts = g2.selectbox('储能造价区间 (元/Wh)', list(_spans), index=0, key=f'pv_sspan_{sfx}',
                           help='以储能造价 K26 为中心，按 0.05 元/Wh 一档上下展开')
        _n = (2 * round(_spans[pvs] / 0.05) + 1) * (2 * round(_spans[sts] / 0.05) + 1)
        st.caption(f'每组造价 × 每个扫描容量都反求 **6% 最低机制电价**（光储一体全投资税后 IRR = 6%，按 0.0001 元/kWh 向上取档），'
                   f'取最低报价的容量为推荐；共 {_n} 组造价，结果进「前线报价速查」表（Excel 一页 + 报告「开发经理报价速查表」一节）。'
                   '只在财务层重算，不重跑调度' + ('；储能也拿补差时，储能补差按当前调度随机制电价线性折算（近似）。'
                                        if mts.startswith('也拿') else '。'))
        ptitle = st.text_input('报告项目名称（选填，用于经评报告标题）', value='', key=f'pv_title_{sfx}',
                               placeholder='例：樊氏科技尧都区100MW光伏电站项目')
        with st.expander('光伏经评边界（默认 = 可研口径）', expanded=False):
            b1, b2, b3, b4, b5, b6 = st.columns(6)
            eq = b1.number_input('资本金比例 (%)', value=20.0, min_value=0.0, max_value=100.0, step=5.0, key=f'pv_eq_{sfx}')
            lr = b2.number_input('贷款利率 (%)', value=3.5, min_value=0.0, step=0.1, format='%.2f', key=f'pv_lr_{sfx}')
            ly = b3.number_input('贷款年限', value=15, min_value=1, max_value=25, step=1, key=f'pv_ly_{sfx}')
            land = b4.number_input('土地租金 (万元/年)', value=35.47, min_value=0.0, step=5.0, key=f'pv_land_{sfx}',
                                   help='第 4 个运营年起计(前 3 年在概算里)')
            staff = b5.number_input('定员 (人)', value=4, min_value=0, step=1, key=f'pv_staff_{sfx}')
            vcr = b6.number_input('进项税占投资 (%)', value=10.0, min_value=0.0, max_value=13.0, step=0.5,
                                  key=f'pv_vcr_{sfx}', help='建设期可抵扣进项税 ÷ 静态投资, 可研 10%')
    return {'pv_ac_kw': ac * 1000, 'pv_dc_kw': dc * 1000, 'pv_capex_per_w': float(capex),
            'degr_first': d1 / 100.0, 'degr_annual': da / 100.0,
            'mech_price': float(mp), 'mech_ref_price': float(mr), 'mech_ratio': float(mq), 'mech_years': int(my),
            'post_mech_factor': float(pmf),
            'mech_to_storage': mts.startswith('也拿'),
            'equity_ratio': eq / 100.0, 'loan_rate': lr / 100.0, 'loan_years': int(ly),
            'land_rent_wan': float(land), 'staff': int(staff), 'vat_credit_ratio': vcr / 100.0,
            'pv_cost_span': _spans[pvs], 'st_cost_span': _spans[sts],
            **lifecycle,
            **({'project_title': ptitle.strip()} if ptitle.strip() else {})}


# ════════════════════════════════════════════════════════════
# 风光储一体 · 网格扫描 (子模式 1)
# ════════════════════════════════════════════════════════════
if _is_grid:
 with tab_grid:
    st.markdown('对一段容量网格逐点跑 LP，比较 NPV / IRR / 回收期，自动找出最优容量')

    _cf_g = render_compliance_fee('grid')

    c1, c2, c3, c4 = st.columns(4)

    with c1:
        st.markdown('**系统**')
        dur_g = st.selectbox('系统时长 (h)', [2, 4], index=0, key='dur_g')
        K26_g = st.number_input('总造价 (元/Wh)', value=_k26_default(dur_g), step=0.01,
                                 format='%.4f', key=f'K26_g_{dur_g}',
                                 help='默认按风控口径：4h 0.80 / 2h 0.83（2 小时系统贵 3 分）')
        DOD_g = st.number_input('DOD', value=0.95, step=0.01, format='%.2f', key='DOD_g')

    with c2:
        st.markdown('**效率与折算**')
        chg_eff_g = st.number_input('充电效率', value=0.92, step=0.01,
                                     format='%.2f', key='chg_g')
        dis_eff_g = st.number_input('放电效率', value=0.92, step=0.01,
                                     format='%.2f', key='dis_g')
        capture_g = st.number_input('捕获率', value=0.90, step=0.05,
                                     format='%.2f', key='cap_g',
                                     help='F = 年化电能量收益 × 捕获率 × 分成比例')

    with c3:
        st.markdown('**情景 B**')
        threshold_g = st.number_input('价差门槛 (元/kWh)', value=0.20, step=0.01,
                                       format='%.3f', key='th_g',
                                       help='情景 B 的转移充电价差门槛；弃电充储不受门槛约束')
        share_g = st.number_input('分成比例', value=0.90, step=0.05,
                                   format='%.2f', key='sh_g')

    with c4:
        st.markdown('**网格 / 情景**')
        cap_grid_str_g = st.text_input(
            '定容扫描网格 (逗号分隔, MWh)',
            value='60,80,100,120,150,180,200,240,300,360',
            key='grid_g',
            help='整数或小数都行, 例如 6.25,12.5,18.75,25 (标准柜倍数). '
                 'phase2 加密步长会自动按你输入网格的最小间隔取')
        ph_col1, ph_col2 = st.columns(2)
        with ph_col1:
            phase2_g = st.number_input('精细扫描范围 (±N 步)', value=5, step=1,
                                        key='ph_g',
                                        help='最优点附近加密的步数. 0=关闭精扫.')
        with ph_col2:
            phase2_step_g = st.number_input('加密步长 (MWh, 0=自动)', value=0.0,
                                        min_value=0.0, step=1.0, format='%.2f', key='phstep_g',
                                        help='0=自动取网格最小间隔. 默认网格 [60,80,...] 间隔=20, '
                                             '自动步长就是 20, 看着不够细; 想真细化最优点设小, 如 5 / 6.25 / 10.')
        scenarios_g = st.multiselect('运行情景', ['A', 'B', 'C'], default=['A', 'B'],
                                      key='sc_g',
                                      format_func=lambda k: {'A':'A 上帝收益(阈值=杂费)',
                                                              'B':'B 1充1放+门槛',
                                                              'C':'C 自定义'}[k])
        # 自定义情景 C 参数
        custom_cfg_g = None
        if 'C' in scenarios_g:
            st.markdown('**自定义情景 C 参数**')
            cc1, cc2, cc3 = st.columns(3)
            with cc1:
                cust_thr_g = st.number_input('价差门槛 (元/kWh)', value=0.20,
                    min_value=0.0, step=0.05, format='%.2f', key='cust_thr_g')
            with cc2:
                cust_cycle_g = st.checkbox('一充一放 (限每日 1 循环)', value=False,
                    key='cust_cycle_g',
                    help='勾选 = 每日总放电 ≤ 1 等效循环 (+ 日 SOC 锚点); '
                         '不勾 = 不限充放次数, 仅受价差门槛约束 (你要的那个模式)')
            with cc3:
                cust_block_g = st.checkbox('弃电时段禁放', value=True, key='cust_block_g')
            custom_cfg_g = {'threshold': float(cust_thr_g),
                            'daily_one_cycle': bool(cust_cycle_g),
                            'block_curt': bool(cust_block_g)}

    st.markdown('**财评引擎 / LP 求解器**')
    cf1, cf2, cf3 = st.columns(3)
    with cf1:
        # Mac 上没 Office, xlwings 跑不了; Python 引擎与 Excel 数值 0 误差对齐
        engine_g = 'python'
        st.caption('财评引擎: Python (与 Excel 模板 0 误差对齐, 1483 样本验证)')
    with cf2:
        mode_g = st.radio('经评模式', _FIN_MODES, format_func=_FIN_MODE_LABEL.get, key='mode_g',
                          help='V3.4.2 = 现行经评标准(默认); 其余 4 个是老经评模板, 留作对照')
    with cf3:
        solver_g = st.radio('LP 求解器', ['cbc', 'highs'],
                            format_func=lambda x: {
                                'cbc': 'CBC (默认, 内置)',
                                'highs': 'HiGHS (1.8× 加速)',
                            }[x], key='solver_g',
                            help='HiGHS 需 pip install highspy. 数值完全一致.')

    with st.expander('经评测算（标准报告依据） · 边界条件', expanded=False):
        st.caption(
            '**F 折算收益 = (电能量收益 − 杂费) × 捕获率 × 分成比例 × 折算倍率 + 容量电价 × 折算倍率**  \n'
            '所有字段留默认 = 与 Excel 模板对齐；改了即覆盖。'
        )

        st.markdown('**工程类型 + 收益调整**')
        ec1, ec2, ec3 = st.columns(3)
        with ec1:
            proj_type_g = st.radio('工程类型', ['风储一体', '独储'],
                                    horizontal=True, key='ptype_g',
                                    help='切换会改变 杂费/容量电价 默认值')
        with ec2:
            misc_g = st.number_input('杂费 (元/kWh)', value=0.0 if proj_type_g=='风储一体' else 0.05,
                                      step=0.01, format='%.3f', key='misc_g',
                                      help='按年放电量计, 从电能量收益里减')
        with ec3:
            cap_rev_wan_g = st.number_input('容量电价 (万元/年)', value=0.0,
                                             step=10.0, format='%.1f', key='cap_rev_g',
                                             help='年度容量补贴, 加入 F (× 折算倍率)')
        curt_thr_g = st.number_input('弃电价差下限 (元/kWh)', value=0.0, min_value=0.0,
            step=0.05, format='%.2f', key='curt_thr_g',
            help='仅当 η_rt×放电价 ≥ 此值才充弃电. 0=弃电免费充无门槛(老行为). '
                 '调高可避免为蝇头套利用弃电填满电池、挤掉更值钱的循环')

        _fin_g = _finance_fields_ui('g', mode_g, standalone=False)

    cdc_g = _chg_dis_constraints_ui('grid')
    cdc_g = dict(cdc_g, **_aux_options_ui('grid', os.path.join(_st_dir, sel_dataset)))

    st.markdown('---')
    _pv_g = _pv_integrated_ui('g')
    _kh_on_g, _kh_p_g, _kh_incr_g = render_kaohe_option('grid', _DS(sel_dataset), float(dur_g))

    if st.button('开始考核模拟定容' if _kh_on_g else '开始网格扫描',
                 type='primary', use_container_width=True,
                 disabled=(not scenarios_g and not _kh_on_g), key='run_grid'):
        # 解析 cap_grid: 支持整数和小数 (例如 6.25 MWh 标准柜)
        cap_grid = []
        for x in cap_grid_str_g.replace('，', ',').split(','):   # 容忍中文逗号，，否则整串成一个token→float崩→空网格
            x = x.strip()
            if not x: continue
            try:
                cap_grid.append(float(x))
            except ValueError:
                pass    # 跳过非法 token
        if not cap_grid:        # 网格清空/全非法 → 回退默认, 别提交空网格(后台会 float('') 崩)
            cap_grid = [60.0, 80.0, 100.0, 120.0, 150.0, 180.0, 200.0, 240.0, 300.0, 360.0]
            st.warning('定容扫描网格为空或全为非法值，已回退默认网格 60~360 MWh。')

        # ── 考核模拟: 走 /kaohe/sizing (收益口径不同, 替代常规 LP), 复用同一份容量网格 ──
        if _kh_on_g:
            # 提交前兜底预检: 粒度不对就别浪费一次 2-3 分钟的运行
            _pc0 = api_post('/kaohe/precheck',
                            json_={'data_file': _DS(sel_dataset), 'incr_file': _kh_incr_g,
                                   'station_cap_mw': st.session_state.get('grid_kh_cap_mw', 49.9),
                                   'station_type': st.session_state.get('grid_kh_typ', '风电')})
            if _pc0.status_code == 200 and not (_pc0.json() or {}).get('can_submit', True):
                for _e in (_pc0.json().get('errors') or ['数据预检未通过']):
                    st.error(_e)
                st.stop()
            _kp = dict(_kh_p_g)
            _kp.update({'DUR_MAIN': float(dur_g), 'CAPS_MAIN': cap_grid,
                        'POWER_FIXED_MW': float(cap_grid[len(cap_grid) // 2]) / float(dur_g),
                        'HOURS_FIXED': [0.5, 1.0, 1.5, 2.0, 3.0, 4.0, 6.0, 8.0, 10.0]})
            _kb = {'data_file': _DS(sel_dataset), 'project_name': f'考核模拟_{sel_dataset}',
                   'mode': 'sizing', 'params': _kp}
            if _kh_incr_g:
                _kb['incr_file'] = _kh_incr_g
            _kr = api_post('/kaohe/sizing', json_=_kb)
            if _kr.status_code in (200, 201):
                st.session_state['job_id'] = _kr.json()['job_id']
                st.session_state['mode'] = 'kaohe'
                st.rerun()
            else:
                st.error(f'提交失败 ({_kr.status_code}): {_kr.text[:300]}')
            st.stop()

        body = {
            'dataset': _DS(sel_dataset),
            'project': sel_dataset.replace('.xlsx', ''),
            'sizing': {
                'dur': float(dur_g), 'DOD': float(DOD_g), 'K26': float(K26_g),
                'chg_eff': float(chg_eff_g), 'dis_eff': float(dis_eff_g),
                'capture': float(capture_g), 'share': float(share_g),
                'cap_grid': cap_grid, 'phase2_range': int(phase2_g),
                'phase2_step': float(phase2_step_g),
                **cdc_g,
                'lp_solver': solver_g,
                **_cf_g,
                'misc_fee': float(misc_g),
                'capacity_revenue_yr': float(cap_rev_wan_g) * 1e4,
                'curt_threshold': float(curt_thr_g),
            },
            'scenarios': _scenarios_request(scenarios_g, threshold_g,
                                            custom_cfg=custom_cfg_g, misc_fee=float(misc_g)),
            'finance': {'capex_targets': [8, 10, 15],
                        'engine': engine_g, 'mode': mode_g, **_fin_g},
        }
        if _pv_g:                       # 光储一体: 收益全归业主, 不按储能自身 NPV 精扫
            body['pv'] = _pv_g
            body['sizing'].update({'share': 1.0, 'phase2_range': 0})
            body['project'] = f"{body['project']}_光储一体"
        r = api_post('/jobs', json_=body)
        if r.status_code in (200, 201):
            st.session_state['job_id'] = r.json()['job_id']
            st.session_state['mode'] = 'grid'
            st.rerun()
        else:
            st.error(f'提交失败 ({r.status_code}): {r.text[:300]}')


# ════════════════════════════════════════════════════════════
# 风光储一体 · 单点优化 (子模式 2)
# ════════════════════════════════════════════════════════════
if _is_single:
 with tab_single:
    st.markdown('给定一个具体的储能配比（容量 + 时长），跑一次 LP + 经评，输出该配置下的逐时调度与年化指标')

    _cf_s = render_compliance_fee('single')

    c1, c2, c3, c4 = st.columns(4)

    with c1:
        st.markdown('**配置**')
        cap_s = st.number_input('储能容量 (MWh)', value=100.0, step=6.25, min_value=0.01,
                                 format='%.2f', key='cap_s',
                                 help='支持小数 (例如 6.25 MWh 标准柜或其倍数)')
        dur_s = st.selectbox('系统时长 (h)', [2, 4], index=0, key='dur_s')
        K26_s = st.number_input('总造价 (元/Wh)', value=_k26_default(dur_s), step=0.01,
                                 format='%.4f', key=f'K26_s_{dur_s}',
                                 help='默认按风控口径：4h 0.80 / 2h 0.83（2 小时系统贵 3 分）')

    with c2:
        st.markdown('**储能参数**')
        DOD_s = st.number_input('DOD', value=0.95, step=0.01, format='%.2f', key='DOD_s')
        chg_eff_s = st.number_input('充电效率', value=0.92, step=0.01,
                                     format='%.2f', key='chg_s')
        dis_eff_s = st.number_input('放电效率', value=0.92, step=0.01,
                                     format='%.2f', key='dis_s')

    with c3:
        st.markdown('**折算**')
        capture_s = st.number_input('捕获率', value=0.90, step=0.05,
                                     format='%.2f', key='cap_s2')
        share_s = st.number_input('分成比例', value=0.90, step=0.05,
                                   format='%.2f', key='sh_s')

    with c4:
        st.markdown('**情景**')
        threshold_s = st.number_input('价差门槛 (元/kWh)', value=0.20, step=0.01,
                                       format='%.3f', key='th_s')
        scenario_s = st.radio('优化情景', ['B', 'A'],
                               format_func=lambda k: {'A': 'A · 上帝收益(阈值=杂费)',
                                                       'B': 'B · 1充1放 + 价差门槛'}[k],
                               key='sc_s')

    P_s = cap_s / dur_s
    st.info(f'当前配置：**{cap_s} MWh / {P_s:.0f} MW / {dur_s}h** · 投资 ≈ {K26_s*cap_s*100:.0f} 万元')

    cf1s, cf2s, cf3s = st.columns(3)
    with cf1s:
        engine_s = 'python'
        st.caption('财评引擎: Python')
    with cf2s:
        mode_s = st.radio('经评模式', _FIN_MODES, format_func=_FIN_MODE_LABEL.get, horizontal=True, key='mode_s',
                          help='V3.4.2 = 现行经评标准(默认); 其余 4 个是老经评模板, 留作对照')
    with cf3s:
        solver_s = st.radio('LP 求解器', ['cbc', 'highs'],
                            format_func=lambda x: {'cbc':'CBC','highs':'HiGHS'}[x],
                            horizontal=True, key='solver_s')

    with st.expander('经评测算（标准报告依据） · 边界条件', expanded=False):
        st.caption(
            '**F 折算收益 = (电能量收益 − 杂费) × 捕获率 × 分成比例 × 折算倍率 + 容量电价 × 折算倍率**  \n'
            '所有字段留默认 = 与 Excel 模板对齐；改了即覆盖。'
        )

        st.markdown('**工程类型 + 收益调整**')
        ec1, ec2, ec3 = st.columns(3)
        with ec1:
            proj_type_s = st.radio('工程类型', ['风储一体', '独储'],
                                    horizontal=True, key='ptype_s')
        with ec2:
            misc_s = st.number_input('杂费 (元/kWh)', value=0.0 if proj_type_s=='风储一体' else 0.05,
                                      step=0.01, format='%.3f', key='misc_s')
        with ec3:
            cap_rev_wan_s = st.number_input('容量电价 (万元/年)', value=0.0,
                                             step=10.0, format='%.1f', key='cap_rev_s')
        curt_thr_s = st.number_input('弃电价差下限 (元/kWh)', value=0.0, min_value=0.0,
            step=0.05, format='%.2f', key='curt_thr_s',
            help='仅当 η_rt×放电价 ≥ 此值才充弃电. 0=弃电免费充无门槛(老行为)')

        _fin_s = _finance_fields_ui('s', mode_s, standalone=False)

    cdc_s = _chg_dis_constraints_ui('single')
    cdc_s = dict(cdc_s, **_aux_options_ui('single', os.path.join(_st_dir, sel_dataset)))

    st.markdown('---')
    _pv_s = _pv_integrated_ui('s')
    _kh_on_s, _kh_p_s, _kh_incr_s = render_kaohe_option('single', _DS(sel_dataset), float(dur_s))
    if _kh_on_s:
        st.caption(f'考核模拟单点：将按上方配置的 **{cap_s} MWh / {P_s:.2f} MW** 出调度底稿'
                   f'（小时表 + 15min 逐槽表），并做逐槽合功率越界自检。')
        _kh_noslot_s = st.checkbox('只出小时表（15min 逐槽表会暴露充放策略细节，给第三方时建议勾选）',
                                   value=False, key='single_kh_noslot')

    if st.button('开始考核模拟（单点调度）' if _kh_on_s else '开始单点优化',
                 type='primary', use_container_width=True, key='run_single'):
        # ── 考核模拟: 走 /kaohe/sizing 的 dispatch 模式, 用上方单点容量/功率 ──
        if _kh_on_s:
            _pc0 = api_post('/kaohe/precheck',
                            json_={'data_file': _DS(sel_dataset), 'incr_file': _kh_incr_s,
                                   'station_cap_mw': st.session_state.get('single_kh_cap_mw', 49.9),
                                   'station_type': st.session_state.get('single_kh_typ', '风电')})
            if _pc0.status_code == 200 and not (_pc0.json() or {}).get('can_submit', True):
                for _e in (_pc0.json().get('errors') or ['数据预检未通过']):
                    st.error(_e)
                st.stop()
            _kb = {'data_file': _DS(sel_dataset), 'project_name': f'考核调度_{sel_dataset}',
                   'mode': 'dispatch', 'e_mwh': float(cap_s), 'p_mw': float(P_s),
                   'no_slot': bool(_kh_noslot_s), 'params': dict(_kh_p_s)}
            if _kh_incr_s:
                _kb['incr_file'] = _kh_incr_s
            _kr = api_post('/kaohe/sizing', json_=_kb)
            if _kr.status_code in (200, 201):
                st.session_state['job_id'] = _kr.json()['job_id']
                st.session_state['mode'] = 'kaohe'
                st.rerun()
            else:
                st.error(f'提交失败 ({_kr.status_code}): {_kr.text[:300]}')
            st.stop()

        body = {
            'dataset': _DS(sel_dataset),
            'project': f'{sel_dataset.replace(".xlsx","")}_{cap_s}MWh',
            'sizing': {
                'dur': float(dur_s), 'DOD': float(DOD_s), 'K26': float(K26_s),
                'chg_eff': float(chg_eff_s), 'dis_eff': float(dis_eff_s),
                'capture': float(capture_s), 'share': float(share_s),
                **cdc_s,
                'cap_grid': [float(cap_s)],       # 只扫一个点 (支持 6.25 MWh 这类小数)
                'phase2_range': 0,                 # 关闭精细扫描
                'lp_solver': solver_s,
                **_cf_s,
                'misc_fee': float(misc_s),
                'capacity_revenue_yr': float(cap_rev_wan_s) * 1e4,
                'curt_threshold': float(curt_thr_s),
            },
            'scenarios': _scenarios_request([scenario_s], threshold_s, misc_fee=float(misc_s)),
            'finance': {'capex_targets': [8, 10, 15],
                        'engine': engine_s, 'mode': mode_s, **_fin_s},
        }
        if _pv_s:
            body['pv'] = _pv_s
            body['sizing']['share'] = 1.0
            body['project'] = f"{body['project']}_光储一体"
        r = api_post('/jobs', json_=body)
        if r.status_code in (200, 201):
            st.session_state['job_id'] = r.json()['job_id']
            st.session_state['mode'] = 'single'
            st.rerun()
        else:
            st.error(f'提交失败 ({r.status_code}): {r.text[:300]}')




# ════════════════════════════════════════════════════════════
# Tab 3: 独立储能
# ════════════════════════════════════════════════════════════
with tab_standalone:
    st.markdown('独立储能复用光储一体的标准数据，但收益按"独储口径"算（杂费 + 容量电价补贴 + 分成 100%）')

    cc1, cc2, cc3, cc4 = st.columns(4)

    with cc1:
        st.markdown('**配置**')
        cap_i = st.number_input('储能容量 (MWh)', value=100.0, step=6.25, min_value=0.01,
                                 format='%.2f', key='cap_i',
                                 help='支持小数 (例如 6.25 MWh 标准柜或其倍数)')
        dur_i = st.selectbox('系统时长 (h)', [2, 4], index=0, key='dur_i')
        K26_i = st.number_input('总造价 (元/Wh)', value=_k26_default(dur_i), step=0.01,
                                 format='%.4f', key=f'K26_i_{dur_i}',
                                 help='默认按风控口径：4h 0.80 / 2h 0.83（2 小时系统贵 3 分）')

    with cc2:
        st.markdown('**储能参数**')
        DOD_i = st.number_input('DOD', value=0.95, step=0.01, format='%.2f', key='DOD_i')
        chg_eff_i = st.number_input('充电效率', value=0.92, step=0.01,
                                     format='%.2f', key='chg_i')
        dis_eff_i = st.number_input('放电效率', value=0.92, step=0.01,
                                     format='%.2f', key='dis_i')

    with cc3:
        st.markdown('**情景 / 物理约束**')
        threshold_i = st.number_input('价差门槛 (元/kWh)', value=0.20, step=0.01,
                                       format='%.3f', key='th_i')
        scenario_i = st.radio('优化情景', ['B', 'A'],
                               format_func=lambda k: {'A': 'A · 上帝收益(阈值=杂费)',
                                                       'B': 'B · 1充1放 + 门槛'}[k],
                               key='sc_i')
        block_curt_i = st.checkbox('弃电时段禁止放电 (限电模式)',
                                    value=False, key='block_i',
                                    help='独储默认全天可放 (节点价买卖)。勾选 = 风光弃电时段 (sell_ess<0) 禁放, '
                                         '避免独储倒送加重弃电. 真独储模型: 无 chg_c, 无 PV 上限, '
                                         '杂费 0.107 按 充电度 加在 chg 成本里.')

    with cc4:
        st.markdown('**财评引擎**')
        engine_i = 'python'
        st.caption('财评引擎: Python')
        mode_i = st.radio('经评模式', _FIN_MODES, format_func=_FIN_MODE_LABEL.get, horizontal=True, key='mode_i',
                          help='V3.4.2 = 现行经评标准(默认); 其余 4 个是老经评模板, 留作对照')
        solver_i = st.radio('LP 求解器', ['cbc', 'highs'],
                            format_func=lambda x: {'cbc':'CBC','highs':'HiGHS'}[x],
                            horizontal=True, key='solver_i')

    P_i_kw = cap_i / dur_i * 1000   # MW → kW
    st.info(f'当前配置：**{cap_i} MWh / {P_i_kw/1000:.0f} MW / {dur_i}h** · '
            f'投资 ≈ {K26_i*cap_i*100:.0f} 万元')

    with st.expander('独储经济参数（容量电价 / 杂费 / 捕获率）', expanded=True):
        st.caption(
            '**容量电价 = 标准 × (储能时长 / 折算时长) × P_rated × 保守系数**  \n'
            '新疆典型：165 元/kW·年 × (4/11) × 300 MW × 0.9 ≈ **1 620 万/年**'
        )

        # ── 容量电价 + 捕获率 ──
        cap_c1, cap_c2, cap_c3, cap_c4 = st.columns(4)
        with cap_c1:
            cap_std_i = st.number_input('容量电价标准 (元/kW·年)', value=165.0,
                                          step=5.0, format='%.1f', key='cstd_i',
                                          help='新疆现行 165；不同省份不同')
        with cap_c2:
            cap_hrs_i = st.number_input('容量电价折算时长 (h)', value=11.0,
                                         step=0.5, format='%.1f', key='chrs_i',
                                         help='新疆 11；4h 系统 → 4/11 折算')
        with cap_c3:
            derate_i = st.number_input('保守系数', value=0.9, step=0.05,
                                        format='%.3f', key='der_i',
                                        help='保守取 0.9；可改 1.0 满额')
        with cap_c4:
            capture_i = st.number_input('捕获率', value=0.90, step=0.05,
                                         min_value=0.0, max_value=1.0,
                                         format='%.3f', key='cap_i_cap',
                                         help='储能实际能捕获多少节点电价价差。'
                                              '默认 0.90 (调度/损耗 10%)')

        # ── 杂费 4 项明细 ──
        st.markdown('**杂费组成（按充电量计）**')
        import sys as _s
        _gd = os.path.join(ROOT, 'src', 'green_direct')
        if _gd not in _s.path:
            _s.path.insert(0, _gd)
        from core.province_misc_fee import (ALL_MISC_PROVINCES, get_misc_fee,  # type: ignore
                                             DEFAULT_MISC_PROVINCE, DEFAULT_MISC_REGIME)
        mp1, mp2 = st.columns(2)
        _prov_opts_i = ['(不选省份，用默认值)'] + ALL_MISC_PROVINCES
        _prov_idx_i = _prov_opts_i.index(DEFAULT_MISC_PROVINCE) if DEFAULT_MISC_PROVINCE in _prov_opts_i else 0
        misc_province_i = mp1.selectbox('省份', _prov_opts_i, index=_prov_idx_i, key='misc_province_i')
        misc_regime_i = mp2.radio('杂费制式', ['两部制220kV', '单一制35kV'], index=0,
                                  key='misc_regime_i', horizontal=True)
        _misc_fee_i, _misc_hit_i = get_misc_fee(misc_province_i, misc_regime_i)
        if not _misc_hit_i:
            _misc_fee_i = {'line_loss': 0.020, 'td_price': 0.070, 'gov_fund': 0.030, 'sys_op_fee': 0.015}
            st.caption('[未匹配] 该省份/制式无内置数据，用通用默认值，建议手动核实。')
        else:
            _none_cols_i = [k for k, v in _misc_fee_i.items() if v is None]
            if _none_cols_i:
                st.caption(f'[无此项] {misc_province_i}/{misc_regime_i} 不收 {"、".join(_none_cols_i)}，已按0处理。')
                _misc_fee_i = {k: (0.0 if v is None else v) for k, v in _misc_fee_i.items()}
        st.caption(
            '4 项杂费全部按**年充电量**作为基数。"上网线损/系统运行费"全额收取，'
            '"输配电费/政府基金附加"只按充放电损耗部分收取（V3.4.2 经评标准），'
            '损耗 ≈ `chg × (1 − chg_eff × dis_eff)`。'
        )
        _misc_key_i = f'{misc_province_i}_{misc_regime_i}'   # 换省份/制式即刷新默认值(带出真实杂费)
        mi1, mi2, mi3, mi4 = st.columns(4)
        with mi1:
            misc_td_i = st.number_input('输配电费 (元/kWh)', value=round(_misc_fee_i['td_price'], 4), step=0.005,
                                         min_value=0.0, format='%.4f',
                                         key=f'misc_td_i_{_misc_key_i}',
                                         help='损耗：仅按充放电损耗的电量收取')
        with mi2:
            misc_ls_i = st.number_input('上网线损 (元/kWh)', value=round(_misc_fee_i['line_loss'], 4), step=0.005,
                                         min_value=0.0, format='%.4f',
                                         key=f'misc_ls_i_{_misc_key_i}', help='全额：按充电量计')
        with mi3:
            misc_sys_i = st.number_input('系统运行费 (元/kWh)', value=round(_misc_fee_i['sys_op_fee'], 4), step=0.005,
                                          min_value=0.0, format='%.4f',
                                          key=f'misc_sys_i_{_misc_key_i}', help='全额：按充电量计')
        with mi4:
            misc_gov_i = st.number_input('政府基金附加 (元/kWh)', value=round(_misc_fee_i['gov_fund'], 4), step=0.005,
                                          min_value=0.0, format='%.4f',
                                          key=f'misc_gov_i_{_misc_key_i}', help='损耗：仅按充放电损耗的电量收取')

        # ── 实时算"等效杂费 (元/kWh, 按充电量)" 并展示 ──
        _loss_ratio = max(0.0, 1.0 - float(chg_eff_i) * float(dis_eff_i))
        misc_full_per_chg = float(misc_ls_i) + float(misc_sys_i)
        misc_loss_per_chg = (float(misc_td_i) + float(misc_gov_i)) * _loss_ratio
        misc_i = misc_full_per_chg + misc_loss_per_chg   # 给 LP / API 用的等效值
        st.success(
            f'**等效杂费 = {misc_full_per_chg:.4f}**(线损+系统 全额)  '
            f' + **{misc_loss_per_chg:.4f}**((输配+政府基金) × 损耗率 {_loss_ratio:.2%})  '
            f' = **{misc_i:.4f} 元/kWh** (按年充电量)  \n'
            f'实际年杂费 = 等效 × 年充电量, 由 LP 求解后给出'
        )
        if mode_i == 'v342':
            st.caption('V3.4.2 口径：F = 电能量收益 × 捕获率 − 年杂费 + 容量电价（杂费全额扣，捕获率只打在电能量上）；'
                       '经评里容量电价单列，不随电池衰减、不乘运营天数，增值税 13%。')

        # 公式自动推导
        cap_rev_yr_yuan = cap_std_i * (dur_i / cap_hrs_i) * P_i_kw * derate_i
        cap_rev_wan = cap_rev_yr_yuan / 1e4
        st.success(
            f'**容量电价 = {cap_std_i:.0f} × ({dur_i:.0f}/{cap_hrs_i:.0f}) × '
            f'{P_i_kw/1000:.0f} MW × {derate_i:.2f} = {cap_rev_wan:,.1f} 万元/年**'
        )

        # ── 上下网电价 数据集 (独储专有, 从不同 xlsx 取储能售电价) ──
        st.markdown('**上下网电价数据集**')
        st.caption(
            '独储充电 (从电网买) 和放电 (卖给电网) 都用 `储能售电价` 列，'
            '但可以从**不同的 xlsx 文件**里取。'
            '保持 `(同主数据集)` = 都用上面选的主数据集。'
            '备选数据集行数必须与主数据集一致 (通常都是 8760)。'
        )
        _ds_options = ['(同主数据集)'] + [d['name'] for d in datasets]
        pd1, pd2 = st.columns(2)
        with pd1:
            _chg_ds = st.selectbox(
                '充电价数据集', _ds_options, index=0,
                key='chg_price_dataset_i',
                help='取此 xlsx 的 `储能售电价(元/kWh)` 列作为充电时付出的电价')
        with pd2:
            _dis_ds = st.selectbox(
                '放电价数据集', _ds_options, index=0,
                key='dis_price_dataset_i',
                help='取此 xlsx 的 `储能售电价(元/kWh)` 列作为放电时收到的电价')
        chg_price_dataset_i = None if _chg_ds == '(同主数据集)' else _DS(_chg_ds)
        dis_price_dataset_i = None if _dis_ds == '(同主数据集)' else _DS(_dis_ds)
        if chg_price_dataset_i or dis_price_dataset_i:
            st.info(
                f'→ 已覆盖: 充电价={chg_price_dataset_i or "主数据集默认"} · '
                f'放电价={dis_price_dataset_i or "主数据集默认"}'
            )

    with st.expander('经评测算（标准报告依据） · 边界条件', expanded=False):
        _fin_i = _finance_fields_ui('i', mode_i, standalone=True)

    cdc_i = _chg_dis_constraints_ui('standalone')

    if st.button('开始独储优化', type='primary', use_container_width=True,
                 key='run_standalone'):
        body = {
            'dataset': _DS(sel_dataset),
            'project': f'{sel_dataset.replace(".xlsx","")}_独储_{cap_i}MWh',
            'sizing': {
                'dur': float(dur_i), 'DOD': float(DOD_i), 'K26': float(K26_i),
                'chg_eff': float(chg_eff_i), 'dis_eff': float(dis_eff_i),
                'capture': float(capture_i),  # GUI 可调, 默认 0.90
                'share':   1.00,              # 独储 share = 100% (无分成)
                **cdc_i,
                'cap_grid': [float(cap_i)],       # 支持 6.25 MWh 这类小数 (标准柜倍数)
                'phase2_range': 0,
                'lp_solver': solver_i,
                'misc_fee': float(misc_i),
                'capacity_revenue_yr': float(cap_rev_yr_yuan),
                'standalone_mode': True,  # 独储 tab 始终用真独储模型 (无 chg_c, 无 PV 上限, 杂费按充电度)
                'chg_price_dataset': chg_price_dataset_i,   # None=用主数据集
                'dis_price_dataset': dis_price_dataset_i,
            },
            'scenarios': _scenarios_request([scenario_i], threshold_i,
                                             block_curt=bool(block_curt_i), misc_fee=float(misc_i)),
            'finance': {'capex_targets': [8, 10, 15],
                        'engine': engine_i, 'mode': mode_i, **_fin_i},
        }
        r = api_post('/jobs', json_=body)
        if r.status_code in (200, 201):
            st.session_state['job_id'] = r.json()['job_id']
            st.session_state['mode'] = 'standalone'
            st.rerun()
        else:
            st.error(f'提交失败 ({r.status_code}): {r.text[:300]}')


# ══════════════════════════════════════════════════════════════
# Tab 4: 纯经评测算 (跳过 LP, 直接喂 finance_py)
# ══════════════════════════════════════════════════════════════
with tab_finance:
    st.markdown('### 纯经评测算')
    st.caption(
        '已知首年收益 F、容量、功率、循环次数，直接调财评算 NPV/IRR/PB。'
        '不跑 LP，秒级返回。适合做造价/边界条件敏感性。'
    )

    # ── 5 个核心输入 ──
    st.markdown('**核心参数 (LP 通常会算出来, 这里手填)**')
    f1, f2, f3, f4, f5 = st.columns(5)
    F_wan_f      = f1.number_input('首年收益 F (万元)', value=5000.0, step=100.0,
                                   format='%.1f', help='年化 F 折算收益')
    cap_mwh_f    = f2.number_input('储能容量 (MWh)',  value=240.0,  step=10.0,
                                   format='%.1f')
    p_mw_f       = f3.number_input('额定功率 (MW)',    value=60.0,   step=5.0,
                                   format='%.1f')
    cycles_f     = f4.number_input('年循环 (次)',       value=330.0,  step=10.0,
                                   format='%.0f',
                                   help='年放电量 ÷ (储能容量 × DOD × 放电效率)，与经评模板「年循环次数」同口径；'
                                        '驱动电池衰减（累计循环 ÷ 循环寿命）')
    _dur_f       = float(cap_mwh_f) / float(p_mw_f) if p_mw_f else 2.0
    K26_f        = f5.number_input('总造价 K26 (元/Wh)', value=_k26_default(_dur_f), step=0.01,
                                   format='%.4f', key=f'K26_f_{_dur_f:.3f}',
                                   help='默认按 容量÷功率 的时长取风控口径 (4h 0.80 / 2h 0.83, 其间线性)')
    capc_wan_f   = st.number_input('其中容量电价 (万元/年, 已含在 F 里)', value=0.0, step=10.0, format='%.1f',
                                   help='V3.4.2 把它从 F 里拆出来单列(不随衰减、不乘运营天数); 老模式忽略此项')

    # ── 边界条件 (14 个) ──
    with st.expander('老经评模板边界条件 (V3.4.2 一行用它自己的标准默认值)', expanded=False):
        st.markdown('**税率与折现**')
        bc1, bc2, bc3, bc4, bc5 = st.columns(5)
        it_f     = bc1.number_input('所得税率',       value=0.25,   step=0.01,
                                    format='%.4f', key='it_f')
        dr_f     = bc2.number_input('折现率',         value=0.06,   step=0.01,
                                    format='%.4f', key='dr_f')
        vm_f     = bc3.number_input('主设备增值税',   value=0.13,   step=0.01,
                                    format='%.4f', key='vm_f')
        vo_f     = bc4.number_input('运维增值税',     value=0.06,   step=0.01,
                                    format='%.4f', key='vo_f')
        sr_f     = bc5.number_input('税金及附加',     value=0.10,   step=0.01,
                                    format='%.4f', key='sr_f')

        st.markdown('**融资 + 运营**')
        bf1, bf2, bf3, bf4, bf5 = st.columns(5)
        lr_f     = bf1.number_input('融资比例',       value=0.80,   step=0.01,
                                    format='%.4f', key='lr_f')
        ly_f     = bf2.number_input('贷款年限',       value=10,     step=1,
                                    key='ly_f')
        lrate_f  = bf3.number_input('贷款利率',       value=0.05,   step=0.01,
                                    format='%.4f', key='lrate_f')
        cy_f     = bf4.number_input('建设期 (年)',    value=0.25,   step=0.05,
                                    format='%.2f', key='cy_f')
        aod_f    = bf5.number_input('年运营天数',     value=330.0,  step=5.0,
                                    format='%.0f', key='aod_f')

        st.markdown('**运维**')
        bo1, bo2, bo3, bo4 = st.columns(4)
        opt_f    = bo1.number_input('总运维 (元/Wh)', value=0.01,   step=0.001,
                                    format='%.4f', key='opt_f')
        opl_f    = bo2.number_input('人工 (元/Wh)',   value=0.014,  step=0.001,
                                    format='%.4f', key='opl_f')
        opg_f    = bo3.number_input('运维年增长',     value=0.01,   step=0.01,
                                    format='%.4f', key='opg_f')
        opi_f    = bo4.number_input('保险费率',       value=0.0015, step=0.0005,
                                    format='%.4f', key='opi_f')

    # ── 计算按钮: 一次跑 4 个模式 ──
    if st.button('计算 NPV/IRR/PB (V3.4.2 + 4 个老模式同时跑)',
                 type='primary', use_container_width=True):
        body_base = {
            'F_yr0':         float(F_wan_f) * 10000,         # 万元 → 元
            'cycles_per_yr': float(cycles_f),
            'cap_kwh':       float(cap_mwh_f) * 1000,        # MWh → kWh
            'p_kw':          float(p_mw_f) * 1000,           # MW  → kW
            'K26':           float(K26_f),
            'income_tax_rate':       float(it_f),
            'discount_rate':         float(dr_f),
            'vat_main':              float(vm_f),
            'vat_opex':              float(vo_f),
            'surcharge_rate':        float(sr_f),
            'loan_ratio':            float(lr_f),
            'loan_years':            int(ly_f),
            'loan_rate':             float(lrate_f),
            'construction_years':    float(cy_f),
            'annual_operating_days': float(aod_f),
            'opex_total_per_wh':     float(opt_f),
            'opex_labor_per_wh':     float(opl_f),
            'opex_growth':           float(opg_f),
            'opex_insurance_rate':   float(opi_f),
        }
        rows = []
        _core = ('F_yr0', 'cycles_per_yr', 'cap_kwh', 'p_kw', 'K26')
        with st.spinner('计算中...'):
            for mode in ('v342', '10y', '15y-NO', '15y-YES', '20y-YES'):
                body = (dict({k: body_base[k] for k in _core}, mode=mode, cap_comp_yuan=float(capc_wan_f) * 1e4)
                        if mode == 'v342' else dict(body_base, mode=mode))
                try:
                    r = api_post('/finance/quick', json_=body)
                    if r.status_code != 200:
                        st.error(f'{mode}: API {r.status_code} {r.text[:200]}')
                        continue
                    d = r.json()
                    pct = lambda x: f'{x*100:.2f}%' if x is not None else '—'
                    yr  = lambda x: f'{x:.2f}'    if x is not None else '—'
                    wan = lambda x: f'{x:,.0f}'          # 接口返回的 NPV 已是万元(之前又除了 1 万, 15,207 万显示成 2)
                    rows.append({
                        '模式':           _FIN_MODE_LABEL.get(mode, mode),
                        '全投资NPV(万元)': wan(d['NPV_quan_after']),
                        '全投资IRR':       pct(d['IRR_quan_after']),
                        '全投资回收期(年)': yr(d['PB_quan_after']),
                        '资本金NPV(万元)': wan(d['NPV_zibj_after']),
                        '资本金IRR':       pct(d['IRR_zibj_after']),
                        '资本金回收期(年)': yr(d['PB_zibj_after']),
                    })
                except Exception as e:
                    st.error(f'{mode}: 请求异常 {e}')

        if rows:
            st.markdown('#### 结果')
            st.dataframe(pd.DataFrame(rows), use_container_width=True,
                         hide_index=True)
            st.caption(
                'NPV: 净现值 (税后) · IRR: 内部收益率 (税后) · '
                '回收期: 累计现金流转正年份 (税后)。'
                ' V3.4.2 = 现行经评标准(20 年、第 11 年换直流侧, 回收期含建设期 0.5 年, 20.5 = 运营期内不回本);'
                ' 10y = 10 年, 15y-NO/YES = 15 年不/含换电池, 20y-YES = 20 年含换电池。'
            )


# ════════════════════════════════════════════════════════════════════
# Tab 5: 日内 MPC (15min 粒度滚动优化)
# ════════════════════════════════════════════════════════════════════
with tab_mpc:
    st.markdown('### 日内 MPC · 15min 滚动优化')
    st.caption(
        '储能日内套利场景: 每 15min 用最新 L1 预测重解充放计划。'
        '对比 Oracle (真值上限) / Day-Ahead (D-1 规划) / MPC (滚动重解) '
        '三种策略的实际收益达成率。'
    )

    # ── 模式选择 ──
    mpc_mode = st.radio(
        '策略模式',
        ['legacy_daily', 'pure_da', 'da_intraday', 'all_v2'],
        horizontal=True, key='mpc_mode',
        format_func=lambda m: {
            'legacy_daily': '老版 · 单 CSV 按日独立 (兼容)',
            'pure_da':      '纯日前 · D 看 D+1+D+2, 跨天 SoC',
            'da_intraday':  '日前 + 日内 · DA 骨架 + 8slot 预出清滚动',
            'all_v2':       '全套 v2 · 5 策略含 Oracle-Global',
        }[m],
        help='legacy_daily 走老路径 (每天独立 96 slot, soc 不跨天). '
             '其它 3 个走 v2 (跨天 SoC 严格传递, 日前 LP 看 192 slot D+1+D+2). '
             'da_intraday 用 8 slot 预出清前瞻覆盖近期价格. '
             'all_v2 跑全部 5 个策略含 Oracle-Global 上限.')

    # ── 样例 CSV 下载 (按模式给不同样例) ──
    _SAMPLES_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 'src', 'intraday_mpc', 'samples')
    if mpc_mode == 'legacy_daily':
        st.info('单 CSV 列名: `date, slot, price_pred, price_real, used_real_da, price_l1`. '
                '点下面按钮下载样例。')
        try:
            with open(os.path.join(_SAMPLES_DIR, 'sample_15min_l0l1.csv'), 'rb') as _f:
                st.download_button(
                    '下载样例 CSV (10 天 15min L0/L1)',
                    data=_f.read(), file_name='sample_15min_l0l1.csv',
                    mime='text/csv', key='mpc_sample_legacy')
        except Exception:
            st.caption('样例 CSV 不可用')
    else:
        st.info(
            'v2 模式需要 3 个 CSV (`real_prices` + `da_forecasts` + `intraday_forecasts`). '
            'SoC 跨天严格传递, 日前 LP horizon=192 slot (D+1+D+2). '
            '`decision_lag=3` 对应"40 分钟硬约束"(T 时点只改 T+3). '
            '点下面三个按钮下载样例 (5 天合成数据)。'
        )
        sb1, sb2, sb3 = st.columns(3)
        for col, fname, label in [
            (sb1, 'sample_real_prices.csv',      '样例 real_prices'),
            (sb2, 'sample_da_forecasts.csv',     '样例 da_forecasts'),
            (sb3, 'sample_intraday_forecasts.csv','样例 intraday_forecasts'),
        ]:
            try:
                with col, open(os.path.join(_SAMPLES_DIR, fname), 'rb') as _f:
                    st.download_button(label, data=_f.read(), file_name=fname,
                                        mime='text/csv', key=f'dl_{fname}')
            except Exception:
                with col: st.caption(f'{fname} 不可用')

    # ── 数据源 ──
    st.markdown('**数据源**')
    # 只列本数据空间内的 csv (原来还额外 listdir 了 data/ 根目录, 隔离后那是越权)
    _all_csvs = sorted({d['name'] for d in datasets if d['name'].endswith('.csv')})
    _csv_opts = ['(请选)'] + _all_csvs
    if mpc_mode == 'legacy_daily':
        mpc_csv = st.selectbox(
            '预测 CSV (从 data/ 目录选, 没有就先上传)',
            _csv_opts, key='mpc_csv')
        mpc_real_csv = mpc_da_csv = mpc_intraday_csv = None
    else:
        cc1, cc2, cc3 = st.columns(3)
        with cc1:
            _def_real = next((c for c in _all_csvs if 'real_prices' in c.lower()), '(请选)')
            mpc_real_csv = st.selectbox('real_prices.csv', _csv_opts,
                index=_csv_opts.index(_def_real) if _def_real in _csv_opts else 0,
                key='mpc_real')
        with cc2:
            _def_da = next((c for c in _all_csvs if 'da_forecasts' in c.lower()), '(请选)')
            mpc_da_csv = st.selectbox('da_forecasts.csv', _csv_opts,
                index=_csv_opts.index(_def_da) if _def_da in _csv_opts else 0,
                key='mpc_da')
        with cc3:
            _def_intra = next((c for c in _all_csvs if 'intraday' in c.lower()), '(无)')
            _intra_opts = ['(无)'] + _all_csvs
            mpc_intraday_csv = st.selectbox(
                'intraday_forecasts.csv' + (' (da_intraday 必选)' if mpc_mode == 'da_intraday' else ''),
                _intra_opts,
                index=_intra_opts.index(_def_intra) if _def_intra in _intra_opts else 0,
                key='mpc_intraday')
        mpc_csv = None
    mpc_unit = st.radio('价格单位', ['yuan_per_kwh', 'yuan_per_mwh'],
                          horizontal=True, key='mpc_unit',
                          format_func=lambda x: {'yuan_per_kwh':'元/kWh',
                                                  'yuan_per_mwh':'元/MWh'}[x])

    # ── 储能参数 ──
    st.markdown('**储能参数**')
    sc1, sc2, sc3, sc4, sc5 = st.columns(5)
    with sc1:
        mpc_cap_mwh = st.number_input('储能容量 (MWh)', value=200.0, step=10.0,
                                        format='%.1f', key='mpc_cap')
    with sc2:
        mpc_p_mw = st.number_input('额定功率 (MW)', value=50.0, step=5.0,
                                     format='%.1f', key='mpc_p')
    with sc3:
        mpc_dod = st.number_input('DOD', value=0.95, step=0.01,
                                    min_value=0.0, max_value=1.0,
                                    format='%.2f', key='mpc_dod')
    with sc4:
        mpc_chg_eff = st.number_input('充电效率', value=0.92, step=0.01,
                                        min_value=0.0, max_value=1.0,
                                        format='%.2f', key='mpc_chg')
    with sc5:
        mpc_dis_eff = st.number_input('放电效率', value=0.92, step=0.01,
                                        min_value=0.0, max_value=1.0,
                                        format='%.2f', key='mpc_dis')
    st.caption(f'→ 往返效率 η_rt = {mpc_chg_eff*mpc_dis_eff:.4f}, '
                f'功率持续时长 = {mpc_cap_mwh/mpc_p_mw:.2f} h')

    # ── MPC 参数 ──
    st.markdown('**MPC 参数**')
    if mpc_mode == 'legacy_daily':
        mc1, mc2, mc3 = st.columns(3)
        with mc1:
            mpc_lag = st.number_input('决策滞后 (slot)', value=3, min_value=0,
                                        max_value=8, step=1, key='mpc_lag',
                                        help='SCADA→BMS 链路延迟. 3 slot = 45 min')
        with mc2:
            mpc_strategies = st.multiselect(
                '策略对比', ['oracle','day_ahead','mpc'],
                default=['oracle','day_ahead','mpc'], key='mpc_strats')
        with mc3:
            mpc_date_range = st.text_input(
                '日期范围 (留空 = 全 CSV)', value='',
                key='mpc_dates',
                help='格式: 2026-01-01,2026-01-10. 留空回测整个 CSV')
        mpc_intraday_horizon = 8     # 老模式不用
    else:
        mc1, mc2, mc3 = st.columns(3)
        with mc1:
            mpc_lag = st.number_input(
                '决策滞后 lag (slot)', value=3, min_value=1, max_value=8, step=1,
                key='mpc_lag',
                help='T 时点只能改 T+lag. 3 slot = 45 min, 覆盖"40 min 硬约束"')
        with mc2:
            mpc_intraday_horizon = st.number_input(
                '日内预出清前瞻 (slot)', value=8, min_value=1, max_value=32, step=1,
                key='mpc_intra_h',
                help='每个 slot 重解时, 用最新预出清覆盖前 N slot, 之后回退到日前.'
                     ' N=8 (=2h) 对应"预出清提前 8 个点"的默认披露窗口')
        with mc3:
            mpc_date_range = st.text_input(
                '执行日期范围 (留空 = 自动)', value='', key='mpc_dates',
                help='格式: 2026-02-02,2026-02-05. 执行日 = D+1, '
                     '日前快照 = D = execution-1, 必须已在 da_forecasts 中')
        mpc_strategies = None        # v2 路径用 mode 决定 modes 集合

        # ── 光储一体模式 (Mode A 语义) + 价差门槛 ──
        pvc1, pvc2 = st.columns([2, 1])
        with pvc1:
            mpc_pv_storage = st.checkbox(
                '光储一体模式 (复刻主项目 Mode A 语义)',
                value=False, key='mpc_pv_storage',
                help='True = LP 启用: chg_c 弃电免费充 + 弃电时段禁放 + daily_one_cycle=False + '
                     'inject_cap=1.1×max(实发). real_prices.csv 需含 curt_kw / pv_actual_kw / '
                     'dis_price (含 -1 禁放标记) 列才能生效.')
        with pvc2:
            mpc_threshold = st.number_input(
                '价差门槛 (元/kWh)', value=0.0, min_value=0.0, max_value=2.0,
                step=0.05, format='%.2f', key='mpc_threshold',
                help='LP 选 chg_n>0 ⇔ η_rt×放电价 − 节点价 > 门槛. '
                     '主项目 A 情景=0, B 情景=0.20. 弃电免费充 chg_c 不受门槛约束.')
        mpc_curt_threshold = st.number_input(
            '弃电价差下限 (元/kWh)', value=0.0, min_value=0.0, max_value=2.0,
            step=0.05, format='%.2f', key='mpc_curt_threshold',
            help='给弃电免费充 chg_c 加门槛: 仅当 η_rt×放电价 ≥ 此值才充弃电. '
                 '0=无门槛(老行为). 仅光储一体模式有效.')

    # ── 提交按钮 ──
    st.markdown('---')
    if st.button('开始 MPC 回测', type='primary', use_container_width=True,
                  key='mpc_submit'):
        # 入参校验
        ok, err = True, None
        if mpc_mode == 'legacy_daily':
            if not mpc_csv or mpc_csv == '(请选)':
                ok, err = False, '请先选 / 上传一个预测 CSV'
            elif not mpc_strategies:
                ok, err = False, '至少选 1 个策略'
        else:
            if not mpc_real_csv or mpc_real_csv == '(请选)':
                ok, err = False, '请选 real_prices CSV'
            elif not mpc_da_csv or mpc_da_csv == '(请选)':
                ok, err = False, '请选 da_forecasts CSV'
            elif mpc_mode == 'da_intraday' and \
                    (not mpc_intraday_csv or mpc_intraday_csv == '(无)'):
                ok, err = False, 'da_intraday 模式必须选 intraday_forecasts CSV'

        if not ok:
            st.error(err)
        else:
            body = {
                'mode':       mpc_mode,
                'price_unit': mpc_unit,
                'storage_params': {
                    'cap_kwh':    float(mpc_cap_mwh) * 1000,
                    'p_rated_kw': float(mpc_p_mw)    * 1000,
                    'DOD':        float(mpc_dod),
                    'CHG_EFF':    float(mpc_chg_eff),
                    'DIS_EFF':    float(mpc_dis_eff),
                    'dt_hours':   0.25,
                },
                'decision_lag': int(mpc_lag),
                'intraday_horizon_slots': int(mpc_intraday_horizon),
            }
            if mpc_mode == 'legacy_daily':
                body['predictions_csv'] = _DS(mpc_csv)
                body['strategies']      = list(mpc_strategies)
            else:
                body['real_prices_csv']  = _DS(mpc_real_csv)
                body['da_forecasts_csv'] = _DS(mpc_da_csv)
                # 光储一体模式标志 (默认 False, 不影响老 v2 调用方)
                if 'mpc_pv_storage' in st.session_state and st.session_state['mpc_pv_storage']:
                    body['pv_storage_integrated'] = True
                # 价差门槛 (默认 0 = A 情景; 0.2 = B 情景)
                body['storage_params']['threshold'] = float(mpc_threshold)
                body['storage_params']['curt_threshold'] = float(mpc_curt_threshold)
                if mpc_intraday_csv and mpc_intraday_csv != '(无)':
                    body['intraday_forecasts_csv'] = _DS(mpc_intraday_csv)

            if mpc_date_range.strip():
                parts = [p.strip() for p in mpc_date_range.replace('，', ',').split(',')]   # 容忍中文逗号
                if len(parts) >= 1 and parts[0]: body['start_date'] = parts[0]
                if len(parts) >= 2 and parts[1]: body['end_date']   = parts[1]

            with st.spinner('提交中...'):
                r = api_post('/mpc/backtest', json_=body)
            if r.status_code in (200, 201):
                d = r.json()
                st.success(f'已提交  job_id = `{d["job_id"]}`  '
                            + ('(几秒~几十秒)' if mpc_mode != 'legacy_daily'
                                else '(10 天约 15s, 每多 10 天 +15s)'))
                st.session_state['job_id'] = d['job_id']
                st.session_state['mode']   = 'mpc_backtest'
                st.rerun()
            else:
                st.error(f'提交失败 ({r.status_code}): {r.text[:500]}')


st.divider()

# ════════════════════════════════════════════════════════════
# 结果展示函数 (供下方任务面板复用)
# ════════════════════════════════════════════════════════════
def _show_scenario(sv, jid, sk, mode):
    for w in sv.get('warnings', []):
        if w['level'] == 'critical':
            st.error(f'**{w["msg"]}**')
        else:
            st.warning(f'{w["msg"]}')

    bq = sv['best_q']

    def _fmt(v, spec, suffix=''):
        """容错: None / NaN → '—'"""
        if v is None:
            return '—'
        try:
            return f'{v:{spec}}{suffix}'
        except (TypeError, ValueError):
            return '—'

    cA, cB, cC, cD = st.columns(4)
    cA.metric('最优 cap' if mode == 'grid' else '配置 cap',
              _fmt(bq.get("cap(MWh)"), '.0f', ' MWh'))
    cB.metric('NPV 全投', _fmt(bq.get("全投资NPV(万元)"), '.1f', ' 万'))
    cC.metric('IRR',      _fmt(bq.get("全投资IRR(%)"),    '.2f', '%'))
    cD.metric('回收期',   _fmt(bq.get("全投资回收期(年)"),'.2f', ' 年'))

    extra = []
    if mode == 'grid':
        pq = sv.get('plateau_q') or {}
        if pq.get('lo') is not None:
            extra.append(f'95% 平台期: [{pq["lo"]}, {pq["hi"]}] MWh')
    f_yuan = bq.get('F_折算收益(元)')
    if f_yuan is not None:
        extra.append(f'F 折算收益: {f_yuan/1e4:.1f} 万')
    extra.append(f'CAPEX: {_fmt(bq.get("CAPEX(万元)"), ".0f", " 万")}')
    extra.append(f'年循环: {_fmt(bq.get("年循环"), ".1f")}')
    cr = bq.get('弃电消纳率')
    if cr is not None:
        extra.append(f'弃电消纳率: {cr:.1%}')
    st.caption(' · '.join(extra))

    cb = sv.get('capex_back', {}).get('best_q', {})
    if cb:
        st.markdown('**8/10/15 年回本造价上限 (元/Wh)**')
        cs1, cs2, cs3 = st.columns(3)
        cs1.metric('8 年',  f'{cb.get("8y") or "—"}')
        cs2.metric('10 年', f'{cb.get("10y") or "—"}')
        cs3.metric('15 年', f'{cb.get("15y") or "—"}')

    if mode == 'grid':
        scan_df = pd.DataFrame(sv['scan'])
        show_cols = ['cap(MWh)', 'CAPEX(万元)', 'F_折算收益(元)',
                     '全投资NPV(万元)', '全投资IRR(%)', '全投资回收期(年)',
                     '资本金NPV(万元)', '资本金IRR(%)', '资本金回收期(年)']
        show_cols = [c for c in show_cols if c in scan_df.columns]
        st.dataframe(scan_df[show_cols], use_container_width=True, height=320)

    _pvi = sv.get('pv_integrated')
    if _pvi:
        st.markdown('---\n**光储一体投资**（光伏经评 + 储能，上面是储能自身口径）')
        if (_pvi.get('settings') or {}).get('storage_mode') == 'custom25_y13_dc':
            st.info('本区一体及储能增量指标采用25年、第13个运营年换整个直流侧；上方原储能单体指标及原造价反求仍为20年口径。')
        _po, _bi = _pvi.get('pv_only') or {}, _pvi.get('best')
        _p = lambda v: '—' if v is None else f'{v * 100:.2f}%'
        _w = lambda v: '—' if v is None else f'{v:,.0f} 万'
        p1, p2, p3, p4 = st.columns(4)
        p1.metric('推荐储能', f"{_pvi.get('best_cap_mwh', 0):g} MWh" if _bi else '不配储')
        p2.metric('一体 全投资IRR(税后)', _p((_bi or _po).get('IRR_after')),
                  delta=(f"{((_bi or _po).get('IRR_after', 0) - _po.get('IRR_after', 0)) * 100:+.2f} pt" if _bi else None))
        p3.metric('一体 NPV 税后6%', _w((_bi or _po).get('NPV_after')),
                  delta=(f"{(_bi['NPV_after'] - _po['NPV_after']):+,.0f} 万" if _bi else None))
        p4.metric('纯光伏 IRR(税后) / LCOE', f"{_p(_po.get('IRR_after'))} / {(_po.get('LCOE') or 0):.4f}")
        _bl = _pvi.get('pv_baseline') or {}
        st.caption(f"光伏首年上网 {(_bl.get('gen_mwh') or 0):,.0f} MWh · 弃电率 {(_bl.get('curt_rate') or 0) * 100:.2f}% · "
                   f"现货捕获价 {(_bl.get('capture_price') or 0):.4f} 元/kWh · 机制补差 {(_pvi.get('premium_per_kwh') or 0):.4f} 元/kWh"
                   f"（储能{'也拿' if (_pvi.get('settings') or {}).get('mech_to_storage') else '不拿'}） · "
                   f"机制 {(_pvi.get('settings') or {}).get('mech_years', '—')} 年，期满后收入 × "
                   f"{(_pvi.get('settings') or {}).get('post_mech_factor', 1.0):g} · "
                   '推荐 = 光储一体项目投资税后 NPV(6%) 最高')
        _sdf = pd.DataFrame(sv['scan'])
        _pc = ['cap(MWh)', 'F_折算收益(元)', '年循环', '储能增量IRR税后(%)', '储能增量NPV税后(万元)',
               '光储一体全投资IRR税后(%)', '光储一体全投资NPV税后(万元)', '光储一体资本金IRR(%)', '6%最低机制电价(元/kWh)']
        _pc = [c for c in _pc if c in _sdf.columns]
        if len(_sdf) > 1:
            st.line_chart(_sdf.set_index('cap(MWh)')[['光储一体全投资NPV税后(万元)']])
        st.dataframe(_sdf[_pc], use_container_width=True, hide_index=True)
        _q = _pvi.get('quote')
        if _q and _q.get('rows'):
            _qb = next((r for r in _q['rows'] if r.get('is_base')), None)
            st.markdown('**前线报价速查**（各造价下 6% 最低机制电价与推荐配储）')
            if _qb and _qb.get('quote') is not None:
                st.caption(f"基准造价最低机制报价 **{_qb['quote']:.4f} 元/kWh**（储能 {_qb['cap']:g} MWh，"
                           f"该报价下全投资税后 IRR {_p(_qb.get('irr_q'))}；按基准机制电价 {float((_pvi.get('settings') or {}).get('mech_price', 0) or 0):.4f}"
                           f" 元/kWh 测算 IRR {_p(_qb.get('irr_base'))}）"
                           + ('；储能补差按当前调度线性折算（近似）' if _q.get('approx_storage_mech') else ''))
            _qt = pd.DataFrame([{
                '光伏单价(元/W)': r['pv_cost'], '储能单价(元/Wh)': r['st_cost'],
                '光伏总造价(万元)': round(r['pv_total_wan']),
                '储能总造价(万元)': None if r.get('st_total_wan') is None else round(r['st_total_wan']),
                '最低机制报价(元/kWh)': r.get('quote'),
                '推荐储能 MW/MWh': '—' if r.get('cap') is None else f"{r['p_mw']:g} / {r['cap']:g}",
                '最低报价时IRR税后': _p(r.get('irr_q')), '基准报价时IRR税后': _p(r.get('irr_base')),
                '基准': '★' if r.get('is_base') else ''} for r in _q['rows']])
            st.dataframe(_qt, use_container_width=True, hide_index=True)
        _rep = _pvi.get('report')
        if _rep:
            _rr = api_get(f'/jobs/{jid}/files/{_rep}')
            if _rr.status_code == 200:
                st.download_button(f'下载 {_rep}', _rr.content, file_name=_rep,
                                   mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                                   key=f'dlr_{jid}_{sk}', use_container_width=True)

    if sv.get('file'):
        fname = sv['file']
        rfile = api_get(f'/jobs/{jid}/files/{fname}')
        if rfile.status_code == 200:
            st.download_button(
                f'下载 {fname}', rfile.content,
                file_name=fname,
                mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                key=f'dl_{jid}_{sk}',
                use_container_width=True)


# ════════════════════════════════════════════════════════════
# 任务状态 / 结果
# ════════════════════════════════════════════════════════════
if 'job_id' in st.session_state:
    jid = st.session_state['job_id']
    mode = st.session_state.get('mode', 'grid')
    try:
        rec = api_get(f'/jobs/{jid}').json()
    except Exception as e:
        st.error(f'状态查询失败: {e}'); st.stop()

    status = rec.get('status', 'unknown')
    progress = rec.get('progress') or {}
    stage = progress.get('stage', '')
    sc_run = progress.get('scenario', '')

    _MODE_LABEL = {
        'grid': '网格扫描', 'single': '单点优化', 'standalone': '独立储能',
        'green_direct': '绿电直连定容', 'green_direct_quote': '一口价反求',
        'mpc_backtest': '日内 MPC 回测', 'kaohe': '考核模拟定容',
    }
    _STATUS_LABEL = {
        'queued': '排队中', 'running': '运行中', 'done': '已完成',
        'error': '错误', 'cancelled': '已取消',
    }
    title_mode = _MODE_LABEL.get(mode, mode)
    status_zh  = _STATUS_LABEL.get(status, status)
    cL, cR = st.columns([5, 1])
    cL.markdown(f'### {title_mode}任务 `{jid}` · {status_zh}')
    if cR.button('清空当前任务', key='clr'):
        st.session_state.pop('job_id', None)
        st.session_state.pop('mode', None)
        st.rerun()

    # ── 详细日志面板 (所有 tab 通用, 绿电直连默认展开) ──
    _is_green = mode in ('green_direct', 'green_direct_quote')
    _is_done  = status in ('done', 'error', 'cancelled')
    with st.expander(
        '详细日志 (子进程 stdout, 含 LP 求解过程)',
        expanded=_is_green or status == 'error',
    ):
        # 自动刷新选项
        _auto = st.checkbox(
            '自动滚动 (运行中每 3 秒拉一次)',
            value=(status == 'running'),
            key=f'log_auto_{jid}',
            help='运行中刷新最新日志; 完成后取消勾选避免多余请求。')
        try:
            _log_resp = api_get(f'/jobs/{jid}/log').json()
            _log_text = _log_resp.get('log', '')
        except Exception as _e:
            _log_text = f'[拉取日志失败: {_e}]'
        # 显示末尾 200 行 + 总长信息
        _lines = _log_text.splitlines()
        _shown = '\n'.join(_lines[-200:]) if len(_lines) > 200 else _log_text
        _info  = f'共 {len(_lines)} 行 · {len(_log_text)/1024:.1f} KB'
        if len(_lines) > 200:
            _info += ' (仅显示末尾 200 行)'
        st.caption(_info)
        st.code(_shown or '(暂无输出)', language='log', line_numbers=False)
        # 下载完整 log
        st.download_button(
            '下载完整日志 (.log)', data=_log_text.encode('utf-8'),
            file_name=f'job_{jid}.log', mime='text/plain',
            key=f'dl_log_{jid}')

    if status == 'queued':
        st.info('排队中…')
        time.sleep(2); st.rerun()

    elif status == 'running':
        bar_value = {
            'boot': 5, 'data_loaded': 10,
            'scenario_start': 15, 'lp_scan': 25,
            'phase2_round': 45, 'npv_batch': 65,
            'capex_back': 85, 'gen_log': 95, 'scenario_done': 100,
        }.get(stage, 0)
        _STAGE_ZH = {
            'boot': '启动', 'data_loaded': '数据加载完成',
            'scenario_start': '情景开始', 'lp_scan': '线性规划扫描',
            'phase2_round': '精扫迭代', 'npv_batch': '财评批量计算',
            'capex_back': '造价反求', 'gen_log': '日志生成',
            'scenario_done': '情景完成',
            'sizing_start': '定容启动', 'quote_back_prep': '反求准备',
            'quote_back_iter': '反求迭代',
        }
        stage_zh = _STAGE_ZH.get(stage, stage or '初始化')
        st.progress(bar_value / 100, text=f'阶段: {stage_zh} · 情景 {sc_run or "-"}')
        if stage == 'phase2_round':
            st.caption(f"精扫第 {progress.get('round')} 轮 · 中心 {progress.get('center')} · 新增 {len(progress.get('new_caps', []))} 点")
        time.sleep(3); st.rerun()

    elif status == 'error':
        st.error(f'错误:\n```\n{rec.get("error", "")[:1500]}\n```')

    elif status == 'cancelled':
        st.warning('已取消')

    elif status == 'done':
        # 用时
        try:
            t0 = datetime.datetime.fromisoformat(rec['started_at'].replace('Z','+00:00'))
            t1 = datetime.datetime.fromisoformat(rec['ended_at'].replace('Z','+00:00'))
            dur_s_str = f' (用时 {(t1-t0).total_seconds():.0f}s)'
        except Exception:
            dur_s_str = ''
        st.success(f'完成{dur_s_str}')

        try:
            result = api_get(f'/jobs/{jid}/result').json()
        except Exception as e:
            st.error(f'拉结果失败: {e}'); st.stop()
        _res_ds = ((result or {}).get('dataset') or {}).get('name') if isinstance((result or {}).get('dataset'), dict) else None
        if _res_ds and globals().get('_st_dir'):
            _rs = _dyw_caption(_dyw_source(os.path.join(_st_dir, os.path.basename(_res_ds))))
            if _rs:
                st.caption(_rs)

        # ── 考核模拟定容: summary + A/B/C 三张定容表 + xlsx 下载 ──
        if mode == 'kaohe':
            # 增量数据未匹配告警: 部分行没对上会静默退回 t-2 代理曲线, 口径已变, 必须显式提示
            _ms = (result or {}).get('merge_stat') or {}
            if _ms and float(_ms.get('unmatched_ratio') or 0) > 0:
                _um = _ms.get('unmatched') or {}
                _txt = '、'.join(f'{k} {v} 行' for k, v in _um.items() if v)
                st.warning(f'增量数据有 {float(_ms["unmatched_ratio"])*100:.1f}% 的行未匹配到主数据'
                           f'（{_txt}，共 {_ms.get("rows")} 行）。未匹配部分已退回 t−2 超短期代理曲线，'
                           f'与你上传的计划曲线口径不同——请核对增量表的「日期/时」是否覆盖整个数据区间。')
            _ic = (result or {}).get('input_check') or {}
            for _d in _ic.get('findings') or []:
                _t = f"【输入校核】**{_d['title']}**：{_d['detail']}" + (f"  \n→ {_d['hint']}" if _d.get('hint') else '')
                if _d['level'] == 'error':
                    st.error(_t)
                elif _d['level'] == 'warning':
                    st.warning(_t)
            _render_input_check_details(_ic)
            _sm = (result or {}).get('summary') or {}
            if not _sm and not (result or {}).get('A表'):
                # dispatch 模式: 无定容表, 只有调度底稿
                st.info('考核模拟 · 单点调度已完成。逐槽合功率越界与限电时段放电自检结果见下方详细日志。')
            if _sm:
                st.markdown('#### 最优点')
                m1, m2, m3, m4 = st.columns(4)
                m1.metric('容量 / 功率',
                          f"{_sm.get('最优容量(MWh)')} MWh / {_sm.get('最优功率(MW)')} MW",
                          f"{_sm.get('时长(h)')} h")
                m2.metric('总造价', f"{_sm.get('总造价(万元)')} 万元")
                m3.metric('全投资 NPV', f"{_sm.get('全投资NPV(万元)')} 万元",
                          f"IRR {_sm.get('全投资IRR(%)')}%")
                m4.metric('全投资回收期', f"{_sm.get('全投资回收期(年)')} 年")
                st.caption(f"求解器 {_sm.get('求解器')}（口径钉死，不可改） · "
                           f"运行窗口 {_sm.get('窗口数')} 个"
                           + (f" · 调度口径 {_sm.get('调度口径')} · 计划曲线考核结算系数 {_sm.get('计划曲线考核结算系数')}"
                              f" · 减免捕获率 {_sm.get('减免捕获率')} · {_sm.get('时间粒度(min)')}min 数据"
                              if _sm.get('调度口径') else ''))
            for _tk, _tl in (('A表', 'A  主表 · 固定时长 · 计列合规成本'),
                             ('B表', 'B  固定功率 · 各时长'),
                             ('C表', 'C  对照 · 不计合规成本')):
                _rows = (result or {}).get(_tk)
                if isinstance(_rows, list) and _rows:
                    st.markdown(f'**{_tl}**')
                    st.dataframe(pd.DataFrame(_rows), use_container_width=True, hide_index=True)
            st.caption('「平台期」= NPV ≥ 95% 峰值；平台内选点对 NPV 影响 <5%，'
                       '可按设备规格 / 并网批复 / PCS 型号另择，不必死守峰值点。')
            for _fn in (rec.get('files') or []):
                if not str(_fn).endswith('.xlsx'):
                    continue
                try:
                    _rf = api_get(f'/jobs/{jid}/files/{_fn}')
                    st.download_button(f'下载 {_fn}', data=_rf.content, file_name=_fn,
                                       key=f'kh_dl_{jid}_{_fn}',
                                       mime='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
                except Exception as _e:
                    st.caption(f'({_fn} 下载失败: {_e})')

        # ── 绿电直连定容: 不同的 result 结构 (mode_a / mode_b) ──
        elif mode == 'green_direct':
            st.markdown(f'#### 项目: {result.get("project", "")}')

            # 业主自投 表
            if result.get('mode_a'):
                st.markdown('**业主自投**')
                rows = []
                for r in result['mode_a']:
                    bd = r.get('_price_bd', {}) or {}
                    rows.append({
                        '方案': r.get('_label', ''),
                        '光伏(MWp)': round(r.get('光伏容量(kW)', 0)/1000, 2),
                        '储能(MWh)': round(r.get('储能容量(kWh)', 0)/1000, 2),
                        '风电(MW)':  round(r.get('风电容量(kW)', 0)/1000, 2),
                        '总投资(万)': round(r.get('总投资(万元)', 0), 0),
                        '年现金流(万)': round(r.get('年运营现金流(万元)', 0), 1),
                        'LCOE(元/kWh)':       r.get('_lcoe'),
                        '用户综合电价(元/kWh)': bd.get('p_comprehensive'),
                        'IRR(%)':            r.get('_irr_pct'),
                        '回收期(年)':         r.get('_payback'),
                        '消纳率(%)': r.get('消纳率(%)'),
                        '弃光率(%)': r.get('弃光率(%)'),
                    })
                st.dataframe(pd.DataFrame(rows), use_container_width=True,
                              hide_index=True)

            # 售电合同 表
            if result.get('mode_b'):
                st.markdown('**售电合同 (4 合同 × 方案)**')
                rows = []
                for r in result['mode_b']:
                    bd = r.get('_price_bd', {}) or {}
                    rows.append({
                        '合同': r.get('_contract', ''),
                        '方案': r.get('_label', ''),
                        '合同均价': r.get('_p_sell_mean'),
                        '光伏(MWp)': round(r.get('光伏容量(kW)', 0)/1000, 2),
                        '储能(MWh)': round(r.get('储能容量(kWh)', 0)/1000, 2),
                        '总投资(万)': round(r.get('总投资(万元)', 0), 0),
                        '年现金流(万)': round(r.get('年运营现金流(万元)', 0), 1),
                        '用户综合电价(元/kWh)': bd.get('p_comprehensive'),
                        'IRR(%)':            r.get('_irr_pct'),
                        '回收期(年)':         r.get('_payback'),
                        '消纳率(%)': r.get('消纳率(%)'),
                    })
                st.dataframe(pd.DataFrame(rows), use_container_width=True,
                              hide_index=True)

            # ── Phase 5: 4 模式经评 (finance_py, 与 Excel 0 误差对齐) ──
            _has_4m = any('_finance_4mode' in r
                          for r in (result.get('mode_a', []) +
                                    result.get('mode_b', [])))
            if _has_4m:
                with st.expander('4 模式 finance_py 经评 (NPV/IRR/PB, '
                                  '与 Excel 模板 0 误差)', expanded=False):
                    rows = []
                    for src_label, items in (('A 自投', result.get('mode_a', [])),
                                              ('B 售电', result.get('mode_b', []))):
                        for r in items:
                            fm = r.get('_finance_4mode') or {}
                            for m, v in fm.items():
                                if 'error' in v:
                                    continue
                                rows.append({
                                    '来源': src_label,
                                    '方案': r.get('_label', ''),
                                    '合同': r.get('_contract', ''),
                                    '模式': m,
                                    'NPV全投后(万)': round(v.get('NPV_quan_after') or 0, 1),
                                    'IRR全投后':     f'{(v.get("IRR_quan_after") or 0)*100:.2f}%' if v.get('IRR_quan_after') is not None else '—',
                                    'PB全投后(年)':  round(v.get('PB_quan_after') or 0, 2) if v.get('PB_quan_after') is not None else None,
                                    'NPV资本金后(万)': round(v.get('NPV_zibj_after') or 0, 1),
                                    'IRR资本金后':     f'{(v.get("IRR_zibj_after") or 0)*100:.2f}%' if v.get('IRR_zibj_after') is not None else '—',
                                    'PB资本金后(年)':  round(v.get('PB_zibj_after') or 0, 2) if v.get('PB_zibj_after') is not None else None,
                                })
                    if rows:
                        st.dataframe(pd.DataFrame(rows), use_container_width=True,
                                      hide_index=True)
                    st.caption('finance_py 用了完整税务+折现+融资, 结果通常比 LP 简单 IRR 更保守。'
                                'CAPEX 通过 total_capex_wan_override 路径传入, 自动覆盖 K26×cap 推导。')

            # 文件下载: xlsx/html/json + 小时日志 csv
            _all_files  = rec.get('files') or []
            _csv_files  = [f for f in _all_files if f.endswith('.csv')]
            _main_files = [f for f in _all_files if not f.endswith('.csv')]

            # 主产物
            for fname in _main_files:
                with st.spinner(f'拉 {fname} ...'):
                    rfile = api_get(f'/jobs/{jid}/files/{fname}')
                if rfile.status_code != 200:
                    st.error(f'{fname}: HTTP {rfile.status_code}')
                    continue
                if fname.endswith('.html'):
                    with st.expander(f'{fname} (内嵌预览)', expanded=False):
                        st.components.v1.html(rfile.text, height=700, scrolling=True)
                st.download_button(
                    f'下载 {fname}', data=rfile.content, file_name=fname,
                    mime=rfile.headers.get('content-type', 'application/octet-stream'),
                    key=f'gd_dl_{fname}')

            # 小时级调度日志 (每个方案一个 csv)
            if _csv_files:
                with st.expander(f'小时级调度日志 ({len(_csv_files)} 个方案, '
                                  '类似光储一体的逐时充放/SOC/电价/收益)',
                                  expanded=True):
                    st.caption(
                        '每个方案 8760 行小时数据, 含 16 列: '
                        '负荷/绿电直供/风光出力/弃风弃光/电网买卖/储能充放/SOC/逐时收益. '
                        '可下载 csv 后用 Excel 透视分析, 或下面快速预览前几行 + 关键统计.')
                    for fname in _csv_files:
                        # display name = 去掉 hourly_logs/ 前缀
                        _short = fname.replace('hourly_logs/', '')
                        with st.spinner(f'拉 {_short} ...'):
                            rfile = api_get(f'/jobs/{jid}/files/{fname}')
                        if rfile.status_code != 200:
                            st.error(f'{_short}: HTTP {rfile.status_code}')
                            continue
                        try:
                            import io as _io
                            df_h = pd.read_csv(_io.BytesIO(rfile.content),
                                                index_col=0, parse_dates=[0])
                        except Exception as _e:
                            df_h = None
                        st.markdown(f'**{_short}**')
                        ch1, ch2 = st.columns([3, 1])
                        with ch2:
                            st.download_button(
                                f'下载 csv', data=rfile.content,
                                file_name=_short.split('/')[-1], mime='text/csv',
                                key=f'gd_csv_{fname}',
                                use_container_width=True)
                        if df_h is not None:
                            with ch1:
                                # 关键统计
                                kpis = {}
                                for c in ('储能充电(kW)', '储能放电(kW)',
                                          '电网买电(kW)', '电网卖电(kW)', '绿电直供(kW)'):
                                    if c in df_h:
                                        kpis[c.replace('(kW)', '(万kWh/年)')] = \
                                            round(df_h[c].sum() / 1e4, 1)
                                st.write({'年度统计': kpis})
                            # 头 24 小时预览
                            st.dataframe(df_h.head(24), use_container_width=True,
                                         height=240)
                            # SOC 折线 (前 168 小时 = 一周)
                            if '电池SOC(kWh)' in df_h:
                                st.line_chart(df_h[['电池SOC(kWh)']].head(168),
                                                height=180)

        # ── 绿电直连 · 一口价反求 ──
        elif mode == 'green_direct_quote':
            st.markdown(f'#### 一口价反求结果')
            if not result.get('ok'):
                st.error(f'反求失败: {result.get("error", "未知")}')
            else:
                mA, mB, mC, mD = st.columns(4)
                mA.metric('最优一口价 (元/kWh)',
                          f'{result["optimal_p_sell"]:.4f}')
                mB.metric('达成 IRR (%)',
                          f'{result["achieved_irr_pct"]:.2f}')
                if result.get('achieved_user_price') is not None:
                    mC.metric('用户综合电价 (元/kWh)',
                              f'{result["achieved_user_price"]:.4f}')
                mD.metric('迭代次数', f'{len(result.get("iters", []))}')
                _badge = '严格满足' if result.get('feasible') else '最接近 (未严格收敛)'
                st.caption(f'{_badge}  · 总耗时 {result.get("total_secs",0)} 秒  · 模式: {result.get("mode")}')

                st.markdown('**对应装机**')
                ic1, ic2, ic3 = st.columns(3)
                ic1.metric('光伏 (MWp)', f'{result.get("pv_mwp",0):.2f}')
                ic2.metric('储能 (MWh)', f'{result.get("batt_mwh",0):.2f}')
                ic3.metric('风电 (MW)',   f'{result.get("wind_mw",0):.2f}')

                st.markdown('**二分搜索过程**')
                iters = result.get('iters', [])
                if iters:
                    df_it = pd.DataFrame(iters)
                    if 'p_sell' in df_it and 'irr_pct' in df_it:
                        st.line_chart(df_it.set_index('iter')[['p_sell', 'irr_pct']],
                                       height=240)
                    st.dataframe(df_it, use_container_width=True, hide_index=True)

            # 反求的下载: iters xlsx
            for fname in rec.get('files') or []:
                with st.spinner(f'拉 {fname} ...'):
                    rfile = api_get(f'/jobs/{jid}/files/{fname}')
                if rfile.status_code == 200:
                    st.download_button(
                        f'下载 {fname}', data=rfile.content, file_name=fname,
                        mime=rfile.headers.get('content-type', 'application/octet-stream'),
                        key=f'qb_dl_{fname}')

        # ── 日内 MPC 回测 ──
        elif mode == 'mpc_backtest':
            st.markdown(f'#### MPC 回测结果')
            period = result.get('period', {})
            st.caption(f'期间 {period.get("start","?")} ~ {period.get("end","?")}  '
                        f'({period.get("n_days","?")} 天)  '
                        f'耗时 {result.get("elapsed_seconds","?")} s')

            # 总收益 + 达成率
            totals = result.get('totals', {})
            rows = []
            for k in ('oracle','day_ahead','mpc'):
                v = totals.get(k)
                if not v: continue
                rows.append({
                    '策略': {'oracle':'Oracle (上限)',
                              'day_ahead':'Day-Ahead (D-1)',
                              'mpc':'MPC'}[k],
                    '总收益 (元)': round(v.get('revenue_yuan', 0), 0),
                    '达成率 (%)':  v.get('realization_pct'),
                })
            if rows:
                st.markdown('**收益对比**')
                st.dataframe(pd.DataFrame(rows), use_container_width=True,
                              hide_index=True)

            uplift = result.get('mpc_uplift_vs_dayahead')
            if uplift:
                u1, u2, u3 = st.columns(3)
                u1.metric('MPC vs DA 增量 (元)',
                           f'{uplift.get("revenue_yuan", 0):,.0f}')
                u2.metric('MPC vs DA (pp)',
                           f'{uplift.get("pct_points", 0):+.2f}')
                u3.metric('MPC 更优天数',
                           f'{uplift.get("mpc_better_days", 0)} / {uplift.get("total_days", 0)}')

            # 按月明细
            by_month = result.get('by_month', [])
            if by_month:
                with st.expander('按月明细', expanded=False):
                    st.dataframe(pd.DataFrame(by_month),
                                  use_container_width=True, hide_index=True)

            # 合规性
            cstr = result.get('constraints', {})
            if cstr:
                st.caption(
                    f'合规性: MPC 最大循环超额 {cstr.get("mpc_max_cycle_excess_kwh",0):.2f} kWh '
                    f'/ 超额天数 {cstr.get("mpc_days_with_excess",0)}'
                )

            # 文件下载 (backtest_detail.csv)
            for fname in rec.get('files') or []:
                with st.spinner(f'拉 {fname}...'):
                    rfile = api_get(f'/jobs/{jid}/files/{fname}')
                if rfile.status_code == 200:
                    st.download_button(
                        f'下载 {fname}', data=rfile.content, file_name=fname,
                        mime=rfile.headers.get('content-type', 'text/csv'),
                        key=f'mpc_dl_{fname}')

        # ── 其它老 mode (grid/single/standalone) ──
        else:
            for sk, sv in result['scenarios'].items():
                if mode == 'single':
                    st.markdown(f'#### 情景 {sk} · {sv["name"]}')
                    _show_scenario(sv, jid, sk, mode)
                else:
                    with st.expander(f'情景 {sk} · {sv["name"]}', expanded=True):
                        _show_scenario(sv, jid, sk, mode)


# ════════════════════════════════════════════════════════════
# 历史任务
# ════════════════════════════════════════════════════════════
_hist_email = _login_email()
with st.expander('历史任务 (近 20 条 · 仅本账号)' if _hist_email else '历史任务 (近 20 条 · 仅本浏览器 session)'):
    if _hist_email:
        st.caption(f'当前账号: `{_hist_email}`　（换标签页/刷新/换设备都能看到自己的历史任务，也只看得到自己的）'
                   '　·　任务产物保留 **14 天**，上传数据保留 **30 天**，过期自动清理')
    else:
        st.caption(f'本浏览器 session 标识: `{_client_id()[:8]}…` '
                   '(未登录，每次清缓存/换浏览器都会换一个新 ID，老任务看不到)　·　'
                   '任务产物保留 **14 天**，上传数据保留 **30 天**，过期自动清理')
    try:
        # 只查本 owner 的 job: server 端按 X-Client-Id 过滤(登录用户=邮箱派生, 否则=session UUID)
        jobs = api_get(f'/jobs?client_id={_client_id()}&limit=20').json()
        _STATUS_ZH = {'queued':'排队中','running':'运行中','done':'已完成',
                      'error':'错误','cancelled':'已取消'}
        if jobs:
            jobs_df = pd.DataFrame([{
                '任务编号':  j['job_id'],
                '状态':      _STATUS_ZH.get(j['status'], j['status']),
                '提交时间':  j['created_at'].replace('T', ' ')[:19],
                '结束时间':  (j.get('ended_at') or '').replace('T', ' ')[:19],
                '产物':      ', '.join((j.get('files') or [])[:2]),
            } for j in jobs])
            st.dataframe(jobs_df, use_container_width=True, height=240)
        else:
            st.text('（无 — 你这个 session 还没跑过任务）')
    except Exception as e:
        st.text(f'读取失败: {e}')

# ════════════════════════════════════════════════════════════
# 侧边栏
# ════════════════════════════════════════════════════════════
with st.sidebar:
    st.markdown('## 储能多场景定容优化器')
    st.divider()
    st.markdown('### 远程访问')
    st.markdown('Web GUI: <http://127.0.0.1:18888>')
    st.markdown('REST API: <http://127.0.0.1:18900>（个人 token 在顶部「API 接入」下载）')
    st.markdown(f'电价数据: [电价鸭窝]({DYW_URL})（选好节点可一键带着电价跳回这里）')
