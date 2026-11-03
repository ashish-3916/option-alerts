"""Bollinger Band + RSI mean-reversion, with optional Supertrend and confirmation-candle filters.

Setup candle (found by `evaluate`, on the strategy timeframe, e.g. 5-minute):
  PE setup: closes above the upper band and RSI > rsi_overbought   (overbought)
  CE setup: closes below the lower band and RSI < rsi_oversold     (oversold)
  Only the FIRST candle of a run counts, so a sustained move outside the band does not re-alert.

Supertrend filter (cfg.supertrend): trade WITH the prevailing trend, i.e. buy the dip only in an uptrend
and fade the rally only in a downtrend. The trend is read on the candle BEFORE the setup candle, because
the extreme candle itself usually flips Supertrend and would veto almost every signal.

Confirmation candle (cfg.confirm_candle, off by default; `confirm`): after the setup candle CLOSES, the first
candle of cfg.confirm_minutes (e.g. 1-minute) must be red (close < open) for a PE, green (close > open) for a CE.
The alert then fires on that candle's close. A wrong-coloured candle drops the setup, it does not keep waiting.
With confirmation off, the setup itself is the signal.

Both filters can only remove signals, never add them. When confirmation is on the caller must run
`confirm()` on the setup that `evaluate()` returns, evaluate() does not wait for it by itself.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Optional

import pandas as pd

from .config import Config
from .indicators import bollinger, rsi, supertrend
from .strategy_st2 import dual_states


@dataclass
class Signal:
    side: str  # "BUY_CE" or "BUY_PE"
    time: datetime
    spot: float                       # close of the candle the signal fires on (the confirmation candle once confirmed)
    bb_lower: float                   # bands on the setup candle
    bb_mid: float
    bb_upper: float
    rsi: float                        # RSI on the SETUP candle, the one that triggered it
    trend: Optional[int] = None       # +1 up / -1 down, read on the candle before the setup (None = filter off)
    st_line: Optional[float] = None   # Supertrend line on the signal candle
    candle_high: Optional[float] = None  # highest high of the pattern (setup, plus confirmation once confirmed): stop basis
    candle_low: Optional[float] = None   # lowest low of the pattern
    confirmed: bool = False           # fired on a confirmation candle


def evaluate(candles: pd.DataFrame, candle_time: datetime, cfg: Config) -> Optional[Signal]:
    """Find a setup on the candle that just closed. `candles` has columns high, low, close, oldest first.
    With cfg.confirm_candle on, the result is a setup still waiting for `confirm()`."""
    closes, highs, lows = candles["close"], candles["high"], candles["low"]
    # Enough bars for the bands, RSI and Supertrend to settle, plus one for the "first candle" check.
    pair = cfg.filter_dual if cfg.supertrend else None
    if len(closes) < max(cfg.bb_period, cfg.rsi_period, cfg.st_period, *((pair[0], pair[2]) if pair else ())) * 2:
        return None

    bb = bollinger(closes, cfg.bb_period, cfg.bb_std)
    r = rsi(closes, cfg.rsi_period)
    below = (closes < bb["lower"]) & (r < cfg.rsi_oversold)
    above = (closes > bb["upper"]) & (r > cfg.rsi_overbought)

    if below.iloc[-1] and not below.iloc[-2]:
        side = "BUY_CE"
    elif above.iloc[-1] and not above.iloc[-2]:
        side = "BUY_PE"
    else:
        return None

    trend = st_line = None
    if pair:
        # both Supertrends of the pair must point the trade's way on the candle before the setup (a disagreement blocks it)
        d = dual_states(highs, lows, closes, cfg, "st2", params=pair)
        prior = int(d["state"].iloc[-2])
        if prior != (1 if side == "BUY_CE" else -1):
            return None
        trend, st_line = prior, float(d["slow_line"].iloc[-1])
    elif cfg.supertrend:
        st = supertrend(highs, lows, closes, cfg.st_period, cfg.st_mult)
        prior = st["direction"].iloc[-2]  # the candle before the setup candle
        if pd.isna(prior):
            return None  # trend not established yet
        if prior != (1.0 if side == "BUY_CE" else -1.0):
            return None  # signal fights the trend
        trend, st_line = int(prior), float(st["line"].iloc[-1])

    return Signal(
        side, candle_time, float(closes.iloc[-1]),
        float(bb["lower"].iloc[-1]), float(bb["mid"].iloc[-1]), float(bb["upper"].iloc[-1]),
        float(r.iloc[-1]), trend, st_line,
        candle_high=float(highs.iloc[-1]), candle_low=float(lows.iloc[-1]),
    )


def confirm(setup: Signal, open_: float, high: float, low: float, close: float) -> Optional[Signal]:
    """Check the first candle after the setup. Green confirms a CE, red confirms a PE, anything else
    (including a doji) drops the setup. The confirmed signal enters at this candle's close, and its stop
    basis covers the extremes of BOTH candles."""
    colour_ok = close > open_ if setup.side == "BUY_CE" else close < open_
    if not colour_ok:
        return None
    return replace(
        setup, spot=float(close), confirmed=True,
        candle_high=max(setup.candle_high, float(high)), candle_low=min(setup.candle_low, float(low)),
    )
