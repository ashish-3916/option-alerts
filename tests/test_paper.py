"""Paper trading: simulated positions from alerts. No broker is ever involved."""
from datetime import datetime

import pytest

from optalerts import paper, store
from optalerts.config import INDICES
from optalerts.levels import Levels
from optalerts.paper import PaperTrader, account_summary, entry_fill, exit_fill, exit_trigger, squareoff_due, trade_pnl
from optalerts.strategy import Signal
from tests.test_core import cfg

NOW = datetime(2026, 11, 3, 10, 0)
NIFTY, GOLD = INDICES["NIFTY"], INDICES["GOLD"]
OPT = {"tradingsymbol": "NIFTY26N24500CE", "expiry": "2026-11-10", "strike": 24500, "lot_size": 65}
GOLD_OPT = {"tradingsymbol": "GOLD26NOV138000CE", "expiry": "2026-11-27", "strike": 138000, "lot_size": 1}
KEY = "NFO:NIFTY26N24500CE"


class FakeKite:
    def __init__(self, prices=None):
        self.prices, self.fail = dict(prices or {}), False

    def ltp(self, keys):
        if self.fail:
            raise RuntimeError("network")
        return {k: {"last_price": self.prices[k]} for k in keys if k in self.prices}


class Clock:
    def __init__(self, t=NOW):
        self.t = t

    def __call__(self):
        return self.t


def signal(side="BUY_CE", spot=24500.0):
    return Signal(side, NOW, spot, spot - 100, spot + 50, spot + 100, 25.0)


def levels(stop=24400.0, target=24600.0):
    return Levels(stop, target, 1.0, 80.0, 140.0)


@pytest.fixture()
def env(tmp_path):
    kite, clock = FakeKite({KEY: 100.0}), Clock()
    logs = []

    def make(**kw):
        t = PaperTrader(kite, cfg(**kw), tmp_path / "p.db", clock, logs.append)
        t.retry_pause = 0
        return t

    return make, kite, clock, tmp_path / "p.db"


def open_one(t, side="BUY_CE", index=NIFTY, opt=OPT, ltp=100.0, lv=None):
    return t.open_from_signal(1, signal(side), lv or levels(), index, opt, ltp)


# ---------------------------------------------------------------- pure helpers
def test_fills_are_slightly_worse_than_the_quote():
    assert entry_fill(100.0, 0.5, 0.05) == 100.5
    assert exit_fill(100.0, 0.5, 0.05) == 99.5
    assert entry_fill(100.0, 0.0, 0.05) == 100.0 and exit_fill(100.0, 0.0, 0.05) == 100.0
    assert exit_fill(0.05, 5.0, 0.05) == 0.05                       # never below one tick
    assert entry_fill(2000.0, 0.5, 0.5) % 0.5 == 0                  # MCX tick


@pytest.mark.parametrize("side,price,expected", [
    ("BUY_CE", 24400, "STOP"), ("BUY_CE", 24399, "STOP"), ("BUY_CE", 24600, "TARGET"), ("BUY_CE", 24500, None),
    ("BUY_PE", 24600, "STOP"), ("BUY_PE", 24400, "TARGET"), ("BUY_PE", 24500, None),
])
def test_exit_trigger_watches_the_index_levels(side, price, expected):
    stop, target = (24400, 24600) if side == "BUY_CE" else (24600, 24400)
    assert exit_trigger(side, price, stop, target) == expected


def test_exit_trigger_needs_both_levels():
    assert exit_trigger("BUY_CE", 1, None, 100) is None


def test_pnl_charges_two_orders():
    assert trade_pnl(100.0, 130.0, 130, 20.0) == (3900.0, 40.0, 3860.0)
    assert trade_pnl(100.0, 80.0, 130, 20.0) == (-2600.0, 40.0, -2640.0)


