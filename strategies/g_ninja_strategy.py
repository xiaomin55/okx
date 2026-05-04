from .base import BaseStrategy, StrategySignal, heikin_ashi
from .indicators import calculate_g_channel, calculate_ninja
import pandas as pd
import numpy as np
from datetime import datetime


class GChannelNinjaStrategy(BaseStrategy):
    """
    G-Channel + Ninja 短期突破策略
    - 价格突破G-Channel上轨 + 高于Ninja线 → 做多
    - 价格跌破G-Channel下轨 + 低于Ninja线 → 做空
    - 默认使用平均K线图 (Heikin-Ashi) 减少假信号
    - 止盈/止损由系统风控规则管理
    """

    def __init__(self, strategy_model):
        super().__init__(strategy_model)

        self.g_channel_length = int(self.params.get('g_channel_length', 7))
        self.g_channel_mult = float(self.params.get('g_channel_mult', 2.0))
        self.ninja_length = int(self.params.get('ninja_length', 10))
        self.max_positions = int(self.params.get('max_positions', 1))

        self.enable_ai_analysis = self.params.get('enable_ai_analysis', False)
        self.auto_optimize = self.params.get('auto_optimize', False)

        self.last_signal_time = None
        self.min_signal_interval_seconds = 60

    def _get_auto_parameters(self, df):
        bar_count = len(df)

        if bar_count <= 20:
            g_len, g_mult, n_len = 5, 2.0, 8
        elif bar_count <= 60:
            g_len, g_mult, n_len = 7, 2.0, 10
        elif bar_count <= 200:
            g_len, g_mult, n_len = 10, 2.0, 13
        elif bar_count <= 800:
            g_len, g_mult, n_len = 13, 2.2, 15
        elif bar_count <= 3200:
            g_len, g_mult, n_len = 15, 2.5, 20
        else:
            g_len, g_mult, n_len = 20, 2.5, 25

        return {'g_channel_length': g_len, 'g_channel_mult': g_mult, 'ninja_length': n_len}

    def analyze(self, df: pd.DataFrame, trader, current_positions: list, symbol: str) -> StrategySignal:
        auto_params = self._get_auto_parameters(df)
        g_len = auto_params['g_channel_length']
        g_mult = auto_params['g_channel_mult']
        n_len = auto_params['ninja_length']

        required = max(g_len * 2, n_len * 2)
        if len(df) < required:
            return StrategySignal(action='hold', reason='数据不足')

        now = datetime.now()
        if self.last_signal_time:
            time_since_last = (now - self.last_signal_time).total_seconds()
            if time_since_last < self.min_signal_interval_seconds:
                return StrategySignal(action='hold', reason='信号间隔过短')

        ha_df = heikin_ashi(df)
        ha_close = ha_df['close'].values

        ha_df_typed = pd.DataFrame({'close': ha_close})
        upper, lower = calculate_g_channel(ha_df_typed, g_len, g_mult)
        ninja = calculate_ninja(ha_df_typed, n_len)

        upper_current = upper.iloc[-1] if not upper.empty else 0
        lower_current = lower.iloc[-1] if not lower.empty else 0
        ninja_current = ninja.iloc[-1] if not ninja.empty else 0

        # 通道和 Ninja 基于 HA 价格计算，但突破判断使用原始收盘价（与 TradingView 一致）
        close_current = df['close'].iloc[-1]
        close_prev = df['close'].iloc[-2] if len(df) > 1 else close_current
        upper_prev = upper.iloc[-2] if len(upper) > 1 else upper_current
        lower_prev = lower.iloc[-2] if len(lower) > 1 else lower_current

        cross_above = close_prev <= upper_prev and close_current > upper_current and close_current > ninja_current
        cross_below = close_prev >= lower_prev and close_current < lower_current and close_current < ninja_current

        current_price = df['close'].iloc[-1]

        self.logger.info(f"[{symbol}] Close={close_current:.4f}, HA_Close={ha_close[-1]:.4f}, Upper={upper_current:.4f}, "
                       f"Lower={lower_current:.4f}, Ninja={ninja_current:.4f} | "
                       f"突破上轨={cross_above}, 跌破下轨={cross_below}")

        signal = 'hold'
        reason = ''

        if current_positions:
            for pos in current_positions:
                if pos.direction == 'long' and cross_below:
                    signal = 'close_long'
                    reason = f"跌破G-Channel下轨平多 (Close={close_current:.4f}, Lower={lower_current:.4f})"
                    break
                elif pos.direction == 'short' and cross_above:
                    signal = 'close_short'
                    reason = f"突破G-Channel上轨平空 (Close={close_current:.4f}, Upper={upper_current:.4f})"
                    break
        else:
            if len(current_positions) >= self.max_positions:
                return StrategySignal(action='hold', reason=f'已达最大持仓数({self.max_positions})')

            if cross_above:
                signal = 'buy'
                reason = (f"突破G-Channel上轨做多 (Close={close_current:.4f}, Upper={upper_current:.4f}, "
                         f"Ninja={ninja_current:.4f}, G=({g_len},{g_mult}), N={n_len})")

            elif cross_below:
                signal = 'sell'
                reason = (f"跌破G-Channel下轨做空 (Close={close_current:.4f}, Lower={lower_current:.4f}, "
                         f"Ninja={ninja_current:.4f}, G=({g_len},{g_mult}), N={n_len})")

        if signal != 'hold':
            self.last_signal_time = now

            self.logger.info(f"═══════════════════════════════════════════════════════════")
            self.logger.info(f"G-Ninja 策略信号 [{symbol}]: {signal} - {reason}")
            self.logger.info(f"  📊 原始 Close={close_current:.4f}, HA_Close={ha_close[-1]:.4f}")
            self.logger.info(f"  📊 Upper={upper_current:.4f}, Lower={lower_current:.4f}, Ninja={ninja_current:.4f}")
            self.logger.info(f"  💰 当前价格={current_price:.4f}")
            self.logger.info(f"  ⚙️  G=({g_len},{g_mult}), N={n_len}")
            self.logger.info(f"  🛡️  止盈/止损由系统风控规则管理")
            self.logger.info(f"═══════════════════════════════════════════════════════════")

            if self.enable_ai_analysis and signal in ['buy', 'sell']:
                ai_decision = self._ai_confirm_signal(signal, reason, df, symbol, current_price)
                if ai_decision:
                    return ai_decision

            return StrategySignal(action=signal, reason=reason)

        return StrategySignal(action='hold')

    def _ai_confirm_signal(self, signal, reason, df, symbol, current_price):
        try:
            from ai_analyzer import AIAnalyzer
            analyzer = AIAnalyzer()

            indicators_summary = f"""
            Symbol: {symbol}
            Price: {current_price}
            Technical Signal: {signal}
            Reason: {reason}
            """

            ai_result, ai_error = analyzer.analyze_with_context(
                symbol, 'OKX', "No Position", df, indicators_summary, timeout=45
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
