"""Every strategy runs on 5- and 1-minute candles: one 'lane' per strategy and candle size, each with its own records."""
from datetime import datetime

import pytest

from optalerts import store
from optalerts.config import LANE_LABELS, LANES, for_candles, lane_key, split_lane
from tests.test_core import cfg


def test_lane_keys_keep_the_five_minute_lane_on_the_plain_strategy_key():
    assert lane_key("st2", 5) == "st2" and lane_key("st2", 1) == "st2@1"
    assert split_lane("st2") == ("st2", 5) and split_lane("bbrsi@1") == ("bbrsi", 1)
    # 1-minute candles were removed, so only the three 5-minute lanes exist (the "@1" keys still parse, for old records)
    assert list(LANES) == ["bbrsi", "st2", "st3"]
    assert LANE_LABELS["st2"] == "Dual Supertrend · 5-min"


def test_candles_of_each_size_are_stored_apart(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "TIMEFRAMES", (5, 1))   # the 1-minute table is dormant but kept; this is how it comes back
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


def test_strategy_1_uses_a_faster_rsi_with_wider_thresholds_on_one_minute_candles():
    from optalerts.config import for_candles
    from tests.test_core import cfg
    base = cfg(rsi_period=14, rsi_oversold=30, rsi_overbought=70, bb_period=20, bb_std=2.0)     # the real defaults
    one, five = for_candles(base, 1), for_candles(base, 5)
    assert (one.candle_minutes, one.rsi_period, one.rsi_oversold, one.rsi_overbought) == (1, 7, 20.0, 80.0)
    assert (five.candle_minutes, five.rsi_period, five.rsi_oversold, five.rsi_overbought) == (5, 14, 30.0, 70.0)
    assert one.bb_period == five.bb_period == 20 and one.bb_std == five.bb_std == 2     # Bollinger is the same on both
    assert for_candles(base, 1).confirm_minutes == 1                   # a confirmation candle is never larger than the candle


def test_strategy_3_is_the_dual_supertrend_rules_on_its_own_faster_settings():
    import pandas as pd
    from optalerts.config import dual_params
    from optalerts.strategy_st2 import dual_states, latest, warmup_candles
    from tests.test_core import cfg
    c = cfg(st2_period=13, st2_fast_mult=2.0, st2_slow_mult=4.0)
    assert dual_params(c, "st2") == (13, 2.0, 13, 4.0)
    assert dual_params(c, "st3") == (7, 2.0, 10, 3.0)
    assert warmup_candles(c, "st2") == 39 and warmup_candles(c, "st3") == 30           # three times the longest ATR period
    close = pd.Series([100 + (i % 17) * 3 - (i % 5) * 4 + i * 0.5 for i in range(120)], dtype=float)
    a, b = dual_states(close + 1, close - 1, close, c, "st2"), dual_states(close + 1, close - 1, close, c, "st3")
    assert not a["fast_line"].equals(b["fast_line"])                                   # genuinely different lines
    assert latest(pd.DataFrame({"high": close + 1, "low": close - 1, "close": close}).iloc[:35], c, "st3") is not None
    assert latest(pd.DataFrame({"high": close + 1, "low": close - 1, "close": close}).iloc[:35], c, "st2") is None   # st2 still warming up


def test_strategy_one_trend_filter_is_a_supertrend_pair_per_candle_size():
    assert for_candles(cfg(), 5).filter_dual == (13, 2.0, 13, 4.0)
    assert for_candles(cfg(), 1).filter_dual == (10, 2.0, 10, 3.0)
    assert for_candles(cfg(), 3).filter_dual is None       # a size with no pair keeps the single Supertrend (backtests of 3-minute candles)
    assert cfg().filter_dual is None


def test_dual_filter_blocks_a_signal_when_the_two_supertrends_disagree_with_it():
    import pandas as pd
    from dataclasses import replace
    from datetime import datetime
    from optalerts.strategy import evaluate
    # a long steady rise, then a sharp drop below the lower band (a CE setup): the up-trend must still hold on the candle before it
    n = 120
    close = [100 + i * 0.5 for i in range(n)] + [100 + n * 0.5 - 12]
    df = pd.DataFrame({"close": close, "high": [c + 0.3 for c in close], "low": [c - 0.3 for c in close]})
    base = replace(cfg(), bb_period=20, bb_std=2.0, rsi_period=5, rsi_oversold=40.0, rsi_overbought=60.0, supertrend=True,
                   st2_period=13, st2_fast_mult=2.0, st2_slow_mult=4.0)
    single = evaluate(df, datetime(2026, 11, 3, 10), replace(base, filter_dual=None))
    dual = evaluate(df, datetime(2026, 11, 3, 10), replace(base, filter_dual=(13, 2.0, 13, 4.0)))
    assert single is not None and single.side == "BUY_CE"
    assert dual is not None and dual.trend == 1          # in a clear up-trend the pair agrees too
    # a CE setup in a down-trend (the pair says down) is blocked, by the single filter as well
    n = 120
    down = [200 - i * 0.5 for i in range(n)] + [200 - n * 0.5 - 12]
    df2 = pd.DataFrame({"close": down, "high": [c + 0.3 for c in down], "low": [c - 0.3 for c in down]})
    assert evaluate(df2, datetime(2026, 11, 3, 10), replace(base, filter_dual=(13, 2.0, 13, 4.0))) is None