def test_squareoff_window_per_market():
    assert not squareoff_due(datetime(2026, 11, 3, 15, 24), NIFTY.close, 5)
    assert squareoff_due(datetime(2026, 11, 3, 15, 25), NIFTY.close, 5)
    assert not squareoff_due(datetime(2026, 11, 3, 15, 25), GOLD.close, 5)      # MCX trades until 23:30
    assert squareoff_due(datetime(2026, 11, 3, 23, 25), GOLD.close, 5)


# ---------------------------------------------------------------- opening
def test_alert_opens_a_position_with_slippage_and_reserves_cash(env):
    make, *_ = env
    t = make()
    row = open_one(t)
    assert row["status"] == "OPEN" and row["qty"] == 130 and row["lots"] == 2          # 2 lots x 65
    assert row["entry_premium"] == 100.5 and row["charges"] == 20.0
    acct = t.account()
    assert acct["cash"] == round(1_000_000 - (100.5 * 130 + 20), 2) and acct["open"] == 1
    assert acct["equity"] == round(1_000_000 - 20 + (100.0 - 100.5) * 130, 2)           # marked at the quote, entry fee paid


def test_commodity_position_uses_the_contract_multiplier(env):
    make, *_ = env
    row = open_one(make(), index=GOLD, opt=GOLD_OPT, ltp=3600.0)
    assert row["qty"] == 200 and row["multiplier"] == 100 and row["exchange"] == "MCX"


@pytest.mark.parametrize("kwargs,why", [
    (dict(opt=None), "no option contract"),
    (dict(ltp=None), "no option price"),
    (dict(ltp=0.0), "no option price"),
])
def test_alert_without_a_contract_or_price_is_recorded_as_rejected(env, kwargs, why):
    make, *_ = env
    t = make()
    row = open_one(t, **kwargs)
    assert row["status"] == "REJECTED" and why in row["note"]
    assert t.account()["open"] == 0 and t.account()["rejected"] == 1


def test_no_new_position_close_to_the_market_close(env):
    make, _, clock, _ = env
    clock.t = datetime(2026, 11, 3, 15, 26)
    assert "too close" in open_one(make())["note"]


def test_one_position_per_index_until_it_closes(env):
    make, kite, _, _ = env
    t = make()
    assert open_one(t)["status"] == "OPEN"
    assert "already has 1" in open_one(t)["note"]
    kite.prices[KEY] = 130.0
    t.on_tick("NIFTY", 24650.0)
    t.process_exits()
    assert open_one(t)["status"] == "OPEN"                                              # free again after the exit
    assert make(paper_max_open_per_underlying=2).account()["open"] == 1


def test_position_the_cash_cannot_cover_is_rejected_with_the_numbers(env):
    make, *_ = env
    row = open_one(make(paper_capital=5000.0))
    assert row["status"] == "REJECTED" and "needs ₹13,085" in row["note"] and "cash is ₹5,000" in row["note"]


# ---------------------------------------------------------------- watching and closing
def test_target_touch_closes_at_the_live_option_price_less_slippage(env):
    make, kite, _, _ = env
    t = make()
    open_one(t)
    t.on_tick("NIFTY", 24550.0)
    assert t.process_exits() == 0                                                         # nothing touched yet
    kite.prices[KEY] = 140.0
    t.on_tick("NIFTY", 24601.0)
    assert t.process_exits() == 1
    (row,) = store.list_paper_trades(env[3], "CLOSED")
    assert row["exit_reason"] == "TARGET" and row["exit_premium"] == 139.3 and row["exit_spot"] == 24601.0
    assert row["pnl_gross"] == round((139.3 - 100.5) * 130, 2) and row["charges"] == 40.0
    assert row["pnl_net"] == round(row["pnl_gross"] - 40, 2)
    acct = t.account()
    assert acct["open"] == 0 and acct["realized"] == row["pnl_net"] and acct["cash"] == round(1_000_000 + row["pnl_net"], 2)


def test_stop_touch_closes_a_losing_trade(env):
    make, kite, _, _ = env
    t = make()
    open_one(t)
    kite.prices[KEY] = 70.0
    t.on_tick("NIFTY", 24399.0)
    t.process_exits()
    (row,) = store.list_paper_trades(env[3], "CLOSED")
    assert row["exit_reason"] == "STOP" and row["pnl_net"] < 0


