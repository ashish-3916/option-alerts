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
from typing import Callable, List, Optional, Tuple

import pandas as pd

from .config import Config, dual_params
from .indicators import supertrend

CE, PE, FLAT = 1, -1, 0


@dataclass
class DualState:
    state: int                 # +1 both green, -1 both red, 0 they disagree (or are still warming up)
    fast_line: Optional[float]
    slow_line: Optional[float]


def dual_states(highs: pd.Series, lows: pd.Series, closes: pd.Series, cfg: Config, strategy: str = "st2", params=None) -> pd.DataFrame:
    """Per candle: fast_dir, slow_dir, fast_line, slow_line and the combined state. Causal: a candle's state never
    depends on later candles, so the whole history can be computed at once (backtest) or just its tail (live)."""
    # strategy 3 is the same rules on faster settings; Strategy 1's trend filter passes its own pair as `params`
    fast_period, fast_mult, slow_period, slow_mult = params or dual_params(cfg, strategy)
    fast = supertrend(highs, lows, closes, fast_period, fast_mult)
    slow = supertrend(highs, lows, closes, slow_period, slow_mult)
    both_up = (fast["direction"] == 1) & (slow["direction"] == 1)
    both_down = (fast["direction"] == -1) & (slow["direction"] == -1)
    state = pd.Series(0, index=closes.index)   # NaN directions (warm-up) compare False, so they stay 0
    state[both_up] = CE
    state[both_down] = PE
    return pd.DataFrame({
        "fast_dir": fast["direction"], "slow_dir": slow["direction"],
        "fast_line": fast["line"], "slow_line": slow["line"], "state": state,
    })


def warmup_candles(cfg: Config, strategy: str = "st2") -> int:
    params = dual_params(cfg, strategy)
    return max(params[0], params[2]) * 3


def latest(candles: pd.DataFrame, cfg: Config, strategy: str = "st2") -> Optional[DualState]:
    """The state on the candle that just closed, or None until there are enough candles to trust it."""
    if len(candles) < warmup_candles(cfg, strategy):
        return None
    d = dual_states(candles["high"], candles["low"], candles["close"], cfg, strategy).iloc[-1]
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


def dual_events(states: List[int], first: int, allow_entry: Callable[[int], bool], end: Optional[int] = None) -> Tuple[List[Tuple[int, str, int, int]], int]:
    """Replay the rules over the candles `first`.. of one session (a position never carries over a day, so it starts flat; the
    candle before `first` only supplies the previous state). `allow_entry(i)` says whether a new position may open on candle i.
    Returns ([(candle index, action, old position, new position)], position still open after the last candle). This is the same
    step the live engine takes on each closed candle, used to work out what happened while the engine was not running."""
    events: List[Tuple[int, str, int, int]] = []
    position = FLAT
    prev = states[first - 1] if first > 0 else FLAT
    for i in range(first, len(states) if end is None else end):   # `end`: one past the session's last candle (several days can be replayed)
        action, new_pos = step(position, prev, states[i])
        if action and "ENTER" in action and not allow_entry(i):
            action, new_pos = ("EXIT" if action.startswith("EXIT") else None), FLAT
        if action:
            events.append((i, action, position, new_pos))
        position, prev = new_pos, states[i]
    return events, position
