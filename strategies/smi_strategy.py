from .base import BaseStrategy, StrategySignal, heikin_ashi
from .indicators import calculate_smi, calculate_ema, calculate_macd
import pandas as pd
import numpy as np
from datetime import datetime
import logging


class SMIMomentumStrategy(BaseStrategy):
    """
    Stochastic Momentum Index (SMI) 动量策略
    - 多时间框架确认
    - MACD确认
    - 使用系统风控规则 (止盈/止损/移动止损)
    """

    def __init__(self, strategy_model):
        super().__init__(strategy_model)

        self.k_period = int(self.params.get('k_period', 5))
        self.smooth_period = int(self.params.get('smooth_period', 3))
        self.signal_period = int(self.params.get('signal_period', 3))
        self.overbought = float(self.params.get('overbought', 40.0))
        self.oversold = float(self.params.get('oversold', -40.0))
        self.enable_ob_os_filter = self.params.get('enable_ob_os_filter', True)
        self.use_heikin_ashi = self.params.get('use_heikin_ashi', False)
        self.min_confirmation_bars = int(self.params.get('min_confirmation_bars', 1))
        self.max_positions = int(self.params.get('max_positions', 1))

        self.enable_ai_analysis = self.params.get('enable_ai_analysis', False)
        self.auto_optimize = self.params.get('auto_optimize', False)

        self.last_signal_time = None
        self.min_signal_interval_seconds = 60

        self.enable_htf_confirm = self.params.get('enable_htf_confirm', True)
        self.htf_interval = self.params.get('htf_interval', '1h')
        self.enable_macd_filter = self.params.get('enable_macd_filter', True)
        self.max_holding_bars = int(self.params.get('max_holding_bars', 100))

        self._entry_price = None
        self._entry_smi = None
        self._entry_bar_index = None

    def _get_auto_parameters(self, df):
        bar_count = len(df)

        if bar_count <= 20:
            timeframe = '1m'
            auto_k, auto_smooth, auto_signal = 3, 3, 3
        elif bar_count <= 60:
            timeframe = '5m'
            auto_k, auto_smooth, auto_signal = 5, 3, 3
        elif bar_count <= 200:
            timeframe = '15m'
            auto_k, auto_smooth, auto_signal = 8, 3, 3
        elif bar_count <= 800:
            timeframe = '1h'
            auto_k, auto_smooth, auto_signal = 9, 3, 3
        elif bar_count <= 3200:
            timeframe = '4h'
            auto_k, auto_smooth, auto_signal = 13, 5, 5
        else:
            timeframe = '1d'
            auto_k, auto_smooth, auto_signal = 13, 5, 5

        return {
            'k_period': auto_k,
            'smooth_period': auto_smooth,
            'signal_period': auto_signal
        }

    def _fetch_htf_data(self, trader, symbol, interval, limit=100):
        try:
            from data_manager import DataManager
            df = DataManager.get_kline_df(trader.exchange_name, symbol, interval, limit=limit, trader=trader, require_fresh=True)
            if df is not None and len(df) >= limit * 0.8:
                return df
            return None
        except Exception as e:
            self.logger.error(f"获取HTF数据失败 {interval}: {e}")
            return None

    def _get_htf_trend(self, df):
        if df is None or len(df) < 50:
            return 'neutral'

        ema_fast = calculate_ema(df, 21)
        ema_slow = calculate_ema(df, 55)

        if ema_fast.iloc[-1] > ema_slow.iloc[-1]:
            return 'up'
        elif ema_fast.iloc[-1] < ema_slow.iloc[-1]:
            return 'down'
        return 'neutral'

    def _check_macd_filter(self, df):
        if not self.enable_macd_filter:
            return True, 'neutral'

        macd, signal, hist = calculate_macd(df, fast_period=12, slow_period=26, signal_period=9)

        if hist.empty or macd.empty:
            return True, 'neutral'

        hist_current = hist.iloc[-1]
        hist_prev = hist.iloc[-2] if len(hist) > 1 else hist_current

        if hist_current > 0 and hist_current > hist_prev:
            return True, 'bullish'
        elif hist_current < 0 and hist_current < hist_prev:
            return True, 'bearish'
        elif hist_current > 0:
            return True, 'bullish'
        elif hist_current < 0:
            return True, 'bearish'

        return True, 'neutral'

    def _check_time_exit(self, entry_bar_index, current_bar_index):
        if self.max_holding_bars > 0 and entry_bar_index is not None:
            bars_held = current_bar_index - entry_bar_index
            if bars_held >= self.max_holding_bars:
                return True
        return False

    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        if len(df) < max(self.k_period, self.smooth_period * 2, self.signal_period * 2):
            return StrategySignal(action='hold', reason='数据不足')

        now = datetime.now()
        if self.last_signal_time:
            time_since_last = (now - self.last_signal_time).total_seconds()
            if time_since_last < self.min_signal_interval_seconds:
                return StrategySignal(action='hold', reason='信号间隔过短')

        if self.use_heikin_ashi:
            df = heikin_ashi(df)

        auto_params = self._get_auto_parameters(df)
        k_period = auto_params['k_period']
        smooth_period = auto_params['smooth_period']
        signal_period = auto_params['signal_period']

        smi, sig, hist = calculate_smi(df, k_period, smooth_period, signal_period)

        smi_current = smi.iloc[-1] if not smi.empty else 0
        sig_current = sig.iloc[-1] if not sig.empty else 0
        hist_current = hist.iloc[-1] if not hist.empty else 0

        current_price = df['close'].iloc[-1]

        bull_cross = self._detect_bull_crossover(smi, sig)
        bear_cross = self._detect_bear_crossover(smi, sig)

        htf_trend = 'neutral'
        if self.enable_htf_confirm:
            try:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=1) as executor:
                    htf_df = executor.submit(self._fetch_htf_data, trader, symbol, self.htf_interval, limit=100).result(timeout=5)
                if htf_df is not None:
                    htf_trend = self._get_htf_trend(htf_df)
                    self.logger.info(f"HTF ({self.htf_interval}) 趋势: {htf_trend}")
            except Exception as e:
                self.logger.warning(f"HTF确认获取失败: {e}, 使用neutral")
                htf_trend = 'neutral'

        macd_ok, macd_state = self._check_macd_filter(df)
        if self.enable_macd_filter:
            self.logger.info(f"MACD状态: {macd_state}")

        self.logger.info(f"[{symbol}] SMI={smi_current:.2f}, Signal={sig_current:.2f}, Hist={hist_current:.2f} | "
                       f"金叉={bull_cross}, 死叉={bear_cross} | HTF={htf_trend}, MACD={macd_state}")

        if self.enable_ob_os_filter:
            long_allowed = smi_current > self.oversold
            short_allowed = smi_current < self.overbought
        else:
            long_allowed = True
            short_allowed = True

        long_condition = bull_cross and long_allowed
        short_condition = bear_cross and short_allowed

        if htf_trend != 'neutral' and self.enable_htf_confirm:
            if long_condition and htf_trend == 'down':
                long_condition = False
                self.logger.info("HTF趋势向下，否决做多信号")
            if short_condition and htf_trend == 'up':
                short_condition = False
                self.logger.info("HTF趋势向上，否决做空信号")

        if macd_state == 'bearish' and self.enable_macd_filter and long_condition:
            long_condition = False
            self.logger.info("MACD看跌，否决做多信号")
        if macd_state == 'bullish' and self.enable_macd_filter and short_condition:
            short_condition = False
            self.logger.info("MACD看涨，否决做空信号")

        signal = 'hold'
        reason = ''

        if current_positions:
            current_bar_index = len(df) - 1

            for pos in current_positions:
                if self._check_time_exit(self._entry_bar_index, current_bar_index):
                    return StrategySignal(action='close_long' if pos.direction == 'long' else 'close_short',
                                       reason=f'时间止损 (持仓{current_bar_index - self._entry_bar_index}根K线)')

                if pos.direction == 'long' and short_condition:
                    signal = 'close_long'
                    reason = f"SMI死叉平多 (SMI={smi_current:.1f}, Signal={sig_current:.1f})"
                    break
                elif pos.direction == 'short' and long_condition:
                    signal = 'close_short'
                    reason = f"SMI金叉平空 (SMI={smi_current:.1f}, Signal={sig_current:.1f})"
                    break
        else:
            if len(current_positions) >= self.max_positions:
                return StrategySignal(action='hold', reason=f'已达最大持仓数({self.max_positions})')

            if long_condition:
                signal = 'buy'
                reason = (f"SMI金叉做多 (SMI={smi_current:.1f}, Signal={sig_current:.1f}, "
                         f"OB={self.overbought}, OS={self.oversold})")
                if self.enable_htf_confirm:
                    reason += f", HTF={htf_trend}"
                if self.enable_macd_filter:
                    reason += f", MACD={macd_state}"

                self._entry_price = current_price
                self._entry_smi = smi_current
                self._entry_bar_index = len(df) - 1

            elif short_condition:
                signal = 'sell'
                reason = (f"SMI死叉做空 (SMI={smi_current:.1f}, Signal={sig_current:.1f}, "
                         f"OB={self.overbought}, OS={self.oversold})")
                if self.enable_htf_confirm:
                    reason += f", HTF={htf_trend}"
                if self.enable_macd_filter:
                    reason += f", MACD={macd_state}"

                self._entry_price = current_price
                self._entry_smi = smi_current
                self._entry_bar_index = len(df) - 1

        if signal != 'hold':
            self.last_signal_time = now

            self.logger.info(f"═══════════════════════════════════════════════════════════")
            self.logger.info(f"SMI策略信号 [{symbol}]: {signal} - {reason}")
            self.logger.info(f"  📊 SMI指标值: SMI={smi_current:.2f}, Signal={sig_current:.2f}, Hist={hist_current:.2f}")
            self.logger.info(f"  💰 价格={current_price:.4f}")
            self.logger.info(f"  ⚙️  K/S/S={k_period}/{smooth_period}/{signal_period}, 周期=5m")
            if htf_trend != 'neutral':
                self.logger.info(f"  🕐 HTF({self.htf_interval})趋势: {htf_trend}")
            self.logger.info(f"  📉 MACD状态: {macd_state}")
            self.logger.info(f"  🛡️  止盈/止损由系统风控规则管理")
            self.logger.info(f"═══════════════════════════════════════════════════════════")

            if self.enable_ai_analysis and signal in ['buy', 'sell']:
                ai_decision = self._ai_confirm_signal(signal, reason, df, smi_current,
                                                     sig_current, current_price, symbol)
                if ai_decision:
                    return ai_decision

            return StrategySignal(action=signal, reason=reason)

        return StrategySignal(action='hold')

    def _detect_bull_crossover(self, smi_series, sig_series):
        if len(smi_series) < 2 or len(sig_series) < 2:
            return False

        smi_prev = smi_series.iloc[-2]
        smi_curr = smi_series.iloc[-1]
        sig_prev = sig_series.iloc[-2]
        sig_curr = sig_series.iloc[-1]

        return smi_prev < sig_prev and smi_curr > sig_curr

    def _detect_bear_crossover(self, smi_series, sig_series):
        if len(smi_series) < 2 or len(sig_series) < 2:
            return False

        smi_prev = smi_series.iloc[-2]
        smi_curr = smi_series.iloc[-1]
        sig_prev = sig_series.iloc[-2]
        sig_curr = sig_series.iloc[-1]

        return smi_prev > sig_prev and smi_curr < sig_curr

    def _ai_confirm_signal(self, signal, reason, df, smi_current, sig_current,
                          current_price, symbol):
        try:
            from ai_analyzer import AIAnalyzer
            analyzer = AIAnalyzer()

            current_pos_str = "No Position"

            smi_str = f"SMI={smi_current:.1f}, Signal={sig_current:.1f}"

            indicators_summary = f"""
            Symbol: {symbol}
            Price: {current_price}
            {smi_str}
            Technical Signal: {signal}
            Reason: {reason}
            """

            ai_result, ai_error = analyzer.analyze_with_context(
                symbol, 'OKX', current_pos_str, df, indicators_summary, timeout=45
            )

            if ai_result:
                ai_action = ai_result.get('action')
                ai_conf = int(ai_result.get('confidence', 0))
                ai_reason = ai_result.get('reason', '')

                self.logger.info(f"AI确认 [{symbol}]: 技术信号={signal}, AI动作={ai_action}, 置信度={ai_conf}")

                veto = False
                if signal == 'buy':
                    if ai_action == 'sell' and ai_conf > 65:
                        veto = True
                    elif ai_action == 'hold' and ai_conf > 80:
                        veto = True
                elif signal == 'sell':
                    if ai_action == 'buy' and ai_conf > 65:
                        veto = True
                    elif ai_action == 'hold' and ai_conf > 80:
                        veto = True

                if veto:
                    self.logger.info(f"AI否决 {signal} 信号: {ai_reason}")
                    return StrategySignal(action='hold', reason=f'AI否决: {ai_reason}')

                reason += f" | AI确认:{ai_action}({ai_conf}%)"

        except Exception as e:
            self.logger.error(f"AI确认失败: {e}")

        return None
