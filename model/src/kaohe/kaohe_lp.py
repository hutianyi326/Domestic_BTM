# -*- coding: utf-8 -*-
"""考核感知调度 LP —— 逐窗口两阶段求解

物理边界沿用主工程 core_lp 语义(已内联, 见 solver.py/stdio.py):
  chg_c 充弃电   上限 min(P, 弃电量), 零成本零门槛
  chg_n 充转移电 上限 min(P, 风光实发), 付 售电价 + threshold (负电价按原值计)
  dis   放电     上限 P, 且 风光实发 + dis ≤ inject_cap (第九十八条合功率)
  禁放: 只认「储能售电价<0」标记 (block_during_curt, 与风光储一体同口径);
        弃电量>0 也禁放为可选 (block_by_curt), 默认关 —— 风电弃电量数据普遍不准(常是理论功率−实发)
  SOC ∈ [(1−DOD)/2, (1+DOD)/2] × cap, 跨窗口连续

考核在主工程之外新增 (第九十八条合并申报口径):
  上网偏差 = 风光偏差 werr + (储能实际 − 储能申报)
  储能对并网点出力的净贡献 = 放电 − 充转移电 (cc_in_dev=False, 物理口径, 默认)
    充弃电不计入: 充的是本要弃的风, 风机相应多发, 并网点出力不变。
    cc_in_dev=True 为 2026-09-15 前的口径 (放电 − 充弃电 − 充转移电): 限电时段"比申报多充/少充弃电"
    会被记成并网点出力变化, 凭空产生减免。

四种模式
  joint : 申报 = 纯套利LP(仅价格信息), 锁死; 实际 = max(套利 − 考核)    ★ 默认, 套利优先
  zero  : 不申报(申报恒为 0); 实际 = max(套利 − 考核), 窗口内完全信息   减免优先, 减免乘捕获率计入
  pure  : 实际 = 申报            → 减免 = 0   (对照组: 纯电能量套利)
  god   : 申报与实际同时用完全信息联合优化                             (上界, 不可落地)
"""
import os
import sys
import numpy as np
import pulp

_HERE = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_HERE, '..', 'src')
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import kaohe_rules as KR

MODES = ('joint', 'zero', 'pure', 'god')


def _solver(time_limit=60):
    from solver import get_solver
    return get_solver(time_limit)


