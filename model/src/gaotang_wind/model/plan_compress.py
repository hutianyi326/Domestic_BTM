# -*- coding: utf-8 -*-
"""新能源发电能力优化 · 出清计划压降规则引擎
《山东电网新能源发电能力优化试运行方案》(试运行 2026-10-10 ~ 12-10) 及附件 1《调整原则(试行)》

条款对应 (15 分钟一个出清周期, 功率 MW)
  第二条 触发: 出清计划 > 额定容量 10%, 且实际出力连续两个出清周期低于计划、欠发比例 > θ (暂定 0.1)
  第三条 压降: ΔP% = 两周期欠发比例均值 × β
              纳入出清的预测 = 原上报超短期预测 × (1 − ΔP%), 持续 α 个周期
              附件 2 算例: T1、T2 触发, T3 留给现货系统计算, 压 T4~T7 → 计算间隔 lag = 1
  第四条 恢复: 压降中连续两个周期执行到位 → 压降期内已压的不恢复, 之后分 γ 个周期恢复
              (γ=2: 第一次 ΔP/2, 第二次原值)
  第五/六条 压降中或恢复后仍欠发 → 按第三条再压; 新 ΔP 用当时(已压降)的出清计划算
  七个试运行场景见 SCENARIOS; 不是免考规则, 两个细则的偏差考核照旧(方案第四部分第 5 条)

文件没写清、按假设实现的口径 (都可切换, 等试运行数据校准):
  ① 执行到位 in_place='theta': 不满足触发条件即算到位 (欠发比例 ≤ θ, 或计划 ≤ 10% 额定)
                     'band' : |实际 − 计划| ≤ 两个细则允许偏差带 (kaohe_rules.allow_band)
  ② 压降窗口结束时还没到位 hold=True: 维持最后的 ΔP 直到到位 (原文"执行到位才分批恢复")
                          hold=False: 不看是否到位, 窗口结束即按 γ 批恢复
  ③ 只压新能源那部分计划: 压降后的出清计划 = 配储申报 + min(新能源计划, 原上报预测 × (1 − ΔP%))
     没有预测数据时退化为 新能源计划 × (1 − ΔP%) —— 市场本来就把计划压在预测以下的时段会高估压降
     触发 / 到位按场站合并计量判 (第九十八条: 计划与实际都含配储)
  ④ follow_plan=True: 场站按 AGC 跟随压降后的计划, 超出部分弃掉; False = 照发
  ⑤ 判定按滚动的相邻两周期; 一次触发用过的周期不再参与下一次触发/到位判定
  ⑥ γ > 2 时线性分批: 第 k 次按 ΔP × (γ − k) / γ
"""
import numpy as np

import kaohe_rules as KR

SCENARIOS = {
    '场景一': dict(theta=0.10, alpha=3, beta=1.0, gamma=2),
    '场景二': dict(theta=0.10, alpha=3, beta=1.2, gamma=2),
    '场景三': dict(theta=0.10, alpha=4, beta=1.0, gamma=2),
    '场景四': dict(theta=0.10, alpha=4, beta=1.3, gamma=1),
    '场景五': dict(theta=0.10, alpha=4, beta=1.5, gamma=2),
    '场景六': dict(theta=0.15, alpha=4, beta=1.5, gamma=2),
    '场景七': dict(theta=0.15, alpha=5, beta=1.5, gamma=2),
}
DEFAULT_SCENARIO = '场景五'      # 附件 1 暂定 α=4、γ=2; β 取附件 2 算例的 1.5

STAGE_NAMES = {0: '正常', 1: '压降', 2: '维持压降', 3: '恢复'}


