# -*- coding: utf-8 -*-
"""renewables.ninja API 封装模块

功能：
  1. 根据经纬度从 renewables.ninja 下载光伏出力曲线（8760h 容量因子）
  2. 将原始曲线缩放至用户指定的目标等效利用小时数
  3. 提供省市 → 自动拉取的一键接口

使用前提：
  - 在 renewables.ninja 官网注册并获取 API Token
  - 将 Token 填入 config 中的 'ninja_api_token' 字段

API 文档：https://www.renewables.ninja/documentation
速率限制：50 requests/小时（免费账户），同一坐标结果会自动缓存到本地

依赖：requests（pip install requests）
"""

import json
import time
import hashlib
import warnings
import numpy as np
from pathlib import Path

try:
    import requests
    _HAS_REQUESTS = True
except ImportError:
    _HAS_REQUESTS = False
    warnings.warn("requests 未安装，ninja API 功能不可用。运行：pip install requests")

from .geo import get_latlon

# renewables.ninja PV API 端点
_NINJA_PV_URL = 'https://www.renewables.ninja/api/data/pv'

# 本地缓存目录（避免重复请求）
_CACHE_DIR = Path(__file__).parent.parent / '.ninja_cache'


# ══════════════════════════════════════════════════════════════════════════════
# 核心 API 函数
# ══════════════════════════════════════════════════════════════════════════════

def fetch_pv_cf(
    lat:         float,
    lon:         float,
    year:        int   = 2019,
    tilt:        float = 35.0,
    azim:        float = 180.0,
    system_loss: float = 0.10,
    token:       str   = '',
    use_cache:   bool  = True,
    retry:       int   = 3,
) -> np.ndarray:
    """
    从 renewables.ninja 下载光伏出力曲线。

    Args:
        lat:         纬度（度）
        lon:         经度（度）
        year:        气象数据年份（默认 2019）
        tilt:        光伏倾角（度，默认 35）
        azim:        方位角（度，正南=180，默认 180）
        system_loss: 系统损耗率（默认 0.10，即 10%）
        token:       API Token（在 renewables.ninja 注册后获取）
        use_cache:   是否使用本地缓存（默认 True）
        retry:       失败重试次数

    Returns:
        np.ndarray: shape=(8760,) 的容量因子数组，单位为 kWh/kWp/h（0~1）

    Raises:
        RuntimeError: API 请求失败且无缓存可用时
        ImportError:  requests 未安装时
    """
    # ── 缓存 key ────────────────────────────────────────────────────────────
    # 先算 cache_key + 试 cache 命中, 命中直接返回 (不需要 token / requests)
    cache_key = hashlib.md5(
        f"{lat:.4f}_{lon:.4f}_{year}_{tilt}_{azim}_{system_loss:.3f}".encode()
    ).hexdigest()[:12]
    cache_file = _CACHE_DIR / f"pv_{cache_key}.json"

    if use_cache and cache_file.exists():
        print(f"  [ninja] 使用本地缓存: {cache_file.name}")
        with open(cache_file, 'r') as f:
            raw = json.load(f)
        return _parse_response(raw)

    # cache 未命中, 走 API 路径; 此时才需要 token + requests
    if not _HAS_REQUESTS:
        raise ImportError("请先安装 requests：pip install requests")
    if not token:
        raise ValueError(
            f"本地 cache 未命中 (pv_{cache_key}.json), 也无 token 可走 API。"
            f"请提供 ninja_api_token, 或预先把对应坐标 cache 文件放到 .ninja_cache/"
        )

    # ── API 请求 ─────────────────────────────────────────────────────────────
    params = {
        'lat':         round(lat, 4),
        'lon':         round(lon, 4),
        'date_from':   f'{year}-01-01',
        'date_to':     f'{year}-12-31',
        'dataset':     'merra2',
        'capacity':    1.0,          # 归一化为每 kWp
        'system_loss': system_loss,
        'tracking':    0,            # 固定支架
        'tilt':        tilt,
        'azim':        azim,
        'format':      'json',
        'local_time':  'true',       # 返回本地时间（对中国无时区问题）
        'raw':         'false',      # 已扣除系统损耗
    }
    headers = {
        'Authorization': f'Token {token}',
        'Accept':        'application/json',
    }

    last_err = None
    for attempt in range(retry):
        try:
            print(f"  [ninja] 请求 PV 出力数据: lat={lat:.4f}, lon={lon:.4f}, "
                  f"year={year} (尝试 {attempt+1}/{retry})...")
            resp = requests.get(_NINJA_PV_URL, params=params, headers=headers, timeout=60)

            if resp.status_code == 429:
                # Rate limit: wait and retry
                wait = int(resp.headers.get('Retry-After', 120))
                print(f"  [ninja] 触发速率限制，等待 {wait}s...")
                time.sleep(wait)
                continue

            resp.raise_for_status()
            raw = resp.json()

            # 保存缓存
            _CACHE_DIR.mkdir(parents=True, exist_ok=True)
            with open(cache_file, 'w') as f:
                json.dump(raw, f)
            print(f"  [ninja] 数据已缓存: {cache_file.name}")

            return _parse_response(raw)

        except Exception as e:
            last_err = e
            if attempt < retry - 1:
                time.sleep(5)

    raise RuntimeError(f"ninja API 请求失败: {last_err}")