def test_pe_position_exits_on_the_downside_target(env):
    make, kite, _, _ = env
    t = make()
    pe_key = "NFO:NIFTY26N24500PE"
    kite.prices[pe_key] = 90.0
    t.open_from_signal(1, signal("BUY_PE"), levels(stop=24600.0, target=24400.0), NIFTY,
                       dict(OPT, tradingsymbol="NIFTY26N24500PE"), 90.0)
    t.on_tick("NIFTY", 24399.0)
    t.process_exits()
    assert store.list_paper_trades(env[3], "CLOSED")[0]["exit_reason"] == "TARGET"


def test_other_indexes_ticks_do_not_trigger_the_exit(env):
    make, *_ = env
    t = make()
    open_one(t)
    t.on_tick("BANKNIFTY", 99999.0)
    assert t.process_exits() == 0


def test_repeated_ticks_past_a_level_close_the_position_once(env):
    make, kite, _, _ = env
    t = make()
    open_one(t)
    for price in (24601.0, 24605.0, 24610.0):
        t.on_tick("NIFTY", price)
    assert t.process_exits() == 1 and len(store.list_paper_trades(env[3], "CLOSED")) == 1


def test_exit_without_a_live_price_uses_the_last_known_premium_and_says_so(env):
    make, kite, _, _ = env
    t = make()
    open_one(t)
    kite.fail = True
    t.on_tick("NIFTY", 24601.0)
    t.process_exits()
    (row,) = store.list_paper_trades(env[3], "CLOSED")
    assert row["exit_premium"] == 99.5 and "last known price" in row["note"]


def test_housekeeping_reprices_open_positions(env):
    make, kite, _, _ = env
    t = make()
    open_one(t)
    kite.prices[KEY] = 112.0
    t.housekeeping()
    (row,) = store.list_paper_trades(env[3], "OPEN")
    assert row["last_premium"] == 112.0 and row["last_updated"] is not None
    assert t.account()["unrealized"] == round((112.0 - 100.5) * 130, 2)


def test_everything_is_squared_off_before_the_close(env):
    make, kite, clock, db = env
    t = make()
    open_one(t)
    t.on_tick("NIFTY", 24520.0)
    clock.t = datetime(2026, 11, 3, 15, 25)
    kite.prices[KEY] = 105.0
    t.housekeeping()
    t.housekeeping()                                                                       # a second pass must not double-queue
    assert t.process_exits() == 1
    (row,) = store.list_paper_trades(db, "CLOSED")
    assert row["exit_reason"] == "EOD" and row["exit_spot"] == 24520.0


def test_restart_resumes_todays_positions_and_closes_old_ones(env):
    make, kite, clock, db = env
    open_one(make())
    clock.t = datetime(2026, 11, 3, 11, 0)
    again = make()
    assert again.account()["open"] == 1                                                    # same day: resumed
    clock.t = datetime(2026, 11, 4, 9, 20)
    tomorrow = make()
    assert tomorrow.process_exits() == 1
    (row,) = store.list_paper_trades(db, "CLOSED")
    assert row["exit_reason"] == "EOD" and "earlier day" in row["note"] and row["exit_premium"] == 99.5


# ---------------------------------------------------------------- the page's data
def test_payload_has_account_open_closed_and_distance_to_the_levels(env, tmp_path):
    make, kite, _, db = env
    t = make()
    open_one(t)
    t.on_tick("NIFTY", 24520.0)
    kite.prices[KEY] = 110.0
    t.housekeeping()
    p = paper.paper_payload(cfg(), db)
    assert p["enabled"] and p["settings"]["lots"] == 2 and p["account"]["open"] == 1
    (o,) = p["open"]
    assert o["to_stop"] == 120.0 and o["to_target"] == 80.0 and o["unrealized"] == round((110 - 100.5) * 130, 2)
    assert p["closed"] == [] and p["stats"]["summary"]["trades"] == 0
    kite.prices[KEY] = 140.0
    t.on_tick("NIFTY", 24610.0)
    t.process_exits()
    p = paper.paper_payload(cfg(), db)
    assert len(p["closed"]) == 1 and p["stats"]["summary"]["trades"] == 1 and p["stats"]["summary"]["wins"] == 1
    assert p["stats"]["equity"][0]["pnl"] == p["closed"][0]["pnl_net"]


