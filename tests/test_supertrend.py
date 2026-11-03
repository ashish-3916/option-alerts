from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from optalerts import backtest as bt
from optalerts import strategy
from optalerts.indicators import supertrend
from optalerts.strategy import evaluate
from tests.test_core import cfg, frame


# ---------------------------------------------------------------- the indicator
def trending(n, step, start=100.0):
    c = pd.Series([start + step * i for i in range(n)], dtype=float)
    return c + 1, c - 1, c


def test_uptrend_line_sits_below_price_and_only_rises():
    h, l, c = trending(60, +1.0)
    st = supertrend(h, l, c, 10, 3.0)
    assert st["direction"].iloc[:9].isna().all() and st["direction"].iloc[9:].notna().all()   # ATR warm-up = period
    assert (st["direction"].dropna() == 1).all()
    assert (st["line"].iloc[9:] < c.iloc[9:]).all()
    assert st["line"].iloc[9:].is_monotonic_increasing


def test_downtrend_line_sits_above_price_and_only_falls():
    h, l, c = trending(60, -1.0, start=200.0)
    st = supertrend(h, l, c, 10, 3.0)
    # it starts with an "up" bias and flips only once price has crossed its line (candle 16 here)
    assert st["direction"].iloc[9] == 1 and st["direction"].iloc[16] == -1
    assert (st["direction"].iloc[16:] == -1).all()
    assert (st["line"].iloc[16:] > c.iloc[16:]).all()
    assert st["line"].iloc[16:].is_monotonic_decreasing


def test_crash_flips_uptrend_to_downtrend():
    h, l, c = trending(40, +1.0)
    crash = pd.Series([c.iloc[-1] - 15 * k for k in range(1, 8)], dtype=float)
    c2 = pd.concat([c, crash], ignore_index=True)
    st = supertrend(c2 + 1, c2 - 1, c2, 10, 3.0)
    assert st["direction"].iloc[39] == 1 and st["direction"].iloc[-1] == -1
    assert st["line"].iloc[-1] > c2.iloc[-1]                      # flipped: the line is now above price


# ---------------------------------------------------------------- the filter in the strategy
def quiet_then(move):
    return [100.0, 100.5] * 10 + move


def patched_supertrend(monkeypatch, prior):
    """Force the Supertrend reading on the candle BEFORE the signal candle."""
    def fake(high, low, close, period, mult):
        d = pd.Series([1.0] * len(close), index=close.index)
        d.iloc[-2] = prior
        return pd.DataFrame({"line": close - 1.0, "direction": d})
    monkeypatch.setattr(strategy, "supertrend", fake)


T = datetime(2026, 11, 3, 10, 0)


@pytest.mark.parametrize("prior,expected", [(1.0, "BUY_CE"), (-1.0, None), (float("nan"), None)])
def test_buy_the_dip_needs_an_uptrend(monkeypatch, prior, expected):
    patched_supertrend(monkeypatch, prior)
    sig = evaluate(frame(quiet_then([95.0])), T, cfg(supertrend=True))
    assert (sig.side if sig else None) == expected
    if sig:
        assert sig.trend == 1 and sig.st_line is not None


@pytest.mark.parametrize("prior,expected", [(-1.0, "BUY_PE"), (1.0, None)])
def test_fading_a_rally_needs_a_downtrend(monkeypatch, prior, expected):
    patched_supertrend(monkeypatch, prior)
    sig = evaluate(frame(quiet_then([105.0])), T, cfg(supertrend=True))
    assert (sig.side if sig else None) == expected
    if sig:
        assert sig.trend == -1


def test_filter_off_ignores_trend_and_reports_none(monkeypatch):
    patched_supertrend(monkeypatch, -1.0)                          # would veto a CE if the filter were on
    sig = evaluate(frame(quiet_then([95.0])), T, cfg(supertrend=False))
    assert sig.side == "BUY_CE" and sig.trend is None and sig.st_line is None