def _parse_response(raw: dict) -> np.ndarray:
    """
    解析 ninja API JSON 响应，返回 (8760,) 容量因子数组。

    ninja 返回格式（local_time=1）：
      raw['data'] = {"2019-01-01 00:00:00": {"electricity": 0.0}, ...}
    """
    data = raw.get('data', {})
    # 按时间排序，提取容量因子
    cf = [v['electricity'] for _, v in sorted(data.items())]
    cf = np.array(cf, dtype=float)

    if len(cf) not in (8760, 8784):
        raise ValueError(f"ninja 返回数据长度异常: {len(cf)}（期望 8760）")

    # 闰年处理：截取前 8760h
    if len(cf) == 8784:
        cf = cf[:8760]

    return cf


# ══════════════════════════════════════════════════════════════════════════════
# 出力曲线缩放
# ══════════════════════════════════════════════════════════════════════════════

def scale_to_target_hours(cf_8760: np.ndarray, target_hours: float) -> np.ndarray:
    """
    将 ninja 原始容量因子曲线缩放至目标等效利用小时数。

    方法：等比缩放（保持曲线形状不变，整体乘以系数）
      scaled = cf × (target_hours / raw_hours)

    Args:
        cf_8760:      原始容量因子数组，shape=(8760,)
        target_hours: 目标等效利用小时数（h/yr）
                      通常为项目实测值或行业参考值

    Returns:
        np.ndarray: 缩放后的容量因子数组，shape=(8760,)，值域 [0, 1]

    Notes:
        - ninja 数据基于 MERRA-2 再分析气象，精度较保守
        - 国内实测值通常比 ninja 原始值高 5%~20%
        - 缩放后峰值可能 > 1，已自动截断至 1.0

    Example:
        >>> cf_raw  = fetch_pv_cf(38.30, 116.84, token='xxx')  # 河北沧州
        >>> cf_1350 = scale_to_target_hours(cf_raw, 1350)       # 目标 1350h
    """
    raw_hours = float(cf_8760.sum())
    if raw_hours < 1e-6:
        raise ValueError("原始出力曲线全为零，请检查 API 数据")

    scale = target_hours / raw_hours
    cf_scaled = cf_8760 * scale

    n_clipped = int((cf_scaled > 1.0).sum())
    if n_clipped > 0:
        cf_scaled = np.minimum(cf_scaled, 1.0)
        if n_clipped > 10:
            warnings.warn(
                f"缩放后 {n_clipped} 个小时容量因子超过 1.0（已截断）。"
                f"目标小时数 {target_hours:.0f}h 可能过高，"
                f"实际可达值约为 {raw_hours:.0f}h。"
            )

    print(f"  [ninja] 出力曲线缩放: {raw_hours:.0f}h → {target_hours:.0f}h "
          f"（系数={scale:.4f}，截断{n_clipped}小时）")
    return cf_scaled


