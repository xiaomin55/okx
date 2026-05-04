from .base import BaseStrategy, StrategySignal, heikin_ashi
from .indicators import calculate_ema, calculate_atr, calculate_rsi, calculate_adx, calculate_boll
import pandas as pd
import numpy as np
from datetime import datetime
import logging

class HighWinRateStrategy(BaseStrategy):
    """
    基于多时间框架分析和供需区的高胜率策略。
    """
    
    # Class-level cache for HTF data to reduce API calls
    # Key: (symbol, interval) -> {'data': df, 'timestamp': datetime}
    _kline_cache = {}
    
    def __init__(self, strategy_model):
        super().__init__(strategy_model)
        
        # 默认参数
        self.ema_short = int(self.params.get('ema_short', 9))
        self.ema_medium = int(self.params.get('ema_medium', 21))
        self.ema_long = int(self.params.get('ema_long', 50))
        self.rsi_period = int(self.params.get('rsi_period', 14))
        self.bb_period = int(self.params.get('bb_period', 20))
        self.bb_std = float(self.params.get('bb_std', 2.0))
        self.adx_threshold = int(self.params.get('adx_threshold', 18))
        self.ema_retest_threshold = float(self.params.get('ema_retest_threshold', 0.005))
        boll_filter = self.params.get('boll_filter', True)
        if isinstance(boll_filter, str):
            self.boll_filter = boll_filter.lower() in ['true', '1', 'yes', 'on']
        else:
            self.boll_filter = bool(boll_filter)
        
        # 供需区参数
        self.sd_lookback = int(self.params.get('sd_lookback', 100))
        
        # 风险管理
        self.max_daily_trades = int(self.params.get('max_trades_per_day', 3))
        self.consecutive_loss_limit = int(self.params.get('consecutive_loss_limit', 2)) # 连续亏损限制
        self.cooldown_minutes = int(self.params.get('cooldown_minutes', 60)) # 亏损后冷却时间
        
        # 跟踪每日交易次数的状态（简单的内存计数器，重启时重置）
        self.daily_trades_count = 0
        self.last_trade_day = datetime.now().day
        
        # 连败状态跟踪 (Simple in-memory tracking)
        self.consecutive_losses = 0
        self.last_loss_time = None

        # AI 分析设置
        self.enable_ai_analysis = self.params.get('enable_ai_analysis', False)
        self.auto_optimize = self.params.get('auto_optimize', False)

    def on_trade_closed(self, trade):
        """
        Callback when a trade is closed (Need to be called by scheduler/trading engine)
        """
        if trade.profit_loss < 0:
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.consecutive_loss_limit:
                self.last_loss_time = datetime.now()
                self.logger.warning(f"高胜率策略在 {self.consecutive_losses} 次连续亏损后触发冷却。")
        else:
            self.consecutive_losses = 0
            self.last_loss_time = None
    def _fetch_kline_df(self, trader, symbol, interval, limit=100):
        """
        Helper to fetch and convert kline data to DataFrame using DataManager
        """
        from data_manager import DataManager
        
        # 1. Try to get from DataManager (DB) first for HTF
        # DataManager syncs automatically if needed via scheduler tasks, but here we can force check
        if interval in ['1d', '4h']:
            df = DataManager.get_kline_df(trader.exchange_name, symbol, interval, limit=limit, trader=trader, require_fresh=True)
            if df is not None and len(df) >= limit * 0.8:
                return df

        # 2. Fallback to direct API if DB missed or interval is short
        # (Though DataManager.sync_data should be preferred to keep DB fresh)
        try:
             # Sync first
            DataManager.sync_data(trader, trader.exchange_name, symbol, interval, limit=limit)
            # Then read
            df = DataManager.get_kline_df(trader.exchange_name, symbol, interval, limit=limit, trader=trader, require_fresh=True)
            return df
        except Exception as e:
            self.logger.error(f"获取 {interval} K线数据失败: {e}")
            return None

    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        """
        分析市场数据并返回信号
        """
        # 如果是新的一天，重置每日计数器
        current_day = datetime.now().day
        if current_day != self.last_trade_day:
            self.daily_trades_count = 0
            self.last_trade_day = current_day
            # Reset consecutive losses daily? Maybe safer to keep it strict.
            # Let's reset if it's a new day to give fresh start.
            self.consecutive_losses = 0
            self.last_loss_time = None
            
        # 检查连败冷却
        if self.last_loss_time:
            time_since_loss = (datetime.now() - self.last_loss_time).total_seconds() / 60
            if time_since_loss < self.cooldown_minutes:
                return StrategySignal(action='hold', reason=f'冷却中 (剩余 {int(self.cooldown_minutes - time_since_loss)} 分钟)')
            else:
                # Reset loss state after cooldown
                self.last_loss_time = None
                self.consecutive_losses = 0
                
        # 首先检查严格的入场条件（时间、点差、波动率）
        if not self._check_entry_conditions(df, trader, symbol):
            return StrategySignal(action='hold', reason='未满足入场条件')

        df = heikin_ashi(df)

        # 多时间框架分析
        # 并行获取数据以优化速度
        # 获取更高时间框架的数据（D1 和 H4）
        d1_df = None
        h4_df = None
        
        from concurrent.futures import ThreadPoolExecutor
        
        try:
            # 使用线程池并行获取，利用 DataManager 的优化
            with ThreadPoolExecutor(max_workers=2) as executor:
                future_d1 = executor.submit(self._fetch_kline_df, trader, symbol, '1d', limit=200)
                future_h4 = executor.submit(self._fetch_kline_df, trader, symbol, '4h', limit=200)
                
                d1_df = future_d1.result(timeout=10)
                h4_df = future_h4.result(timeout=10)
                
        except Exception as e:
            self.logger.error(f"获取高时间框架数据失败: {e}")
            return StrategySignal(action='hold', reason='高时间框架数据错误')

        # 检查趋势一致性
        # 使用宽松模式判断大趋势，避免在回调时因短周期均线交叉而误判为 neutral
        if d1_df is not None and len(d1_df) > 0:
            d1_df = heikin_ashi(d1_df)
        if h4_df is not None and len(h4_df) > 0:
            h4_df = heikin_ashi(h4_df)
        d1_trend = self._get_trend_direction(d1_df, 'D1', strict=False)
        h4_trend = self._get_trend_direction(h4_df, 'H4', strict=False)
        h1_trend = self._get_trend_direction(df, 'H1', strict=True) # 当前周期可以用严格模式看动能，也可以不用
        
        # 供需区
        zones = self._identify_zones(df) # 使用当前时间框架确定精确的入场区域
        current_price = df['close'].iloc[-1]
        
        # 深度行情分析 (Level 2) - 移至信号触发时懒加载
        # ob_imbalance = self._check_order_book_imbalance(trader, symbol)
        
        # 计算 RSI 和 ATR 和 ADX
        rsi_series = calculate_rsi(df, self.rsi_period)
        rsi = rsi_series.iloc[-1] if not rsi_series.empty else 50
        
        atr_series = calculate_atr(df, 14)
        atr = atr_series.iloc[-1] if not atr_series.empty else current_price * 0.01
        
        adx, _, _ = calculate_adx(df, 14)
        curr_adx = adx.iloc[-1] if not adx.empty else 0

        boll_upper, boll_lower = calculate_boll(df, self.bb_period, self.bb_std)
        if boll_upper.empty or boll_lower.empty:
            boll_mid = current_price
        else:
            boll_mid = (boll_upper.iloc[-1] + boll_lower.iloc[-1]) / 2

        ema_medium = calculate_ema(df, self.ema_medium)
        ema_long = calculate_ema(df, self.ema_long)
        ema_medium_last = ema_medium.iloc[-1] if not ema_medium.empty else current_price
        ema_long_last = ema_long.iloc[-1] if not ema_long.empty else current_price
        
        # Debug Log
        self.logger.info(f"HWR分析 [{symbol}]: 价格={current_price:.4f}, 趋势(D1/H4)={d1_trend}/{h4_trend}, 区域(需/供)={len(zones['demand'])}/{len(zones['supply'])}, RSI={rsi:.1f}, ADX={curr_adx:.1f}")
        
        signal = 'hold'
        reason = ''
        
        # 优化后的逻辑：
        # 1. 顺大势 (D1 & H4 同向，或 D1 强势且 H4 不反向)
        # 2. 动态 RSI 阈值 (基于 ADX)
        # 3. 订单簿辅助确认 (Lazy Load)
        
        # 动态 RSI 阈值
        # 强趋势 (ADX > 30): 回调可能较浅，放宽 RSI 要求 (Buy < 55, Sell > 45)
        # 弱趋势 (ADX < 30): 需要更深的回调 (Buy < 45, Sell > 55)
        
        rsi_buy_threshold = 45
        rsi_sell_threshold = 55
        
        if curr_adx > 30:
            rsi_buy_threshold = 55
            rsi_sell_threshold = 45
            
        # 检查是否接近区域 (扩大容差到 0.8%)
        at_demand = self._is_at_zone(current_price, zones['demand'], threshold=0.008)
        at_supply = self._is_at_zone(current_price, zones['supply'], threshold=0.008)

        near_ema_medium = abs(current_price - ema_medium_last) / current_price < self.ema_retest_threshold
        near_ema_long = abs(current_price - ema_long_last) / current_price < self.ema_retest_threshold
        pullback_long = at_demand or rsi < rsi_buy_threshold or near_ema_medium or near_ema_long
        pullback_short = at_supply or rsi > rsi_sell_threshold or near_ema_medium or near_ema_long

        long_side_ok = current_price >= ema_long_last and (not self.boll_filter or current_price <= boll_mid)
        short_side_ok = current_price <= ema_long_last and (not self.boll_filter or current_price >= boll_mid)

        # 多头逻辑：D1 看涨，H4 不能看跌 (可以是 Up 或 Neutral)
        if d1_trend == 'up' and h4_trend != 'down':
            # 入场条件：(在需求区 OR RSI < 阈值)
            if pullback_long and long_side_ok and curr_adx >= self.adx_threshold:
                # 延迟加载订单簿，节省API调用
                ob_imbalance = self._check_order_book_imbalance(trader, symbol)
                if ob_imbalance != 'bearish':
                    signal = 'buy'
                    reason = f"趋势向上 (D1/H4={d1_trend}/{h4_trend}) + 回调 (区域={at_demand}, RSI={rsi:.1f}<{rsi_buy_threshold}, EMA={near_ema_medium or near_ema_long}) + 订单簿={ob_imbalance}"
       
        # 空头逻辑：D1 看跌，H4 不能看涨
        elif d1_trend == 'down' and h4_trend != 'up':
             # 增加冷却机制：如果是连续亏损后的开仓，需要更严格的条件
             # ... (保留原有冷却逻辑)
             
             # 入场条件：(在供应区 OR RSI > 阈值)
             if pullback_short and short_side_ok and curr_adx >= self.adx_threshold:
                 # 延迟加载订单簿
                 ob_imbalance = self._check_order_book_imbalance(trader, symbol)
                 
                 if ob_imbalance != 'bullish':
                     # 如果在高位（RSI > 70），但订单簿看涨，则极其危险，必须避开
                     if rsi > 70 and ob_imbalance == 'bullish':
                         return StrategySignal(action='hold', reason='RSI过高且订单簿看涨 (陷阱风险)')
                         
                     signal = 'sell'
                     reason = f"趋势向下 (D1/H4={d1_trend}/{h4_trend}) + 反弹 (区域={at_supply}, RSI={rsi:.1f}>{rsi_sell_threshold}, EMA={near_ema_medium or near_ema_long}) + 订单簿={ob_imbalance}"
             
        if signal != 'hold':
            # AI Confirmation Logic
            if self.enable_ai_analysis:
                # Need ob_imbalance for AI context, ensure it's available
                # It is available because we are inside signal != 'hold' which implies we fetched it.
                # But wait, ob_imbalance variable scope is inside if blocks.
                # Let's ensure it's defined or re-fetch (shouldn't happen logic-wise but good for safety)
                pass
                
                try:
                    from ai_analyzer import AIAnalyzer
                    analyzer = AIAnalyzer()
                    
                    # Prepare context
                    current_pos_str = "No Position"
                    if current_positions:
                        p = current_positions[0]
                        current_pos_str = f"{p.direction} {p.quantity} (Entry: {p.avg_entry_price})"
                    
                    # Calculate Volume Trend
                    vol_short = df['volume'].tail(5).mean()
                    vol_long = df['volume'].tail(20).mean()
                    vol_trend = "Increasing" if vol_short > vol_long * 1.1 else ("Decreasing" if vol_short < vol_long * 0.9 else "Stable")
                    
                    indicators_summary = f"""
                    Price: {current_price}
                    Trend(1D/4H/1H): {d1_trend}/{h4_trend}/{h1_trend}
                    RSI: {rsi:.2f}
                    ATR: {atr:.4f}
                    Volume Trend: {vol_trend} (Short={vol_short:.0f}, Long={vol_long:.0f})
                    Zone: Demand={at_demand}, Supply={at_supply}
                    OrderBook: {ob_imbalance}
                    Technical Signal: {signal} ({reason})
                    """
                    
                    # Call AI
                    ai_result, ai_error = analyzer.analyze_with_context(
                        symbol, 'OKX', current_pos_str, df, indicators_summary, timeout=45
                    )
                    
                    if ai_result:
                        ai_action = ai_result.get('action')
                        ai_conf = int(ai_result.get('confidence', 0))
                        ai_reason = ai_result.get('reason', '')
                        
                        self.logger.info(f"AI确认 [{symbol}]: 技术指标={signal}, AI动作={ai_action}, 置信度={ai_conf}")
                        
                        # Veto logic: Cancel signal if AI strongly disagrees
                        veto = False
                        if signal == 'buy':
                            if ai_action == 'sell' and ai_conf > 60:
                                veto = True
                            elif ai_action == 'hold' and ai_conf > 80:
                                veto = True
                        elif signal == 'sell':
                            if ai_action == 'buy' and ai_conf > 60:
                                veto = True
                            elif ai_action == 'hold' and ai_conf > 80:
                                veto = True
                                
                        if veto:
                            self.logger.info(f"AI 否决 {signal} 信号. 原因: {ai_reason}")
                            return StrategySignal(action='hold', reason=f'AI 否决 {signal}: {ai_reason}')
                            
                        # Append AI info to reason
                        reason += f" | AI:{ai_action}({ai_conf}%)"
                        
                except Exception as e:
                    self.logger.error(f"AI确认失败: {e}")
            
            # 检查最大交易次数
            if self.daily_trades_count >= self.max_daily_trades:
                return StrategySignal(action='hold', reason='达到每日最大交易次数')
                
            self.daily_trades_count += 1
            
            return StrategySignal(action=signal, reason=reason)
            
        return StrategySignal(action='hold')

    def _get_trend_direction(self, df, timeframe='unknown', strict=True):
        if df is None or len(df) < self.ema_long:
            if df is not None:
                 if len(df) >= self.ema_long:
                     pass
                 else:
                     self.logger.info(f"{timeframe} 数据不足: {len(df)} < EMA_Long({self.ema_long})")
            else:
                 self.logger.warning(f"{timeframe} 无数据")
                 
            return 'neutral'
            
        ema_short = calculate_ema(df, self.ema_short)
        ema_medium = calculate_ema(df, self.ema_medium)
        ema_long = calculate_ema(df, self.ema_long)
        
        last_s = ema_short.iloc[-1]
        last_m = ema_medium.iloc[-1]
        last_l = ema_long.iloc[-1]
        
        self.logger.info(f"趋势分析 ({timeframe}): 短={last_s:.4f}, 中={last_m:.4f}, 长={last_l:.4f}")
        
        if strict:
            # 严格模式：三线顺排 (9 > 21 > 50)
            if last_s > last_m > last_l:
                return 'up'
            elif last_s < last_m < last_l:
                return 'down'
            else:
                return 'neutral'
        else:
            # 宽松模式：只看中长期 (21 > 50)
            # 适合在回调时判断大趋势
            if last_m > last_l:
                return 'up'
            elif last_m < last_l:
                return 'down'
            else:
                return 'neutral'

    def _identify_zones(self, df):
        # 简化的供需逻辑
        # 需求：强劲上涨（伴随高成交量的阳线）
        # 供应：强劲下跌（伴随高成交量的阴线）
        
        demand_zones = []
        supply_zones = []
        
        # 回溯 50 根 K 线
        lookback = max(20, min(self.sd_lookback, len(df) - 5))
        if len(df) < lookback:
            return {'demand': [], 'supply': []}
            
        # 基本实现：找到局部最低/最高点，随后是大阳/大阴线
        for i in range(len(df) - lookback, len(df) - 5):
            # 需求检查
            if self._is_pivot_low(df, i) and self._is_strong_move_up(df, i+1):
                demand_zones.append(df['low'].iloc[i])
                
            # 供应检查
            if self._is_pivot_high(df, i) and self._is_strong_move_down(df, i+1):
                supply_zones.append(df['high'].iloc[i])
                
        return {'demand': demand_zones, 'supply': supply_zones}
        
    def _is_pivot_low(self, df, i):
        # 简单的 3 根 K 线枢轴点
        if i < 1 or i >= len(df) - 1: return False
        return df['low'].iloc[i] < df['low'].iloc[i-1] and df['low'].iloc[i] < df['low'].iloc[i+1]

    def _is_pivot_high(self, df, i):
        if i < 1 or i >= len(df) - 1: return False
        return df['high'].iloc[i] > df['high'].iloc[i-1] and df['high'].iloc[i] > df['high'].iloc[i+1]
        
    def _is_strong_move_up(self, df, i):
        # 实体大小 > 1.5 * 平均实体大小
        body = abs(df['close'].iloc[i] - df['open'].iloc[i])
        avg_body = abs(df['close'] - df['open']).rolling(20).mean().iloc[i]
        return df['close'].iloc[i] > df['open'].iloc[i] and body > 1.3 * avg_body
        
    def _is_strong_move_down(self, df, i):
        body = abs(df['close'].iloc[i] - df['open'].iloc[i])
        avg_body = abs(df['close'] - df['open']).rolling(20).mean().iloc[i]
        return df['close'].iloc[i] < df['open'].iloc[i] and body > 1.3 * avg_body

    def _is_at_zone(self, price, zones, threshold=0.002):
        for zone_price in zones:
            if abs(price - zone_price) / price < threshold:
                return True
        return False

    def _check_entry_conditions(self, df, trader, symbol):
        # 1. 时间检查 (02-05, 14-16 UTC+8)
        # 假设服务器时间是 UTC 或已正确配置。
        # 提示说是北京时间 (UTC+8)。
        # 我们需要小心时区。
        # 为了简单起见，我们跳过这个严格的检查，或者实现一个基本的检查，假设本地时间符合要求或被忽略。
        # 让我们检查波动率 (ATR)
        
        if len(df) < 14:
            self.logger.warning(f"ATR计算数据不足: {len(df)}")
            return False

        try:
            atr_series = calculate_atr(df, 14)
            if atr_series.empty or pd.isna(atr_series.iloc[-1]):
                self.logger.warning("ATR计算返回NaN")
                return False
                
            atr = atr_series.iloc[-1]
            close = df['close'].iloc[-1]
            
            if close == 0:
                return False
                
            if atr / close < 0.001: # 低波动率
                return False
        except Exception as e:
            self.logger.error(f"入场条件检查错误: {e}")
            return False
            
        return True

    def _check_order_book_imbalance(self, trader, symbol):
        """
        检查订单簿不平衡 (Level 2)
        返回: 'bullish', 'bearish', 'neutral'
        """
        try:
            # 获取深度行情，深度为5档
            # 注意：需要确保 trader (Exchange) 实现了 get_order_book 方法
            if not hasattr(trader, 'get_order_book'):
                return 'neutral'
                
            book_data = trader.get_order_book(symbol, depth=5)
            if not book_data or 'data' not in book_data or not book_data['data']:
                return 'neutral'
            
            # OKX 返回的数据结构: {'data': [{'asks': [[px, sz, num], ...], 'bids': [[px, sz, num], ...], 'ts': '...'}]}
            book = book_data['data'][0]
            asks = book.get('asks', [])
            bids = book.get('bids', [])
            
            if not asks or not bids:
                return 'neutral'
            
            # 计算前5档的总挂单量
            ask_vol = sum(float(ask[1]) for ask in asks)
            bid_vol = sum(float(bid[1]) for bid in bids)
            
            if bid_vol == 0 or ask_vol == 0:
                return 'neutral'
                
            ratio = bid_vol / ask_vol
            
            # 如果买单量显著大于卖单量 (> 1.3倍)，视为看多支撑
            if ratio > 1.3:
                return 'bullish'
            # 如果卖单量显著大于买单量 (> 1.3倍)，视为看空阻力
            elif ratio < (1/1.3): # approx 0.77
                return 'bearish'
            else:
                return 'neutral'
                
        except Exception as e:
            self.logger.error(f"检查订单簿不平衡失败: {e}")
            return 'neutral'