class Ctx:
    """一次定容点位的全部标量/向量参数"""

    def __init__(self, data, cap_kwh, p_rated_kw, threshold=0.20,
                 DOD=0.95, CHG_EFF=0.92, DIS_EFF=0.92,
                 block_during_curt=True, allow_chg_curt=True, allow_chg_nonc=True,
                 inject_max_ratio=1.1, inject_cap_kw=None,
                 daily_one_cycle=False, DIS_EFF_for_cycle=None, curt_threshold=0.0,
                 cm=None, use_gamma=True, min_band_kw=1000.0,
                 exempt_curt=True, exempt_drop=True, drop_ratio=0.08,
                 kaohe_price_kw=None,
                 cc_in_dev=False, plan_net_ratio=1.0,
                 exempt_marked=True, exempt_zero_plan=True, block_by_curt=False,
                 aux_from_curt=True, aux_from_pv=True, aux_dis_in_block=True,
                 aux_in_dev=True, forbid_simul=True,
                 aux_only_when_no_gen=False,   # 厂用电选项①: 有发电时段不计厂用电
                 aux_force_storage=False):     # 厂用电选项②: 不发电时段强制场内供应
        self.d = data
        self.dt = data['dt_hours']
        self.cap = float(cap_kwh)
        self.P = float(p_rated_kw)
        self.thr = float(threshold)
        self.curt_thr = float(curt_threshold)                     # 弃电价差下限: 充弃电的虚拟成本 元/kWh (同 core_lp)
        self.eff_c, self.eff_d = float(CHG_EFF), float(DIS_EFF)
        self.smin = (1 - DOD) / 2 * self.cap
        self.smax = (1 + DOD) / 2 * self.cap
        self.smid = (self.smin + self.smax) / 2
        self.daily_one_cycle = bool(daily_one_cycle)
        self.daily_dis_cap = self.cap * DOD * self.eff_d      # 每窗口放电上限 (1 等效循环)
        self.cc_in_dev = bool(cc_in_dev)
        # 充放互斥(一套 PCS 不能同时充放)。考核模块默认常开: 弃电免费时纯 LP 会"一边充弃电一边放",
        #   等于拿 PCS 把弃电过一道送上网(峨山样例的弃电槽都标了禁放, 碰不上; 换份没标的数据就会)。
        #   窗口只有 96/288 槽, 0/1 很便宜。
        self.forbid_simul = bool(forbid_simul)

        act, curt = data['actual'], data['curt']
        ps = np.asarray(data['price_sell'], dtype=float)
        self.p_pv = np.where(ps <= -0.999, 0.0, ps)              # 充转移电付的价: 负电价按原值, ≤-1 为禁放哨兵
        self.p_ess = data['price_ess']                            # 放电收的价
        self.can_dis = (data['price_ess'] >= 0).astype(float) if block_during_curt \
            else np.ones_like(act)                                # 只认「储能售电价<0」标记
        if block_by_curt:                                         # 可选: 弃电量>0 也禁放(2026-09-18 起默认关)
            self.can_dis = np.minimum(self.can_dis, (curt <= 1e-6).astype(float))

        # 充放功率上限 (实发可能为负 = 厂用电, 转移充电上限不能为负, 否则 LP 不可行)
        self.chg_c_max = np.minimum(self.P, curt) if allow_chg_curt else np.zeros_like(act)
        self.chg_n_max = np.minimum(self.P, np.clip(act, 0, None)) if allow_chg_nonc else np.zeros_like(act)
        if inject_cap_kw is None and inject_max_ratio:
            inject_cap_kw = float(np.nanmax(act)) * float(inject_max_ratio)
        self.dis_max = np.minimum(self.P, np.clip(inject_cap_kw - act, 0, None)) \
            if inject_cap_kw else np.full_like(act, self.P)
        self.dis_max = self.dis_max * self.can_dis

        # ── 场站厂用电 (关口表内). 计量口径:
        #    并网点计量 = 实发 − 实发直供厂用 − 电网买电(供厂用) + 储能上网放电 − 转移充电
        #    弃电直供厂用 / 储能放电供厂用 都在表内消化, 不上网, 所以不进计量;
        #    但"动用实发去供厂用"和"从电网买电"会改变计量 → 进偏差考核 (aux_in_dev=True)
        self.aux_D = np.clip(np.asarray(data.get('aux_load'), dtype=float), 0, None) \
            if data.get('aux_load') is not None else None
        self.aux_on = self.aux_D is not None and float(self.aux_D.sum()) > 1e-9
        self.aux_must = None
        if self.aux_on:
            _nog = np.clip(act, 0, None) <= 1e-6
            if aux_only_when_no_gen:          # 有发电时认为场站自供, 不进模型
                self.aux_D = np.where(_nog, self.aux_D, 0.0)
                self.aux_on = float(self.aux_D.sum()) > 1e-9
            if self.aux_on and aux_force_storage:
                self.aux_must = _nog & (self.aux_D > 1e-9)
        self.aux_only_when_no_gen = bool(aux_only_when_no_gen)
        self.aux_force_storage = bool(aux_force_storage)
        if self.aux_on:
            self.aux_bp = np.asarray(data['aux_buy_price'], dtype=float)
            self.aux_c_max = np.minimum(self.P * 1e9, curt) if aux_from_curt else np.zeros_like(act)
            self.aux_p_max = np.clip(act, 0, None) if aux_from_pv else np.zeros_like(act)
            self.aux_s_max = np.full_like(act, self.P) if aux_dis_in_block \
                else np.full_like(act, self.P) * self.can_dis
            self.aux_in_dev = bool(aux_in_dev)
        else:
            self.aux_D = None

        # 考核要素
        cap_kw = data['station_cap_kw']
        self.allow = KR.allow_band(data['plan'], cap_kw, min_band_kw)
        self.exempt = KR.exempt_mask(
            data['werr'], curt, cap_kw, drop_ratio=drop_ratio,
            use_curtail=exempt_curt, use_drop=exempt_drop,
            marked=data.get('exempt_marked') if exempt_marked else None,
            plan_kw=data['plan'] if exempt_zero_plan else None,
            actual_kw=act if exempt_zero_plan else None)
        self.cm_raw = KR.price_cm() if cm is None else float(cm)
        self.plan_net_ratio = float(plan_net_ratio)
        self.cm = self.cm_raw * self.plan_net_ratio               # 有效考核单价 = C_m × 计划曲线考核结算系数
        self.use_gamma = use_gamma
        kp = data.get('price_node', data['price_sell']) if kaohe_price_kw is None else kaohe_price_kw
        if use_gamma:
            self.g_over, self.g_under = KR.gamma_split(kp)
        else:
            self.g_over = np.ones_like(act); self.g_under = np.ones_like(act)
        self.werr = data['werr']

    def baseline_fee(self, idx):
        return KR.kaohe_fee(self.werr[idx], np.zeros(len(idx)), self.allow[idx],
                            self.d.get('price_node', self.d['price_sell'])[idx], self.cm,
                            self.exempt[idx], self.dt, self.use_gamma)

    def fee(self, idx, offset):
        return KR.kaohe_fee(self.werr[idx], offset, self.allow[idx],
                            self.d.get('price_node', self.d['price_sell'])[idx], self.cm,
                            self.exempt[idx], self.dt, self.use_gamma)


