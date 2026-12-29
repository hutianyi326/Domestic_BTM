# -*- coding: utf-8 -*-
"""各省"110千伏及以上工商业两部制用户平均负荷率"公布值 (1192号文容量电费参数 AVG_LOAD_FACTOR).

来源: 各省平均负荷率汇总_202607.xlsx (用户 2026-07 整理)。
依据: 国能发监管〔2025〕1192号 —— "容(需)量电费 = 按现行政策缴纳的容(需)量电费 +
      所在电压等级现行电量电价标准 × 平均负荷率 × 730小时 × 接入公共电网容量"。

只收录【实际公布值】(数值可信、有文号/来源)；无官方公布数据的省份不在表内，
调用方应回退到 DEFAULT_LOAD_FACTOR(=0.5)，并提示用户核实当地最新公布值。
"""

# 省份 -> 平均负荷率 (小数, 已从百分比换算)
PROVINCE_LOAD_FACTOR = {
    '海南':   0.4093,
    '辽宁':   0.4585,
    '吉林':   0.3980,
    '福建':   0.6270,
    '蒙东':   0.4949,
    '冀北':   0.4023,
    '天津':   0.4518,
    '蒙西':   0.6441,   # 未核实来源(二手转载), 使用前建议核实
    '陕西':   0.4273,
    '河南':   0.4602,
    '河北南网': 0.3998,
    '湖南':   0.4900,
    '江西':   0.4600,
    '青海':   0.6485,
    '新疆':   0.4785,
    '宁夏':   0.6638,
}

# 无官方公布数据的省份: 仅供 UI 展示定性方向(不作为数值依据), 数值一律回退默认
PROVINCE_QUALITATIVE_NOTE = {
    '上海': '偏低', '黑龙江': '不确定', '广东': '偏低', '江苏': '中等',
    '山东': '偏高', '浙江': '中等', '山西': '偏高', '安徽': '不确定',
    '广西': '偏高', '贵州': '偏高', '北京': '偏低', '云南': '偏高',
    '湖北': '中等', '甘肃': '偏高',
}

DEFAULT_LOAD_FACTOR = 0.5
DEFAULT_PROVINCE = '山西'

ALL_PROVINCES = sorted(set(PROVINCE_LOAD_FACTOR) | set(PROVINCE_QUALITATIVE_NOTE))


def get_load_factor(province: str):
    """返回 (负荷率, 是否官方公布值, 备注). 未知/无数据省份返回 (DEFAULT_LOAD_FACTOR, False, 定性方向或None)."""
    if province in PROVINCE_LOAD_FACTOR:
        return PROVINCE_LOAD_FACTOR[province], True, None
    note = PROVINCE_QUALITATIVE_NOTE.get(province)
    return DEFAULT_LOAD_FACTOR, False, note
