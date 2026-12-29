"""本地策略复盘的数据接口。离线计算直接接收价格时序。"""
from datetime import datetime


class HubError(RuntimeError):
    pass


def _d(value):
    return datetime.strptime(str(value)[:10], '%Y-%m-%d').date()


def fetch(*args, **kwargs):
    raise HubError('个人离线版请传入本地电价时序 rows。')
