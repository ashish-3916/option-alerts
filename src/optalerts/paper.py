"""Paper trading: SIMULATED positions opened from live alerts. Nothing here ever reaches a broker.

How it works
  * Every alert opens one simulated position in the suggested option, for `paper_lots` lots, filled at the live
    option price made `paper_slippage_pct` worse (you pay up to buy, you give up some to sell).
  * Exits follow the alert's own levels, watched on the INDEX price: the stop or the target, whichever is touched
    first; otherwise everything is closed `paper_squareoff_minutes` before the market closes. The exit is filled at
    the live option price at that moment, again made worse by the slippage.
  * Each strategy has its OWN simulated account (same starting balance), so their results never mix. Strategy 1 exits at
    its stop or target; Strategy 2 has no levels and exits when its signal says so. Both are squared off before the close.
  * Each executed order costs `paper_brokerage` (flat). Taxes and exchange charges are NOT included.
  * The account starts at `paper_capital`. An alert is skipped (and recorded as REJECTED, with the reason) when the
    index already has a position open, when it is too close to the close, or when the cash would not cover it.
  * Positions are stored in SQLite, so they survive a restart. A position left over from an earlier day is closed
    at its last known price when the engine starts.
"""
from __future__ import annotations

import queue
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from typing import Callable, Dict, List, Optional, Tuple

from . import store
from .backtest import summarize
from .config import INDICES, LANE_LABELS, LANES, Config, Index
from .levels import Levels
from .strategy import Signal

MONITOR_SECONDS = 5  # how often open positions are repriced and checked against the square-off time


# ---------------------------------------------------------------- pure helpers
def _round_tick(x: float, tick: float) -> float:
    return round(round(x / tick) * tick, 2)


def entry_fill(ltp: float, slippage_pct: float, tick: float) -> float:
    """Buying: pay a little more than the quoted price."""
    return _round_tick(ltp * (1 + slippage_pct / 100), tick)


def exit_fill(ltp: float, slippage_pct: float, tick: float) -> float:
    """Selling: receive a little less than the quoted price, never below one tick."""
    return max(_round_tick(ltp * (1 - slippage_pct / 100), tick), tick)


def exit_trigger(side: str, price: float, stop: Optional[float], target: Optional[float]) -> Optional[str]:
    """Which level has the INDEX price touched? The stop is checked first, so it wins a tie."""
    if stop is None or target is None:
        return None
    if side == "BUY_CE":
        if price <= stop:
            return "STOP"
        if price >= target:
            return "TARGET"
    else:  # BUY_PE
        if price >= stop:
            return "STOP"
        if price <= target:
            return "TARGET"
    return None


def trade_pnl(entry: float, exit_: float, qty: int, brokerage: float) -> Tuple[float, float, float]:
    """(gross, charges, net). Two orders were executed, so two brokerage charges."""
    gross = round((exit_ - entry) * qty, 2)
    charges = round(2 * brokerage, 2)
    return gross, charges, round(gross - charges, 2)


def squareoff_due(now: datetime, close: Tuple[int, int], minutes: int) -> bool:
    return now >= datetime.combine(now.date(), dtime(*close)) - timedelta(minutes=minutes)


def _held_price(t: dict) -> float:
    return t["last_premium"] if t.get("last_premium") is not None else t["entry_premium"]


def account_summary(trades: List[dict], capital: float) -> dict:
    """Cash, open value and P&L of the simulated account, from its trade log."""
    open_ = [t for t in trades if t["status"] == "OPEN"]
    closed = [t for t in trades if t["status"] == "CLOSED"]
    realized = sum(t["pnl_net"] or 0.0 for t in closed)
    invested = sum(t["entry_premium"] * t["qty"] + (t["charges"] or 0.0) for t in open_)
    market_value = sum(_held_price(t) * t["qty"] for t in open_)
    unrealized = sum((_held_price(t) - t["entry_premium"]) * t["qty"] for t in open_)
    cash = capital + realized - invested
    equity = cash + market_value
    return {
        "capital": round(capital, 2), "cash": round(cash, 2), "equity": round(equity, 2),
        "invested": round(invested, 2), "realized": round(realized, 2), "unrealized": round(unrealized, 2),
        "return_pct": round((equity - capital) / capital * 100, 2) if capital else 0.0,
        "open": len(open_), "closed": len(closed),
        "rejected": sum(1 for t in trades if t["status"] == "REJECTED"),
    }


