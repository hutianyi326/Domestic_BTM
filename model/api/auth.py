# -*- coding: utf-8 -*-
"""api/auth.py — 鉴权

A 模式: 全部放行 (无鉴权)
B 模式: X-API-Token 二选一
  - 主 token (= settings.API_TOKEN): 服务器自用 (Streamlit 后台 / 运维脚本), 全部端点;
  - 用户 token (yzs_ 前缀, 见 api/tokens.py): 网页「API 接入」下载的 notebook 包内置,
    只放行 USER_ALLOWED 里的端点, 身份由服务端按 token 定死 (X-Client-Id 被改写成本人,
    数据路径只许落在本人用户空间, 任务只看本人的) —— 调用方塞什么 header 都冒充不了别人。

设计目的: 路由侧用 Depends(require_auth) 即可, 主 token 的老调用方式不受影响。
"""
import contextvars
import json
import re
import secrets

from fastapi import Header, HTTPException, status
from . import settings, tokens

# 当前请求的用户 token 身份 (主 token / A 模式 / 没带 token 时为 None), 由 UserTokenMiddleware 设置
current_user: contextvars.ContextVar = contextvars.ContextVar('current_user', default=None)
_auth_error: contextvars.ContextVar = contextvars.ContextVar('auth_error', default='')

# 用户 token 能调的端点 (method, path 正则) —— 就是 notebook 用到的那几个, 其余一律 403
USER_ALLOWED = [
    ('GET',    r'/health'),
    ('GET',    r'/me'),
    ('GET',    r'/me/files'),
    ('POST',   r'/me/files'),
    ('POST',   r'/jobs'),                                  # 风光储 / 独立储能
    ('POST',   r'/kaohe/sizing'),                          # 考核模拟(免考核)定容
    ('POST',   r'/green-direct/standard-size-reverse'),    # 绿电直连 定容→反价
    ('GET',    r'/jobs'),
    ('GET',    r'/jobs/[^/]+'),
    ('DELETE', r'/jobs/[^/]+'),                            # 只许取消, hard 删除在路由里拦
    ('GET',    r'/jobs/[^/]+/(result|log|stream|files)'),
    ('GET',    r'/jobs/[^/]+/files/.+'),
]
_USER_ALLOWED_RE = [(m, re.compile(p)) for m, p in USER_ALLOWED]


def user() -> dict | None:
    """当前请求的用户 token 身份; 主 token / A 模式返回 None。"""
    return current_user.get()


def _is_master(tok: str | None) -> bool:
    return bool(tok) and bool(settings.API_TOKEN) and secrets.compare_digest(tok, settings.API_TOKEN)


async def require_auth(x_api_token: str | None = Header(default=None)):
    if settings.MODE == 'A':
        return  # 本机 daemon, 无鉴权
    if not settings.API_TOKEN:
        # B 模式但没设 token → 启动时已检测; 这里再兜一次
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR,
                            'API_TOKEN 未配置, 拒绝服务')
    if _is_master(x_api_token) or current_user.get():
        return
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, _auth_error.get() or 'invalid X-API-Token')


async def require_master(x_api_token: str | None = Header(default=None)):
    """只认主 token (签发/吊销用户 token 等管理端点)。"""
    if settings.MODE == 'A':
        return
    if not _is_master(x_api_token):
        raise HTTPException(status.HTTP_403_FORBIDDEN, '需要主 token')


class UserTokenMiddleware:
    """纯 ASGI 中间件: 识别用户 token → 白名单 → 改写 X-Client-Id → 设 current_user。

    放在路由之前做, 是因为各路由直接用 Header(alias='X-Client-Id') 取归属,
    在这里改写一次, 所有路由自动按本人归属, 不用逐个改。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http' or settings.MODE == 'A':
            return await self.app(scope, receive, send)
        hdrs = scope.get('headers') or []
        tok = next((v.decode('latin-1') for k, v in hdrs if k == b'x-api-token'), None)
        if not tok or _is_master(tok):
            return await self.app(scope, receive, send)

        ident, why = tokens.check(tok)
        if not ident:
            t = _auth_error.set(why)
            try:
                return await self.app(scope, receive, send)   # 交给 require_auth 报 401 (免鉴权端点照常)
            finally:
                _auth_error.reset(t)

        method, path = scope.get('method', 'GET').upper(), scope.get('path', '')
        if not any(m == method and r.fullmatch(path) for m, r in _USER_ALLOWED_RE):
            body = json.dumps({'detail': f'个人 token 不能调用 {method} {path}; '
                                         '只开放 notebook 用到的接口(上传、提交测算、查任务、下结果)'},
                              ensure_ascii=False).encode()
            await send({'type': 'http.response.start', 'status': 403,
                        'headers': [(b'content-type', b'application/json; charset=utf-8'),
                                    (b'content-length', str(len(body)).encode())]})
            await send({'type': 'http.response.body', 'body': body})
            return

        scope = dict(scope)
        scope['headers'] = [(k, v) for k, v in hdrs if k != b'x-client-id'] + \
                           [(b'x-client-id', ident['client_id'].encode())]
        t = current_user.set(ident)
        try:
            await self.app(scope, receive, send)
        finally:
            current_user.reset(t)
