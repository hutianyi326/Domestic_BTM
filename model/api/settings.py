# -*- coding: utf-8 -*-
"""api/settings.py — 路径与运行模式配置"""
import os
from pathlib import Path

API_DIR  = Path(__file__).resolve().parent
ROOT     = API_DIR.parent
SRC_DIR  = ROOT / 'src'
DATA_DIR = ROOT / 'data'
OUT_DIR  = ROOT / 'output'
DB_PATH  = ROOT / 'api' / 'jobs.db'

# ── 启动时自动加载 .env (LaunchAgent 不会自动读) ──
# 已在 os.environ 的不覆盖, 让 plist 的值优先
_env_file = ROOT / '.env'
if _env_file.exists():
    for _line in _env_file.read_text(encoding='utf-8').splitlines():
        _line = _line.strip()
        if not _line or _line.startswith('#') or '=' not in _line:
            continue
        _k, _v = _line.split('=', 1)
        _k, _v = _k.strip(), _v.strip().strip('"').strip("'")
        if _k and _k not in os.environ:
            os.environ[_k] = _v

DATA_DIR.mkdir(exist_ok=True)
OUT_DIR.mkdir(exist_ok=True)

# ── 运行模式 ──
# A = 本机 daemon, 127.0.0.1, 无鉴权 (默认)
# B = 局域网, 0.0.0.0, token 鉴权
MODE = os.environ.get('API_MODE', 'A').upper()
HOST = '127.0.0.1' if MODE == 'A' else '0.0.0.0'
PORT = int(os.environ.get('API_PORT', '18900'))

# B 模式 token (从环境变量读, 未设置则启动报错以防意外裸跑)
API_TOKEN = os.environ.get('API_TOKEN', '')

# CORS 允许的来源 — A 模式只放 localhost; B 模式建议显式列出隧道域名
# 切忌在 B 模式留默认 '*' (任何站点都能跨域调你的 API)
_default_origins = 'http://localhost,http://127.0.0.1' if MODE == 'A' \
                   else 'http://127.0.0.1:18900'
CORS_ORIGINS = [o.strip() for o in os.environ.get('API_CORS', _default_origins).split(',')]

# 子进程使用的 Python (默认沿用当前解释器)
PYTHON_EXE = os.environ.get('PYTHON_EXE', '')  # 空 = sys.executable
RUNNER     = SRC_DIR / 'run_dual_scenario.py'
GREEN_DIRECT_DIR    = SRC_DIR / 'green_direct'
GREEN_DIRECT_RUNNER = GREEN_DIRECT_DIR / 'run_from_json.py'
KAOHE_DIR    = SRC_DIR / 'kaohe'                    # 考核感知定容(山东两个细则偏差考核)
KAOHE_RUNNER = KAOHE_DIR / 'run_from_json.py'

# ── worker 并发 (2026-10-28) ──────────────────────────────
# 原来「Excel COM 串行 → 并发只能 1」: 现在经评只走 python 引擎(models.FinanceCfg.engine 只许 'python',
#   本机也没装 xlwings), 产物各按任务号分目录/分文件名, 可以并发。
# 单槽时一单 20 分钟的考核 MILP 让 1~2 秒的风光储排 15 分钟 → 默认 4 槽, 重任务最多占 2 槽, 永远留 2 槽给短任务
#   (只留 1 槽时短任务之间还会互相排: 默认参数风光储 A+B 一单 ~35s)。
# 本机 10 核(4P+6E)/16GB: 考核 MILP ~1.6 核、风光储 LP ~1 核, 实测 2 单考核 + 1 单风光储同跑各自耗时与单跑一样;
#   绿电直连自带 4 进程并行, 两单绿电同跑会抢核变慢但不会堵队。
WORKER_CONCURRENCY = max(1, int(os.environ.get('WORKER_CONCURRENCY', '4')))
HEAVY_CONCURRENCY  = max(1, min(WORKER_CONCURRENCY - 1 if WORKER_CONCURRENCY > 1 else 1,
                                int(os.environ.get('HEAVY_CONCURRENCY', '2'))))
# 按 job_type 预判的重任务(历史: 绿电直连定容反价 均 71s 最长 824s, 考核 均 69s 最长 1078s; 风光储 均 8s, mpc 最长 40s)。
#   其余任务运行中自报 slow_mode(如风光储带厂用电)也会被记成重任务。
HEAVY_JOB_TYPES = {
    'quote_sensitivity', 'kaohe_sizing', 'kaohe_mpc_sizing',
    'green_direct', 'green_direct_quote',
    'green_direct_standard_sizing', 'green_direct_standard_price',
    'green_direct_standard_joint', 'green_direct_standard_self_invest',
    'green_direct_standard_size_reverse',
}
# API 重启时库里还是 queued 的任务: 这么多小时内提交的重新排队, 更早的标 error 请用户重提
REQUEUE_MAX_HOURS = float(os.environ.get('REQUEUE_MAX_HOURS', '24'))

# ── 单任务超时护栏 ────────────────────────────────────────
# 任何子进程跑超过此秒数仍未结束 → 强杀并标记 error, 防止一个卡死任务(如区间模式扫描
# 不收敛)无限占用 worker、堵死整个队列。超时可用环境变量 JOB_TIMEOUT_SEC 调。
JOB_TIMEOUT_SEC = int(os.environ.get('JOB_TIMEOUT_SEC', '1200'))   # 20 分钟

# ── 自动清理策略 ──────────────────────────────────────────
# 多人共用一个 server 时, output/ + data/ 会迅速膨胀.
# 默认: 14 天前的 job 产物 / 30 天前的上传 / 60 天前的 db 行 → 自动删
RETAIN_OUTPUT_DAYS    = int(os.environ.get('RETAIN_OUTPUT_DAYS', '14'))
RETAIN_UPLOAD_DAYS    = int(os.environ.get('RETAIN_UPLOAD_DAYS', '30'))
RETAIN_DB_DAYS        = int(os.environ.get('RETAIN_DB_DAYS', '60'))
CLEANUP_INTERVAL_HOURS = int(os.environ.get('CLEANUP_INTERVAL_HOURS', '168'))  # 7 天

# 永不删除的"官方"文件 (样例 / 内置模板 / SDK 包)
# 删之前会和这个列表做精确匹配 (大小写敏感, 走文件名)
PROTECTED_DATASETS = {
    '光储一体优化SDK.zip',
    '山东康庄_标准数据_2025.xlsx',
    '新疆木垒_风储_2026全年_带机制_禁放.xlsx',
    '新疆木垒_风储_2026年合成数据.xlsx',
    '经评模板.xlsm',
    'sample_15min_l0l1.csv',
    '标准数据_和田.xlsx',
    '标准数据_和田_带机制.xlsx',
}
