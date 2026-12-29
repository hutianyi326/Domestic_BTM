# -*- coding: utf-8 -*-
"""api/worker.py — 多槽调度 + subprocess

并发 (2026-10-28): 原来单 worker 串行, 一单 20 分钟的考核模拟 MILP 让后面 1~2 秒的风光储排 15 分钟。
  现在最多 WORKER_CONCURRENCY 单同时跑, 其中重任务(考核/绿电直连, 或自报 slow_mode 的)最多 HEAVY_CONCURRENCY 单,
  始终留槽给短任务。排队按提交顺序, 重任务槽满时后面的短任务可以越过它先跑。
"""
import asyncio
import os
import sys
import json
import signal
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import settings, store, parser, cleanup

# 内存态 (sqlite 落盘的补充): 运行中 job + 排队 + log 缓冲
_running: dict[str, dict] = {}               # job_id → {'proc': Process|None, 'heavy': bool, 'cancelled': bool}
_pending: list[str] = []                     # 排队 job_id, 提交顺序
_wake: Optional[asyncio.Event] = None        # 有新提交 / 有任务结束 → 唤醒调度; 启动时初始化
_log_buffers: dict[str, list[str]] = {}      # job_id → list of stdout lines
_log_subscribers: dict[str, list[asyncio.Queue]] = {}  # job_id → [queue, ...]


def get_queue_size() -> int:
    return len(_pending)


def get_running() -> Optional[str]:
    """运行中的 job_id, 多个用逗号分隔 (/health 展示用)"""
    return ','.join(_running) or None


def get_log(job_id: str) -> str:
    return ''.join(_log_buffers.get(job_id, []))


async def subscribe_log(job_id: str) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue()
    # 先把已有日志一次性灌进去
    for line in _log_buffers.get(job_id, []):
        await q.put(line)
    if job_id in _running:
        _log_subscribers.setdefault(job_id, []).append(q)
    else:
        await q.put(None)  # 已结束 → 立即关闭
    return q


