"""Shared editable lifecycle controls; safe inside either page's form."""
import streamlit as st

def render_storage_lifecycle(key):
    mode=st.selectbox('储能生命周期模式',['legacy20_y11_dc','custom25_y13_dc'],
        index=1,format_func=lambda x:'原模式：运营20年，第11个运营年换直流侧' if x.startswith('legacy') else '默认：运营25年，第13个运营年换整个直流侧',key=key+'_mode')
    st.caption('此选项用于光储一体及储能增量评价、容量推荐和报价敏感性。原储能单体指标及原造价反求仍保留20年标准口径。')
    with st.expander('25年模式参数（仅25年模式生效）'):
        price=st.number_input('整个直流侧更换单价 (元/Wh)',min_value=0.,max_value=10.,value=.20,step=.01,key=key+'_price')
        days=st.number_input('更换停机天数',min_value=0.,max_value=330.,value=0.,step=1.,key=key+'_days')
        tail=st.text_input('第11～13年末容量保持率 (%)，逗号分隔；留空自动延伸',value='',key=key+'_tail',
            help='填写3个非递增百分数。须不高于对应循环条件下第10年保持率。')
        st.caption('留空：按所选循环曲线第9→10年的绝对降幅线性延伸；一充一放示例为78.05%、76.76%、75.47%。这是延伸假设，非厂家保证值。')
        st.caption('首批运行12年，第13个运营年更换（现金流表第14年），新直流侧按恢复初始名义容量假设运行至第25年。停机默认0天假设，可修改。')
        st.caption('新旧直流侧分别按12/13年原模板加速法折旧，非直流资产及建设期利息按20年折旧；回收/残值比例沿用原模式。交流设备继续计龄，未额外计列更新费用；全站质保不重启。')
    if mode=='legacy20_y11_dc':
        return {'storage_mode':mode}
    parsed=None
    if tail.strip():
        try:parsed=[float(x.strip())/100 for x in tail.replace('，',',').split(',')]
        except ValueError:
            st.error('第11～13年保持率格式不对（应为3个逗号分隔的百分数），本次按留空自动延伸计算。')
            parsed=None
    return {'storage_mode':mode,'storage_replace_price':float(price),'storage_soh_tail':parsed,'storage_replace_downtime_days':float(days)}
