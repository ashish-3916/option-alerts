"""No NEW entries in the first / last 10 minutes of a session; exits are never blocked."""
from datetime import datetime, timedelta

import pytest

from optalerts.backtest import Bar
from optalerts.backtest_st2 import find_trades_for_bars
from optalerts.config import INDICES, entry_allowed, load_config
from tests.test_core import cfg
from tests.test_st2 import bars_from_wave

NIFTY, GOLD = INDICES["NIFTY"], INDICES["GOLD"]


@pytest.mark.parametrize("index,hh,mm,ok", [
    (NIFTY, 9, 15, False), (NIFTY, 9, 24, False), (NIFTY, 9, 25, True),      # open 09:15 -> first entry 09:25
    (NIFTY, 15, 19, True), (NIFTY, 15, 20, False), (NIFTY, 15, 30, False),   # close 15:30 -> last entry 15:19
    (GOLD, 9, 9, False), (GOLD, 9, 10, True), (GOLD, 23, 19, True), (GOLD, 23, 20, False),
])
def test_entry_window_edges(index, hh, mm, ok):
    assert entry_allowed(index, datetime(2026, 11, 3, hh, mm), 10) is ok


def test_zero_minutes_only_keeps_the_session_hours():
    assert entry_allowed(NIFTY, datetime(2026, 11, 3, 9, 15), 0) and not entry_allowed(NIFTY, datetime(2026, 11, 3, 15, 30), 0)


def test_default_is_ten_minutes():
    assert load_config().no_trade_minutes == 10


def _shifted(minutes):
    return [Bar(b.start + timedelta(minutes=minutes), b.open, b.high, b.low, b.close) for b in bars_from_wave()]


def _inside(bars, p):
    return not entry_allowed(NIFTY, bars[p["entry_i"]].start + timedelta(minutes=5), 10)


def test_strategy_2_never_enters_in_the_window_but_still_exits():
    config = cfg()

    def mixed(m):   # some entries inside the window and some outside, so the check is not vacuous
        b = _shifted(m)
        flags = [_inside(b, p) for p in find_trades_for_bars(b, config, b[0].start)]
        return any(flags) and not all(flags)

    shift = next((m for m in range(-60, 360, 5) if mixed(m)), None)
    assert shift is not None, "no shift makes the wave enter both inside and outside the window"
    bars = _shifted(shift)
    free = find_trades_for_bars(bars, config, bars[0].start)
    limited = find_trades_for_bars(bars, config, bars[0].start, NIFTY)
    assert any(_inside(bars, p) for p in free)
    assert limited and not any(_inside(bars, p) for p in limited)
    assert all(p["exit_reason"] in ("SIGNAL", "EOD") for p in limited)       # exits untouched
