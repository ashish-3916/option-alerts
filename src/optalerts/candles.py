"""Aggregate live ticks into fixed-interval candles."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional


@dataclass
class Candle:
    start: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def bucket_start(ts: datetime, minutes: int) -> datetime:
    """Floor ts to the candle boundary. NSE opens 09:15, so 5-min buckets align naturally."""
    total = ts.hour * 60 + ts.minute
    floored = total - (total % minutes)
    return ts.replace(hour=floored // 60, minute=floored % 60, second=0, microsecond=0)


class CandleBuilder:
    """Feed ticks in; get a closed Candle back when a new bucket begins."""

    def __init__(self, minutes: int):
        self.minutes = minutes
        self.current: Optional[Candle] = None
        self._last_cum_volume: Optional[float] = None

    def flush(self, ts: datetime) -> Optional[Candle]:
        """Close the forming candle if `ts` is past its end, without starting a new one. Used for the first tick after
        the market closes: it finishes the last candle of the day but must not begin a candle of stale prices."""
        if self.current is not None and bucket_start(ts, self.minutes) > self.current.start:
            closed, self.current = self.current, None
            return closed
        return None

    def on_tick(self, ts: datetime, price: float, cum_volume: Optional[float] = None) -> Optional[Candle]:
        start = bucket_start(ts, self.minutes)
        vol_delta = 0.0
        if cum_volume is not None:
            if self._last_cum_volume is not None:
                vol_delta = max(cum_volume - self._last_cum_volume, 0.0)
            self._last_cum_volume = cum_volume

        if self.current is None:
            self.current = Candle(start, price, price, price, price, vol_delta)
            return None

        if start == self.current.start:
            c = self.current
            c.high = max(c.high, price)
            c.low = min(c.low, price)
            c.close = price
            c.volume += vol_delta
            return None

        if start < self.current.start:
            return None  # late/out-of-order tick, ignore

        closed = self.current
        self.current = Candle(start, price, price, price, price, vol_delta)
        return closed
