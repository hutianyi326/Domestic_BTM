"""Streamlit page for hourly photovoltaic production and curtailment scenarios."""
from io import BytesIO
import os

import pandas as pd
import streamlit as st

from pv_profile import (
    DEFAULT_EXPORT_PCT,
    DEFAULT_LIMIT_HOURS,
    apply_curtailment,
    fetch_profiles,
)


st.set_page_config(page_title="光伏出力与弃电", layout="wide")
st.title("光伏出力与弃电")
st.caption("用 PVGIS 和 Renewables.ninja 的同年光伏数据生成 8760 小时曲线。拉取数据需要联网。")

with st.form("pv-profile"):
    a, b, c = st.columns(3)
    latitude = a.number_input("纬度", -90.0, 90.0, 36.08, format="%.5f")
    longitude = b.number_input("经度", -180.0, 180.0, 111.52, format="%.5f")
    year = c.number_input("气象年份（非闰年）", 2005, 2023, 2019)
    capacity_mw = a.number_input("光伏装机（MWp）", min_value=0.001, value=100.0)
    target = b.number_input("目标利用小时（弃电前）", 0.0, 8760.0, 1500.0)
    loss = c.number_input("系统损失（%）", 0.0, 99.9, 10.0)
    tilt = a.number_input("组件倾角（°）", 0.0, 90.0, 30.0)
    azimuth = b.number_input("朝向（°，正北 0、正南 180）", 0.0, 359.9, 180.0)
    token = c.text_input("Renewables.ninja 令牌（可选）", type="password")
    export_pct = a.number_input(
        "限电时段并网上限（占装机 %）", min_value=0.0, max_value=100.0, value=None,
        placeholder=f"留空使用 {DEFAULT_EXPORT_PCT:g}%",
    )
    limit_hours = b.number_input(
        "限电小时数", min_value=0, max_value=8760, value=None,
        placeholder=f"留空使用 {DEFAULT_LIMIT_HOURS} 小时", step=1,
    )
    st.caption(
        f"默认情景为并网上限 {DEFAULT_EXPORT_PCT:g}%、限电 {DEFAULT_LIMIT_HOURS} 小时。"
        "系统按可发出力从高到低选择限电时段，只将超过并网上限的部分计为弃电。"
        "设为 0 小时可关闭限电；设为 8760 小时可模拟全年固定并网上限。"
    )
    submitted = st.form_submit_button("生成逐时曲线", type="primary")

if submitted:
    st.session_state.pop("pv_profile_result", None)
    pct = DEFAULT_EXPORT_PCT if export_pct is None else export_pct
    hours = DEFAULT_LIMIT_HOURS if limit_hours is None else limit_hours
    capacity_kw = capacity_mw * 1000
    try:
        with st.spinner("正在获取两套逐时数据并计算限电情景…"):
            profile = fetch_profiles(
                latitude, longitude, year, tilt, azimuth, loss, target,
                token.strip() or os.getenv("NINJA_API_TOKEN", ""),
            )
            result = apply_curtailment(profile, capacity_kw, pct, hours)
    except ValueError as exc:
        st.error(str(exc))
    except (KeyError, TypeError, AttributeError):
        st.error("上游服务返回的数据结构与预期不符，请稍后重试。")
    else:
        metadata = {
            "纬度": latitude, "经度": longitude, "气象年份（UTC）": year,
            "装机（MWp）": capacity_mw, "目标利用小时（弃电前）": target,
            "倾角（°）": tilt, "朝向（°，正北 0）": azimuth, "系统损失（%）": loss,
            "并网上限（%）": pct, "并网上限（MW）": capacity_mw * pct / 100,
            "限电情景小时数": hours, "实际触发弃电小时数": int((result["弃电量(kW)"] > 0).sum()),
            "时间说明": "UTC 自然年，逐时曲线另附北京时间列",
        }
        st.session_state["pv_profile_result"] = profile, result, metadata

if "pv_profile_result" in st.session_state:
    profile, result, metadata = st.session_state["pv_profile_result"]
    available = result["可发出力(kW)"].sum()
    curtailed = result["弃电量(kW)"].sum()
    actual = result["风光实发功率(kW)"].sum()
    capacity_kw = metadata["装机（MWp）"] * 1000
    rate = curtailed / available if available else 0
    a, b, c, d = st.columns(4)
    a.metric("可发电量", f"{available / 1000:,.2f} MWh")
    b.metric("弃电量", f"{curtailed / 1000:,.2f} MWh")
    c.metric("情景弃电率", f"{rate:.2%}" if available else "无可发电量")
    d.metric("弃电后利用小时", f"{actual / capacity_kw:,.2f} h")
    st.caption(
        f"并网上限 {metadata['并网上限（MW）']:,.2f} MW，选取 {metadata['限电情景小时数']:,} 小时，"
        f"其中 {metadata['实际触发弃电小时数']:,} 小时实际超过上限。"
    )
    chart = result[["可发出力(kW)", "风光实发功率(kW)", "弃电量(kW)"]].copy()
    chart.index = chart.index.tz_convert("Asia/Shanghai").tz_localize(None).rename("北京时间")
    st.line_chart(chart)
    export = pd.concat([profile.rename(columns={
        "pvgis_pu": "PVGIS（p.u.）", "ninja_pu": "Renewables.ninja（p.u.）",
        "mean_pu": "双源平均（p.u.）", "calibrated_pu": "利用小时校准后（p.u.）",
    }), result], axis=1).reset_index(drop=True)
    export.insert(0, "UTC", profile.index.tz_localize(None))
    export.insert(1, "北京时间", chart.index)
    summary = dict(metadata, 可发电量_MWh=available / 1000, 弃电量_MWh=curtailed / 1000,
                   情景弃电率_pct=rate * 100 if available else None,
                   弃电后利用小时=actual / capacity_kw)
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export.to_excel(writer, sheet_name="逐时曲线", index=False)
        pd.DataFrame(summary.items(), columns=["项目", "值"]).to_excel(writer, sheet_name="测算口径", index=False)
    st.download_button(
        "下载 8760 小时曲线与测算口径", output.getvalue(),
        file_name=f"光伏出力与弃电_{metadata['气象年份（UTC）']}.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
