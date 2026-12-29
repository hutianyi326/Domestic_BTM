"""Reuse the original dispatch and cashflow functions; do not change their formulas."""
import math
import numpy as np
import pandas as pd
from scipy.optimize import brentq
from storage_lifecycle import storage_kwargs,lifecycle_rows
from core_lp import run_one_point, load_standard_data
from finance_pv import calc, StorageAddon, _npv
from pv_integrated import pv_baseline, pv_inputs, annual_table, mech_premium, _storage_mech_yuan

STATUS = {'root':'找到达标临界价','already_met':'区间下限已达标（非全局最低价）',
          'unreachable':'区间上限仍未达标','non_monotone':'收益非单调，需人工复核',
          'ambiguous_cashflow':'现金流多次变号，无法确认唯一 IRR','unverified':'调度切换导致临界价未通过复核，需缩小区间检查'}

def crossings(cf):
    s=np.sign(np.asarray(cf)[np.abs(cf)>1e-8])
    return int(np.count_nonzero(np.diff(s)))

def solve_price(evaluate, target, low, high, tick):
    """Use unrounded cashflows and verify the upward-rounded executable quote."""
    def value(p): return _npv(evaluate(float(p))['cf_after'], target)
    grid=np.linspace(low,high,17); vals=[value(p) for p in grid]
    if any(b < a-1e-5 for a,b in zip(vals,vals[1:])):
        return {'status':'non_monotone','message':STATUS['non_monotone'],'quote':None}
    if vals[0]>=0:
        code='already_met';root=low
    elif vals[-1]<0:
        return {'status':'unreachable','message':STATUS['unreachable'],'quote':None,'npv_at_high':vals[-1]}
    else:
        code='root';root=float(brentq(value,low,high,xtol=min(tick/100,1e-8)))
    quote=math.ceil((root-1e-12)/tick)*tick
    # Rounding must not silently return an under-target price.
    if value(quote)<-1e-7: quote+=tick
    if quote>high+1e-10:
        return {'status':'unreachable','message':'搜索区间内没有满足报价精度的达标价','quote':None}
    x=evaluate(quote)
    if _npv(x['cf_after'], target) < -1e-7:
        return {'status':'unverified','message':STATUS['unverified'],'quote':None}
    if crossings(x['cf_after']) != 1:
        return {'status':'ambiguous_cashflow','message':STATUS['ambiguous_cashflow'],'quote':None,
                'npv_critical_price':root,'cashflow_sign_changes':crossings(x['cf_after'])}
    return {'status':code,'message':STATUS[code],'critical_price':root,'quote':round(quote,9),
            'irr':x['indicators']['IRR_after'],'npv_at_target':_npv(x['cf_after'],target),
            'cashflow_sign_changes':crossings(x['cf_after'])}

