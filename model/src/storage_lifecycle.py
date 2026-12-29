"""Lifecycle configuration shared by regular PV+storage and quote sensitivity."""
LEGACY='legacy20_y11_dc'
EXTENDED='custom25_y13_dc'

def storage_kwargs(cfg):
    mode=cfg.get('storage_mode',LEGACY)
    if mode==LEGACY:return {}
    if mode!=EXTENDED:raise ValueError('未知储能生命周期模式')
    return {'lifecycle_mode':mode,'life_years':25,'replace_year':13,
            'replace_price':float(cfg.get('storage_replace_price',.20)),
            'soh_tail':cfg.get('storage_soh_tail'),
            'replace_downtime_days':float(cfg.get('storage_replace_downtime_days',0))}

def lifecycle_rows(cfg):
    if cfg.get('storage_mode',LEGACY)==LEGACY:return []
    tail=cfg.get('storage_soh_tail')
    extension='按所选循环曲线第9→10年绝对降幅线性延伸第11～13年（假设）' if tail is None else '用户指定第11～13年末保持率：'+', '.join(f'{x:.2%}' for x in tail)
    return [('储能生命周期','模式','自定义25年·第13个运营年换整个直流侧','不是原20年经评模式'),
        ('储能生命周期','更换单价',cfg.get('storage_replace_price',.2),'元/Wh，按原额定容量计'),
        ('储能生命周期','更换停机',cfg.get('storage_replace_downtime_days',0),'天，只影响第13个运营年电能量收益'),
        ('储能生命周期','衰减延伸',extension,'第一批运行12年，第二批运行13年；新直流侧按恢复初始名义容量假设'),
        ('储能生命周期','折旧假设','原直流侧12年、新直流侧13年按原模板加速法压缩提完；非直流设备20年','运营期与折旧期分开，未将交流设备折旧拉到25年'),
        ('储能生命周期','其他边界','原直流侧回收和期末残值比例沿用原模型；换电由资本金承担','交流设备继续计龄；运维不重启全站质保，不额外假设交流设备更新费用')]

def lifecycle_text(cfg):
    if cfg.get('storage_mode',LEGACY)==LEGACY:
        return '运营期20年，第11个运营年更换整个直流侧（0.20元/Wh）'
    return f"自定义运营期25年，第13个运营年更换整个直流侧（{float(cfg.get('storage_replace_price',.2)):g}元/Wh；现金流表第14年）"
