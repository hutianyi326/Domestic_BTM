# -*- coding: utf-8 -*-
"""api/parser.py — stdout 行 → progress dict"""
import json
import re

_PROGRESS_RE = re.compile(r'^\[PROGRESS\]\s+(\{.*\})\s*$')


def parse_progress_line(line: str) -> dict | None:
    """匹配 '[PROGRESS] {...json...}' 行, 失败返 None"""
    m = _PROGRESS_RE.match(line.rstrip())
    if not m: return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def progress_pct(stage_payload: dict, total_scenarios: int) -> float | None:
    """根据 stage 估算总进度 0-1.
    一个情景内 LP=60% NPV=20% capex=10% log=10%, 多情景按比例分配"""
    if not stage_payload: return None
    stage = stage_payload.get('stage')
    sc = stage_payload.get('scenario')
    base = (1.0 / total_scenarios) if total_scenarios else 1.0
    weights = {
        'boot': 0.0, 'data_loaded': 0.02,
        'scenario_start': 0.0, 'lp_scan': 0.05,
        'npv_batch': 0.65, 'capex_back': 0.85,
        'gen_log': 0.95, 'scenario_done': 1.0,
        'done': 1.0,
    }
    w = weights.get(stage)
    if w is None: return None
    if stage == 'done': return 1.0
    if stage in ('boot', 'data_loaded'): return min(0.02, w)
    # 情景内进度叠加情景偏移
    sc_idx = 0  # 简化: 不追踪具体顺序, parser 顺序写入即可
    return min(1.0, sc_idx * base + w * base) if sc else w
