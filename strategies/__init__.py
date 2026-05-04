from .base import BaseStrategy, StrategySignal
from .high_win_rate import HighWinRateStrategy
from .mean_reversion import MeanReversionStrategy
from .ml_kernel_regression import MLKernelRegressionStrategy
from .ema_trailing_stop_strategy import EMATrailingStopStrategy
from .smi_strategy import SMIMomentumStrategy
from .g_ninja_strategy import GChannelNinjaStrategy

STRATEGY_MAP = {
    'HIGH_WIN_RATE': HighWinRateStrategy,
    'MEAN_REVERSION': MeanReversionStrategy,
    'ML_KERNEL_REGRESSION': MLKernelRegressionStrategy,
    'EMA_TRAILING_STOP': EMATrailingStopStrategy,
    'SMI_MOMENTUM': SMIMomentumStrategy,
    'G_CHANNEL_NINJA': GChannelNinjaStrategy
}