class Analysis:
    def __init__(self, req, df, progress=lambda **kw:None):
        df = df[0] if isinstance(df, tuple) else df
        self.req=req; self.df=df; self.cache={}; self.progress=progress
        self.dt=float(df.attrs.get('dt_hours',1.))
        self.days=float(df['日期'].dt.normalize().nunique())
        self.base=pv_baseline(df,self.days,self.dt)
        if not self.base['gen_mwh']>0: raise ValueError('光伏实发电量为零，不能反求机制电价')
        self.dispatch_cache={}; self.last_dispatch_key=None; self.max_simultaneous=0
        progress(stage='dispatch',message=f'容量 {req.cap_mwh:g} MWh 调度计算')
        self.metrics,self.dispatch=self.dispatch_for(0., need_dispatch=True)

    def dispatch_for(self,price,need_dispatch=False):
        r=self.req
        cfg=r.pv.model_dump();cfg['mech_price']=float(price)
        premium=mech_premium(cfg) if r.pv.mech_to_storage else 0.
        key=float(premium)
        if key in self.dispatch_cache and (not need_dispatch or self.last_dispatch_key==key):
            return self.dispatch_cache[key], self.dispatch if need_dispatch else None
        df=self.df.copy()
        chg=dis=None
        if premium>0:
            ess='储能售电价(元/kWh)' if '储能售电价(元/kWh)' in df else '售电价(元/kWh)'
            c=df['售电价(元/kWh)'].to_numpy(float);d=df[ess].to_numpy(float)
            df['_sensitivity_chg']=np.where(c<900,c+premium,c)
            df['_sensitivity_dis']=np.where(d>-.999,d+premium,d)
            chg,dis='_sensitivity_chg','_sensitivity_dis'
        self.progress(stage='dispatch',capacity=r.cap_mwh,price=price,premium=premium,
                      message='按容量和机制电价重新优化调度' if premium else '基础调度')
        metrics=run_one_point(df,r.cap_mwh*1000,r.cap_mwh*1000/r.duration_h,
            threshold=r.threshold,DOD=r.dod,CHG_EFF=r.charge_eff,DIS_EFF=r.discharge_eff,
            sys_opex_per_kwh=0.,capture_rate=r.capture,share_ratio=1.,conversion_factor=1.,
            block_during_curt=True,forbid_simul=r.forbid_simultaneous,daily_one_cycle=True,
            daily_lp_mode=False,full_year_lp=True,daily_anchor_soc=True,return_dispatch=True,
            chg_price_col=chg,dis_price_col=dis)
        dp=metrics.pop('_dispatch')
        metrics['年上网放电(kWh)']=metrics['年放电(kWh)']
        self.max_simultaneous=max(self.max_simultaneous,metrics.get('同时充放时段数',0))
        self.dispatch_cache[key]=metrics
        # Keep only one time-series in memory; other price points cache scalar metrics.
        self.dispatch=dp;self.last_dispatch_key=key
        return metrics,dp if need_dispatch else None

    def evaluate(self,price,pv_cost=None,storage_cost=None):
        r=self.req; pc=r.pv.pv_capex_per_w if pv_cost is None else pv_cost
        sc=r.storage_cost if storage_cost is None else storage_cost
        key=(float(price),float(pc),float(sc))
        if key not in self.cache:
            cfg=r.pv.model_dump();cfg.update(mech_price=float(price),pv_capex_per_w=pc)
            pv,prem=pv_inputs(self.base,cfg)
            metrics,_=self.dispatch_for(price)
            storage=StorageAddon(cap_kwh=r.cap_mwh*1000,p_kw=r.cap_mwh*1000/r.duration_h,K26=sc,
                rev_base_yuan=metrics['F_折算收益(元)'],cycles_per_yr=metrics['年循环'],
                rev_mech_yuan=_storage_mech_yuan(metrics,metrics['F_折算收益(元)'],prem['premium']) if cfg['mech_to_storage'] else 0.,mech_years=cfg['mech_years'],post_mech_factor=cfg['post_mech_factor'], **storage_kwargs(cfg))
            self.cache[key]=calc(pv,storage)
        return self.cache[key]

    def run(self):
        r=self.req; self.progress(stage='sensitivity',message='报价反求与造价敏感性')
        solve=lambda fn,t:solve_price(fn,t,r.price_low,r.price_high,r.price_tick)
        floor=solve(self.evaluate,r.target_irr);recommended=solve(self.evaluate,r.recommended_irr)
        curve=[]
        for p in np.linspace(r.price_low,r.price_high,r.curve_points):
            x=self.evaluate(p); i=x['indicators']
            curve.append({'机制电价(元/kWh)':float(p),'全投资税后IRR(%)':None if i['IRR_after'] is None else i['IRR_after']*100,
                          '资本金IRR(%)':None if i['IRR_equity'] is None else i['IRR_equity']*100,
                          '目标收益率NPV(万元)':_npv(x['cf_after'],r.target_irr),'现金流变号次数':crossings(x['cf_after'])})
        costs=[]
        for pc in sorted(set(r.pv_costs+[r.pv.pv_capex_per_w])):
            for sc in sorted(set(r.storage_costs+[r.storage_cost])):
                s=solve(lambda p:self.evaluate(p,pc,sc),r.target_irr)
                costs.append({'光伏造价(元/W)':pc,'储能造价(元/Wh)':sc,'底线报价(元/kWh)':s['quote'],'状态':s['message']})
        current=self.evaluate(r.current_price)
        warnings=['容量仅在给定候选网格内比较，不代表连续容量全局最优。',
            '储能拿补差时逐个电价重新优化调度；机制期满后扣除补差，但沿用该调度电量，不重新优化期满后的调度。',
            '输入电价须不含本模块追加的机制补差，负储能售电价沿用原模型禁放标记。',
            '补差沿用原模型 max(机制价−参考均价,0) 口径，不模拟负补差回缴。',
            '推荐报价依据指定的更高目标收益率，不等同于对未来收益的保证。',
            '财务参数使用现有光储一体模型口径；新模块未开放的参数保持该模型默认值。']
        if self.max_simultaneous:warnings.append(f"已求解调度中最多有 {self.max_simultaneous} 个同时充放时段；建议开启充放互斥后复核报价。")
        if self.days<365:warnings.append(f'输入仅 {self.days:g} 天，沿用原模型年化到365天。')
        warnings += [f'{item}：{value}；{note}' for _,item,value,note in lifecycle_rows(r.pv.model_dump())]
        result={'type':'quote_sensitivity','inputs':r.model_dump(),'dataset_days':self.days,'baseline':self.base,
            'dispatch_metrics':self.dispatch_for(r.current_price)[0],'dispatch_metrics_price':r.current_price,'floor':floor,'recommended':recommended,'curve':curve,'costs':costs,
            'current':{'price':r.current_price,'irr':current['indicators']['IRR_after'],
                       'npv_at_target':_npv(current['cf_after'],r.target_irr),
                       'margin_to_floor':r.current_price-floor['quote'] if floor['quote'] is not None else None},
            'warnings':warnings}
        return result

    def dispatch_table(self,price=None):
        if price is not None:self.dispatch_for(price,need_dispatch=True)
        dp=self.dispatch
        return pd.DataFrame({'日期':self.df['日期'].astype(str),'时':self.df['时'],
            '充电价':dp['chg_price'],'放电价':dp['dis_price'],'弃电充储(kW)':dp['chg_curt_kw'],
            '转移充储(kW)':dp['chg_nonc_kw'],'放电(kW)':dp['discharge_kw'],'SOC(kWh)':dp['soc_kwh']})

