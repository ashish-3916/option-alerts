import sqlite3
from datetime import datetime

from optalerts import store
from optalerts.levels import compute_levels
from tests.test_core import cfg

BANDS = dict(bb_lower=24500.0, bb_mid=24600.0, bb_upper=24700.0)  # half width 100 -> buffer 25


def test_buy_ce_levels():
    lv = compute_levels("BUY_CE", spot=24480.0, candle_high=24490.0, candle_low=24470.0,
                        premium=100.0, cfg=cfg(), **BANDS)
    assert lv.target_spot == 24600.0                 # middle band
    assert lv.stop_spot == 24445.0                   # low 24470 - 25 buffer
    assert lv.risk_reward == round(120 / 35, 2)
    assert lv.target_premium == 160.0                # 100 + 0.5 * 120
    assert lv.stop_premium == 82.5                   # 100 - 0.5 * 35


def test_buy_pe_levels_mirror():
    lv = compute_levels("BUY_PE", spot=24720.0, candle_high=24735.0, candle_low=24710.0,
                        premium=100.0, cfg=cfg(), **BANDS)
    assert lv.target_spot == 24600.0
    assert lv.stop_spot == 24760.0                   # high 24735 + 25
    assert lv.risk_reward == 3.0                     # 120 / 40
    assert lv.target_premium == 160.0 and lv.stop_premium == 80.0


def test_stop_always_on_the_losing_side_and_target_on_the_winning_side():
    ce = compute_levels("BUY_CE", 24480.0, 24490.0, 24470.0, premium=None, cfg=cfg(), **BANDS)
    pe = compute_levels("BUY_PE", 24720.0, 24735.0, 24710.0, premium=None, cfg=cfg(), **BANDS)
    assert ce.stop_spot < 24480.0 < ce.target_spot
    assert pe.target_spot < 24720.0 < pe.stop_spot


def test_no_option_price_means_spot_levels_only():
    lv = compute_levels("BUY_CE", 24480.0, 24490.0, 24470.0, premium=None, cfg=cfg(), **BANDS)
    assert lv.stop_premium is None and lv.target_premium is None and lv.risk_reward is not None


def test_premium_stop_floors_above_zero_and_rounds_to_tick():
    lv = compute_levels("BUY_CE", 24480.0, 24490.0, 24470.0, premium=10.0, cfg=cfg(), **BANDS)
    assert lv.stop_premium == 0.05                   # 10 - 17.5 would be negative
    lv = compute_levels("BUY_CE", 24480.0, 24490.0, 24470.0, premium=100.03, cfg=cfg(), **BANDS)
    for x in (lv.target_premium, lv.stop_premium):
        assert abs(x / 0.05 - round(x / 0.05)) < 1e-6


def test_buffer_scales_with_config():
    wide = compute_levels("BUY_CE", 24480.0, 24490.0, 24470.0, premium=None, cfg=cfg(sl_buffer=0.5), **BANDS)
    assert wide.stop_spot == 24420.0                 # 24470 - 0.5 * 100


def test_store_roundtrips_levels(tmp_path):
    db = tmp_path / "s.db"
    store.add_signal(candle_time=datetime(2026, 11, 3, 10, 0), underlying="NIFTY", side="BUY_CE", spot=24480.0,
                     stop_spot=24445.0, target_spot=24600.0, stop_premium=82.5, target_premium=160.0,
                     risk_reward=3.43, db_path=db)
    (row,) = store.list_signals(db_path=db)
    assert (row["stop_spot"], row["target_spot"], row["stop_premium"], row["target_premium"], row["risk_reward"]) \
        == (24445.0, 24600.0, 82.5, 160.0, 3.43)


def test_existing_database_without_new_columns_is_migrated(tmp_path):
    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE signals (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
        candle_time TEXT NOT NULL, underlying TEXT NOT NULL, side TEXT NOT NULL, tradingsymbol TEXT, expiry TEXT,
        strike REAL, option_ltp REAL, spot REAL NOT NULL, bb_lower REAL, bb_mid REAL, bb_upper REAL, rsi REAL)""")
    conn.execute("INSERT INTO signals (created_at, candle_time, underlying, side, spot) VALUES "
                 "('2026-11-03T09:00:00','2026-11-03T09:00:00','NIFTY','BUY_CE',24000)")
    conn.commit(); conn.close()

    old = store.list_signals(db_path=db)[0]          # opening it migrates the schema
    assert old["spot"] == 24000 and old["stop_spot"] is None and old["risk_reward"] is None
    store.add_signal(candle_time=datetime(2026, 11, 3, 10, 0), underlying="NIFTY", side="BUY_PE", spot=24100.0,
                     stop_spot=24150.0, db_path=db)
    assert store.list_signals(db_path=db)[0]["stop_spot"] == 24150.0