def test_account_summary_with_no_trades():
    a = account_summary([], 1_000_000.0)
    assert a["cash"] == a["equity"] == a["capital"] == 1_000_000.0 and a["return_pct"] == 0.0


# ---------------------------------------------------------------- the dashboard endpoint
def test_paper_api_and_page_are_served_read_only(tmp_path):
    import json, threading
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from optalerts.web import Handler

    db = tmp_path / "s.db"
    trader = PaperTrader(FakeKite({KEY: 100.0}), cfg(), db, Clock(), lambda *_: None)
    open_one(trader)

    class H(Handler):
        db_path = db

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        body = json.loads(urlopen(base + "/api/paper").read())
        assert body["account"]["open"] == 1 and body["open"][0]["underlying"] == "NIFTY" and "settings" in body
        assert b"Paper trading" in urlopen(base + "/paper").read()
        with pytest.raises(HTTPError) as e:                                   # nothing can be placed or changed through the web
            urlopen(Request(base + "/api/paper", data=b"{}", method="POST"))
        assert e.value.code in (404, 501)
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- one account per strategy
NO_LEVELS = Levels(None, None, None, None, None)


def test_each_strategy_has_its_own_account_and_position_limit(env):
    make, *_ = env
    t = make()
    a = open_one(t)                                                                           # strategy 1
    b = t.open_from_signal(2, signal(), NO_LEVELS, NIFTY, OPT, 100.0, "st2")                  # strategy 2, same index
    assert a["status"] == b["status"] == "OPEN" and a["strategy"] == "bbrsi" and b["strategy"] == "st2"
    assert t.open_from_signal(3, signal(), NO_LEVELS, NIFTY, OPT, 100.0, "st2")["status"] == "REJECTED"   # its own limit
    one, two = t.account("bbrsi"), t.account("st2")
    assert one["open"] == two["open"] == 1
    assert one["cash"] == two["cash"] == round(1_000_000 - (100.5 * 130 + 20), 2)              # neither used the other's cash


def test_a_position_without_levels_is_never_stopped_out_by_the_index_price(env):
    make, *_ = env
    t = make()
    t.open_from_signal(1, signal(), NO_LEVELS, NIFTY, OPT, 100.0, "st2")
    t.on_tick("NIFTY", 1.0)
    t.on_tick("NIFTY", 99999.0)
    assert t.process_exits() == 0


def test_exit_signal_closes_only_that_strategys_position(env):
    make, kite, _, db = env
    t = make()
    open_one(t)                                                                               # strategy 1 on NIFTY
    t.open_from_signal(2, signal(), NO_LEVELS, NIFTY, dict(OPT, tradingsymbol="NIFTY26N24500CE"), 100.0, "st2")
    kite.prices[KEY] = 120.0
    assert t.close_position("st2", "NIFTY", "SIGNAL", 24510.0) == 1
    assert t.close_position("st2", "NIFTY", "SIGNAL", 24510.0) == 0                           # already queued
    assert t.process_exits() == 1
    closed = store.list_paper_trades(db, "CLOSED")
    assert [(c["strategy"], c["exit_reason"]) for c in closed] == [("st2", "SIGNAL")]
    assert t.account("bbrsi")["open"] == 1 and t.account("st2")["open"] == 0


