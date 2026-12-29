# 独立测算工具

- 独立储能收益经评：`src.offline_models.ind.lp_local.run_local` 接收本地逐时或 15 分钟电价字典，`src.offline_models.ind.model.run` 接收项目参数和调度结果，输出收入、经评、敏感性和情景结果。
- 策略复盘：`src.offline_models.review.strategy` 支持本地电价时序、策略模拟和最短放电段约束。示例回归：`python -m src.offline_models.review.test_strategy_minblock`。
- 数据清洗：`python scripts/clean_to_standard.py --help`。

以上补充工具使用 Python／命令行入口。工作区原有的独储定容和日内 MPC 网页入口照常使用。
