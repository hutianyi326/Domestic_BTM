"""Optional 25 operating years / DC replacement at start of operating year 13.
Keeps the original 20-year cashflow implementation separate for regression safety.
"""
import numpy as np

def streams(s,vat_rate):
    import finance_v342 as F
    T=26;L=25;Y=13
    if not 0<=s.replace_downtime_days<=s.annual_operating_days:raise ValueError('换电停机天数须在0至年度运营天数之间')
    if not np.isfinite(s.replace_price) or s.replace_price<0:raise ValueError('直流侧更换单价须为非负有限数')
    cap100=s.cap_kwh/1000.*100
    tpl=F.cost_template(s.p_kw,s.cap_kwh);tot=sum(tpl.values())
    items={k:v/tot*s.K26*cap100 for k,v in tpl.items()}
    vat={'dc':.13,'main_other':.13,'equip_other':.13,'civil':.09,'otherfee':.06,'prep':.13,'land':0.}
    net={k:v/(1+vat[k]) for k,v in items.items()}
    soh=F.soh_end(s.cycles_per_yr*s.annual_operating_days/365.)
    if s.soh_tail is None:
        drop=max(0.,float(soh[-2]-soh[-1]));tail=np.maximum(0.,soh[-1]-drop*np.arange(1,4))
    else:tail=np.asarray(s.soh_tail,float)
    if tail.shape!=(3,) or not np.isfinite(tail).all() or (tail<0).any() or (tail>1).any() or (np.diff(np.r_[soh[-1],tail])>1e-12).any():
        raise ValueError('第11～13年保持率须为3个0～1非递增数，且不高于本容量循环条件下第10年保持率')
    curve=np.r_[soh,tail];avg=np.zeros(T);prev=1.
    for t in range(1,L+1):
        age=t if t<Y else t-Y+1;cur=curve[age-1]
        avg[t]=(cur+(1. if t in (1,Y) else prev))/2;prev=cur
    rev=np.zeros(T)
    for t in range(1,L+1):
        base=(s.rev_base_yuan-s.rev_mech_yuan)*s.post_mech_factor if t>s.mech_years else s.rev_base_yuan
        days=s.annual_operating_days-(s.replace_downtime_days if t==Y else 0)
        rev[t]=base/1e4*days/365.*s.availability*avg[t]
    repl=np.zeros(T);repl[Y]=s.replace_price*cap100;repl_vat=repl-repl/1.13
    opex=np.zeros(T)
    for t in range(1,L+1):opex[t]=(s.opex_per_wh+(s.opex_out_warranty_per_wh if t>s.warranty_years else 0))*cap100*(1+s.opex_growth*(t-1))
    opex_vat=opex-opex/(1+s.vat_opex)
    depr=np.zeros(T)
    depr[1:Y]+=F._ddb_compressed(net['dc']*(1-s.dc_residual),15,Y-1)
    # Keep the original 20-year equipment depreciation period; pad years21-25 with zero.
    depr[1:21]+=F._ddb_compressed((net['main_other']+net['equip_other'])*(1-s.other_residual),20,20)
    # 土建/其他费/预备费: 同 V3.4.2 先扣期末残值比例再按 20 年直线折旧 (期末回收这部分残值); 土地 20 年摊完
    depr[1:21]+=(net['civil']+net['otherfee']+net['prep'])*(1-s.other_residual)/20.
    depr[1:21]+=net['land']/20.
    depr[Y:L+1]+=F._ddb_compressed(repl[Y]/1.13*(1-s.dc_residual),15,L-Y+1)
    resid=np.zeros(T);resid[Y]=items['dc']*s.recover_rate
    resid[L]=repl[Y]*s.recover_rate+items['main_other']*s.other_residual+(net['civil']+net['otherfee']+net['prep'])*s.other_residual
    return dict(items=items,invest0=sum(items.values()),vat_in0=sum(items[k]-net[k] for k in items),rev=rev,repl=repl,repl_vat=repl_vat,
                opex=opex,opex_vat=opex_vat,depr=depr,resid=resid,avg_cap=avg,soh_curve=curve)
