"""GOLD / SILVER / CRUDEOIL: MCX options sit on a futures contract, and Kite lists every MCX lot size as 1."""
from datetime import date

from optalerts.backtest import simulate_trade
from optalerts.config import INDICES
from optalerts.instruments import pick_option, resolve_underlying
from optalerts.levels import compute_levels
from tests.test_backtest import OPT, base_bars, series, signal_for
from tests.test_core import cfg

TODAY = date(2026, 11, 3)


class DumpKite:
    def __init__(self, rows):
        self.rows, self.calls = rows, 0

    def instruments(self, exchange):
        self.calls += 1
        return self.rows


def fut(sym, expiry, token, name="GOLD"):
    return {"name": name, "instrument_type": "FUT", "expiry": expiry, "tradingsymbol": sym, "instrument_token": token, "segment": "MCX-FUT"}


def opt(expiry, name="GOLD", strike=138000.0, typ="CE"):
    return {"name": name, "instrument_type": typ, "expiry": expiry, "strike": strike, "tradingsymbol": f"{name}{typ}", "instrument_token": 9}


def test_commodities_are_configured_with_their_mcx_contract_details():
    g, s, c = INDICES["GOLD"], INDICES["SILVER"], INDICES["CRUDEOIL"]
    assert all(i.spot_exchange == i.option_exchange == "MCX" and i.kind == "future" for i in (g, s, c))
    assert (g.strike_step, s.strike_step, c.strike_step) == (500, 1000, 50)
    assert (g.multiplier, s.multiplier, c.multiplier) == (100, 30, 100)
    assert INDICES["NIFTY"].kind == "index" and INDICES["NIFTY"].multiplier is None


def test_streams_the_future_the_nearest_option_series_sits_on():
    # GOLD options expire 27 Nov but the November future is gone: they are options on the December future
    rows = [fut("GOLD26DECFUT", date(2026, 12, 4), 11), fut("GOLD27FEBFUT", date(2027, 2, 5), 12), opt(date(2026, 11, 27)), opt(date(2026, 12, 31))]
    assert resolve_underlying(DumpKite(rows), INDICES["GOLD"], {}, TODAY) == (11, "GOLD26DECFUT")


def test_picks_the_nearer_future_when_it_still_covers_the_option_expiry():
    rows = [fut("CRUDEOIL26NOVFUT", date(2026, 11, 19), 21, "CRUDEOIL"), fut("CRUDEOIL26DECFUT", date(2026, 12, 18), 22, "CRUDEOIL"),
            opt(date(2026, 11, 17), "CRUDEOIL")]
    assert resolve_underlying(DumpKite(rows), INDICES["CRUDEOIL"], {}, TODAY)[1] == "CRUDEOIL26NOVFUT"


def test_other_commodities_and_expired_futures_are_ignored():
    rows = [fut("GOLDM26NOVFUT", date(2026, 11, 5), 1, "GOLDM"), fut("GOLD26OCTFUT", date(2026, 10, 5), 2),
            fut("GOLD26DECFUT", date(2026, 12, 4), 3), opt(date(2026, 11, 27)), opt(date(2026, 11, 5), "GOLDM")]
    assert resolve_underlying(DumpKite(rows), INDICES["GOLD"], {}, TODAY) == (3, "GOLD26DECFUT")


def test_instrument_dump_is_downloaded_once_per_exchange():
    kite = DumpKite([fut("GOLD26DECFUT", date(2026, 12, 4), 3), opt(date(2026, 11, 27))])
    dumps = {}
    resolve_underlying(kite, INDICES["GOLD"], dumps, TODAY)
    resolve_underlying(kite, INDICES["GOLD"], dumps, TODAY)
    assert kite.calls == 1


def test_atm_strike_uses_the_commodity_step():
    import pandas as pd
    df = pd.DataFrame([opt(date(2026, 11, 27), strike=k, typ=t) for k in (138000.0, 138500.0, 139000.0) for t in ("CE", "PE")])
    assert pick_option(df, 138260.0, "BUY_CE", INDICES["GOLD"].strike_step, TODAY)["strike"] == 138500.0
    assert pick_option(df, 138240.0, "BUY_PE", INDICES["GOLD"].strike_step, TODAY)["strike"] == 138000.0


def test_option_levels_round_to_the_commodity_tick():
    lv = compute_levels("BUY_CE", 100.0, 101.0, 99.0, 98.0, 103.0, 108.0, 2000.13, cfg(), tick=0.5)
    assert lv.target_premium % 0.5 == 0 and lv.stop_premium % 0.5 == 0
    nse = compute_levels("BUY_CE", 100.0, 101.0, 99.0, 98.0, 103.0, 108.0, 100.13, cfg())
    assert round(nse.target_premium * 20) == nse.target_premium * 20           # the NSE 0.05 default is unchanged


def test_pnl_uses_the_contract_multiplier_not_kites_lot_size_of_one():
    bars = base_bars()
    i, sig = signal_for(bars)
    from tests.test_backtest import bar
    bars += [bar(21, 98.0, hi=sig.bb_mid + 1, lo=95.0)]
    s = series(bars, i, {0: 2000.0, 1: 2100.0})
    gold = dict(OPT, name="GOLD", lot_size=1)
    trade, why = simulate_trade(bars, i, sig, gold, s, cfg(), lots=2, multiplier=100, tick=0.5)
    assert why is None and trade["exit_reason"] == "TARGET"
    assert trade["lot_size"] == 100 and trade["qty"] == 200 and trade["pnl"] == 100 * 200        # +100 per unit x 2 lots x 100
    plain, _ = simulate_trade(bars, i, sig, gold, s, cfg(), lots=2)                               # no multiplier: falls back to lot_size
    assert plain["lot_size"] == 1 and plain["pnl"] == 100 * 2


def test_streamed_contract_is_remembered_and_updated_for_the_charts(tmp_path):
    from optalerts import store
    db = tmp_path / "s.db"
    assert store.get_contracts(db) == {}
    store.set_contract("GOLD", "GOLD26DECFUT", db)
    store.set_contract("NIFTY", "NIFTY 50", db)
    store.set_contract("GOLD", "GOLD27FEBFUT", db)                       # a later start rolled to the next contract
    assert store.get_contracts(db) == {"GOLD": "GOLD27FEBFUT", "NIFTY": "NIFTY 50"}