def test_filter_only_ever_removes_signals():
    closes = quiet_then([95.0, 94.0, 100.0, 100.5, 105.0, 112.0, 100.0, 99.0, 90.0, 85.0])
    for n in range(20, len(closes) + 1):
        f = frame(closes[:n])
        with_filter = evaluate(f, T, cfg(supertrend=True))
        without = evaluate(f, T, cfg(supertrend=False))
        if with_filter is not None:
            assert without is not None and with_filter.side == without.side


# ---------------------------------------------------------------- end-to-end comparison run
IST = timezone(timedelta(hours=5, minutes=30))


class FakeKite:
    """Just enough of KiteConnect for backtest.run(): one index, a small option chain, flat option prices."""

    def __init__(self, index_rows, times):
        self.index_rows = index_rows
        self.times = times

    def instruments(self, exchange):
        if exchange == "NSE":
            return [{"tradingsymbol": "NIFTY 50", "segment": "INDICES", "instrument_token": 1}]
        rows = []
        for strike in (50, 100, 150):
            for typ in ("CE", "PE"):
                rows.append({"name": "NIFTY", "instrument_type": typ, "strike": float(strike), "expiry": date(2026, 11, 10),
                             "lot_size": 65, "tradingsymbol": f"NIFTY{strike}{typ}", "instrument_token": 1000 + strike + (1 if typ == "PE" else 0)})
        return rows

    def historical_data(self, token, frm, to, interval):
        if token == 1:
            return self.index_rows
        return [{"date": t, "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": 0} for t in self.times]


def fake_market():
    """Two quiet weeks of candles, then a sharp drop on the last day with room afterwards."""
    times, rows = [], []
    day0 = datetime(2026, 10, 28, 9, 15, tzinfo=IST)
    for d in range(7):
        for k in range(75):
            t = day0 + timedelta(days=d, minutes=5 * k)
            if t.weekday() >= 5:
                continue
            close = 100.0 if k % 2 == 0 else 100.5
            if d == 6 and k == 20:
                close = 95.0
            elif d == 6 and k > 20:
                close = 95.0 + 0.1 * (k - 20)
            times.append(t)
            rows.append({"date": t, "open": close, "high": close + 0.2, "low": close - 0.2, "close": close, "volume": 0})
    return FakeKite(rows, times), datetime(2026, 11, 3, 15, 30)


@pytest.fixture(autouse=True)
def no_api_pause(monkeypatch):
    monkeypatch.setattr(bt, "API_PAUSE", 0)


def by_label(r):
    return {(v["supertrend"], v["confirm"]): v for v in r["variants"]}


def test_run_reports_all_four_filter_combinations_and_marks_the_current_one():
    kite, now = fake_market()
    r = bt.run(kite, cfg(supertrend=False), days=2, lots=2, now=now, log=lambda *_: None)
    v = by_label(r)
    assert set(v) == {(False, False), (True, False), (False, True), (True, True)}
    assert [k for k, x in v.items() if x["current"]] == [(False, False)]
    assert v[(False, False)]["summary"] == r["summary"]                                   # headline = the current variant
    assert r["summary"]["trades"] >= 1 and r["trades"][0]["lot_size"] == 65 and r["trades"][0]["qty"] == 130


def test_supertrend_variant_only_removes_trades_from_the_plain_one():
    kite, now = fake_market()
    r = bt.run(kite, cfg(supertrend=True), days=2, lots=2, now=now, log=lambda *_: None)
    v = by_label(r)
    assert v[(True, False)]["current"] and v[(True, False)]["summary"] == r["summary"]
    assert v[(False, False)]["summary"]["trades"] >= r["summary"]["trades"]               # the filter only removes
    assert r["params"]["supertrend"] is True and r["params"]["st_period"] == 10
    assert any("Supertrend" in a for a in r["assumptions"])
    # every trade that survived the filter carries the trend it was taken in; the CE needed an uptrend
    assert all(t["trend"] in (1, -1) for t in r["trades"])
    assert all((t["trend"] == 1) == (t["side"] == "BUY_CE") for t in r["trades"])
