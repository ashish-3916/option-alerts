import json
from datetime import datetime, timedelta

import pytest

from optalerts import backtest as bt
from optalerts.backtest import Bar, OptionSeries, find_signals, simulate_trade, summarize
from tests.test_core import cfg

T0 = datetime(2026, 11, 3, 9, 15)
OPT = {"name": "NIFTY", "tradingsymbol": "NIFTY26NOV24500CE", "expiry": "2026-11-10", "strike": 24500, "lot_size": 75}


def bar(i, close, hi=None, lo=None, day=T0):
    start = day + timedelta(minutes=5 * i)
    return Bar(start, close, hi if hi is not None else close + 0.2, lo if lo is not None else close - 0.2, close)


def base_bars():
    """20 quiet candles, then a sharp drop to 95: a BUY_CE signal fires on that candle (index 20)."""
    closes = [100.0, 100.5] * 10 + [95.0]
    return [bar(i, c) for i, c in enumerate(closes)]


def signal_for(bars):
    found = find_signals(bars, cfg(), T0)
    assert len(found) == 1 and found[0][1].side == "BUY_CE"
    return found[0]


def series(bars, i, prem_by_offset):
    """Option closes: `prem_by_offset[k]` is the option price k candles after candle i."""
    return OptionSeries([(bars[i].start + timedelta(minutes=5 * k), p) for k, p in prem_by_offset.items()])


def test_signal_found_only_inside_window():
    bars = base_bars()
    assert len(find_signals(bars, cfg(), T0)) == 1
    assert find_signals(bars, cfg(), T0 + timedelta(days=1)) == []  # nothing in a later window


def test_target_hit_gives_profit_and_exact_pnl():
    bars = base_bars()
    i, sig = signal_for(bars)
    bars += [bar(21, 95.5, hi=96.0, lo=94.5),                       # touches neither level
             bar(22, 98.0, hi=sig.bb_mid + 1, lo=95.0)]            # touches the middle band (target)
    s = series(bars, i, {0: 100.0, 1: 104.0, 2: 130.0})
    trade, skip = simulate_trade(bars, i, sig, OPT, s, cfg(), lots=2)
    assert skip is None
    assert trade["exit_reason"] == "TARGET"
    assert trade["entry_premium"] == 100.0 and trade["exit_premium"] == 130.0
    assert trade["qty"] == 150 and trade["pnl"] == (130 - 100) * 150     # 2 lots x 75
    assert trade["pnl_pct"] == 30.0 and trade["hold_minutes"] == 10
    assert trade["entry_time"] == (bars[i].start + timedelta(minutes=5)).isoformat(timespec="seconds")


def test_stop_hit_gives_loss():
    bars = base_bars()
    i, sig = signal_for(bars)
    bars += [bar(21, 80.0, lo=sig.spot - 40)]                       # far below any sensible stop
    s = series(bars, i, {0: 100.0, 1: 70.0})
    trade, _ = simulate_trade(bars, i, sig, OPT, s, cfg(), lots=2)
    assert trade["exit_reason"] == "STOP" and trade["pnl"] == (70 - 100) * 150


def test_stop_never_shows_a_profit_even_if_the_option_closes_higher():
    bars = base_bars()
    i, sig = signal_for(bars)
    bars += [bar(21, 96.0, hi=96.0, lo=sig.spot - 40)]              # index spikes through the stop, then recovers
    s = series(bars, i, {0: 100.0, 1: 108.0})                       # option closed ABOVE entry in that candle
    trade, _ = simulate_trade(bars, i, sig, OPT, s, cfg(), lots=2)
    assert trade["exit_reason"] == "STOP"
    assert trade["exit_premium"] < 100.0 and trade["pnl"] < 0       # filled at the planned stop level instead
    lv = bt.compute_levels("BUY_CE", sig.spot, bars[i].high, bars[i].low, sig.bb_lower, sig.bb_mid, sig.bb_upper, 100.0, cfg())
    assert trade["exit_premium"] == lv.stop_premium


def test_candle_touching_both_levels_counts_as_stop():
    bars = base_bars()
    i, sig = signal_for(bars)
    bars += [bar(21, 90.0, hi=sig.bb_mid + 5, lo=sig.spot - 40)]    # one candle spans stop AND target
    s = series(bars, i, {0: 100.0, 1: 90.0})
    trade, _ = simulate_trade(bars, i, sig, OPT, s, cfg(), lots=1)
    assert trade["exit_reason"] == "STOP"


def test_no_level_touched_exits_at_last_candle_of_the_day():
    bars = base_bars()
    i, sig = signal_for(bars)
    bars += [bar(21, 95.2, hi=95.6, lo=94.5), bar(22, 95.4, hi=95.8, lo=94.4)]
    # a candle on the NEXT day must never be used for the exit
    bars += [bar(0, 200.0, day=T0 + timedelta(days=1))]
    s = series(bars, i, {0: 100.0, 1: 99.0, 2: 98.0})
    trade, _ = simulate_trade(bars, i, sig, OPT, s, cfg(), lots=2)
    assert trade["exit_reason"] == "EOD"
    assert trade["exit_premium"] == 98.0 and trade["exit_time"].startswith("2026-11-03")


