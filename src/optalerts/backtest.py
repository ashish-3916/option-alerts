"""Backtest the live strategy on the last N days of real Kite candles. Nothing here places an order.

Run:  python -m optalerts.backtest [--days 7] [--lots 2]      (needs today's cached Kite login)

What is replayed
  * Setups:  the exact live `evaluate()` on index candles of the strategy size (5-minute), one closed candle at a time.
  * Confirm: optional. The first confirm-size candle (1-minute) after the setup candle closes must be red (PE) /
             green (CE), else the setup is dropped.
  * Entry:   option price at the close of the candle the live alert would fire on (the setup candle, or the
             confirmation candle when confirmation is on).
  * Exit:    the first later candle, same day, where the INDEX touches the suggested stop or target
             (stop wins if one candle touches both); otherwise the last candle of the day.
             Target/end-of-day: sold at that candle's close. Stop: the lower of that close and the
             planned stop premium, so a stop never shows a gain.
  * P&L:     (exit - entry) x lot_size x lots, using real historical option candles.
Charges and slippage are NOT included, so real results would be lower.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from .config import INDICES, ROOT, Config, entry_allowed, for_candles, load_config
from .instruments import load_options, pick_option, resolve_token
from .levels import TICK, compute_levels
from .strategy import Signal, confirm, evaluate

RESULT_DIR = ROOT / "data"
WARMUP_DAYS = 6    # extra history before the window so indicators have settled on day one
API_PAUSE = 0.4    # Kite allows ~3 historical requests/second

ASSUMPTIONS = [
    "Setups come from the same strategy code the live app uses, on real index candles of the strategy size.",
    "Option prices are real historical candles of the suggested contract. Entry = close of the candle the alert "
    "fires on (the setup candle, or the confirmation candle when confirmation is on).",
    "Entries and exits are walked on the finest candles used (the confirmation size, 1-minute by default) for every "
    "variant, so the comparison between variants is like for like.",
    "Exit = first later candle that touches the index stop or target (stop first if one candle touches both), "
    "else the last candle of that day. Target and end-of-day sell at that candle's close, so intra-candle moves "
    "are not captured. A stop sells at the lower of the close and the planned stop premium (estimated with an "
    "assumed option delta), so a stop never shows a gain.",
    "Kite does not keep expired option contracts, so each signal is matched to the nearest expiry that is still "
    "listed today. The live app picks the nearest expiry at signal time, which may have been an earlier one.",
    "Trades are independent: each signal is taken (2 lots by default) even if an earlier one is still open.",
    "Charges, taxes, slippage and bid-ask spread are NOT included. Real results would be lower.",
    "Lot size is read from Kite's instrument data (current lot size, applied to the whole window).",
    "Commodities (GOLD, SILVER, CRUDEOIL) are tracked through the futures contract their nearest options sit on, and "
    "their P&L per lot uses the contract multiplier (GOLD 100, SILVER 30, CRUDEOIL 100) taken from MCX contract "
    "specifications, because Kite lists every MCX lot size as 1. Check these against your own contract notes.",
    "A short window is a small sample. These results are not a prediction of future performance.",
]


@dataclass
class Bar:
    start: datetime
    open: float
    high: float
    low: float
    close: float


class OptionSeries:
    """An option's 5-minute closes, with exact and same-day carry-forward lookups."""

    def __init__(self, rows: List[Tuple[datetime, float]]):
        rows = sorted(rows)
        self.starts = [r[0] for r in rows]
        self.closes = [r[1] for r in rows]

    def exact(self, ts: datetime) -> Optional[float]:
        i = bisect_left(self.starts, ts)
        return self.closes[i] if i < len(self.starts) and self.starts[i] == ts else None

    def at_or_before(self, ts: datetime) -> Optional[float]:
        """Last close at or before ts on the same day (an illiquid candle with no trades carries forward)."""
        i = bisect_right(self.starts, ts) - 1
        if i < 0 or self.starts[i].date() != ts.date():
            return None
        return self.closes[i]


def result_path(candle_minutes: int, directory: Path = RESULT_DIR, strategy: str = "bbrsi") -> Path:
    """One result file per strategy and candle size. Strategy 1 keeps its original file name."""
    if strategy == "bbrsi":
        return directory / f"backtest_{candle_minutes}min.json"
    return directory / f"backtest_{strategy}_{candle_minutes}min.json"


