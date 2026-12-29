"""Fetch, align and calibrate hourly PV profiles and model curtailment."""
import calendar

import numpy as np
import pandas as pd
import requests


DEFAULT_EXPORT_PCT = 80.0
DEFAULT_LIMIT_HOURS = 100


def fetch_profiles(latitude, longitude, year, tilt, azimuth, loss_pct, target_hours, token=""):
    if calendar.isleap(year):
        raise ValueError("请选择非闰年，以生成 8760 个小时。")
    coordinates = {"lat": latitude, "lon": longitude}
    pvgis = _fetch("PVGIS", "https://re.jrc.ec.europa.eu/api/v5_3/seriescalc", dict(
        coordinates, startyear=year, endyear=year, raddatabase="PVGIS-ERA5",
        pvcalculation=1, peakpower=1, loss=loss_pct, angle=tilt,
        aspect=azimuth - 180, outputformat="json",
    ))
    ninja = _fetch("Renewables.ninja", "https://www.renewables.ninja/api/data/pv", dict(
        coordinates, date_from=f"{year}-01-01", date_to=f"{year}-12-31",
        dataset="merra2", capacity=1, system_loss=loss_pct / 100, tracking=0,
        tilt=tilt, azim=azimuth, format="json",
    ), {"Authorization": f"Token {token}"} if token else None)
    return combine(pvgis, ninja, year, target_hours)


def _fetch(provider, url, params, headers=None):
    try:
        response = requests.get(url, params=params, headers=headers, timeout=(10, 90))
        response.raise_for_status()
        return response.json()
    except requests.HTTPError as exc:
        code = exc.response.status_code
        hint = "请检查令牌或稍后重试。" if code in (401, 403, 429) else "请检查坐标、年份和服务可用性。"
        raise ValueError(f"{provider} 返回 HTTP {code}。{hint}") from None
    except (requests.RequestException, ValueError):
        raise ValueError(f"{provider} 请求失败。请检查网络并重试。") from None


def combine(pvgis, ninja, year, target_hours):
    utc = pd.date_range(f"{year}-01-01", f"{year + 1}-01-01",
                        freq="h", inclusive="left", tz="UTC")
    if len(utc) != 8760:
        raise ValueError("请选择非闰年，以生成 8760 个小时。")
    pv = pd.DataFrame(pvgis["outputs"]["hourly"])
    pv_time = pd.to_datetime(pv["time"], format="%Y%m%d:%H%M", utc=True)
    if set(pv_time.dt.minute) != {30}:
        raise ValueError("PVGIS ERA5 的时标格式与预期的整点后 30 分钟不符。")
    ninja_rows = pd.DataFrame.from_dict(ninja["data"], orient="index")
    ninja_time = pd.to_datetime(ninja_rows.index.astype("int64"), unit="ms", utc=True)
    # The experimental requests use 1 kWp. PVGIS P is W and Ninja electricity is kW.
    series = [
        pd.Series(pv["P"].to_numpy(dtype=float) / 1000, index=pv_time.dt.floor("h")),
        pd.Series(ninja_rows["electricity"].to_numpy(dtype=float), index=ninja_time),
    ]
    for values in series:
        if not values.sort_index().index.equals(utc):
            raise ValueError("上游曲线存在缺失、重复或错位的小时，无法合并。")
        if not np.isfinite(values).all() or (values < 0).any():
            raise ValueError("上游曲线包含无效功率。")
    merged = pd.DataFrame({"pvgis_pu": series[0], "ninja_pu": series[1]}, index=utc)
    mean = merged.mean(axis=1).to_numpy()
    if not np.isfinite(target_hours) or not 0 <= target_hours <= np.count_nonzero(mean):
        raise ValueError("目标利用小时超过此出力曲线在装机上限内可实现的范围。")
    low, high = 0.0, (1 / mean[mean > 0].min()) if target_hours else 0.0
    for _ in range(80):
        mid = (low + high) / 2
        if np.minimum(mean * mid, 1).sum() < target_hours:
            low = mid
        else:
            high = mid
    merged["mean_pu"] = mean
    merged["calibrated_pu"] = np.minimum(mean * high, 1)
    return merged


def apply_curtailment(profile, capacity_kw, export_pct, limit_hours):
    if not np.isfinite(capacity_kw) or capacity_kw <= 0 or not 0 <= export_pct <= 100:
        raise ValueError("装机容量必须大于零，并网上限比例必须在 0% 至 100% 之间。")
    if not isinstance(limit_hours, int) or not 0 <= limit_hours <= len(profile):
        raise ValueError("限电小时数必须为 0 至全年小时数之间的整数。")
    available = profile["calibrated_pu"] * capacity_kw
    # Equal-power hours are ordered by timestamp for reproducibility.
    selected = available.sort_index().sort_values(ascending=False, kind="stable").head(limit_hours)
    curtailed = (selected - capacity_kw * export_pct / 100).clip(lower=0).reindex(available.index, fill_value=0)
    return pd.DataFrame({
        "可发出力(kW)": available,
        "风光实发功率(kW)": available - curtailed,
        "弃电量(kW)": curtailed,
        "限电情景时段": available.index.isin(selected.index),
    })
