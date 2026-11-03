"""Suggested stop-loss and target for a signal. Suggestions only; nothing here places an order.

Index levels follow the strategy's own logic (mean reversion):
  target = middle Bollinger Band (the "mean" the move is expected to revert to)
  stop   = just beyond the signal candle's extreme, with a buffer of
           sl_buffer * (half the band width), so it scales with current volatility

Option-premium levels are an ESTIMATE: premium moves by `option_delta` rupees per index point
(0.5 is typical for an ATM option). Gamma, theta and IV changes are ignored, so real option
prices will differ, especially on expiry day.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .config import Config

TICK = 0.05  # option price tick on NSE/BSE


@dataclass
class Levels:
    stop_spot: float
    target_spot: float
    risk_reward: Optional[float]
    stop_premium: Optional[float]
    target_premium: Optional[float]


def _tick(x: float, tick: float = TICK) -> float:
    return round(round(x / tick) * tick, 2)


def compute_levels(
    side: str,
    spot: float,
    candle_high: float,
    candle_low: float,
    bb_lower: float,
    bb_mid: float,
    bb_upper: float,
    premium: Optional[float],
    cfg: Config,
    tick: float = TICK,
) -> Levels:
    buffer = cfg.sl_buffer * (bb_upper - bb_lower) / 2
    if side == "BUY_CE":
        stop = candle_low - buffer
        risk = spot - stop
        reward = bb_mid - spot
    else:  # BUY_PE
        stop = candle_high + buffer
        risk = stop - spot
        reward = spot - bb_mid

    rr = round(reward / risk, 2) if risk > 0 else None

    stop_prem = target_prem = None
    if premium is not None:
        target_prem = _tick(premium + cfg.option_delta * reward, tick)
        stop_prem = _tick(max(premium - cfg.option_delta * risk, tick), tick)

    return Levels(round(stop, 2), round(bb_mid, 2), rr, stop_prem, target_prem)