def find_signals(bars: List[Bar], cfg: Config, window_start: datetime) -> List[Tuple[int, Signal]]:
    """Replay the live strategy candle by candle; only candles inside the window can produce signals."""
    highs: List[float] = []
    lows: List[float] = []
    closes: List[float] = []
    out: List[Tuple[int, Signal]] = []
    for i, b in enumerate(bars):
        highs.append(b.high)
        lows.append(b.low)
        closes.append(b.close)
        if b.start < window_start:
            continue
        sig = evaluate(pd.DataFrame({"high": highs, "low": lows, "close": closes}), b.start, cfg)
        if sig is not None:
            out.append((i, sig))
    return out


def plan_entry(
    setup_bar: Bar, sig: Signal, exec_index: Dict[datetime, int], exec_bars: List[Bar], cfg: Config,
    strategy_minutes: int, exec_minutes: int,
) -> Tuple[Optional[int], Optional[Signal], Optional[str]]:
    """Where does this setup become an entry? Returns (exec bar index, signal to trade, reason when none).
    Reasons: "unconfirmed" (wrong colour, a normal outcome), "no_entry_candle" (missing data)."""
    closed_at = setup_bar.start + timedelta(minutes=strategy_minutes)  # when the setup candle closed
    if cfg.confirm_candle:
        i = exec_index.get(closed_at)  # the first confirm-size candle after the setup candle
        if i is None:
            return None, None, "no_entry_candle"
        b = exec_bars[i]
        conf = confirm(sig, b.open, b.high, b.low, b.close)
        return (i, conf, None) if conf is not None else (None, None, "unconfirmed")
    i = exec_index.get(closed_at - timedelta(minutes=exec_minutes))  # the candle that ends as the setup closes
    return (i, sig, None) if i is not None else (None, None, "no_entry_candle")


