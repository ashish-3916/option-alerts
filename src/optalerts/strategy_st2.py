"""Strategy 2: two Supertrends on the same candles. Suggestions only; nothing here places an order.

  both Supertrends GREEN (uptrend)   -> hold a CE   (state +1)
  both Supertrends RED (downtrend)   -> hold a PE   (state -1)
  they disagree                      -> hold nothing (state 0): exit what is open, open nothing

A position is opened on the close of the candle where the state turns +1 or -1, and closed on the close of the first
candle whose state is no longer the one the position was opened in. Only a CHANGE of state opens a position, so
starting the app while the market is already green or red does not open one mid-trend.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd

from .config import Config
from .indicators import supertrend

CE, PE, FLAT = 1, -1, 0


@dataclass
class DualState:
    state: int                 # +1 both green, -1 both red, 0 they disagree (or are still warming up)
    fast_line: Optional[float]
    slow_line: Optional[float]


def dual_states(highs: pd.Series, lows: pd.Series, closes: pd.Series, cfg: Config) -> pd.DataFrame:
    """Per candle: fast_dir, slow_dir, fast_line, slow_line and the combined state. Causal: a candle's state never
    depends on later candles, so the whole history can be computed at once (backtest) or just its tail (live)."""
    fast = supertrend(highs, lows, closes, cfg.st2_period, cfg.st2_fast_mult)
    slow = supertrend(highs, lows, closes, cfg.st2_period, cfg.st2_slow_mult)
    both_up = (fast["direction"] == 1) & (slow["direction"] == 1)
    both_down = (fast["direction"] == -1) & (slow["direction"] == -1)
    state = pd.Series(0, index=closes.index)   # NaN directions (warm-up) compare False, so they stay 0
    state[both_up] = CE
    state[both_down] = PE
    return pd.DataFrame({
        "fast_dir": fast["direction"], "slow_dir": slow["direction"],
        "fast_line": fast["line"], "slow_line": slow["line"], "state": state,
    })


def latest(candles: pd.DataFrame, cfg: Config) -> Optional[DualState]:
    """The state on the candle that just closed, or None until there are enough candles to trust it."""
    if len(candles) < cfg.st2_period * 3:
        return None
    d = dual_states(candles["high"], candles["low"], candles["close"], cfg).iloc[-1]
    return DualState(int(d["state"]), _f(d["fast_line"]), _f(d["slow_line"]))


def _f(x) -> Optional[float]:
    return None if pd.isna(x) else float(x)


def step(position: int, prev_state: int, state: int):
    """One candle of the rules. Returns (action, new_position) where action is one of
    None, "EXIT", "ENTER" or "EXIT+ENTER" (a straight flip from green to red or back)."""
    action = None
    if position != FLAT and state != position:
        action, position = "EXIT", FLAT
    if position == FLAT and state != FLAT and state != prev_state:
        action = "EXIT+ENTER" if action == "EXIT" else "ENTER"
        position = state
    return action, position
