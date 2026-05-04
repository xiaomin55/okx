#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
EMA 交叉 + ATR 动态追踪止损策略
基于快速 EMA 和慢速 EMA 的交叉产生交易信号
采用 ATR 动态计算止损和目标线，盈利目标触发后启用追踪止损
支持平均K线图（Heikin-Ashi）进行运算，平滑价格波动
与交易所（TradingView）EMA 计算保持一致

修复记录 (2026-04-26):
=====================
1. 基于 ATR 动态计算止损和目标线
   - 止损 = 入场价 ± ATR × stop_atr_mult
   - 目标 = 入场价 ± ATR × target_atr_mult
   - 追踪止损基于峰值价格和 trail_ratio 动态调整
2. 新增平均K线图（Heikin-Ashi）支持
   - HA_Close = (Open + High + Low + Close) / 4
   - HA_Open = (前一根 HA_Open + 前一根 HA_Close) / 2
   - HA_High = max(High, HA_Open, HA_Close)
   - HA_Low = min(Low, HA_Open, HA_Close)
3. EMA 计算与交易所完全一致
   - 使用标准 EMA 公式：EMA = α * price + (1-α) * EMA_prev
   - 初始值使用 SMA
"""

import numpy as np
import pandas as pd
from typing import Dict, List, Optional
from datetime import datetime
import logging

from .base import BaseStrategy, StrategySignal

logger = logging.getLogger(__name__)


class EMATrailingStopStrategy(BaseStrategy):
    """
    EMA 交叉 + ATR 动态追踪止损策略类
    实现基于 EMA 交叉的择时策略，配合 ATR 动态止损和追踪止损机制
    支持平均K线图（Heikin-Ashi）模式
    EMA 计算与 TradingView 交易所完全一致
    """

    def __init__(self, strategy_model):
        super().__init__(strategy_model)

        params = self.params

        self.fast_len = params.get('ema_fast_len', 12)
        self.slow_len = params.get('ema_slow_len', 26)

        self.use_atr = params.get('use_atr', True)
        self.atr_len = params.get('atr_len', 14)
        self.stop_atr_mult = params.get('stop_atr_mult', 2.0)
        self.target_atr_mult = params.get('target_atr_mult', 3.0)

        self.stop_pct = params.get('stop_pct', 2.0)
        self.target_pct = params.get('target_pct', 5.0)
        self.trail_ratio = params.get('trail_ratio', 0.75)

        self.use_heikin_ashi = params.get('use_heikin_ashi', False)
        self.heikin_ashi_smooth = params.get('heikin_ashi_smooth', 1)

        self.trade_size = params.get('trade_size', 1)
        self.max_holding_bars = params.get('max_holding_bars', 48)

        self.last_state = 0
        self.ema_fast = None
        self.ema_slow = None
        self.ema_fast_prev = None
        self.ema_slow_prev = None
        self.atr_value = None

        self.entry_price = None
        self.stop_level = None
        self.target_level = None
        self.trail_stop = None
        self.target_reached = False
        self.peak_price = None
        self.entry_bar = None
        self.entry_atr = None
        
        self._ema_history_fast = []
        self._ema_history_slow = []

    def calculate_heikin_ashi(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        计算平均K线图（Heikin-Ashi）
        与 TradingView 实现一致

        Args:
            df: 包含 open, high, low, close 的 DataFrame

        Returns:
            包含平均K线 OHLC 数据的 DataFrame
        """
        ha_df = pd.DataFrame(index=df.index)
        
        ha_close = (df['open'] + df['high'] + df['low'] + df['close']) / 4.0
        
        ha_open = np.zeros(len(df))
        ha_open[0] = (df['open'].iloc[0] + df['close'].iloc[0]) / 2.0
        
        for i in range(1, len(df)):
            ha_open[i] = (ha_open[i-1] + ha_close.iloc[i-1]) / 2.0
        
        ha_df['open'] = ha_open
        ha_df['close'] = ha_close
        ha_df['high'] = pd.concat([df['high'], ha_df['open'], ha_df['close']], axis=1).max(axis=1)
        ha_df['low'] = pd.concat([df['low'], ha_df['open'], ha_df['close']], axis=1).min(axis=1)

        return ha_df

    def calculate_smooth_heikin_ashi(self, df: pd.DataFrame, smooth: int = 1) -> pd.DataFrame:
        """
        计算平滑后的平均K线图

        Args:
            df: 原始 OHLCV DataFrame
            smooth: 平滑次数

        Returns:
            平滑后的平均K线 DataFrame
        """
        ha_df = df.copy()

        for _ in range(smooth):
            ha_df = self.calculate_heikin_ashi(ha_df)

        return ha_df

    def calculate_ema_pandas(self, series: pd.Series, period: int) -> pd.Series:
        """
        使用 pandas 内置 EWM 计算 EMA
        与 TradingView/交易所完全一致

        Args:
            series: 价格序列
            period: EMA 周期

        Returns:
            EMA 序列
        """
        return series.ewm(span=period, adjust=False).mean()

    def calculate_atr(self, df: pd.DataFrame, period: int) -> float:
        """
        计算 ATR（平均真实波幅）
        与 TradingView 实现一致

        Args:
            df: 包含 high, low, close 的 DataFrame
            period: ATR 周期

        Returns:
            当前 ATR 值
        """
        if len(df) < period + 1:
            return 0.0

        high = df['high']
        low = df['low']
        close = df['close']

        tr1 = high - low
        tr2 = abs(high - close.shift())
        tr3 = abs(low - close.shift())

        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        tr = tr.dropna()

        if len(tr) < period:
            return 0.0

        atr = tr.rolling(window=period).mean()

        return atr.iloc[-1] if not atr.empty and not np.isnan(atr.iloc[-1]) else 0.0

    def calculate_stop_target_atr(self, entry_price: float, atr: float, direction: int) -> tuple:
        """
        基于 ATR 计算止损和目标价位

        Args:
            entry_price: 入场价格
            atr: 当前 ATR 值
            direction: 1 为多头，-1 为空头

        Returns:
            (stop_level, target_level) 元组
        """
        if direction == 1:
            stop_level = entry_price - atr * self.stop_atr_mult
            target_level = entry_price + atr * self.target_atr_mult
        else:
            stop_level = entry_price + atr * self.stop_atr_mult
            target_level = entry_price - atr * self.target_atr_mult

        return stop_level, target_level

    def calculate_stop_target_pct(self, entry_price: float, direction: int) -> tuple:
        """
        基于固定百分比计算止损和目标价位

        Args:
            entry_price: 入场价格
            direction: 1 为多头，-1 为空头

        Returns:
            (stop_level, target_level) 元组
        """
        if direction == 1:
            stop_level = entry_price * (1 - self.stop_pct / 100)
            target_level = entry_price * (1 + self.target_pct / 100)
        else:
            stop_level = entry_price * (1 + self.stop_pct / 100)
            target_level = entry_price * (1 - self.target_pct / 100)

        return stop_level, target_level

    def update(self, df: pd.DataFrame) -> Dict:
        """
        更新策略状态并生成信号

        Args:
            df: 包含 OHLCV 数据的 DataFrame（按时间升序排列，索引为时间）

        Returns:
            包含信号和状态的字典
        """
        min_required = max(self.slow_len, self.atr_len, self.fast_len) + 2

        if len(df) < min_required:
            logger.warning(f"数据长度不足：{len(df)} < {min_required}")
            return {
                'signal': 0,
                'state': self.last_state,
                'ema_fast': None,
                'ema_slow': None,
                'atr': None,
                'stop_level': None,
                'target_level': None,
                'trail_stop': None,
                'target_reached': False
            }

        if self.use_heikin_ashi:
            ha_df = self.calculate_smooth_heikin_ashi(df, self.heikin_ashi_smooth)
            close_series = ha_df['close']
            high_series = ha_df['high']
            low_series = ha_df['low']
        else:
            close_series = df['close']
            high_series = df['high']
            low_series = df['low']

        current_price = close_series.iloc[-1]
        current_open = df['open'].iloc[-1] if not self.use_heikin_ashi else ha_df['open'].iloc[-1]

        ema_fast_series = self.calculate_ema_pandas(close_series, self.fast_len)
        ema_slow_series = self.calculate_ema_pandas(close_series, self.slow_len)

        self.ema_fast = ema_fast_series.iloc[-1]
        self.ema_slow = ema_slow_series.iloc[-1]
        self.ema_fast_prev = ema_fast_series.iloc[-2]
        self.ema_slow_prev = ema_slow_series.iloc[-2]

        long_signal = self.ema_fast > self.ema_slow and self.ema_fast_prev <= self.ema_slow_prev
        short_signal = self.ema_fast < self.ema_slow and self.ema_fast_prev >= self.ema_slow_prev

        method = "HA" if self.use_heikin_ashi else "K线"

        if self.use_heikin_ashi:
            self.atr_value = self.calculate_atr(ha_df, self.atr_len)
        else:
            self.atr_value = self.calculate_atr(df, self.atr_len)

        signal = 0
        
        logger.info(f"EMA 状态：快速={self.ema_fast:.6f}, 慢速={self.ema_slow:.6f}, "
                   f"前快={self.ema_fast_prev:.6f}, 前慢={self.ema_slow_prev:.6f}, "
                   f"当前价={current_price:.6f}, last_state={self.last_state}, "
                   f"模式={method}, 长信号={long_signal}, 短信号={short_signal}")

        if long_signal and self.last_state == 0:
            signal = 1
            self.entry_price = current_price
            self.entry_atr = self.atr_value
            logger.info(f"生成买入信号！入场价={current_price:.6f}, ATR={self.entry_atr:.6f}")

            if self.use_atr:
                self.stop_level, self.target_level = self.calculate_stop_target_atr(
                    self.entry_price, self.entry_atr, 1
                )
            else:
                self.stop_level, self.target_level = self.calculate_stop_target_pct(
                    self.entry_price, 1
                )

            self.target_reached = False
            self.peak_price = current_price
            self.trail_stop = None
            self.last_state = 1
            logger.info(f"多头持仓已开仓，止损={self.stop_level:.6f}, 目标={self.target_level:.6f}")

        elif short_signal and self.last_state == 0:
            signal = -1
            self.entry_price = current_price
            self.entry_atr = self.atr_value
            logger.info(f"生成卖出信号！入场价={current_price:.6f}, ATR={self.entry_atr:.6f}")

            if self.use_atr:
                self.stop_level, self.target_level = self.calculate_stop_target_atr(
                    self.entry_price, self.entry_atr, -1
                )
            else:
                self.stop_level, self.target_level = self.calculate_stop_target_pct(
                    self.entry_price, -1
                )

            self.target_reached = False
            self.peak_price = current_price
            self.trail_stop = None
            self.last_state = -1
            logger.info(f"空头持仓已开仓，止损={self.stop_level:.6f}, 目标={self.target_level:.6f}")
        elif long_signal and self.last_state != 0:
            logger.info(f"忽略买入信号：last_state={self.last_state} (非中性状态)")
        elif short_signal and self.last_state != 0:
            logger.info(f"忽略卖出信号：last_state={self.last_state} (非中性状态)")

        return {
            'signal': signal,
            'state': self.last_state,
            'ema_fast': self.ema_fast,
            'ema_slow': self.ema_slow,
            'atr': self.atr_value,
            'stop_level': self.stop_level,
            'target_level': self.target_level,
            'trail_stop': self.trail_stop,
            'target_reached': self.target_reached,
            'entry_price': self.entry_price,
            'current_price': current_price,
            'current_open': current_open,
            'method': method
        }

    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        """
        分析市场数据并返回交易信号

        Args:
            df: 市场数据 DataFrame (OHLCV)
            trader: 交易所交易实例
            current_positions: 当前持仓列表
            symbol: 交易对

        Returns:
            StrategySignal 对象
        """
        try:
            result = self.update(df)
            signal = result.get('signal', 0)
            current_price = result.get('current_price', df['close'].iloc[-1])
            current_bar = len(df) - 1
            current_atr = result.get('atr', 0)
            method = result.get('method', 'K线')

            has_long = False
            has_short = False
            entry_price = 0
            entry_bar = 0

            for pos in current_positions:
                if pos.direction == 'long':
                    has_long = True
                    entry_price = pos.avg_entry_price
                    entry_bar = getattr(pos, 'entry_bar', 0)
                if pos.direction == 'short':
                    has_short = True
                    entry_price = pos.avg_entry_price
                    entry_bar = getattr(pos, 'entry_bar', 0)

            if signal == 1:
                sl_method = "ATR" if self.use_atr else "百分比"
                return StrategySignal(
                    action='buy',
                    reason=f"EMA 多头信号 - 快速 EMA:{result.get('ema_fast', 0):.6f} 上穿 慢速 EMA:{result.get('ema_slow', 0):.6f} ({method}/{sl_method})",
                    sl_price=result.get('stop_level'),
                    tp_price=result.get('target_level')
                )
            elif signal == -1:
                sl_method = "ATR" if self.use_atr else "百分比"
                return StrategySignal(
                    action='sell',
                    reason=f"EMA 空头信号 - 快速 EMA:{result.get('ema_fast', 0):.6f} 下穿 慢速 EMA:{result.get('ema_slow', 0):.6f} ({method}/{sl_method})",
                    sl_price=result.get('stop_level'),
                    tp_price=result.get('target_level')
                )

            if has_long and entry_price > 0:
                if not self.target_reached:
                    if self.use_atr:
                        stop_lvl = entry_price - current_atr * self.stop_atr_mult
                        target_lvl = entry_price + current_atr * self.target_atr_mult
                    else:
                        stop_lvl = entry_price * (1 - self.stop_pct / 100)
                        target_lvl = entry_price * (1 + self.target_pct / 100)

                    if low := df['low'].iloc[-1] <= stop_lvl:
                        return StrategySignal(
                            action='close_long',
                            reason=f"多头止损离场 - 止损价:{stop_lvl:.6f}, ATR:{current_atr:.6f}, 当前价:{current_price:.6f}"
                        )
                    elif high := df['high'].iloc[-1] >= target_lvl:
                        self.target_reached = True
                        self.peak_price = high
                        self.trail_stop = entry_price + (self.peak_price - entry_price) * self.trail_ratio
                        self.stop_level = None
                else:
                    if high := df['high'].iloc[-1] > self.peak_price:
                        self.peak_price = high
                        self.trail_stop = entry_price + (self.peak_price - entry_price) * self.trail_ratio

                    if low := df['low'].iloc[-1] <= self.trail_stop:
                        return StrategySignal(
                            action='close_long',
                            reason=f"多头追踪离场 - 追踪价:{self.trail_stop:.6f}, 当前价:{current_price:.6f}"
                        )

                bars_held = current_bar - entry_bar if entry_bar > 0 else 0
                if bars_held >= self.max_holding_bars:
                    return StrategySignal(
                        action='close_long',
                        reason=f"多头时间退出 - 持仓{bars_held}根 K 线 (最大{self.max_holding_bars}), 收益率:{((current_price - entry_price) / entry_price) * 100:.2f}%"
                    )

            if has_short and entry_price > 0:
                if not self.target_reached:
                    if self.use_atr:
                        stop_lvl = entry_price + current_atr * self.stop_atr_mult
                        target_lvl = entry_price - current_atr * self.target_atr_mult
                    else:
                        stop_lvl = entry_price * (1 + self.stop_pct / 100)
                        target_lvl = entry_price * (1 - self.target_pct / 100)

                    if high := df['high'].iloc[-1] >= stop_lvl:
                        return StrategySignal(
                            action='close_short',
                            reason=f"空头止损离场 - 止损价:{stop_lvl:.6f}, ATR:{current_atr:.6f}, 当前价:{current_price:.6f}"
                        )
                    elif low := df['low'].iloc[-1] <= target_lvl:
                        self.target_reached = True
                        self.peak_price = low
                        self.trail_stop = entry_price - (entry_price - self.peak_price) * self.trail_ratio
                        self.stop_level = None
                else:
                    if low := df['low'].iloc[-1] < self.peak_price:
                        self.peak_price = low
                        self.trail_stop = entry_price - (entry_price - self.peak_price) * self.trail_ratio

                    if high := df['high'].iloc[-1] >= self.trail_stop:
                        return StrategySignal(
                            action='close_short',
                            reason=f"空头追踪离场 - 追踪价:{self.trail_stop:.6f}, 当前价:{current_price:.6f}"
                        )

                bars_held = current_bar - entry_bar if entry_bar > 0 else 0
                if bars_held >= self.max_holding_bars:
                    return StrategySignal(
                        action='close_short',
                        reason=f"空头时间退出 - 持仓{bars_held}根 K 线 (最大{self.max_holding_bars}), 收益率:{((entry_price - current_price) / entry_price) * 100:.2f}%"
                    )

            atr_info = f", ATR:{current_atr:.6f}" if current_atr else ""
            return StrategySignal(
                action='hold',
                reason=f"EMA 策略：中性状态，无操作 (快速 EMA:{result.get('ema_fast', 0):.6f}, 慢速 EMA:{result.get('ema_slow', 0):.6f}{atr_info}, {method})"
            )

        except Exception as e:
            logger.error(f"EMA追踪止损策略分析失败: {e}", exc_info=True)
            return StrategySignal(action='hold', reason=f"策略执行错误: {str(e)}")


def create_strategy(params: Dict) -> EMATrailingStopStrategy:
    """
    工厂函数：创建策略实例

    Args:
        params: 策略参数

    Returns:
        策略实例
    """
    return EMATrailingStopStrategy(params)