def write_reports(a,result,out):
    from docx import Document
    from openpyxl.chart import ScatterChart,Series,Reference
    import json
    r=a.req;chosen=result['floor'].get('quote');chosen=r.current_price if chosen is None else chosen
    annual=annual_table(a.evaluate(chosen)); curves=pd.DataFrame(result['curve']);costs=pd.DataFrame(result['costs'])
    from dataclasses import asdict
    summary=[]
    for k,v in r.model_dump().items():
        if isinstance(v,dict):
            summary += [{'项目':f'{k}.{n}','值':str(x)} for n,x in v.items()]
        else:
            summary.append({'项目':k,'值':str(v)})
    selected_metrics,_=a.dispatch_for(chosen)
    cfg=r.pv.model_dump();cfg['mech_price']=chosen
    mech_y=_storage_mech_yuan(selected_metrics,selected_metrics['F_折算收益(元)'],mech_premium(cfg)) if r.pv.mech_to_storage else 0.
    defaults=asdict(StorageAddon(cap_kwh=r.cap_mwh*1000,p_kw=r.cap_mwh*1000/r.duration_h,K26=r.storage_cost,
        rev_base_yuan=selected_metrics['F_折算收益(元)'],cycles_per_yr=selected_metrics['年循环'],rev_mech_yuan=mech_y,
        mech_years=r.pv.mech_years,post_mech_factor=r.pv.post_mech_factor, **storage_kwargs(r.pv.model_dump())))
    result['storage_finance_parameters']=defaults
    summary += [{'项目':f'储能财务.{k}','值':str(v)} for k,v in defaults.items()]
    if 'dataset_sha256' in result:summary.append({'项目':'输入文件SHA256','值':result['dataset_sha256']})
    for k in ('floor','recommended','current'):
        summary += [{'项目':f'{k}.{n}','值':str(v)} for n,v in result[k].items()]
    summary += [{'项目':'说明','值':w} for w in result['warnings']]
    with pd.ExcelWriter(out/'敏感性分析.xlsx',engine='openpyxl') as w:
        pd.DataFrame(summary).to_excel(w,sheet_name='边界与报价',index=False)
        curves.to_excel(w,sheet_name='机制价收益率曲线',index=False)
        costs.to_excel(w,sheet_name='造价敏感性',index=False)
        annual.to_excel(w,sheet_name='现金流',index=False)
        a.dispatch_table(chosen).to_excel(w,sheet_name='固定配置调度底稿',index=False)
        ws=w.book['机制价收益率曲线'];chart=ScatterChart();chart.title='机制电价与全投资税后IRR'
        chart.x_axis.title='元/kWh';chart.y_axis.title='IRR (%)'
        chart.series.append(Series(Reference(ws,min_col=2,min_row=2,max_row=ws.max_row),Reference(ws,min_col=1,min_row=2,max_row=ws.max_row),title='全投资税后IRR'))
        ws.add_chart(chart,'H2')
    d=Document();d.add_heading(r.pv.project_title,0)
    d.add_paragraph(f'固定配储 {r.cap_mwh:g} MWh / {r.cap_mwh/r.duration_h:g} MW；目标：全投资税后 IRR {r.target_irr:.2%}。')
    for key,label in [('floor','收益底线'),('recommended','推荐报价')]:
        s=result[key];d.add_heading(label,1)
        d.add_paragraph(s['message'])
        if s.get('quote') is not None:d.add_paragraph(f"机制电价 {s['quote']:.6f} 元/kWh；复核 IRR {s['irr']:.4%}。")
    d.add_heading('报价依据与边界',1)
    for row in summary:d.add_paragraph(f"{row['项目']}：{row['值']}")
    d.add_heading('造价敏感性',1);table=d.add_table(rows=1,cols=4);table.style='Table Grid'
    for c,s in zip(table.rows[0].cells,costs.columns):c.text=s
    for row in result['costs']:
        for c,v in zip(table.add_row().cells,row.values()):c.text='—' if v is None else str(v)
    d.add_paragraph(f'配套Excel现金流按机制电价 {chosen:.6f} 元/kWh 计算。第 {r.pv.mech_years+1} 个运营年起补差停发。')
    d.save(out/'报价分析报告.docx')
    result['cashflow_price']=chosen
    result['files']=['敏感性分析.xlsx','报价分析报告.docx','result.json']
    (out/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
