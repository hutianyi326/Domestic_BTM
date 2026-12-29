# -*- coding: utf-8 -*-
"""价格预测器抽象 + CSV adapter.

MPC 通过 PriceForecaster 接口拿预测, 不耦合具体实现.
设计原则: 无状态查询. MPC 每次都传完整 context (date, t_now, observed).
"""
from __future__ import annotations
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Optional
import numpy as np
import pandas as pd


class PriceForecaster(ABC):
    """预测器抽象基类."""

    @abstractmethod
    def forecast_l0(self, date) -> np.ndarray:
        """D-1 时点对全日 96 slot 的预测. 返回长度 96 数组, 元/kWh."""
        ...

    @abstractmethod
    def forecast_l1(self, date, t_now: int,
                    observed_prices_today: Optional[np.ndarray] = None) -> np.ndarray:
        """日内 t_now 时点对全日 96 slot 的预测.
        前 t_now 个 slot 应该返回 observed_prices_today[:t_now] (若提供).
        """
        ...


class CSVL0L1Forecaster(PriceForecaster):
    """CSV 加载器, 格式:
        date,slot,price_pred,price_real,used_real_da,price_l1

    date:        YYYY-MM-DD
    slot:        0..95 (15min)
    price_pred:  L0 (D-1 日前) 预测
    price_real:  当时真实出清价 (回测用)
    used_real_da: 该 slot 已发生 (布尔), 决定 L1 是否用真值
    price_l1:    L1 (日内) 预测 (覆盖 price_pred 中 used_real_da 之后的部分)

    unit: 'yuan_per_kwh' (默认) | 'yuan_per_mwh'
    """

    def __init__(self, csv_path: str, unit: str = 'yuan_per_kwh'):
        self.csv_path = str(csv_path)
        df = pd.read_csv(self.csv_path)
        df['date'] = pd.to_datetime(df['date']).dt.normalize()
        df = df.sort_values(['date', 'slot']).reset_index(drop=True)
        # 缩放到 元/kWh
        scale = 1.0 if unit == 'yuan_per_kwh' else 0.001
        for col in ('price_pred', 'price_real', 'price_l1'):
            if col in df.columns:
                df[col] = df[col].astype(float) * scale
        if 'used_real_da' in df.columns:
            df['used_real_da'] = df['used_real_da'].astype(bool)
        self._df = df
        # 构建索引: {date -> sub_df (96 行)}
        self._by_date = {d: g.sort_values('slot').reset_index(drop=True)
                         for d, g in df.groupby('date')}

    def _day_df(self, date) -> pd.DataFrame:
        date = pd.Timestamp(date).normalize()
        if date not in self._by_date:
            raise KeyError(f'date {date.date()} 不在 CSV 中')
        return self._by_date[date]

    def forecast_l0(self, date) -> np.ndarray:
        d = self._day_df(date)
        return d['price_pred'].values.astype(float)

    def forecast_l1(self, date, t_now: int,
                    observed_prices_today: Optional[np.ndarray] = None) -> np.ndarray:
        d = self._day_df(date)
        # L1 优先 (若有), 否则退回 L0
        if 'price_l1' in d.columns:
            arr = d['price_l1'].values.astype(float).copy()
        else:
            arr = d['price_pred'].values.astype(float).copy()
        # 前 t_now 个 slot 用观察值覆盖
        if observed_prices_today is not None and t_now > 0:
            t_now_clip = min(int(t_now), len(observed_prices_today), len(arr))
            arr[:t_now_clip] = np.asarray(observed_prices_today, dtype=float)[:t_now_clip]
        return arr

    def real_prices(self, date) -> np.ndarray:
        """真实出清价 (回测用), 如果 CSV 没 price_real 则返回 price_pred."""
        d = self._day_df(date)
        col = 'price_real' if 'price_real' in d.columns else 'price_pred'
        return d[col].values.astype(float)

    @property
    def dates(self) -> list:
        return sorted(self._by_date.keys())


