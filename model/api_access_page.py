# -*- coding: utf-8 -*-
"""网页「API 接入」栏目 (2026-10-27)

选功能 → 签发绑定登录邮箱的个人 token → 下载 token 内建的 notebook + 参考输入 zip。
主 token 只在服务器 (本进程调 /admin/tokens 用), 不出现在页面和 zip 里。
token 存储与权限见 api/tokens.py、api/auth.py; zip 内容见 api/sdk_bundle.py。
"""
import os
from datetime import datetime

import pandas as pd
import streamlit as st

from api.sdk_bundle import KINDS, build_bundle

PUBLIC_API_URL = os.environ.get('API_PUBLIC_URL', 'http://127.0.0.1:18900').strip().rstrip('/')


def _fmt(ts):
    if not ts:
        return '—'
    try:
        return datetime.fromisoformat(ts).astimezone().strftime('%Y-%m-%d %H:%M')
    except Exception:
        return str(ts)[:16]


def render(login_email, is_admin, via_cf, api_get, api_post, api_delete):
    st.markdown('### API 接入')
    st.caption('选好功能，下载一个可以直接运行的 notebook 包（内置你的个人 token 和参考输入）。'
               '在自己电脑上用 Jupyter / VS Code 打开，从上到下运行即可调用平台测算，结果和网页上是同一套。')

    # ── 身份: 登录邮箱; 管理员 / 本机直连可代他人签发 ──
    can_proxy = is_admin or not via_cf
    if login_email and not can_proxy:
        email = login_email
        st.markdown(f'当前登录：**{email}**')
    elif can_proxy:
        email = st.text_input('为哪个邮箱签发', value=login_email or '',
                              help='管理员 / 本机直连可以给别人签发；token 绑定这个邮箱，'
                                   '对方用它跑的任务在网页上登录同一邮箱能看到。').strip()
        st.caption('管理员模式' if is_admin else '本机直连（未经 Cloudflare 登录）')
    else:
        st.error('没有拿到登录身份（Cf-Access-Authenticated-User-Email），不能签发 token。请从 app.yazishen0536.blog 登录后再来。')
        return

    kind = st.radio('功能', list(KINDS), format_func=lambda k: KINDS[k]['title'], key='apiacc_kind')
    st.info(f"{KINDS[kind]['blurb']}  \n参考输入：`{KINDS[kind]['sample'].name}` · 运行时间{KINDS[kind]['runtime']}")
    days = st.select_slider('token 有效期', options=[30, 90, 180], value=90, format_func=lambda d: f'{d} 天',
                            key='apiacc_days')

    if st.button('生成 notebook 包', type='primary', key='apiacc_go', disabled=not email):
        r = api_post('/admin/tokens', json_={'email': email, 'kind': kind, 'label': KINDS[kind]['title'],
                                             'days': int(days), 'issued_by': login_email or 'local'})
        if r.status_code != 200:
            st.error(f'签发失败 ({r.status_code}): {r.text[:300]}')
        else:
            t = r.json()
            name, data = build_bundle(kind, t['token'], PUBLIC_API_URL, t['email'], t['expires_at'])
            st.session_state['apiacc_zip'] = (name, data, t['token_id'], t['expires_at'])

    if st.session_state.get('apiacc_zip'):
        name, data, tid, exp = st.session_state['apiacc_zip']
        st.success(f'已生成（token 编号 {tid}，{exp[:10]} 到期）。每点一次「生成」都会签发一个新 token，旧的照常有效，不用了在下面吊销。')
        st.download_button(f'下载 {name}', data=data, file_name=name, mime='application/zip',
                           type='primary', key='apiacc_dl')

    st.markdown('**安全说明**')
    st.caption('包里的 token 只属于这个邮箱：只能上传到该邮箱自己的空间、只能看自己的任务、只开放 notebook 用到的几个接口'
               '（上传、提交测算、查任务、下结果），到期自动失效。zip 泄露了就在下面吊销，别人不受影响。')

    # ── 已签发的 token ──
    if not email:
        return
    st.markdown(f'**{email} 的有效 token**')
    r = api_get('/admin/tokens', params={'email': email})
    if r.status_code != 200:
        st.warning(f'读取 token 列表失败 ({r.status_code}): {r.text[:200]}')
        return
    rows = r.json()
    if not rows:
        st.caption('暂无。')
        return
    df = pd.DataFrame([{'编号': x['token_id'],
                        '功能': KINDS.get(x.get('kind') or '', {}).get('title', x.get('label') or ''),
                        '签发时间': _fmt(x['created_at']), '到期': _fmt(x['expires_at']),
                        '最近使用': _fmt(x.get('last_used_at')), '签发人': x.get('issued_by') or ''} for x in rows])
    st.dataframe(df, hide_index=True, width='stretch')
    c1, c2 = st.columns([3, 1])
    tid = c1.selectbox('吊销哪一个', [x['token_id'] for x in rows], key='apiacc_rev_sel',
                       format_func=lambda i: f"{i} · " + next((d['功能'] for _, d in df.iterrows() if d['编号'] == i), ''))
    if c2.button('吊销', key='apiacc_rev_go', width='stretch'):
        rr = api_delete(f'/admin/tokens/{tid}', params={'email': email})
        if rr.status_code == 200:
            st.success(f'已吊销 {tid}，用它的 notebook 会收到 401。')
            st.rerun()
        else:
            st.error(f'吊销失败 ({rr.status_code}): {rr.text[:200]}')