def simulate_trade(
    bars: List[Bar], i: int, sig: Signal, opt: dict, series: Optional[OptionSeries],
    cfg: Config, lots: int, candle_minutes: int = 5, multiplier: Optional[int] = None, tick: float = TICK,
) -> Tuple[Optional[dict], Optional[str]]:
    """Walk one signal forward. Returns (trade, None) or (None, skip_reason)."""
    if series is None:
        return None, "no_option_data"
    entry_bar = bars[i]
    entry_prem = series.exact(entry_bar.start)
    if entry_prem is None or entry_prem <= 0:
        return None, "no_option_data"

    day = entry_bar.start.date()
    fwd = [b for b in bars[i + 1:] if b.start.date() == day]
    if not fwd:
        return None, "no_time_to_exit"

    hi = sig.candle_high if sig.candle_high is not None else entry_bar.high
    lo = sig.candle_low if sig.candle_low is not None else entry_bar.low
    lv = compute_levels(sig.side, sig.spot, hi, lo,
                        sig.bb_lower, sig.bb_mid, sig.bb_upper, entry_prem, cfg, tick)
    exit_bar, reason = fwd[-1], "EOD"
    for b in fwd:
        if sig.side == "BUY_CE":
            stop_hit, target_hit = b.low <= lv.stop_spot, b.high >= lv.target_spot
        else:
            stop_hit, target_hit = b.high >= lv.stop_spot, b.low <= lv.target_spot
        if stop_hit:  # conservative: if one candle touches both, assume the stop came first
            exit_bar, reason = b, "STOP"
            break
        if target_hit:
            exit_bar, reason = b, "TARGET"
            break

    exit_prem = series.at_or_before(exit_bar.start)
    if exit_prem is None:
        return None, "no_exit_price"
    if reason == "STOP" and lv.stop_premium is not None:
        # A stop order fills near its level even if the candle later reverses. The candle close alone could
        # show a "stop" that made money, so a stop never fills better than the planned stop premium
        # (it fills at the worse actual close when the option gapped through).
        exit_prem = min(exit_prem, lv.stop_premium)

    lot_size = multiplier or int(opt["lot_size"])  # MCX: Kite lists lot_size 1, the contract multiplier is configured
    qty = lot_size * lots
    delta = timedelta(minutes=candle_minutes)
    entry_time = entry_bar.start + delta   # the candle has just closed: this is when the alert fires
    exit_time = exit_bar.start + delta
    pnl = (exit_prem - entry_prem) * qty
    return {
        "underlying": opt.get("name"), "side": sig.side, "tradingsymbol": opt["tradingsymbol"],
        "expiry": str(opt["expiry"]), "strike": float(opt["strike"]),
        "lot_size": lot_size, "lots": lots, "qty": qty,
        "entry_time": entry_time.isoformat(timespec="seconds"), "exit_time": exit_time.isoformat(timespec="seconds"),
        "entry_premium": round(entry_prem, 2), "exit_premium": round(exit_prem, 2),
        "exit_reason": reason, "pnl": round(pnl, 2), "pnl_pct": round((exit_prem / entry_prem - 1) * 100, 2),
        "hold_minutes": int((exit_time - entry_time).total_seconds() // 60),
        "spot": round(sig.spot, 2), "stop_spot": lv.stop_spot, "target_spot": lv.target_spot,
        "risk_reward": lv.risk_reward, "confirmed": sig.confirmed,
    }, None


def summarize(trades: List[dict]) -> dict:
    pnls = [t["pnl"] for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_profit, gross_loss = sum(wins), sum(losses)

    cum = peak = max_dd = 0.0
    equity = []
    for t in sorted(trades, key=lambda t: t["exit_time"]):
        cum += t["pnl"]
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        equity.append({"t": t["exit_time"], "pnl": round(cum, 2)})

    n = len(trades)
    summary = {
        "trades": n, "wins": len(wins), "losses": len(losses), "flat": n - len(wins) - len(losses),
        "win_rate": round(len(wins) / n * 100, 1) if n else 0.0,
        "total_pnl": round(sum(pnls), 2),
        "gross_profit": round(gross_profit, 2), "gross_loss": round(gross_loss, 2),
        "profit_factor": round(gross_profit / -gross_loss, 2) if gross_loss < 0 else None,
        "avg_win": round(gross_profit / len(wins), 2) if wins else 0.0,
        "avg_loss": round(gross_loss / len(losses), 2) if losses else 0.0,
        "best": round(max(pnls), 2) if pnls else 0.0, "worst": round(min(pnls), 2) if pnls else 0.0,
        "max_drawdown": round(max_dd, 2),
        "avg_hold_minutes": round(sum(t["hold_minutes"] for t in trades) / n) if n else 0,
        "by_exit": {r: sum(1 for t in trades if t["exit_reason"] == r) for r in ("TARGET", "STOP", "SIGNAL", "EOD")},
    }
    by_index = []
    for name in dict.fromkeys(t["underlying"] for t in trades):
        sub = [t for t in trades if t["underlying"] == name]
        w = sum(1 for t in sub if t["pnl"] > 0)
        by_index.append({"name": name, "trades": len(sub), "wins": w,
                         "win_rate": round(w / len(sub) * 100, 1), "pnl": round(sum(t["pnl"] for t in sub), 2)})
    return {"summary": summary, "by_index": by_index, "equity": equity}


def _bars_from_kite(hist: List[dict], now: datetime, candle_minutes: int) -> List[Bar]:
    """Kite candles carry IST tzinfo; drop it, and drop a candle that has not closed yet."""
    bars = [Bar(c["date"].replace(tzinfo=None), float(c["open"]), float(c["high"]), float(c["low"]), float(c["close"]))
            for c in hist]
    return [b for b in bars if b.start + timedelta(minutes=candle_minutes) <= now]


def run(kite, cfg: Config, days: int = 7, lots: int = 2, now: Optional[datetime] = None, log=print) -> dict:
    """Backtest `cfg`. The same window is also run with every combination of the Supertrend and confirmation-candle
    filters, for a like-for-like comparison. `cfg` decides which of them is the headline result."""
    now = now or datetime.now()
    window_start = now - timedelta(days=days)
    minutes = lambda m: f"{m}minute" if m > 1 else "minute"
    interval = minutes(cfg.candle_minutes)
    # entries/exits use the finest candle in play: the confirmation size when it is finer than the strategy size
    exec_minutes = min(cfg.candle_minutes, cfg.confirm_minutes)
    exec_interval = minutes(exec_minutes)
    dumps: Dict[str, list] = {}

    # fetch each index's candles and option chain once; both variants reuse them
    market = []
    for name in cfg.underlyings:
        index = INDICES[name]
        try:
            token = resolve_token(kite, index, dumps)
            hist = kite.historical_data(token, window_start - timedelta(days=WARMUP_DAYS), now, interval)
            options = load_options(kite, index.name, index.option_exchange)
            time.sleep(API_PAUSE)
            if exec_minutes != cfg.candle_minutes:
                fine = kite.historical_data(token, window_start - timedelta(days=1), now, exec_interval)
                time.sleep(API_PAUSE)
            else:
                fine = None
        except Exception as e:
            log(f"[{name}] SKIPPED, setup failed: {type(e).__name__}: {e}")
            continue
        time.sleep(API_PAUSE)
        bars = _bars_from_kite(hist, now, cfg.candle_minutes)
        exec_bars = bars if fine is None else _bars_from_kite(fine, now, exec_minutes)
        market.append((name, index, bars, exec_bars, options))
    trading_days = max(
        (len({b.start.date() for b in bars if b.start >= window_start}) for _, _, bars, _, _ in market), default=0)

    option_cache: Dict[str, Optional[OptionSeries]] = {}

    def option_series(opt: dict) -> Optional[OptionSeries]:
        sym = opt["tradingsymbol"]
        if sym not in option_cache:
            try:
                rows = kite.historical_data(int(opt["instrument_token"]), window_start - timedelta(days=1), now, exec_interval)
                option_cache[sym] = OptionSeries([(r["date"].replace(tzinfo=None), float(r["close"])) for r in rows])
            except Exception as e:
                log(f"  {sym}: option candles unavailable ({type(e).__name__}: {e})")
                option_cache[sym] = None
            time.sleep(API_PAUSE)
        return option_cache[sym]

    def backtest(variant: Config, label: str) -> dict:
        trades: List[dict] = []
        skipped: Dict[str, int] = {}
        signals_total = unconfirmed = 0

        def skip(reason: str) -> None:
            skipped[reason] = skipped.get(reason, 0) + 1

        for name, index, bars, exec_bars, options in market:
            signals = find_signals(bars, variant, window_start)
            signals_total += len(signals)
            log(f"[{label}] [{name}] {len(bars)} candles, {len(signals)} setups in the last {days} days")
            exec_index = {b.start: k for k, b in enumerate(exec_bars)}
            for i, setup in signals:
                k, sig, why = plan_entry(bars[i], setup, exec_index, exec_bars, variant, cfg.candle_minutes, exec_minutes)
                if k is None:
                    if why == "unconfirmed":
                        unconfirmed += 1
                    else:
                        skip(why)
                    continue
                if not entry_allowed(index, exec_bars[k].start + timedelta(minutes=exec_minutes), cfg.no_trade_minutes):
                    skip("outside_window")
                    continue
                opt = pick_option(options, sig.spot, sig.side, index.strike_step, today=now.date())
                if opt is None:
                    skip("no_option_contract")
                    continue
                trade, reason = simulate_trade(exec_bars, k, sig, opt, option_series(opt), variant, lots, exec_minutes,
                                              index.multiplier, index.tick)
                if trade is None:
                    skip(reason)
                else:
                    trade["trend"] = sig.trend
                    trades.append(trade)
        trades.sort(key=lambda t: t["entry_time"])
        return {"trades": trades, "skipped": skipped, "signals_total": signals_total, "unconfirmed": unconfirmed}

    def variant_label(st: bool, cf: bool) -> str:
        parts = ["Bollinger + RSI"] + (["Supertrend"] if st else []) + ([f"{cfg.confirm_minutes}-min confirm candle"] if cf else [])
        return " + ".join(parts)

    ran = {}
    for st in (False, True):
        for cf in (False, True):
            ran[(st, cf)] = backtest(replace(cfg, supertrend=st, confirm_candle=cf), variant_label(st, cf))
    current = (cfg.supertrend, cfg.confirm_candle)
    main = ran[current]
    variants = [
        {"label": variant_label(st, cf), "supertrend": st, "confirm": cf, "current": (st, cf) == current,
         "signals_total": res["signals_total"], "unconfirmed": res["unconfirmed"], "skipped": res["skipped"],
         **summarize(res["trades"])}
        for (st, cf), res in ran.items()
    ]

    assumptions = list(ASSUMPTIONS)
    assumptions.insert(1, f"Supertrend({cfg.st_period}, {cfg.st_mult:g}) filter: a buy-the-dip CE needs an uptrend and a "
                          "fade-the-rally PE needs a downtrend, read on the candle before the setup candle.")
    assumptions.insert(2, f"Confirmation candle ({cfg.confirm_minutes}-minute): after the setup candle closes, the first "
                          f"{cfg.confirm_minutes}-minute candle must be red for a PE / green for a CE, otherwise the setup is "
                          "dropped. Entry is at that candle's close and the stop sits beyond both candles. All four "
                          "combinations of the two filters are run on the same data.")
    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "days": days, "lots": lots, "trading_days": trading_days,
        "period": {"from": window_start.isoformat(timespec="seconds"), "to": now.isoformat(timespec="seconds")},
        "params": {
            "underlyings": list(cfg.underlyings), "candle_minutes": cfg.candle_minutes,
            "bb_period": cfg.bb_period, "bb_std": cfg.bb_std, "rsi_period": cfg.rsi_period,
            "rsi_oversold": cfg.rsi_oversold, "rsi_overbought": cfg.rsi_overbought,
            "sl_buffer": cfg.sl_buffer, "supertrend": cfg.supertrend, "st_period": cfg.st_period, "st_mult": cfg.st_mult,
            "confirm_candle": cfg.confirm_candle, "confirm_minutes": cfg.confirm_minutes,
        },
        "signals_total": main["signals_total"], "unconfirmed": main["unconfirmed"], "skipped": main["skipped"],
        "assumptions": assumptions, "trades": main["trades"], "variants": variants,
        **summarize(main["trades"]),
    }


def save(result: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(result))
    os.replace(tmp, path)  # the dashboard never sees a half-written file


def main() -> None:
    ap = argparse.ArgumentParser(description="Backtest the strategy on recent real candles (no orders are placed).")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--lots", type=int, default=2)
    ap.add_argument("--supertrend", choices=("on", "off"), help="override SUPERTREND from .env for this run")
    ap.add_argument("--candle-minutes", type=int, help="override CANDLE_MINUTES from .env for this run (e.g. 1)")
    ap.add_argument("--confirm", choices=("on", "off"), help="override CONFIRM_CANDLE from .env for this run")
    ap.add_argument("--confirm-minutes", type=int, help="override CONFIRM_MINUTES from .env for this run")
    ap.add_argument("--out", type=Path, help="result file (default: data/backtest_<N>min.json, which the dashboard shows)")
    args = ap.parse_args()

    from .auth import get_kite
    cfg = load_config()
    if args.supertrend:
        cfg = replace(cfg, supertrend=args.supertrend == "on")
    if args.candle_minutes:
        cfg = replace(cfg, candle_minutes=args.candle_minutes)
    if args.confirm:
        cfg = replace(cfg, confirm_candle=args.confirm == "on")
    if args.confirm_minutes:
        cfg = replace(cfg, confirm_minutes=args.confirm_minutes)
    cfg = for_candles(cfg, cfg.candle_minutes)   # the RSI settings of that candle size (1-minute: RSI 7, 20 / 80)
    result = run(get_kite(cfg), cfg, args.days, args.lots)
    out = args.out or result_path(cfg.candle_minutes)
    save(result, out)
    s = result["summary"]
    print(f"\n{s['trades']} trades | total P&L ₹{s['total_pnl']:,.2f} | win rate {s['win_rate']}% "
          f"| max drawdown ₹{s['max_drawdown']:,.2f}")
    for v in result["variants"]:
        vs = v["summary"]
        print(f"{'>' if v['current'] else ' '} {v['label']:<48} {vs['trades']:>4} trades | P&L ₹{vs['total_pnl']:>10,.2f} "
              f"| win {vs['win_rate']:>5}% | unconfirmed {v['unconfirmed']}")
    if result["skipped"]:
        print("skipped:", result["skipped"])
    print(f"saved to {out}" + ("  ->  open the Backtesting tab" if args.out is None else ""))


if __name__ == "__main__":
    main()
