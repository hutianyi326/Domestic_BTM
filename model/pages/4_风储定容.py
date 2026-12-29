"""Desktop entry point for the Gaotang wind-storage sizing model."""
import json
import math
from pathlib import Path
import subprocess
import sys
import uuid

import pandas as pd
import streamlit as st

from src import advanced_inputs
from src.gaotang_wind.settings import ASSESSMENT, FINANCE, MODE, OPERATION


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "src" / "gaotang_wind" / "run_desktop.py"
SAMPLE = ROOT / "data" / "_samples" / "风储定容_15分钟标准输入样例.xlsx"
FINANCE_MODES = {
    "10年不换电": ("10y", 10), "15年不换电": ("15y-NO", 15),
    "15年第8年换电": ("15y-YES", 15), "20年第11年换电": ("20y-YES", 20),
}

st.set_page_config(page_title="风储定容", layout="wide")
st.title("风储定容")
st.caption("高唐三自交付模型 · 15 分钟回测")

mode = st.radio("测算模式", ["不考虑偏差考核", "考虑偏差考核（仅适用于山东省）"], horizontal=True)
assessment = mode.startswith("考虑")
if assessment:
    st.warning("偏差考核规则仅适用于山东省。按高唐交付包计算计划曲线考核和预测偏差考核。")

current = st.session_state.get("gaotang_wind_job")
busy = current is not None and current[0].poll() is None

st.download_button(
    "下载 15 分钟输入样例", SAMPLE.read_bytes(), file_name=SAMPLE.name,
    mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
)
st.caption("样例含两天模拟数据和字段说明，可直接上传试跑两种模式。")

with st.form("gaotang-wind"):
    st.subheader("风场与输入数据")
    file = st.file_uploader("高唐格式标准输入（Excel 或 Parquet）", type=["xlsx", "parquet"])
    st.caption("Excel 使用「15分钟数据」工作表。段末从 00:15 开始，每天连续 96 段。完整代表年可计算 NPV、IRR 和回收期。")
    left, middle, right = st.columns(3)
    station = left.number_input("风场额定功率（MW）", min_value=0.01, value=100.0)
    strategies = middle.multiselect("策略", ["联合优化", "跟曲线"], default=["联合优化", "跟曲线"])
    workers = right.number_input("并行任务数", 1, 8, 2)

    st.subheader("储能配置与运行")
    left, middle, right = st.columns(3)
    powers = left.text_input("候选储能功率（MW，逗号分隔）", "5,10,15,20,30,40")
    duration = middle.number_input("储能时长（h）", min_value=0.25, value=2.0, step=0.25,
                                   help="每档储能容量（MWh）＝候选功率（MW）× 时长。")
    dod = right.number_input("放电深度 DOD（%）", 1.0, 100.0, 95.0)
    eta_c = left.number_input("充电效率（%）", 1.0, 100.0, 92.0)
    eta_d = middle.number_input("放电效率（%）", 1.0, 100.0, 92.0)
    daily_one_cycle = right.checkbox("每日最多一次等效循环")
    threshold = left.number_input("转移充电价差门槛（元/kWh）", min_value=0.0, value=0.10, step=0.01,
                                  help="联合优化策略使用。")
    curt_threshold = middle.number_input("充弃电价差门槛（元/kWh）", min_value=0.0, value=0.10, step=0.01,
                                         help="联合优化策略使用。")

    st.subheader("投资、收益与经评")
    left, middle, right = st.columns(3)
    cost = left.number_input("储能造价（元/Wh）", min_value=0.0, value=0.8)
    mechanism = middle.number_input("机制补差（元/MWh）", value=86.3056, format="%.4f")
    subsidy = right.number_input("另计补贴（元/MWh）", value=205.1)
    share = left.number_input("收益分成（%）", 0.0, 100.0, 100.0)
    energy_capture = middle.number_input("联合优化电能量收益捕获率（%）", 0.0, 100.0, 85.0)
    assessment_capture = right.number_input("联合优化考核收益捕获率（%）", 0.0, 100.0, 80.0,
                                            disabled=not assessment)
    with st.expander("经评参数（完整代表年生效）"):
        left, middle, right = st.columns(3)
        finance_label = left.selectbox("经评年限与换电", list(FINANCE_MODES), index=1)
        discount = middle.number_input("折现率（%）", 0.0, 100.0, 6.0)
        income_tax = right.number_input("所得税率（%）", 0.0, 100.0, 25.0)
        loan_ratio = left.number_input("融资比例（%）", 0.0, 100.0, 80.0)
        loan_rate = middle.number_input("贷款年利率（%）", 0.0, 100.0, 5.0)
        loan_years = right.number_input("贷款年限（年）", 1, 20, 10)
        opex = left.number_input("总运维单价（元/Wh）", min_value=0.0, value=0.01, step=0.001, format="%.3f")
    if assessment:
        rule = st.selectbox("山东计划曲线考核情景", [
            "非限电时段免考（交付包主口径）",
            "非限电时段照常考核（交付包对照口径）",
        ])
        st.caption("请提供计划、可用功率、短期及超短期预测、免考与限电标记。原版高唐输入按交付包台账校准，其他输入按上传的预测数据及月度封顶规则计算。")
    else:
        rule = ""
        st.caption("该模式关闭计划曲线考核和预测偏差考核。计划出力上限与储能运行约束可在高级运行参数中调整。")
    st.caption("机制补差和补贴默认沿用高唐示例，可按项目实际取值修改。联合优化的全年回测时间随容量点数增加。")
    st.caption("高级表格可直接编辑「值」列。比例填写 0–1，开关填写 true / false，null 表示自动或沿用默认。")
    with st.expander("高级运行参数 · SOC、并网约束、跟曲线和 MPC"):
        operations = advanced_inputs.editor(OPERATION, "wind-operation")
    if assessment:
        with st.expander("山东考核参数 · 计费、允许偏差、封顶和压降"):
            policies = advanced_inputs.editor(ASSESSMENT, "wind-assessment")
    with st.expander("高级经评参数 · 设备、运维、融资、税费及补贴"):
        finance_params = advanced_inputs.editor(FINANCE, "wind-finance")
    with st.expander("自定义经评方案 · 运营期、电池寿命、换电和折旧"):
        mode_params = advanced_inputs.editor(MODE, "wind-finance-mode")
    submitted = st.form_submit_button("开始定容测算", type="primary", disabled=busy)

