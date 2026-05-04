from .base import BaseStrategy, StrategySignal, heikin_ashi
from .indicators import calculate_rsi, calculate_boll, calculate_adx, calculate_ma, calculate_ema
import pandas as pd
import logging

class MeanReversionStrategy(BaseStrategy):
    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        df = heikin_ashi(df)
        params = self.params
        
        # 1. 参数提取 - 短线优化参数
        rsi_period = int(params.get('rsi_period', 7))  # 短线: 14 -> 7
        rsi_buy = float(params.get('rsi_buy', 25))  # 收紧超卖阈值
        rsi_sell = float(params.get('rsi_sell', 75))  # 收紧超买阈值
        boll_period = int(params.get('boll_period', 12))  # 短线: 20 -> 12
        boll_std = float(params.get('boll_std', 2.0))
        adx_threshold = float(params.get('adx_threshold', 20.0))  # 降低阈值提高灵敏度
        
        # 软入场参数计算
        soft_band_ratio = float(params.get('soft_band_ratio', 0.10))  # 收紧: 0.15 -> 0.10
        soft_deviation_threshold = float(params.get('soft_deviation_threshold', 0.002))  # 降低偏差阈值
        
        reversal_confirm = params.get('reversal_confirm', True)
        if isinstance(reversal_confirm, str):
            reversal_confirm = reversal_confirm.lower() == 'true'
        else:
            reversal_confirm = bool(reversal_confirm)

        # 趋势过滤器参数 - 短线优化
        ema_trend_period = int(params.get('ema_trend_period', 20))  # 短线: 50 -> 20
        enable_trend_filter = params.get('enable_trend_filter', True)
        if isinstance(enable_trend_filter, str):
            enable_trend_filter = enable_trend_filter.lower() == 'true'
        
        # 短线专用参数 - 仅保留时间退出
        max_holding_bars = int(params.get('max_holding_bars', 8))  # 最大持仓 bars 数
        
        # 2. 计算指标
        rsi = calculate_rsi(df, rsi_period)
        upper, lower = calculate_boll(df, boll_period, boll_std)
        ma_basis = calculate_ma(df, boll_period)
        adx, _, _ = calculate_adx(df, 10)  # 短线: 14 -> 10
        ema_trend = calculate_ema(df, ema_trend_period)
        
        # 3. 获取最新数据点
        min_len = max(rsi_period, boll_period, ema_trend_period, 20) + 2
        if len(df) < min_len:
            return StrategySignal('hold', f'Insufficient data (Need {min_len})')

        curr_price = df['close'].iloc[-1]
        prev_price = df['close'].iloc[-2]
        curr_rsi = rsi.iloc[-1]
        curr_upper = upper.iloc[-1]
        curr_lower = lower.iloc[-1]
        curr_ma = ma_basis.iloc[-1]
        curr_adx = adx.iloc[-1] if not adx.empty else 0
        curr_trend_ema = ema_trend.iloc[-1]
        
        # 4. 仓位状态
        has_long = False
        has_short = False
        long_entry_price = 0
        short_entry_price = 0
        long_entry_bar = 0
        short_entry_bar = 0
        for pos in current_positions:
            if pos.direction == 'long':
                has_long = True
                long_entry_price = pos.avg_entry_price
                long_entry_bar = getattr(pos, 'entry_bar', 0)
            if pos.direction == 'short':
                has_short = True
                short_entry_price = pos.avg_entry_price
                short_entry_bar = getattr(pos, 'entry_bar', 0)
            
        signal = StrategySignal('hold')

        # 5. 交易逻辑
        
        # 趋势判断
        is_uptrend = curr_price > curr_trend_ema
        is_downtrend = curr_price < curr_trend_ema
        
        # 动态趋势过滤逻辑 - 短线优化
        # ADX < 20: 弱趋势/震荡 -> 适合均值回归
        # ADX > 40: 强趋势 -> 禁止逆势
        
        weak_trend_threshold = adx_threshold
        strong_trend_threshold = adx_threshold + 20.0  # 短线: 45 -> 40
        
        # 初始阈值
        current_rsi_buy = rsi_buy
        current_rsi_sell = rsi_sell
        
        can_trade_long = True
        can_trade_short = True
        
        # 趋势过滤器逻辑
        if enable_trend_filter:
            # 短线: 只有在极弱趋势下(ADX < 25)，才允许双向交易(震荡市)
            is_sideways = curr_adx < (adx_threshold + 5)
            
            if is_uptrend:
                # 上升趋势：只做多 (Buy the dip)
                # 除非是完全的震荡市，否则禁止做空
                if not is_sideways:
                    can_trade_short = False
                else:
                    # 震荡市允许做空，不再强制收紧 RSI，使用默认值
                    pass
                    
            elif is_downtrend:
                # 下降趋势：只做空 (Sell the rally)
                # 除非是完全的震荡市，否则禁止做多
                if not is_sideways:
                    can_trade_long = False
                else:
                    # 震荡市允许做多，不再强制收紧 RSI
                    pass
        
        # ADX 强度保护 (全局)
        if curr_adx > strong_trend_threshold:
             # 极强趋势，禁止任何均值回归操作 (防止接飞刀)
             can_trade_long = False
             can_trade_short = False
        
        # 平仓逻辑 (优先判断)
        # 使用独立变量收集所有平仓条件，最后取最优
        current_bar = len(df) - 1
        
        if has_long:
            close_reasons = []
            
            # 时间退出 - 短线持仓不超过 max_holding_bars
            bars_held = current_bar - long_entry_bar if long_entry_bar > 0 else 0
            if bars_held >= max_holding_bars:
                close_reasons.append((f"Time Exit: Held {bars_held} bars (max {max_holding_bars})", 0))

            if is_downtrend and curr_adx > 25:
                close_reasons.append(("Counter-trend protection (Downtrend ADX)", 1))

            if curr_price > curr_upper:
                close_reasons.append((f"Price({curr_price:.2f}) > Upper({curr_upper:.2f})", 2))

            if curr_rsi > rsi_sell:
                close_reasons.append((f"RSI({curr_rsi:.1f}) > {rsi_sell}", 3))

            long_profit_pct = (curr_price - long_entry_price) / long_entry_price if long_entry_price > 0 else 0
            if curr_price > curr_ma and long_profit_pct > 0.001:
                close_reasons.append((f"Price({curr_price:.2f}) > MA({curr_ma:.2f}) & Profit > 0.1%", 4))

            if close_reasons:
                close_reasons.sort(key=lambda x: x[1])
                return StrategySignal('close_long', f"Close Long: {close_reasons[0][0]}")

        if has_short:
            close_reasons = []
            
            # 时间退出 - 短线持仓不超过 max_holding_bars
            bars_held = current_bar - short_entry_bar if short_entry_bar > 0 else 0
            if bars_held >= max_holding_bars:
                close_reasons.append((f"Time Exit: Held {bars_held} bars (max {max_holding_bars})", 0))
            
            if is_uptrend and curr_adx > 25:
                close_reasons.append(("Counter-trend protection (Uptrend ADX)", 1))

            if curr_price < curr_lower:
                close_reasons.append((f"Price({curr_price:.2f}) < Lower({curr_lower:.2f})", 2))

            if curr_rsi < rsi_buy:
                close_reasons.append((f"RSI({curr_rsi:.1f}) < {rsi_buy}", 3))

            short_profit_pct = (short_entry_price - curr_price) / short_entry_price if short_entry_price > 0 else 0
            if curr_price < curr_ma and short_profit_pct > 0.001:
                close_reasons.append((f"Price({curr_price:.2f}) < MA({curr_ma:.2f}) & Profit > 0.1%", 4))

            if close_reasons:
                close_reasons.sort(key=lambda x: x[1])
                return StrategySignal('close_short', f"Close Short: {close_reasons[0][0]}")

        # 开仓逻辑
        if not has_long and not has_short:
            
            # 软入场参数计算
            band_width = curr_upper - curr_lower
            soft_band = band_width * soft_band_ratio if band_width > 0 else 0
            soft_lower = curr_lower + soft_band
            soft_upper = curr_upper - soft_band
            
            # K线形态确认 (防止接飞刀)
            # 做多需要阳线 (收盘 > 开盘)，或者至少有下影线支撑
            curr_open = df['open'].iloc[-1]
            is_bullish_candle = curr_price > curr_open
            
            # 做空需要阴线 (收盘 < 开盘)
            is_bearish_candle = curr_price < curr_open
            
            long_reversal = (curr_price >= prev_price) if reversal_confirm else True
            # 如果开启反转确认，额外要求是阳线
            if reversal_confirm:
                long_reversal = long_reversal and is_bullish_candle
                
            short_reversal = (curr_price <= prev_price) if reversal_confirm else True
            # 如果开启反转确认，额外要求是阴线
            if reversal_confirm:
                short_reversal = short_reversal and is_bearish_candle
                
            long_deviation = (curr_ma - curr_price) / curr_ma if curr_ma else 0
            short_deviation = (curr_price - curr_ma) / curr_ma if curr_ma else 0

            # 开多
            if can_trade_long:
                primary_long = curr_price < curr_lower and curr_rsi < current_rsi_buy
                # 软入场逻辑 - 短线优化：更灵敏的信号
                secondary_long = (curr_adx < (adx_threshold + 5)) and (curr_price < soft_lower and curr_rsi < (current_rsi_buy + 5)) and long_deviation > soft_deviation_threshold and long_reversal
                
                # 如果是主入场信号，也最好要求一下反转确认，或者 RSI 极低
                if primary_long and reversal_confirm and not is_bullish_candle and curr_rsi > 20:
                    primary_long = False # 如果不是阳线且RSI没到极值，先等等
                
                if primary_long or secondary_long:
                    reason = f"Buy: Trend={is_uptrend}, Price<Lower & RSI({curr_rsi:.1f})<{current_rsi_buy}" if primary_long else f"Buy: Soft Reversion (ADX={curr_adx:.1f}<{adx_threshold+5})"
                    return StrategySignal('buy', reason)
            
            # 开空
            if can_trade_short:
                primary_short = curr_price > curr_upper and curr_rsi > current_rsi_sell
                # 软入场逻辑 - 短线优化：更灵敏的信号
                secondary_short = (curr_adx < (adx_threshold + 5)) and (curr_price > soft_upper and curr_rsi > (current_rsi_sell - 5)) and short_deviation > soft_deviation_threshold and short_reversal
                
                # 如果是主入场信号，也最好要求一下反转确认
                if primary_short and reversal_confirm and not is_bearish_candle and curr_rsi < 80:
                    primary_short = False
                
                if primary_short or secondary_short:
                    reason = f"Sell: Trend={is_downtrend}, Price>Upper & RSI({curr_rsi:.1f})>{current_rsi_sell}" if primary_short else f"Sell: Soft Reversion (ADX={curr_adx:.1f}<{adx_threshold+5})"
                    return StrategySignal('sell', reason)
        
        # 无交易信号时返回 hold，使用详细格式
        state_text = "震荡" if curr_adx < adx_threshold else ("趋势" if curr_adx > (adx_threshold + 10) else "过渡")
        return StrategySignal(
            action='hold',
            reason=f"均值回归：{state_text}状态，无操作 (RSI:{curr_rsi:.1f}, 布林带:{curr_lower:.2f}-{curr_upper:.2f}, ADX:{curr_adx:.1f})"
        )
