"""Build the original integrated report and append source-matched sensitivity evidence."""
import json
from pathlib import Path
import pandas as pd
from docx import Document
from pv_integrated import (pv_inputs,integrate_scan,pick_best,summary_rows,write_report,_Doc)

FILENAME='光储一体经评报告_含敏感性分析.docx'

def fmt(v,precision=4):
    if v is None:return '未确认'
    if isinstance(v,(int,float)):return f'{v:,.{precision}f}'
    return str(v)

def table(writer,headers,rows):
    captions={
        '用途':'收益底线与推荐报价',
        '当前价IRR(%)':'容量与报价联合比较',
        '最优容量(MWh)':'机制电价与收益变化',
        '最低已复核报价':'造价与容量敏感性',
        '状态':'造价敏感性',
    }
    caption=next((title for key,title in captions.items() if key in headers),'敏感性分析')
    writer.table(caption,headers,rows)


def build_combined_report(analysis,result,out):
    """All base calculations derive from this exact task, never another task's report."""
    out=Path(out);r=analysis.req;mode=r.pv.mech_to_storage
    if hasattr(analysis,'analyses'):
        children=[(cap,a) for (m,cap),a in analysis.analyses.items() if m==mode]
    else:children=[(r.cap_mwh,analysis)]
    a=children[0][1];cfg=r.pv.model_dump();cfg['mech_price']=r.current_price
    pv,prem=pv_inputs(a.base,cfg)
    raw=[]
    for cap,child in sorted(children):
        metrics,_=child.dispatch_for(r.current_price)
        raw.append({'cap(MWh)':cap,'P(MW)':cap/r.duration_h,**metrics})
    scan,pure,res=integrate_scan(pd.DataFrame(raw),pv,r.duration_h,r.storage_cost,cfg,prem['premium'])
    # Verify both reports use exactly the same cashflow for the same capacity/price.
    import numpy as np
    for cap,child in children:
        np.testing.assert_allclose(res[cap]['cf_after'],child.evaluate(r.current_price)['cf_after'],rtol=0,atol=1e-9)
    best=pick_best(scan,pure);best_res=None if best is None else res[float(best['cap(MWh)'])]
    summary=summary_rows(a.base,cfg,pure,best,best_res,prem)
    mode_label='储能拿补差' if mode else '储能不拿补差'
    bc=[('来源','输入文件',r.dataset,'','同一敏感性任务'),
        ('来源','SHA256',result.get('dataset_sha256','未提供'),'',''),
        ('来源','当前机制电价',r.current_price,'元/kWh',mode_label)]
    sc={'key':'B','name':'日循环约束','desc':'全年LP、日循环上限和午夜SOC锚点'}
    path=out/FILENAME
    write_report(str(path),r.pv.project_title,sc,r.duration_h,r.storage_cost,a.base,cfg,prem,pure,scan,best,best_res,summary,bc)
    doc=Document(path)
    writer=_Doc();writer.doc=doc;writer.n_tab=len(doc.tables)
    # Reflect the actual task inputs in the generated document, without changing the original template.
    for t in doc.tables:
        for row in t.rows:
            if len(row.cells)==3 and row.cells[1].text=='运行参数':
                cell=row.cells[2];cell.text=''
                pa=cell.paragraphs[0];pa.alignment=writer.CN
                pa.paragraph_format.line_spacing_rule=writer.EX
                pa.paragraph_format.line_spacing=writer.Pt(16)
                writer._font(pa.add_run(f'放电深度 {r.dod:g}，充/放电效率 {r.charge_eff:g}/{r.discharge_eff:g}，储能捕获率 {r.capture:g}，年运行330天，可利用率0.99'),'仿宋',10.5)
    writer.P(f'报告口径衔接：正文按当前机制报价 {r.current_price:.6f} 元/kWh、{mode_label}编制；正文以6%折现率NPV最大择优，包含纯光伏不配储基线。'
        f'以下敏感性章节以 {r.target_irr:.2%} 为目标收益率，推荐报价按 {r.recommended_irr:.2%} 反求，仅比较所填正容量候选。两者回答的问题不同，推荐容量可能不同。')
    writer.H('七、机制电价报价与容量敏感性分析')
    writer.H('（一）分析范围及数据来源')
    writer.P(f'输入文件：{r.dataset}；数据天数：{a.days:g}；步长：{a.dt:g}小时；当前报价：{r.current_price:.6f}元/kWh。')
    writer.P('输入文件SHA256：'+result.get('dataset_sha256','未提供'))
    writer.P(f'报价搜索区间 {r.price_low:g}～{r.price_high:g} 元/kWh，向上取整精度 {r.price_tick:g} 元/kWh。正文与本章由同一任务计算，数据、光伏造价、储能造价、机制期限和融资参数一致。')
    caps=sorted(set(r.capacities_mwh or [r.cap_mwh]))
    writer.P('候选容量：'+', '.join(f'{c:g}' for c in caps)+' MWh；不搜索网格之外的容量。')
    modes=result.get('mode_results') or {mode_label:result}
    writer.H('（二）收益底线与推荐报价')
    rows=[]
    for label,x in modes.items():
        for key,name,target in [('floor','收益底线',r.target_irr),('recommended','推荐报价',r.recommended_irr)]:
            s=x[key];irr=s.get('irr')
            rows.append([label,name,f'{target:.2%}',fmt(s.get('quote'),6),fmt(s.get('capacity_mwh',r.cap_mwh),2) if s.get('quote') is not None else '未确认',
                         '未确认' if irr is None else f'{irr:.4%}',s['message']])
    table(writer,['补差情景','用途','目标IRR','机制价(元/kWh)','容量(MWh)','复核IRR','求解状态'],rows)
    for label,x in modes.items():
        cur=x['current'];irr=cur.get('irr');margin=cur.get('margin_to_floor')
        writer.P(f"{label}：当前报价下最优候选容量 {cur.get('capacity_mwh',r.cap_mwh):g} MWh；全投资税后IRR "+('无定义' if irr is None else f'{irr:.4%}')+f"；距已复核底线价 {fmt(margin,6)} 元/kWh。最低达标报价对应的容量可能与当前报价最优容量不同。")
    if result.get('capacity_results'):
        writer.H('（三）容量与报价联合比较')
        table(writer,['补差情景','容量(MWh)','当前价IRR(%)','当前价目标NPV(万元)','底线价','推荐价'],[
            [v['补差情景'],fmt(v['容量(MWh)'],2),fmt(v['当前报价IRR(%)']),fmt(v['当前报价目标NPV(万元)'],2),fmt(v['底线报价(元/kWh)'],6),fmt(v['推荐报价(元/kWh)'],6)] for v in result['capacity_results']])
    writer.H('（四）机制电价与收益变化')
    for label,x in modes.items():
        writer.P(label+'：各电价点在候选容量内按目标NPV最大择优。')
        table(writer,['机制价(元/kWh)','最优容量(MWh)','全投资税后IRR(%)','目标NPV(万元)'],[
            [fmt(v['机制电价(元/kWh)'],6),fmt(v.get('最优容量(MWh)',r.cap_mwh),2),fmt(v['全投资税后IRR(%)']),fmt(v['目标收益率NPV(万元)'],2)] for v in x['curve']])
    writer.H('（五）造价敏感性')
    if result.get('cost_optima'):
        table(writer,['补差情景','光伏造价(元/W)','储能造价(元/Wh)','最低已复核报价','对应容量(MWh)'],[
            [v['补差情景'],fmt(v['光伏造价(元/W)']),fmt(v['储能造价(元/Wh)']),fmt(v['最低已复核报价'],6),fmt(v['对应容量(MWh)'],2)] for v in result['cost_optima']])
    else:
        table(writer,['光伏造价(元/W)','储能造价(元/Wh)','底线价','状态'],[
            [fmt(v['光伏造价(元/W)']),fmt(v['储能造价(元/Wh)']),fmt(v['底线报价(元/kWh)'],6),v['状态']] for v in result['costs']])
    writer.H('（六）结果解释与适用边界')
    writer.P('当前沿用单向补差：比例×max(机制价−参考均价,0)。机制价低于参考均价时补差为零，收益曲线可能呈平台；本报告未计算负补差回缴，不能按双向差价结算解释报价。')
    writer.P('机制价为0沿用不计补差口径。若项目采用双向差价结算，需要先调整计算口径并重算，不能直接采用本报告作为双向结算底价。')
    for warning in result['warnings']:writer.P(warning)
    writer.P('逐时调度、完整现金流与各容量逐点结果详见同任务配套Excel。以上推荐基于所列边界条件，不构成实际收益保证。')
    doc.save(path)
    result['combined_report']={'file':FILENAME,'base_price':r.current_price,'base_mode':mode_label,
        'base_recommended_capacity_mwh':None if best is None else float(best['cap(MWh)']),
        'base_recommendation':'不配储' if best is None else '配储','source_dataset_sha256':result.get('dataset_sha256'),
        'base_irr':(pure if best_res is None else best_res)['indicators']['IRR_after']}
    result['files'].append(FILENAME)
    (out/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    return path
