# -*- coding: utf-8 -*-
"""绿电直连 · JSON CLI 入口 (给 API worker 调)

用法:
    python run_from_json.py <config.json> <output_dir> [mode]

mode:
    sizing      (默认) 跑定容模式 → run_cases.run_from_config()
    quote_back  跑一口价反求       → quote_solver.find_optimal_p_sell()

config.json 结构 = GreenDirectCfg / QuoteBackReq 序列化后的 dict.

环境变量:
    LP_SOLVER   覆盖求解器 (cbc/highs, 默认 cbc)

输出:
    在 output_dir/ 下写 result.json + xlsx + html (sizing) 或 quote_back.json (quote_back)
    通过 stdout [PROGRESS] 行向 API parser 汇报进度.
"""
import os
import sys
import json
import datetime
from pathlib import Path

_PKG = Path(__file__).parent
sys.path.insert(0, str(_PKG))


def _emit(stage: str, **kw):
    print(f'[PROGRESS] {json.dumps({"stage": stage, **kw}, ensure_ascii=False)}',
          flush=True)


def _ts(): return datetime.datetime.now().strftime('%m%d_%H%M')


def _attach_4mode_finance(results: dict, cfg: dict):
    """给每个 LP 方案附加 finance_py 4 模式 NPV/IRR/PB 指标 (in-place 修改).

    使用 total_capex_wan_override 路径让 PV+Batt 混合 CAPEX 正确处理.
    """
    # 把项目根 src 加进 sys.path 以 import finance_py
    _SRC = Path(__file__).resolve().parent.parent
    if str(_SRC) not in sys.path:
        sys.path.insert(0, str(_SRC))
    try:
        from finance_py import FinanceInputs, calc_one
    except Exception as e:
        print(f'  [4模式经评] 跳过: finance_py 导入失败 ({e})')
        return

    overrides = {}
    for k in ('income_tax_rate', 'surcharge_rate', 'vat_main', 'vat_opex',
              'discount_rate', 'annual_operating_days',
              'loan_ratio', 'loan_years', 'loan_rate', 'construction_years',
              'opex_total_per_wh', 'opex_labor_per_wh', 'opex_growth',
              'opex_insurance_rate'):
        v = cfg.get(k)
        if v is not None:
            overrides[k] = v

    for label, items in (('A', results.get('mode_a', [])),
                          ('B', results.get('mode_b', []))):
        for r in items:
            if r.get('状态') != 'Optimal':
                continue
            pv_kw    = float(r.get('光伏容量(kW)', 0))
            batt_kwh = float(r.get('储能容量(kWh)', 0))
            invest_wan = float(r.get('总投资(万元)', 0))
            annual_cf_wan = float(r.get('年运营现金流(万元)', 0))

            # 等效 cap_kwh: 优先用 batt; 纯光伏 用 pv_kw × 1h 当占位 (单位匹配)
            eff_cap_kwh = batt_kwh if batt_kwh > 0 else max(pv_kw, 1)
            # synthetic K26 (仅在 override 路径里, 实际不影响 total_fixed)
            synth_k26 = invest_wan / (eff_cap_kwh * 0.1) if eff_cap_kwh > 0 else 0.7
            # 电池单独 CAPEX (万元)
            batt_capex_wan = (batt_kwh * cfg.get('storage_cost_per_kwh', 700) / 1e4
                              if batt_kwh > 0 else 0.0)

            cycles_per_yr = float(cfg.get('cycles_per_yr_override', 330))

            r['_finance_4mode'] = {}
            for m in ('10y', '15y-NO', '15y-YES', '20y-YES'):
                try:
                    inp = FinanceInputs(
                        F_yr0=annual_cf_wan * 1e4,
                        cycles_per_yr=cycles_per_yr,
                        cap_kwh=eff_cap_kwh,
                        p_kw=pv_kw if pv_kw > 0 else 1,
                        K26=synth_k26,
                        total_capex_wan_override=invest_wan,
                        battery_capex_wan_override=batt_capex_wan,
                        **overrides,
                    )
                    res = calc_one(inp, m)
                    r['_finance_4mode'][m] = {
                        'NPV_quan_after': res.indicators.get('NPV_quan_after'),
                        'IRR_quan_after': res.indicators.get('IRR_quan_after'),
                        'PB_quan_after':  res.indicators.get('PB_quan_after'),
                        'NPV_zibj_after': res.indicators.get('NPV_zibj_after'),
                        'IRR_zibj_after': res.indicators.get('IRR_zibj_after'),
                        'PB_zibj_after':  res.indicators.get('PB_zibj_after'),
                    }
                except Exception as e:
                    r['_finance_4mode'][m] = {'error': f'{type(e).__name__}: {e}'}
    print(f'  [4模式经评] 已附加 NPV/IRR/PB × 4 模式 × {len(results.get("mode_a",[])) + len(results.get("mode_b",[]))} 方案')


