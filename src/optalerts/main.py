"""Live loop for every configured index: ticks -> candles -> indicators -> signal -> ATM option alert.

Suggestions only: nothing here places or modifies an order.

Run:  python -m optalerts.main
"""
from __future__ import annotations

import argparse
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
from kiteconnect import KiteTicker

from . import settings, store
from .auth import get_kite
from .candles import Candle, CandleBuilder, bucket_start
from .config import (BASE_TIMEFRAME, DUAL_STRATEGIES, INDICES, STRATEGIES, TIMEFRAMES, Config, Index, dual_enabled, dual_params, entry_allowed,
                     for_candles, in_session, lane_key, load_config)
from .instruments import load_options, pick_option, resolve_underlying
from .levels import compute_levels
from .notifier import Notifier
from .paper import PaperTrader, exit_trigger, squareoff_due
from .strategy import Signal, confirm, evaluate
from .strategy_st2 import FLAT, DualState, dual_events, dual_states, latest, step, warmup_candles

API_PAUSE = 0.35  # Kite allows about 3 historical-data requests a second
HISTORY_DAYS = 7  # enough 5-min bars to warm up indicators
CHART_WRITE_EVERY = 1.0  # seconds between writes of the still-forming candle


@dataclass
class DualRun:
    """One dual-Supertrend strategy (2 or 3) on one lane: its own state and its own open position."""
    state: int = 0                             # combined Supertrend state on the last closed candle
    position: int = 0                          # +1 holding a CE, -1 holding a PE, 0 flat
    day: str = ""                              # the session date that position belongs to (it is intraday)
    option: Optional[dict] = None              # the contract the alert pointed at, for its exit alert


@dataclass
class Lane:
    """One candle size for one index. Both strategies run on every lane, each with its own alerts and paper account."""
    minutes: int
    cfg: Config                      # the live settings with this lane's candle size (and a confirmation candle no larger than it)
    builder: CandleBuilder
    closes: List[float]
    highs: List[float]
    lows: List[float]
    last_chart_write: float = field(default=0.0)
    cbuilder: Optional[CandleBuilder] = None   # finer candles that confirm a setup (confirm_candle on)
    pending: Optional[Signal] = None           # setup waiting for its confirmation candle
    duals: Dict[str, DualRun] = field(default_factory=dict)   # strategy 2 and 3, each with its own position
    starts: List[datetime] = field(default_factory=list)      # start time of each candle in closes / highs / lows
    last_seen: Optional[datetime] = None                      # last candle the previous run had closed (None on a first run)

    def key(self, strategy: str) -> str:
        return lane_key(strategy, self.minutes)

    @property
    def tag(self) -> str:                      # shown in alert titles for the lanes other than the 5-minute one
        return "" if self.minutes == BASE_TIMEFRAME else f" [{self.minutes}m]"


@dataclass
class UnderlyingState:
    index: Index
    token: int
    options: pd.DataFrame
    lanes: List[Lane]


def parse_replay_from(text: str) -> datetime:
    """'08:00' (today at that time), '2026-11-06 08:00', or '2026-11-06' (from midnight)."""
    text = text.strip()
    if " " in text:
        return datetime.strptime(text, "%Y-%m-%d %H:%M")
    if "-" in text:
        return datetime.strptime(text, "%Y-%m-%d")
    h, m = (int(x) for x in text.split(":"))
    return datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)


def lane_interval(minutes: int) -> str:
    return f"{minutes}minute" if minutes > 1 else "minute"


