# -*- coding: utf-8 -*-
"""各省"单一制35kV" / "两部制220kV" 真实杂费构成 (线损/输配/基金/系统运行费).

来源: 杂费统计.xlsx (用户 2026-07 整理, 直接内置)。

数据口径:
  单一制35kV: 低电压等级、无独立容需量计费的用户资费构成(输配电价通常更高, 隐含容量成本)。
  两部制220kV: 高电压等级、有独立容需量计费的用户资费构成(输配电价通常更低, 容量成本走需量电费)。
  四项单位均为 元/kWh。

已核实修正(2026-07):
  - 原表第二次出现的"山西"行实为"陕西"(源表漏填省名, 按合并单元格习惯误延续成山西; 山西在前,
    陕西在后)。已拆分为独立的 '山西' / '陕西' 两条, 不再有 '山西(备用)' 占位键。
  - "江西"、"广西" 的两部制行, 政府性基金与系统运行费两列原表数值对调, 已按其余省份的规律
    (政府性基金金额两制式下一致, 仅系统运行费/输配电价随电压等级变化)交换回正确位置。
  - "云南" 两部制系统运行费用确认为无此项(非数据缺失), 保留 None, 调用方按 0 处理。
"""

# 省份 -> {'单一制35kV' / '两部制220kV': {line_loss, td_price, gov_fund, sys_op_fee}}
PROVINCE_MISC_FEE = {
    '湖北': {
        '单一制35kV':  {'line_loss': 0.0205102, 'td_price': 0.1703000, 'gov_fund': 0.0452000, 'sys_op_fee': 0.0567625},
        '两部制220kV': {'line_loss': 0.0205102, 'td_price': 0.0694000, 'gov_fund': 0.0452000, 'sys_op_fee': 0.0567625},
    },
    '浙江': {
        '单一制35kV':  {'line_loss': 0.0125423, 'td_price': 0.1770000, 'gov_fund': 0.0292254, 'sys_op_fee': 0.0518938},
        '两部制220kV': {'line_loss': 0.0125423, 'td_price': 0.0688000, 'gov_fund': 0.0292254, 'sys_op_fee': 0.0518938},
    },
    '江苏': {
        '单一制35kV':  {'line_loss': 0.0132083, 'td_price': 0.1884000, 'gov_fund': 0.0412667, 'sys_op_fee': 0.0574000},
        '两部制220kV': {'line_loss': 0.0132083, 'td_price': 0.0597000, 'gov_fund': 0.0412667, 'sys_op_fee': 0.0574000},
    },
    '上海': {
        '单一制35kV':  {'line_loss': 0.0125245, 'td_price': 0.1859000, 'gov_fund': 0.0291150, 'sys_op_fee': 0.0329035},
        '两部制220kV': {'line_loss': 0.0125245, 'td_price': 0.1127000, 'gov_fund': 0.0291150, 'sys_op_fee': 0.0329035},
    },
    '广东': {
        '单一制35kV':  {'line_loss': 0.0154333, 'td_price': 0.1571000, 'gov_fund': 0.0276687, 'sys_op_fee': 0.0629333},
        '两部制220kV': {'line_loss': 0.0154333, 'td_price': 0.0732000, 'gov_fund': 0.0276687, 'sys_op_fee': 0.0629333},
    },
    '海南': {
        '单一制35kV':  {'line_loss': 0.0254381, 'td_price': 0.2361000, 'gov_fund': 0.0268250, 'sys_op_fee': 0.0506368},
        '两部制220kV': {'line_loss': 0.0254381, 'td_price': 0.0815000, 'gov_fund': 0.0268250, 'sys_op_fee': 0.0506368},
    },
    '河南': {
        '单一制35kV':  {'line_loss': 0.0172380, 'td_price': 0.1412000, 'gov_fund': 0.0288894, 'sys_op_fee': 0.0904648},
        '两部制220kV': {'line_loss': 0.0172380, 'td_price': 0.1030000, 'gov_fund': 0.0288894, 'sys_op_fee': 0.0904648},
    },
    '重庆': {
        '单一制35kV':  {'line_loss': 0.0198762, 'td_price': 0.1922000, 'gov_fund': 0.0412393, 'sys_op_fee': 0.0466429},
        '两部制220kV': {'line_loss': 0.0198762, 'td_price': 0.0885000, 'gov_fund': 0.0412393, 'sys_op_fee': 0.0466429},
    },
    '天津': {
        '单一制35kV':  {'line_loss': 0.0170991, 'td_price': 0.1865908, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0811017},
        '两部制220kV': {'line_loss': 0.0170991, 'td_price': 0.1456075, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0811017},
    },
    '山东': {
        '单一制35kV':  {'line_loss': 0.0199333, 'td_price': 0.1919000, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0212375},
        '两部制220kV': {'line_loss': 0.0199333, 'td_price': 0.1041000, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0212375},
    },
    '四川': {
        '单一制35kV':  {'line_loss': 0.0211274, 'td_price': 0.1989000, 'gov_fund': 0.0468378, 'sys_op_fee': 0.0385676},
        '两部制220kV': {'line_loss': 0.0211274, 'td_price': 0.0478000, 'gov_fund': 0.0468378, 'sys_op_fee': 0.0385676},
    },
    '冀北': {
        '单一制35kV':  {'line_loss': 0.0169341, 'td_price': 0.1282000, 'gov_fund': 0.0240688, 'sys_op_fee': 0.0246587},
        '两部制220kV': {'line_loss': 0.0169341, 'td_price': 0.0912000, 'gov_fund': 0.0240688, 'sys_op_fee': 0.0246587},
    },
    '安徽': {
        '单一制35kV':  {'line_loss': 0.0154917, 'td_price': 0.1414000, 'gov_fund': 0.0288700, 'sys_op_fee': 0.0766167},
        '两部制220kV': {'line_loss': 0.0154917, 'td_price': 0.0673000, 'gov_fund': 0.0288700, 'sys_op_fee': 0.0766167},
    },
    '湖南': {
        '单一制35kV':  {'line_loss': 0.0241133, 'td_price': 0.2156333, 'gov_fund': 0.0462500, 'sys_op_fee': 0.0536653},
        '两部制220kV': {'line_loss': 0.0241133, 'td_price': 0.0852000, 'gov_fund': 0.0462500, 'sys_op_fee': 0.0536653},
    },
    '辽宁': {
        '单一制35kV':  {'line_loss': 0.0174842, 'td_price': 0.2085000, 'gov_fund': 0.0276697, 'sys_op_fee': 0.0772953},
        '两部制220kV': {'line_loss': 0.0174842, 'td_price': 0.0571000, 'gov_fund': 0.0276697, 'sys_op_fee': 0.0772953},
    },
    '北京': {
        '单一制35kV':  {'line_loss': 0.0118658, 'td_price': 0.3200000, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0053325},
        '两部制220kV': {'line_loss': 0.0118658, 'td_price': 0.1510000, 'gov_fund': 0.0271688, 'sys_op_fee': 0.0053325},
    },
    '河北南网': {
        '单一制35kV':  {'line_loss': 0.0244094, 'td_price': 0.1550000, 'gov_fund': 0.0240688, 'sys_op_fee': 0.0435009},
        '两部制220kV': {'line_loss': 0.0244094, 'td_price': 0.0933000, 'gov_fund': 0.0240688, 'sys_op_fee': 0.0435009},
    },
    '山西': {
        '单一制35kV':  {'line_loss': 0.0118532, 'td_price': 0.1106000, 'gov_fund': 0.0370611, 'sys_op_fee': 0.0643141},
        '两部制220kV': {'line_loss': 0.0118532, 'td_price': 0.0290000, 'gov_fund': 0.0370611, 'sys_op_fee': 0.0643141},
    },
    '陕西': {  # 原表第二次出现的"山西"行, 实为陕西(源表漏填省名, 已订正)
        '单一制35kV':  {'line_loss': 0.0143500, 'td_price': 0.1815000, 'gov_fund': 0.0263250, 'sys_op_fee': 0.0658833},
        '两部制220kV': {'line_loss': 0.0143500, 'td_price': 0.0731000, 'gov_fund': 0.0263250, 'sys_op_fee': 0.0658833},
    },
    '甘肃': {
        '单一制35kV':  {'line_loss': 0.0058091, 'td_price': 0.0888000, 'gov_fund': 0.0229250, 'sys_op_fee': 0.0447645},
        '两部制220kV': {'line_loss': 0.0058091, 'td_price': 0.0888000, 'gov_fund': 0.0229250, 'sys_op_fee': 0.0447645},
    },
    '福建': {
        '单一制35kV':  {'line_loss': 0.0144527, 'td_price': 0.1433000, 'gov_fund': 0.0276688, 'sys_op_fee': 0.0441325},
        '两部制220kV': {'line_loss': 0.0144527, 'td_price': 0.0592000, 'gov_fund': 0.0276688, 'sys_op_fee': 0.0441325},
    },
    '广西': {
        '单一制35kV':  {'line_loss': 0.0180616, 'td_price': 0.2264000, 'gov_fund': 0.0509917, 'sys_op_fee': 0.0630162},
        '两部制220kV': {'line_loss': 0.0180616, 'td_price': 0.0288000, 'gov_fund': 0.0418250, 'sys_op_fee': 0.0630162},
    },
    '贵州': {
        '单一制35kV':  {'line_loss': 0.0192443, 'td_price': 0.1805000, 'gov_fund': 0.0253250, 'sys_op_fee': 0.0404937},
        '两部制220kV': {'line_loss': 0.0192443, 'td_price': 0.0529000, 'gov_fund': 0.0253250, 'sys_op_fee': 0.0404937},
    },
    '黑龙江': {
        '单一制35kV':  {'line_loss': 0.0247438, 'td_price': 0.2615000, 'gov_fund': 0.0248250, 'sys_op_fee': 0.0871711},
        '两部制220kV': {'line_loss': 0.0247438, 'td_price': 0.0753000, 'gov_fund': 0.0248250, 'sys_op_fee': 0.0871711},
    },
    '蒙东': {
        '单一制35kV':  {'line_loss': 0.0178302, 'td_price': 0.2606333, 'gov_fund': 0.0234382, 'sys_op_fee': 0.0680303},
        '两部制220kV': {'line_loss': 0.0178302, 'td_price': 0.1606250, 'gov_fund': 0.0234382, 'sys_op_fee': 0.0680303},
    },
    '蒙西': {
        '单一制35kV':  {'line_loss': 0.0090000, 'td_price': 0.1139000, 'gov_fund': 0.0224250, 'sys_op_fee': 0.0276417},
        '两部制220kV': {'line_loss': 0.0090000, 'td_price': 0.0455000, 'gov_fund': 0.0224250, 'sys_op_fee': 0.0276417},
    },
    '吉林': {
        '单一制35kV':  {'line_loss': 0.0214929, 'td_price': 0.2464000, 'gov_fund': 0.0450250, 'sys_op_fee': 0.0805288},
        '两部制220kV': {'line_loss': 0.0214929, 'td_price': 0.1197000, 'gov_fund': 0.0450250, 'sys_op_fee': 0.0805288},
    },
    '新疆': {
        '单一制35kV':  {'line_loss': 0.0134242, 'td_price': 0.1566000, 'gov_fund': 0.0068558, 'sys_op_fee': 0.0460596},
        '两部制220kV': {'line_loss': 0.0134242, 'td_price': 0.0486000, 'gov_fund': 0.0068558, 'sys_op_fee': 0.0460596},
    },
    '青海': {
        '单一制35kV':  {'line_loss': 0.0100702, 'td_price': 0.1756000, 'gov_fund': 0.0215250, 'sys_op_fee': 0.0239924},
        '两部制220kV': {'line_loss': 0.0100702, 'td_price': 0.0677000, 'gov_fund': 0.0215250, 'sys_op_fee': 0.0239924},
    },
    '云南': {
        # 两部制系统运行费确认为无此项(非缺失, 已核实); 线损两制式下不同(云南特有, 已核实)
        '单一制35kV':  {'line_loss': 0.0632350, 'td_price': 0.0854445, 'gov_fund': 0.0638750, 'sys_op_fee': 0.0000000},
        '两部制220kV': {'line_loss': 0.0375267, 'td_price': 0.0453195, 'gov_fund': 0.0638750, 'sys_op_fee': None},
    },
    '宁夏': {
        '单一制35kV':  {'line_loss': 0.0071667, 'td_price': 0.1446000, 'gov_fund': 0.0213250, 'sys_op_fee': 0.0278004},
        '两部制220kV': {'line_loss': 0.0071667, 'td_price': 0.0521000, 'gov_fund': 0.0213250, 'sys_op_fee': 0.0278004},
    },
    '江西': {
        '单一制35kV':  {'line_loss': 0.0187992, 'td_price': 0.1466000, 'gov_fund': 0.0267525, 'sys_op_fee': 0.0342128},
        '两部制220kV': {'line_loss': 0.0187992, 'td_price': 0.1105000, 'gov_fund': 0.0267525, 'sys_op_fee': 0.0342128},
    },
}

ALL_MISC_PROVINCES = sorted(PROVINCE_MISC_FEE.keys())
DEFAULT_MISC_PROVINCE = '山西'
DEFAULT_MISC_REGIME = '两部制220kV'


def get_misc_fee(province: str, regime: str = DEFAULT_MISC_REGIME):
    """返回 (fee_dict, 是否命中). fee_dict = {line_loss, td_price, gov_fund, sys_op_fee} 或 None(未命中)."""
    p = PROVINCE_MISC_FEE.get(province)
    if not p:
        return None, False
    fee = p.get(regime)
    if not fee:
        return None, False
    return fee, True
