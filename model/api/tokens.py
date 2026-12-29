# -*- coding: utf-8 -*-
"""api/tokens.py — 用户个人 API token (2026-10-27)

为什么有它: 以前外部调用一律用 .env 里那一个主 token, 写进文档、发给谁都是同一个,
一处泄露全站失守, 也分不清是谁在调。现在:
  - 主 token 只留在服务器上 (Streamlit 后台调 API、运维脚本用), 不再发给任何人;
  - 外部用户在网页「API 接入」按功能下载 notebook 包, 包里内置的是【他自己的】token:
    绑定登录邮箱、有有效期、可吊销, 只能调 notebook 用到的那几个接口, 只能碰自己的数据和任务。

库里只存 sha256(token), 明文只在签发那一刻返回一次。
身份派生与 app.py 的 _client_id / _user_key 逐字一致 (线上用户空间已按此命名, 不要改),
这样 notebook 传的文件、跑的任务和网页上是同一个人的同一份。
"""
import hashlib
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import settings

TOKEN_PREFIX = 'yzs_'
DEFAULT_TTL_DAYS = 90


def client_id_of(email: str) -> str:
    """= app.py._client_id(): 任务归属 (jobs.created_by)。"""
    return 'u-' + hashlib.sha1(email.encode()).hexdigest()[:16]


def user_key_of(email: str) -> str:
    """= app.py._user_key(): 用户空间目录名。"""
    return re.sub(r'[^a-z0-9._-]+', '_', email.lower()) + '-' + hashlib.sha1(email.encode()).hexdigest()[:8]


def space_prefixes(user_key: str) -> dict:
    """各数据区里该用户的空间 (data/ 相对路径, 末尾带 /)。"""
    return {
        'storage':      f'用户空间/{user_key}/',                 # 风光储 / 独储 / 考核主数据
        'kaohe_incr':   f'kaohe_incr/用户空间/{user_key}/',      # 考核增量数据
        'green_direct': f'green_direct/用户空间/{user_key}/',    # 绿电直连标准输入
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec='seconds')


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _conn():
    c = sqlite3.connect(str(settings.DB_PATH), isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA journal_mode=WAL')
    return c


def init_db():
    with _conn() as c:
        c.execute('''
            CREATE TABLE IF NOT EXISTS api_tokens (
                token_id     TEXT PRIMARY KEY,   -- 对外展示/吊销用的短编号 (不是 token 本身)
                token_hash   TEXT NOT NULL UNIQUE,
                email        TEXT NOT NULL,
                client_id    TEXT NOT NULL,
                user_key     TEXT NOT NULL,
                kind         TEXT,               -- 签发时选的功能 (仅记录, 不限制)
                label        TEXT,
                created_at   TEXT NOT NULL,
                expires_at   TEXT NOT NULL,
                revoked_at   TEXT,
                last_used_at TEXT,
                issued_by    TEXT                -- 谁点的签发 (本人 / 管理员邮箱)
            )
        ''')
        c.execute('CREATE INDEX IF NOT EXISTS idx_tok_email ON api_tokens(email)')


def issue(email: str, kind: str = '', label: str = '', days: int = DEFAULT_TTL_DAYS,
          issued_by: str = '') -> dict:
    """签发一个新 token。返回含明文 token 的 dict —— 明文只此一次, 库里不存。"""
    email = (email or '').strip()
    if '@' not in email:
        raise ValueError(f'邮箱不合法: {email!r}')
    days = max(1, min(int(days or DEFAULT_TTL_DAYS), 365))
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    now = _now()
    row = {
        'token_id': secrets.token_hex(4),
        'token_hash': _hash(token),
        'email': email,
        'client_id': client_id_of(email),
        'user_key': user_key_of(email),
        'kind': kind or '',
        'label': label or '',
        'created_at': _iso(now),
        'expires_at': _iso(now + timedelta(days=days)),
        'issued_by': issued_by or email,
    }
    with _conn() as c:
        c.execute('''INSERT INTO api_tokens
            (token_id, token_hash, email, client_id, user_key, kind, label, created_at, expires_at, issued_by)
            VALUES (:token_id, :token_hash, :email, :client_id, :user_key, :kind, :label,
                    :created_at, :expires_at, :issued_by)''', row)
    out = _public(row)
    out['token'] = token
    return out


def check(token: str) -> tuple[Optional[dict], str]:
    """校验 token。返回 (身份 dict, '') 或 (None, 失败原因)。不是 yzs_ 前缀的直接 (None, '')。"""
    if not token or not token.startswith(TOKEN_PREFIX):
        return None, ''
    with _conn() as c:
        r = c.execute('SELECT * FROM api_tokens WHERE token_hash=?', (_hash(token),)).fetchone()
        if not r:
            return None, 'token 无效'
        r = dict(r)
        if r.get('revoked_at'):
            return None, f'token 已于 {r["revoked_at"][:10]} 吊销, 请到网页「API 接入」重新下载'
        if r['expires_at'] <= _iso(_now()):
            return None, f'token 已于 {r["expires_at"][:10]} 过期, 请到网页「API 接入」重新下载'
        # last_used 精确到分钟就够, 同一分钟内不重复写库
        now = _iso(_now())
        if (r.get('last_used_at') or '')[:16] != now[:16]:
            c.execute('UPDATE api_tokens SET last_used_at=? WHERE token_id=?', (now, r['token_id']))
            r['last_used_at'] = now
    return _public(r), ''


def list_tokens(email: Optional[str] = None, include_inactive: bool = False) -> list[dict]:
    sql, args = 'SELECT * FROM api_tokens', []
    conds = []
    if email:
        conds.append('lower(email)=lower(?)'); args.append(email)
    if not include_inactive:
        conds.append('revoked_at IS NULL'); conds.append('expires_at > ?'); args.append(_iso(_now()))
    if conds:
        sql += ' WHERE ' + ' AND '.join(conds)
    sql += ' ORDER BY created_at DESC'
    with _conn() as c:
        return [_public(dict(r)) for r in c.execute(sql, args).fetchall()]


def revoke(token_id: str, email: Optional[str] = None) -> bool:
    """吊销。给了 email 时只能吊销该邮箱自己的 token。"""
    sql, args = 'UPDATE api_tokens SET revoked_at=? WHERE token_id=? AND revoked_at IS NULL', [_iso(_now()), token_id]
    if email:
        sql += ' AND lower(email)=lower(?)'; args.append(email)
    with _conn() as c:
        return c.execute(sql, args).rowcount > 0


def _public(r: dict) -> dict:
    return {k: r.get(k) for k in ('token_id', 'email', 'client_id', 'user_key', 'kind', 'label',
                                  'created_at', 'expires_at', 'revoked_at', 'last_used_at', 'issued_by')}
