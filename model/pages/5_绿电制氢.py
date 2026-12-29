"""Mave page for off-grid H2Integrate PEM production and project screening."""
from io import BytesIO

import numpy as np
import pandas as pd
import streamlit as st

from src import advanced_inputs
from src.h2_pem.model import SAMPLE_COLUMNS, export_results, load_power, simulate
from src.h2_pem.settings import COST, PEM


@st.cache_data
def input_sample():
    times = pd.date_range("2019-01-01", periods=8760, freq="h")
    slot = np.arange(len(times))
    wind = 9000 + 4500 * np.sin(slot / 68) + 2800 * np.cos(slot / 21)
    solar = 19000 * np.maximum(0, np.sin(np.pi * (times.hour - 6) / 12))
    solar *= 0.82 - 0.18 * np.cos(2 * np.pi * times.dayofyear / 365)
    frame = pd.DataFrame(dict(zip(SAMPLE_COLUMNS, (times, wind.round(2), solar.round(2)))))
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="逐时曲线", index=False)
        sheet = writer.sheets["逐时曲线"]
        sheet.freeze_panes = "A2"
        for column in "ABC":
            sheet.column_dimensions[column].width = 22
    return output.getvalue()


st.set_page_config(page_title="绿电制氢", layout="wide")
st.title("绿电制氢")
st.caption("H2Integrate ECO PEM · 离网逐时制氢 · 本机测算")
st.download_button(
    "下载逐时风光输入样例", input_sample(), file_name="绿电制氢_逐时风光输入样例.xlsx",
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)
st.caption("样例含 8760 小时模拟数据。可上传自己的逐时风电、光伏或合计功率，也可直接上传「光伏出力与弃电」的导出文件，使用其中的实发功率。")

with st.form("h2-pem"):
    file = st.file_uploader("逐时绿电功率 Excel", type=["xlsx"],
                            help="时间必须连续、整点。功率使用 kW。")
    st.subheader("PEM 电解槽")
    a, b, c = st.columns(3)
    clusters = a.number_input("电解槽簇数", 1, 100, 4)
    cluster_mw = b.number_input("单簇额定功率（MW）", 1, 100, 5)
    min_load = c.number_input("单簇最低运行负荷（%）", 1.0, 100.0, 10.0)
    stack_hours = a.number_input("电堆寿命基准（运行小时）", min_value=1000, value=80000, step=1000)
    eol_loss = b.number_input("寿命终点单位电耗增幅（%）", 0.1, 100.0, 13.0)
    st.subheader("成本与经评")
    a, b, c = st.columns(3)
    capex = a.number_input("电解槽投资（元/kW）", min_value=0.0, value=3000.0, step=100.0)
    electricity = b.number_input("制氢用电成本（元/kWh）", min_value=0.0, value=0.25, format="%.3f")
    water_cost = c.number_input("供水单价（元/t）", min_value=0.0, value=4.0)
    om = a.number_input("固定年运维费（占电解槽投资 %）", 0.0, 100.0, 3.0)
    replacement = b.number_input("换堆成本（占对应电解槽投资 %）", 0.0, 100.0, 15.0)
    discount = c.number_input("折现率（%）", 0.0, 100.0, 8.0)
    years = a.number_input("测算运营期（年）", 1, 40, 20)
    st.caption("高级参数可直接编辑「值」列。开关填写 true / false，比例按 0–1 填写，null 表示自动。")
    with st.expander("高级 PEM 参数 · 启停、用水、衰减和电堆标定"):
        st.caption("关闭衰减总开关时，运行时长、启停和疲劳衰减均停用。")
        pcm = advanced_inputs.editor(PEM, "pem-advanced")
    with st.expander("高级成本参数 · 损耗、其他投资、成本变化和残值"):
        ccm = advanced_inputs.editor(COST, "pem-cost")
    st.caption("采用 ECO PEM 离网供电和 1 MW 参考电堆。完整代表年才计算平准化制氢成本。")
    submitted = st.form_submit_button("计算产氢与成本", type="primary")

if submitted:
    st.session_state.pop("h2_pem_result", None)
    if file is None:
        st.error("请上传逐时绿电功率 Excel。")
    else:
        try:
            pcm_opts = advanced_inputs.parse(PEM, pcm)
            ccm_opts = advanced_inputs.parse(COST, ccm)
            with st.spinner("正在回测电解槽出力和衰减…"):
                power = load_power(file)
                hourly, annual, lcoh = simulate(
                    power, clusters=clusters, cluster_mw=cluster_mw, min_load=min_load / 100,
                    stack_hours=stack_hours, eol_loss_pct=eol_loss, years=years,
                    capex_per_kw=capex, fixed_om_pct=om / 100, electricity_price=electricity,
                    water_price_per_t=water_cost, replacement_pct=replacement / 100, discount=discount / 100,
                    pem_options=pcm_opts, cost_options=ccm_opts,
                )
        except (ValueError, OSError, TypeError) as exc:
            st.error(f"无法完成测算。{exc}")
        else:
            summary = {
                "模型": "H2Integrate ECO PEM（离网）", "测算小时数": len(hourly),
                "电解槽额定功率(MW)": clusters * cluster_mw, "簇数": clusters, "单簇(MW)": cluster_mw,
                "单簇最低运行负荷(%)": min_load, "寿命基准(h)": stack_hours, "终点电耗增幅(%)": eol_loss,
                "电解槽投资(元/kW)": capex, "供电成本(元/kWh)": electricity, "供水(元/t)": water_cost,
                "固定运维(%)": om, "换堆成本(%)": replacement, "折现率(%)": discount, "运营期(年)": years,
                "平准化制氢成本(元/kg)": lcoh,
                "经评边界": "折现净成本／折现产氢量。指定供电单价，附加投资与成本可手填。税费和融资不单列。",
                **advanced_inputs.record(PEM, pcm_opts), **advanced_inputs.record(COST, ccm_opts),
            }
            st.session_state["h2_pem_result"] = hourly, annual, lcoh, summary

if "h2_pem_result" in st.session_state:
    hourly, annual, lcoh, summary = st.session_state["h2_pem_result"]
    h2 = hourly["产氢(kg)"].sum()
    supply = hourly["制氢侧取电(kW)"].sum()
    a, b, c, d = st.columns(4)
    a.metric("测算期产氢", f"{h2 / 1000:,.2f} t")
    b.metric("制氢供电电耗", f"{supply / h2:,.2f} kWh/kg" if h2 > 0 else "无产氢")
    c.metric("测算期耗水", f"{hourly['模型耗水(kg)'].sum() / 1000:,.2f} t")
    d.metric("平准化制氢成本", f"{lcoh:,.2f} 元/kg" if lcoh is not None else "未计算")
    if annual is None:
        st.caption("当前为部分年度，已计算逐时产氢，未计算全生命周期成本。")
    elif h2 == 0:
        st.caption("供电未达到产氢条件，请检查曲线与最小运行负荷。")
    st.line_chart(hourly["产氢(kg)"].resample("D").sum().rename("日产氢(kg)"))
    if annual is not None:
        st.dataframe(annual, hide_index=True)
    st.download_button(
        "下载逐时制氢与经评结果", export_results(hourly, annual, summary),
        file_name="绿电制氢_测算结果.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
