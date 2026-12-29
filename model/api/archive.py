# -*- coding: utf-8 -*-
"""api/archive.py — 留档(软删除): 文件不真删, 挪到 .archive/ 里, 对外看不见

为什么这么做:
    用户本地文件丢了会回头来要。真删就没了, 所以后台所有"删除"一律改成留档 ——
    网页的删除按钮、API 的 DELETE 接口、自动清理(过期产物 / 过期上传) 都走这里。

放哪:
    项目根 `.archive/` 下, 按原来的相对路径摆, 文件名加时间戳后缀:
        .archive/data/用户空间/<空间>/某数据__20260921-101530.xlsx
        .archive/output/<job_id>/...
    `.archive` 不在 data/ 和 output/ 里面, 所以列目录 / glob / 自动清理都扫不到它,
    对用户等于已经删了。

怎么取回:
    python3 -m api.archive list [关键字]
    python3 -m api.archive restore <关键字或归档里的路径>     # 原位置有同名文件则不覆盖
"""
import os
import re
import shutil
from datetime import datetime
from pathlib import Path

from . import settings

# 可用环境变量挪到别的盘: ARCHIVE_DIR=/Volumes/xxx/yzs-archive
ARCHIVE_ROOT = Path(os.environ.get('ARCHIVE_DIR') or (settings.ROOT / '.archive'))
LOG_PATH = ARCHIVE_ROOT / '.archive.log'

_TS_RE = re.compile(r'__\d{8}-\d{6}(-\d+)?(?=\.|$)')   # 归档时加的时间戳后缀(可能带 -2 撞名序号)


def _ts() -> str:
    return datetime.now().strftime('%Y%m%d-%H%M%S')


def _log(msg: str):
    line = f'[{datetime.now().isoformat(timespec="seconds")}] {msg}'
    print(f'[archive] {msg}', flush=True)
    try:
        ARCHIVE_ROOT.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass


def _rel_of(p: Path) -> Path:
    """归档里保留的相对路径: 项目内按项目根算, 项目外只留文件名"""
    try:
        return p.resolve().relative_to(settings.ROOT.resolve())
    except ValueError:
        return Path(p.name)


def _dst_for(p: Path) -> Path:
    """目标路径: .archive/<原相对目录>/<名字>__<时间戳><后缀>; 撞名再挂序号"""
    rel = _rel_of(p)
    stem, suffix = (rel.stem, rel.suffix) if p.is_file() else (rel.name, '')
    base = ARCHIVE_ROOT / rel.parent
    dst = base / f'{stem}__{_ts()}{suffix}'
    i = 2
    while dst.exists():
        dst = base / f'{stem}__{_ts()}-{i}{suffix}'
        i += 1
    return dst


def archive_path(p, *, reason: str = '') -> Path:
    """把文件/目录挪进留档区, 返回归档后的路径。

    失败会抛异常 —— 调用方宁可"没删掉"也不要退化成真删。
    """
    p = Path(p)
    if not p.exists():
        raise FileNotFoundError(str(p))
    dst = _dst_for(p)
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        size = p.stat().st_size if p.is_file() else sum(
            q.stat().st_size for q in p.rglob('*') if q.is_file())
    except OSError:
        size = 0
    shutil.move(str(p), str(dst))          # 同盘是 rename, 跨盘退化成拷贝+删
    _log(f'留档 {_rel_of(p)} → {dst.relative_to(ARCHIVE_ROOT)} '
         f'({size / 1024:.0f} KB){" · " + reason if reason else ""}')
    return dst


def archive_job_row(rec: dict, *, reason: str = '') -> Path:
    """任务记录(db 一行)留档: 追加到 .archive/db/jobs_manual.jsonl

    产物文件在留档区, 记录行也留着, 有人回头问"我那单的表呢"才对得上号。
    """
    import json
    dump = ARCHIVE_ROOT / 'db' / 'jobs_manual.jsonl'
    dump.parent.mkdir(parents=True, exist_ok=True)
    row = dict(rec)
    row['_archived_at'] = datetime.now().isoformat(timespec='seconds')
    if reason:
        row['_reason'] = reason
    with open(dump, 'a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False, default=str) + '\n')
    _log(f'留档任务记录 {rec.get("job_id", "?")}{" · " + reason if reason else ""}')
    return dump


def archive_bytes() -> int:
    """留档区总占用 (给 /admin/storage 报表用)"""
    if not ARCHIVE_ROOT.exists():
        return 0
    return sum(q.stat().st_size for q in ARCHIVE_ROOT.rglob('*') if q.is_file())


def list_archive(keyword: str = '', limit: int = 200) -> list[dict]:
    """列留档内容, 新的在前"""
    if not ARCHIVE_ROOT.exists():
        return []
    rows = []
    for q in ARCHIVE_ROOT.rglob('*'):
        if not q.is_file() or q.name.startswith('.'):
            continue
        rel = q.relative_to(ARCHIVE_ROOT)
        if keyword and keyword.lower() not in str(rel).lower():
            continue
        s = q.stat()
        rows.append({
            'path': str(rel),
            'origin': str(_origin_of(q)),
            'size_kb': int(s.st_size / 1024),
            'archived_at': datetime.fromtimestamp(s.st_mtime).isoformat(timespec='seconds'),
        })
    rows.sort(key=lambda r: r['archived_at'], reverse=True)
    return rows[:limit]


def _origin_of(q: Path) -> Path:
    """归档路径 → 原路径 (去掉时间戳后缀)"""
    rel = q.relative_to(ARCHIVE_ROOT)
    return settings.ROOT / rel.parent / _TS_RE.sub('', rel.name)


def restore(path_in_archive) -> Path:
    """把留档文件放回原位置。原位置已有同名文件则不覆盖, 直接报错。"""
    q = Path(path_in_archive)
    if not q.is_absolute():
        q = ARCHIVE_ROOT / q
    if not q.exists():
        raise FileNotFoundError(str(q))
    origin = _origin_of(q)
    if origin.exists():
        raise FileExistsError(f'原位置已有同名文件, 没覆盖: {origin}')
    origin.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(q), str(origin))
    _log(f'取回 {q.relative_to(ARCHIVE_ROOT)} → {_rel_of(origin)}')
    return origin


if __name__ == '__main__':
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'list'
    arg = sys.argv[2] if len(sys.argv) > 2 else ''
    if cmd == 'list':
        rows = list_archive(arg)
        if not rows:
            print('留档区没有匹配的文件')
        for r in rows:
            print(f'{r["archived_at"]}  {r["size_kb"]:>7} KB  {r["path"]}')
        print(f'\n共 {len(rows)} 个 · 留档区 {archive_bytes() / 1048576:.1f} MB · {ARCHIVE_ROOT}')
    elif cmd == 'restore':
        hits = list_archive(arg)
        if len(hits) != 1:
            print(f'匹配到 {len(hits)} 个, 需要正好 1 个才能取回:')
            for r in hits[:20]:
                print('  ' + r['path'])
            sys.exit(1)
        print('已取回:', restore(hits[0]['path']))
    else:
        print(__doc__)
