"""Enumerate capacity candidates and keep mechanism assumptions separate."""
import json
import numpy as np
import pandas as pd
from docx import Document
from finance_pv import _npv
from pv_integrated import annual_table
from .engine import Analysis, write_reports

LABEL={False:'储能不拿补差',True:'储能拿补差'}
class JointAnalysis:
    def __init__(self,req,df,progress=lambda **kw:None):
        self.req=req;self.df=df;self.progress=progress;self.analyses={}
    def run(self):
        req=self.req
        caps=sorted(set(req.capacities_mwh or [req.cap_mwh]))
        modes=[False,True] if req.compare_mechanism_modes else [req.pv.mech_to_storage]
        modes_out={};all_costs=[];all_capacity=[];all_curve=[];warnings=[]
        for mode in modes:
            results=[]
            for cap in caps:
                r=req.model_copy(deep=True);r.cap_mwh=cap;r.capacities_mwh=[];r.compare_mechanism_modes=False;r.pv.mech_to_storage=mode
                self.progress(stage='capacity',capacity=cap,storage_premium=mode,message=f'{LABEL[mode]}，容量 {cap:g} MWh')
                a=Analysis(r,self.df,self.progress);self.analyses[(mode,cap)]=a
                x=a.run();results.append((cap,x))
                warnings.extend(x['warnings'])
                all_capacity.append({'补差情景':LABEL[mode],'容量(MWh)':cap,'功率(MW)':cap/req.duration_h,
                    '底线报价(元/kWh)':x['floor']['quote'],'底线状态':x['floor']['message'],
                    '推荐报价(元/kWh)':x['recommended']['quote'],'推荐状态':x['recommended']['message'],
                    '当前报价IRR(%)':None if x['current']['irr'] is None else x['current']['irr']*100,
                    '当前报价目标NPV(万元)':x['current']['npv_at_target']})
                all_costs.extend({'补差情景':LABEL[mode],'容量(MWh)':cap,**v} for v in x['costs'])
                all_curve.extend({'补差情景':LABEL[mode],'容量(MWh)':cap,**v} for v in x['curve'])
            def minimum(key):
                valid=[(c,x[key]) for c,x in results if x[key].get('quote') is not None]
                if not valid:return {'quote':None,'status':'no_verified_candidate','message':'候选容量均未获得已复核达标报价'}
                c,s=min(valid,key=lambda v:(v[1]['quote'],v[0]))
                out={**s,'capacity_mwh':c}
                if any(x[key]['status'] not in ('root','already_met','unreachable') for _,x in results):
                    out['message']+='；部分容量未确认，仅为已复核方案中的最低价'
                return out
            best=max(results,key=lambda v:v[1]['current']['npv_at_target'])
            envelope=[]
            for idx,p in enumerate(np.linspace(req.price_low,req.price_high,req.curve_points)):
                cap,x=max(results,key=lambda v:v[1]['curve'][idx]['目标收益率NPV(万元)'])
                envelope.append({**x['curve'][idx],'最优容量(MWh)':cap})
            modes_out[LABEL[mode]]={'floor':minimum('floor'),'recommended':minimum('recommended'),
                'current':{**best[1]['current'],'capacity_mwh':best[0]},'curve':envelope}
            f=modes_out[LABEL[mode]]['floor']
            modes_out[LABEL[mode]]['current']['margin_to_floor']=req.current_price-f['quote'] if f['quote'] is not None else None
        cost_optima=[]
        groups={}
        for row in all_costs:
            key=(row['补差情景'],row['光伏造价(元/W)'],row['储能造价(元/Wh)'])
            groups.setdefault(key,[]).append(row)
        for (label,pc,sc),rows in groups.items():
            valid=[row for row in rows if row['底线报价(元/kWh)'] is not None]
            best=min(valid,key=lambda row:(row['底线报价(元/kWh)'],row['容量(MWh)'])) if valid else None
            cost_optima.append({'补差情景':label,'光伏造价(元/W)':pc,'储能造价(元/Wh)':sc,
                '最低已复核报价':best['底线报价(元/kWh)'] if best else None,
                '对应容量(MWh)':best['容量(MWh)'] if best else None,
                '说明':'仅在已复核候选中比较，详情见各容量造价敏感性'})
        selected=modes_out[LABEL[req.pv.mech_to_storage]]
        chosen_cap=selected['floor'].get('capacity_mwh',selected['current']['capacity_mwh'])
        self.selected=self.analyses[(req.pv.mech_to_storage,chosen_cap)]
        return {'type':'joint_quote_sensitivity','inputs':req.model_dump(),'selected_mode':LABEL[req.pv.mech_to_storage],
            **selected,'mode_results':modes_out,'capacity_results':all_capacity,'capacity_curve':all_curve,
            'costs':all_costs,'cost_optima':cost_optima,'warnings':list(dict.fromkeys(warnings+[
                '各补差情景分别求解，报价不可跨情景混用；储能拿补差是输入假设，不是模型自动判定的资格。',
                '当前报价和曲线按目标收益率折现的NPV最大选择容量；最低达标报价可能对应另一个容量。',
                '仅比较输入的正容量候选，不包含不配储方案。']))}

