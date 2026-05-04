"""
技术指标计算函数
"""
import pandas as pd
import numpy as np


def calculate_ema(df, period):
    """
    计算指数移动平均线 (EMA)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: EMA 周期
    :return: EMA 序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    return close.ewm(span=period, adjust=False).mean()


def calculate_sma(df, period):
    """
    计算简单移动平均线 (SMA)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: SMA 周期
    :return: SMA 序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    return close.rolling(window=period).mean()


def calculate_ma(df, period=20):
    """
    计算移动平均线 (MA)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: MA 周期，默认 20
    :return: MA 序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    return close.rolling(window=period).mean()


def calculate_rsi(df, period=14):
    """
    计算相对强弱指标 (RSI)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: RSI 周期，默认 14
    :return: RSI 序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    delta = close.diff()
    
    gain = (delta.where(delta > 0, 0)).rolling(window=period).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(window=period).mean()
    
    rs = gain / loss
    rsi = 100 - (100 / (1 + rs))
    
    return rsi


def calculate_atr(df, period=14):
    """
    计算平均真实波动幅度 (ATR)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: ATR 周期，默认 14
    :return: ATR 序列
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算真实波动幅度 (TR)
    tr1 = high - low
    tr2 = abs(high - close.shift())
    tr3 = abs(low - close.shift())
    
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    
    # 计算 ATR
    atr = tr.rolling(window=period).mean()
    
    return atr


def calculate_adx(df, period=14):
    """
    计算平均趋向指标 (ADX)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: ADX 周期，默认 14
    :return: (ADX, +DI, -DI) 元组
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算 +DM 和 -DM
    plus_dm = high.diff()
    minus_dm = -low.diff()
    
    plus_dm = plus_dm.where((plus_dm > minus_dm) & (plus_dm > 0), 0)
    minus_dm = minus_dm.where((minus_dm > plus_dm) & (minus_dm > 0), 0)
    
    # 计算 TR
    tr1 = high - low
    tr2 = abs(high - close.shift())
    tr3 = abs(low - close.shift())
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    
    # 计算平滑的 TR、+DM、-DM
    atr = tr.rolling(window=period).mean()
    plus_di = 100 * (plus_dm.rolling(window=period).mean() / atr)
    minus_di = 100 * (minus_dm.rolling(window=period).mean() / atr)
    
    # 计算 DX 和 ADX
    dx = 100 * abs(plus_di - minus_di) / (plus_di + minus_di)
    adx = dx.rolling(window=period).mean()
    
    return adx, plus_di, minus_di


def calculate_boll(df, period=20, std_dev=2):
    """
    计算布林带 (Bollinger Bands)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: 周期，默认 20
    :param std_dev: 标准差倍数，默认 2
    :return: (上轨，下轨) 元组
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算中轨（SMA）
    middle = close.rolling(window=period).mean()
    
    # 计算标准差
    std = close.rolling(window=period).std()
    
    # 计算上轨和下轨
    upper = middle + (std * std_dev)
    lower = middle - (std * std_dev)
    
    return upper, lower


def calculate_macd(df, fast_period=12, slow_period=26, signal_period=9):
    """
    计算 MACD 指标
    :param df: 包含 OHLC 数据的 DataFrame
    :param fast_period: 快线周期，默认 12
    :param slow_period: 慢线周期，默认 26
    :param signal_period: 信号线周期，默认 9
    :return: (MACD 线，信号线，柱状图) 元组
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算快线和慢线 EMA
    ema_fast = close.ewm(span=fast_period, adjust=False).mean()
    ema_slow = close.ewm(span=slow_period, adjust=False).mean()
    
    # 计算 MACD 线
    macd_line = ema_fast - ema_slow
    
    # 计算信号线
    signal_line = macd_line.ewm(span=signal_period, adjust=False).mean()
    
    # 计算柱状图
    histogram = macd_line - signal_line
    
    return macd_line, signal_line, histogram


def calculate_kdj(df, n=9, m1=3, m2=3):
    """
    计算 KDJ 指标
    :param df: 包含 OHLC 数据的 DataFrame
    :param n: RSV 计算周期，默认 9
    :param m1: K 值周期，默认 3
    :param m2: D 值周期，默认 3
    :return: (K, D, J) 元组
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算 RSV
    lowest_low = low.rolling(window=n).min()
    highest_high = high.rolling(window=n).max()
    
    rsv = 100 * (close - lowest_low) / (highest_high - lowest_low)
    
    # 计算 K、D、J
    k = rsv.ewm(span=m1, adjust=False).mean()
    d = k.ewm(span=m2, adjust=False).mean()
    j = 3 * k - 2 * d
    
    return k, d, j


def calculate_wr(df, period=14):
    """
    计算威廉指标 (Williams %R)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: 周期，默认 14
    :return: WR 序列
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    highest_high = high.rolling(window=period).max()
    lowest_low = low.rolling(window=period).min()
    
    wr = -100 * (highest_high - close) / (highest_high - lowest_low)
    
    return wr


