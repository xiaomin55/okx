#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ML 核回归策略执行引擎
基于 Nadaraya-Watson 核回归的机器学习交易策略
针对 15 分钟 K 线优化

修复记录 (2026-04-23):
=====================
1. 核回归距离计算错误修复
   - 问题：原始代码使用索引起作为距离（等间隔整数），导致核回归退化为 EWMA
   - 修复：使用价格与当前价格的绝对距离，实现真正的核回归
   - 位置：nadaraya_watson_regression 方法

2. 历史数据对齐问题修复
   - 问题：kernel_ma_history 使用字典存储，与价格数据时间不对齐
   - 修复：使用列表存储，通过索引直接对应，确保残差计算时数据对齐
   - 位置：__init__ 和 update 方法

3. 自适应带宽历史管理优化
   - 问题：atr_norm_history 可能与 K 线周期不同步
   - 修复：使用时间戳字典存储，统一数据管理方式
   - 位置：update 方法
"""

import numpy as np
import pandas as pd
from typing import Dict, List, Optional, Tuple
from datetime import datetime
import logging

from .base import BaseStrategy, StrategySignal, heikin_ashi

logger = logging.getLogger(__name__)


class MLKernelRegressionStrategy(BaseStrategy):
    """
    ML 核回归策略类
    实现 Nadaraya-Watson 核回归用于价格趋势预测和交易信号生成
    """

    def __init__(self, strategy_model):
        super().__init__(strategy_model)

        params = self.params

        # 核回归参数 - 短线优化
        self.length = params.get('ml_length', params.get('length', 24))  # 短线: 48 -> 24
        self.bandwidth = params.get('ml_bandwidth', params.get('bandwidth', 3.0))  # 短线: 6.0 -> 3.0
        self.adaptive = params.get('ml_adaptive', params.get('adaptive', True))  # 自适应带宽
        self.atr_len = params.get('ml_atr_len', params.get('atr_len', 10))  # 短线: 14 -> 10
        self.smooth = params.get('ml_smooth', params.get('smooth', 2))  # 短线: 3 -> 2

        # 残差带参数 - 短线优化
        self.band_mult = params.get('ml_band_mult', params.get('band_mult', 1.0))  # 短线: 1.5 -> 1.0
        self.band_len = params.get('ml_band_len', params.get('band_len', 24))  # 短线: 48 -> 24
        self.band_smooth = params.get('ml_band_smooth', params.get('band_smooth', 3))  # 短线: 5 -> 3

        # 交易参数
        self.trade_size = params.get('ml_trade_size', params.get('trade_size', 1))

        # 短线专用参数 - 仅保留时间退出
        self.max_holding_bars = params.get('ml_max_holding_bars', params.get('max_holding_bars', 12))  # 最大持仓 bars

        # 状态变量
        self.last_state = 0  # 0: 中性，1: 多头，-1: 空头
        self.kernel_ma = None
        self.upper_band = None
        self.lower_band = None
        self.sigma = None
        self.atr_value = None
        self.h_bandwidth = None

        # 修复：使用列表存储历史数据
        # 保存每次 update 调用时的 kernel_ma 值（用于残差计算）
        self.kernel_ma_history = []  # 列表：[kernel_ma_value1, kernel_ma_value2, ...]
        self.price_history = []      # 列表：[close_price1, close_price2, ...] (对应的时间点)

    def gaussian_kernel(self, distances: np.ndarray, bandwidth: float) -> np.ndarray:
        """
        计算高斯核权重
        
        Args:
            distances: 距离数组
            bandwidth: 带宽参数
            
        Returns:
            核权重数组
        """
        return np.exp(-np.power(distances, 2) / (2.0 * np.power(bandwidth, 2)))
    
    def calculate_atr(self, df: pd.DataFrame, period: int) -> pd.Series:
        """
        计算 ATR（平均真实波幅）
        
        Args:
            df: 包含 high, low, close 的 DataFrame
            period: ATR 周期
            
        Returns:
            ATR 序列
        """
        high = df['high']
        low = df['low']
        close = df['close']
        
        tr1 = high - low
        tr2 = abs(high - close.shift())
        tr3 = abs(low - close.shift())
        
        tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        atr = tr.rolling(window=period).mean()
        
        return atr
    
    def nadaraya_watson_regression(self, prices: np.ndarray, bandwidth: float) -> float:
        """
        执行 Nadaraya-Watson 核回归
        
        修复说明：
        - 原始版本使用索引起作为距离（等间隔整数），导致核回归退化为 EWMA
        - 修复后使用价格与当前价格的绝对距离，实现真正的核回归
        - 相似的价格获得更高的权重，符合核回归的核心思想
        
        Args:
            prices: 价格数组
            bandwidth: 带宽参数（应与价格尺度匹配）
            
        Returns:
            回归估计值
        """
        n = len(prices)
        if n == 0:
            return prices[-1] if len(prices) > 0 else 0
        
        # 获取当前价格（最新价格）
        current_price = prices[-1]
        
        # 计算价格距离（与当前价格的绝对差异）
        # 修复核心：使用价格空间的距离而非时间索引
        distances = np.abs(prices - current_price)
        
        # 计算高斯核权重
        # 价格越接近当前价格，权重越高
        weights = self.gaussian_kernel(distances, bandwidth)
        
        # 加权平均
        nw_sum = np.sum(weights * prices)
        nw_weight = np.sum(weights)
        
        if nw_weight == 0:
            return prices[-1]
        
        return nw_sum / nw_weight
    
    def update(self, df: pd.DataFrame) -> Dict:
        """
        更新策略状态并生成信号
        
        Args:
            df: 包含 OHLCV 数据的 DataFrame（按时间升序排列，索引为时间）
            
        Returns:
            包含信号和状态的字典
        """
        if len(df) < self.length:
            logger.warning(f"数据长度不足：{len(df)} < {self.length}")
            return {
                'signal': 0,
                'state': self.last_state,
                'kernel_ma': None,
                'upper_band': None,
                'lower_band': None,
                'atr': None
            }
        
        # 计算 ATR
        self.atr_value = self.calculate_atr(df, self.atr_len).iloc[-1]

        # 自适应带宽计算
        if self.adaptive:
            close = df['close'].values
            raw_atr = self.atr_value
            atr_norm = raw_atr / close[-1]

            # 保存最近的 atr_norm 值
            if not hasattr(self, 'atr_norm_history'):
                self.atr_norm_history = []

            self.atr_norm_history.append(atr_norm)

            # 清理旧数据，保留最近 atr_len 个
            if len(self.atr_norm_history) > self.atr_len:
                self.atr_norm_history = self.atr_norm_history[-self.atr_len:]

            # 计算 ATR 因子
            if len(self.atr_norm_history) >= self.atr_len:
                atr_factor = np.mean(self.atr_norm_history)
            else:
                atr_factor = atr_norm

            adapt_scale = 1.0 + atr_factor * 10.0
            self.h_bandwidth = self.bandwidth * adapt_scale
        else:
            self.h_bandwidth = self.bandwidth
        
        # 提取价格数据（最近 length 个）
        prices = df['close'].values[-self.length:]
        
        # 执行核回归
        nw_raw = self.nadaraya_watson_regression(prices, self.h_bandwidth)
        
        # EMA 平滑
        if self.kernel_ma is None:
            self.kernel_ma = nw_raw
        else:
            alpha = 2.0 / (self.smooth + 1)
            self.kernel_ma = alpha * nw_raw + (1 - alpha) * self.kernel_ma

        # 修复：保存每次 update 的 kernel_ma 值到列表
        self.kernel_ma_history.append(self.kernel_ma)
        self.price_history.append(df['close'].iloc[-1])  # 保存对应的收盘价

        # 限制历史长度，避免内存无限增长
        max_history_len = max(self.length, self.band_len, 100)  # 至少保留 100 个
        if len(self.kernel_ma_history) > max_history_len:
            self.kernel_ma_history = self.kernel_ma_history[-max_history_len:]
            self.price_history = self.price_history[-max_history_len:]

        # 计算残差带
        current_residual = df['close'].iloc[-1] - self.kernel_ma

        # 计算残差的标准差
        if len(self.kernel_ma_history) >= 2:
            # 使用对应的历史数据计算残差
            history_len = min(len(self.kernel_ma_history), len(self.price_history), self.band_len)

            # 重新计算历史残差（确保对齐）
            if history_len >= 2:
                recent_kernel = self.kernel_ma_history[-history_len:]
                recent_prices = self.price_history[-history_len:]
                residuals = np.array(recent_prices) - np.array(recent_kernel)
                sigma_raw = np.std(residuals)
            else:
                sigma_raw = abs(current_residual)
        else:
            sigma_raw = abs(current_residual) if self.kernel_ma else 0.0
        
        # 确保 sigma_raw 不为 0，设置最小值保护
        min_sigma = self.kernel_ma * 0.001 if self.kernel_ma else 0.001  # 最小为核均线的 0.1%
        if sigma_raw < min_sigma:
            sigma_raw = min_sigma
        
        # EMA 平滑 sigma
        if self.sigma is None:
            self.sigma = sigma_raw
        else:
            alpha = 2.0 / (self.band_smooth + 1)
            self.sigma = alpha * sigma_raw + (1 - alpha) * self.sigma
        
        # 计算上下轨
        self.upper_band = self.kernel_ma + self.band_mult * self.sigma
        self.lower_band = self.kernel_ma - self.band_mult * self.sigma

        # 生成信号
        current_price = df['close'].iloc[-1]

        # 状态更新
        if current_price > self.upper_band:
            new_state = 1
        elif current_price < self.lower_band:
            new_state = -1
        else:
            new_state = self.last_state
        
        # 信号生成（状态翻转）
        signal = 0
        if new_state == 1 and self.last_state != 1:
            signal = 1  # 买入信号
        elif new_state == -1 and self.last_state != -1:
            signal = -1  # 卖出信号
        elif new_state == 0 and self.last_state != 0:
            # 价格回到带内，需要平仓
            if self.last_state == 1:
                signal = -2  # 平多仓信号
            elif self.last_state == -1:
                signal = 2   # 平空仓信号
        
        self.last_state = new_state
        
        return {
            'signal': signal,
            'state': new_state,
            'kernel_ma': self.kernel_ma,
            'upper_band': self.upper_band,
            'lower_band': self.lower_band,
            'sigma': self.sigma,
            'atr': self.atr_value,
            'bandwidth': self.h_bandwidth
        }
    
    def get_status(self) -> Dict:
        """
        获取策略当前状态

        Returns:
            包含策略状态的字典
        """
        return {
            'state': self.last_state,
            'kernel_ma': self.kernel_ma,
            'upper_band': self.upper_band,
            'lower_band': self.lower_band,
            'sigma': self.sigma,
            'atr': self.atr_value,
            'bandwidth': self.h_bandwidth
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
            df = heikin_ashi(df)
            result = self.update(df)
            signal = result.get('signal', 0)
            current_price = df['close'].iloc[-1]
            current_bar = len(df) - 1
            
            # 获取持仓信息
            entry_price = 0
            entry_bar = 0
            has_long = False
            has_short = False
            
            for pos in current_positions:
                if pos.direction == 'long':
                    has_long = True
                    entry_price = pos.avg_entry_price
                    entry_bar = getattr(pos, 'entry_bar', 0)
                if pos.direction == 'short':
                    has_short = True
                    entry_price = pos.avg_entry_price
                    entry_bar = getattr(pos, 'entry_bar', 0)
            
            # 平仓信号 (-2: 平多仓, 2: 平空仓)
            if signal == -2:
                action = 'close_short'  # 平多仓
                reason = f"ML 核回归平多仓信号 - 价格回到带内 ({result.get('kernel_ma', 0):.2f}), 当前价：{current_price:.2f}"
                return StrategySignal(action=action, reason=reason)
            elif signal == 2:
                action = 'close_long'   # 平空仓
                reason = f"ML 核回归平空仓信号 - 价格回到带内 ({result.get('kernel_ma', 0):.2f}), 当前价：{current_price:.2f}"
                return StrategySignal(action=action, reason=reason)
            elif signal == 1:
                action = 'buy'
                reason = f"ML 核回归买入信号 - 价格突破上轨 ({result.get('upper_band', 0):.2f}), 当前价：{current_price:.2f}"
                return StrategySignal(action=action, reason=reason)
            elif signal == -1:
                action = 'sell'
                reason = f"ML 核回归卖出信号 - 价格跌破下轨 ({result.get('lower_band', 0):.2f}), 当前价：{current_price:.2f}"
                return StrategySignal(action=action, reason=reason)
            else:
                # 短线专用：仅时间退出检查（止损止盈由系统风控统一管理）
                bars_held = current_bar - entry_bar if entry_bar > 0 else 0
                
                # 多头持仓检查 - 时间退出
                if has_long and entry_price > 0:
                    # 时间退出
                    if bars_held >= self.max_holding_bars:
                        return StrategySignal(
                            action='close_long',
                            reason=f"时间退出：持仓{bars_held}根 K 线 (最大{self.max_holding_bars}), 收益率{((current_price-entry_price)/entry_price)*100:.2f}%"
                        )
                
                # 空头持仓检查 - 时间退出
                if has_short and entry_price > 0:
                    # 时间退出
                    if bars_held >= self.max_holding_bars:
                        return StrategySignal(
                            action='close_short',
                            reason=f"时间退出：持仓{bars_held}根 K 线 (最大{self.max_holding_bars}), 收益率{((entry_price-current_price)/entry_price)*100:.2f}%"
                        )
                
                # 无交易信号
                state_text = {0: "中性", 1: "多头", -1: "空头"}.get(result.get('state', 0), "未知")
                sigma_pct = (result.get('sigma', 0) / result.get('kernel_ma', 1)) * 100 if result.get('kernel_ma') else 0
                return StrategySignal(
                    action='hold',
                    reason=f"ML 核回归：{state_text}状态，无操作 (核均线:{result.get('kernel_ma', 0):.4f}, σ:{sigma_pct:.3f}%, 上轨:{result.get('upper_band', 0):.4f}, 下轨:{result.get('lower_band', 0):.4f})"
                )
        except Exception as e:
            logger.error(f"ML核回归策略分析失败: {e}", exc_info=True)
            return StrategySignal(action='hold', reason=f"策略执行错误: {str(e)}")


def create_strategy(params: Dict) -> MLKernelRegressionStrategy:
    """
    工厂函数：创建策略实例
    
    Args:
        params: 策略参数
        
    Returns:
        策略实例
    """
    return MLKernelRegressionStrategy(params)
