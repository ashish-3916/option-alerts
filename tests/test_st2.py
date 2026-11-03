"""Strategy 2: two Supertrends. Both green -> CE, both red -> PE, disagree -> flat."""
from datetime import datetime, timedelta

import pandas as pd
import pytest

from optalerts.backtest import Bar
from optalerts.backtest_st2 import find_trades_for_bars
from optalerts.strategy_st2 import CE, FLAT, PE, dual_states, latest, step
from tests.test_core import cfg


# ---------------------------------------------------------------- the rules, one candle at a time
@pytest.mark.parametrize("position,prev,state,action,new", [
    (FLAT, FLAT, CE, "ENTER", CE),            # both turn green
    (FLAT, FLAT, PE, "ENTER", PE),            # both turn red
    (FLAT, CE, FLAT, None, FLAT),             # they disagree and nothing is open: nothing to do
    (CE, CE, CE, None, CE),                   # still green: stay in
    (CE, CE, FLAT, "EXIT", FLAT),             # they disagree: get out
    (PE, PE, FLAT, "EXIT", FLAT),
    (CE, CE, PE, "EXIT+ENTER", PE),           # straight flip: out of the call, into the put
    (PE, PE, CE, "EXIT+ENTER", CE),
    (FLAT, CE, CE, None, FLAT),               # flat but already green with no change of state: never enter mid-trend
    (FLAT, PE, PE, None, FLAT),
])
def test_step_rules(position, prev, state, action, new):
    assert step(position, prev, state) == (action, new)


def test_after_an_exit_it_waits_for_a_fresh_change_of_state():
    pos, prev = CE, CE
    seq = [(FLAT, "EXIT"), (FLAT, None), (CE, "ENTER")]       # green -> disagree -> disagree -> green again
    for state, expected in seq:
        action, pos = step(pos, prev, state)
        assert action == expected
        prev = state
    assert pos == CE


# ---------------------------------------------------------------- the indicator pair
def wave():
    """Falls, rises, then falls again: both Supertrends must turn red, then green, then red."""
    c = [200 - i for i in range(60)] + [140 + 2 * i for i in range(60)] + [260 - 2 * i for i in range(60)]
    s = pd.Series(c, dtype=float)
    return s + 1, s - 1, s


def test_dual_state_follows_both_supertrends():
    h, l, c = wave()
    d = dual_states(h, l, c, cfg(st2_period=13, st2_fast_mult=2.0, st2_slow_mult=4.0))
    both_up = (d["fast_dir"] == 1) & (d["slow_dir"] == 1)
    both_down = (d["fast_dir"] == -1) & (d["slow_dir"] == -1)
    assert (d.loc[both_up, "state"] == CE).all() and (d.loc[both_down, "state"] == PE).all()
    assert (d.loc[~(both_up | both_down), "state"] == FLAT).all()
    assert {CE, PE, FLAT} <= set(d["state"])                   # the wave visits all three states
    assert d["state"].iloc[0] == FLAT                          # warm-up is never a signal


def test_latest_needs_enough_candles():
    h, l, c = wave()
    f = pd.DataFrame({"high": h, "low": l, "close": c})
    assert latest(f.iloc[:20], cfg()) is None
    s = latest(f, cfg())
    assert s.state in (CE, PE, FLAT) and s.fast_line is not None and s.slow_line is not None


# ---------------------------------------------------------------- the backtest replay
def bars_from_wave():
    h, l, c = wave()
    t0 = datetime(2026, 11, 2, 9, 15)
    out, i = [], 0
    for day in range(3):                                         # three sessions of 60 candles
        for k in range(60):
            out.append(Bar(t0 + timedelta(days=day, minutes=5 * k), c[i], h[i], l[i], c[i]))
            i += 1
    return out


def test_replayed_positions_obey_the_rules():
    bars, config = bars_from_wave(), cfg()
    states = dual_states(pd.Series([b.high for b in bars]), pd.Series([b.low for b in bars]),
                         pd.Series([b.close for b in bars]), config)["state"].tolist()
    positions = find_trades_for_bars(bars, config, bars[0].start)
    assert positions, "the wave must produce trades"
    for p in positions:
        side = p["side"]
        e, x = p["entry_i"], p["exit_i"]
        assert states[e] == side and states[e - 1] != side                     # opened on a CHANGE into green / red
        assert all(states[k] == side for k in range(e, x if p["exit_reason"] == "SIGNAL" else x + 1))   # held while it lasted
        if p["exit_reason"] == "SIGNAL":
            assert states[x] != side                                           # closed the moment they stopped agreeing
        else:
            assert p["exit_reason"] == "EOD" and bars[x].start.date() == bars[e].start.date()
        assert bars[x].start.date() == bars[e].start.date()                    # never held overnight
    spans = sorted((p["entry_i"], p["exit_i"]) for p in positions)
    assert all(a[1] <= b[0] for a, b in zip(spans, spans[1:]))                 # one position at a time


def test_nothing_opens_before_the_window_starts():
    bars, config = bars_from_wave(), cfg()
    window = bars[100].start
    assert all(bars[p["entry_i"]].start >= window for p in find_trades_for_bars(bars, config, window))
