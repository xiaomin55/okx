"""
风险管理计算器
实现两阶段风险管理逻辑：
- 阶段一：固定止损阶段
- 阶段二：追踪止损阶段（触发目标价后激活）
"""

import logging
from datetime import datetime
from typing import Optional, Tuple, Dict
import pandas as pd
import numpy as np

logger = logging.getLogger(__name__)


class RiskCalculator:
    """风险管理计算器"""
    
    @staticmethod
    def calculate_stop_loss_target_prices(
        entry_price: float,
        direction: str,
        risk_params: Dict,
        atr_value: Optional[float] = None
    ) -> Tuple[float, float]:
        """
        计算止损价和目标价（阶段一使用）
        
        Args:
            entry_price: 入场价格
            direction: 方向 ('long' 或 'short')
            risk_params: 风险参数字典
            atr_value: ATR 值（已废弃，保留以兼容）
            
        Returns:
            (stop_loss_price, target_price) 元组
        """
        # 使用固定百分比计算
        stop_loss_pct = risk_params.get('stop_loss_pct', 2.0) / 100.0
        profit_target_pct = risk_params.get('profit_target_pct', 5.0) / 100.0
        
        if direction == 'long':
            # 做多：止损价 = 入场价 × (1 - stop_loss_pct)
            stop_loss_price = entry_price * (1 - stop_loss_pct)
            # 目标价 = 入场价 × (1 + profit_target_pct)
            target_price = entry_price * (1 + profit_target_pct)
        else:  # short
            # 做空：止损价 = 入场价 × (1 + stop_loss_pct)
            stop_loss_price = entry_price * (1 + stop_loss_pct)
            # 目标价 = 入场价 × (1 - profit_target_pct)
            target_price = entry_price * (1 - profit_target_pct)
        
        # 确保价格不为负
        stop_loss_price = max(0.0001, stop_loss_price)
        target_price = max(0.0001, target_price)
        
        return round(stop_loss_price, 4), round(target_price, 4)
    
    @staticmethod
    def check_stage_one_trigger(
        current_price: float,
        direction: str,
        stop_loss_price: float,
        target_price: float
    ) -> str:
        """
        检查阶段一触发条件
        
        Args:
            current_price: 当前价格
            direction: 方向
            stop_loss_price: 止损价格
            target_price: 目标价格
            
        Returns:
            'stop_loss' - 触发止损
            'target' - 触发目标（进入阶段二）
            'none' - 未触发
        """
        if direction == 'long':
            # 做多：价格跌破止损线
            if current_price <= stop_loss_price:
                return 'stop_loss'
            # 做多：价格突破目标线
            if current_price >= target_price:
                return 'target'
        else:  # short
            # 做空：价格突破止损线
            if current_price >= stop_loss_price:
                return 'stop_loss'
            # 做空：价格跌破目标线
            if current_price <= target_price:
                return 'target'
        
        return 'none'
    
    @staticmethod
    def calculate_trail_stop_price(
        highest_price: float,
        entry_price: float,
        direction: str,
        trail_from_high: float = 0.75
    ) -> float:
        """
        计算追踪止损价格（阶段二使用）
        
        逻辑：保留从最高点回撤的 trail_from_high 比例的利润
        trail_from_high = 0.75 表示：保留 75% 利润，允许 25% 回撤
        
        Args:
            highest_price: 持仓期间最高价格
            entry_price: 入场价格
            direction: 方向
            trail_from_high: 保留利润比例 (0.75 表示保留 75% 利润)
            
        Returns:
            追踪止损价格
        """
        if direction == 'long':
            # 做多：利润 = 最高价 - 入场价
            profit = highest_price - entry_price
            # 保留 75% 利润，止损价 = 入场价 + 利润 × 0.75
            trail_stop = entry_price + (profit * trail_from_high)
        else:  # short
            # 做空：利润 = 入场价 - 最高价
            profit = entry_price - highest_price
            # 保留 75% 利润，止损价 = 入场价 - 利润 × 0.75
            trail_stop = entry_price - (profit * trail_from_high)
        
        return round(trail_stop, 4)
    
    @staticmethod
    def check_trail_stop_trigger(
        current_price: float,
        direction: str,
        trail_stop_price: float
    ) -> bool:
        """
        检查是否触发追踪止损
        
        Args:
            current_price: 当前价格
            direction: 方向
            trail_stop_price: 追踪止损价格
            
        Returns:
            True - 触发追踪止损
            False - 未触发
        """
        if direction == 'long':
            return current_price <= trail_stop_price
        else:  # short
            return current_price >= trail_stop_price
    
    @staticmethod
    def update_highest_price(
        current_price: float,
        highest_price: Optional[float],
        direction: str
    ) -> float:
        """
        更新持仓期间最高价格
        
        Args:
            current_price: 当前价格
            highest_price: 之前的最高价格
            direction: 方向
            
        Returns:
            更新后的最高价格
        """
        if highest_price is None:
            return current_price
        
        if direction == 'long':
            # 做多：记录最高价
            return max(highest_price, current_price)
        else:  # short
            # 做空：记录最低价（因为做空希望价格下跌）
            return min(highest_price, current_price)
    
    @staticmethod
    def calculate_profit_percentage(
        entry_price: float,
        current_price: float,
        direction: str
    ) -> float:
        """
        计算盈利百分比
        
        Args:
            entry_price: 入场价格
            current_price: 当前价格
            direction: 方向
            
        Returns:
            盈利百分比
        """
        if entry_price == 0:
            return 0.0
        
        if direction == 'long':
            profit_pct = ((current_price - entry_price) / entry_price) * 100
        else:  # short
            profit_pct = ((entry_price - current_price) / entry_price) * 100
        
        return round(profit_pct, 2)
    
    @staticmethod
    def calculate_atr(high_prices: pd.Series, low_prices: pd.Series, 
                     close_prices: pd.Series, period: int = 14) -> float:
        """
        计算 ATR (Average True Range)
        
        Args:
            high_prices: 最高价序列
            low_prices: 最低价序列
            close_prices: 收盘价序列
            period: 计算周期 (默认 14)
            
        Returns:
            当前 ATR 值
        """
        try:
            high = high_prices
            low = low_prices
            close = close_prices
            
            # 计算 True Range
            tr1 = high - low
            tr2 = abs(high - close.shift(1))
            tr3 = abs(low - close.shift(1))
            
            tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
            
            # 计算 ATR (使用 RMA 平滑)
            atr = tr.rolling(window=period).mean()
            
            return round(atr.iloc[-1], 4) if not pd.isna(atr.iloc[-1]) else 0.0
        except Exception as e:
            logger.error(f"计算 ATR 失败：{e}")
            return 0.0
