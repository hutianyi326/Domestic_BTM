# -*- coding: utf-8 -*-
"""多厂区批量运行 + MD5 缓存

与 pipeline/green_direct/runner.py 完全对齐:
  cache_key(*args)        -- 生成 12 位 MD5 缓存 key
  load_or_run(path, fn)   -- 缓存命中则加载，否则执行 fn() 并保存

扩展:
  run_factory_lp          -- 单厂区 × 单场景 LP（业主自投 or 售电合同）
  run_self_invest_factory  -- 业主自投：纯光伏 + 光储，带缓存
  run_seller_contracts     -- 售电合同：3厂×4合同×2方案，带缓存
"""
import hashlib
import pickle
import time
from pathlib import Path

import numpy as np

from . import lp as _lp
from . import data as _data


# ── 缓存工具（与 pipeline/runner.py 完全相同）────────────────────────────

def cache_key(*args):
    """生成 12 位 MD5 缓存 key（对标 pipeline/runner.py::cache_key）."""
    seed = pickle.dumps(args)
    return hashlib.md5(seed).hexdigest()[:12]


def load_or_run(cache_path, fn):
    """缓存命中则加载，否则跑 fn() 并保存（对标 pipeline/runner.py::load_or_run）.

    LP 单次耗时约 30s，12 次并行约 10min；缓存后 < 1s 完成。
    """
    cache_path = Path(cache_path)
    if cache_path.exists():
        print(f'  [cache hit]  {cache_path.name}', flush=True)
        with open(cache_path, 'rb') as f:
            return pickle.load(f)
    t0     = time.time()
    result = fn()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with open(cache_path, 'wb') as f:
        pickle.dump(result, f)
    print(f'  [cache save] {cache_path.name}  ({time.time()-t0:.1f}s)', flush=True)
    return result


# ── 业主自投运行 ─────────────────────────────────────────────────────────

def run_self_invest_factory(factory_name, monthly_kwh, factory_cfg,
                             pv_times, pv_cf,
                             avoided_base_8760, avoided_8760, spot_8760,
                             params_override=None, cache_dir=None):
    """业主自投：纯光伏 + 光储，各带 MD5 缓存.

    Parameters
    ----------
    factory_name    : str
    monthly_kwh     : list[int]
    factory_cfg     : dict  {'transformer_kva': int, 'pv_max_kw': int}
    pv_times, pv_cf : 光伏时序
    avoided_base_8760, avoided_8760, spot_8760 : 8760h 价格向量
    params_override : dict | None  覆盖 lp.DEFAULT_PARAMS
    cache_dir       : Path | None  None=不缓存

    Returns
    -------
    list of result_dict（含 _res，可继续经评）
    """
    load_8760 = _data.build_monthly_flat_load(monthly_kwh)
    params    = params_override or {}

    results = []
    for pv_only, label in [(True, '纯光伏'), (False, '光伏+储能')]:
        batt_max = 0 if pv_only else (factory_cfg.get('batt_max_kwh') or 1e9)
        ac = _lp.make_assets_config(factory_cfg['pv_max_kw'], batt_max)

        # 业主自投: 代理购电价 = P_avoided（含线损），优化自用收益
        data_lp = _lp.make_lp_data(
            pv_times, pv_cf, load_8760,
            p_buy_8760  = avoided_base_8760,
            p_sell_8760 = avoided_8760,
            p_spot_8760 = spot_8760,
        )

        def _run(ac=ac, data_lp=data_lp, label=label):
            res = _lp.run_lp(params, data_lp, ac, scenario=label,
                              transformer_kva=factory_cfg['transformer_kva'])
            return _lp.extract_self_invest_result(res, label)

        if cache_dir is not None:
            ck = cache_key('self_invest', factory_name, label,
                           pv_cf.tobytes(), load_8760.tobytes(),
                           avoided_8760.tobytes(), spot_8760.tobytes(),
                           params, factory_cfg)
            r = load_or_run(cache_dir / f'si_{factory_name[:4]}_{label[:2]}_{ck}.pkl', _run)
        else:
            r = _run()

        if r:
            print(f'    [{label}] 光伏={r["光伏(MWp)"]}MWp  储能={r["储能(MWh)"]}MWh  '
                  f'年CF={r["年收益(万元)"]}万  消纳={r["消纳率"]}  '
                  f'绿电占比={r["绿电占比"]}  上网={r["上网率"]}')
            results.append(r)

    return results


# ── 售电合同运行 ─────────────────────────────────────────────────────────

def run_seller_contracts(factory_name, monthly_kwh, factory_cfg,
                          pv_times, pv_cf,
                          effective_contracts, raw_contracts,
                          avoided_8760, spot_8760, avoided_base_8760,
                          params_override=None, cache_dir=None):
    """售电合同：4合同×纯光伏/光储，各带 MD5 缓存.

    Parameters
    ----------
    effective_contracts : dict {合同名: (8760,) 有效 P_sell（已施加用户拒绝上限）}
    raw_contracts       : dict {合同名: (8760,) 原始 P_sell（未裁剪，供统计）}
    ...其余参数同 run_self_invest_factory

    Returns
    -------
    list of result_dict（含 _res，可继续经评）
    """
    load_8760 = _data.build_monthly_flat_load(monthly_kwh)
    params    = params_override or {}

    all_rows = []
    for contract_name, p_sell_eff in effective_contracts.items():
        raw_mean = raw_contracts[contract_name].mean()
        print(f'\n  合同 {contract_name}  '
              f'(P_sell有效均={p_sell_eff.mean():.4f}，原始均={raw_mean:.4f})')

        for pv_only in (True, False):
            label = '纯光伏' if pv_only else '光储'
            batt_max = 0 if pv_only else (factory_cfg.get('batt_max_kwh') or 1e9)
            ac = _lp.make_assets_config(factory_cfg['pv_max_kw'], batt_max)

            # 售电合同: 代理购电价 = P_sell（已裁剪），优化售电方收入
            data_lp = _lp.make_lp_data(
                pv_times, pv_cf, load_8760,
                p_buy_8760  = avoided_base_8760,
                p_sell_8760 = p_sell_eff,
                p_spot_8760 = spot_8760,
            )

            def _run(ac=ac, data_lp=data_lp, p_sell_eff=p_sell_eff,
                     contract_name=contract_name, pv_only=pv_only):
                res = _lp.run_lp(params, data_lp, ac, scenario=contract_name,
                                  transformer_kva=factory_cfg['transformer_kva'])
                return _lp.extract_seller_result(
                    res, contract_name, p_sell_eff, spot_8760, avoided_8760,
                    factory_name, pv_only=pv_only)

            if cache_dir is not None:
                ck = cache_key('seller', factory_name, contract_name, label,
                               pv_cf.tobytes(), load_8760.tobytes(),
                               p_sell_eff.tobytes(), spot_8760.tobytes(),
                               params, factory_cfg)
                r = load_or_run(
                    cache_dir / f'sc_{factory_name[:4]}_{contract_name[:2]}_{label[:2]}_{ck}.pkl',
                    _run)
            else:
                r = _run()

            if r:
                print(f'    [{label}] 光伏={r["光伏(MWp)"]}MWp  储能={r["储能(MWh)"]}MWh  '
                      f'售电CF={r["售电方年CF(万)"]}万  '
                      f'绿电收入={r["绿电售电收入(万)"]}万  '
                      f'企业省钱={r["企业省钱(万)"]}万')
                all_rows.append(r)

    return all_rows