class CompressState:
    """在线版状态机: 逐周期推进, 供储能 MPC 闭环仿真用 (计划取决于储能过去的动作).

    每个周期:  d, s = st.begin(t)          → 本周期生效的压降比例 / 阶段 (之前的周期已决定)
               st.preview(t0, t1)           → 已经排定的未来压降比例 (控制器此刻能知道的)
               st.end(t, plan_eff, act)     → 用本周期执行结果判触发 / 到位, 排后续周期
    """

    def __init__(self, n, cap_mw, theta=0.10, alpha=4, beta=1.5, gamma=2, lag=1,
                 min_plan_ratio=0.10, in_place='theta', hold=True):
        if in_place not in ('theta', 'band'):
            raise ValueError(f"in_place 只支持 'theta' / 'band', 收到 {in_place!r}")
        self.n, self.cap = n, float(cap_mw)
        self.theta, self.alpha, self.beta, self.gamma, self.lag = theta, alpha, beta, gamma, lag
        self.min_plan_ratio, self.in_place, self.hold = min_plan_ratio, in_place, hold
        self.sched_dp = np.full(n, np.nan)       # 已排定的压降比例 (nan = 未排定)
        self.sched_st = np.zeros(n, dtype=int)
        self.dp = np.zeros(n); self.stage = np.zeros(n, dtype=int)
        self.plan_eff = np.zeros(n); self.act_eff = np.zeros(n)
        self.short = np.zeros(n, dtype=bool); self.ok = np.ones(n, dtype=bool)
        self.trig = np.zeros(n, dtype=bool); self.dp_trig = np.zeros(n)
        self.mode = 0          # 0 正常 / 1 压降中(含窗口后维持) / 3 已排恢复
        self.dp_cur = 0.0
        self.win_end = -1      # 当前压降窗口最后一个周期
        self.rec_end = -1      # 恢复排程最后一个周期
        self.last_used = -1    # 最近一次触发/到位判定用到的最后一个周期

    def _sched(self, k, d, s):
        if 0 <= k < self.n:
            self.sched_dp[k] = d; self.sched_st[k] = s

    def begin(self, t):
        """本周期生效的压降比例与阶段"""
        if np.isnan(self.sched_dp[t]) and self.mode == 1 and t > self.win_end:
            if self.hold:                              # 窗口已过但还没到位: 维持原压降
                self._sched(t, self.dp_cur, 2)
            else:                                      # 不看到位: 窗口结束即按 γ 批恢复
                for j in range(1, self.gamma):
                    self._sched(t + j - 1, self.dp_cur * (self.gamma - j) / self.gamma, 3)
                self.rec_end = t + self.gamma - 2; self.mode = 3
        if np.isnan(self.sched_dp[t]):
            d, s = 0.0, 0
        else:
            d, s = float(self.sched_dp[t]), int(self.sched_st[t])
        if self.mode == 3 and t > max(self.rec_end, self.win_end):
            self.mode = 0
        self.dp[t], self.stage[t] = d, s
        return d, s

    def preview(self, t0, t1):
        """周期 [t0, t1) 已确定的压降比例. 只读, 不推进状态"""
        out = np.zeros(max(0, t1 - t0))
        for i, k in enumerate(range(t0, min(t1, self.n))):
            if not np.isnan(self.sched_dp[k]):
                out[i] = self.sched_dp[k]
            elif self.mode == 1 and k > self.win_end and self.hold:
                out[i] = self.dp_cur
        return out

    def pair_open(self, t):
        """周期 t 能否与 t−1 组成判定对 (一次触发/到位用过的周期不再参与)"""
        return t >= 1 and t - 1 > self.last_used

    def end(self, t, plan_eff, act):
        """录入本周期的(合并计量)计划与实际, 判触发/到位. 返回是否触发"""
        self.plan_eff[t], self.act_eff[t] = plan_eff, act
        p, a = plan_eff, act
        ratio = (p - a) / p if p > 0 else 0.0
        self.short[t] = (p > self.min_plan_ratio * self.cap) and (a < p) and (ratio > self.theta)
        if self.in_place == 'theta':
            self.ok[t] = not self.short[t]
        else:
            band = float(KR.allow_band(p * 1000.0, self.cap * 1000.0)) / 1000.0
            self.ok[t] = abs(a - p) <= band
        if not self.pair_open(t):
            return False
        # ── 第三/五/六条: 连续两个周期欠发超阈值 → 触发 ──
        if self.short[t - 1] and self.short[t]:
            r0 = (self.plan_eff[t - 1] - self.act_eff[t - 1]) / self.plan_eff[t - 1]
            dnew = min(1.0, 0.5 * (r0 + ratio) * self.beta)
            self.trig[t] = True; self.dp_trig[t] = dnew
            s0 = t + 1 + self.lag
            self.sched_dp[s0:] = np.nan                # 之前排的恢复/压降作废, 以新触发为准
            for k in range(s0, s0 + self.alpha):
                self._sched(k, dnew, 1)
            self.win_end = s0 + self.alpha - 1
            self.dp_cur = dnew; self.mode = 1; self.last_used = t
            return True
        # ── 第四条: 压降中连续两个周期执行到位 → 窗口结束后分 γ 个周期恢复 ──
        if self.mode == 1 and self.ok[t - 1] and self.ok[t]:
            start = max(t + 1 + self.lag, self.win_end + 1)
            for k in range(self.win_end + 1, start):   # 窗口已过、恢复还没生效的周期仍按原压降
                self._sched(k, self.dp_cur, 2)
            for j in range(1, self.gamma):
                self._sched(start + j - 1, self.dp_cur * (self.gamma - j) / self.gamma, 3)
            self.rec_end = start + self.gamma - 2
            self.mode = 3; self.last_used = t
        return False