def _build_env(req: dict) -> dict:
    """JobSubmit dict → run_dual_scenario.py env vars"""
    env = os.environ.copy()
    env['PYTHONIOENCODING'] = 'utf-8'

    sz = req.get('sizing', {})
    env['DUR']     = str(sz.get('dur', 2.0))
    env['DOD']     = str(sz.get('DOD', 0.90))
    env['K26']     = str(sz.get('K26', 0.70))
    env['CHG_EFF'] = str(sz.get('chg_eff', 0.92))
    env['DIS_EFF'] = str(sz.get('dis_eff', 0.92))
    env['CAPTURE'] = str(sz.get('capture', 0.90))
    env['SHARE']   = str(sz.get('share', 0.90))
    _cap_grid = sz.get('cap_grid') or []                       # 空则不写 env, 让子进程用默认网格(否则空串→float('')崩)
    if _cap_grid:
        env['CAP_GRID'] = ','.join(str(x) for x in _cap_grid)
    env['PHASE2_RANGE'] = str(sz.get('phase2_range', 5))
    env['PHASE2_STEP']  = str(sz.get('phase2_step', 0.0))   # 加密步长 MWh (0=自动)
    env['LP_SOLVER']    = sz.get('lp_solver', 'cbc')
    env['MISC_FEE']     = str(sz.get('misc_fee', 0.0))
    env['CAPACITY_REVENUE_YR'] = str(sz.get('capacity_revenue_yr', 0.0))
    env['STANDALONE_MODE']     = '1' if sz.get('standalone_mode') else '0'
    # 光储一体投资: req['pv'] → PV_* / MECH_* (pv_integrated.settings 读)
    _pv = req.get('pv') or {}
    if _pv:
        env['PV_INTEGRATED'] = '1'
        for k, ek in (('pv_dc_kw', 'PV_DC_KW'), ('pv_ac_kw', 'PV_AC_KW'), ('pv_capex_per_w', 'PV_CAPEX_PER_W'),
                      ('degr_first', 'PV_DEGR_FIRST'), ('degr_annual', 'PV_DEGR_ANNUAL'),
                      ('mech_price', 'MECH_PRICE'), ('mech_ref_price', 'MECH_REF_PRICE'), ('mech_ratio', 'MECH_RATIO'),
                      ('mech_years', 'MECH_YEARS'), ('post_mech_factor', 'POST_MECH_FACTOR'),
                      ('land_rent_wan', 'PV_LAND_RENT_WAN'), ('staff', 'PV_STAFF'),
                      ('equity_ratio', 'PV_EQUITY_RATIO'), ('loan_rate', 'PV_LOAN_RATE'), ('loan_years', 'PV_LOAN_YEARS'),
                      ('vat_credit_ratio', 'PV_VAT_CREDIT_RATIO'), ('project_title', 'PV_PROJECT_TITLE'),
                      ('pv_cost_span', 'PV_COST_SPAN'), ('st_cost_span', 'ST_COST_SPAN'),
                      ('storage_mode', 'STORAGE_LIFECYCLE_MODE'), ('storage_replace_price', 'STORAGE_REPLACE_PRICE'),
                      ('storage_replace_downtime_days', 'STORAGE_REPLACE_DOWNTIME_DAYS')):
            if _pv.get(k) is not None:
                env[ek] = str(_pv[k])
        env['MECH_TO_STORAGE'] = '1' if _pv.get('mech_to_storage') else '0'
        if _pv.get('storage_soh_tail') is not None:
            env['STORAGE_SOH_TAIL'] = json.dumps(_pv['storage_soh_tail'])
        # 税收优惠（2026-11-18 投顾流）：逐运营年所得税率系数，不传＝原三免三减半
        for k, ek in (('tax_holiday', 'PV_TAX_HOLIDAY'), ('tax_holiday_st', 'PV_TAX_HOLIDAY_ST')):
            if _pv.get(k):
                env[ek] = json.dumps([float(x) for x in _pv[k]])
        if _pv.get('tax_compare'):
            env['PV_TAX_COMPARE'] = '1'
        if _pv.get('tax_note'):
            env['PV_TAX_NOTE'] = str(_pv['tax_note'])
        if _pv.get('tax_variants'):
            env['PV_TAX_VARIANTS'] = json.dumps(_pv['tax_variants'])
    if sz.get('aux_only_when_no_gen'): env['AUX_ONLY_WHEN_NO_GEN'] = '1'
    if sz.get('aux_force_storage'):    env['AUX_FORCE_STORAGE']    = '1'
    if sz.get('chg_price_col'):     env['CHG_PRICE_COL']     = str(sz['chg_price_col'])
    if sz.get('dis_price_col'):     env['DIS_PRICE_COL']     = str(sz['dis_price_col'])
    if sz.get('chg_price_dataset'): env['CHG_PRICE_DATASET'] = str(settings.DATA_DIR / sz['chg_price_dataset'])
    if sz.get('dis_price_dataset'): env['DIS_PRICE_DATASET'] = str(settings.DATA_DIR / sz['dis_price_dataset'])
    # 充电通道开关
    env['ALLOW_CHG_CURT'] = '1' if sz.get('allow_chg_curt', True) else '0'
    env['ALLOW_CHG_NONC'] = '1' if sz.get('allow_chg_nonc', True) else '0'
    env['CURT_THRESHOLD'] = str(sz.get('curt_threshold', 0.0))   # 弃电价差下限
    # 时间步长 (None = run_dual_scenario 内自动检测)
    if sz.get('dt_hours') is not None:
        env['DT_HOURS'] = str(float(sz['dt_hours']))
    # 注: 并网功率上限已内置在 core_lp.run_one_point 默认值 1.1, 不再走 env.
    # 时段允许列表 (空 = 不限制)
    if sz.get('allowed_charge_hours'):
        env['ALLOWED_CHARGE_HOURS'] = ','.join(str(int(h)) for h in sz['allowed_charge_hours'])
    if sz.get('allowed_discharge_hours'):
        env['ALLOWED_DISCHARGE_HOURS'] = ','.join(str(int(h)) for h in sz['allowed_discharge_hours'])
    # MILP 充放最小间隔
    if sz.get('min_chg_dis_gap_h', 0):
        env['MIN_CHG_DIS_GAP_H'] = str(int(sz['min_chg_dis_gap_h']))
    # 一次性合规成本 (三项齐全才写 env; 缺任一项 run_dual_scenario 自动整项关闭)
    if sz.get('compliance_fee_wan') and sz.get('station_cap_mw'):
        env['COMPLIANCE_FEE_WAN'] = str(float(sz['compliance_fee_wan']))
        env['COMPLIANCE_TRIGGER_RATIO'] = str(float(sz.get('compliance_trigger_ratio', 0.05)))
        env['STATION_CAP_MW'] = str(float(sz['station_cap_mw']))

    env['DATA_FILE'] = str(settings.DATA_DIR / req['dataset'])
    if req.get('project'):
        env['PROJECT_NAME'] = req['project']

    fin = req.get('finance', {})
    env['CURT_RATE'] = str(fin.get('curt_rate', 0.20))
    env['FINANCE_ENGINE'] = fin.get('engine', 'excel')
    env['FINANCE_MODE']   = fin.get('mode',   'v342')
    if fin.get('template_file'):
        env['TEMPLATE_FILE'] = str(settings.DATA_DIR / fin['template_file'])

    # 经评边界条件 (仅当用户传了才写入 env, 否则用 finance_py 默认)
    for k in ('income_tax_rate','surcharge_rate','vat_main','vat_opex',
              'discount_rate','annual_operating_days',
              'loan_ratio','loan_years','loan_rate','construction_years',
              'opex_total_per_wh','opex_labor_per_wh','opex_growth','opex_insurance_rate',
              # 仅 v342 用 (run_dual_scenario 只在 FINANCE_MODE=v342 时读)
              'availability','opex_out_warranty_per_wh','warranty_years','grace_quarters',
              'replace_price','revenue_vat','other_income_yr1_wan','other_income_growth'):
        v = fin.get(k)
        if v is not None:
            env[f'FIN_{k.upper()}'] = str(v)
    if fin.get('other_income_wan'):
        env['FIN_OTHER_INCOME_WAN'] = ','.join(str(float(x)) for x in fin['other_income_wan'])

    scenarios = req.get('scenarios') or []
    if scenarios:
        keys = []
        for sc in scenarios:
            k = sc.get('key', '')
            if k: keys.append(k)
            # 情景 A(上帝收益) 门槛: 默认(=杂费, 不传/传0.0) 交给 run_dual_scenario.py 用 MISC_FEE 兜底;
            #   只有显式给了非零值才当作"手动覆盖"透传(0.0 是 pydantic 默认值, 不代表真要阈值=0).
            if k == 'A':
                _thr_a = sc.get('threshold')
                if _thr_a is not None and float(_thr_a) != 0.0:
                    env['THRESHOLD_A'] = str(_thr_a)
            # 情景 B 的门槛取 scenarios 里第一个非零 threshold
            if k == 'B' and sc.get('threshold') is not None:
                env['THRESHOLD_B'] = str(sc['threshold'])
            # 自定义情景 C: 门槛 + 一充一放开关 + 弃电禁放开关
            if k == 'C':
                if sc.get('threshold') is not None:
                    env['CUSTOM_THRESHOLD'] = str(sc['threshold'])
                env['CUSTOM_DAILY_ONE_CYCLE'] = '1' if sc.get('daily_one_cycle') else '0'
                env['CUSTOM_BLOCK_CURT'] = '1' if sc.get('block_curt', True) else '0'
        if keys:
            env['SCENARIOS'] = ','.join(keys)
    else:
        env['SCENARIOS'] = 'A,B'
    return env


