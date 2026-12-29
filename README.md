# Domestic BTM — 负荷侧光储 / 绿电直连 / 风储 / 制氢一体化测算平台

面向国内负荷侧及新能源配储场景的综合优化定容与经济性评价工具集，覆盖 **风光储/独立储能定容、光储一体投资经评、绿电直连（1192/650号文）、山东两个细则偏差考核风储定容、日内滚动 MPC 回测、离网绿电制氢（PEM）** 六大业务模块。

底层采用 **Streamlit 前端 + FastAPI 异步任务服务 + SQLite 队列 + 多进程 Subprocess 算法引擎** 架构，默认使用 **HiGHS** 求解器与纯 Python 经评引擎。

---

## 目录结构

```text
.
├── README.md                  # 项目总览与代码架构说明
├── 使用说明.md                # Windows 桌面版使用说明
└── model/
    ├── app.py                 # Streamlit 主前端（通过本地 API 驱动测算）
    ├── desktop.py             # Windows 桌面壳启动器（拉起 API + Streamlit + Edge 窗口）
    ├── run_api.py             # FastAPI/Uvicorn 启动入口
    ├── api_access_page.py     # 「API 接入」与个人 Token / Notebook SDK 导出页
    ├── pv_profile.py          # 双源 8760h 光伏出力曲线拉取、校准与弃电建模
    ├── requirements.txt       # Python 依赖清单
    ├── pages/                 # Streamlit 多页面扩展
    │   ├── 1_报价敏感性.py     # 光储一体机制电价报价敏感性与联合定容
    │   ├── 2_测算成果下载.py   # 历史测算任务与成果文件下载
    │   ├── 3_光伏出力与弃电.py # 光伏出力与弃电情景测算
    │   ├── 4_风储定容.py       # 高唐 15 分钟风储定容（含山东偏差考核口径）
    │   └── 5_绿电制氢.py       # 离网 PEM 电解槽绿电制氢测算
    ├── api/                   # FastAPI 后端与任务调度层
    │   ├── main.py            # REST / SSE 接口路由
    │   ├── models.py          # Pydantic 请求/响应 Schema
    │   ├── worker.py          # 轻/重任务多槽并发调度与 subprocess 生命周期管理
    │   ├── store.py           # SQLite (jobs.db) 任务状态持久化
    │   ├── auth.py / tokens.py# A/B 模式鉴权与个人 token 管理
    │   ├── sdk_bundle.py      # 外部调用 Notebook 包生成
    │   ├── archive.py / cleanup.py # 软删除归档与过期清理
    │   └── API_REFERENCE.md   # 内部 API 接口手册
    ├── src/                   # 核心算法与经评引擎层
    │   ├── core_lp.py         # 储能充放电 LP/MILP 核心求解器
    │   ├── capacity_opt_core.py # 两阶段容量网格扫描、批量 NPV/IRR 与平台期识别
    │   ├── run_dual_scenario.py # 主线双情景（A/B/C）定容 CLI 入口
    │   ├── finance_py.py      # 经评模板纯 Python 移植
    │   ├── finance_v342.py    # V3.4.2 储能经评标准（20 年、第 11 年换直流侧）
    │   ├── finance_pv.py / pv_integrated.py # 光伏可研经评与光储一体合并现金流
    │   ├── capex_solver.py / pv_quote_grid.py # 造价反求与报价速查表
    │   ├── report_builder.py / gen_strategy_html.py # Excel 报告与 8760h 策略可视化
    │   ├── input_check.py     # 标准输入数据前置校核
    │   ├── sensitivity/       # 机制电价报价敏感性与联合容量分析
    │   ├── green_direct/      # 绿电直连定容与反价优化（1192/650号文）
    │   ├── kaohe/             # 山东两个细则偏差考核定容（两阶段 LP + MPC 闭环）
    │   ├── gaotang_wind/      # 高唐 15 分钟风储定容桌面适配包
    │   ├── intraday_mpc/      # 日内滚动 MPC 策略回测（Oracle / DA / MPC）
    │   ├── h2_pem/            # H2Integrate 离网 PEM 电解槽制氢模型
    │   └── offline_models/    # 离线独立储能测算、策略复盘与分省税收优惠库
    └── data/                  # 经评模板 (.xlsm) 及内置标准输入样例
```

---

## 系统架构与调用链路

```text
Streamlit 前端 (app.py / pages/1_报价敏感性.py)
        │  HTTP / SSE
        ▼
FastAPI 服务 (api/main.py) ──▶ SQLite 任务队列 (api/store.py)
        │
        ▼
多槽任务调度器 (api/worker.py) ──▶ Subprocess CLI 执行
        ├── sizing              ──▶ src/run_dual_scenario.py
        ├── green_direct*       ──▶ src/green_direct/run_from_json.py
        ├── kaohe_sizing        ──▶ src/kaohe/run_from_json.py
        ├── kaohe_mpc_sizing    ──▶ src/kaohe/mpc_sizing.py
        ├── mpc_backtest        ──▶ src/intraday_mpc/run_backtest.py
        └── quote_sensitivity   ──▶ src/sensitivity/run.py

独立页面直调 (pages/3~5) ──▶ pv_profile.py / src/gaotang_wind / src/h2_pem
```

---

## 快速开始

### 1. 环境准备

建议使用 Python 3.11：

```bash
cd model
pip install -r requirements.txt
```

### 2. 启动后端 API 与前端页面

分别在两个终端启动：

```bash
# 终端 1：启动 FastAPI 后端（默认端口 18900）
cd model
python run_api.py
```

```bash
# 终端 2：启动 Streamlit 前端（默认端口 18888）
cd model
streamlit run app.py --server.port 18888
```

随后浏览器访问 `http://127.0.0.1:18888` 即可使用。

> 如需使用 Renewables.ninja 拉取光伏出力数据，请通过环境变量 `NINJA_API_TOKEN` 配置个人令牌，避免硬编码入代码库。

---

## 子模块文档

- 绿电直连模块说明：[model/src/green_direct/README.md](model/src/green_direct/README.md)
- 偏差考核定容说明：[model/src/kaohe/README.md](model/src/kaohe/README.md)
- 离线独立工具说明：[model/src/offline_models/README.md](model/src/offline_models/README.md)
- 桌面版操作说明：[使用说明.md](使用说明.md)