def main() -> None:
    ap = argparse.ArgumentParser(description="Live engine (suggestions and paper trades only).")
    ap.add_argument("--replay-from", metavar="[YYYY-MM-DD] HH:MM", help="on start-up, also record every trade from this time up to now "
                    "(e.g. 08:00 for today, or '2026-11-06 08:00'), day by day, as caught-up trades at their historical prices")
    args = ap.parse_args()
    replay_from = None
    if args.replay_from:
        replay_from = parse_replay_from(args.replay_from)
    cfg = load_config()
    kite = get_kite(cfg)
    notifier = Notifier(cfg)

    now = datetime.now()
    dumps: Dict[str, list] = {}
    states: Dict[int, UnderlyingState] = {}

    for name in cfg.underlyings:
        index = INDICES[name]
        try:
            token, symbol = resolve_underlying(kite, index, dumps)
            options = load_options(kite, index.name, index.option_exchange)
        except Exception as e:  # one index failing must not take the others down
            print(f"[{name}] SKIPPED, setup failed: {type(e).__name__}: {e}")
            continue
        store.set_contract(name, symbol)  # the charts show which contract this is

        lanes: List[Lane] = []
        for minutes in TIMEFRAMES:
            interval = lane_interval(minutes)
            lcfg = for_candles(cfg, minutes)   # this candle size's own RSI settings, and a confirmation candle no larger than it
            try:
                hist = kite.historical_data(token, now - timedelta(days=HISTORY_DAYS), now, interval)
            except Exception as e:  # one candle size failing must not take the other down
                print(f"[{name}] {minutes}-min lane SKIPPED, history failed: {type(e).__name__}: {e}")
                continue
            # what the previous run had finished, read before the history below overwrites it: anything after it happened while we were down
            seen = [r for r in store.list_candles(name, 5, minutes=minutes) if r["closed"]]
            last_seen = datetime.fromisoformat(seen[-1]["start"]) if seen else None
            if replay_from is not None:
                last_seen = replay_from   # an explicit start overrides what the previous run saw: replay exactly from there
            # the still-forming last candle belongs to the live builder, so history stops one short
            # ...but only if it really is still forming: after the close the last candle is already finished, and dropping
            # it made the next restart see a fresh breakout and alert again
            last_end = hist[-1]["date"].replace(tzinfo=None) + timedelta(minutes=minutes) if hist else None
            forming = bool(hist) and last_end > now and in_session(index, now)
            done = hist[:-1] if forming else hist
            closes = [float(c["close"]) for c in done]
            highs = [float(c["high"]) for c in done]
            lows = [float(c["low"]) for c in done]
            # Seed the dashboard chart. Kite timestamps are IST with tzinfo; the chart uses naive IST.
            store.upsert_candles(name, [
                dict(start=c["date"].replace(tzinfo=None), open=c["open"], high=c["high"], low=c["low"],
                     close=c["close"], closed=not (forming and i == len(hist) - 1))
                for i, c in enumerate(hist)
            ], minutes=minutes)
            builder = CandleBuilder(minutes)
            if forming:  # carry on from the real candle so its high / low / open are right, not just what we saw since joining
                f = hist[-1]
                builder.current = Candle(f["date"].replace(tzinfo=None), float(f["open"]), float(f["high"]),
                                         float(f["low"]), float(f["close"]))
            lane = Lane(minutes, lcfg, builder, closes, highs, lows,
                        cbuilder=CandleBuilder(lcfg.confirm_minutes) if cfg.confirm_candle else None,
                        starts=[c["date"].replace(tzinfo=None) for c in done], last_seen=last_seen)
            for strat in DUAL_STRATEGIES:
                if not dual_enabled(cfg, strat):
                    continue
                run = lane.duals[strat] = DualRun()
                if len(closes) >= warmup_candles(lcfg, strat):
                    # start from the market's current state, so a trend already under way is not entered mid-way
                    run.state = int(dual_states(pd.Series(highs), pd.Series(lows), pd.Series(closes), lcfg, strat)["state"].iloc[-1])
                # a position the last run opened and never closed is still open: pick it up, or its exit would never fire
                last = store.last_signal(lane.key(strat), name)
                if last and last["action"] == "ENTER" and last["candle_time"][:10] == now.strftime("%Y-%m-%d"):
                    run.position = 1 if last["side"] == "BUY_CE" else -1
                    run.day = last["candle_time"][:10]
                    run.option = ({"tradingsymbol": last["tradingsymbol"], "expiry": last["expiry"], "strike": last["strike"]}
                                  if last.get("tradingsymbol") else None)
                    print(f"[{name}] {minutes}-min: resuming the open {STRATEGIES[strat]} {last['side'].replace('_', ' ')} from {last['candle_time']}")
            lanes.append(lane)
            print(f"[{name}] {symbol} token={token} {minutes}-min warm-up={len(closes)} candles, {len(options)} option contracts")
        if lanes:
            states[token] = UnderlyingState(index, token, options, lanes)

    if not states:
        raise SystemExit("No underlying could be set up; nothing to stream.")

    lock = threading.Lock()

    # Paper trading: every alert also opens a SIMULATED position. Nothing here reaches a broker.
    paper = PaperTrader(kite, cfg) if cfg.paper_trading else None
    if paper:
        paper.start()
        print(f"[paper] each strategy and candle size has its own account. on: ₹{cfg.paper_capital:,.0f}, {cfg.paper_lots} lots per trade, "
              f"{cfg.paper_slippage_pct}% slippage, ₹{cfg.paper_brokerage:g} per order")

    def candle_row(candle, closed: bool) -> dict:
        return dict(start=candle.start, open=candle.open, high=candle.high, low=candle.low,
                    close=candle.close, closed=closed)

    def option_price_at(st: UnderlyingState, lane: Lane, tradingsymbol: Optional[str], when: datetime) -> Optional[float]:
        """The option's price at the close of the candle starting `when`: the historical price a caught-up trade is filled at.
        An illiquid option with no trade in that candle carries its last price forward within the day."""
        if not tradingsymbol:
            return None
        row = st.options[st.options["tradingsymbol"] == tradingsymbol]
        if row.empty:
            return None
        try:
            rows = kite.historical_data(int(row.iloc[0]["instrument_token"]), when.replace(hour=0, minute=0, second=0, microsecond=0),
                                        when + timedelta(minutes=lane.minutes), lane_interval(lane.minutes))
        except Exception:
            return None
        finally:
            time.sleep(API_PAUSE)
        before = [r for r in rows if r["date"].replace(tzinfo=None) <= when]
        return float(before[-1]["close"]) if before else None

    def handle_closed(st: UnderlyingState, lane: Lane, candle, caught_up: bool = False) -> None:
        name = st.index.name
        lcfg = lane.cfg
        store.upsert_candles(name, [candle_row(candle, True)], minutes=lane.minutes)
        lane.closes.append(candle.close)
        lane.highs.append(candle.high)
        lane.lows.append(candle.low)
        lane.starts.append(candle.start)
        for strat in lane.duals:
            try:
                handle_dual(st, lane, candle, strat, caught_up)
            except Exception as e:  # one strategy must never stop another
                print(f"[{candle.start:%H:%M}] {name}{lane.tag} {STRATEGIES[strat]} error: {type(e).__name__}: {e}", flush=True)
        sig = evaluate(pd.DataFrame({"high": lane.highs, "low": lane.lows, "close": lane.closes}), candle.start, lcfg)
        if lane.minutes == BASE_TIMEFRAME:  # the 1-minute lane would print a line a minute per index
            print(f"[{candle.start:%H:%M}] {name} close={candle.close:.2f}" + (" (caught up)" if caught_up else ""), flush=True)
        if sig is None:
            return
        if caught_up:
            # a Bollinger + RSI alert carries a stop and a target at specific prices, so one that is hours old is stale: log it, don't act
            print(f"[{candle.start:%H:%M}] {name}{lane.tag} {sig.side} setup was missed while the engine was not running, not alerted", flush=True)
            return
        if cfg.confirm_candle:
            lane.pending = sig  # alert only if the next confirm-candle comes in the right colour
            print(f"[{candle.start:%H:%M}] {name}{lane.tag} {sig.side} setup, waiting for a "
                  f"{'green' if sig.side == 'BUY_CE' else 'red'} {lcfg.confirm_minutes}-min candle", flush=True)
            return
        emit_signal(st, lane, sig)

    def handle_confirm_candle(st: UnderlyingState, lane: Lane, candle) -> None:
        """A confirm-size candle closed. Only the first one after the setup candle's close counts."""
        sig = lane.pending
        if sig is None:
            return
        lcfg = lane.cfg
        due = sig.time + timedelta(minutes=lane.minutes)  # when the setup candle closed
        if candle.start < due:
            return
        lane.pending = None
        name = st.index.name
        if candle.start > due:
            print(f"[{due:%H:%M}] {name}{lane.tag} {sig.side} setup expired, no confirmation candle", flush=True)
            return
        confirmed = confirm(sig, candle.open, candle.high, candle.low, candle.close)
        if confirmed is None:
            print(f"[{due:%H:%M}] {name}{lane.tag} {sig.side} setup dropped, confirmation candle was "
                  f"{'red' if candle.close < candle.open else 'green' if candle.close > candle.open else 'flat'}", flush=True)
            return
        emit_signal(st, lane, confirmed)

    def handle_dual(st: UnderlyingState, lane: Lane, candle, strat: str, caught_up: bool = False,
                    now_state: Optional[DualState] = None, rec_enter: bool = True, rec_exit: bool = True) -> None:
        """Strategy 2 or 3 on a closed candle: both Supertrends green -> CE, both red -> PE, they disagree -> exit.

        `caught_up`: the candle closed while the engine was not running (a restart, or the laptop asleep). The alert and the paper
        trade are still made, labelled as caught up, and priced at that candle's historical option price instead of the live one.
        `rec_enter` / `rec_exit` = False updates the state silently (a trade that was already over before the gap that matters)."""
        name = st.index.name
        skey = lane.key(strat)
        run = lane.duals[strat]
        fp, fm, sp, sm = dual_params(cfg, strat)
        label = STRATEGIES[strat]
        if now_state is None:
            now_state = latest(pd.DataFrame({"high": lane.highs, "low": lane.lows, "close": lane.closes}), lane.cfg, strat)
        if now_state is None:
            return
        day = f"{candle.start:%Y-%m-%d}"
        if run.position != FLAT and run.day != day:
            run.position = FLAT  # yesterday's position was intraday: paper trading squared it off at the close
        action, new_pos = step(run.position, run.state, now_state.state)
        old_pos = run.position
        fires_at = candle.start + timedelta(minutes=lane.minutes)
        if action and "ENTER" in action and (not entry_allowed(st.index, fires_at, cfg.no_trade_minutes) or settings.entries_blocked(fires_at)):
            why = "new entries are switched off" if settings.entries_blocked(fires_at) else f"within {cfg.no_trade_minutes} min of the open/close"
            print(f"[{candle.start:%H:%M}] {name}{lane.tag} {label} entry skipped, {why}", flush=True)
            action, new_pos = ("EXIT" if action.startswith("EXIT") else None), FLAT
        run.state = now_state.state
        if action is None:
            return
        spot = candle.close
        when = candle.start + timedelta(minutes=lane.minutes)   # the moment the candle closed and the signal fired
        late = "caught up (the engine was not running when this fired): " if caught_up else ""
        late_tag = " [caught up]" if caught_up else ""

        def quote(opt_row: Optional[dict]) -> Optional[float]:
            """Option price for this alert: live, or the candle's own price for a caught-up one (live as the last resort)."""
            if not opt_row or not opt_row.get("tradingsymbol"):
                return None
            if caught_up:
                hist = option_price_at(st, lane, opt_row["tradingsymbol"], candle.start)
                if hist is not None:
                    return hist
            key = f"{st.index.option_exchange}:{opt_row['tradingsymbol']}"
            try:
                return kite.ltp([key])[key]["last_price"]
            except Exception:
                return None

        if store.signal_exists(skey, name, candle.start, "BUY_CE" if (old_pos if action.startswith("EXIT") else new_pos) == 1 else "BUY_PE",
                               "EXIT" if action.startswith("EXIT") else "ENTER"):
            run.position, run.day = new_pos, day
            return  # this candle was already acted on before a restart
        base = dict(candle_time=candle.start, underlying=name, spot=spot, st_fast=now_state.fast_line,
                    st_slow=now_state.slow_line, strategy=skey)
        if action.startswith("EXIT"):
            if rec_exit:
                side = "BUY_CE" if old_pos == 1 else "BUY_PE"
                why = "the two Supertrends no longer agree" if now_state.state == FLAT else "the trend flipped"
                opt = run.option or {}
                ltp = quote(opt)
                store.add_signal(**base, side=side, action="EXIT", note=late + why, tradingsymbol=opt.get("tradingsymbol"),
                                 expiry=opt.get("expiry"), strike=opt.get("strike"), option_ltp=ltp)
                if paper is None:
                    closed = 0
                elif caught_up:
                    closed = paper.close_position(skey, name, "SIGNAL", spot, price=ltp, when=when, note="caught up: closed at the exit candle's price")
                else:
                    closed = paper.close_position(skey, name, "SIGNAL", spot)
                notifier.send(f"EXIT {side.replace('_', ' ')}: {opt.get('tradingsymbol', name)}"
                              f"{f' @ ₹{ltp}' if ltp is not None else ''}\n{name} {spot:.2f} | {why}"
                              + (f"\nPaper trade: closing {closed} position(s)" if closed else ""),
                              title=f"{name} EXIT ({label}){lane.tag}{late_tag}", lane=skey)
            run.option = None
        if "ENTER" in action and not rec_enter:
            run.position, run.day = new_pos, day
            return
        if "ENTER" in action:
            side = "BUY_CE" if new_pos == 1 else "BUY_PE"
            opt = pick_option(st.options, spot, side, st.index.strike_step, today=candle.start.date())
            ltp = quote(opt)
            run.option = opt
            extra = dict(tradingsymbol=opt["tradingsymbol"], expiry=str(opt["expiry"]), strike=float(opt["strike"]),
                         option_ltp=ltp) if opt is not None else {}
            sid = store.add_signal(**base, side=side, action="ENTER", note=late + "both Supertrends " +
                                   ("green" if new_pos == 1 else "red"), **extra)
            paper_line = ""
            if paper:
                try:
                    from .levels import Levels
                    sg = Signal(side, candle.start, spot, 0.0, 0.0, 0.0, 0.0)
                    row = paper.open_from_signal(sid, sg, Levels(None, None, None, None, None), st.index, opt, ltp, skey,
                                                 at=when if caught_up else None,
                                                 note="caught up: filled at the entry candle's price" if caught_up else None)
                    paper_line = (f"\nPaper trade: opened {row['lots']} lots @ ₹{row['entry_premium']:.2f}"
                                  if row["status"] == "OPEN" else f"\nPaper trade: skipped ({row['note']})")
                except Exception as e:
                    paper_line = f"\nPaper trade: error ({type(e).__name__}: {e})"
            notifier.send(
                f"{side.replace('_', ' ')}: {opt['tradingsymbol'] if opt is not None else name}"
                f"{f' @ ₹{ltp}' if ltp is not None else ''}\n{name} {spot:.2f} | Supertrend({fp}, "
                f"{fm:g}) and ({sp}, {sm:g}) both "
                f"{'green' if new_pos == 1 else 'red'} on {lane.minutes}-min candles\nExit when the two disagree (no fixed stop or target)" + paper_line,
                title=f"{name} {side.replace('_', ' ')} ({label}){lane.tag}{late_tag}", lane=skey)
        run.position, run.day = new_pos, day

    def emit_signal(st: UnderlyingState, lane: Lane, sig: Signal, caught_up: bool = False) -> None:
        name = st.index.name
        lcfg = lane.cfg
        skey = lane.key("bbrsi")
        fires = sig.time + timedelta(minutes=lane.minutes + (lcfg.confirm_minutes if sig.confirmed else 0))
        if not entry_allowed(st.index, fires, cfg.no_trade_minutes):
            print(f"[{sig.time:%H:%M}] {name}{lane.tag} {sig.side} skipped, within {cfg.no_trade_minutes} min of the open/close", flush=True)
            return
        if settings.entries_blocked(fires):
            print(f"[{sig.time:%H:%M}] {name}{lane.tag} {sig.side} skipped, new entries are switched off", flush=True)
            return
        if store.signal_exists(skey, name, sig.time, sig.side, "ENTER"):
            print(f"[{sig.time:%H:%M}] {name}{lane.tag} {sig.side} already alerted for this candle, not repeating", flush=True)
            return
        opt = pick_option(st.options, sig.spot, sig.side, st.index.strike_step, today=sig.time.date())
        title = f"{name} {sig.side.replace('_', ' ')}{lane.tag}" + (" [caught up]" if caught_up else "")
        when = sig.time + timedelta(minutes=lane.minutes)   # the moment the candle closed and the signal fired
        late_note = "caught up (replayed from the day's candles): option priced at the signal candle's close" if caught_up else None
        record = dict(
            candle_time=sig.time, underlying=name, side=sig.side, spot=sig.spot,
            bb_lower=sig.bb_lower, bb_mid=sig.bb_mid, bb_upper=sig.bb_upper, rsi=sig.rsi,
            trend=sig.trend, st_line=sig.st_line, strategy=skey, note=late_note,
        )

        def trend_text(sg) -> str:
            if sg.trend is None:
                return ""
            return f"Supertrend: {'UP' if sg.trend > 0 else 'DOWN'} (line {sg.st_line:.2f})\n"

        def confirm_text(sg) -> str:
            if not sg.confirmed:
                return ""
            return f"Confirmed by a {'green' if sg.side == 'BUY_CE' else 'red'} {lcfg.confirm_minutes}-min candle\n"

        def levels_for(premium):
            return compute_levels(sig.side, sig.spot, sig.candle_high, sig.candle_low,
                                  sig.bb_lower, sig.bb_mid, sig.bb_upper, premium, cfg, st.index.tick)

        def level_fields(lv) -> dict:
            return dict(stop_spot=lv.stop_spot, target_spot=lv.target_spot, stop_premium=lv.stop_premium,
                        target_premium=lv.target_premium, risk_reward=lv.risk_reward)

        def paper_text(signal_id, lv, opt_row, ltp) -> str:
            """Open the simulated position for this alert. A paper-trading problem must never block the alert."""
            if paper is None:
                return ""
            try:
                row = paper.open_from_signal(signal_id, sig, lv, st.index, opt_row, ltp, skey,
                                             at=when if caught_up else None, note=late_note)
            except Exception as e:
                return f"\nPaper trade: error ({type(e).__name__}: {e})"
            if row["status"] == "OPEN":
                return f"\nPaper trade: opened {row['lots']} lots @ ₹{row['entry_premium']:.2f}"
            return f"\nPaper trade: skipped ({row['note']})"

        def levels_text(lv, with_premium: bool) -> str:
            rr = f" | R:R {lv.risk_reward}" if lv.risk_reward is not None else ""
            text = f"Target {lv.target_spot:.2f} | Stop {lv.stop_spot:.2f} (on {name}){rr}"
            if with_premium and lv.target_premium is not None:
                text += f"\nOption est.: target ~₹{lv.target_premium:.2f} | stop ~₹{lv.stop_premium:.2f}"
            return text

        if opt is None:
            lv = levels_for(None)
            sid = store.add_signal(**record, **level_fields(lv))
            notifier.send(
                f"{name} {sig.side.replace('_', ' ')} signal @ {sig.spot:.2f} (no option contract found)\n"
                + levels_text(lv, False) + paper_text(sid, lv, None, None),
                title=title, lane=skey,
            )
            return
        ltp = option_price_at(st, lane, opt["tradingsymbol"], sig.time) if caught_up else None
        if ltp is None:
            key = f"{st.index.option_exchange}:{opt['tradingsymbol']}"
            try:
                ltp = kite.ltp([key])[key]["last_price"]
            except Exception:
                ltp = None
        lv = levels_for(ltp)
        sid = store.add_signal(
            **record, **level_fields(lv), tradingsymbol=opt["tradingsymbol"], expiry=str(opt["expiry"]),
            strike=float(opt["strike"]), option_ltp=ltp,
        )
        notifier.send(
            f"{sig.side.replace('_', ' ')}: {opt['tradingsymbol']}"
            f"{f' @ ₹{ltp}' if ltp is not None else ''}\n"
            f"{name} {sig.spot:.2f} | BB {sig.bb_lower:.2f} / {sig.bb_mid:.2f} / "
            f"{sig.bb_upper:.2f} | RSI {sig.rsi:.1f}\n"
            + trend_text(sig) + confirm_text(sig) + levels_text(lv, True) + "\n"
            f"candle {sig.time:%Y-%m-%d %H:%M} ({lane.minutes}-min)" + paper_text(sid, lv, opt, ltp),
            title=title, lane=skey,
        )

    def catch_up(st: UnderlyingState, lane: Lane, strat: str) -> None:
        """Start-up: work out what Strategy 2 / 3 did while the engine was not running, and bring it up to date.
        Every session from the last candle the previous run saw (or --replay-from) up to today is replayed through the same rules,
        one day at a time (a position never carries over a day). A position the replay still has open is recorded if it has no alert
        yet, so its exit will fire; trades that began and ended while we were down are recorded too. A position still open at the end
        of an earlier day is closed at that day's last candle, as the end-of-day square-off would have. Older than that is left alone."""
        run = lane.duals[strat]
        if len(lane.closes) < warmup_candles(lane.cfg, strat) or not lane.starts:
            return
        name, skey, index = st.index.name, lane.key(strat), st.index
        now = datetime.now()
        start_day = (lane.last_seen or now).date()
        days = sorted({t.date() for t in lane.starts if start_day <= t.date() <= now.date()})
        if not days:
            return
        frame = dual_states(pd.Series(lane.highs), pd.Series(lane.lows), pd.Series(lane.closes), lane.cfg, strat)
        states = frame["state"].astype(int).tolist()
        delta = timedelta(minutes=lane.minutes)
        done = 0
        run.state, run.position, run.day = states[-1], FLAT, ""
        for d in days:
            idx = [i for i, t in enumerate(lane.starts) if t.date() == d]
            first, end = idx[0], idx[-1] + 1
            events, final = dual_events(states, first, lambda i: entry_allowed(index, lane.starts[i] + delta, cfg.no_trade_minutes), end)
            live = d == now.date() and in_session(index, now) and not squareoff_due(now, index.close, cfg.paper_squareoff_minutes)
            entry_recorded = False
            for i, action, old, new in events:
                t = lane.starts[i]
                candle = Candle(t, lane.closes[i], lane.highs[i], lane.lows[i], lane.closes[i])
                rec_exit = "EXIT" in action and entry_recorded
                rec_enter = False
                if "ENTER" in action:
                    side = "BUY_CE" if new == 1 else "BUY_PE"
                    exists = store.signal_exists(skey, name, t, side, "ENTER")
                    still_open = i == events[-1][0] and final != FLAT
                    rec_enter = exists or (lane.last_seen is not None and t >= lane.last_seen) or (still_open and live)
                ds = DualState(states[i], None if pd.isna(frame["fast_line"].iloc[i]) else float(frame["fast_line"].iloc[i]),
                               None if pd.isna(frame["slow_line"].iloc[i]) else float(frame["slow_line"].iloc[i]))
                run.state, run.position = states[i - 1] if i > 0 else FLAT, old
                run.day = f"{t:%Y-%m-%d}"
                handle_dual(st, lane, candle, strat, True, ds, rec_enter, rec_exit)
                done += int(rec_enter) + int(rec_exit)
                entry_recorded = rec_enter if "ENTER" in action else False
            if final != FLAT and entry_recorded and not live and paper:
                # that session is over: the paper trader squares off at the close, so finish the caught-up position the same way
                opt = run.option or {}
                last = store.last_signal(skey, name)
                sym = opt.get("tradingsymbol") or (last or {}).get("tradingsymbol")
                paper.close_position(skey, name, "EOD", lane.closes[end - 1], price=option_price_at(st, lane, sym, lane.starts[end - 1]),
                                     when=lane.starts[end - 1] + delta, note="caught up: closed at the last candle of the day")
                run.position, run.day, run.option = FLAT, "", None
            elif final != FLAT and entry_recorded and live:
                run.position, run.day = final, f"{d:%Y-%m-%d}"
            else:
                run.position, run.day = FLAT, ""   # flat, or entered before we could record it: nothing to follow
        run.state = states[-1]
        if run.position != FLAT and run.option is None:
            last = store.last_signal(skey, name)
            if last and last["action"] == "ENTER" and last.get("tradingsymbol"):
                run.option = {"tradingsymbol": last["tradingsymbol"], "expiry": last["expiry"], "strike": last["strike"]}
        if done:
            print(f"[{name}] {lane.minutes}-min {STRATEGIES[strat]}: caught up {done} alert(s) over {len(days)} day(s)", flush=True)

    def replay_bbrsi(st: UnderlyingState, lane: Lane) -> None:
        """Only with --replay-from: replay Strategy 1 over the candles from that time up to today, day by day. Each setup is recorded as a
        caught-up alert with its stop and target, and its paper trade is followed candle by candle: the first candle whose range touches
        the stop (checked first) or the target closes it at the option's price at that candle's close; else it ends at the close of that
        day. A setup that comes while the lane already holds a position on that index is recorded but not traded (one position per index)."""
        if replay_from is None or not lane.starts:
            return
        name, skey, lcfg = st.index.name, lane.key("bbrsi"), lane.cfg
        now = datetime.now()
        live = in_session(st.index, now) and not squareoff_due(now, st.index.close, cfg.paper_squareoff_minutes)
        frame = pd.DataFrame({"high": lane.highs, "low": lane.lows, "close": lane.closes})
        delta = timedelta(minutes=lane.minutes)
        recorded = 0

        def end_of_day(i: int) -> None:   # square off whatever this lane still holds at candle i, the last of its session
            pos = paper.open_for(skey, name) if paper else None
            if pos:
                paper.close_position(skey, name, "EOD", lane.closes[i], price=option_price_at(st, lane, pos["tradingsymbol"], lane.starts[i]),
                                     when=lane.starts[i] + delta, note="caught up: closed at the last candle of the day")
        prev = None
        for i, t in enumerate(lane.starts):
            if t < replay_from or t.date() > now.date():
                continue
            if prev is not None and lane.starts[prev].date() != t.date():
                end_of_day(prev)               # a new session starts: the previous one is over
            prev = i
            if paper:
                pos = paper.open_for(skey, name)
                if pos and t >= datetime.fromisoformat(pos["opened_at"]):
                    hit = (exit_trigger(pos["side"], lane.lows[i] if pos["side"] == "BUY_CE" else lane.highs[i], pos["stop_spot"], pos["target_spot"])
                           or exit_trigger(pos["side"], lane.highs[i] if pos["side"] == "BUY_CE" else lane.lows[i], pos["stop_spot"], pos["target_spot"]))
                    if hit:
                        level = pos["stop_spot"] if hit == "STOP" else pos["target_spot"]
                        paper.close_position(skey, name, hit, level, price=option_price_at(st, lane, pos["tradingsymbol"], t),
                                             when=t + delta, note=f"caught up: {hit.lower()} touched in this candle, closed at its close price")
            sig = evaluate(frame.iloc[max(0, i - 600):i + 1].reset_index(drop=True), t, lcfg)
            if sig is None:
                continue
            before = store.signal_exists(skey, name, t, sig.side, "ENTER")
            emit_signal(st, lane, sig, caught_up=True)
            recorded += 0 if before else 1
        if prev is not None and not (live and lane.starts[prev].date() == now.date()):
            end_of_day(prev)   # the last session replayed is over (a session still running keeps its position, watched live)
        if recorded:
            print(f"[{name}] {lane.minutes}-min {STRATEGIES['bbrsi']}: replayed {recorded} setup(s)", flush=True)

    def fill_gap(st: UnderlyingState, lane: Lane, ts: datetime) -> None:
        """A tick arrived long after the forming candle began (the laptop slept, or the feed dropped): fetch the candles that closed
        meanwhile, then run them through the strategies as caught-up candles. The half-built candle is replaced by the real one."""
        cur = lane.builder.current
        upto = bucket_start(ts, lane.minutes)
        try:
            rows = kite.historical_data(st.token, cur.start, upto, lane_interval(lane.minutes))
        except Exception as e:
            print(f"[{st.index.name}] {lane.minutes}-min gap could not be filled ({type(e).__name__}: {e})", flush=True)
            return
        fetched = [Candle(r["date"].replace(tzinfo=None), float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"]))
                   for r in rows if cur.start <= r["date"].replace(tzinfo=None) < upto]
        if not fetched:
            return
        lane.builder.current = None   # the next tick starts a fresh candle
        print(f"[{st.index.name}] {lane.minutes}-min: filling {len(fetched)} candle(s) from {fetched[0].start:%H:%M} to "
              f"{fetched[-1].start:%H:%M}, missed while the engine was not receiving ticks", flush=True)
        for c in fetched:
            handle_closed(st, lane, c, caught_up=True)

    def on_ticks(ws, ticks) -> None:
        for t in ticks:
            st = states.get(t["instrument_token"])
            if st is None:
                continue
            ts = t.get("exchange_timestamp") or datetime.now()
            if not in_session(st.index, ts):
                # outside trading hours Kite repeats the last price: never build candles from it. The first such tick
                # still finishes the day's last candle (so its alert fires on time), then nothing more is built.
                with lock:
                    for lane in st.lanes:
                        done = lane.builder.flush(ts)
                        if done:
                            handle_closed(st, lane, done)
                        if lane.cbuilder is not None:
                            done = lane.cbuilder.flush(ts)
                            if done:
                                handle_confirm_candle(st, lane, done)
                continue
            with lock:
                if paper:
                    paper.on_tick(st.index.name, t["last_price"])  # cheap: queues an exit when a stop/target is touched
                mono = time.monotonic()
                for lane in st.lanes:
                    cur = lane.builder.current
                    if (cur is not None and bucket_start(ts, lane.minutes).date() == cur.start.date()
                            and bucket_start(ts, lane.minutes) - cur.start > timedelta(minutes=lane.minutes)):
                        fill_gap(st, lane, ts)
                    closed = lane.builder.on_tick(ts, t["last_price"], t.get("volume_traded"))
                    if closed:
                        handle_closed(st, lane, closed)
                    if lane.cbuilder is not None:
                        cclosed = lane.cbuilder.on_tick(ts, t["last_price"], t.get("volume_traded"))
                        if cclosed:
                            handle_confirm_candle(st, lane, cclosed)
                    # keep the live chart moving: write the forming candle about once a second
                    if lane.builder.current and mono - lane.last_chart_write >= CHART_WRITE_EVERY:
                        store.upsert_candles(st.index.name, [candle_row(lane.builder.current, False)], minutes=lane.minutes)
                        lane.last_chart_write = mono

    # bring Strategy 2 / 3 up to date with whatever happened while the engine was not running
    for st in states.values():
        for lane in st.lanes:
            for strat in lane.duals:
                try:
                    catch_up(st, lane, strat)
                except Exception as e:
                    print(f"[{st.index.name}] {lane.minutes}-min {STRATEGIES[strat]} catch-up failed: {type(e).__name__}: {e}", flush=True)
            try:
                replay_bbrsi(st, lane)
            except Exception as e:
                print(f"[{st.index.name}] {lane.minutes}-min {STRATEGIES['bbrsi']} replay failed: {type(e).__name__}: {e}", flush=True)

    tokens = list(states)

    def on_connect(ws, response) -> None:
        ws.subscribe(tokens)
        ws.set_mode(ws.MODE_FULL, tokens)
        print(f"Subscribed to {', '.join(s.index.name for s in states.values())} on "
              f"{' and '.join(f'{m}-min' for m in TIMEFRAMES)} candles. Waiting for candle closes...")

    ticker = KiteTicker(cfg.api_key, kite.access_token)
    ticker.on_ticks = on_ticks
    ticker.on_connect = on_connect
    ticker.on_close = lambda ws, code, reason: print(f"WS closed: {code} {reason}")
    ticker.on_error = lambda ws, code, reason: print(f"WS error: {code} {reason}")
    ticker.connect(threaded=False)


if __name__ == "__main__":
    main()