def _minutes_between(a: str, b: str) -> int:
    return int((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() // 60)


def closed_stats(closed: List[dict]) -> dict:
    """The same statistics the backtest reports, on the closed paper trades (net of charges)."""
    return summarize([
        {"underlying": t["underlying"], "pnl": t["pnl_net"], "exit_time": t["closed_at"],
         "exit_reason": t["exit_reason"], "hold_minutes": _minutes_between(t["opened_at"], t["closed_at"])}
        for t in closed
    ])


def _for(trades: List[dict], strategy: str) -> List[dict]:
    return [t for t in trades if (t.get("strategy") or "bbrsi") == strategy]


def paper_payload(cfg: Config, db_path=store.DEFAULT_DB, strategy: str = "bbrsi", date: Optional[str] = None,
                  underlying: Optional[str] = None, side: Optional[str] = None) -> dict:
    """Everything the Paper trading page shows for one strategy, plus a side-by-side of all of them. Read-only.
    `date` (YYYY-MM-DD) narrows the closed trades, their statistics, the skipped alerts and the by-index table to that day (a trade
    belongs to the day it closed; a skipped alert to the day it was raised). `underlying` and `side` (BUY_CE / BUY_PE) narrow the same
    things, plus the open positions and the side-by-side figures. Account balances are always the whole account."""
    everything = store.list_paper_trades(db_path)
    trades = _for(everything, strategy)
    on_day = (lambda t, k: date is None or (t.get(k) or "").startswith(date))
    keep = lambda t: (underlying is None or t["underlying"] == underlying) and (side is None or t["side"] == side)
    filtered = date is not None or underlying is not None or side is not None
    closed = sorted((t for t in trades if t["status"] == "CLOSED" and on_day(t, "closed_at") and keep(t)), key=lambda t: t["closed_at"], reverse=True)
    open_ = []
    for t in trades:
        if t["status"] != "OPEN" or not keep(t):
            continue
        held = _held_price(t)
        spot = t["last_spot"] if t["last_spot"] is not None else t["entry_spot"]
        ce = t["side"] == "BUY_CE"
        has_levels = t["stop_spot"] is not None and t["target_spot"] is not None
        open_.append(dict(
            t, unrealized=round((held - t["entry_premium"]) * t["qty"], 2),
            unrealized_pct=round((held / t["entry_premium"] - 1) * 100, 2),
            # index points left to the stop / target (None for a strategy that exits on a signal instead)
            to_stop=round(spot - t["stop_spot"] if ce else t["stop_spot"] - spot, 2) if has_levels else None,
            to_target=round(t["target_spot"] - spot if ce else spot - t["target_spot"], 2) if has_levels else None,
        ))
    compare = []
    for key, label in LANE_LABELS.items():
        mine = _for(everything, key)
        acct = account_summary(mine, cfg.paper_capital)
        sel = [t for t in mine if t["status"] == "CLOSED" and on_day(t, "closed_at") and keep(t)]
        st = closed_stats(sel)["summary"]
        row = {"realized": acct["realized"], "return_pct": acct["return_pct"], "unrealized": acct["unrealized"], "open": acct["open"]}
        if filtered:   # the filtered slice of this lane: its realized P&L, the return that slice made on the capital, and what is open in it
            row["realized"] = round(sum(t["pnl_net"] or 0.0 for t in sel), 2)
            row["return_pct"] = round(row["realized"] / cfg.paper_capital * 100, 2) if cfg.paper_capital else 0.0
            opn = [t for t in mine if t["status"] == "OPEN" and keep(t)]
            row["open"] = len(opn)
            row["unrealized"] = round(sum((_held_price(t) - t["entry_premium"]) * t["qty"] for t in opn), 2)
        compare.append({"key": key, "label": label, "equity": acct["equity"], "return_pct": row["return_pct"],
                        "realized": row["realized"], "unrealized": row["unrealized"], "open": row["open"],
                        "trades": st["trades"], "win_rate": st["win_rate"], "profit_factor": st["profit_factor"],
                        "max_drawdown": st["max_drawdown"]})
    # cumulative net profit / loss of closed trades, per index and per strategy + candle size (each lane has its own account)
    names = sorted({t["underlying"] for t in everything if underlying is None or t["underlying"] == underlying}, key=lambda n: list(INDICES).index(n) if n in INDICES else 99)
    by_index = {"lanes": [{"key": k, "label": v} for k, v in LANE_LABELS.items()], "rows": []}
    for n in names:
        cells = {}
        for key in LANE_LABELS:
            done = [t for t in _for(everything, key) if t["underlying"] == n and t["status"] == "CLOSED" and on_day(t, "closed_at")
                    and (side is None or t["side"] == side)]
            cells[key] = {"net": round(sum(t["pnl_net"] or 0 for t in done), 2), "trades": len(done),
                          "wins": sum(1 for t in done if (t["pnl_net"] or 0) > 0)}
        by_index["rows"].append({"index": n, "cells": cells})
    return {
        "strategy": strategy,
        "by_index": by_index,
        "strategies": [{"key": k, "label": LANE_LABELS[k], "strategy": s, "minutes": m} for k, (s, m) in LANES.items()],
        "enabled": cfg.paper_trading,
        "settings": {
            "capital": cfg.paper_capital, "lots": cfg.paper_lots, "slippage_pct": cfg.paper_slippage_pct,
            "brokerage": cfg.paper_brokerage, "max_open_per_underlying": cfg.paper_max_open_per_underlying,
            "squareoff_minutes": cfg.paper_squareoff_minutes,
        },
        "account": account_summary(trades, cfg.paper_capital),
        "stats": closed_stats(closed),
        "compare": compare,
        "open": open_,
        "closed": closed[:300],
        "rejected": [t for t in trades if t["status"] == "REJECTED" and on_day(t, "opened_at") and keep(t)][:50],
        "date": date, "underlying": underlying, "side": side, "filtered": filtered, "indices": list(cfg.underlyings),
        "dates": sorted({t["closed_at"][:10] for t in everything if t["status"] == "CLOSED" and t.get("closed_at")}, reverse=True),
    }


# ---------------------------------------------------------------- the live paper trader
class PaperTrader:
    """Opens simulated positions from alerts, watches them, and closes them. Thread-safe.

    `on_tick` is called for every index tick and only does cheap in-memory checks. Anything that needs the network
    (fetching the option price to fill an exit) happens on the worker thread.
    """

    def __init__(self, kite, cfg: Config, db_path=store.DEFAULT_DB, clock: Callable[[], datetime] = datetime.now,
                 log: Callable[[str], None] = print):
        self.kite, self.cfg, self.db, self.clock, self.log = kite, cfg, db_path, clock, log
        self.retry_pause = 0.5
        self._lock = threading.Lock()
        self._open: Dict[int, dict] = {}
        self._pending = set()  # ids whose exit is already queued
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._recover()

    # -- start-up
    def _recover(self) -> None:
        today = self.clock().date().isoformat()
        for t in store.list_paper_trades(self.db, "OPEN"):
            self._open[t["id"]] = t
            if t["opened_at"][:10] < today:  # left over from an earlier day: close it at its last known price
                self._pending.add(t["id"])
                self._queue.put((t["id"], "EOD", t.get("last_spot"), True))
        if self._open:
            self.log(f"[paper] resumed with {len(self._open)} open position(s)")

    def account(self, strategy: str = "bbrsi") -> dict:
        return account_summary(_for(store.list_paper_trades(self.db), strategy), self.cfg.paper_capital)

    # -- opening
    def open_from_signal(self, signal_id: Optional[int], sig: Signal, lv: Levels, index: Index,
                         opt: Optional[dict], ltp: Optional[float], strategy: str = "bbrsi",
                         at: Optional[datetime] = None, note: Optional[str] = None) -> dict:
        """Open a simulated position for an alert, or record why it was skipped. Returns the stored row.
        `lv` carries the stop and target; a strategy that exits on a signal passes levels that are all None.
        `at` / `note` are for a trade caught up after a gap: it is stamped with the time the signal really fired and `ltp` is
        that candle's option price."""
        cfg, now = self.cfg, self.clock()
        row = dict(
            strategy=strategy, signal_id=signal_id, opened_at=(at or now).isoformat(timespec="seconds"), underlying=index.name, side=sig.side,
            entry_spot=sig.spot, stop_spot=lv.stop_spot, target_spot=lv.target_spot,
            stop_premium=lv.stop_premium, target_premium=lv.target_premium, lots=cfg.paper_lots,
        )
        if opt is None:
            return self._reject(row, "no option contract found")
        multiplier = index.multiplier or int(opt["lot_size"])
        row.update(tradingsymbol=opt["tradingsymbol"], expiry=str(opt["expiry"]), strike=float(opt["strike"]),
                   exchange=index.option_exchange, multiplier=multiplier, qty=multiplier * cfg.paper_lots)
        if ltp is None or ltp <= 0:
            return self._reject(row, "no option price available")
        if at is None and squareoff_due(now, index.close, cfg.paper_squareoff_minutes):
            return self._reject(row, "too close to the market close")
        with self._lock:
            held = sum(1 for t in self._open.values()
                       if t["underlying"] == index.name and (t.get("strategy") or "bbrsi") == strategy)
        if held >= cfg.paper_max_open_per_underlying:
            return self._reject(row, f"{index.name} already has {held} open position(s)")
        entry = entry_fill(ltp, cfg.paper_slippage_pct, index.tick)
        cost = entry * row["qty"] + cfg.paper_brokerage
        cash = self.account(strategy)["cash"]
        if cost > cash:
            return self._reject(row, f"needs ₹{cost:,.0f} but cash is ₹{cash:,.0f}")

        row.update(status="OPEN", entry_premium=entry, last_premium=ltp, last_spot=sig.spot,
                   last_updated=now.isoformat(timespec="seconds"), charges=cfg.paper_brokerage)
        if note:
            row["note"] = note
        row["id"] = store.add_paper_trade(self.db, **row)
        with self._lock:
            self._open[row["id"]] = row
        self.log(f"[paper:{strategy}] OPEN {index.name} {sig.side} {opt['tradingsymbol']} {row['lots']} lots @ ₹{entry:.2f}"
                 f" (quote ₹{ltp:.2f}) | stop {lv.stop_spot} target {lv.target_spot}")
        return row

    def _reject(self, row: dict, why: str) -> dict:
        row.update(status="REJECTED", note=why)
        row["id"] = store.add_paper_trade(self.db, **row)
        self.log(f"[paper] skipped {row['underlying']} {row['side']}: {why}")
        return row

    def open_for(self, strategy: str, underlying: str) -> Optional[dict]:
        """This strategy's open position on an index, if any (a copy)."""
        with self._lock:
            for t in self._open.values():
                if t["underlying"] == underlying and (t.get("strategy") or "bbrsi") == strategy:
                    return dict(t)
        return None

    def close_position(self, strategy: str, underlying: str, reason: str = "SIGNAL", spot: Optional[float] = None,
                       price: Optional[float] = None, when: Optional[datetime] = None, note: Optional[str] = None) -> int:
        """Queue the exit of this strategy's open position(s) on an index (a strategy exit signal). Returns how many.
        With `price` the exit is a caught-up one: it is filled at that (historical) option price, stamped `when`, right now."""
        todo = []
        with self._lock:
            for tid, t in self._open.items():
                if t["underlying"] == underlying and (t.get("strategy") or "bbrsi") == strategy and tid not in self._pending:
                    self._pending.add(tid)
                    todo.append((tid, reason, spot if spot is not None else t.get("last_spot"), False))
        for item in todo:
            if price is not None:
                self._close(*item, price, when, note)   # done here, not queued, so the next caught-up entry sees the slot free
            else:
                self._queue.put(item)
        return len(todo)

    # -- watching
    def on_tick(self, underlying: str, price: float) -> None:
        """Called for every index tick: queue an exit when the stop or target is touched."""
        with self._lock:
            for tid, t in self._open.items():
                if t["underlying"] != underlying:
                    continue
                t["last_spot"] = price
                if tid in self._pending:
                    continue
                reason = exit_trigger(t["side"], price, t["stop_spot"], t["target_spot"])
                if reason:
                    self._pending.add(tid)
                    self._queue.put((tid, reason, price, False))

    def housekeeping(self) -> None:
        """Reprice open positions, and queue the end-of-day square-off when it is time."""
        with self._lock:
            rows = list(self._open.values())
        if not rows:
            return
        keys = {t["id"]: f"{t['exchange']}:{t['tradingsymbol']}" for t in rows}
        try:
            quotes = self.kite.ltp(list(set(keys.values())))
        except Exception:
            quotes = {}
        now = self.clock()
        for t in rows:
            quote = quotes.get(keys[t["id"]])
            if quote and quote.get("last_price") is not None:
                t["last_premium"], t["last_updated"] = quote["last_price"], now.isoformat(timespec="seconds")
                store.update_paper_trade(t["id"], self.db, last_premium=t["last_premium"],
                                         last_spot=t.get("last_spot"), last_updated=t["last_updated"])
            if squareoff_due(now, INDICES[t["underlying"]].close, self.cfg.paper_squareoff_minutes):
                with self._lock:
                    if t["id"] in self._pending:
                        continue
                    self._pending.add(t["id"])
                self._queue.put((t["id"], "EOD", t.get("last_spot"), False))

    # -- closing
    def _fetch_ltp(self, t: dict) -> Optional[float]:
        key = f"{t['exchange']}:{t['tradingsymbol']}"
        for attempt in range(3):
            try:
                return float(self.kite.ltp([key])[key]["last_price"])
            except Exception:
                if attempt < 2:
                    time.sleep(self.retry_pause)
        return None

    def _close(self, tid: int, reason: str, spot: Optional[float], stale: bool, price: Optional[float] = None,
               when: Optional[datetime] = None, why: Optional[str] = None) -> None:
        with self._lock:
            t = self._open.get(tid)
        if t is None:
            return
        index = INDICES[t["underlying"]]
        ltp = price if price is not None else (None if stale else self._fetch_ltp(t))
        note = why or t.get("note")
        if ltp is None:
            ltp = _held_price(t)
            note = ("carried over from an earlier day, closed at its last known price" if stale
                    else "live price unavailable at exit, closed at the last known price")
        exit_ = exit_fill(ltp, self.cfg.paper_slippage_pct, index.tick)
        gross, charges, net = trade_pnl(t["entry_premium"], exit_, t["qty"], self.cfg.paper_brokerage)
        fields = dict(status="CLOSED", closed_at=(when or self.clock()).isoformat(timespec="seconds"), exit_premium=exit_,
                      exit_spot=spot, exit_reason=reason, charges=charges, pnl_gross=gross, pnl_net=net, last_premium=ltp)
        if note:
            fields["note"] = note
        store.update_paper_trade(tid, self.db, **fields)
        with self._lock:
            self._open.pop(tid, None)
            self._pending.discard(tid)
        self.log(f"[paper] CLOSE {t['underlying']} {t['tradingsymbol']} {reason} @ ₹{exit_:.2f} | net ₹{net:,.2f}")

    def process_exits(self) -> int:
        """Close every queued exit now (used by the worker thread, and directly in tests). Returns how many."""
        n = 0
        while True:
            try:
                item = self._queue.get_nowait()
            except queue.Empty:
                return n
            self._close(*item)
            n += 1

    # -- background threads
    def start(self) -> None:
        def worker() -> None:
            while True:
                item = self._queue.get()
                try:
                    self._close(*item)
                except Exception as e:  # one bad exit must not stop the others from being closed
                    self.log(f"[paper] could not close position {item[0]}: {type(e).__name__}: {e}")
                    with self._lock:
                        self._pending.discard(item[0])

        def monitor() -> None:
            while True:
                try:
                    self.housekeeping()
                except Exception as e:  # a bad quote must never stop the monitor
                    self.log(f"[paper] housekeeping error: {type(e).__name__}: {e}")
                time.sleep(MONITOR_SECONDS)

        for fn in (worker, monitor):
            threading.Thread(target=fn, daemon=True).start()
