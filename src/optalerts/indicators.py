from __future__ import annotations

import numpy as np
import pandas as pd


def ema(close: pd.Series, period: int) -> pd.Series:
    return close.ewm(span=period, adjust=False).mean()


def bollinger(close: pd.Series, period: int = 20, num_std: float = 2.0) -> pd.DataFrame:
    """Bollinger Bands: SMA(period) +/- num_std * population stddev."""
    mid = close.rolling(period).mean()
    sd = close.rolling(period).std(ddof=0)
    return pd.DataFrame({"lower": mid - num_std * sd, "mid": mid, "upper": mid + num_std * sd})


def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    """Wilder's RSI."""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss
    out = 100 - 100 / (1 + rs)
    # No losses at all in the window -> RSI 100
    return out.where(avg_loss != 0, 100.0).where(avg_gain.notna())


def supertrend(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 10, multiplier: float = 3.0) -> pd.DataFrame:
    """Supertrend (ATR trailing stop). Returns `line` and `direction` (+1 uptrend, -1 downtrend).

    In an uptrend the line sits below price and only ever rises; in a downtrend it sits above and only
    falls. Direction flips when the close crosses the line. NaN until ATR has `period` bars.
    """
    hl2 = ((high + low) / 2).to_numpy(dtype=float)
    prev_close = close.shift(1)
    tr = pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1 / period, adjust=False, min_periods=period).mean().to_numpy(dtype=float)
    c = close.to_numpy(dtype=float)
    upper_basic, lower_basic = hl2 + multiplier * atr, hl2 - multiplier * atr

    n = len(c)
    final_upper = np.full(n, np.nan)
    final_lower = np.full(n, np.nan)
    direction = np.full(n, np.nan)
    line = np.full(n, np.nan)
    started = False
    for i in range(n):
        if np.isnan(atr[i]):
            continue
        if not started:
            final_upper[i], final_lower[i] = upper_basic[i], lower_basic[i]
            direction[i] = 1.0 if c[i] >= hl2[i] else -1.0
            started = True
        else:
            final_upper[i] = upper_basic[i] if (upper_basic[i] < final_upper[i - 1] or c[i - 1] > final_upper[i - 1]) else final_upper[i - 1]
            final_lower[i] = lower_basic[i] if (lower_basic[i] > final_lower[i - 1] or c[i - 1] < final_lower[i - 1]) else final_lower[i - 1]
            if direction[i - 1] == 1.0:
                direction[i] = -1.0 if c[i] < final_lower[i] else 1.0
            else:
                direction[i] = 1.0 if c[i] > final_upper[i] else -1.0
        line[i] = final_lower[i] if direction[i] == 1.0 else final_upper[i]
    return pd.DataFrame({"line": line, "direction": direction}, index=close.index)