def write_joint_reports(a,result,out):
    # Reuse the existing detailed report for the selected scenario's floor capacity.
    selected=a.selected
    stub={**result,'inputs':selected.req.model_dump()}
    stub['costs']=[{k:v for k,v in row.items() if k not in ('补差情景','容量(MWh)')}
                   for row in result['costs'] if row['补差情景']==result['selected_mode'] and row['容量(MWh)']==selected.req.cap_mwh]
    write_reports(selected,stub,out)
    result['cashflow_price']=stub['cashflow_price'];result['cashflow_capacity_mwh']=selected.req.cap_mwh
    result['storage_finance_parameters']=stub['storage_finance_parameters']
    with pd.ExcelWriter(out/'敏感性分析.xlsx',engine='openpyxl',mode='a',if_sheet_exists='replace') as w:
        pd.DataFrame(result['capacity_results']).to_excel(w,sheet_name='容量与报价联合比较',index=False)
        pd.DataFrame(result['capacity_curve']).to_excel(w,sheet_name='各容量机制价收益率',index=False)
        pd.DataFrame(result['costs']).to_excel(w,sheet_name='各容量造价敏感性',index=False)
        pd.DataFrame(result['cost_optima']).to_excel(w,sheet_name='造价与容量联动',index=False)
        for i,(label,res) in enumerate(result['mode_results'].items()):
            pd.DataFrame(res['curve']).to_excel(w,sheet_name=f'最优容量曲线{i+1}',index=False)
        price=result['cashflow_price'];cap=selected.req.cap_mwh
        pv_cfg=selected.req.pv.model_dump()
        pd.DataFrame([{'情景':result['selected_mode'],'容量(MWh)':cap,'机制电价':price,
                       '解释':'原现金流与调度底稿均对应此方案；其余方案见联合比较页。',
                       '执行运营年数':pv_cfg['mech_years']}]).to_excel(w,sheet_name='现金流方案说明',index=False)
        # Make all scenarios/capacities inspectable at the customer's current quote.
        for i,((mode,capacity),child) in enumerate(a.analyses.items(),1):
            x=child.evaluate(a.req.current_price)
            annual_table(x).to_excel(w,sheet_name=f'当前价现金流{i}',index=False)
    d=Document(out/'报价分析报告.docx')
    d.add_heading('容量—机制电价联合分析',1)
    d.add_paragraph('正容量候选网格：'+', '.join(f'{x:g}' for x in sorted(set(a.req.capacities_mwh or [a.req.cap_mwh])))+' MWh。未搜索网格之外的容量。')
    for label,res in result['mode_results'].items():
        d.add_heading(label,2)
        for key,name in [('floor','底线'),('recommended','推荐')]:
            r=res[key];d.add_paragraph(f"{name}：{r['message']}；报价 {r.get('quote')} 元/kWh；对应容量 {r.get('capacity_mwh')} MWh。")
        d.add_paragraph(f"当前报价下按目标NPV最大选择 {res['current']['capacity_mwh']:g} MWh，IRR {res['current']['irr']}。")
    table=d.add_table(rows=1,cols=4);table.style='Table Grid'
    for c,t in zip(table.rows[0].cells,['情景','容量(MWh)','底线价','推荐价']):c.text=t
    for row in result['capacity_results']:
        for c,v in zip(table.add_row().cells,[row['补差情景'],row['容量(MWh)'],row['底线报价(元/kWh)'],row['推荐报价(元/kWh)']]):c.text=str(v)
    d.save(out/'报价分析报告.docx')
    result['files']=['敏感性分析.xlsx','报价分析报告.docx','result.json']
    (out/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