def compressed_plan(plan, fixed, d, fcst=None):
    """压降后的出清计划 = 配储申报 + min(新能源计划, 预测 × (1 − ΔP))"""
    if d <= 0:
        return plan
    comp = plan - fixed
    base = comp if fcst is None else max(fcst, 0.0)
    return fixed + min(comp, base * (1.0 - d))


def simulate(plan_mw, act_mw, cap_mw, fcst_mw=None, fixed_mw=None, theta=0.10, alpha=4, beta=1.5,
             gamma=2, lag=1, min_plan_ratio=0.10, in_place='theta', hold=True, follow_plan=True):
    """逐周期回放压降规则 (实际出力是外生的历史值).

    plan_mw : 不受压降时的实时出清计划 (市场出清结果, 合并计量口径含配储)
    act_mw  : 不受压降时的并网点实际出力 (含配储; follow_plan 时作为可发上限)
    cap_mw  : 额定容量, 用于"计划 > 10% 额定"与允许偏差带分档
    fcst_mw : 新能源原上报超短期预测; None = 直接对新能源计划打折 (上限估计)
    fixed_mw: 计划里不受压降的部分 (配储申报); None = 全部是新能源计划
    返回 dict: plan_eff / act_eff / dp(该周期生效的压降比例) / stage / short / ok / trig / dp_trig
    """
    plan = np.asarray(plan_mw, dtype=float)
    act = np.asarray(act_mw, dtype=float)
    fc = None if fcst_mw is None else np.asarray(fcst_mw, dtype=float)
    n = len(plan)
    fixed = np.zeros(n) if fixed_mw is None else np.asarray(fixed_mw, dtype=float)
    st = CompressState(n, cap_mw, theta, alpha, beta, gamma, lag, min_plan_ratio, in_place, hold)
    for t in range(n):
        d, _ = st.begin(t)
        p = compressed_plan(plan[t], fixed[t], d, None if fc is None else fc[t])
        a = min(act[t], p) if (d > 0 and follow_plan) else act[t]
        st.end(t, p, a)
    return dict(plan_in=plan, act_in=act, plan_eff=st.plan_eff, act_eff=st.act_eff, dp=st.dp,
                stage=st.stage, short=st.short, ok=st.ok, trig=st.trig, dp_trig=st.dp_trig)


def summarize(res, dt_h=0.25, price=None):
    """回放结果汇总. price: 与周期对齐的电价 (元/MWh), 给了就折算少发收入"""
    lost = np.clip(res['act_in'] - res['act_eff'], 0.0, None)
    cut = np.clip(res['plan_in'] - res['plan_eff'], 0.0, None)
    st = res['stage']
    out = {
        '触发次数': int(res['trig'].sum()),
        '欠发超阈值周期': int(res['short'].sum()),
        '压降周期': int((st == 1).sum()),
        '维持压降周期': int((st == 2).sum()),
        '恢复周期': int((st == 3).sum()),
        '受影响小时': float(((st > 0) & (res['dp'] > 0)).sum() * dt_h),
        '计划被压电量MWh': float(cut.sum() * dt_h),
        '少发电量MWh': float(lost.sum() * dt_h),
        '平均ΔP': float(res['dp_trig'][res['trig']].mean()) if res['trig'].any() else 0.0,
    }
    if price is not None:
        out['少发收入元'] = float((lost * np.asarray(price, dtype=float)).sum() * dt_h)
    return out
