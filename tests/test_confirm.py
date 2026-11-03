"""Confirmation candle: red for a PE, green for a CE, checked on a finer candle than the setup."""
from datetime import datetime, timedelta

import pytest

from optalerts import backtest as bt
from optalerts.strategy import confirm, evaluate
from tests.test_core import cfg, frame
from tests.test_supertrend import IST, FakeKite, T, fake_market, quiet_then


@pytest.fixture(autouse=True)
def no_api_pause(monkeypatch):
    monkeypatch.setattr(bt, "API_PAUSE", 0)


def setup_for(closes):
    sig = evaluate(frame(closes), T, cfg())
    assert sig is not None
    return sig


# ---------------------------------------------------------------- the strategy
def test_evaluate_returns_the_unconfirmed_setup_with_the_setup_candle_range():
    sig = setup_for(quiet_then([95.0]))
    assert sig.side == "BUY_CE" and sig.confirmed is False
    assert sig.candle_high is not None and sig.candle_low is not None and sig.candle_low <= 95.0 <= sig.candle_high


@pytest.mark.parametrize("o,c,ok", [(94.0, 95.5, True), (95.5, 94.0, False), (95.0, 95.0, False)])
def test_ce_needs_a_green_confirmation_candle(o, c, ok):
    out = confirm(setup_for(quiet_then([95.0])), o, max(o, c) + 0.1, min(o, c) - 0.1, c)
    assert (out is not None) == ok


@pytest.mark.parametrize("o,c,ok", [(106.0, 104.5, True), (104.5, 106.0, False), (105.0, 105.0, False)])
def test_pe_needs_a_red_confirmation_candle(o, c, ok):
    out = confirm(setup_for(quiet_then([105.0])), o, max(o, c) + 0.1, min(o, c) - 0.1, c)
    assert (out is not None) == ok


def test_confirmed_signal_enters_at_the_confirmation_close_and_stops_beyond_both_candles():
    setup = setup_for(quiet_then([105.0]))                       # PE setup
    out = confirm(setup, 106.0, 107.5, 104.0, 104.5)              # red candle that pokes above the setup candle's high
    assert out.confirmed and out.spot == 104.5 and out.side == "BUY_PE"
    assert out.candle_high == max(setup.candle_high, 107.5) and out.candle_low == min(setup.candle_low, 104.0)
    assert out.bb_mid == setup.bb_mid and out.rsi == setup.rsi    # bands and RSI stay those of the setup candle


# ---------------------------------------------------------------- the backtest, with 1-minute confirmation data
class FineKite(FakeKite):
    """FakeKite plus 1-minute candles. The 1-minute candle right after the drop (11:00) is green or red."""

    SETUP_CLOSE = datetime(2026, 11, 3, 11, 0, tzinfo=IST)

    def __init__(self, index_rows, times, colour):
        super().__init__(index_rows, times)
        self.fine, self.fine_times = [], []
        for r in index_rows:
            for m in range(5):
                t = r["date"] + timedelta(minutes=m)
                o = c = r["close"]
                if t == self.SETUP_CLOSE:
                    o, c = (94.9, 95.2) if colour == "green" else (95.3, 94.9)
                self.fine.append({"date": t, "open": o, "high": max(o, c) + 0.05, "low": min(o, c) - 0.05, "close": c, "volume": 0})
                self.fine_times.append(t)

    def historical_data(self, token, frm, to, interval):
        if interval == "minute":
            if token == 1:
                return self.fine
            return [{"date": t, "open": 50.0, "high": 50.0, "low": 50.0, "close": 50.0, "volume": 0} for t in self.fine_times]
        return super().historical_data(token, frm, to, interval)


def run_fine(colour, **kw):
    kite0, now = fake_market()
    kite = FineKite(kite0.index_rows, kite0.times, colour)
    return bt.run(kite, cfg(confirm_minutes=1, **kw), days=2, lots=2, now=now, log=lambda *_: None)


def variants(r):
    return {(v["supertrend"], v["confirm"]): v for v in r["variants"]}


def test_green_one_minute_candle_confirms_the_ce_and_the_entry_moves_to_its_close():
    r = run_fine("green")
    plain, conf = variants(r)[(False, False)], variants(r)[(False, True)]
    assert plain["summary"]["trades"] >= 1 and conf["unconfirmed"] == 0
    r2 = run_fine("green", confirm_candle=True)
    t = r2["trades"][-1]
    assert r2["params"]["confirm_candle"] and r2["params"]["confirm_minutes"] == 1
    assert t["confirmed"] is True and t["side"] == "BUY_CE"
    assert t["entry_time"] == "2026-11-03T11:01:00"           # the 11:00 one-minute candle closes at 11:01
    assert t["spot"] == 95.2
    plain_t = [x for x in r["trades"] if x["entry_time"].startswith("2026-11-03T11:00")][0]
    assert plain_t["confirmed"] is False                      # unconfirmed entry is at the 5-minute close, 11:00
    assert t["stop_spot"] < 94.8                              # below the lows of BOTH the setup and the confirmation candle


def test_red_one_minute_candle_drops_the_ce_setup():
    r = run_fine("red", confirm_candle=True)
    conf = variants(r)[(False, True)]
    assert conf["unconfirmed"] >= 1
    assert all(t["entry_time"] != "2026-11-03T11:01:00" for t in r["trades"])
    assert variants(r)[(False, False)]["summary"]["trades"] > conf["summary"]["trades"]   # confirmation only removes


def test_confirmation_never_adds_trades_and_every_confirmed_trade_is_flagged():
    for colour in ("green", "red"):
        r = run_fine(colour, confirm_candle=True)
        v = variants(r)
        assert v[(False, True)]["summary"]["trades"] <= v[(False, False)]["summary"]["trades"]
        assert v[(True, True)]["summary"]["trades"] <= v[(True, False)]["summary"]["trades"]
        assert all(t["confirmed"] for t in r["trades"])
        assert any("onfirmation" in a for a in r["assumptions"])
