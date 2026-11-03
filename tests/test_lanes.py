"""Every strategy runs on 5- and 1-minute candles: one 'lane' per strategy and candle size, each with its own records."""
from datetime import datetime

import pytest

from optalerts import store
from optalerts.config import LANE_LABELS, LANES, lane_key, split_lane


def test_lane_keys_keep_the_five_minute_lane_on_the_plain_strategy_key():
    assert lane_key("st2", 5) == "st2" and lane_key("st2", 1) == "st2@1"
    assert split_lane("st2") == ("st2", 5) and split_lane("bbrsi@1") == ("bbrsi", 1)
    assert list(LANES) == ["bbrsi", "st2", "bbrsi@1", "st2@1"]
    assert LANE_LABELS["st2@1"] == "Dual Supertrend · 1-min"


def test_candles_of_each_size_are_stored_apart(tmp_path):
    db, t = tmp_path / "c.db", datetime(2026, 11, 3, 10, 0)
    store.upsert_candles("NIFTY", [dict(start=t, open=1, high=2, low=0.5, close=1.5, closed=True)], db)
    store.upsert_candles("NIFTY", [dict(start=t, open=7, high=8, low=6, close=7.5, closed=True)], db, minutes=1)
    assert [c["open"] for c in store.list_candles("NIFTY", db_path=db)] == [1]
    assert [c["open"] for c in store.list_candles("NIFTY", db_path=db, minutes=1)] == [7]


def test_an_unsupported_candle_size_is_refused(tmp_path):
    with pytest.raises(ValueError):
        store.list_candles("NIFTY", db_path=tmp_path / "c.db", minutes=3)


def test_alerts_of_the_two_lanes_never_dedupe_each_other(tmp_path):
    db, t = tmp_path / "s.db", datetime(2026, 11, 3, 10, 0)
    store.add_signal(candle_time=t, underlying="NIFTY", side="BUY_CE", spot=1.0, strategy="st2@1", db_path=db)
    assert store.signal_exists("st2@1", "NIFTY", t, "BUY_CE", db_path=db)
    assert not store.signal_exists("st2", "NIFTY", t, "BUY_CE", db_path=db)