def _net(ctx, dis, cc, cn, alp=None, alg=None):
    """对并网点出力的净贡献 (LP 表达式或数组均可). 物理口径不含充弃电。

    厂用电(关口表内)两项: 动用实发去供厂用 → 少上网; 从电网买电供厂用 → 记为下网。
    弃电直供/储能放电供厂用不上网也不下网, 不进计量。
    """
    base = dis - cc - cn if ctx.cc_in_dev else dis - cn
    if getattr(ctx, 'aux_on', False) and ctx.aux_in_dev and alp is not None:
        base = base - alp - alg
    return base


def _vars(m, ctx, idx, tag):
    n = len(idx)
    dis = [pulp.LpVariable(f"{tag}d{i}", 0, float(ctx.dis_max[idx[i]])) for i in range(n)]
    cc = [pulp.LpVariable(f"{tag}c{i}", 0, float(ctx.chg_c_max[idx[i]])) for i in range(n)]
    cn = [pulp.LpVariable(f"{tag}n{i}", 0, float(ctx.chg_n_max[idx[i]])) for i in range(n)]
    so = [pulp.LpVariable(f"{tag}s{i}", ctx.smin, ctx.smax) for i in range(n)]
    return dis, cc, cn, so


def _aux_vars(m, ctx, idx, tag, dis, cc, cn):
    """厂用电四通路 + 平衡/用途/功率约束 + 充放互斥(一套 PCS 不能同时充放)。

    没有厂用电时返回 (None, None, None, None), 模型与旧版同构。
    互斥必须加: 供厂用按购电价结算(远高于上网价), 纯 LP 会"一边充免费弃电一边放给厂用",
    等于让弃电无损绕过 SOC 上限。窗口只有 96/288 槽, 0/1 很便宜。
    """
    if not getattr(ctx, 'aux_on', False):
        return None, None, None, None
    n = len(idx)
    alc = [pulp.LpVariable(f"{tag}ac{i}", 0, float(ctx.aux_c_max[idx[i]])) for i in range(n)]
    alp = [pulp.LpVariable(f"{tag}ap{i}", 0, float(ctx.aux_p_max[idx[i]])) for i in range(n)]
    als = [pulp.LpVariable(f"{tag}as{i}", 0, float(ctx.aux_s_max[idx[i]])) for i in range(n)]
    alg = [pulp.LpVariable(f"{tag}ag{i}", 0) for i in range(n)]
    _must = ctx.aux_must if getattr(ctx, 'aux_must', None) is not None else None
    for i in range(n):
        t = idx[i]
        m += alc[i] + alp[i] + als[i] + alg[i] == float(ctx.aux_D[t])      # 厂用电平衡
        # 强制场内供应的槽不硬钉 alg=0 —— 电池不够时会让整个窗口不可行。
        # 改成在目标里重罚买网电(见 _arb), 物理供不上才买, 买了的量如实报成"未满足"。
        m += cc[i] + alc[i] <= float(ctx.d['curt'][t])                     # 弃电用途: 充储 + 直供
        m += cn[i] + alp[i] <= float(max(ctx.d['actual'][t], 0.0))         # 实发用途: 充储 + 直供
        m += dis[i] + als[i] <= ctx.P                                      # 放电功率共用
    return alc, alp, als, alg