def main():
    if len(sys.argv) < 3:
        print('用法: python run_from_json.py <config.json> <output_dir> [sizing|quote_back]')
        sys.exit(2)

    cfg_path   = Path(sys.argv[1]).resolve()
    output_dir = Path(sys.argv[2]).resolve()
    mode       = sys.argv[3] if len(sys.argv) >= 4 else 'sizing'
    output_dir.mkdir(parents=True, exist_ok=True)

    with open(cfg_path, 'r', encoding='utf-8') as f:
        cfg = json.load(f)

    _emit('boot', mode=mode, project=cfg.get('project_name', ''))

    # ── 共用: 把 None 字段剔掉, 让 run_cases 走默认值 ──
    cfg_clean = {k: v for k, v in cfg.items() if v is not None}

    # API 层用 *_dataset / *_data_file 等"文件名", 这里要 resolve 成项目 data/ 下绝对路径
    # 沿用 worker 的方式: 文件名以 / 开头 = 已是绝对路径, 否则拼 ../../data/
    _DATA_DIR = (_PKG / '..' / '..' / 'data').resolve()
    for k in ('pv_data_file', 'wind_data_file', 'lt_price_file', 'spot_price_file', 'standard_input_file'):
        v = cfg_clean.get(k)
        if v and not Path(v).is_absolute():
            cfg_clean[k] = str(_DATA_DIR / v)

    # GreenDirectCfg 用了 *_data_file, 但 run_cases.run_from_config() 读的字段名是
    # pv_csv_path / clearing_xlsx_path / lt_xlsx_path / standard_input_csv_path. 映射一下.
    field_map = {
        'pv_data_file':   'pv_csv_path',
        'lt_price_file':  'lt_xlsx_path',
        'spot_price_file':'clearing_xlsx_path',
        'standard_input_file': 'standard_input_csv_path',
        # wind_data_file 在 run_cases.py 当前没读 (Phase 4a 一并处理); 这里先留着
    }
    for old, new in field_map.items():
        if old in cfg_clean and new not in cfg_clean:
            cfg_clean[new] = cfg_clean.pop(old)

    # ──────────────────────────────────────────────
    # 模式 1: 定容 sizing → run_cases.run_from_config
    # ──────────────────────────────────────────────
    if mode == 'sizing':
        from run_cases import run_from_config
        _emit('sizing_start', cfg_keys=list(cfg_clean.keys()))
        results = run_from_config(cfg_clean, output_dir=output_dir,
                                   cache_dir=output_dir / '.cache')

        # ── Phase 5 加挂: 用 finance_py 给每个方案算 4 模式 NPV/IRR/PB ──
        _attach_4mode_finance(results, cfg_clean)

        # 落 result.json
        project = cfg_clean.get('project_name', 'project').replace(' ', '_')
        result_name = f'green_direct_result_{_ts()}.json'

        # 简化版可序列化 result (LP 原始 res 含 LpVariable, 不能直接 json)
        def _clean_res(r):
            return {k: v for k, v in r.items() if not k.startswith('_res')
                    and not k.endswith('_res')}
        out = {
            'project': project,
            'mode_a':  [_clean_res({**r, '_res': None,
                                     'logs': None}) for r in results['mode_a']],
            'mode_b':  [_clean_res({**r, '_res': None,
                                     'logs': None}) for r in results['mode_b']],
        }
        # 进一步剔除不可序列化项
        def _scrub(d):
            if isinstance(d, dict):
                return {k: _scrub(v) for k, v in d.items()
                        if k != 'logs' and k != '_res'}
            if isinstance(d, list):  return [_scrub(x) for x in d]
            if isinstance(d, (int, float, str, bool)) or d is None: return d
            try: return float(d)
            except: return str(d)
        out = _scrub(out)

        (output_dir / result_name).write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding='utf-8')

        # 列产物文件 (xlsx/html + hourly_logs/ 下 csv)
        files = sorted([p.name for p in output_dir.iterdir()
                         if p.is_file() and p.suffix in {'.xlsx', '.html'}])
        _hourly_dir = output_dir / 'hourly_logs'
        if _hourly_dir.exists():
            files += sorted([f'hourly_logs/{p.name}'
                              for p in _hourly_dir.iterdir() if p.suffix == '.csv'])
        _emit('done', result_json=result_name, files=files)
        return

    # ──────────────────────────────────────────────
    # 模式 2: 一口价反求 quote_back
    # ──────────────────────────────────────────────
    elif mode == 'quote_back':
        from quote_solver import find_optimal_p_sell
        from run_cases import (
            _load_prices, _build_lp_params, _make_ac, HOURS_PER_MONTH,
        )
        from core import data as _data
        from core import pgrid as _pgrid
        from core.data import load_pv_from_config
        import pandas as pd
        import numpy as np

        _emit('quote_back_prep', cfg_keys=list(cfg_clean.keys()))

        standard_csv = cfg_clean.get('standard_input_csv_path')
        _using_standard_csv = False
        grid_limit_kw = None

        if standard_csv and Path(standard_csv).exists():
            print(f'  [quote_back] 检测到标准输入 CSV: {Path(standard_csv).name}')
            from core.data import load_standard_input_csv, monthly_kwh_from_8760
            std = load_standard_input_csv(standard_csv)
            _using_standard_csv = True

            # 应用从 CSV 解析到的配置更新 (造价、边界、储能C值等)
            config_updates = std.get('config_updates', {})
            if config_updates:
                print("  [quote_back] [参数更新] 从标准 CSV 加载并覆盖以下参数:")
                for k, v in config_updates.items():
                    print(f"    - {k}: {cfg_clean.get(k)} -> {v}")
                    cfg_clean[k] = v

            load_8760   = std['load_8760']
            pv_cf       = std['pv_cf']
            pv_times    = std['pv_times']
            grid_limit_kw = std.get('grid_limit_kw')
            if not isinstance(pv_times, pd.DatetimeIndex):
                pv_times = pd.DatetimeIndex(pv_times)

            if std['transformer_kva'] > 0:
                cfg_clean.setdefault('transformer_kva', std['transformer_kva'])

            # 价格
            grid_price_8760  = std['grid_price']
            spot_8760        = std['spot_price']
            avoided_base_8760 = grid_price_8760

            # 按月聚合 monthly_kwh
            monthly_kwh = monthly_kwh_from_8760(load_8760, HOURS_PER_MONTH)
            cfg_clean['monthly_kwh'] = monthly_kwh
        else:
            # 加载 PV / 时间索引 / 价格 / 负荷 (跟 run_from_config 同样的预处理)
            pv_cf, lat, lon, _, _ = load_pv_from_config(cfg_clean)
            year = cfg_clean.get('ninja_year', 2019)
            pv_times = pd.date_range(f'{year}-01-01', periods=8760, freq='h')
            months_0  = (pv_times.month.values - 1).astype(int)
            months_1  = pv_times.month.values.astype(int)
            days_arr  = pv_times.day.values.astype(int)
            hours_arr = pv_times.hour.values.astype(int)

            prices = _load_prices(cfg_clean, months_0, hours_arr, months_1, days_arr)
            avoided_base_8760 = prices['avoided_base_8760']
            spot_8760         = prices['spot_8760']

            from core.data import build_load_8760 as _build_load_8760
            load_8760 = _build_load_8760(cfg_clean, HOURS_PER_MONTH)

        lp_params       = _build_lp_params(cfg_clean)
        transformer_kva = cfg_clean.get('transformer_kva', 10_000)
        ac              = _make_ac(cfg_clean, None, None, pv_only=False)
        project_years   = cfg_clean.get('project_years', 15)
        cache_dir       = output_dir / '.cache'

        target_irr_pct = float(cfg_clean.get('target_irr_pct', 8.0))
        user_price_cap = cfg_clean.get('user_price_cap')   # None=单约束
        p_lo  = float(cfg_clean.get('p_sell_lo', 0.20))
        p_hi  = float(cfg_clean.get('p_sell_hi', 0.80))
        max_iter = int(cfg_clean.get('max_iter', 15))
        tol_irr  = float(cfg_clean.get('tol_irr_pct', 0.05))

        out = find_optimal_p_sell(
            pv_times, pv_cf, load_8760,
            avoided_base_8760, spot_8760,
            lp_params, ac, transformer_kva, project_years, cfg_clean,
            target_irr_pct=target_irr_pct,
            user_price_cap=user_price_cap,
            p_lo=p_lo, p_hi=p_hi, max_iter=max_iter, tol_irr_pct=tol_irr,
            cache_dir=cache_dir,
            grid_limit_kw=grid_limit_kw,
        )

        # 落 json + 反求迭代明细 xlsx
        result_name = f'quote_back_result_{_ts()}.json'
        (output_dir / result_name).write_text(
            json.dumps(out, ensure_ascii=False, indent=2, default=str),
            encoding='utf-8')

        # 迭代明细 xlsx
        iter_xlsx = None
        if out.get('iters'):
            df_iters = pd.DataFrame(out['iters'])
            iter_xlsx = f'quote_back_iters_{_ts()}.xlsx'
            df_iters.to_excel(output_dir / iter_xlsx, index=False)

        files = [iter_xlsx] if iter_xlsx else []
        _emit('done', result_json=result_name, files=files)
        return

    # ──────────────────────────────────────────────
    # 模式 3: 标准输入 · 正向定容 (给绿电直供价 → 最优容量)
    # ──────────────────────────────────────────────
    elif mode == 'standard_sizing':
        from run_standard import run as _run_std
        xlsx = cfg_clean.get('standard_input_csv_path') or cfg_clean.get('standard_input_file')
        if not xlsx:
            print('standard_sizing 需要 standard_input_file'); sys.exit(2)
        # 政策约束 env 覆盖 (可选)
        for k, ek in (('target_green_ratio', 'TARGET_GREEN_RATIO'),
                      ('absorption_ratio', 'ABSORPTION_RATIO'),
                      ('export_limit_ratio', 'EXPORT_LIMIT_RATIO')):
            if cfg_clean.get(k) is not None:
                os.environ[ek] = str(cfg_clean[k])
        _emit('standard_sizing_start', xlsx=os.path.basename(str(xlsx)))
        res = _run_std(str(xlsx), str(output_dir), callback=lambda m: _emit('log', msg=str(m)[:200]))
        result_name = 'standard_result.json'
        files = [p.name for p in output_dir.iterdir()
                 if p.is_file() and p.suffix in {'.json', '.csv'}]
        _emit('done', result_json=result_name, files=files,
              status=res.get('状态'))
        return

    # ──────────────────────────────────────────────
    # 模式 4: 标准输入 · 反向反求 (给容量配比 → 反求绿电直供价)
    # ──────────────────────────────────────────────
    elif mode == 'standard_price':
        from core.solve_price import solve_standard_price
        xlsx = cfg_clean.get('standard_input_csv_path') or cfg_clean.get('standard_input_file')
        if not xlsx:
            print('standard_price 需要 standard_input_file'); sys.exit(2)
        fixed_caps = cfg_clean.get('fixed_caps')   # {'wind':kW,'pv':kW,'batt':kWh} or None
        # targets: list of [type, val]; 默认 IRR8/IRR10/PB10
        _tg = cfg_clean.get('targets')
        targets = [tuple(t) for t in _tg] if _tg else None
        _emit('standard_price_start', xlsx=os.path.basename(str(xlsx)))
        out = solve_standard_price(str(xlsx), fixed_caps=fixed_caps, targets=targets,
                                    callback=lambda m: _emit('log', msg=str(m)[:200]))
        # 落 json (剔除内嵌 res 大对象)
        slim = {'fixed_caps': out['fixed_caps'], 'results': {}}
        for tag, r in out['results'].items():
            slim['results'][tag] = {k: v for k, v in r.items() if k != 'res'}
        result_name = 'standard_price_result.json'
        (output_dir / result_name).write_text(
            json.dumps(slim, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        _emit('done', result_json=result_name, files=[result_name])
        return

    # ──────────────────────────────────────────────
    # 模式 5: 标准输入 · 联合求解 (容量自由 + 卡 IRR/PB → 同时出配比+价)
    # ──────────────────────────────────────────────
    elif mode == 'standard_joint':
        from core.solve_price import solve_standard_joint
        xlsx = cfg_clean.get('standard_input_csv_path') or cfg_clean.get('standard_input_file')
        if not xlsx:
            print('standard_joint 需要 standard_input_file'); sys.exit(2)
        caps_bounds = cfg_clean.get('caps_bounds')   # {'wind':{'min','max'},...} or None
        _tg = cfg_clean.get('targets')
        targets = [tuple(t) for t in _tg] if _tg else None
        _emit('standard_joint_start', xlsx=os.path.basename(str(xlsx)))
        out = solve_standard_joint(str(xlsx), targets=targets, caps_bounds=caps_bounds,
                                    callback=lambda m: _emit('log', msg=str(m)[:200]))
        result_name = 'standard_joint_result.json'
        (output_dir / result_name).write_text(
            json.dumps(out, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
        _emit('done', result_json=result_name, files=[result_name])
        return

    # ──────────────────────────────────────────────
    # 模式 6: 标准输入 · 业主自投·自发自用降本 (case7, 取代 IRR 联合反求)
    # ──────────────────────────────────────────────
    elif mode == 'standard_self_invest':
        from run_self_invest import run as _run_self
        xlsx = cfg_clean.get('standard_input_csv_path') or cfg_clean.get('standard_input_file')
        if not xlsx:
            print('standard_self_invest 需要 standard_input_file'); sys.exit(2)
        for k, ek in (('target_green_ratio', 'TARGET_GREEN_RATIO'),
                      ('absorption_ratio', 'ABSORPTION_RATIO'),
                      ('export_limit_ratio', 'EXPORT_LIMIT_RATIO')):
            if cfg_clean.get(k) is not None:
                os.environ[ek] = str(cfg_clean[k])
        _emit('standard_self_invest_start', xlsx=os.path.basename(str(xlsx)))
        _tpb = cfg_clean.get('target_payback')   # 给定→二分储能卡回收期; 否则后税成本最优
        res = _run_self(str(xlsx), str(output_dir),
                        callback=lambda m: _emit('log', msg=str(m)[:200]),
                        target_payback=(float(_tpb) if _tpb else None),
                        finance_cfg=cfg_clean.get('finance'))
        result_name = 'standard_selfinvest_result.json'
        files = [p.name for p in output_dir.iterdir()
                 if p.is_file() and p.suffix in {'.json', '.csv'}]
        _emit('done', result_json=result_name, files=files, status=res.get('状态'))
        return

    # ──────────────────────────────────────────────
    # 模式 7: 绿电直供 最优容量 → 反求三档直供电价 (size→reverse 流水线)
    # ──────────────────────────────────────────────
    elif mode == 'standard_size_reverse':
        from run_size_reverse import run as _run_sr
        xlsx = cfg_clean.get('standard_input_csv_path') or cfg_clean.get('standard_input_file')
        if not xlsx:
            print('standard_size_reverse 需要 standard_input_file'); sys.exit(2)
        for k, ek in (('target_green_ratio', 'TARGET_GREEN_RATIO'),
                      ('absorption_ratio', 'ABSORPTION_RATIO'),
                      ('export_limit_ratio', 'EXPORT_LIMIT_RATIO')):
            if cfg_clean.get(k) is not None:
                os.environ[ek] = str(cfg_clean[k])
        _tg = cfg_clean.get('targets')
        targets = [tuple(t) for t in _tg] if _tg else None
        _fixed = cfg_clean.get('fixed_caps')
        _fin = cfg_clean.get('finance')                    # 经评模块边界条件 dict
        # 定容参数经环境变量透传 (run_size_reverse 从 params 读; 也可 os.environ 覆盖 load 后 params)
        for k, ek in (('marginal_threshold', 'GD_MARGINAL_THRESHOLD_HI'),
                      ('marginal_threshold_loose', 'GD_MARGINAL_THRESHOLD_LO'),
                      ('sim_years', 'GD_SIM_YEARS'),
                      ('gen_degradation', 'GD_GEN_DEGRADATION')):
            if cfg_clean.get(k) is not None:
                os.environ[ek] = str(cfg_clean[k])
        _emit('standard_size_reverse_start', xlsx=os.path.basename(str(xlsx)))
        res = _run_sr(str(xlsx), str(output_dir), targets=targets, fixed_caps=_fixed,
                      finance_cfg=_fin, callback=lambda m: _emit('log', msg=str(m)[:200]))
        result_name = 'size_reverse_result.json'
        files = [p.name for p in output_dir.iterdir()
                 if p.is_file() and p.suffix in {'.json', '.csv', '.xlsx', '.md', '.docx'}]
        _emit('done', result_json=result_name, files=files, status=res.get('状态'))
        return

    else:
        print(f'未知 mode: {mode}')
        sys.exit(2)


if __name__ == '__main__':
    main()