if submitted:
    try:
        sizes = list(dict.fromkeys(float(value.strip()) for value in powers.replace("，", ",").split(",")))
        if any(not math.isfinite(value) or value <= 0 for value in sizes):
            raise ValueError("储能功率须为大于零的有限数值。")
    except ValueError:
        st.error("请填写有效的正数功率，多个值用逗号分隔。")
        sizes = []
    try:
        operation = advanced_inputs.parse(OPERATION, operations)
        policy_options = advanced_inputs.parse(ASSESSMENT, policies) if assessment else {}
        finance_extra = advanced_inputs.parse(FINANCE, finance_params)
        mode_extra = advanced_inputs.parse(MODE, mode_params)
    except ValueError as exc:
        st.error(str(exc))
        sizes = []
    if sizes:
        if file is None or not strategies:
            st.error("请上传标准输入，并选择至少一种策略。")
        elif loan_years > (mode_extra["years"] or FINANCE_MODES[finance_label][1]):
            st.error("贷款年限不能超过经评运营期。")
        else:
            directory = ROOT / "output" / "gaotang_wind" / uuid.uuid4().hex
            directory.mkdir(parents=True)
            input_name = "input" + Path(file.name).suffix.lower()
            (directory / input_name).write_bytes(file.getbuffer())
            config = {
                "input": input_name, "assessment": assessment, "nonlimit_exempt": rule.startswith("非限电时段免考"),
                "sizes": sizes, "strategies": ["mpc" if name == "联合优化" else "track" for name in strategies],
                "workers": workers, "station_mw": station, "mechanism": mechanism,
                "cost": cost, "share": share / 100, "subsidy": subsidy,
                "duration": duration, "dod": dod / 100, "eta_c": eta_c / 100, "eta_d": eta_d / 100,
                "threshold": threshold, "curt_threshold": curt_threshold, "daily_one_cycle": daily_one_cycle,
                "mpc_energy_capture": energy_capture / 100, "mpc_assessment_capture": assessment_capture / 100,
                "finance_mode": FINANCE_MODES[finance_label][0],
                "operation": operation, "assessment_options": policy_options, "mode_overrides": mode_extra,
                "finance_overrides": {
                    **finance_extra,
                    "discount_rate": discount / 100, "income_tax_rate": income_tax / 100,
                    "loan_ratio": loan_ratio / 100, "loan_rate": loan_rate / 100,
                    "loan_years": loan_years, "opex_total_per_wh": opex,
                },
            }
            job = directory / "job.json"
            job.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
            try:
                with (directory / "progress.log").open("wb") as log:
                    process = subprocess.Popen(
                        [str(Path(sys.executable).with_name("python.exe")) if sys.platform == "win32" else sys.executable,
                         "-X", "utf8", "-B", str(RUNNER), str(job)],
                        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
                    )
            except OSError as exc:
                st.error(f"启动测算进程失败：{exc}")
            else:
                st.session_state["gaotang_wind_job"] = process, directory
                st.rerun()

if current is not None:
    process, directory = current
    if busy:
        @st.fragment(run_every=2)
        def progress():
            if process.poll() is not None:
                st.rerun()
            lines = (directory / "progress.log").read_text(encoding="utf-8", errors="replace").splitlines()
            st.info("回测中。可关闭 Edge 页面，保留桌面版后台服务。")
            if lines:
                st.code("\n".join(lines[-10:]), language=None)

        progress()
    elif process.returncode != 0:
        st.error("测算未完成。")
        lines = (directory / "progress.log").read_text(encoding="utf-8", errors="replace").splitlines()
        st.code("\n".join(lines[-14:]), language=None)
    else:
        result = pd.DataFrame(json.loads((directory / "result.json").read_text(encoding="utf-8")))
        st.subheader("定容测算结果")
        completed = json.loads((directory / "job.json").read_text(encoding="utf-8"))
        st.caption("本次结果：考虑偏差考核（仅适用于山东省）" if completed["assessment"]
                   else "本次结果：不考虑偏差考核")
        if "全投资税后NPV(万元)" in result:
            st.caption("按全投资税后 NPV 排序。含补贴结果另列。")
        else:
            st.caption("本次输入为非全年。结果仅反映测算期。")
        st.dataframe(result, hide_index=True)
        st.download_button(
            "下载定容结果与月度明细", (directory / "风储定容结果.xlsx").read_bytes(),
            file_name="风储定容结果.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
