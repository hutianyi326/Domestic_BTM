# -*- coding: utf-8 -*-
"""api/main.py — FastAPI 路由"""
import sys
import json
import uuid
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

# Windows 必须用 ProactorEventLoop 才能跑 asyncio.create_subprocess_exec
# 否则 NotImplementedError (SelectorEventLoop 不支持 subprocess)
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import base64
from fastapi import FastAPI, Depends, HTTPException, status, Body, Header, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse, StreamingResponse, JSONResponse,
    HTMLResponse, PlainTextResponse,
)

from . import settings, store, worker, cleanup, archive, tokens
from .auth import require_auth, require_master, UserTokenMiddleware, user as _user
from .models import (
    JobSubmit, JobStatus, DatasetInfo, HealthResp,
    SizingCfg, ScenarioCfg, FinanceCfg,
    FinanceQuickReq, FinanceQuickResp,
    GreenDirectCfg, QuoteBackReq,
    StandardSizingReq, StandardPriceReq, StandardJointReq, StandardSelfInvestReq, StandardSizeReverseReq,
    KaoheSizingReq,
    MPCStepReq, MPCStepResp, MPCBacktestReq,
    DatasetPrecheckReq, KaohePrecheckReq, KaoheMpcSizingReq,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.MODE == 'B' and not settings.API_TOKEN:
        raise RuntimeError('B 模式需设置环境变量 API_TOKEN')
    tokens.init_db()
    await worker.start_worker()
    yield


_APP_DESCRIPTION = f"""
**光储一体 / 独立储能 优化定容 API**
当前模式: **{settings.MODE}** (A=本机无鉴权 / B=公网 +token)

## 三种文档入口
| 入口 | URL | 用途 |
|---|---|---|
| 完整接口手册 | [`/reference`](/reference) | 浏览器友好 HTML, 含 curl/Python 示例、F 公式拆解、字段语义 |
| Swagger 交互式 | [`/docs`](/docs) | 直接在浏览器发请求测试每个端点 |
| ReDoc 静态 | [`/redoc`](/redoc) | 更适合通读的静态文档 |
| 原始 Markdown | [`/reference.md`](/reference.md) | 可下载/二次加工 |

> 鉴权: B 模式除 `/health` 外都需要 header `X-API-Token: <token>`。
> 外部用户: 到网页「API 接入」按功能下载 notebook 包, 包里内置**个人 token**(绑定登录邮箱、90 天有效、可吊销,
> 只能调 notebook 用到的接口、只碰本人的数据和任务)。主 token 只留在服务器上, 不对外发。
"""

app = FastAPI(
    title='光储一体优化定容 API',
    version='0.2.0',
    description=_APP_DESCRIPTION,
    lifespan=lifespan,
)
app.add_middleware(UserTokenMiddleware)   # 个人 token: 白名单 + 身份定死 (api/auth.py)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_methods=['*'],
    allow_headers=['*'],
)


# ══════════════════════════════════════════════════════════════
# 接口手册 (免鉴权: 公开接口文档, 不暴露任何运行时数据)
# ══════════════════════════════════════════════════════════════
_REFERENCE_MD = settings.API_DIR / 'API_REFERENCE.md'

