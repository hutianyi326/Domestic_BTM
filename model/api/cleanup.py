# -*- coding: utf-8 -*-
"""api/cleanup.py — 过期 job 产物 / 上传 / db 行 下架

设计原则:
- **不真删**: 过期文件一律挪进留档区 `.archive/` (见 api/archive.py)。用户列表里看不到,
  但本地丢了还能取回 —— 磁盘换省心, 别让人回头来要文件时两手空空
- 永不动 `settings.PROTECTED_DATASETS` 列表里的官方文件 / 样例 / 模板
- 走 mtime + db 状态双重判断 (孤儿文件按 mtime 兜底)
- 单次清理写到 settings.OUT_DIR/.cleanup.log, 便于追溯
- dry_run=True 时只统计/打印, 不动文件
"""
import os
import json
import shutil
import sqlite3
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

from . import settings, store, archive


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age_days(p: Path) -> float:
    try:
        m = p.stat().st_mtime
        return (datetime.now().timestamp() - m) / 86400.0
    except FileNotFoundError:
        return 0.0


def _log(msg: str):
    """落 .cleanup.log + stdout (LaunchAgent 会拿到)"""
    line = f'[{_now().isoformat(timespec="seconds")}] {msg}'
    print(line, flush=True)
    try:
        log_path = settings.OUT_DIR / '.cleanup.log'
        with open(log_path, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


# ════════════════════════════════════════════════════════════
# 1. output/ — job 产物
# ════════════════════════════════════════════════════════════
def cleanup_outputs(retain_days: Optional[int] = None,
                    *, dry_run: bool = False) -> dict:
    """把 output/ 中过期产物挪进留档区 (不真删)
    - 顶层散落文件 (sizing job 的 xlsx/json/html): mtime > retain_days
    - 子目录 (green_direct / mpc job_id 命名): job 在 db 里且 ended_at > retain_days
    - 孤儿子目录 (db 里查无此 job): mtime > retain_days/2
    """
    if retain_days is None:
        retain_days = settings.RETAIN_OUTPUT_DAYS
    out = settings.OUT_DIR

    n_files_del, n_dirs_del, bytes_del = 0, 0, 0
    n_protected = 0

    # 读 db 一次, 建 job_id → (status, ended_at) 索引
    job_meta = {}
    for j in store.list_jobs(limit=10_000):
        job_meta[j['job_id']] = {
            'status': j['status'],
            'ended_at': j.get('ended_at'),
            'created_at': j['created_at'],
        }

    # —— 顶层散落文件 (sizing) ——
    for p in out.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith('.'):       # 跳过 .cleanup.log 等
            continue
        age = _age_days(p)
        if age <= retain_days:
            continue
        size = p.stat().st_size
        if dry_run:
            n_files_del += 1; bytes_del += size
        else:
            try:
                archive.archive_path(p, reason='cleanup_outputs')
                n_files_del += 1; bytes_del += size
            except Exception as e:
                _log(f'留档 {p.name} 失败(文件保留): {e}')

    # —— 子目录 (绿电直连 / mpc) ——
    for d in out.iterdir():
        if not d.is_dir():
            continue
        if d.name.startswith('.'):       # 隐藏目录(含留档区若被指到这儿)不碰, 否则会自己吃自己
            continue
        job_id = d.name
        meta = job_meta.get(job_id)

        # 孤儿子目录: db 找不到, 按 mtime/2 阈值
        if meta is None:
            if _age_days(d) <= retain_days / 2:
                continue
            size = sum(p.stat().st_size for p in d.rglob('*') if p.is_file())
            if dry_run:
                n_dirs_del += 1; bytes_del += size
            else:
                try:
                    archive.archive_path(d, reason='cleanup_outputs 孤儿目录')
                    n_dirs_del += 1; bytes_del += size
                except Exception as e:
                    _log(f'留档孤儿 {d.name} 失败(目录保留): {e}')
            continue

        # 有主子目录: 必须是终态 (done/error/cancelled) + 过期
        if meta['status'] not in ('done', 'error', 'cancelled'):
            continue
        ref_time = meta['ended_at'] or meta['created_at']
        try:
            ref_dt = datetime.fromisoformat(ref_time.replace('Z', '+00:00'))
            age = (_now() - ref_dt).total_seconds() / 86400.0
        except Exception:
            age = _age_days(d)
        if age <= retain_days:
            continue
        size = sum(p.stat().st_size for p in d.rglob('*') if p.is_file())
        if dry_run:
            n_dirs_del += 1; bytes_del += size
        else:
            try:
                archive.archive_path(d, reason='cleanup_outputs')
                n_dirs_del += 1; bytes_del += size
            except Exception as e:
                _log(f'留档 {d.name} 失败(目录保留): {e}')

    return {
        'output_files_deleted': n_files_del,
        'output_dirs_deleted':  n_dirs_del,
        'output_bytes_freed':   bytes_del,
        'output_retain_days':   retain_days,
        'protected_skipped':    n_protected,
    }


# ════════════════════════════════════════════════════════════
# 2. data/ — 用户上传的 xlsx
# ════════════════════════════════════════════════════════════
def cleanup_uploads(retain_days: Optional[int] = None,
                    *, dry_run: bool = False) -> dict:
    """把 data/ 中过期上传挪进留档区 (不真删)
    - 跳过 settings.PROTECTED_DATASETS 里的官方文件
    - 跳过被任何 (queued/running/done < retain_days) job 引用的 dataset
    - 其它 mtime > retain_days 的 → 留档
    """
    if retain_days is None:
        retain_days = settings.RETAIN_UPLOAD_DAYS

    # 收集所有"近期被引用"的 dataset 名 (避免删了别人正在引的)
    referenced = set()
    for j in store.list_jobs(limit=10_000):
        if j['status'] in ('queued', 'running'):
            referenced.add((j.get('request') or {}).get('dataset', ''))
            continue
        # 已完成的: 看创建时间, 在保留窗口内则它的 dataset 还要留
        try:
            ts = datetime.fromisoformat(j['created_at'].replace('Z', '+00:00'))
            age = (_now() - ts).total_seconds() / 86400.0
            if age <= retain_days:
                referenced.add((j.get('request') or {}).get('dataset', ''))
        except Exception:
            pass

    n_del, bytes_del, n_protected, n_referenced = 0, 0, 0, 0
    for p in settings.DATA_DIR.iterdir():
        if not p.is_file():
            continue
        if p.name.startswith('.'):
            continue
        # 1) 官方文件 → 永不删
        if p.name in settings.PROTECTED_DATASETS:
            n_protected += 1; continue
        # 2) 在用中 → 不删
        if p.name in referenced:
            n_referenced += 1; continue
        # 3) 新鲜度 → mtime 不老就留
        if _age_days(p) <= retain_days:
            continue
        size = p.stat().st_size
        if dry_run:
            n_del += 1; bytes_del += size
        else:
            try:
                archive.archive_path(p, reason='cleanup_uploads')
                n_del += 1; bytes_del += size
            except Exception as e:
                _log(f'留档 data/{p.name} 失败(文件保留): {e}')

    return {
        'upload_files_deleted': n_del,
        'upload_bytes_freed':   bytes_del,
        'upload_retain_days':   retain_days,
        'protected_skipped':    n_protected,
        'referenced_kept':      n_referenced,
    }


# ════════════════════════════════════════════════════════════
# 3. sqlite jobs.db — 老的 job 记录行
# ════════════════════════════════════════════════════════════
def cleanup_db(retain_days: Optional[int] = None,
               *, dry_run: bool = False) -> dict:
    """删 jobs.db 里的老行 (终态 + 超过保留期), 删前整行导出到留档区
    保留 queued/running 永不动 (那是活的)

    行没了 = 网页任务列表里查不到, 但 .archive/db/jobs_*.jsonl 里留着整行,
    产物文件也在留档区, 有人回头问"我那单的表呢"还能对上号。
    """
    if retain_days is None:
        retain_days = settings.RETAIN_DB_DAYS

    cutoff = (_now() - timedelta(days=retain_days)).isoformat(timespec='seconds')
    with sqlite3.connect(str(settings.DB_PATH), isolation_level=None) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('done','error','cancelled') "
            "AND created_at < ?",
            (cutoff,),
        ).fetchone()
        n = rows[0] if rows else 0
        if not dry_run and n > 0:
            try:                                  # 先导出整行, 导不出来就不删
                old = c.execute(
                    "SELECT * FROM jobs WHERE status IN ('done','error','cancelled') "
                    "AND created_at < ?", (cutoff,)).fetchall()
                dump = archive.ARCHIVE_ROOT / 'db' / \
                    f'jobs_{_now().strftime("%Y%m%d-%H%M%S")}.jsonl'
                dump.parent.mkdir(parents=True, exist_ok=True)
                with open(dump, 'w', encoding='utf-8') as f:
                    for r in old:
                        f.write(json.dumps(dict(r), ensure_ascii=False) + '\n')
                _log(f'db 留档 {len(old)} 行 → {dump.name}')
            except Exception as e:
                _log(f'db 留档失败, 本轮不删行: {e}')
                return {'db_rows_deleted': 0, 'db_retain_days': retain_days,
                        'db_cutoff': cutoff, 'db_archive_error': str(e)[:200]}
            c.execute(
                "DELETE FROM jobs WHERE status IN ('done','error','cancelled') "
                "AND created_at < ?",
                (cutoff,),
            )
            # VACUUM 回收磁盘
            try:
                c.execute('VACUUM')
            except Exception:
                pass

    return {
        'db_rows_deleted': n,
        'db_retain_days':  retain_days,
        'db_cutoff':       cutoff,
    }


