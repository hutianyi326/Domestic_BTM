# -*- coding: utf-8 -*-
"""純放電 min_block_slots 回歸測試（11-26，U27）：不帶 p_floor_mw 也要每段 ≥ 塊長。
用法：cd green_direct_svc && /opt/homebrew/bin/python3.12 -m review.test_strategy_minblock"""
import datetime as dt
from . import strategy as SG

TS = [dt.datetime(2026, 6, 30) + dt.timedelta(minutes=15 * i) for i in range(96)]


def _case(prices, cap, e, k, floor):
    d = SG._dis_day(prices, cap, e, [True] * 96, k, floor)
    bl = SG._blocks(TS, d)
    return d, bl


def test_isolated_spikes_no_floor():
    pr = [100.0] * 96
    for i, v in ((70, 900), (78, 900), (79, 850), (86, 900), (87, 500)):
        pr[i] = float(v)
    d, bl = _case(pr, 40.0, 40.0 * 0.25 * 5, 3, 0.0)
    assert bl, '應該要放電'
    assert all(b['slots'] >= 3 for b in bl), bl
    assert abs(sum(d) * SG.DT - 50.0) < 1e-6, sum(d) * SG.DT          # 能量用滿


def test_with_floor_unchanged():
    pr = [100.0] * 96
    for i in (70, 78, 86):
        pr[i] = 900.0
    d, bl = _case(pr, 40.0, 50.0, 3, 5.0)
    assert all(b['slots'] >= 3 for b in bl), bl
    assert all(v == 0 or v >= 5.0 - 1e-6 for v in d)


def test_block1_is_plain_lp():
    pr = [100.0] * 96
    pr[70] = 900.0
    d, bl = _case(pr, 40.0, 10.0, 1, 0.0)
    assert bl == [{'from': '17:30', 'to': '17:45', 'slots': 1, 'mw_avg': 40.0, 'mwh': 10.0}], bl


def test_block_fits_day_end():
    pr = [100.0] * 96
    pr[95] = 2000.0                                                   # 最後一格尖峰，塊必須整段在當天內
    d, bl = _case(pr, 40.0, 30.0, 3, 0.0)
    assert all(b['slots'] >= 3 for b in bl), bl
    assert bl[-1]['to'] == '00:00' and bl[-1]['from'] <= '23:15', bl


if __name__ == '__main__':
    n = 0
    for k, f in list(globals().items()):
        if k.startswith('test_'):
            f(); n += 1; print('PASS', k)
    print(f'ALL PASS ({n})')