def _simul_lock(m, ctx, idx, tag, dis, cc, cn, als=None):
    """充放互斥 0/1 + 单套 PCS 总功率(充+放 ≤ P)。ctx.forbid_simul 关掉时什么都不加。"""
    if not getattr(ctx, 'forbid_simul', True):
        return
    n = len(idx)
    y = [pulp.LpVariable(f"{tag}y{i}", cat='Binary') for i in range(n)]
    for i in range(n):
        _d = dis[i] + als[i] if als is not None else dis[i]
        m += cc[i] + cn[i] + _d <= ctx.P          # 一套 PCS: 充 + 放 总功率 ≤ 额定
        m += cc[i] + cn[i] <= ctx.P * y[i]
        m += _d            <= ctx.P * (1 - y[i])


def _soc_link(m, ctx, dis, cc, cn, so, soc0, als=None):
    """als = 储能供厂用(可选): 同一块电池, SOC 与日循环都要算上"""
    _d = (lambda i: dis[i] + als[i]) if als is not None else (lambda i: dis[i])
    for i in range(len(so)):
        prev = soc0 if i == 0 else so[i - 1]
        m += so[i] == prev + (cc[i] + cn[i]) * ctx.eff_c * ctx.dt - _d(i) / ctx.eff_d * ctx.dt
    if ctx.daily_one_cycle:                       # 主工程 B 情景: 每日总放电 ≤ 1 等效循环
        m += pulp.lpSum([_d(i) * ctx.dt for i in range(len(so))]) <= ctx.daily_dis_cap


def _arb(ctx, idx, dis, cc, cn, aux=None):
    """电能量套利 (元): 放电收 p_ess; 充转移电付 p_pv+threshold; 充弃电电量免费, 但付弃电价差下限 curt_thr
    (两个门槛都是决策用的虚拟成本, 不进 run_year 报出的实际套利收入)

    aux=(alc, alp, als, alg) 时另计厂用电自用收益: 弃电/储能供厂用按购电价省钱,
    动用实发另扣售电价机会成本, 电网买电是"没省下"的部分(不入目标)。
    """
    e = pulp.lpSum([
        ctx.p_ess[idx[i]] * dis[i] * ctx.dt
        - (ctx.p_pv[idx[i]] + ctx.thr) * cn[i] * ctx.dt
        - ctx.curt_thr * cc[i] * ctx.dt
        for i in range(len(idx))])
    if aux is not None:
        alc, alp, als, alg = aux
        e += pulp.lpSum([
            (alc[i] + als[i]) * ctx.aux_bp[idx[i]] * ctx.dt
            + alp[i] * (ctx.aux_bp[idx[i]] - ctx.p_pv[idx[i]]) * ctx.dt
            for i in range(len(idx))])
        _must = getattr(ctx, 'aux_must', None)
        if _must is not None:            # 强制场内供应: 买网电重罚, 物理供不上才会买
            _M = float(np.nanmax(ctx.aux_bp) * 10 + 10)
            e -= pulp.lpSum([alg[i] * _M * ctx.dt
                             for i in range(len(idx)) if _must[idx[i]]])
    return e


def _kaohe(m, ctx, idx, dis, cc, cn, sd, tag, sd_vars=None, aux=None, sd_aux=None):
    """考核费用表达式 (元). sd: 固定申报数组; sd_vars: (dis_d, cc_d, cn_d) 变量形式

    aux / sd_aux = 实际 / 申报 的厂用电四通路, 用于把"动用实发供厂用"与"买网电供厂用"
    计入并网点计量 (见 _net)。
    """
    n = len(idx)
    xo = [pulp.LpVariable(f"{tag}xo{i}", 0) for i in range(n)]
    xu = [pulp.LpVariable(f"{tag}xu{i}", 0) for i in range(n)]
    terms = []
    for i in range(n):
        t = idx[i]
        s_act = _net(ctx, dis[i], cc[i], cn[i],
                     *( (aux[1][i], aux[3][i]) if aux is not None else (None, None) ))
        s_dec = sd[i] if sd_vars is None else _net(
            ctx, sd_vars[0][i], sd_vars[1][i], sd_vars[2][i],
            *( (sd_aux[1][i], sd_aux[3][i]) if sd_aux is not None else (None, None) ))
        dev = ctx.werr[t] + s_act - s_dec
        m += xo[i] >= dev - ctx.allow[t]
        m += xu[i] >= -dev - ctx.allow[t]
        if ctx.exempt[t]:
            continue
        terms.append((ctx.g_over[t] * xo[i] + ctx.g_under[t] * xu[i]) * ctx.dt * ctx.cm)
    return pulp.lpSum(terms) if terms else 0