# GitHub-flavored 风格的最小 CSS, 不引外部资源 (国内可用)
_REFERENCE_HTML_TPL = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>光储一体 API 接口手册</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",PingFang SC,Hiragino Sans GB,Microsoft YaHei,sans-serif;max-width:980px;margin:2rem auto;padding:0 1.5rem;line-height:1.6;color:#24292f}
h1,h2,h3,h4{border-bottom:1px solid #eaecef;padding-bottom:.3em;margin-top:1.8em}
h1{font-size:2em}h2{font-size:1.5em}h3{font-size:1.25em}h4{font-size:1em;border-bottom:none}
code{background:#f6f8fa;padding:.2em .4em;border-radius:6px;font-size:85%;font-family:SF Mono,Monaco,Menlo,Consolas,monospace}
pre{background:#f6f8fa;padding:1rem;border-radius:6px;overflow:auto;line-height:1.45}
pre code{background:transparent;padding:0;font-size:.92em}
table{border-collapse:collapse;display:block;overflow:auto;margin:1em 0;max-width:100%}
table th,table td{border:1px solid #d0d7de;padding:6px 13px;vertical-align:top}
table th{background:#f6f8fa;font-weight:600;text-align:left}
table tr:nth-child(2n){background:#f6f8fa}
a{color:#0969da;text-decoration:none}a:hover{text-decoration:underline}
blockquote{border-left:4px solid #d0d7de;padding:0 1em;color:#57606a;margin:1em 0}
hr{border:none;border-top:1px solid #d0d7de;margin:2em 0}
.nav{position:sticky;top:0;background:#fff;border-bottom:1px solid #eaecef;padding:.6em 0;margin:-2rem -1.5rem 1.5rem;text-align:center;font-size:.92em}
.nav a{margin:0 .8em}
</style></head><body>
<div class="nav">
<a href="/docs">Swagger 交互式</a>
<a href="/redoc">ReDoc 静态</a>
<a href="/reference.md">原始 Markdown</a>
<a href="/health">健康检查</a>
</div>
__BODY__
</body></html>"""


@app.get('/reference', response_class=HTMLResponse, include_in_schema=True,
         dependencies=[Depends(require_auth)],
         summary='完整接口手册 (HTML 渲染)',
         description='把 `api/API_REFERENCE.md` 渲染成浏览器友好的 HTML。'
                     '包含全部端点的 curl/Python 示例、字段语义、F 公式拆解。'
                     '2026-10-27 起需主 token (曾免鉴权公开, 外部用户改走网页「API 接入」的 notebook 包)。',
         tags=['文档'])
async def serve_reference_html():
    if not _REFERENCE_MD.exists():
        return HTMLResponse(
            '<h1>API_REFERENCE.md 未找到</h1>'
            f'<p>预期路径: {_REFERENCE_MD}</p>',
            status_code=404,
        )
    try:
        import markdown as _md
    except ImportError:
        return HTMLResponse(
            '<h1>缺少 markdown 库</h1>'
            '<p><code>pip install markdown</code></p>',
            status_code=500,
        )
    md_text = _REFERENCE_MD.read_text(encoding='utf-8')
    body = _md.markdown(
        md_text,
        extensions=['tables', 'fenced_code', 'toc', 'nl2br'],
    )
    return HTMLResponse(_REFERENCE_HTML_TPL.replace('__BODY__', body))


@app.get('/reference.md', response_class=PlainTextResponse,
         include_in_schema=True, summary='完整接口手册 (原始 Markdown)',
         dependencies=[Depends(require_auth)],
         description='返回 `API_REFERENCE.md` 原文, 可二次加工/下载。2026-10-27 起需主 token。',
         tags=['文档'])
async def serve_reference_md():
    if not _REFERENCE_MD.exists():
        raise HTTPException(404, f'API_REFERENCE.md 未找到: {_REFERENCE_MD}')
    return PlainTextResponse(
        _REFERENCE_MD.read_text(encoding='utf-8'),
        media_type='text/markdown; charset=utf-8',
    )


# ══════════════════════════════════════════════════════════════
# 健康
# ══════════════════════════════════════════════════════════════
@app.get('/health', response_model=HealthResp)
async def health():
    """免鉴权: 给 Cloudflare Tunnel / 局域网监控做存活探测用"""
    return HealthResp(
        mode=settings.MODE,
        queue_size=worker.get_queue_size(),
        running=worker.get_running(),
    )


# ══════════════════════════════════════════════════════════════
# Datasets (标准数据 xlsx)
# ══════════════════════════════════════════════════════════════
@app.get('/datasets', response_model=list[DatasetInfo],
         dependencies=[Depends(require_auth)])
async def list_datasets():
    out = []
    files = list(settings.DATA_DIR.glob('*.xlsx')) + list(settings.DATA_DIR.glob('*.csv'))
    for f in sorted(files, key=lambda x: x.name):
        # 只隐藏内置的经评模板本体; 不要用"含模板二字"这种宽泛规则 ——
        # 用户照模板命名上传(如 xx_增量数据_模板.xlsx)会"传成功却在列表里看不见"(线上真实反馈)。
        if f.name.startswith('经评模板') or f.name == '经评模板.xlsm':
            continue
        s = f.stat()
        out.append(DatasetInfo(
            name=f.name,
            size_kb=int(s.st_size/1024),
            mtime=datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds'),
        ))
    return out


@app.post('/datasets', response_model=DatasetInfo,
          dependencies=[Depends(require_auth)])
async def upload_dataset(payload: dict = Body(...)):
    """JSON body: {"name": "xxx.xlsx", "content_b64": "<base64>"}.
    无需 multipart 依赖. 也可直接将文件拷贝 to data/ 目录跳过此端点."""
    name = payload.get('name', '')
    b64  = payload.get('content_b64', '')
    if not (name.endswith('.xlsx') or name.endswith('.csv')):
        raise HTTPException(400, '仅接受 .xlsx 或 .csv')
    # 风控: 只允许纯文件名, 禁止路径分隔/.. 逃逸出 DATA_DIR
    if ('/' in name) or ('\\' in name) or ('..' in name) or name.startswith('.'):
        raise HTTPException(400, f'非法文件名: {name}')
    if not b64: raise HTTPException(400, 'content_b64 必填')
    try:
        data = base64.b64decode(b64)
    except Exception as e:
        raise HTTPException(400, f'base64 解码失败: {e}')
    dst = settings.DATA_DIR / name
    if dst.exists():                       # 同名覆盖前先把旧版本留档, 别让上一份凭空消失
        try:
            archive.archive_path(dst, reason='上传同名覆盖 /datasets')
        except Exception as e:
            raise HTTPException(500, f'旧同名文件留档失败, 本次没上传: {e}')
    dst.write_bytes(data)
    s = dst.stat()
    return DatasetInfo(
        name=dst.name, size_kb=int(s.st_size/1024),
        mtime=datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds'),
    )


@app.get('/datasets/{name}/columns', dependencies=[Depends(require_auth)],
         summary='获取标准数据的列名列表',
         description='给 GUI 列名下拉选择用 (独储上下网电价不同列时需要). '
                     '只列含"价"字的列 (电价列), 全部列见 `all=true`.')
async def dataset_columns(name: str, all: bool = False):
    p = settings.DATA_DIR / name
    if not p.exists() or not (name.endswith('.xlsx') or name.endswith('.csv')):
        raise HTTPException(404, 'dataset not found')
    try:
        import pandas as pd
        if name.endswith('.csv'):
            try:
                df = pd.read_csv(p, header=0, nrows=1)
            except UnicodeDecodeError:
                df = pd.read_csv(p, header=0, nrows=1, encoding='gbk')
        else:
            try:
                df = pd.read_excel(p, sheet_name='标准数据', header=0, nrows=1)
            except (ValueError, KeyError):
                df = pd.read_excel(p, sheet_name=0, header=0, nrows=1)
        cols = [str(c).replace('（', '(').replace('）', ')').strip()
                for c in df.columns]
    except Exception as e:
        raise HTTPException(500, f'读取列名失败: {e}')
    price_cols = [c for c in cols if '价' in c]
    return {
        'all_columns':   cols,
        'price_columns': price_cols,
    } if all else {'price_columns': price_cols}


_ROWS_CACHE: dict = {}          # {abs_path: (mtime, size, df, time_cols)} 最多留 4 份
_ROWS_MAX_LIMIT = 10000


def _rows_load(p: Path):
    """读标准数据成 DataFrame (只读, 不改原檔), 并加一列内部 '__ts' 作时间过滤用。"""
    import pandas as pd
    st = p.stat()
    key = str(p)
    hit = _ROWS_CACHE.get(key)
    if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
        return hit[2], hit[3]
    if p.suffix.lower() == '.csv':
        try:
            df = pd.read_csv(p, header=0)
        except UnicodeDecodeError:
            df = pd.read_csv(p, header=0, encoding='gbk')
    else:
        try:
            df = pd.read_excel(p, sheet_name='标准数据', header=0)
        except (ValueError, KeyError):
            df = pd.read_excel(p, sheet_name=0, header=0)
    df.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in df.columns]
    df = df.loc[:, [not c.startswith('Unnamed:') or df[c].notna().any() for c in df.columns]]

    # 时间轴: 单列时间戳 / 日期+时(整数小时) / 日期+时间(HH:MM)
    ts, time_cols = None, []
    cols = list(df.columns)
    single = [c for c in cols if c in ('时间', '时间戳', 'datetime', 'ts', 'time', '日期时间')]
    if single:
        t = pd.to_datetime(df[single[0]], errors='coerce')
        if t.notna().mean() > 0.9:
            ts, time_cols = t, [single[0]]
    dcol = next((c for c in ('日期', 'date') if c in cols), None)
    if ts is None and dcol is not None:
        d = pd.to_datetime(df[dcol], errors='coerce').dt.normalize()
        hcol = next((c for c in ('时', '小时', 'hour') if c in cols), None)
        mcol = next((c for c in ('时间', '时刻', '时分') if c in cols), None)
        scol = 'slot' if 'slot' in cols else None
        if hcol is not None:
            ts, time_cols = d + pd.to_timedelta(pd.to_numeric(df[hcol], errors='coerce'), unit='h'), [dcol, hcol]
        elif mcol is not None:
            s = df[mcol].astype(str).str.strip().str.slice(0, 8)
            td = pd.to_timedelta(s.where(s.str.count(':') == 2, s + ':00'), errors='coerce')
            ts, time_cols = d + td, [dcol, mcol]
        elif scol is not None:          # slot: 每天最大序号 ≥24 视为 15 分钟槽, 否则整点
            n = pd.to_numeric(df[scol], errors='coerce')
            step = 15 if (n.max() or 0) >= 24 else 60
            ts, time_cols = d + pd.to_timedelta(n * step, unit='m'), [dcol, scol]
        else:
            full = pd.to_datetime(df[dcol], errors='coerce')
            ts, time_cols = full, [dcol]
    if ts is None:
        first = pd.to_datetime(df[cols[0]], errors='coerce') if cols else None
        if first is not None and first.notna().mean() > 0.9:
            ts, time_cols = first, [cols[0]]
    df = df.copy()
    df['__ts'] = ts if ts is not None else pd.NaT
    if len(_ROWS_CACHE) >= 4:
        _ROWS_CACHE.pop(next(iter(_ROWS_CACHE)))
    _ROWS_CACHE[key] = (st.st_mtime, st.st_size, df, time_cols)
    return df, time_cols


def _rows_parse_bound(s: str, is_to: bool):
    import pandas as pd
    s = (s or '').strip()
    if not s:
        return None
    try:
        t = pd.Timestamp(s)
    except Exception:
        raise HTTPException(400, f'时间格式看不懂: {s} (用 2026-03-01 或 2026-03-01T08:00)')
    if t.tzinfo is not None:
        t = t.tz_convert('Asia/Shanghai').tz_localize(None)
    if is_to and len(s) <= 10:            # to 只给日期 → 含当天整天
        t = t + pd.Timedelta(days=1)
    return t


def _rows_jsonable(v):
    import math
    import pandas as pd
    if v is None:
        return None
    if isinstance(v, float):
        return None if math.isnan(v) or math.isinf(v) else v
    if isinstance(v, pd.Timestamp):
        return None if pd.isna(v) else (v.date().isoformat() if v == v.normalize() else v.isoformat())
    if hasattr(v, 'item'):                # numpy 标量
        try:
            return _rows_jsonable(v.item())
        except Exception:
            pass
    if hasattr(v, 'isoformat'):
        return v.isoformat()
    try:
        if pd.isna(v):
            return None
    except Exception:
        pass
    return v


@app.get('/datasets/{name:path}/rows', dependencies=[Depends(require_auth)],
         summary='读取标准数据集的行 (只读)',
         description='按行读 data/ 下的标准数据 xlsx/csv (name 可带子目录, 如 `绿电直连/xx.xlsx`), 不改原檔。'
                     'query: `cols` 逗号分隔列名 (缺省全部, 时间列总会带上); `from`/`to` 时间范围 '
                     '(from 含, to 不含; to 只写日期时含当天整天); `limit` 默认 1000、上限 10000; `offset` 分页。'
                     '返回 {columns, units, time_columns, rows(每行一个对象), total(过滤后行数), offset, '
                     'truncated, next_offset}。时间轴支持单列时间戳 / 日期+时(整数小时) / 日期+时间(HH:MM)。')
async def dataset_rows(name: str, cols: str = '', limit: int = 1000, offset: int = 0,
                       from_: str = Query('', alias='from'), to: str = ''):
    from fastapi.concurrency import run_in_threadpool
    if not (name.lower().endswith('.xlsx') or name.lower().endswith('.csv')):
        raise HTTPException(404, 'dataset not found (只支持 .xlsx/.csv)')
    if '经评模板' in Path(name).name:
        raise HTTPException(404, 'dataset not found')
    p = _validate_data_path(name, 'name')
    if limit < 1 or offset < 0:
        raise HTTPException(400, 'limit 须 ≥1, offset 须 ≥0')
    limit = min(int(limit), _ROWS_MAX_LIMIT)
    t0, t1 = _rows_parse_bound(from_, False), _rows_parse_bound(to, True)

    def _work():
        df, time_cols = _rows_load(p)
        all_cols = [c for c in df.columns if c != '__ts']
        if cols.strip():
            want = [c.strip().replace('（', '(').replace('）', ')') for c in cols.split(',') if c.strip()]
            bad = [c for c in want if c not in all_cols]
            if bad:
                raise HTTPException(400, f'没有这些列: {bad}; 可用列: {all_cols}')
            sel = [c for c in time_cols if c not in want] + want
        else:
            sel = all_cols
        sub = df
        if t0 is not None or t1 is not None:
            if sub['__ts'].isna().all():
                raise HTTPException(400, f'这份数据认不出时间列, 不能按 from/to 过滤; 列: {all_cols}')
            m = sub['__ts'].notna()
            if t0 is not None:
                m &= sub['__ts'] >= t0
            if t1 is not None:
                m &= sub['__ts'] < t1
            sub = sub[m]
        total = int(len(sub))
        page = sub.iloc[offset:offset + limit][sel]
        rows = [{c: _rows_jsonable(v) for c, v in zip(sel, r)} for r in page.itertuples(index=False, name=None)]
        end = offset + len(rows)
        units = {}
        for c in sel:
            if c.endswith(')') and '(' in c:
                units[c] = c[c.rindex('(') + 1:-1]
        return {
            'name': name, 'columns': sel, 'units': units, 'time_columns': time_cols,
            'rows': rows, 'total': total, 'offset': offset,
            'truncated': end < total, 'next_offset': end if end < total else None,
        }

    try:
        return await run_in_threadpool(_work)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(500, f'读取失败: {e}')


@app.delete('/datasets/{name}', dependencies=[Depends(require_auth)])
async def delete_dataset(name: str):
    """从列表里移除数据集。不真删 —— 挪进后台留档区 (见 api/archive.py), 用户本地丢了还能取回。"""
    p = settings.DATA_DIR / name
    if not p.exists() or not (name.endswith('.xlsx') or name.endswith('.csv')):
        raise HTTPException(404, 'not found')
    try:
        archive.archive_path(p, reason='API DELETE /datasets')
    except Exception as e:
        raise HTTPException(500, f'留档失败, 文件没动: {e}')
    return {'ok': True, 'archived': True}


# ══════════════════════════════════════════════════════════════
# Jobs
# ══════════════════════════════════════════════════════════════
DEFAULT_SCENARIOS = [
    # A(上帝收益)门槛: 这里的 0.0 只是 pydantic 展示占位 — worker._build_env 把它当"未指定"处理,
    # 实际执行时 run_dual_scenario.py 用 MISC_FEE(等效杂费)兜底, 而非真的 0.
    ScenarioCfg(key='A', name='上帝收益',
                threshold=0.0, block_curt=False,
                daily_lp_mode=False, forbid_simul=False),
    ScenarioCfg(key='B', name='1充1放_0.2门槛',
                threshold=0.20, block_curt=True,
                daily_lp_mode=True, forbid_simul=False),
]


@app.post('/jobs', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)])
async def submit_job(req: JobSubmit,
                     x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    # 校验 dataset(路径带用户空间前缀, 兜底防 .. 越界)
    if req.pv:
        from src.sensitivity.schema import PVConfig
        keys=('storage_mode','storage_replace_price','storage_soh_tail','storage_replace_downtime_days')
        try:
            PVConfig.model_validate({k:req.pv[k] for k in keys if k in req.pv})
        except ValueError as exc:
            raise HTTPException(422, f'储能生命周期参数无效: {exc}')
    _validate_data_path(req.dataset, 'dataset')
    for _f in ('chg_price_dataset', 'dis_price_dataset'):
        _v = getattr(req.sizing, _f, None) if req.sizing else None
        if _v:
            _validate_data_path(str(_v), _f)
    if not req.scenarios:
        req.scenarios = DEFAULT_SCENARIOS

    job_id = uuid.uuid4().hex[:12]
    store.create(job_id, req.model_dump(), created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.get('/jobs', response_model=list[JobStatus],
         dependencies=[Depends(require_auth)])
async def list_jobs(status_: str | None = None, limit: int = 50,
                    client_id: str | None = None,
                    x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    """B 模式多用户隔离: header `X-Client-Id` 或 query `client_id` 给定时,
    只返回该 owner 的 job. 没给则返回全部 (兼容老脚本/管理端)."""
    owner = client_id or x_client_id
    if _user():                              # 个人 token: 只看本人, query 里的 client_id 不认
        owner = _user()['client_id']
    return [_to_status(r) for r in store.list_jobs(status_, limit, client_id=owner)]


def _check_owner(rec: dict, x_client_id: str | None):
    """B 模式 owner 校验: 调用方塞了 X-Client-Id 时, 仅当 job 没主人或主人匹配才放行.
    个人 token: 必须是本人的任务 (老的无主任务也不放行)。"""
    if _user():
        if rec.get('created_by') != _user()['client_id']:
            raise HTTPException(404, 'job not found')
        return
    if not x_client_id:
        return  # 老脚本不传 header, 兼容放行
    owner = rec.get('created_by')
    if owner and owner != x_client_id:
        raise HTTPException(404, 'job not found')  # 故意 404 避免 enumeration


@app.get('/jobs/{job_id}', response_model=JobStatus,
         dependencies=[Depends(require_auth)])
async def get_job(job_id: str,
                  x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    return _to_status(rec)


def _validate_data_path(rel: str, field: str = 'standard_input_file') -> Path:
    """校验 data/ 下相对路径(风控): 禁止绝对路径与 .. 逃逸, 须落在 DATA_DIR 内且文件存在。
    返回解析后的绝对路径。用户隔离靠 UI 拼 <区>/用户空间/<key>/ 前缀, 此处兜底防越界。"""
    rel = str(rel or '')
    _parts = rel.replace('\\', '/').split('/')
    if (not rel) or rel.startswith('/') or rel.startswith('\\') or '..' in _parts or (len(rel) > 1 and rel[1] == ':'):
        raise HTTPException(400, f'非法 {field} 路径: {rel}')
    base = settings.DATA_DIR.resolve()
    p = (base / rel).resolve()
    try:
        p.relative_to(base)
    except ValueError:
        raise HTTPException(400, f'{field} 越界: {rel}')
    if not p.exists():
        raise HTTPException(400, f'{field} 不存在: {rel}')
    if _user():                              # 个人 token: 只许用本人用户空间里的文件
        _rel = rel.replace('\\', '/')
        if not any(_rel.startswith(px) for px in tokens.space_prefixes(_user()['user_key']).values()):
            raise HTTPException(403, f'{field} 不在你的用户空间里: {rel} —— 先用 POST /me/files 上传, 用返回的 path')
    return p


def _resolve_output_path(job_id: str, name: str, rec: dict) -> Path:
    """绿电直连 / MPC 任务落 OUT_DIR/<job_id>/<name>, 老任务直接落 OUT_DIR/<name>."""
    req = rec.get('request') or {}
    job_type = req.get('job_type', 'sizing') if isinstance(req, dict) else 'sizing'
    if job_type in ('quote_sensitivity', 'green_direct', 'green_direct_quote', 'mpc_backtest', 'kaohe_sizing', 'kaohe_mpc_sizing',
                    'green_direct_standard_sizing', 'green_direct_standard_price',
                    'green_direct_standard_joint', 'green_direct_standard_self_invest',
                    'green_direct_standard_size_reverse'):
        return settings.OUT_DIR / job_id / name
    return settings.OUT_DIR / name


@app.get('/jobs/{job_id}/result', dependencies=[Depends(require_auth)])
async def get_result(job_id: str,
                     x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    if rec['status'] != 'done':
        raise HTTPException(409, f'job 未完成 (status={rec["status"]})')
    if not rec.get('result_json'):
        raise HTTPException(500, 'result_json 缺失')
    p = _resolve_output_path(job_id, rec['result_json'], rec)
    if not p.exists():
        raise HTTPException(404, 'result.json 文件已被清理')
    return JSONResponse(json.loads(p.read_text(encoding='utf-8')))


@app.get('/jobs/{job_id}/log', dependencies=[Depends(require_auth)])
async def get_log(job_id: str,
                  x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    return JSONResponse({'log': worker.get_log(job_id)})


@app.get('/jobs/{job_id}/stream', dependencies=[Depends(require_auth)])
async def stream_log(job_id: str,
                     x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    q = await worker.subscribe_log(job_id)

    async def gen():
        while True:
            line = await q.get()
            if line is None: break
            yield f'data: {line.rstrip()}\n\n'
        yield 'event: done\ndata: ok\n\n'

    return StreamingResponse(gen(), media_type='text/event-stream')


@app.get('/jobs/{job_id}/files', dependencies=[Depends(require_auth)])
async def list_files(job_id: str,
                     x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    return {'files': rec.get('files') or []}


@app.get('/jobs/{job_id}/files/{name:path}', dependencies=[Depends(require_auth)])
async def download_file(job_id: str, name: str,
                        x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    # 防穿越
    if '..' in name.split('/'):
        raise HTTPException(400, 'name 不合法')
    if name not in (rec.get('files') or []):
        raise HTTPException(404, 'file 不属于该 job')
    p = _resolve_output_path(job_id, name, rec)
    if not p.exists(): raise HTTPException(404, 'file 已删除')
    # 根据扩展名选 mime
    suffix = p.suffix.lower()
    mime = {
        '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        '.html': 'text/html; charset=utf-8',
        '.json': 'application/json',
        '.csv':  'text/csv; charset=utf-8',
    }.get(suffix, 'application/octet-stream')
    # 下载文件名只取 basename, 避免浏览器把子目录算进文件名
    import os as _os
    return FileResponse(p, filename=_os.path.basename(name), media_type=mime)


# ══════════════════════════════════════════════════════════════
# 绿电直连 (1192/650 号文): 定容 + 一口价反求
# ══════════════════════════════════════════════════════════════
_SAMPLES_DIR = settings.GREEN_DIRECT_DIR / 'samples'

@app.get('/green-direct/samples', dependencies=[Depends(require_auth)],
         summary='样例数据文件列表',
         description='返回绿电直连 4 个数据源 (PV/wind/中长期/现货) 的样例文件元数据, 给 GUI 做下载按钮.')
async def green_direct_samples_list():
    if not _SAMPLES_DIR.exists():
        return {'samples': []}
    out = []
    for p in sorted(_SAMPLES_DIR.iterdir()):
        if p.is_file() and p.name != 'README.md':
            out.append({
                'name': p.name,
                'size_kb': round(p.stat().st_size / 1024, 1),
                'desc': {
                    'sample_pv_8760.csv':           '光伏出力曲线 (8760×1 容量因子)',
                    'sample_wind_8760.csv':         '风电出力曲线 (8760×1 容量因子)',
                    'sample_中长期价格_12x24.xlsx': '中长期价格矩阵 (12月×24时)',
                    'sample_现货逐时价_8760.xlsx': '现货逐时价 (8760×1)',
                    'standard_input_template.csv':  '标准输入模板 (含8760h负荷/风/光/电价/变容量)',
                    'standard_input_example.csv':   '标准输入样例 (河北沧州8760h数据)',
                    '绿电直连标准输入_v2.xlsx':       '绿电直连标准输入模板 (v2版，电价/负荷等参数)',
                    '绿电直连标准输入_可行示例.xlsx': '绿电直连标准输入可行性示例 (武威数据)',
                }.get(p.name, ''),
            })
    return {'samples': out}


@app.get('/green-direct/samples/{name}', dependencies=[Depends(require_auth)],
         summary='下载样例数据',
         description='下载 4 个数据源样例文件之一. 让外部用户参考自己怎么填.')
async def green_direct_sample_download(name: str):
    if '/' in name or '..' in name:
        raise HTTPException(400, 'name 不合法')
    p = _SAMPLES_DIR / name
    if not p.exists() or not p.is_file():
        raise HTTPException(404, f'样例文件不存在: {name}')
    mime = ('text/csv' if name.endswith('.csv') else
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    return FileResponse(p, filename=name, media_type=mime)


@app.get('/green-direct/cities', dependencies=[Depends(require_auth)],
         summary='省市坐标查表',
         description='从 src/green_direct/core/geo.py 提取的省市经纬度表 (给 GUI 下拉用).')
async def green_direct_cities():
    import sys as _sys
    if str(settings.GREEN_DIRECT_DIR) not in _sys.path:
        _sys.path.insert(0, str(settings.GREEN_DIRECT_DIR))
    try:
        from core.geo import CITY_LATLON       # type: ignore
        # 简化为 {省: [城市1, 城市2, ...]} 给前端做联动下拉
        simple = {prov: sorted(cities.keys())
                  for prov, cities in CITY_LATLON.items()}
        return {'provinces': simple, 'detail': CITY_LATLON}
    except Exception as e:
        raise HTTPException(500, f'读取省市表失败: {e}')


@app.post('/green-direct/jobs', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 定容任务')
async def submit_green_direct_job(req: GreenDirectCfg,
                                  x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    """跳过 LP 网格扫描, 跑工具包 run_cases.run_from_config():
    2 模式 (业主自投 + 售电合同) × 多方案 (纯光伏 / 光储) × 4 合同, 全跑.
    输出: 业主自投.xlsx + 售电合同.xlsx + HTML 综合报告.
    异步, 首跑 ~5-10 分钟 (10 个 LP), 缓存命中后秒级.
    """
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/quote-back', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 一口价反求')
async def submit_quote_back_job(req: QuoteBackReq,
                                x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    """二分搜索 P_sell, 让售电方 IRR=target_irr_pct.
    可选 user_price_cap → 双约束 (IRR≥A 且 用户综合电价≤B).
    每轮 LP ~30s, max_iter=15 → 首跑约 7 分钟, 缓存命中后秒级.
    """
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_quote'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/standard-sizing', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 标准输入正向定容',
          description='单 xlsx 自包含 (时序+参数表). 给逐时绿电直供价 → 反求最优风/光/储容量配比. '
                      '含 1192 两部制 + 650 三约束. 异步, 单 LP ~10-20s.')
async def submit_standard_sizing_job(req: StandardSizingReq,
                                     x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.standard_input_file)
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_standard_sizing'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/standard-price', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 标准输入反向反价',
          description='给容量配比 → 二分反求绿电直供价, 卡全投资 IRR(如8%/10%) 或回收期(如10年). '
                      '锁定容量 LP 只做调度. 异步, 三档约 100-120s.')
async def submit_standard_price_job(req: StandardPriceReq,
                                    x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.standard_input_file)
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_standard_price'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/standard-joint', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 标准输入联合求解 (容量自由 + 卡 IRR/回收期)',
          description='同时反求最优容量配比 + 绿电直供价. 卡 IRR(如8%/10%) 或回收期(如10年) '
                      '使联合问题 well-posed. 二分搜价, 每价下 LP 自由优化容量. 异步, 三档约 100-150s.')
async def submit_standard_joint_job(req: StandardJointReq,
                                    x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.standard_input_file)
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_standard_joint'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/standard-size-reverse', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直供 · 定容→反求三档直供电价 (流水线, 区间/指定容量)',
          description='默认区间模式: 一次扫描→双边际阈值带出容量区间[下端(紧阈值4.0e-5) / 上端(松阈值3.75e-5)], '
                      '两端各反求直供电价(卡资本金IRR 6/7/8%)+现金流+8760调度log. '
                      'marginal_threshold(紧)/marginal_threshold_loose(松) 可调; fixed_caps 给定则跳过定容单点反价. '
                      'targets 缺省即 irr_equity 6/7/8; 只接受 irr_equity 目标. 异步 ~3-5min.')
async def submit_standard_size_reverse_job(req: StandardSizeReverseReq,
                                           x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.standard_input_file)
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_standard_size_reverse'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


_KAOHE_INCR_DIR = settings.DATA_DIR / 'kaohe_incr'   # 考核【增量数据】独立池
_KAOHE_INCR_REL = 'kaohe_incr'


@app.get('/kaohe/datasets', dependencies=[Depends(require_auth)],
         summary='考核模拟 · 增量数据列表 (data/kaohe_incr/)')
async def list_kaohe_datasets():
    """增量数据单独放一个池子, 不和 166 个主数据混在一起, 也不做任何文件名过滤 ——
    主数据池的 list 会隐藏含「模板/经评」字样的文件, 用户照模板命名上传后会"传了却找不到"。"""
    _KAOHE_INCR_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(_KAOHE_INCR_DIR.glob('*.xlsx')):
        s = p.stat()
        out.append({'name': p.name, 'size_kb': int(s.st_size / 1024),
                    'mtime': datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds')})
    return out


@app.post('/kaohe/datasets', dependencies=[Depends(require_auth)],
          summary='考核模拟 · 上传增量数据到 data/kaohe_incr/')
async def upload_kaohe_dataset(payload: dict = Body(...)):
    name = str(payload.get('name', ''))
    b64 = payload.get('content_b64', '')
    if not name.endswith('.xlsx'):
        raise HTTPException(400, '增量数据仅接受 .xlsx')
    if ('/' in name) or ('\\' in name) or ('..' in name) or name.startswith('.'):
        raise HTTPException(400, f'非法文件名: {name}')
    if not b64:
        raise HTTPException(400, 'content_b64 必填')
    try:
        data = base64.b64decode(b64)
    except Exception as e:
        raise HTTPException(400, f'base64 解码失败: {e}')
    _KAOHE_INCR_DIR.mkdir(parents=True, exist_ok=True)
    dst = _KAOHE_INCR_DIR / name
    if dst.exists():                       # 同上: 覆盖前留档
        try:
            archive.archive_path(dst, reason='上传同名覆盖 /kaohe/datasets')
        except Exception as e:
            raise HTTPException(500, f'旧同名文件留档失败, 本次没上传: {e}')
    dst.write_bytes(data)
    s = dst.stat()
    return {'name': dst.name, 'size_kb': int(s.st_size / 1024),
            'mtime': datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds')}


@app.delete('/kaohe/datasets/{name}', dependencies=[Depends(require_auth)],
            summary='考核模拟 · 删除增量数据')
async def delete_kaohe_dataset(name: str):
    if ('/' in name) or ('\\' in name) or ('..' in name):
        raise HTTPException(400, f'非法文件名: {name}')
    p = _KAOHE_INCR_DIR / name
    if not p.exists():
        raise HTTPException(404, f'不存在: {name}')
    try:
        archive.archive_path(p, reason='API DELETE /kaohe/datasets')   # 留档, 不真删
    except Exception as e:
        raise HTTPException(500, f'留档失败, 文件没动: {e}')
    return {'ok': True, 'deleted': name, 'archived': True}


@app.get('/kaohe/template', dependencies=[Depends(require_auth)],
         summary='考核模拟 · 增量数据样例 (整年 35040 行 xlsx, base64)')
async def kaohe_template(full: bool = True):
    """增量数据样例。默认给【整年 35040 行】真实样例, 用户照着替换数值即可;
    full=false 只给表头 + 2 行示例(文件小, 看结构用)。"""
    import io
    import pandas as _pd
    # 负荷(kW)+购电价 = 场站厂用电(关口表内): 填了就一起算"储能供厂用少买网电", 不填/全 0 = 不算
    cols = ['日期', '时', '发电计划曲线(kW)', '节点电价(元/kWh)', '负荷(kW)', '购电价(元/kWh)']
    src = settings.DATA_DIR / 'kaohe' / '峨山盛荣_风电49.9MW_15min_v11弃电.xlsx'
    demo = None
    if full and src.exists():
        try:
            _d = _pd.read_excel(src, sheet_name='标准数据')
            _act = _pd.to_numeric(_d['风光实发功率(kW)'], errors='coerce').fillna(0).clip(lower=0)
            _slot = _pd.to_numeric(_d['时'], errors='coerce').fillna(0).astype(int)
            _hh = (_slot // 4) % 24                       # 15min 槽序号 → 小时
            demo = _pd.DataFrame({
                '日期': _pd.to_datetime(_d['日期']).dt.strftime('%Y-%m-%d'),
                '时': _slot,
                '发电计划曲线(kW)': _pd.to_numeric(_d['发电计划曲线(kW)'], errors='coerce').round(1),
                '节点电价(元/kWh)': _pd.to_numeric(_d['节点电价(元/kWh)'], errors='coerce').round(5),
                # 49.9MW 风电场厂用电: 基荷 120kW + 随出力的偏航/加热 180kW (年约 0.8% 发电量)
                '负荷(kW)': (120.0 + 180.0 * (_act / max(float(_act.max()), 1.0))).round(1),
                # 一般工商业分时目录电价 (峰 0.75 / 平 0.48 / 谷 0.28), 与现货售电价不是一回事
                '购电价(元/kWh)': _hh.map(
                    lambda h: 0.75 if h in (10, 11, 18, 19, 20) else (0.28 if h < 7 else 0.48)),
            })[cols]
        except Exception:
            demo = None
    if demo is None:
        demo = _pd.DataFrame([
            {'日期': '2025-06-01', '时': 0, '发电计划曲线(kW)': 1360, '节点电价(元/kWh)': 0.4564,
             '负荷(kW)': 150.0, '购电价(元/kWh)': 0.28},
            {'日期': '2025-06-01', '时': 1, '发电计划曲线(kW)': 1360, '节点电价(元/kWh)': 0.4440,
             '负荷(kW)': 150.0, '购电价(元/kWh)': 0.28},
        ], columns=cols)
    _n = len(demo)
    _days = _n // 96 if _n >= 96 else 0
    notes = _pd.DataFrame({'说明': [
        f'这是【增量数据】样例, 共 {_n} 行' + (f' ({_days} 天 × 96 槽)' if _days else '') +
        ' —— 只填考核模拟额外需要的列, 其余沿用你已上传的标准数据, 不用重传。',
        '【负荷(kW) + 购电价(元/kWh)】(可选两列) 场站厂用电, 关口表内。填了就一起算'
        ' "弃电/风光/储能供厂用、不够再买网电", 结果单列出"厂用电自供率"与"自用降本";'
        ' 两列留空或全 0 = 不算, 结果与不填完全一致。购电价填厂用电实际买网的到户价'
        ' (目录/代购电价, 分时就按时段填), 不是现货售电价。样例给的是 峰0.75/平0.48/谷0.28。',
        '【行数】15min 粒度: 每小时 4 槽、每天 96 槽、整年 365×96 = 35040 行。',
        '【时】槽序号 0~95(当天第几个 15 分钟), 不是小时 0~23。每天从 0 重新开始。'
        ' 5 分钟数据则为 0~287(每天 288 槽), 增量数据与主数据粒度须一致。',
        '【免考标记】(可选列) 调度系统标记免考的时段填 1, 其余填 0 或留空。',
        '【日期】YYYY-MM-DD 即可(2025/6/1 这种斜杠格式也能识别)。'
        ' 日期+时 是与标准数据的对齐键, 必须逐槽一一对应, 不做任何小时聚合。',
        '⚠️【时间区间必须覆盖主数据】合并以主数据为准逐行左连接:'
        ' 主数据有、增量没有的槽 → 该槽退回 t-2 代理曲线(口径与你上传的计划曲线不同);'
        ' 增量有、主数据没有的槽 → 直接忽略, 无影响。'
        ' 所以增量数据"多了无害、少了有害", 至少要覆盖主数据的完整时间范围。'
        ' 例: 主数据是整年 365 天, 增量只填了 151 天, 则约 59% 的槽会退回代理曲线,'
        ' 运行后界面会红字告警未匹配比例 —— 见到告警请补齐增量数据, 或把主数据裁到同一区间。',
        '【发电计划曲线(kW)】考核基准曲线。若你的标准数据里已有'
        ' 超短期预测功率(kW) / 短期预测功率(kW) / 风光预测功率(kW) 任一列, 程序会自动识别为计划曲线,'
        ' 本列可以不填; 手动填的话直接放超短期预测值即可, 不需要做时间平移。'
        ' 两者都没有时, 程序退回"实发平移2槽"代理(月度口径尚可, 逐日相关性较弱)。',
        '【节点电价(元/kWh)】必须是"裸节点价", 只用于 γ 判据。',
        '⚠️ 别和标准数据里的价格列搞混: 标准数据的 售电价/购电价/储能售电价 是"结算电价"'
        ' = 节点价 + 机制比例×(机制电价 − 结算参考价); 本表的 节点电价 是"裸价"。'
        ' 样例首行: 结算价 0.4869 vs 裸节点价 0.4564, 差的 0.0305 就是机制加成。',
        '⚠️ 不要把小时级数据简单复制成 4 份充当 15min —— 那样逐槽偏差恒为 0, 会低估考核与减免,'
        ' 结果不可用。请用真实的 15min 逐槽数据。',
        '',
        '【场站厂用电怎么算】填了 负荷(kW)+购电价 后, 同一个 LP 里决定每个时段厂用电由谁供:'
        ' 弃电直供(免费) → 风光实发直供(扣售电价机会成本) → 储能放电(按购电价计收益) → 不够的从电网买。'
        ' 储能供厂用与上网放电共用同一块电池的功率/SOC/日循环。禁放时段(储能售电价 -1)仍可供厂用'
        ' —— 关口表内自用不倒送电网, 不加重弃电。',
        '【厂用电与偏差考核的关系】并网点计量 = 实发 − 实发直供厂用 − 买网电 + 储能上网放电 − 转移充电。'
        ' 也就是"动用实发去供厂用"和"从电网买电"会改变并网点计量、进偏差考核;'
        ' 弃电/储能供厂用不上网也不下网, 不进计量。',
        '【厂用电收益怎么记】自用净降本 = 避免购电 − 动用实发的机会成本; '
        '无储基线 = 没有电池时弃电/实发本来就能直供的那部分; 计入收益的只有 储能增量 = 自用净降本 − 无储基线。'
        ' 三个数在定容表里分开列, 别把无储基线也算成储能的功劳。',
        '【同一时刻不能又充又放】一套 PCS 不可能同时充放, 但弃电免费(0 成本的电损 15% 仍然赚),'
        ' 纯 LP 有动机"一边充弃电一边放"、把弃电过一道 PCS 送上网。考核模拟里这条互斥是常开的'
        ' (充放总功率 ≤ 额定 + 0/1 互斥), 结果里「同时充放时段数」正常应为 0。',
    ]})
    buf = io.BytesIO()
    with _pd.ExcelWriter(buf, engine='openpyxl') as xw:
        demo.to_excel(xw, sheet_name='标准数据', index=False)
        notes.to_excel(xw, sheet_name='填写说明', index=False)
    _nm = ('考核模拟_增量数据_样例_整年%d行.xlsx' % _n) if _n > 100 else '考核模拟_增量数据_模板.xlsx'
    return {'name': _nm, 'rows': _n,
            'content_b64': base64.b64encode(buf.getvalue()).decode('ascii')}


def _input_check_file(rel: str, station_cap_mw=None, station_type=None, task='storage', storage_p_mw=None):
    """src/input_check.check_file 的包装 (同步, 调用方放线程池). 返回 check 结果 dict"""
    import sys as _sys
    if str(settings.SRC_DIR) not in _sys.path:
        _sys.path.insert(0, str(settings.SRC_DIR))
    import input_check as _IC
    p = (settings.DATA_DIR / str(rel)).resolve()
    def _kw(v):
        try:
            return float(v) * 1000 if v not in (None, '', 0) else None
        except (TypeError, ValueError):
            return None
    return _IC.check_file(str(p), station_cap_kw=_kw(station_cap_mw),
                          station_type=(station_type if station_type in ('风电', '光伏') else None),
                          task=(task if task in ('storage', 'standalone', 'kaohe') else 'storage'),
                          storage_p_kw=_kw(storage_p_mw))


@app.post('/datasets/precheck', dependencies=[Depends(require_auth)],
          summary='标准数据 · 输入校核 (常见填写错误)',
          description='不跑 LP, 只读数据做诊断: 弃电口径(理论−实际/毛刺/每月均匀/超装机/出力 0 记弃电)、'
                      '禁放标记与弃电是否一致、储能售电价里混入负电价、容量参数与出力单位、电价单位、'
                      '时间轴(重复/缺天/不完整天/不足一年)、坏月份、光伏时区。'
                      '请求体: data_file(data/ 下相对路径), 可选 station_cap_mw / station_type(风电|光伏) / '
                      'task(storage|standalone|kaohe) / storage_p_mw / chg_price_dataset / dis_price_dataset(给了就不把售电价全 0 当 error)。返回 findings[level=error|warning|info] 与 stats; '
                      'can_submit = 无 error。')
async def datasets_precheck(req: DatasetPrecheckReq):
    payload = req.model_dump()
    from fastapi.concurrency import run_in_threadpool
    data_file = str(payload.get('data_file') or '')
    _validate_data_path(data_file)
    res = await run_in_threadpool(_input_check_file, data_file, payload.get('station_cap_mw'),
                                  payload.get('station_type'), payload.get('task') or 'storage',
                                  payload.get('storage_p_mw'))
    if payload.get('chg_price_dataset') or payload.get('dis_price_dataset'):
        import input_check as _ICx
        res = _ICx.ext_price_given(res)         # 外挂电价时主数据售电价全 0 不算 error
    res['can_submit'] = bool(res.get('ok'))
    return res


@app.post('/kaohe/precheck', dependencies=[Depends(require_auth)],
          summary='考核模拟 · 提交前预检 (粒度 + 增量覆盖率)',
          description='不跑 LP, 只读两份数据算: 主数据粒度是否 15min、增量数据对主数据的逐槽覆盖率。'
                      '几秒返回, 避免等 2-3 分钟跑完才发现数据不对。')
async def kaohe_precheck(req: KaohePrecheckReq):
    payload = req.model_dump()
    import pandas as _pd
    data_file = str(payload.get('data_file') or '')
    incr_file = payload.get('incr_file')
    _validate_data_path(data_file)
    if incr_file:
        _validate_data_path(str(incr_file))

    def _read(rel):
        p = (settings.DATA_DIR / str(rel)).resolve()
        try:
            return _pd.read_excel(p, sheet_name='标准数据')
        except Exception:
            return _pd.read_excel(p, sheet_name=0)

    def _norm(df):
        df.columns = [str(c).replace('（', '(').replace('）', ')').strip() for c in df.columns]
        return df

    warn, err = [], []
    try:
        main = _norm(_read(data_file))
    except Exception as e:
        raise HTTPException(400, f'主数据读取失败: {e}')
    if '日期' not in main.columns or '时' not in main.columns:
        raise HTTPException(400, '主数据缺少「日期」或「时」列')

    main['日期'] = _pd.to_datetime(main['日期']).dt.normalize()
    main['时'] = _pd.to_numeric(main['时'], errors='coerce').astype('Int64')
    _per_day = main.groupby('日期').size()
    spd = int(_per_day.mode().iloc[0]) if len(_per_day) else 0
    main_days = int(main['日期'].nunique())
    gran_min = {96: 15, 288: 5}.get(spd)
    ok_15min = gran_min is not None           # 字段名沿用 is_15min, 含义 = 粒度可用(15min 或 5min)
    if not ok_15min:
        err.append(f'主数据不是 15min / 5min 逐槽: 每天 {spd} 槽(应为 96 或 288)。'
                   f'考核按逐槽计量, 小时级数据算出的结果不可用, 无法提交。')

    # 主数据必须是完整标准数据, 不能是只有 4 列的增量表(线上真出现过传错池子/选错文件)
    _MAIN_REQ = ['风光实发功率(kW)', '弃电量(kW)', '售电价(元/kWh)']
    _MAIN_ALIAS = {'风光实发功率(kW)': ('光伏出力(kW)', '出力(kW)', '风光出力(kW)', '光伏实发功率(kW)')}
    _lack = []
    for _c in _MAIN_REQ:
        if _c in main.columns:
            continue
        if any(a in main.columns for a in _MAIN_ALIAS.get(_c, ())):
            continue
        _lack.append(_c)
    if _lack:
        err.append(f'选中的"主数据"缺少标准数据必需列 {_lack}(当前只有 {len(main.columns)} 列)。'
                   f'看起来像是选成了【增量数据表】—— 主数据要用完整标准数据'
                   f'(含风光实发/弃电量/各电价列), 增量表请在下方「选择增量数据文件」里选。')

    NEED = ['发电计划曲线(kW)', '节点电价(元/kWh)']
    main_has = [c for c in NEED if c in main.columns]
    out = {
        'main': {'file': data_file, 'rows': int(len(main)), 'days': main_days,
                 'slots_per_day': spd, 'is_15min': ok_15min, 'granularity_min': gran_min,
                 'date_from': str(main['日期'].min().date()) if len(main) else None,
                 'date_to': str(main['日期'].max().date()) if len(main) else None,
                 'has_kaohe_cols': main_has},
        'incr': None, 'coverage': None, 'warnings': warn, 'errors': err,
    }

    # 输入校核 (弃电口径 / 禁放 / 容量参数 / 单位 ...): error 进 errors 禁止提交, warning 进 warnings
    try:
        from fastapi.concurrency import run_in_threadpool
        import input_check as _IC
        _ic = await run_in_threadpool(_input_check_file, data_file, payload.get('station_cap_mw'),
                                      payload.get('station_type'), 'kaohe')
        out['input_check'] = _ic
        err.extend(_IC.as_lines(_ic, ('error',)))
        warn.extend(_IC.as_lines(_ic, ('warning',)))
    except Exception as _e:
        out['input_check'] = None
        warn.append(f'输入校核未完成 (不影响提交): {_e}')

    if not incr_file:
        if len(main_has) < 2:
            miss = [c for c in NEED if c not in main_has]
            warn.append(f'未选增量数据, 且主数据缺少 {miss}。'
                        f'「发电计划曲线」缺失会退回 t-2 代理曲线; '
                        f'「节点电价」缺失会退回结算价判 γ(基线考核约抬高 35%)。')
        out['can_submit'] = ok_15min and not err
        return out

    try:
        incr = _norm(_read(incr_file))
    except Exception as e:
        raise HTTPException(400, f'增量数据读取失败: {e}')
    if '日期' not in incr.columns or '时' not in incr.columns:
        raise HTTPException(400, '增量数据缺少「日期」或「时」列')
    incr['日期'] = _pd.to_datetime(incr['日期']).dt.normalize()
    incr['时'] = _pd.to_numeric(incr['时'], errors='coerce').astype('Int64')
    incr_has = [c for c in NEED if c in incr.columns]
    if not incr_has:
        raise HTTPException(400, f'增量数据里没有任何考核专用列, 至少需要一列: {NEED}')

    key_m = set(zip(main['日期'], main['时']))
    key_i = set(zip(incr['日期'], incr['时']))
    matched = len(key_m & key_i)
    cov = matched / max(len(key_m), 1)
    extra = len(key_i - key_m)

    out['incr'] = {'file': str(incr_file), 'rows': int(len(incr)),
                   'days': int(incr['日期'].nunique()),
                   'date_from': str(incr['日期'].min().date()) if len(incr) else None,
                   'date_to': str(incr['日期'].max().date()) if len(incr) else None,
                   'columns': incr_has}
    out['coverage'] = {'matched_slots': matched, 'main_slots': len(key_m),
                       'ratio': round(cov, 4), 'incr_extra_slots': extra}
    if cov >= 0.9999:
        pass
    elif cov <= 0:
        err.append('增量数据与主数据完全对不上(0 槽匹配)。请检查两边「日期」与「时」是否一一对应'
                   '(时应为槽序号: 15min 数据 0~95、5min 数据 0~287, 且覆盖同一时间范围)。')
    else:
        warn.append(f'增量数据只覆盖主数据的 {cov*100:.1f}%'
                    f'({matched}/{len(key_m)} 槽)。未覆盖的 {len(key_m)-matched} 槽会退回 t-2 代理曲线, '
                    f'与你上传的计划曲线口径不同。建议补齐增量数据, 或把主数据裁到同一区间。')
    if extra:
        warn.append(f'增量数据有 {extra} 槽不在主数据范围内, 将被忽略(不影响结果)。')
    if len(incr_has) < 2:
        warn.append(f'增量数据只含 {incr_has}; 缺的那列若主数据也没有, 会走各自的兜底口径。')
    out['can_submit'] = ok_15min and cov > 0 and not err
    return out


@app.post('/kaohe/sizing', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='考核感知储能定容 (山东两个细则 · 偏差考核减免计入收益)',
          description='在电能量套利之外把偏差考核减免纳入收益: F = (套利×捕获率 + 减免×减免捕获率) × 分成。'
                      '调度口径 LP_MODE: joint(默认) 日前纯套利出储能申报并锁死, 日内最大化(套利−考核); '
                      'zero 不申报, 按全天偏差分布优化。计划曲线考核按 5min 毛值 × PLAN_NET_RATIO(默认 0.30) 结算。'
                      '数据须 15min 或 5min 逐槽, 且比常规标准数据多两列: 发电计划曲线(kW) 与 节点电价(元/kWh)。'
                      'mode=sizing 出定容表(约21点扫描, 2-3min); mode=dispatch 给定 e_mwh/p_mw 出调度底稿。'
                      '求解器钉死 highs(Stage1 退化, 换求解器减免差约11%, 属口径变更)。')
async def submit_kaohe_sizing_job(req: KaoheSizingReq,
                                  x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.data_file)
    if req.incr_file:
        _validate_data_path(req.incr_file)
    if (req.mode or 'sizing') == 'dispatch' and not (req.e_mwh and req.p_mw):
        raise HTTPException(400, 'dispatch 模式必须同时给 e_mwh(MWh) 与 p_mw(MW)')
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'kaohe_sizing'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/kaohe/mpc_sizing', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='考核定容 · MPC 闭环版 (乳山 MPC 新规版; 计划曲线 + 预测偏差考核, 可按台账校准)',
          description='储能每 15 分钟滚动 MILP (闭环回测), 计划曲线考核与预测偏差考核(第三十四条)都进目标; '
                      'rule=new 非限电段全部免考(2026-10 新规, 默认)/old 1~9 月实际规则。'
                      '收益 F = (电能量×捕获率 + (计划曲线减免+预测偏差减免)×考核捕获率)×分成, 经评默认 15y-NO。'
                      '可给全省台账逐月预测偏差考核量(ledger_fc_mwh)校准, 无预测月份按减免率外推。'
                      'compress_scenario=场景一~七 计入发电能力优化方案(2026-10-10)出清预测下调 (默认 不压降=不计入)。'
                      '默认口径 = 高唐三自 11-06 交付 (10MW/20MWh NPV 982 万、IRR 15.0%)。'
                      '重任务: 6 个容量一年数据约 5~15 分钟 (track 对照再翻倍)。'
                      '与 /kaohe/sizing(完全信息 LP, 只有计划曲线考核)口径不同, 结果不可混比。'
                      '结果: GET /jobs/{id}/result (mpc_result.json: recommendation/table/monthly_baseline/calibration)。')
async def submit_kaohe_mpc_sizing_job(req: KaoheMpcSizingReq,
                                      x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.data_file)
    if not req.data_file.lower().endswith(('.xlsx', '.csv', '.parquet')):
        raise HTTPException(400, 'data_file 只收 .xlsx / .csv / .parquet')
    if req.sizes_mw is not None and not (1 <= len(req.sizes_mw) <= 12 and all(x > 0 for x in req.sizes_mw)):
        raise HTTPException(400, 'sizes_mw 要 1~12 个正数 (MW)')
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'kaohe_mpc_sizing'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.post('/green-direct/standard-self-invest', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='绿电直连 · 业主自投·自发自用降本 (取代 IRR 联合反求)',
          description='业主自投, 无绿电结算; 目标=最小化[下网电成本+容量电费+新建电源年化−余电上网]. '
                      '产出: 最优容量+调度+等效电价(基线/自投后/降幅)+新建电源后税经济性. 异步, 单 LP ~10-20s.')
async def submit_standard_self_invest_job(req: StandardSelfInvestReq,
                                          x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.standard_input_file)
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'green_direct_standard_self_invest'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


# ══════════════════════════════════════════════════════════════
# 纯经评 quick endpoint (跳过 LP, 直接喂 finance_py)
# ══════════════════════════════════════════════════════════════
@app.post('/finance/quick', response_model=FinanceQuickResp,
          dependencies=[Depends(require_auth)])
async def finance_quick(req: FinanceQuickReq):
    """跳过 LP, 直接调 finance_py.calc_one() 给前端纯经评页面用.
    计算量极小 (~50ms), 同步返回 NPV/IRR/PB 4 口径."""
    # 把 src/ 加进 import 路径
    if str(settings.SRC_DIR) not in sys.path:
        sys.path.insert(0, str(settings.SRC_DIR))
    from finance_py import FinanceInputs, calc_one  # type: ignore

    # 边界条件 — 只传非 None 的, 让 dataclass 默认值生效
    overrides = {
        k: v for k, v in req.model_dump().items()
        if v is not None and k not in {
            'F_yr0','cycles_per_yr','cap_kwh','p_kw','K26','mode'
        }
    }
    if req.mode == 'v342':
        from finance_v342 import inputs_from_platform, calc as calc_v342  # type: ignore
        r = calc_v342(inputs_from_platform(req.F_yr0, req.cycles_per_yr, req.cap_kwh / 1000,
                                           req.cap_kwh / req.p_kw, req.K26, overrides))
        return FinanceQuickResp(mode=req.mode, **r['indicators'])     # NPV 万元, 与老模式同单位
    overrides = {k: v for k, v in overrides.items() if k in FinanceInputs.__dataclass_fields__}
    inputs = FinanceInputs(
        F_yr0=req.F_yr0,
        cycles_per_yr=req.cycles_per_yr,
        cap_kwh=req.cap_kwh,
        p_kw=req.p_kw,
        K26=req.K26,
        **overrides,
    )
    result = calc_one(inputs, mode_key=req.mode)
    ind = result.indicators
    return FinanceQuickResp(mode=req.mode, **ind)


# ══════════════════════════════════════════════════════════════
# 日内 MPC (15min 粒度滚动优化)
# ══════════════════════════════════════════════════════════════
@app.post('/mpc/step', response_model=MPCStepResp,
          dependencies=[Depends(require_auth)],
          summary='MPC 单步重解 (同步)',
          description='SCADA/BMS 每 15min 调一次, 无状态, <1s 返回. '
                       '客户端持久化 committed_queue + soc + daily_dis_so_far.',
          tags=['MPC'])
async def mpc_step_endpoint(req: MPCStepReq):
    if str(settings.SRC_DIR) not in sys.path:
        sys.path.insert(0, str(settings.SRC_DIR))
    from intraday_mpc.core.realtime import step    # type: ignore
    try:
        result = step(
            soc_now_kwh=req.soc_now_kwh,
            t_now_in_day=req.t_now_in_day,
            committed_queue=[a.model_dump() for a in req.committed_queue],
            daily_dis_so_far_kwh=req.daily_dis_so_far_kwh,
            price_forecast=req.price_forecast,
            storage_params=req.storage_params.model_dump(),
            decision_lag=req.decision_lag,
        )
    except ValueError as e:
        raise HTTPException(422, detail=str(e))
    except Exception as e:
        raise HTTPException(500, detail=f'{type(e).__name__}: {e}')
    return result


@app.post('/mpc/backtest', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)],
          summary='MPC 多日回测 (异步)',
          description='提交回测任务到 /jobs 队列, 返回 job_id. '
                       '通过 /jobs/{id}/result 拿 realization_report JSON.',
          tags=['MPC'])
async def mpc_backtest_endpoint(req: MPCBacktestReq,
                                x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    # 校验 CSV 文件存在 (路径取决于 mode)
    if req.mode == 'legacy_daily':
        if not req.predictions_csv:
            raise HTTPException(400, 'legacy_daily 模式需要 predictions_csv')
        if not (settings.DATA_DIR / req.predictions_csv).exists():
            raise HTTPException(400, f'predictions_csv 不存在: {req.predictions_csv}')
    else:
        if not req.real_prices_csv or not req.da_forecasts_csv:
            raise HTTPException(400,
                f'mode={req.mode} 需要 real_prices_csv + da_forecasts_csv')
        for k in ('real_prices_csv', 'da_forecasts_csv'):
            if not (settings.DATA_DIR / getattr(req, k)).exists():
                raise HTTPException(400, f'{k} 不存在: {getattr(req, k)}')
        if req.intraday_forecasts_csv and \
                not (settings.DATA_DIR / req.intraday_forecasts_csv).exists():
            raise HTTPException(400,
                f'intraday_forecasts_csv 不存在: {req.intraday_forecasts_csv}')
        if req.mode == 'da_intraday' and not req.intraday_forecasts_csv:
            raise HTTPException(400, 'da_intraday 模式必须提供 intraday_forecasts_csv')
    job_id = uuid.uuid4().hex[:12]
    payload = req.model_dump()
    payload['job_type'] = 'mpc_backtest'
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))


@app.get('/mpc/predictors', dependencies=[Depends(require_auth)],
         summary='列出 MPC 预测器 adapter',
         tags=['MPC'])
async def mpc_predictors():
    return {
        'predictors': [
            {
                'type': 'csv_l0l1',
                'description':
                    'CSV 格式: date, slot, price_pred (L0), '
                    'price_real, used_real_da, price_l1',
                'required_params': ['predictions_csv', 'price_unit'],
                'sample': 'src/intraday_mpc/samples/sample_15min_l0l1.csv',
            },
        ],
    }


@app.delete('/jobs/{job_id}', dependencies=[Depends(require_auth)])
async def cancel_or_delete_job(job_id: str, hard: bool = False,
                               x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    rec = store.get(job_id)
    if not rec: raise HTTPException(404, 'job not found')
    _check_owner(rec, x_client_id)
    if hard and _user():
        raise HTTPException(403, '个人 token 只能取消任务, 不能删除记录')
    if rec['status'] in ('queued', 'running'):
        ok = await worker.cancel(job_id)
        if not ok: raise HTTPException(409, '取消失败')
    if hard:
        try:                       # 记录也留档: 整行导出到 .archive/db/, 再删 db 行
            archive.archive_job_row(rec, reason='API DELETE /jobs?hard=true')
        except Exception as e:
            raise HTTPException(500, f'任务记录留档失败, 没删: {e}')
        store.delete(job_id)
    return {'ok': True, 'archived': bool(hard)}


# ══════════════════════════════════════════════════════════════
# 个人 token (notebook 包) 用: 我是谁 / 我的文件
# ══════════════════════════════════════════════════════════════
_ME_AREAS = {   # area → (允许的扩展名, 说明)
    'storage':      (('.xlsx', '.csv'), '风光储 / 独立储能 / 考核模拟 主数据'),
    'kaohe_incr':   (('.xlsx',),        '考核模拟 增量数据'),
    'green_direct': (('.xlsx',),        '绿电直连 标准输入'),
}


def _me_or_400() -> dict:
    u = _user()
    if not u:
        raise HTTPException(400, '这个接口只给个人 token 用 (网页「API 接入」下载的 notebook 包里那个)')
    return u


@app.get('/me', dependencies=[Depends(require_auth)], tags=['个人 token'],
         summary='当前 token 是谁、什么时候过期')
async def whoami():
    u = _me_or_400()
    return {'email': u['email'], 'token_id': u['token_id'], 'expires_at': u['expires_at'],
            'spaces': tokens.space_prefixes(u['user_key'])}


@app.get('/me/files', dependencies=[Depends(require_auth)], tags=['个人 token'],
         summary='列出本人用户空间里的文件')
async def my_files(area: str = 'storage'):
    u = _me_or_400()
    if area not in _ME_AREAS:
        raise HTTPException(400, f'area 只能是 {list(_ME_AREAS)}')
    rel_dir = tokens.space_prefixes(u['user_key'])[area]
    d = settings.DATA_DIR / rel_dir
    out = []
    if d.exists():
        for f in sorted(d.iterdir()):
            if f.is_file() and not f.name.startswith('.') and f.suffix.lower() in _ME_AREAS[area][0]:
                s = f.stat()
                out.append({'name': f.name, 'path': rel_dir + f.name, 'size_kb': int(s.st_size / 1024),
                            'mtime': datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds')})
    return out


@app.post('/me/files', dependencies=[Depends(require_auth)], tags=['个人 token'],
          summary='上传文件到本人用户空间 (返回提交测算用的 path)',
          description='JSON body: {"area": "storage|kaohe_incr|green_direct", "name": "xx.xlsx", "content_b64": "..."}。'
                      '同名同内容直接复用; 同名不同内容不覆盖, 自动改名 xx_2.xlsx (与网页「不覆盖同名文件」一致)。')
async def upload_my_file(payload: dict = Body(...)):
    u = _me_or_400()
    area = str(payload.get('area') or 'storage')
    name = str(payload.get('name') or '')
    b64 = payload.get('content_b64') or ''
    if area not in _ME_AREAS:
        raise HTTPException(400, f'area 只能是 {list(_ME_AREAS)}')
    exts = _ME_AREAS[area][0]
    if not name.lower().endswith(exts):
        raise HTTPException(400, f'{_ME_AREAS[area][1]} 只接受 {"/".join(exts)}')
    if ('/' in name) or ('\\' in name) or ('..' in name) or name.startswith('.'):
        raise HTTPException(400, f'非法文件名: {name}')
    if not b64:
        raise HTTPException(400, 'content_b64 必填')
    try:
        data = base64.b64decode(b64)
    except Exception as e:
        raise HTTPException(400, f'base64 解码失败: {e}')
    rel_dir = tokens.space_prefixes(u['user_key'])[area]
    d = settings.DATA_DIR / rel_dir
    d.mkdir(parents=True, exist_ok=True)
    stem, ext = name.rsplit('.', 1)
    cand, i, reused = name, 1, False
    while (d / cand).exists():
        if (d / cand).read_bytes() == data:
            reused = True
            break
        i += 1
        cand = f'{stem}_{i}.{ext}'
    if not reused:
        (d / cand).write_bytes(data)
    s = (d / cand).stat()
    return {'path': rel_dir + cand, 'name': cand, 'size_kb': int(s.st_size / 1024),
            'reused': reused, 'renamed': cand != name}


# ── 签发 / 吊销 个人 token (只认主 token; 网页「API 接入」后台调用) ──
@app.post('/admin/tokens', dependencies=[Depends(require_master)], tags=['个人 token'],
          summary='给某个邮箱签发个人 token (明文只返回这一次)')
async def admin_issue_token(payload: dict = Body(...)):
    try:
        return tokens.issue(payload.get('email', ''), kind=payload.get('kind', ''),
                            label=payload.get('label', ''),
                            days=int(payload.get('days') or tokens.DEFAULT_TTL_DAYS),
                            issued_by=payload.get('issued_by', ''))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get('/admin/tokens', dependencies=[Depends(require_master)], tags=['个人 token'],
         summary='列出个人 token (不含明文)')
async def admin_list_tokens(email: str | None = None, include_inactive: bool = False):
    return tokens.list_tokens(email, include_inactive=include_inactive)


@app.delete('/admin/tokens/{token_id}', dependencies=[Depends(require_master)], tags=['个人 token'],
            summary='吊销个人 token (给 email 时只吊销该邮箱自己的)')
async def admin_revoke_token(token_id: str, email: str | None = None):
    if not tokens.revoke(token_id, email):
        raise HTTPException(404, 'token 不存在 / 已吊销 / 不属于该邮箱')
    return {'ok': True, 'revoked': token_id}


# ══════════════════════════════════════════════════════════════
# 管理 / 存储清理
# ══════════════════════════════════════════════════════════════
@app.get('/admin/storage', dependencies=[Depends(require_auth)],
         summary='存储用量统计',
         description='返回 data/ 和 output/ 当前占用、文件数、保留策略.')
async def admin_storage():
    def _scan(p):
        n_files = 0; n_dirs = 0; total = 0
        for x in p.rglob('*'):
            if x.is_file():
                try: total += x.stat().st_size; n_files += 1
                except FileNotFoundError: pass
            elif x.is_dir(): n_dirs += 1
        return {'files': n_files, 'dirs': n_dirs, 'bytes': total,
                'mb': round(total/1024/1024, 1)}
    return {
        'data':   _scan(settings.DATA_DIR),
        'output': _scan(settings.OUT_DIR),
        'archive': {**_scan(archive.ARCHIVE_ROOT), 'dir': str(archive.ARCHIVE_ROOT)}
                   if archive.ARCHIVE_ROOT.exists() else {'files': 0, 'mb': 0.0},
        'policy': {
            'delete_mode':        'archive',   # 过期/删除的文件挪进留档区, 不真删
            'retain_output_days': settings.RETAIN_OUTPUT_DAYS,
            'retain_upload_days': settings.RETAIN_UPLOAD_DAYS,
            'retain_db_days':     settings.RETAIN_DB_DAYS,
            'cleanup_every_h':    settings.CLEANUP_INTERVAL_HOURS,
            'protected_files':    sorted(settings.PROTECTED_DATASETS),
        },
    }


@app.post('/admin/cleanup', dependencies=[Depends(require_auth)],
          summary='手动触发清理(下架到留档区, 不真删)',
          description='过期文件一律挪进留档区 .archive/ —— 用户列表里看不到, 但没丢, '
                       '取回用 `python3 -m api.archive list|restore`. '
                       'dry_run=true 时只统计不动文件. 后台还有 7 天定时任务在跑. '
                       '可单独覆盖 output_days / upload_days / db_days (整数, 单位天) '
                       '做一次性激进清理, 不传则用 settings 默认 (14/30/60).')
async def admin_cleanup(dry_run: bool = True,
                        output_days: int | None = None,
                        upload_days: int | None = None,
                        db_days:     int | None = None):
    r1 = cleanup.cleanup_outputs(retain_days=output_days, dry_run=dry_run)
    r2 = cleanup.cleanup_uploads(retain_days=upload_days, dry_run=dry_run)
    r3 = cleanup.cleanup_db(retain_days=db_days, dry_run=dry_run)
    total = r1['output_bytes_freed'] + r2['upload_bytes_freed']
    return {**r1, **r2, **r3,
            'dry_run': dry_run,
            'mode': 'archive',                       # 下架到留档区, 磁盘并没有释放
            'archive_dir': str(archive.ARCHIVE_ROOT),
            'archive_mb_total': round(archive.archive_bytes()/1024/1024, 1),
            'total_bytes_freed': total,
            'total_mb_freed': round(total/1024/1024, 1)}


# ══════════════════════════════════════════════════════════════
def _to_status(rec: dict) -> JobStatus:
    return JobStatus(
        job_id=rec['job_id'],
        status=rec['status'],
        progress=rec.get('progress') or {},
        created_at=rec['created_at'],
        started_at=rec.get('started_at'),
        ended_at=rec.get('ended_at'),
        error=rec.get('error'),
        files=rec.get('files') or [],
        result_json=rec.get('result_json'),
    )


from src.sensitivity.schema import SensitivityRequest

@app.post('/sensitivity/jobs', response_model=JobStatus, status_code=201,
          dependencies=[Depends(require_auth)])
async def submit_sensitivity(req: SensitivityRequest,
                             x_client_id: str | None = Header(default=None, alias='X-Client-Id')):
    _validate_data_path(req.dataset, 'dataset')
    payload = req.model_dump()
    payload['job_type'] = 'quote_sensitivity'
    job_id = uuid.uuid4().hex[:12]
    store.create(job_id, payload, created_by=x_client_id)
    await worker.submit(job_id)
    return _to_status(store.get(job_id))