async def _run_job(job_id: str, req: dict):
    """单个 job 的 subprocess 生命周期 (调用前 _dispatch 已在 _running 登记本 job)"""
    slot = _running.setdefault(job_id, {'proc': None, 'heavy': False, 'cancelled': False})
    proc: Optional[asyncio.subprocess.Process] = None
    _log_buffers[job_id] = []

    job_type = req.get('job_type', 'sizing')   # sizing | green_direct | green_direct_quote
    py = settings.PYTHON_EXE or sys.executable

    # ── 根据 job_type 选 RUNNER + 构造 cmd / env ──
    if job_type == 'quote_sensitivity':
        out_dir = settings.OUT_DIR / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = out_dir / 'config.json'
        cfg = {k:v for k,v in req.items() if k != 'job_type'}
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        cmd = [py, str(settings.SRC_DIR / 'sensitivity' / 'run.py'), str(cfg_path), str(out_dir)]
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['DATA_DIR'] = str(settings.DATA_DIR)
        env['LP_SOLVER'] = 'highs'
        cwd = str(settings.ROOT)
    elif job_type == 'mpc_backtest':
        out_dir = settings.OUT_DIR / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = out_dir / 'config.json'
        import json as _json
        cfg_path.write_text(_json.dumps(req, ensure_ascii=False, indent=2),
                             encoding='utf-8')
        runner = settings.SRC_DIR / 'intraday_mpc' / 'run_backtest.py'
        cmd = [py, str(runner), str(cfg_path), str(out_dir)]
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['DATA_DIR'] = str(settings.DATA_DIR)
        cwd = str(settings.SRC_DIR)
    elif job_type == 'kaohe_sizing':
        # 考核感知定容: 参数落地成 config.json 交给 src/kaohe/run_from_json.py
        out_dir = settings.OUT_DIR / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = out_dir / 'config.json'
        import json as _json
        _cfg = dict(req)
        # data_file 是 data/ 下相对路径 → 转绝对, 供子进程直接读
        _cfg['data_path'] = str((settings.DATA_DIR / str(req.get('data_file') or '')).resolve())
        if req.get('incr_file'):
            _cfg['incr_path'] = str((settings.DATA_DIR / str(req['incr_file'])).resolve())
        cfg_path.write_text(_json.dumps(_cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        cmd = [py, str(settings.KAOHE_RUNNER), str(cfg_path), str(out_dir),
               str(req.get('mode') or 'sizing')]
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['LP_SOLVER'] = 'highs'      # 钉死: 求解器是口径不是性能选项(Stage1 退化)
        cwd = str(settings.KAOHE_DIR)
    elif job_type == 'kaohe_mpc_sizing':
        # 考核定容 MPC 闭环版: src/kaohe/mpc_sizing.py (自带多进程, 默认 min(6, CPU−2) 路)
        out_dir = settings.OUT_DIR / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = out_dir / 'config.json'
        import json as _json
        _cfg = {k: v for k, v in dict(req).items() if v is not None}
        _cfg['data_path'] = str((settings.DATA_DIR / str(req.get('data_file') or '')).resolve())
        cfg_path.write_text(_json.dumps(_cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        cmd = [py, str(settings.KAOHE_DIR / 'mpc_sizing.py'), str(cfg_path), str(out_dir)]
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        cwd = str(settings.KAOHE_DIR)
    elif job_type in ('green_direct', 'green_direct_quote',
                      'green_direct_standard_sizing', 'green_direct_standard_price',
                      'green_direct_standard_joint', 'green_direct_standard_self_invest',
                      'green_direct_standard_size_reverse'):
        # 把 req 整个 JSON 落地到 output/<job_id>/config.json 再传给 CLI
        out_dir = settings.OUT_DIR / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = out_dir / 'config.json'
        import json as _json
        cfg_path.write_text(_json.dumps(req, ensure_ascii=False, indent=2),
                             encoding='utf-8')

        mode = {
            'green_direct':                 'sizing',
            'green_direct_quote':           'quote_back',
            'green_direct_standard_sizing': 'standard_sizing',
            'green_direct_standard_price':  'standard_price',
            'green_direct_standard_joint':  'standard_joint',
            'green_direct_standard_self_invest': 'standard_self_invest',
            'green_direct_standard_size_reverse': 'standard_size_reverse',
        }[job_type]
        cmd = [py, str(settings.GREEN_DIRECT_RUNNER), str(cfg_path), str(out_dir), mode]
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        env['LP_SOLVER'] = req.get('lp_solver', 'highs')
        cwd = str(settings.GREEN_DIRECT_DIR)
    else:
        env = _build_env(req)
        # 储能任务产物平铺在 output/ 根目录, 靠任务号让文件名唯一(否则排队任务同一分钟启动会互相覆盖)
        env['JOB_ID'] = job_id
        cmd = [py, str(settings.RUNNER)]
        cwd = str(settings.SRC_DIR)

    creationflags = 0
    if sys.platform == 'win32':
        creationflags = 0x00000200  # CREATE_NEW_PROCESS_GROUP

    _wd = None                       # 超时护栏 watchdog task
    _timeout_hit = {'v': False}
    _tmo_sec = int(getattr(settings, 'JOB_TIMEOUT_SEC', 0) or 0)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=creationflags,
        )
        slot['proc'] = proc
        store.mark_running(job_id, proc.pid)

        # ── 单任务超时护栏: 超 JOB_TIMEOUT_SEC 仍未结束 → 强杀, 防止卡死任务堵死队列 ──
        if _tmo_sec > 0:
            async def _watchdog():
                try:
                    await asyncio.sleep(_tmo_sec)
                    if proc and proc.returncode is None:
                        _timeout_hit['v'] = True
                        try: proc.kill()
                        except Exception: pass
                except asyncio.CancelledError:
                    pass
            _wd = asyncio.create_task(_watchdog())

        result_json_name: Optional[str] = None
        files: list[str] = []
        latest_progress: dict = {}

        async for raw in proc.stdout:
            try:
                line = raw.decode('utf-8', errors='replace')
            except Exception:
                line = str(raw)
            _log_buffers[job_id].append(line)
            for q in _log_subscribers.get(job_id, []):
                try: q.put_nowait(line)
                except asyncio.QueueFull: pass

            prog = parser.parse_progress_line(line)
            if prog:
                latest_progress = prog
                store.update_progress(job_id, prog)
                # 子进程自报"这轮慢"(如厂用电模式要跑 MILP): 按它给的 hint 重排超时看门狗,
                #   上限 2 小时, 免得被 20 分钟默认超时腰斩
                #   同时把本单记成重任务: 之后重任务槽按它占位, 不再放新的重任务进来挤短任务的槽
                if prog.get('stage') == 'slow_mode':
                    slot['heavy'] = True
                if prog.get('stage') == 'slow_mode' and _wd is not None:
                    _hint = min(int(prog.get('timeout_hint_s') or 0), 7200)
                    if _hint > _tmo_sec:
                        _wd.cancel()
                        _tmo_sec = _hint
                        _wd = asyncio.create_task(_watchdog())
                        print(f'[worker] {job_id} 放宽超时到 {_hint}s: '
                              f'{prog.get("reason", "")}', flush=True)
                if prog.get('stage') == 'done':
                    result_json_name = prog.get('result_json')
                    files = prog.get('files', [])

        rc = await proc.wait()

        # 通知日志订阅者结束
        for q in _log_subscribers.get(job_id, []):
            await q.put(None)
        _log_subscribers.pop(job_id, None)

        if slot.get('cancelled'):
            store.mark_cancelled(job_id)          # 用户取消: 不要再记成 exit -15 的 error
        elif _timeout_hit['v']:
            store.mark_error(job_id,
                f'任务超时(>{_tmo_sec}s ≈ {_tmo_sec // 60}分钟)被超时护栏强制终止；'
                f'疑似区间模式扫描不收敛或输入过大——可缩小储能扫描范围/改指定容量，'
                f'或用环境变量 JOB_TIMEOUT_SEC 调大超时。')
        elif rc == 0:
            store.mark_done(job_id, files, result_json_name)
        else:
            tail = ''.join(_log_buffers[job_id][-30:])
            store.mark_error(job_id, f'subprocess exit {rc}\n{tail}')
    except asyncio.CancelledError:
        if proc and proc.returncode is None:
            try: proc.terminate()
            except Exception: pass
        store.mark_cancelled(job_id)
        raise
    except Exception as e:
        store.mark_error(job_id, f'{type(e).__name__}: {e}')
    finally:
        if _wd is not None:
            _wd.cancel()


async def _run_slot(job_id: str, req: dict):
    """占一个槽跑完 _run_job; 无论成败都还槽 (拼命令阶段就抛的异常也要记 error, 否则槽漏掉、任务永远排队中)"""
    try:
        await _run_job(job_id, req)
    except Exception as e:
        store.mark_error(job_id, f'{type(e).__name__}: {e}')
    finally:
        _running.pop(job_id, None)
        if _wake is not None:
            _wake.set()                           # 腾出槽 → 让调度看看排队的


def _is_heavy(req: dict) -> bool:
    return str(req.get('job_type') or 'sizing') in settings.HEAVY_JOB_TYPES


def _dispatch():
    """按提交顺序把排队任务放进空槽。重任务槽满时跳过重任务, 让后面的短任务先跑。"""
    i = 0
    while i < len(_pending) and len(_running) < settings.WORKER_CONCURRENCY:
        job_id = _pending[i]
        rec = store.get(job_id)
        if not rec or rec['status'] != 'queued':      # 已取消 / 已删
            _pending.pop(i)
            continue
        heavy = _is_heavy(rec['request'])
        if heavy and sum(1 for s in _running.values() if s['heavy']) >= settings.HEAVY_CONCURRENCY:
            i += 1
            continue
        _pending.pop(i)
        _running[job_id] = {'proc': None, 'heavy': heavy, 'cancelled': False}
        print(f'[worker] 启动 {job_id} ({rec["request"].get("job_type") or "sizing"}'
              f'{", 重任务" if heavy else ""}) 运行中 {len(_running)}/{settings.WORKER_CONCURRENCY}'
              f' 排队 {len(_pending)}', flush=True)
        asyncio.create_task(_run_slot(job_id, rec['request']))


async def _scheduler_loop():
    while True:
        await _wake.wait()
        _wake.clear()
        try:
            _dispatch()
        except Exception as e:
            print(f'[worker] 调度异常: {type(e).__name__}: {e}', flush=True)


async def _cleanup_loop():
    """每 CLEANUP_INTERVAL_HOURS 跑一遍 cleanup_all; 启动后等 60s 再跑首次"""
    await asyncio.sleep(60)
    while True:
        try:
            cleanup.cleanup_all(dry_run=False)
        except Exception as e:
            print(f'[cleanup] 异常: {type(e).__name__}: {e}', flush=True)
        await asyncio.sleep(settings.CLEANUP_INTERVAL_HOURS * 3600)


def _recover_queued():
    """重启前还在排队的 job: 原来内存队列丢了、库里永远「排队中」(如 09-02 的 7de6da8bce78)。
    REQUEUE_MAX_HOURS 内提交的按原顺序重新排队; 更早的提交人多半早走了, 标 error 让他重新提交。"""
    now = datetime.now(timezone.utc)
    for j in sorted(store.list_jobs(status='queued', limit=100000), key=lambda r: r['created_at']):
        try:
            age_h = (now - datetime.fromisoformat(j['created_at'])).total_seconds() / 3600
        except Exception:
            age_h = float('inf')
        if age_h <= settings.REQUEUE_MAX_HOURS:
            _pending.append(j['job_id'])
            print(f'[worker] 重启前排队的 {j["job_id"]} 重新排队', flush=True)
        else:
            store.mark_error(j['job_id'],
                f'orphaned: 服务重启时仍在排队(已排 {age_h:.0f} 小时, 超过 {settings.REQUEUE_MAX_HOURS} 小时不再自动续跑), '
                f'未执行, 请重新提交。')
            print(f'[worker] 重启前排队的 {j["job_id"]} 已排 {age_h:.0f}h, 标 error', flush=True)


async def start_worker():
    global _wake
    _wake = asyncio.Event()
    store.init_db()
    # 启动时清理: 异常关机的 'running' job → error
    for j in store.list_jobs(status='running'):
        store.mark_error(j['job_id'], 'orphaned: server restart')
    _recover_queued()
    print(f'[worker] 并发 {settings.WORKER_CONCURRENCY} 槽, 其中重任务最多 {settings.HEAVY_CONCURRENCY} 槽'
          f' ({",".join(sorted(settings.HEAVY_JOB_TYPES))})', flush=True)
    asyncio.create_task(_scheduler_loop())
    asyncio.create_task(_cleanup_loop())
    _wake.set()


async def submit(job_id: str):
    _pending.append(job_id)
    _wake.set()


async def cancel(job_id: str) -> bool:
    """取消队列中或运行中的 job. 返 True = 成功标记取消"""
    rec = store.get(job_id)
    if not rec: return False
    slot = _running.get(job_id)
    if rec['status'] == 'running' and slot and slot.get('proc'):
        proc = slot['proc']
        slot['cancelled'] = True
        try:
            if sys.platform == 'win32':
                proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                proc.terminate()
        except Exception:
            pass
        # 给点时间让进程响应
        try:
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            try: proc.kill()
            except Exception: pass
        store.mark_cancelled(job_id)
        return True
    if rec['status'] == 'queued':
        store.mark_cancelled(job_id)
        if job_id in _pending:
            _pending.remove(job_id)
        return True
    return False