def _get(vs):
    return np.array([(v.value() or 0.0) for v in vs])


def _soc_roll(ctx, soc0, dis, cc, cn, als=None):
    """按调度结果逐槽滚 SOC, 返回窗口末 SOC (als = 供厂用放电, 同一块电池)"""
    soc = soc0
    for i in range(len(dis)):
        _d = dis[i] + (als[i] if als is not None else 0.0)
        soc += (cc[i] + cn[i]) * ctx.eff_c * ctx.dt - _d / ctx.eff_d * ctx.dt
        soc = min(max(soc, ctx.smin), ctx.smax)
    return soc


def run_window(ctx, idx, soc0, mode='joint', time_limit=60):
    """求解一个窗口. 返回 dict(dis, chg_c, chg_n, s_act, s_dec, soc_end)"""
    if mode not in MODES:
        raise ValueError(f"LP 模式只支持 {MODES}, 收到 {mode!r}")
    slv = _solver(time_limit)
    n = len(idx)
    dd, dc, dn = np.zeros(n), np.zeros(n), np.zeros(n)
    z = np.zeros(n)
    da = (z.copy(), z.copy(), z.copy(), np.array(ctx.aux_D[idx], dtype=float)) \
        if ctx.aux_on else None          # 申报侧厂用电缺省: 全部买网电

    # ── Stage 1: 申报. pure/joint = 纯套利 LP (只用价格信息); zero = 不申报(恒 0); god 在 Stage 2 里作变量 ──
    if mode in ('pure', 'joint'):
        m1 = pulp.LpProblem("declare", pulp.LpMaximize)
        d1, c1, n1, o1 = _vars(m1, ctx, idx, "a")
        a1 = _aux_vars(m1, ctx, idx, "a", d1, c1, n1)
        _soc_link(m1, ctx, d1, c1, n1, o1, soc0, als=(a1[2] if ctx.aux_on else None))
        _simul_lock(m1, ctx, idx, "a", d1, c1, n1, als=(a1[2] if ctx.aux_on else None))
        m1 += _arb(ctx, idx, d1, c1, n1, aux=(a1 if ctx.aux_on else None))
        m1.solve(slv)
        if pulp.LpStatus[m1.status] == 'Optimal':
            dd, dc, dn = _get(d1), _get(c1), _get(n1)
            if ctx.aux_on:
                da = tuple(_get(v) for v in a1)
    s_dec = _net(ctx, dd, dc, dn, *((da[1], da[3]) if da is not None else (None, None)))
    if mode == 'pure':
        return dict(dis=dd, chg_c=dc, chg_n=dn, s_act=s_dec, s_dec=s_dec,
                    aux=da, soc_end=_soc_roll(ctx, soc0, dd, dc, dn,
                                              als=(da[2] if da is not None else None)))

    # ── Stage 2: 实际出力 (申报锁死 / 申报为 0), 或 god 模式联合优化 ──
    m2 = pulp.LpProblem("execute", pulp.LpMaximize)
    d2, c2, n2, o2 = _vars(m2, ctx, idx, "s")
    a2 = _aux_vars(m2, ctx, idx, "s", d2, c2, n2)
    _soc_link(m2, ctx, d2, c2, n2, o2, soc0, als=(a2[2] if ctx.aux_on else None))
    _simul_lock(m2, ctx, idx, "s", d2, c2, n2, als=(a2[2] if ctx.aux_on else None))
    if mode == 'god':
        ed, ec, en, eo = _vars(m2, ctx, idx, "e")     # 申报也是决策变量 (须物理可行)
        ea = _aux_vars(m2, ctx, idx, "e", ed, ec, en)
        _soc_link(m2, ctx, ed, ec, en, eo, soc0, als=(ea[2] if ctx.aux_on else None))
        _simul_lock(m2, ctx, idx, "e", ed, ec, en, als=(ea[2] if ctx.aux_on else None))
        khe = _kaohe(m2, ctx, idx, d2, c2, n2, None, "g", sd_vars=(ed, ec, en),
                     aux=(a2 if ctx.aux_on else None), sd_aux=(ea if ctx.aux_on else None))
    else:
        khe = _kaohe(m2, ctx, idx, d2, c2, n2, s_dec, "j",
                     aux=(a2 if ctx.aux_on else None))
    m2 += _arb(ctx, idx, d2, c2, n2, aux=(a2 if ctx.aux_on else None)) - khe
    m2.solve(slv)
    if pulp.LpStatus[m2.status] != 'Optimal':
        return dict(dis=dd, chg_c=dc, chg_n=dn, s_act=s_dec, s_dec=s_dec, aux=da,
                    soc_end=_soc_roll(ctx, soc0, dd, dc, dn,
                                      als=(da[2] if da is not None else None)),
                    infeasible=True)
    sd_, sc_, sn_ = _get(d2), _get(c2), _get(n2)
    sa_ = tuple(_get(v) for v in a2) if ctx.aux_on else None
    if mode == 'god':
        ga_ = tuple(_get(v) for v in ea) if ctx.aux_on else None
        s_dec = _net(ctx, _get(ed), _get(ec), _get(en),
                     *((ga_[1], ga_[3]) if ga_ is not None else (None, None)))
    return dict(dis=sd_, chg_c=sc_, chg_n=sn_, aux=sa_,
                s_act=_net(ctx, sd_, sc_, sn_,
                           *((sa_[1], sa_[3]) if sa_ is not None else (None, None))),
                s_dec=s_dec,
                soc_end=_soc_roll(ctx, soc0, sd_, sc_, sn_,
                                  als=(sa_[2] if sa_ is not None else None)))


