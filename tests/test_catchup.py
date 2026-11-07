"""Catching up after a gap: the replay of a session, and paper trades filled at historical prices."""
from datetime import datetime

from optalerts import store
from optalerts.config import INDICES
from optalerts.levels import Levels
from optalerts.paper import PaperTrader
from optalerts.strategy import Signal
from optalerts.strategy_st2 import dual_events
from tests.test_core import cfg
from tests.test_paper import GOLD_OPT, Clock, FakeKite

GOLD = INDICES["GOLD"]


def test_events_follow_the_rules_from_the_first_candle_of_the_day():
    # yesterday ended green (1); today: stays green (no entry mid-trend), disagrees, turns green (enter), turns red (flip)
    states = [1, 1, 1, 0, 1, 1, -1, -1]
    events, final = dual_events(states, 1, lambda i: True)
    assert [(i, a) for i, a, *_ in events] == [(4, "ENTER"), (6, "EXIT+ENTER")]
    assert final == -1


def test_a_trend_already_running_at_the_open_is_not_entered_but_one_turning_on_is():
    # flat at the open, then both turn green: one entry that is still open at the end
    events, final = dual_events([0, 0, 0, 1, 1, 1], 0, lambda i: True)
    assert events == [(3, "ENTER", 0, 1)] and final == 1
    # a trend carried over from the previous candle (state 1 before the first candle) is not an entry
    events, final = dual_events([1, 1, 1, 1], 1, lambda i: True)
    assert events == [] and final == 0


def test_entry_window_blocks_the_entry_but_not_the_exit():
    events, final = dual_events([0, 1, 1, 0], 0, lambda i: i != 1)
    assert events == [] and final == 0          # the entry candle is blocked, so there is nothing to exit later
    events, final = dual_events([0, 1, 1, 0], 0, lambda i: True)
    assert [(i, a) for i, a, *_ in events] == [(1, "ENTER"), (3, "EXIT")] and final == 0


def test_caught_up_paper_trade_uses_the_historical_price_and_time(tmp_path):
    db = tmp_path / "c.db"
    now = datetime(2026, 11, 3, 20, 30)
    t = PaperTrader(FakeKite({"MCX:" + GOLD_OPT["tradingsymbol"]: 900.0}), cfg(), db, Clock(now), lambda *_: None)
    fired = datetime(2026, 11, 3, 17, 55)
    sig = Signal("BUY_CE", fired, 139000.0, 0.0, 0.0, 0.0, 0.0)
    row = t.open_from_signal(1, sig, Levels(None, None, None, None, None), GOLD, GOLD_OPT, 800.0, "st2", at=fired, note="caught up")
    assert row["status"] == "OPEN" and row["opened_at"].startswith("2026-11-03T17:55") and row["note"] == "caught up"
    assert row["entry_premium"] >= 800.0                      # historical quote plus slippage, not the live 900
    closed = t.close_position("st2", "GOLD", "SIGNAL", 139500.0, price=850.0, when=datetime(2026, 11, 3, 19, 55), note="caught up exit")
    assert closed == 1
    done = [x for x in store.list_paper_trades(db) if x["status"] == "CLOSED"][0]
    assert done["closed_at"].startswith("2026-11-03T19:55") and done["exit_premium"] <= 850.0
    assert done["note"] == "caught up exit" and done["exit_reason"] == "SIGNAL"


def test_events_can_be_limited_to_one_session_of_several():
    # two days back to back: day 1 candles 0-4, day 2 candles 5-9; each session starts flat and ends where its last candle leaves it
    states = [0, 1, 1, 1, 1,   1, 1, 0, -1, -1]
    ev1, final1 = dual_events(states, 0, lambda i: True, 5)
    assert [(i, a) for i, a, *_ in ev1] == [(1, "ENTER")] and final1 == 1      # still open at the end of day 1 -> its end-of-day square-off
    ev2, final2 = dual_events(states, 5, lambda i: True, 10)
    # day 2 opens in the trend day 1 ended in (no entry mid-trend), it breaks at candle 7, then both turn red at candle 8: an entry
    assert [(i, a) for i, a, *_ in ev2] == [(8, "ENTER")] and final2 == -1


def test_replay_from_accepts_a_time_today_a_date_and_time_or_a_date():
    from optalerts.main import parse_replay_from
    assert parse_replay_from("2026-11-06 08:00") == datetime(2026, 11, 6, 8, 0)
    assert parse_replay_from("2026-11-06") == datetime(2026, 11, 6, 0, 0)
    t = parse_replay_from("09:30")
    assert (t.hour, t.minute, t.second) == (9, 30, 0) and t.date() == datetime.now().date()
