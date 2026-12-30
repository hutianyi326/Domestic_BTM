"""Run from green_direct with python -m unittest test_seller_dispatch."""
import unittest

import numpy as np

from core.optimizer import GreenDirectOptimizer


class SellerDispatchTests(unittest.TestCase):
    def dispatch(self, price=(.2, .2, .2), batt=10, case=5, **settings):
        # 10 kWh surplus followed by two 10 kWh deficits, with a large price spread.
        data = dict(T=3, D_u=np.array([0., 10., 10.]),
                    p=np.array([.15, .15, 1.05]), has_spot=False,
                    green_direct_price=np.array(price), alpha_wind=np.array([1., 0., 0.]),
                    alpha_pv=np.zeros(3))
        params = dict(EXPORT_LIMIT_RATIO=0, TARGET_GREEN_RATIO=0, absorption_ratio=0,
                      renewable_first=True, forbid_simul=True, grid_serve_load_only=True,
                      storage_eff=1, discharge_limit=1, seller_mip_gap=0,
                      PRICE_TD_VOL=.05, seller_strip_td=True,
                      cap_fee_to_project=False, proj_per_kwh_fee_basis='none')
        params.update(settings)
        assets = {k: dict(min=v, max=v) for k, v in
                  [('pv', 0), ('wind', 10), ('batt', batt)]}
        result = GreenDirectOptimizer(params, data).run(case_id=case, assets_config=assets)
        self.assertEqual(result['状态'], 'Optimal', result.get('error'))
        if '两阶段优化' in result:
            audit = result['两阶段优化']
            self.assertAlmostEqual(audit['一阶段项目目标值(元)'], audit['二阶段项目目标值(元)'])
            self.assertGreaterEqual(audit['工厂增量节费(元)'], -1e-6)
        return result, result['logs']['hourly']

    def test_price_shift(self):
        res, h = self.dispatch()
        self.assertIn('两阶段优化', res)
        np.testing.assert_allclose(h['储能放电(kW)'], [0, 0, 10], atol=1e-7)
        self.assertAlmostEqual(res['obj_val'], 2)
        self.assertAlmostEqual(res['revenue_breakdown']['绿电直供收入'], 2)
        self.assertAlmostEqual(res['两阶段优化']['二阶段工厂可变电费(元)'], 3)
        self.assertAlmostEqual(h['净收益(元)'].sum(), 2)

    def test_contract_price_has_priority(self):
        res, h = self.dispatch(price=(.2, .4, .2))
        np.testing.assert_allclose(h['储能放电(kW)'], [0, 10, 0], atol=1e-7)
        self.assertAlmostEqual(res['obj_val'], 4)

    def test_no_battery(self):
        res, h = self.dispatch(batt=0)
        self.assertAlmostEqual(res['两阶段优化']['工厂增量节费(元)'], 0)

    def test_demand_charge(self):
        _, h = self.dispatch(count_demand_saving=True, PRICE_DEMAND=30)
        np.testing.assert_allclose(h['电网买电(kW)'], [0, 5, 5], atol=1e-7)

    def test_switch_and_other_business(self):
        for res, _ in [self.dispatch(seller_two_stage=False), self.dispatch(case=7)]:
            self.assertNotIn('两阶段优化', res)


    def test_project_fee_and_negative_grid_price(self):
        result, h = self.dispatch(proj_per_kwh_fee_basis='storage_charge',
                                  SYSTEM_OP_RATE=.01, GOV_FUND_FEE=.02, PRICE_TD_VOL=.25)
        self.assertAlmostEqual(result['obj_val'], 1.7)
        self.assertAlmostEqual(h['净收益(元)'].sum(), 1.7)
        self.assertAlmostEqual(h['工厂结算下网价(元/kWh)'].iloc[1], -.1)
        self.assertAlmostEqual(h['储能放电(kW)'].iloc[2], 10)

    def test_usable_energy_separate_from_nameplate(self):
        res, h = self.dispatch(seller_usable_fraction=.8)
        self.assertAlmostEqual(res['储能容量(kWh)'], 10)
        self.assertAlmostEqual(h['储能放电(kW)'].sum(), 8)
        self.assertAlmostEqual(h['电池SOC(kWh)'].max(), 8)

    def test_nonzero_mip_gap_stable(self):
        res, h = self.dispatch(seller_mip_gap=0.05)
        self.assertIn('两阶段优化', res)
        np.testing.assert_allclose(h['储能放电(kW)'], [0, 0, 10], atol=1e-7)

    def test_custom_timestamps_cross_month_demand(self):
        # Two deficit hours split across Jan 31 23:00 and Feb 1 00:00 should incur separate monthly peaks.
        import pandas as pd
        ts = pd.DatetimeIndex(['2024-01-31 22:00', '2024-01-31 23:00', '2024-02-01 00:00'])
        data = dict(T=3, D_u=np.array([0., 10., 10.]),
                    p=np.array([.15, .15, 1.05]), has_spot=False,
                    green_direct_price=np.array([.2, .2, .2]),
                    alpha_wind=np.array([1., 0., 0.]), alpha_pv=np.zeros(3),
                    timestamps=ts)
        params = dict(EXPORT_LIMIT_RATIO=0, TARGET_GREEN_RATIO=0, absorption_ratio=0,
                      renewable_first=True, forbid_simul=True, grid_serve_load_only=True,
                      storage_eff=1, discharge_limit=1, seller_mip_gap=0,
                      PRICE_TD_VOL=.05, seller_strip_td=True,
                      cap_fee_to_project=False, proj_per_kwh_fee_basis='none',
                      count_demand_saving=True, PRICE_DEMAND=30)
        assets = {k: dict(min=v, max=v) for k, v in [('pv', 0), ('wind', 10), ('batt', 10)]}
        res = GreenDirectOptimizer(params, data).run(case_id=5, assets_config=assets)
        self.assertEqual(res['状态'], 'Optimal', res.get('error'))
        # Both months share 30/kW demand charge equally, so energy price spread breaks tie in favor of Feb high-price hour.
        np.testing.assert_allclose(res['logs']['hourly']['储能放电(kW)'], [0, 0, 10], atol=1e-7)

    def test_grid_charge_rejected_in_two_stage(self):
        data = dict(T=3, D_u=np.array([0., 10., 10.]),
                    p=np.array([.15, .15, 1.05]), has_spot=False,
                    green_direct_price=np.array([.2, .2, .2]),
                    alpha_wind=np.array([1., 0., 0.]), alpha_pv=np.zeros(3))
        params = dict(EXPORT_LIMIT_RATIO=0, TARGET_GREEN_RATIO=0, absorption_ratio=0,
                      grid_serve_load_only=False, storage_eff=1, discharge_limit=1,
                      seller_two_stage=True, cap_fee_to_project=False)
        assets = {k: dict(min=v, max=v) for k, v in [('pv', 0), ('wind', 10), ('batt', 10)]}
        res = GreenDirectOptimizer(params, data).run(case_id=5, assets_config=assets)
        self.assertEqual(res['状态'], 'Failed')
        self.assertIn('允许储能购网充电=0', res.get('error', ''))