def run_year(ctx, mode='joint', verbose=False, time_limit=60):
    """跑全年所有窗口. 返回年度指标 dict (元, kWh)"""
    n = len(ctx.d['actual'])
    dis = np.zeros(n); cc = np.zeros(n); cn = np.zeros(n)
    s_act = np.zeros(n); s_dec = np.zeros(n); soc_ser = np.zeros(n)
    alc = np.zeros(n); alp = np.zeros(n); als = np.zeros(n); alg = np.zeros(n)
    soc = ctx.smid; nfail = 0; socs = []
    for w, idx in enumerate(ctx.d['windows']):
        socs.append(soc)
        r = run_window(ctx, idx, soc, mode=mode, time_limit=time_limit)
        dis[idx] = r['dis']; cc[idx] = r['chg_c']; cn[idx] = r['chg_n']
        s_act[idx] = r['s_act']; s_dec[idx] = r['s_dec']
        if r.get('aux') is not None:
            alc[idx], alp[idx], als[idx], alg[idx] = r['aux']
        _c = soc
        for _j, _i in enumerate(idx):
            _dj = r['dis'][_j] + (r['aux'][2][_j] if r.get('aux') is not None else 0.0)
            _c += (r['chg_c'][_j] + r['chg_n'][_j]) * ctx.eff_c * ctx.dt - _dj / ctx.eff_d * ctx.dt
            _c = min(max(_c, ctx.smin), ctx.smax); soc_ser[_i] = _c
        soc = r['soc_end']; nfail += int(r.get('infeasible', False))
        if verbose and (w + 1) % 60 == 0:
            print(f"    窗口 {w+1}/{len(ctx.d['windows'])}")

    allidx = np.concatenate(ctx.d['windows']) if ctx.d['windows'] else np.arange(0)
    # 减免按偏差方向分解: 欠发(补放电) vs 超发(吸充电)
    off = (s_act - s_dec)
    we_ = ctx.werr
    red_by_dir = {}
    for nm, msk in [("欠发", we_[allidx] < 0), ("超发", we_[allidx] >= 0)]:
        sub = allidx[msk]
        b = ctx.baseline_fee(sub) if len(sub) else 0.0
        f = ctx.fee(sub, off[sub]) if len(sub) else 0.0
        red_by_dir[nm] = b - f
    act_pow = np.abs(off[allidx])
    red_by_dir["动作槽占比"] = float((act_pow > 0.01).mean())
    red_by_dir["平均动作功率"] = float(act_pow[act_pow > 0.01].mean()) if (act_pow > 0.01).any() else 0.0
    dt = ctx.dt
    arb = float(((ctx.p_ess[allidx] * dis[allidx]
                  - ctx.p_pv[allidx] * cn[allidx]) * dt).sum())
    # ── 厂用电自用: 与套利分开记账。计入收益的是【储能增量】= LP 最优 − 无储基线,
    #    无储基线 = 没有电池时弃电/实发本来就能直供的那部分(逐槽闭式最优, 无时间耦合)
    aux_rows = {}
    if ctx.aux_on:
        D = ctx.aux_D[allidx]; bp = ctx.aux_bp[allidx]
        _curt = ctx.d['curt'][allidx]; _act = np.clip(ctx.d['actual'][allidx], 0, None)
        aux_net = float((((alc[allidx] + als[allidx]) * bp
                          + alp[allidx] * (bp - ctx.p_pv[allidx])) * dt).sum())
        _bc = np.minimum(D, _curt)
        _bp_use = (bp > ctx.p_pv[allidx]).astype(float)
        _bpv = np.minimum(D - _bc, _act) * _bp_use
        aux_base = float(((_bc * bp + _bpv * (bp - ctx.p_pv[allidx])) * dt).sum())
        _simul = int(((cc[allidx] + cn[allidx] > 1.0)
                      & (dis[allidx] + als[allidx] > 1.0)).sum())
        _must = getattr(ctx, 'aux_must', None)
        _unmet = float((alg[allidx][_must[allidx]] * dt).sum()) if _must is not None else 0.0
        aux_rows = dict(
            aux_mode=('仅不发电时段' if ctx.aux_only_when_no_gen else '全时段')
                     + ('; 不发电时段强制场内供应' if ctx.aux_force_storage else ''),
            aux_unmet_kwh=_unmet,
            aux_load_kwh=float((D * dt).sum()),
            aux_curt_kwh=float((alc[allidx] * dt).sum()),
            aux_pv_kwh=float((alp[allidx] * dt).sum()),
            aux_dis_kwh=float((als[allidx] * dt).sum()),
            aux_grid_kwh=float((alg[allidx] * dt).sum()),
            aux_self_ratio=float(1 - (alg[allidx] * dt).sum() / max((D * dt).sum(), 1e-9)),
            aux_saving_yuan=aux_net,
            aux_saving_base_yuan=aux_base,
            aux_saving_gain_yuan=aux_net - aux_base,
            simul_slots=_simul,
        )
    base = ctx.baseline_fee(allidx)
    fee = ctx.fee(allidx, (s_act - s_dec)[allidx])
    return dict(
        mode=mode,
        annual_arb_yuan=arb,
        baseline_kaohe_yuan=base,
        residual_kaohe_yuan=fee,
        kaohe_saving_yuan=base - fee,
        dis_kwh=float((dis[allidx] * dt).sum()),
        chg_c_kwh=float((cc[allidx] * dt).sum()),
        chg_n_kwh=float((cn[allidx] * dt).sum()),
        # 年循环 = 放电量(含供厂用) ÷ (装机 × DOD × 放电效率), 经评模板 Q33 口径(2026-10-14 统一;
        #   旧口径 放电量 ÷ 装机 少算 DOD×η放 ≈ 12.6%, 衰减偏慢、NPV 偏乐观)
        cycles=float(((dis[allidx] + als[allidx]) * dt).sum()
                     / ((ctx.smax - ctx.smin) * ctx.eff_d)) if ctx.cap else 0.0,
        n_windows=len(ctx.d['windows']), n_infeasible=nfail,
        soc_start_p50=float(np.percentile(socs, 50)) if socs else 0.0,
        red_by_dir=red_by_dir,
        **aux_rows,
        series=dict(dis=dis, chg_c=cc, chg_n=cn, s_act=s_act, s_dec=s_dec, soc=soc_ser,
                    aux_curt=alc, aux_pv=alp, aux_dis=als, aux_grid=alg),
    )