# ════════════════════════════════════════════════════════════
# 4. 入口
# ════════════════════════════════════════════════════════════
def cleanup_all(*, dry_run: bool = False) -> dict:
    """跑全部 3 个清理. 串行, 因为它们之间有依赖
    (先清 output 文件 → 再清 db 行, 否则 db 提早消失会让 output 误判孤儿)"""
    started = _now()
    r1 = cleanup_outputs(dry_run=dry_run)
    r2 = cleanup_uploads(dry_run=dry_run)
    r3 = cleanup_db(dry_run=dry_run)
    res = {**r1, **r2, **r3,
           'dry_run': dry_run,
           'started_at': started.isoformat(timespec='seconds'),
           'finished_at': _now().isoformat(timespec='seconds'),
           'elapsed_s': round((_now() - started).total_seconds(), 2)}

    total_bytes = (res.get('output_bytes_freed', 0) +
                   res.get('upload_bytes_freed', 0))
    # 键名沿用(外部接口), 但语义是"下架挪走"而不是"腾出磁盘" —— 文件还在留档区占着
    res['total_bytes_freed'] = total_bytes
    res['total_mb_freed']   = round(total_bytes / 1024 / 1024, 1)
    res['mode']             = 'archive'          # 不真删, 挪进 .archive/
    res['archive_dir']      = str(archive.ARCHIVE_ROOT)
    res['archive_mb_total'] = round(archive.archive_bytes() / 1024 / 1024, 1)

    tag = 'DRY-RUN' if dry_run else 'EXECUTED'
    _log(f'[{tag}] cleanup_all(留档模式): '
         f'output={r1["output_files_deleted"]}f+{r1["output_dirs_deleted"]}d '
         f'upload={r2["upload_files_deleted"]}f '
         f'db={r3["db_rows_deleted"]}rows '
         f'留档={res["total_mb_freed"]}MB (留档区累计 {res["archive_mb_total"]}MB) '
         f'in {res["elapsed_s"]}s')
    return res
