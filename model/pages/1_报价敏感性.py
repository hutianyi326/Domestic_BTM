"""Independent Streamlit page; the existing app's calculation UI is unchanged."""
import os,time
import pandas as pd
import requests
import streamlit as st
from urllib.parse import quote
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from src.sensitivity.schema import SensitivityRequest

st.set_page_config(page_title='光储报价敏感性',layout='wide')
st.title('光储一体报价敏感性分析')
st.caption('完成后可下载完整光储一体经评报告：前六章项目经评，第七章敏感性分析。')
st.caption('容量与机制电价联合分析 · 全投资税后 IRR · 可分别比较储能拿/不拿补差。')
URL=os.environ.get('API_URL','http://127.0.0.1:18900').rstrip('/')
def call(method,path,**kw):
    headers={'X-API-Token':os.environ['API_TOKEN']} if os.environ.get('API_TOKEN') else {}
    r=requests.request(method,URL+path,headers=headers,timeout=20,**kw)
    r.raise_for_status();return r
try:
    datasets=call('GET','/datasets').json()
except requests.RequestException as exc:
    st.error(f'个人 API 无法连接：{exc}');st.stop()
with st.form('sensitivity'):
    names=[x['name'] for x in datasets if x['name'].endswith('.xlsx')]
    if not names:st.warning('请先在原测算页面上传标准输入。');st.stop()
    selected=st.selectbox('标准输入（电价不含本模块机制补差）',names,index=names.index('标准数据_和田.xlsx') if '标准数据_和田.xlsx' in names else 0)
    joint=st.checkbox('同时优化候选储能容量',value=True)
    capacities=st.text_input('候选容量 (MWh，逗号分隔，最多7项)', '50,100,150')
    take=st.checkbox('主分析情景：储能也拿机制补差',value=True)
    compare=st.checkbox('同时对比储能拿/不拿机制补差',value=True)
    st.caption('拿补差时，每个容量与机制电价重新求解调度，耗时增加。候选只支持正容量，不含不配储方案。')
    from src.storage_lifecycle_ui import render_storage_lifecycle
    lifecycle=render_storage_lifecycle('sensitivity_lifecycle')
    title=st.text_input('报告项目名称','光储报价敏感性分析')
    a,b,c=st.columns(3)
    cap=a.number_input('储能容量 (MWh)',min_value=.01,value=100.)
    dur=b.number_input('储能时长 (h)',min_value=.1,max_value=24.,value=2.)
    sc=c.number_input('储能造价 (元/Wh)',min_value=.01,max_value=10.,value=.83)
    a,b,c=st.columns(3)
    ac=a.number_input('光伏交流容量 (MW)',min_value=.01,value=100.)
    dc=b.number_input('光伏直流容量 (MWp)',min_value=.01,value=130.)
    pc=c.number_input('光伏造价 (元/W)',min_value=.01,max_value=100.,value=2.8)
    a,b,c=st.columns(3)
    ref=a.number_input('参考结算均价 (元/kWh)',min_value=0.,value=.11063,format='%.5f')
    ratio=b.number_input('机制电量比例',min_value=0.,max_value=1.,value=.8)
    years=c.number_input('机制执行运营年数',min_value=0,max_value=25,value=10)
    a,b,c=st.columns(3)
    lo=a.number_input('搜索报价下限 (元/kWh)',min_value=0.,max_value=10.,value=0.)
    hi=b.number_input('搜索报价上限 (元/kWh)',min_value=.001,max_value=10.,value=1.)
    current=c.number_input('客户当前报价 (元/kWh)',min_value=0.,max_value=10.,value=.3168,format='%.4f')
    a,b,c=st.columns(3)
    target=a.number_input('底线全投资税后 IRR (%)',min_value=0.,max_value=100.,value=6.)
    rec=b.number_input('推荐全投资税后 IRR (%)',min_value=0.,max_value=100.,value=7.)
    tick=c.number_input('报价精度 (元/kWh)',min_value=.000001,max_value=.01,value=.0001,format='%.6f')
    with st.expander('调度、财务与敏感性边界'):
        a,b,c=st.columns(3)
        dod=a.number_input('放电深度',min_value=.01,max_value=1.,value=.95)
        effc=b.number_input('充电效率',min_value=.01,max_value=1.,value=.92)
        effd=c.number_input('放电效率',min_value=.01,max_value=1.,value=.92)
        a,b,c=st.columns(3)
        capture=a.number_input('储能捕获率',min_value=.01,max_value=1.,value=.85)
        threshold=b.number_input('调度价差门槛 (元/kWh)',min_value=0.,max_value=5.,value=.2)
        post=c.number_input('机制期满后市场收入系数',min_value=0.,max_value=1.,value=1.)
        mutual=st.checkbox('禁止同时充放（求解时间会增加）',value=False)
        a,b=st.columns(2)
        d1=a.number_input('光伏首年衰减 (%)',min_value=0.,max_value=99.,value=1.)
        da=b.number_input('之后年衰减 (%)',min_value=0.,max_value=3.9,value=.4)
        a,b,c=st.columns(3)
        eq=a.number_input('资本金比例 (%)',min_value=.1,max_value=100.,value=20.)
        rate=b.number_input('贷款利率 (%)',min_value=0.,max_value=100.,value=3.5)
        loan=c.number_input('还款年限',min_value=1,max_value=25,value=15)
        a,b=st.columns(2)
        pcs=a.text_input('光伏造价敏感性 (元/W，逗号分隔，最多7项)','')
        scs=b.text_input('储能造价敏感性 (元/Wh，逗号分隔，最多7项)','')
        st.caption('储能业主分成按100%；全年LP、每日循环上限和午夜SOC锚点开启；保留原模型负价禁放逻辑。其他财务参数沿用光储一体模型默认值，详见导出报告。造价范围留空表示只分析当前造价。')
    submit=st.form_submit_button('开始独立敏感性分析')