# ══════════════════════════════════════════════════════════════════════════════
# 一键接口：省市 → PV 出力曲线
# ══════════════════════════════════════════════════════════════════════════════

def get_pv_cf_by_location(
    province:     str,
    city:         str   | None = None,
    target_hours: float | None = None,
    year:         int   = 2019,
    tilt:         float = 35.0,
    azim:         float = 180.0,
    system_loss:  float = 0.10,
    token:        str   = '',
    use_cache:    bool  = True,
) -> tuple[np.ndarray, float, float]:
    """
    省市名称 → 自动查经纬度 → 下载 PV 出力曲线 → 可选缩放。

    这是推荐的一键调用接口，适合标准化模板使用。

    Args:
        province:     省份名称（e.g. '河北'）
        city:         城市名称（e.g. '沧州'），None 则用省会坐标
        target_hours: 目标等效利用小时数；None 则不缩放，返回原始值
        year:         气象数据年份（默认 2019）
        tilt:         光伏倾角（度）
        azim:         方位角（度）
        system_loss:  系统损耗率
        token:        API Token
        use_cache:    是否使用本地缓存

    Returns:
        (cf_8760, lat, lon)
          cf_8760: shape=(8760,) 容量因子数组
          lat:     实际使用的纬度
          lon:     实际使用的经度

    Raises:
        ValueError: 省市名称未找到，且 config 中无手动指定坐标时
    """
    lat, lon = get_latlon(province, city)
    if lat is None:
        raise ValueError(
            f"未找到 '{province} {city}' 的坐标。"
            f"请在 config 中手动指定 latitude / longitude。"
        )

    city_str = city or f'{province}（省会）'
    print(f"  [geo] {province} · {city_str}: lat={lat:.4f}, lon={lon:.4f}")

    cf = fetch_pv_cf(lat, lon, year=year, tilt=tilt, azim=azim,
                     system_loss=system_loss, token=token, use_cache=use_cache)

    raw_hours = float(cf.sum())
    print(f"  [ninja] 原始等效利用小时: {raw_hours:.0f} h/yr")

    if target_hours is not None and abs(target_hours - raw_hours) > 1:
        cf = scale_to_target_hours(cf, target_hours)

    return cf, lat, lon


# ══════════════════════════════════════════════════════════════════════════════
# 调试工具
# ══════════════════════════════════════════════════════════════════════════════

def preview_cf(cf_8760: np.ndarray, title: str = 'PV 出力曲线') -> None:
    """打印出力曲线统计摘要（无需 matplotlib）"""
    print(f"\n{'─'*50}")
    print(f"{title}")
    print(f"  等效利用小时: {cf_8760.sum():.1f} h/yr")
    print(f"  峰值:         {cf_8760.max():.4f}")
    print(f"  均值:         {cf_8760.mean():.4f}")
    print(f"  发电小时数:   {(cf_8760 > 0.01).sum()} h/yr（>1% 容量因子）")
    # 月度分布
    hours = [744,672,744,720,744,720,744,744,720,744,720,744]
    months = ['1月','2月','3月','4月','5月','6月',
              '7月','8月','9月','10月','11月','12月']
    idx = 0
    print(f"  月度等效小时: ", end='')
    for m, h in zip(months, hours):
        efh = cf_8760[idx:idx+h].sum()
        print(f"{m}={efh:.0f}", end='  ')
        idx += h
    print(f"\n{'─'*50}")
