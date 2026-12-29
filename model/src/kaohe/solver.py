# -*- coding: utf-8 -*-
"""LP 求解器选择 (自 主工程 src/core_lp.py 内联, 增加 config 钉死)

优先级: 环境变量 LP_SOLVER > config.LP_SOLVER > 'cbc'

⚠️ 求解器不是无关紧要的实现细节。Stage1 纯套利 LP 高度退化(大量目标值相同、
   申报曲线不同的最优解), 选哪个顶点直接决定 Stage2 能拿到多少减免。同一份数据
   上 CBC 与 HiGHS 的减免相差约 11%。所以必须钉死, 且换求解器要当作口径变更看待。
"""
import os

import pulp


def _name():
    env = os.environ.get("LP_SOLVER")
    if env:
        return env.lower()
    try:
        import config
        return str(getattr(config, "LP_SOLVER", "cbc")).lower()
    except Exception:
        return "cbc"


def get_solver(time_limit=None):
    """返回 PuLP 求解器对象。

    'highs': HiGHS (highspy 直绑), LP 快 1.5~2x, MILP 快 3~5x; 未安装则回退 CBC
    'cbc'  : PULP_CBC_CMD, PuLP 自带, 无外部依赖
    """
    if time_limit is None:
        try:
            import config
            time_limit = getattr(config, "LP_TIME_LIMIT", 60)
        except Exception:
            time_limit = 60
    if _name() == "highs":
        try:
            s = pulp.HiGHS(msg=0, timeLimit=time_limit)
            if s.available():
                return s
        except Exception:
            pass          # highspy 未装 → 回退 CBC (⚠️ 结果会变, 见模块 docstring)
    return pulp.PULP_CBC_CMD(msg=0, timeLimit=time_limit)


def active_name():
    """当前实际生效的求解器名, 供运行日志打印"""
    s = get_solver()
    return "highs" if isinstance(s, pulp.HiGHS) else "cbc"
