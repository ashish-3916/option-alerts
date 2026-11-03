"""Backtest Strategy 2 (dual Supertrend) on the last N days of real Kite candles. Nothing here places an order.

Run:  python -m optalerts.backtest_st2 [--strategy st2|st3] [--days 7] [--lots 2] [--candle-minutes 5]      (needs today's cached Kite login)

What is replayed
  * States:  Supertrend(13, 2) and Supertrend(13, 4) on the index candles (5-minute by default). Both up = hold a CE, both down =
             hold a PE, disagree = flat.
  * Entry:   option price at the close of the candle where the state turns up or down (a CHANGE of state only).
  * Exit:    the close of the first candle whose state is no longer the one the position was opened in, else the last
             candle of the day. There is no stop or target.
  * P&L:     (exit - entry) x contract multiplier x lots, using real historical option candles.
Charges and slippage are NOT included (the same simplification as the Strategy 1 backtest), so real results would be lower.
"""
from __future__ import annotations

import argparse
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

from .backtest import (API_PAUSE, WARMUP_DAYS, Bar, OptionSeries, _bars_from_kite, result_path, save, summarize)
from .config import INDICES, Config, Index, entry_allowed, load_config
from .instruments import load_options, pick_option, resolve_token
from .config import dual_params
from .strategy_st2 import FLAT, dual_states, step, warmup_candles

ASSUMPTIONS = [
    "Both Supertrends are computed on real index candles with the same code the live app uses. A position "
    "opens only when the combined state CHANGES to both-green or both-red, so a trend already under way at the start "
    "of the window or of a new day is not entered mid-way.",
    "Entry = option price at the close of that candle. Exit = close of the first candle where the two Supertrends no "
    "longer agree (or flip to the opposite colour), else the last candle of that day. There is no fixed stop or target.",
    "Option prices are real historical 5-minute candles of the ATM contract (nearest still-listed expiry). An illiquid "
    "candle with no trades carries its last price forward within the day.",
    "Commodities (GOLD, SILVER, CRUDEOIL) are tracked through the futures contract their nearest options sit on, and "
    "their P&L per lot uses the contract multiplier (GOLD 100, SILVER 30, CRUDEOIL 100) taken from MCX contract "
    "specifications, because Kite lists every MCX lot size as 1. Check these against your own contract notes.",
    "Trades are one at a time per index. Charges, taxes, slippage and bid-ask spread are NOT included. Real results would be lower.",
    "A short window is a small sample. These results are not a prediction of future performance.",
]


def find_trades_for_bars(bars: List[Bar], cfg: Config, window_start: datetime, index: Optional[Index] = None,
                         strategy: str = "st2") -> List[dict]:
    """Replay the state machine over one index's candles. Returns position records:
    {side, entry_i, exit_i, exit_reason}, indexes into `bars`. Entries on the last candle of a day are dropped."""
    frame = pd.DataFrame({"high": [b.high for b in bars], "low": [b.low for b in bars], "close": [b.close for b in bars]})
    states = dual_states(frame["high"], frame["low"], frame["close"], cfg, strategy)["state"].tolist()
    warm = warmup_candles(cfg, strategy)
    out: List[dict] = []
    position, entry_i, prev = FLAT, None, FLAT
    for i, b in enumerate(bars):
        if i > 0 and bars[i - 1].start.date() != b.start.date() and position != FLAT:
            # defensive: the previous day's last candle already closed it, so this should never run
            out.append({"side": position, "entry_i": entry_i, "exit_i": i - 1, "exit_reason": "EOD"})
            position = FLAT
        state = states[i]
        if i < warm or b.start < window_start:
            prev = state
            continue
        action, new_pos = step(position, prev, state)
        if (action and "ENTER" in action and index is not None
                and not entry_allowed(index, b.start + timedelta(minutes=cfg.candle_minutes), cfg.no_trade_minutes)):
            action, new_pos = ("EXIT" if action.startswith("EXIT") else None), FLAT  # no entries near the open / close
        if action and action.startswith("EXIT"):
            out.append({"side": position, "entry_i": entry_i, "exit_i": i, "exit_reason": "SIGNAL"})
        if action and "ENTER" in action:
            entry_i = i
        position, prev = new_pos, state
        last_of_day = i + 1 >= len(bars) or bars[i + 1].start.date() != b.start.date()
        if last_of_day and position != FLAT:
            out.append({"side": position, "entry_i": entry_i, "exit_i": i, "exit_reason": "EOD"})
            position = FLAT
    return out


