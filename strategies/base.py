from abc import ABC, abstractmethod
import pandas as pd
import logging

logger = logging.getLogger(__name__)


def heikin_ashi(df: pd.DataFrame) -> pd.DataFrame:
    """
    将 OHLC 数据转换为平均K线图 (Heikin-Ashi)

    Heikin-Ashi 公式:
    - HA Close = (Open + High + Low + Close) / 4
    - HA Open = (Prev HA Open + Prev HA Close) / 2
    - HA High = max(High, HA Open, HA Close)
    - HA Low = min(Low, HA Open, HA Close)

    Args:
        df: 包含 OHLC 数据的 DataFrame

    Returns:
        转换后的 Heikin-Ashi DataFrame
    """
    ha_df = pd.DataFrame(index=df.index)

    ha_close = (df['open'] + df['high'] + df['low'] + df['close']) / 4
    ha_open = ha_close.copy()
    ha_open.iloc[0] = (df['open'].iloc[0] + df['close'].iloc[0]) / 2

    for i in range(1, len(df)):
        ha_open.iloc[i] = (ha_open.iloc[i-1] + ha_close.iloc[i-1]) / 2

    ha_high = pd.concat([df['high'], ha_open, ha_close], axis=1).max(axis=1)
    ha_low = pd.concat([df['low'], ha_open, ha_close], axis=1).min(axis=1)

    ha_df['open'] = ha_open
    ha_df['high'] = ha_high
    ha_df['low'] = ha_low
    ha_df['close'] = ha_close

    if 'volume' in df.columns:
        ha_df['volume'] = df['volume']

    return ha_df


class StrategySignal:
    def __init__(self, action='hold', reason='', sl_price=None, tp_price=None):
        self.action = action  # 'buy', 'sell', 'hold', 'close_long', 'close_short'
        self.reason = reason
        self.sl_price = sl_price
        self.tp_price = tp_price

class BaseStrategy(ABC):
    def __init__(self, strategy_model):
        self.strategy_model = strategy_model
        
        # Handle both dict (params) and Strategy model object
        if isinstance(strategy_model, dict):
            self.params = strategy_model
            # For logging purposes when passed a dict, we might not have an ID
            # Use a generic ID or extract from dict if available
            strat_id = strategy_model.get('id', 'unknown')
            self.logger = logging.getLogger(f"Strategy_{strat_id}")
        else:
            self.params = strategy_model.get_parameters()
            self.logger = logging.getLogger(f"Strategy_{strategy_model.id}")

    @abstractmethod
    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        """
        Analyze market data and return a trading signal.
        
        Args:
            df: Market data DataFrame (OHLCV)
            trader: Exchange trader instance
            current_positions: List of current open positions for this strategy
            symbol: Trading pair symbol
            
        Returns:
            StrategySignal object
        """
        pass
    
    # Helper methods for indicators
    def calculate_indicators(self, df):
        pass