def test_payload_compares_the_strategies_side_by_side(env):
    make, kite, _, db = env
    t = make()
    open_one(t)
    t.open_from_signal(2, signal(), NO_LEVELS, NIFTY, OPT, 100.0, "st2")
    kite.prices[KEY] = 130.0
    t.close_position("st2", "NIFTY", "SIGNAL", 24510.0)
    t.process_exits()
    p1, p2 = paper.paper_payload(cfg(), db, "bbrsi"), paper.paper_payload(cfg(), db, "st2")
    assert [r["key"] for r in p1["compare"]] == ["bbrsi", "st2", "st3", "bbrsi@1", "st2@1", "st3@1"] and p1["compare"] == p2["compare"]
    assert p1["account"]["open"] == 1 and p1["account"]["closed"] == 0
    assert p2["account"]["open"] == 0 and p2["account"]["closed"] == 1
    assert p1["open"][0]["to_stop"] == 100.0
    t.open_from_signal(3, signal(), NO_LEVELS, NIFTY, OPT, 100.0, "st2")
    assert paper.paper_payload(cfg(), db, "st2")["open"][0]["to_stop"] is None                # no levels, no distance


def test_paper_payload_can_be_narrowed_to_one_day(tmp_path):
    db = tmp_path / "d.db"
    base = dict(strategy="st2", underlying="NIFTY", side="BUY_CE", entry_spot=1.0, lots=1, qty=65, multiplier=65, entry_premium=100.0,
                exit_premium=110.0, pnl_gross=650.0, pnl_net=600.0, charges=50.0, status="CLOSED", tradingsymbol="X", expiry="2026-11-10",
                strike=1, exchange="NFO", exit_reason="SIGNAL")
    store.add_paper_trade(db, opened_at="2026-11-03T10:00:00", closed_at="2026-11-03T11:00:00", **base)
    store.add_paper_trade(db, opened_at="2026-11-04T10:00:00", closed_at="2026-11-04T11:00:00", **dict(base, pnl_net=-200.0))
    allp = paper.paper_payload(cfg(), db, "st2")
    assert len(allp["closed"]) == 2 and allp["dates"] == ["2026-11-04", "2026-11-03"] and allp["date"] is None
    day = paper.paper_payload(cfg(), db, "st2", "2026-11-03")
    assert [t["pnl_net"] for t in day["closed"]] == [600.0] and day["stats"]["summary"]["trades"] == 1
    assert day["by_index"]["rows"][0]["cells"]["st2"]["net"] == 600.0
    assert paper.paper_payload(cfg(), db, "st2", "2026-11-05")["closed"] == []


def test_paper_payload_filters_by_index_side_and_feeds_the_side_by_side(tmp_path):
    db = tmp_path / "f.db"
    base = dict(strategy="st2", underlying="NIFTY", side="BUY_CE", entry_spot=1.0, lots=1, qty=65, multiplier=65, entry_premium=100.0,
                exit_premium=110.0, pnl_gross=650.0, pnl_net=600.0, charges=50.0, status="CLOSED", tradingsymbol="X", expiry="2026-11-10",
                strike=1, exchange="NFO", exit_reason="SIGNAL", opened_at="2026-11-04T10:00:00", closed_at="2026-11-04T11:00:00")
    store.add_paper_trade(db, **base)
    store.add_paper_trade(db, **dict(base, underlying="GOLD", side="BUY_PE", pnl_net=-300.0))
    p = paper.paper_payload(cfg(), db, "st2", None, "GOLD", None)
    assert [t["underlying"] for t in p["closed"]] == ["GOLD"] and p["filtered"] is True
    assert [r["index"] for r in p["by_index"]["rows"]] == ["GOLD"]
    row = next(c for c in p["compare"] if c["key"] == "st2")
    assert row["realized"] == -300.0 and row["trades"] == 1
    ce = paper.paper_payload(cfg(), db, "st2", None, None, "BUY_CE")
    assert [t["underlying"] for t in ce["closed"]] == ["NIFTY"]
    whole = paper.paper_payload(cfg(), db, "st2")
    assert whole["filtered"] is False and next(c for c in whole["compare"] if c["key"] == "st2")["realized"] == 300.0