def test_skips_with_reasons():
    bars = base_bars()
    i, sig = signal_for(bars)
    assert simulate_trade(bars, i, sig, OPT, None, cfg(), 2) == (None, "no_option_data")
    no_entry = OptionSeries([(bars[i].start + timedelta(minutes=5), 100.0)])        # nothing at the entry candle
    bars2 = bars + [bar(21, 95.2, hi=95.6, lo=94.5)]
    assert simulate_trade(bars2, i, sig, OPT, no_entry, cfg(), 2) == (None, "no_option_data")
    only_entry = series(bars, i, {0: 100.0})
    assert simulate_trade(bars, i, sig, OPT, only_entry, cfg(), 2) == (None, "no_time_to_exit")  # signal on the day's last candle


def test_illiquid_candle_carries_last_price_forward_within_the_day():
    s = OptionSeries([(T0, 50.0), (T0 + timedelta(minutes=5), 52.0)])
    assert s.at_or_before(T0 + timedelta(minutes=20)) == 52.0
    assert s.at_or_before(T0 + timedelta(days=1, minutes=20)) is None   # never across days
    assert s.exact(T0 + timedelta(minutes=10)) is None


def test_summary_statistics():
    def t(name, pnl, exit_time, reason="TARGET"):
        return {"underlying": name, "pnl": pnl, "exit_time": exit_time, "exit_reason": reason, "hold_minutes": 20}
    trades = [t("NIFTY", 1000, "2026-11-03T10:00:00"), t("NIFTY", -400, "2026-11-03T11:00:00", "STOP"),
              t("SENSEX", -800, "2026-11-03T12:00:00", "STOP"), t("SENSEX", 600, "2026-11-03T13:00:00", "EOD")]
    r = summarize(trades)
    s = r["summary"]
    assert (s["trades"], s["wins"], s["losses"], s["win_rate"]) == (4, 2, 2, 50.0)
    assert s["total_pnl"] == 400 and s["gross_profit"] == 1600 and s["gross_loss"] == -1200
    assert s["profit_factor"] == round(1600 / 1200, 2)
    assert s["max_drawdown"] == 1200                                   # peak +1000 -> trough -200
    assert s["by_exit"] == {"TARGET": 1, "STOP": 2, "SIGNAL": 0, "EOD": 1}
    assert [e["pnl"] for e in r["equity"]] == [1000, 600, -200, 400]
    assert {b["name"]: b["pnl"] for b in r["by_index"]} == {"NIFTY": 600, "SENSEX": -200}


def test_summary_with_no_trades_and_no_losses():
    assert summarize([])["summary"]["trades"] == 0 and summarize([])["summary"]["profit_factor"] is None
    only_wins = summarize([{"underlying": "N", "pnl": 5, "exit_time": "x", "exit_reason": "EOD", "hold_minutes": 5}])
    assert only_wins["summary"]["profit_factor"] is None               # no losses: undefined, not infinity


def test_save_is_valid_json_and_replaces_atomically(tmp_path):
    p = tmp_path / "bt.json"
    bt.save({"a": 1}, p)
    bt.save({"a": 2}, p)
    assert json.loads(p.read_text()) == {"a": 2} and not list(tmp_path.glob("*.tmp"))


def test_backtest_page_and_api(tmp_path):
    import threading
    from http.server import ThreadingHTTPServer
    from urllib.request import urlopen
    from optalerts.web import Handler

    class H(Handler):
        db_path = tmp_path / "s.db"
        backtest_dir = tmp_path

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    get = lambda path: json.loads(urlopen(base + path).read())
    try:
        assert b"never places or executes any trade" in urlopen(base + "/backtest").read()
        assert get("/api/backtests") == {"available": [], "default": None, "strategies": {}}
        assert get("/api/backtest") == {}                                     # nothing run yet

        bt.result_path(5, tmp_path).write_text("{not json")
        assert get("/api/backtest?minutes=5") == {}                           # a corrupt file is never served

        bt.save({"summary": {"trades": 3}}, bt.result_path(5, tmp_path))
        bt.save({"summary": {"trades": 99}}, bt.result_path(1, tmp_path))
        assert get("/api/backtests")["available"] == [1, 5]
        assert get("/api/backtest?minutes=5")["summary"]["trades"] == 3
        assert get("/api/backtest?minutes=1")["summary"]["trades"] == 99
        assert get("/api/backtest")["summary"]["trades"] == 3                 # default = the configured candle size (5)
        assert get("/api/backtest?minutes=15") == {}                          # no such run
        for evil in ("../s", "5/../../x", "-1", "5;ls", "%2e%2e%2fsecret"):
            assert get("/api/backtest?minutes=" + evil)["summary"]["trades"] == 3   # junk is ignored, never a path
    finally:
        server.shutdown()
        server.server_close()


def test_result_path_is_per_candle_size(tmp_path):
    assert bt.result_path(1, tmp_path).name == "backtest_1min.json"
    assert bt.result_path(5, tmp_path).name == "backtest_5min.json"