def calculate_cci(df, period=14):
    """
    计算顺势指标 (CCI)
    :param df: 包含 OHLC 数据的 DataFrame
    :param period: 周期，默认 14
    :return: CCI 序列
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    # 计算典型价格
    tp = (high + low + close) / 3
    
    # 计算 CCI
    cci = (tp - tp.rolling(window=period).mean()) / (0.015 * tp.rolling(window=period).std())
    
    return cci


def calculate_stoch(df, k_period=14, d_period=3):
    """
    计算随机指标 (Stochastic Oscillator)
    :param df: 包含 OHLC 数据的 DataFrame
    :param k_period: K 值周期，默认 14
    :param d_period: D 值周期，默认 3
    :return: (%K, %D) 元组
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    
    lowest_low = low.rolling(window=k_period).min()
    highest_high = high.rolling(window=k_period).max()
    
    k = 100 * (close - lowest_low) / (highest_high - lowest_low)
    d = k.rolling(window=d_period).mean()
    
    return k, d


def calculate_obv(df):
    """
    计算能量潮指标 (On-Balance Volume)
    :param df: 包含 OHLC 和 volume 数据的 DataFrame
    :return: OBV 序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    volume = df['volume'] if 'volume' in df.columns else df['Volume']
    
    direction = np.sign(close.diff())
    obv = (volume * direction).cumsum()
    
    return obv


def calculate_vwap(df):
    """
    计算成交量加权平均价格 (VWAP)
    :param df: 包含 OHLC 和 volume 数据的 DataFrame
    :return: VWAP 序列
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']
    volume = df['volume'] if 'volume' in df.columns else df['Volume']

    typical_price = (high + low + close) / 3
    vwap = (typical_price * volume).cumsum() / volume.cumsum()

    return vwap


def calculate_smi(df, k_period=5, smooth_period=3, signal_period=3):
    """
    计算Stochastic Momentum Index (SMI) 指标
    :param df: 包含 OHLC 数据的 DataFrame
    :param k_period: K 周期 ( Stochastic 计算周期)
    :param smooth_period: 平滑周期 (双重EMA平滑)
    :param signal_period: 信号线周期
    :return: (SMI 线, 信号线, 历史变动) 元组
    """
    high = df['high'] if 'high' in df.columns else df['High']
    low = df['low'] if 'low' in df.columns else df['Low']
    close = df['close'] if 'close' in df.columns else df['Close']

    hh = high.rolling(window=k_period).max()
    ll = low.rolling(window=k_period).min()

    mid = (hh + ll) / 2.0
    diff = close - mid
    hl_range = hh - ll

    s_diff = diff.ewm(span=smooth_period, adjust=False).mean()
    s_diff = s_diff.ewm(span=smooth_period, adjust=False).mean()
    s_range = hl_range.ewm(span=smooth_period, adjust=False).mean()
    s_range = s_range.ewm(span=smooth_period, adjust=False).mean()

    smi = 100.0 * s_diff / (0.5 * s_range)
    smi = smi.fillna(0)

    signal = smi.ewm(span=signal_period, adjust=False).mean()
    hist = smi - signal

    return smi, signal, hist


def calculate_g_channel(df, length=7, mult=1.0):
    """
    计算G-Channel Trend Detection指标
    :param df: 包含OHLC数据的DataFrame
    :param length: EMA和标准差周期
    :param mult: 标准差倍数
    :return: (上轨, 下轨) 元组
    """
    close = df['close'] if 'close' in df.columns else df['Close']

    ema_val = close.ewm(span=length, adjust=False).mean()
    std_val = close.rolling(window=length).std()

    upper = ema_val + (mult * std_val)
    lower = ema_val - (mult * std_val)

    return upper, lower


def calculate_ninja(df, length=10):
    """
    计算Ninja Indicator (SMA)
    :param df: 包含OHLC数据的DataFrame
    :param length: SMA周期
    :return: Ninja值序列
    """
    close = df['close'] if 'close' in df.columns else df['Close']
    return close.rolling(window=length).mean()
