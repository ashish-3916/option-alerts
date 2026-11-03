from datetime import date, datetime

import pandas as pd

from optalerts.candles import CandleBuilder, bucket_start
from optalerts.config import Config
from optalerts.indicators import bollinger, ema, rsi
from optalerts.instruments import atm_strike, pick_option
from optalerts.strategy import evaluate


def frame(closes):
    """Candle frame for evaluate(): high/low a hair either side of the close."""
    c = pd.Series(closes, dtype=float).reset_index(drop=True)
    return pd.DataFrame({"high": c + 0.2, "low": c - 0.2, "close": c})


def cfg(**kw):
    base = dict(
        api_key="", api_secret="", telegram_bot_token="", telegram_chat_id="",
        desktop_notify=False, supertrend=False, underlyings=("NIFTY",), candle_minutes=5, bb_period=10, bb_std=2.0,
        rsi_period=5, rsi_oversold=30, rsi_overbought=70, confirm_minutes=5,
    )
    base.update(kw)
    return Config(**base)


def test_bucket_start():
    assert bucket_start(datetime(2026, 11, 3, 9, 17, 42), 5) == datetime(2026, 11, 3, 9, 15)
    assert bucket_start(datetime(2026, 11, 3, 9, 15, 0), 5) == datetime(2026, 11, 3, 9, 15)


def test_candle_builder_closes_on_new_bucket():
    b = CandleBuilder(5)
    assert b.on_tick(datetime(2026, 11, 3, 9, 15, 1), 100, 1000) is None
    assert b.on_tick(datetime(2026, 11, 3, 9, 16, 0), 105, 1010) is None
    assert b.on_tick(datetime(2026, 11, 3, 9, 19, 59), 98, 1030) is None
    closed = b.on_tick(datetime(2026, 11, 3, 9, 20, 0), 99, 1040)
    assert (closed.open, closed.high, closed.low, closed.close) == (100, 105, 98, 98)
    assert closed.volume == 30
    assert b.current.open == 99


def test_candle_builder_ignores_late_tick():
    b = CandleBuilder(5)
    b.on_tick(datetime(2026, 11, 3, 9, 20), 100)
    assert b.on_tick(datetime(2026, 11, 3, 9, 16), 50) is None
    assert b.current.low == 100


def test_rsi_all_up_is_100():
    assert rsi(pd.Series(range(1, 30)), 14).iloc[-1] == 100


def test_ema_constant():
    assert ema(pd.Series([5.0] * 20), 9).iloc[-1] == 5.0


def test_bollinger_constant_series_has_zero_width():
    bb = bollinger(pd.Series([10.0] * 15), 10, 2.0)
    assert bb["upper"].iloc[-1] == bb["lower"].iloc[-1] == bb["mid"].iloc[-1] == 10.0


def test_bollinger_bands_known_values():
    s = pd.Series([1.0, 2.0, 3.0, 4.0, 5.0])
    bb = bollinger(s, 5, 2.0)
    # mean 3, population std sqrt(2)
    assert abs(bb["upper"].iloc[-1] - (3 + 2 * 2 ** 0.5)) < 1e-9
    assert abs(bb["lower"].iloc[-1] - (3 - 2 * 2 ** 0.5)) < 1e-9


def _flat_then(move):
    return pd.Series([100.0, 100.5] * 10 + move)


def test_drop_below_lower_band_with_low_rsi_gives_buy_ce():
    closes = _flat_then([95.0, 88.0])
    t = datetime(2026, 11, 3, 10, 0)
    sigs = [evaluate(frame(closes.iloc[:n]), t, cfg()) for n in range(20, len(closes) + 1)]
    fired = [x for x in sigs if x]
    assert len(fired) == 1 and fired[0].side == "BUY_CE"


def test_spike_above_upper_band_with_high_rsi_gives_buy_pe():
    closes = _flat_then([105.0, 112.0])
    t = datetime(2026, 11, 3, 10, 0)
    fired = [x for n in range(20, len(closes) + 1) if (x := evaluate(frame(closes.iloc[:n]), t, cfg()))]
    assert len(fired) == 1 and fired[0].side == "BUY_PE"


def test_no_repeat_signal_while_staying_outside_band():
    closes = _flat_then([95.0, 88.0, 80.0, 72.0, 65.0])
    t = datetime(2026, 11, 3, 10, 0)
    fired = [x for n in range(20, len(closes) + 1) if (x := evaluate(frame(closes.iloc[:n]), t, cfg()))]
    assert len(fired) == 1


def test_quiet_market_no_signal():
    closes = pd.Series([100.0, 100.5] * 15)
    assert evaluate(frame(closes), datetime.now(), cfg()) is None


def test_no_signal_when_too_few_bars():
    assert evaluate(frame([1.0, 2.0, 3.0]), datetime.now(), cfg()) is None


def test_atm_and_pick_option():
    assert atm_strike(24526, 50) == 24550
    opts = pd.DataFrame([
        {"tradingsymbol": "NIFTY26NOV24550CE", "expiry": date(2026, 11, 10), "strike": 24550, "instrument_type": "CE"},
        {"tradingsymbol": "NIFTY26NOV24550PE", "expiry": date(2026, 11, 10), "strike": 24550, "instrument_type": "PE"},
        {"tradingsymbol": "NIFTY26NOV24550CE2", "expiry": date(2026, 11, 17), "strike": 24550, "instrument_type": "CE"},
    ])
    got = pick_option(opts, 24526, "BUY_CE", 50, today=date(2026, 11, 3))
    assert got["tradingsymbol"] == "NIFTY26NOV24550CE"
    got = pick_option(opts, 24526, "BUY_PE", 50, today=date(2026, 11, 3))
    assert got["tradingsymbol"] == "NIFTY26NOV24550PE"
