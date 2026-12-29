# -*- coding: utf-8 -*-
"""绿电直连 8760 负荷与标准 CSV 改造 — 沙箱验证脚本

运行方法：
    python src/green_direct/sandbox/test_8760_load.py
"""

import sys
import os
from pathlib import Path

# 设置 Python 路径，确保能导入 src/green_direct 和它的子模块
sandbox_dir = Path(__file__).resolve().parent
gd_dir = sandbox_dir.parent
workspace_dir = gd_dir.parent

sys.path.insert(0, str(gd_dir))
sys.path.insert(0, str(workspace_dir))

# 导入必要模块
try:
    import run_cases
    from config_example import CONFIG
    print("成功导入 run_cases 和 CONFIG")
except ImportError as e:
    print(f"导入失败: {e}")
    sys.exit(1)

def test_csv_run():
    print("\n" + "="*50)
    print("测试用例 1: 使用标准输入 CSV (standard_input_example.csv)")
    print("="*50)

    config_csv = CONFIG.copy()
    config_csv['green_ratio'] = 0.10
    # 设置标准输入 CSV 路径为绝对路径
    csv_path = gd_dir / 'samples' / 'standard_input_example.csv'
    config_csv['standard_input_csv_path'] = str(csv_path)

    # 移除与标准输入 CSV 冲突或多余的旧配置字段，以保证测试纯净性
    conflict_keys = ['monthly_kwh', 'pv_cf_8760', 'pv_csv_path', 'spot_8760', 'lt_xlsx_path', 'clearing_xlsx_path']
    for k in conflict_keys:
        if k in config_csv:
            del config_csv[k]

    # 直接加载并校验参数解析
    from core.data import load_standard_input_csv
    std = load_standard_input_csv(str(csv_path))
    updates = std.get('config_updates', {})
    print("解析出的配置覆盖项:", updates)
    assert updates.get('pv_max_kw') == 100000.0, f"PV_bound 应该为 100000, 实际 {updates.get('pv_max_kw')}"
    assert updates.get('pv_min_kw') == 0.0, f"PV_bound_min 应该为 0, 实际 {updates.get('pv_min_kw')}"
    assert updates.get('storage_cost_per_kwh') == 700.0, f"BESS_cost 应该为 700, 实际 {updates.get('storage_cost_per_kwh')}"
    assert updates.get('batt_duration_h') == 2.0, f"BESS_C=0.5 应该对应 2h 储能时长, 实际 {updates.get('batt_duration_h')}"
    assert std.get('grid_limit_kw') is not None, "并网限制应该非空"
    assert std.get('grid_limit_kw')[0] == 63000.0, f"首行并网限制应该为 63000, 实际 {std.get('grid_limit_kw')[0]}"

    config_csv['project_name'] = 'sandbox_test_csv'
    config_csv['quick_mode'] = True

    try:
        results = run_cases.run_from_config(config_csv)
        print("标准输入 CSV 测试运行完成！")
        # 检查是否生成了优化结果
        if 'mode_a' in results and len(results['mode_a']) > 0:
            best_a = results['mode_a'][0]
            pv_val = best_a.get('光伏容量(kW)', 0)
            batt_val = best_a.get('储能容量(kWh)', 0)
            print(f"模式A (业主自投) 最优方案: PV={pv_val:.1f} kW, BATT={batt_val:.1f} kWh")
            print(f"状态: {best_a.get('状态')}")
            assert best_a.get('状态') == 'Optimal', "LP求解状态应该为 Optimal"
        else:
            raise ValueError("没有生成 mode_a 结果")
        
        # 因为 quick_mode = True 默认生效，mode_b 应该为空
        if config_csv.get('quick_mode', True):
            print("quick_mode 开启，跳过 mode_b 校验。")
        else:
            if 'mode_b' in results and len(results['mode_b']) > 0:
                best_b = results['mode_b'][0]
                pv_val = best_b.get('光伏容量(kW)', 0)
                batt_val = best_b.get('储能容量(kWh)', 0)
                print(f"模式B (售电合同) 最优方案: PV={pv_val:.1f} kW, BATT={batt_val:.1f} kWh")
                print(f"状态: {best_b.get('状态')}")
                assert best_b.get('状态') == 'Optimal', "LP求解状态应该为 Optimal"
            else:
                raise ValueError("没有生成 mode_b 结果")

        print("测试用例 1 通过！\n")
    except Exception as e:
        print(f"测试用例 1 失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

def test_backward_compat():
    print("\n" + "="*50)
    print("测试用例 2: 验证向后兼容性 (使用月度 monthly_kwh 路径)")
    print("="*50)

    config_compat = CONFIG.copy()
    # 显式关闭标准输入 CSV
    config_compat['standard_input_csv_path'] = None
    config_compat['project_name'] = 'sandbox_test_compat'
    config_compat['quick_mode'] = True

    try:
        results = run_cases.run_from_config(config_compat)
        print("兼容性测试运行完成！")
        if 'mode_a' in results and len(results['mode_a']) > 0:
            best_a = results['mode_a'][0]
            pv_val = best_a.get('光伏容量(kW)', 0)
            batt_val = best_a.get('储能容量(kWh)', 0)
            print(f"模式A (业主自投) 最优方案: PV={pv_val:.1f} kW, BATT={batt_val:.1f} kWh")
            assert best_a.get('状态') == 'Optimal', "LP求解状态应该为 Optimal"
        
        # 因为 quick_mode = True 默认生效，mode_b 应该为空
        if config_compat.get('quick_mode', True):
            print("quick_mode 开启，跳过 mode_b 校验。")
        else:
            if 'mode_b' in results and len(results['mode_b']) > 0:
                best_b = results['mode_b'][0]
                pv_val = best_b.get('光伏容量(kW)', 0)
                batt_val = best_b.get('储能容量(kWh)', 0)
                print(f"模式B (售电合同) 最优方案: PV={pv_val:.1f} kW, BATT={batt_val:.1f} kWh")
                assert best_b.get('状态') == 'Optimal', "LP求解状态应该为 Optimal"

        print("测试用例 2 通过！\n")
    except Exception as e:
        print(f"测试用例 2 失败: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

if __name__ == '__main__':
    print("开始绿电直连定容沙箱验证...")
    test_csv_run()
    test_backward_compat()
    print("所有沙箱测试用例运行成功！")
