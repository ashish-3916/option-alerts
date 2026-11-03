"""Strategy 2 on the index chart alone, measured in INDEX POINTS over a long window (default one year).

Run:  python -m optalerts.backtest_st2_points [--index NIFTY] [--days 365]      (needs today's cached Kite login)

Expired option contracts have no candles on Kite, so a year of rupee P&L is not possible. This replays the same state
machine and entry window as backtest_st2 on 5-minute index candles and reports points: CE = exit - entry, PE = entry - exit.
Entry = close of the candle where both Supertrends turn; exit = close of the candle where they stop agreeing, else the last
candle of the day. No costs, no slippage. Nothing here places an order.
"""
from __future__ import annotations

import argparse
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List

import pandas as pd

from .backtest import API_PAUSE, WARMUP_DAYS, Bar, _bars_from_kite
from .backtest_st2 import find_trades_for_bars
from .config import INDICES, ROOT, load_config
from .instruments import resolve_token
from .strategy_st2 import dual_states

CHUNK_DAYS = 90  # Kite allows at most 100 days of 5-minute candles per request


def fetch(kite, token: int, start: datetime, end: datetime) -> List[dict]:
    rows: List[dict] = []
    cur = start
    while cur < end:
        nxt = min(cur + timedelta(days=CHUNK_DAYS), end)
        rows += kite.historical_data(token, cur, nxt, "5minute")
        cur = nxt
        time.sleep(API_PAUSE)
    seen, out = set(), []
    for r in rows:  # chunk edges can repeat a candle
        if r["date"] not in seen:
            seen.add(r["date"])
            out.append(r)
    return out


def replay(bars: List[Bar], cfg, window_start: datetime, index) -> List[dict]:
    delta = timedelta(minutes=cfg.candle_minutes)
    trades = []
    for p in find_trades_for_bars(bars, cfg, window_start, index):
        eb, xb = bars[p["entry_i"]], bars[p["exit_i"]]
        if p["entry_i"] == p["exit_i"]:
            continue
        points = (xb.close - eb.close) * p["side"]
        trades.append({
            "side": "BUY_CE" if p["side"] == 1 else "BUY_PE", "entry_time": (eb.start + delta).isoformat(timespec="minutes"),
            "exit_time": (xb.start + delta).isoformat(timespec="minutes"), "entry": round(eb.close, 2),
            "exit": round(xb.close, 2), "points": round(points, 2), "exit_reason": p["exit_reason"],
            "entry_i": p["entry_i"], "exit_i": p["exit_i"],   # candle positions in `bars` (shifted in main to the saved list)
        })
    return trades


def summarize(trades: List[dict]) -> dict:
    pts = [t["points"] for t in trades]
    wins, losses = [p for p in pts if p > 0], [p for p in pts if p < 0]
    equity, peak, dd = 0.0, 0.0, 0.0
    for p in pts:
        equity += p
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    by_side = {}
    for s in ("BUY_CE", "BUY_PE"):
        sp = [t["points"] for t in trades if t["side"] == s]
        by_side[s] = {"trades": len(sp), "points": round(sum(sp), 2), "wins": sum(1 for p in sp if p > 0)}
    return {
        "trades": len(pts), "profit_trades": len(wins), "loss_trades": len(losses),
        "flat_trades": len(pts) - len(wins) - len(losses),
        "win_rate": round(100 * len(wins) / len(pts), 1) if pts else 0.0,
        "net_points": round(sum(pts), 2), "points_won": round(sum(wins), 2), "points_lost": round(sum(losses), 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else 0.0,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else 0.0,
        "best": max(pts, default=0.0), "worst": min(pts, default=0.0), "max_drawdown_points": round(dd, 2),
        "by_side": by_side,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Strategy 2 backtest in index points over a long window (no orders are placed).")
    ap.add_argument("--index", default="NIFTY")
    ap.add_argument("--days", type=int, default=365)
    args = ap.parse_args()

    from .auth import get_kite
    cfg = replace(load_config(), candle_minutes=5)
    index = INDICES[args.index]
    kite = get_kite(cfg)
    now = datetime.now()
    window_start = now - timedelta(days=args.days)
    token = resolve_token(kite, index, {})
    hist = fetch(kite, token, window_start - timedelta(days=WARMUP_DAYS), now)
    bars = _bars_from_kite(hist, now, cfg.candle_minutes)
    days = len({b.start.date() for b in bars if b.start >= window_start})
    trades = replay(bars, cfg, window_start, index)
    s = summarize(trades)
    # candles and both Supertrend lines for the dashboard's trade charts (only the window; warm-up candles are left out)
    d = dual_states(pd.Series([b.high for b in bars]), pd.Series([b.low for b in bars]), pd.Series([b.close for b in bars]), cfg)
    first = next(i for i, b in enumerate(bars) if b.start >= window_start)
    line = lambda v: None if pd.isna(v) else round(float(v), 2)
    chart = [[b.start.isoformat(timespec="minutes"), b.open, b.high, b.low, b.close, line(d["fast_line"].iloc[i]), line(d["slow_line"].iloc[i])]
             for i, b in enumerate(bars) if i >= first]
    for t in trades:
        t["entry_i"] -= first
        t["exit_i"] -= first
    out = ROOT / "data" / f"backtest_st2_{args.index.lower()}_{args.days}d_points.json"
    out.write_text(json.dumps({"index": args.index, "days": args.days, "trading_days": days, "from": window_start.isoformat(timespec="seconds"),
                               "to": now.isoformat(timespec="seconds"), "summary": s, "trades": trades,
                               "candle_columns": ["t", "o", "h", "l", "c", "fast", "slow"], "candles": chart},
                              separators=(",", ":")))
    print(f"{args.index}: {len(bars)} candles, {days} trading days in window")
    print(json.dumps(s, indent=1))
    print("saved to", out)


if __name__ == "__main__":
    main()