def run(kite, cfg: Config, days: int = 7, lots: int = 2, now: Optional[datetime] = None, log=print, strategy: str = "st2") -> dict:
    now = now or datetime.now()
    window_start = now - timedelta(days=days)
    interval = f"{cfg.candle_minutes}minute" if cfg.candle_minutes > 1 else "minute"
    delta = timedelta(minutes=cfg.candle_minutes)
    dumps: Dict[str, list] = {}
    trades: List[dict] = []
    skipped: Dict[str, int] = {}
    entries = 0
    trading_days = 0
    option_cache: Dict[str, Optional[OptionSeries]] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    def option_series(opt: dict) -> Optional[OptionSeries]:
        sym = opt["tradingsymbol"]
        if sym not in option_cache:
            try:
                rows = kite.historical_data(int(opt["instrument_token"]), window_start - timedelta(days=1), now, interval)
                option_cache[sym] = OptionSeries([(r["date"].replace(tzinfo=None), float(r["close"])) for r in rows])
            except Exception as e:
                log(f"  {sym}: option candles unavailable ({type(e).__name__}: {e})")
                option_cache[sym] = None
            time.sleep(API_PAUSE)
        return option_cache[sym]

    for name in cfg.underlyings:
        index = INDICES[name]
        try:
            token = resolve_token(kite, index, dumps)
            hist = kite.historical_data(token, window_start - timedelta(days=WARMUP_DAYS), now, interval)
            options = load_options(kite, index.name, index.option_exchange)
        except Exception as e:
            log(f"[{name}] SKIPPED, setup failed: {type(e).__name__}: {e}")
            continue
        time.sleep(API_PAUSE)
        bars = _bars_from_kite(hist, now, cfg.candle_minutes)
        trading_days = max(trading_days, len({b.start.date() for b in bars if b.start >= window_start}))
        positions = find_trades_for_bars(bars, cfg, window_start, index, strategy)
        entries += len(positions)
        log(f"[{name}] {len(bars)} candles, {len(positions)} positions in the last {days} days")
        for p in positions:
            eb, xb = bars[p["entry_i"]], bars[p["exit_i"]]
            side = "BUY_CE" if p["side"] == 1 else "BUY_PE"
            if p["entry_i"] == p["exit_i"]:
                skip("no_time_to_exit")  # opened on the last candle of the day
                continue
            opt = pick_option(options, eb.close, side, index.strike_step, today=now.date())
            if opt is None:
                skip("no_option_contract")
                continue
            series = option_series(opt)
            entry_prem = series.exact(eb.start) if series else None
            if entry_prem is None or entry_prem <= 0:
                skip("no_option_data")
                continue
            exit_prem = series.at_or_before(xb.start)
            if exit_prem is None:
                skip("no_exit_price")
                continue
            multiplier = index.multiplier or int(opt["lot_size"])
            qty = multiplier * lots
            entry_time, exit_time = eb.start + delta, xb.start + delta
            pnl = (exit_prem - entry_prem) * qty
            trades.append({
                "underlying": opt.get("name"), "side": side, "tradingsymbol": opt["tradingsymbol"],
                "expiry": str(opt["expiry"]), "strike": float(opt["strike"]),
                "lot_size": multiplier, "lots": lots, "qty": qty,
                "entry_time": entry_time.isoformat(timespec="seconds"), "exit_time": exit_time.isoformat(timespec="seconds"),
                "entry_premium": round(entry_prem, 2), "exit_premium": round(exit_prem, 2),
                "exit_reason": p["exit_reason"], "pnl": round(pnl, 2), "pnl_pct": round((exit_prem / entry_prem - 1) * 100, 2),
                "hold_minutes": int((exit_time - entry_time).total_seconds() // 60),
                "spot": round(eb.close, 2), "exit_spot": round(xb.close, 2), "trend": None, "confirmed": False,
            })
    trades.sort(key=lambda t: t["entry_time"])
    return {
        "strategy": strategy, "generated_at": datetime.now().isoformat(timespec="seconds"),
        "days": days, "lots": lots, "trading_days": trading_days,
        "period": {"from": window_start.isoformat(timespec="seconds"), "to": now.isoformat(timespec="seconds")},
        "params": {
            "underlyings": list(cfg.underlyings), "candle_minutes": cfg.candle_minutes, "st2_period": cfg.st2_period,
            "st2_fast_mult": cfg.st2_fast_mult, "st2_slow_mult": cfg.st2_slow_mult,
            "dual": dict(zip(("fast_period", "fast_mult", "slow_period", "slow_mult"), dual_params(cfg, strategy))),
        },
        "signals_total": entries, "skipped": skipped, "assumptions": ASSUMPTIONS, "trades": trades,
        **summarize(trades),
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Backtest the dual Supertrend strategy on recent 5-minute candles (no orders are placed).")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--lots", type=int, default=2)
    ap.add_argument("--strategy", choices=("st2", "st3"), default="st2", help="st2 = Supertrend (13,2)/(13,4), st3 = (7,2)/(10,3)")
    ap.add_argument("--candle-minutes", type=int, default=5, help="candle size for this run only; the live app stays on CANDLE_MINUTES")
    ap.add_argument("--out", type=Path, help="result file (default: data/backtest_st2_<N>min.json, which the dashboard shows)")
    args = ap.parse_args()

    from .auth import get_kite
    cfg = replace(load_config(), candle_minutes=args.candle_minutes)  # 5 unless asked; the live app is not affected
    result = run(get_kite(cfg), cfg, args.days, args.lots, strategy=args.strategy)
    out = args.out or result_path(cfg.candle_minutes, strategy=args.strategy)
    save(result, out)
    s = result["summary"]
    print(f"\n{s['trades']} trades | total P&L ₹{s['total_pnl']:,.2f} | win rate {s['win_rate']}% | max drawdown ₹{s['max_drawdown']:,.2f}")
    print("by exit:", s["by_exit"], "| by index:", [(r["name"], r["trades"], r["pnl"]) for r in result["by_index"]])
    if result["skipped"]:
        print("skipped:", result["skipped"])
    print(f"saved to {out}")


if __name__ == "__main__":
    main()