class MultiHorizonForecaster:
    """3 CSV 多视野预测器: real / da (D 看 D+1+D+2) / intraday (slot t 看后 N slot, 可跨天)

    输入 schema:
      real_prices.csv:        date, slot, price
      da_forecasts.csv:       forecast_date, target_date, slot, price
      intraday_forecasts.csv: date, slot_now, target_date, target_slot, price

    所有 price 默认单位 元/kWh; 若 unit='yuan_per_mwh' 则自动 ×0.001.
    """

    def __init__(self,
                 real_csv: str,
                 da_csv: str,
                 intraday_csv: Optional[str] = None,
                 unit: str = 'yuan_per_kwh',
                 slots_per_day: int = 96):
        scale = 1.0 if unit == 'yuan_per_kwh' else 0.001
        self.slots_per_day = int(slots_per_day)

        # ── real_prices ── (可选列: dis_price 单独放电价; curt_kw/pv_actual_kw 光储一体)
        # price:     充电价 (节点价), 默认双用
        # dis_price: 放电价, 可含 -1 标记禁放时段 (光储一体 Mode A 语义). 缺则 = price
        # curt_kw:   弃电量 (kW), 光储一体 chg_c 通道上限
        # pv_actual_kw: 风光实发 (kW), chg_n 通道上限
        r = pd.read_csv(real_csv)
        r['date'] = pd.to_datetime(r['date']).dt.normalize()
        r['price'] = r['price'].astype(float) * scale
        self._has_dis  = 'dis_price' in r.columns
        self._has_curt = 'curt_kw' in r.columns
        self._has_pv   = 'pv_actual_kw' in r.columns
        if self._has_dis:  r['dis_price'] = r['dis_price'].astype(float) * scale
        if self._has_curt: r['curt_kw'] = r['curt_kw'].astype(float)
        if self._has_pv:   r['pv_actual_kw'] = r['pv_actual_kw'].astype(float)
        self._real      = {}
        self._real_dis  = {}
        self._real_curt = {}
        self._real_pv   = {}
        for d, g in r.groupby('date'):
            gs = g.sort_values('slot')
            self._real[d] = gs['price'].values.astype(float)
            if self._has_dis:
                self._real_dis[d] = gs['dis_price'].values.astype(float)
            if self._has_curt:
                self._real_curt[d] = gs['curt_kw'].clip(lower=0).values.astype(float)
            if self._has_pv:
                self._real_pv[d] = gs['pv_actual_kw'].clip(lower=0).values.astype(float)

        # ── da_forecasts ──  键 = forecast_date, 值 = {target_date: np[96]}
        d_df = pd.read_csv(da_csv)
        d_df['forecast_date'] = pd.to_datetime(d_df['forecast_date']).dt.normalize()
        d_df['target_date']   = pd.to_datetime(d_df['target_date']).dt.normalize()
        d_df['price'] = d_df['price'].astype(float) * scale
        self._da = {}
        for fd, g in d_df.groupby('forecast_date'):
            tgt_map = {}
            for td, gg in g.groupby('target_date'):
                tgt_map[td] = gg.sort_values('slot').set_index('slot')['price'].values.astype(float)
            self._da[fd] = tgt_map

        # ── intraday_forecasts ── 键 = (date, slot_now), 值 = [(target_date, target_slot, price), ...]
        self._intraday = {}
        if intraday_csv is not None:
            i_df = pd.read_csv(intraday_csv)
            i_df['date'] = pd.to_datetime(i_df['date']).dt.normalize()
            i_df['target_date'] = pd.to_datetime(i_df['target_date']).dt.normalize()
            i_df['price'] = i_df['price'].astype(float) * scale
            for (d, sn), g in i_df.groupby(['date', 'slot_now']):
                # 按 (target_date, target_slot) 顺序排, 用 elapsed_slots 作 key 抓
                g = g.sort_values(['target_date', 'target_slot']).reset_index(drop=True)
                self._intraday[(d, int(sn))] = g[['target_date', 'target_slot', 'price']]

    # ── 查询接口 ──
    def real_prices(self, date) -> np.ndarray:
        d = pd.Timestamp(date).normalize()
        if d not in self._real:
            raise KeyError(f'real_prices: {d.date()} 不在数据中')
        return self._real[d]

    def real_dis_prices(self, date) -> np.ndarray:
        """该日逐 slot 放电价 (元/kWh). 没 dis_price 列时退回 price (= 不区分双价)."""
        d = pd.Timestamp(date).normalize()
        if self._has_dis and d in self._real_dis:
            return self._real_dis[d]
        return self.real_prices(date)

    @property
    def has_dis_price_data(self) -> bool: return self._has_dis

    def real_curt(self, date) -> Optional[np.ndarray]:
        """该日逐 slot 弃电量 (kW). 没数据返回 None."""
        if not self._has_curt: return None
        d = pd.Timestamp(date).normalize()
        return self._real_curt.get(d)

    def real_pv(self, date) -> Optional[np.ndarray]:
        """该日逐 slot 风光实发功率 (kW). 没数据返回 None."""
        if not self._has_pv: return None
        d = pd.Timestamp(date).normalize()
        return self._real_pv.get(d)

    @property
    def has_curt_data(self) -> bool: return self._has_curt
    @property
    def has_pv_data(self) -> bool: return self._has_pv

    def real_block_mask(self, date) -> Optional[np.ndarray]:
        """该日逐 slot 真实"禁放"掩码 (bool, True = 弃电禁放).
        口径与主项目 _solve_block_lp 对齐: 只认 dis_price<0 标记; 没有标记 = 不禁放。
        2026-09-15 前无价格数据时兜底按 curt>0.1 禁放, 已废止(禁放必须由数据显式标注)。
        无放电价数据 → None (无禁放信息, 不禁放)."""
        d = pd.Timestamp(date).normalize()
        if self._has_dis and d in self._real_dis:
            return self._real_dis[d] < 0
        return None

    def da_forecast(self, forecast_date) -> dict:
        """D 日傍晚的快照. 返回 {'d_plus_1': np[96], 'd_plus_2': np[96]} (按 target_date 排序顺序)"""
        fd = pd.Timestamp(forecast_date).normalize()
        if fd not in self._da:
            raise KeyError(f'da_forecast: {fd.date()} 不在数据中')
        tgt_map = self._da[fd]
        targets = sorted(tgt_map.keys())
        if len(targets) < 1:
            raise ValueError(f'da_forecast: {fd.date()} 没有任何 target_date')
        out = {'d_plus_1': tgt_map[targets[0]]}
        if len(targets) >= 2:
            out['d_plus_2'] = tgt_map[targets[1]]
        return out

    def intraday_forecast(self, date, slot_now: int,
                          horizon_slots: int = 8) -> pd.DataFrame:
        """D+1 当天 slot_now 时, 看后 N slot 的预出清.
        返回 DataFrame 列 [target_date, target_slot, price], 行数 = horizon_slots.
        target_date 可能跨天 (slot_now 接近 96 时).
        """
        d = pd.Timestamp(date).normalize()
        key = (d, int(slot_now))
        if key not in self._intraday:
            raise KeyError(f'intraday_forecast: ({d.date()}, {slot_now}) 不在数据中')
        df = self._intraday[key].iloc[:horizon_slots].copy().reset_index(drop=True)
        return df

    @property
    def dates(self) -> list:
        """所有有真实价的日期"""
        return sorted(self._real.keys())

    @property
    def da_forecast_dates(self) -> list:
        """所有可作日前快照的日期 (有 D+1 和 D+2 预测)"""
        return sorted(self._da.keys())


class ConstantForecaster(PriceForecaster):
    """常量预测器 (单元测试用)."""

    def __init__(self, value: float = 0.4):
        self.value = float(value)

    def forecast_l0(self, date) -> np.ndarray:
        return np.full(96, self.value)

    def forecast_l1(self, date, t_now, observed=None):
        return self.forecast_l0(date)