if submit:
    try:
        if joint and not capacities.strip():
            raise ValueError('联合分析请至少填写一个正容量候选')
        request=SensitivityRequest(dataset=selected,cap_mwh=cap,duration_h=dur,storage_cost=sc,
            capacities_mwh=[float(x) for x in capacities.replace('，',',').split(',') if x.strip()] if joint else [],
            compare_mechanism_modes=compare,
            dod=dod,charge_eff=effc,discharge_eff=effd,capture=capture,threshold=threshold,forbid_simultaneous=mutual,
            price_low=lo,price_high=hi,current_price=current,price_tick=tick,target_irr=target/100,recommended_irr=rec/100,
            pv_costs=[float(x) for x in pcs.replace('，',',').split(',') if x.strip()],
            storage_costs=[float(x) for x in scs.replace('，',',').split(',') if x.strip()],
            pv={**lifecycle,'mech_to_storage':take,'pv_ac_kw':ac*1000,'pv_dc_kw':dc*1000,'pv_capex_per_w':pc,'mech_ref':ref,'mech_ratio':ratio,
                'mech_years':years,'post_mech_factor':post,'project_title':title,'degr_first':d1/100,'degr_annual':da/100,
                'equity_ratio':eq/100,'loan_rate':rate/100,'loan_years':loan})
        job=call('POST','/sensitivity/jobs',json=request.model_dump()).json()
        st.session_state['sensitivity_job']=job['job_id']
    except (ValueError,requests.RequestException) as exc:st.error(str(exc))
jid=st.session_state.get('sensitivity_job')
if jid:
    st.caption(f'个人任务：{jid}')
    try:
        job=call('GET',f'/jobs/{jid}').json()
        if job['status']=='done':
            result=call('GET',f'/jobs/{jid}/result').json()
            st.subheader(result.get('selected_mode', '储能拿补差' if result['inputs']['pv']['mech_to_storage'] else '储能不拿补差'))
            cols=st.columns(3)
            for col,key,label in zip(cols,('floor','recommended'),('收益底线机制电价','推荐机制电价')):
                s=result[key];col.metric(label,'—' if s['quote'] is None else f"{s['quote']:.6f} 元/kWh");col.caption(s['message']+(f"；对应容量 {s['capacity_mwh']:g} MWh" if s.get('capacity_mwh') is not None else ''))
            ir=result['current']['irr'];cols[2].metric('当前报价全投资税后IRR','无定义' if ir is None else f'{ir:.3%}')
            st.write(f"当前报价距底线：{result['current']['margin_to_floor']:+.6f} 元/kWh" if result['current']['margin_to_floor'] is not None else '区间内未确认报价底线。')
            curve=pd.DataFrame(result['curve']);curve['目标IRR(%)']=result['inputs']['target_irr']*100
            st.line_chart(curve.set_index('机制电价(元/kWh)')[['全投资税后IRR(%)','目标IRR(%)']])
            costs=pd.DataFrame(result['costs']);st.dataframe(costs,hide_index=True)
            if 'capacity_results' in result:
                st.subheader('造价与容量联动')
                st.dataframe(pd.DataFrame(result.get('cost_optima',[])),hide_index=True)
                st.subheader('容量与报价联合比较')
                st.dataframe(pd.DataFrame(result['capacity_results']),hide_index=True)
                st.caption('当前报价按目标NPV最大选容量；最低达标报价对应的容量可能不同。')
                for label,res in result['mode_results'].items():
                    st.write(f"{label}：当前报价最优容量 {res['current']['capacity_mwh']:g} MWh；底线容量 {res['floor'].get('capacity_mwh', '未确认')} MWh；底线价 {res['floor'].get('quote')} 元/kWh")
                    env=pd.DataFrame(res['curve'])
                    st.line_chart(env.set_index('机制电价(元/kWh)')[['最优容量(MWh)']])
                detail=pd.DataFrame(result['capacity_curve'])
                for label,group in detail.groupby('补差情景'):
                    st.write(label+'：各容量收益率曲线')
                    st.line_chart(group.pivot(index='机制电价(元/kWh)',columns='容量(MWh)',values='全投资税后IRR(%)'))
            else:
                st.dataframe(costs.pivot(index='光伏造价(元/W)',columns='储能造价(元/Wh)',values='底线报价(元/kWh)'))
            for msg in result['warnings']:st.info(msg)
            for name in result['files']:
                data=call('GET',f'/jobs/{jid}/files/{quote(name)}').content
                st.download_button('下载 '+name,data,file_name=name,key=jid+name)
        elif job['status']=='error':st.error(job.get('error') or '任务失败')
        elif job['status']=='cancelled':st.warning('任务已取消')
        else:
            st.info(f"任务{job['status']}：{job.get('progress') or {}}")
            if st.button('取消本任务'):call('DELETE',f'/jobs/{jid}');st.rerun()
            time.sleep(2);st.rerun()
    except requests.RequestException as exc:st.error(f'查询任务失败：{exc}')
