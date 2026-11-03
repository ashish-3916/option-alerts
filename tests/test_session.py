"""Restarts and after-hours ticks must never produce a second copy of an alert."""
from datetime import datetime

import pytest

from optalerts import store
from optalerts.candles import CandleBuilder
from optalerts.config import INDICES, in_session


@pytest.mark.parametrize("name,hh,mm,expected", [
    ("NIFTY", 9, 14, False), ("NIFTY", 9, 15, True), ("NIFTY", 15, 29, True), ("NIFTY", 15, 30, False), ("NIFTY", 16, 20, False),
    ("SENSEX", 15, 31, False),
    ("GOLD", 8, 59, False), ("GOLD", 9, 0, True), ("GOLD", 16, 0, True), ("GOLD", 23, 29, True), ("GOLD", 23, 30, False),
])
def test_ticks_only_count_inside_trading_hours(name, hh, mm, expected):
    assert in_session(INDICES[name], datetime(2026, 11, 3, hh, mm, 30)) is expected


def test_first_tick_after_the_close_finishes_the_last_candle_but_starts_no_new_one():
    b = CandleBuilder(5)
    b.on_tick(datetime(2026, 11, 3, 15, 25, 1), 100.0)
    b.on_tick(datetime(2026, 11, 3, 15, 29, 59), 101.0)
    assert b.flush(datetime(2026, 11, 3, 15, 27, 0)) is None                  # still inside that candle
    done = b.flush(datetime(2026, 11, 3, 15, 30, 0))
    assert done.start == datetime(2026, 11, 3, 15, 25) and done.close == 101.0
    assert b.current is None
    assert b.flush(datetime(2026, 11, 3, 16, 15, 0)) is None                  # nothing left to finish, nothing is built
    assert CandleBuilder(5).flush(datetime(2026, 11, 3, 16, 0, 0)) is None


def test_same_alert_is_recognised_so_a_restart_cannot_repeat_it(tmp_path):
    db, t = tmp_path / "s.db", datetime(2026, 11, 3, 15, 25)
    assert not store.signal_exists("bbrsi", "NIFTY", t, "BUY_PE", "ENTER", db)
    store.add_signal(candle_time=t, underlying="NIFTY", side="BUY_PE", spot=100.0, db_path=db)
    assert store.signal_exists("bbrsi", "NIFTY", t, "BUY_PE", "ENTER", db)
    assert not store.signal_exists("bbrsi", "SENSEX", t, "BUY_PE", "ENTER", db)               # another index
    assert not store.signal_exists("bbrsi", "NIFTY", t, "BUY_CE", "ENTER", db)                # another side
    assert not store.signal_exists("bbrsi", "NIFTY", datetime(2026, 11, 3, 15, 30), "BUY_PE", "ENTER", db)
    assert not store.signal_exists("st2", "NIFTY", t, "BUY_PE", "ENTER", db)                  # another strategy
    store.add_signal(candle_time=t, underlying="NIFTY", side="BUY_PE", spot=100.0, strategy="st2", action="EXIT", db_path=db)
    assert store.signal_exists("st2", "NIFTY", t, "BUY_PE", "EXIT", db) and not store.signal_exists("st2", "NIFTY", t, "BUY_PE", "ENTER", db)
