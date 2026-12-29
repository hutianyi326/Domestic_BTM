# -*- coding: utf-8 -*-
"""api/store.py — sqlite jobs 表 (无 ORM, 标准库)"""
import sqlite3
import json
import time
from datetime import datetime, timezone
from typing import Optional, Any
from . import settings


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _conn():
    c = sqlite3.connect(str(settings.DB_PATH), isolation_level=None,
                        check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def init_db():
    with _conn() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS jobs (
                job_id      TEXT PRIMARY KEY,
                status      TEXT NOT NULL,
                created_at  TEXT NOT NULL,
                started_at  TEXT,
                ended_at    TEXT,
                request     TEXT NOT NULL,    -- JobSubmit JSON
                progress    TEXT,             -- 最新 [PROGRESS] JSON
                error       TEXT,
                files       TEXT,             -- list[str] JSON
                result_json TEXT,             -- result_*.json 文件名
                pid         INTEGER,          -- subprocess pid
                created_by  TEXT              -- B 模式用 (token 摘要)
            )
        ''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_status ON jobs(status)')
        c.execute('CREATE INDEX IF NOT EXISTS idx_created ON jobs(created_at)')


def create(job_id: str, request: dict, created_by: Optional[str] = None):
    with _conn() as c:
        c.execute('''INSERT INTO jobs
            (job_id, status, created_at, request, created_by)
            VALUES (?, 'queued', ?, ?, ?)''',
            (job_id, _now(), json.dumps(request, ensure_ascii=False), created_by))


def get(job_id: str) -> Optional[dict]:
    with _conn() as c:
        r = c.execute('SELECT * FROM jobs WHERE job_id=?', (job_id,)).fetchone()
        return _row_to_dict(r) if r else None


def list_jobs(status: Optional[str] = None, limit: int = 50,
              client_id: Optional[str] = None) -> list[dict]:
    """列出 job. client_id 给定时只返回该 owner 的 job (B 模式多用户隔离)."""
    with _conn() as c:
        sql  = 'SELECT * FROM jobs'
        conds, args = [], []
        if status:
            conds.append('status=?'); args.append(status)
        if client_id:
            conds.append('created_by=?'); args.append(client_id)
        if conds:
            sql += ' WHERE ' + ' AND '.join(conds)
        sql += ' ORDER BY created_at DESC LIMIT ?'
        args.append(limit)
        return [_row_to_dict(r) for r in c.execute(sql, args).fetchall()]


def mark_running(job_id: str, pid: Optional[int] = None):
    with _conn() as c:
        c.execute('UPDATE jobs SET status=?, started_at=?, pid=? WHERE job_id=?',
                  ('running', _now(), pid, job_id))


def update_progress(job_id: str, progress: dict):
    with _conn() as c:
        c.execute('UPDATE jobs SET progress=? WHERE job_id=?',
                  (json.dumps(progress, ensure_ascii=False), job_id))


def mark_done(job_id: str, files: list[str], result_json: Optional[str]):
    with _conn() as c:
        c.execute('''UPDATE jobs
            SET status='done', ended_at=?, files=?, result_json=?
            WHERE job_id=?''',
            (_now(), json.dumps(files), result_json, job_id))


def mark_error(job_id: str, error: str):
    with _conn() as c:
        c.execute('''UPDATE jobs
            SET status='error', ended_at=?, error=? WHERE job_id=?''',
            (_now(), error[:8000], job_id))


def mark_cancelled(job_id: str):
    with _conn() as c:
        c.execute('''UPDATE jobs
            SET status='cancelled', ended_at=? WHERE job_id=?''',
            (_now(), job_id))


def delete(job_id: str):
    with _conn() as c:
        c.execute('DELETE FROM jobs WHERE job_id=?', (job_id,))


def _row_to_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ('request', 'progress', 'files'):
        if d.get(k):
            try: d[k] = json.loads(d[k])
            except Exception: pass
    return d
