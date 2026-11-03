"""Live loop for every configured index: ticks -> candles -> indicators -> signal -> ATM option alert.

Suggestions only: nothing here places or modifies an order.

Run:  python -m optalerts.main
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd
from kiteconnect import KiteTicker

from . import store
from .auth import get_kite
from .candles import Candle, CandleBuilder
from .config import BASE_TIMEFRAME, INDICES, TIMEFRAMES, Config, Index, entry_allowed, in_session, lane_key, load_config
from .instruments import load_options, pick_option, resolve_underlying
from .levels import compute_levels
from .notifier import Notifier
from .paper import PaperTrader
from .strategy import Signal, confirm, evaluate
from .strategy_st2 import FLAT, dual_states, latest, step

HISTORY_DAYS = 7  # enough 5-min bars to warm up indicators
CHART_WRITE_EVERY = 1.0  # seconds between writes of the still-forming candle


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
    st2_state: int = 0                         # strategy 2: combined Supertrend state on the last closed candle
    st2_position: int = 0                      # strategy 2: +1 holding a CE, -1 holding a PE, 0 flat
    st2_day: str = ""                          # the session date that position belongs to (it is intraday)
    st2_option: Optional[dict] = None          # the contract the strategy-2 alert pointed at, for its exit alert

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


def lane_interval(minutes: int) -> str:
    return f"{minutes}minute" if minutes > 1 else "minute"


def main() -> None:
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
            # a confirmation candle is never larger than the candles it confirms
            lcfg = replace(cfg, candle_minutes=minutes, confirm_minutes=max(1, min(cfg.confirm_minutes, minutes)))
            try:
                hist = kite.historical_data(token, now - timedelta(days=HISTORY_DAYS), now, interval)
            except Exception as e:  # one candle size failing must not take the other down
                print(f"[{name}] {minutes}-min lane SKIPPED, history failed: {type(e).__name__}: {e}")
                continue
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
                        cbuilder=CandleBuilder(lcfg.confirm_minutes) if cfg.confirm_candle else None)
            if cfg.st2_enabled and len(closes) >= cfg.st2_period * 3:
                # start from the market's current state, so a trend already under way is not entered mid-way
                lane.st2_state = int(dual_states(pd.Series(highs), pd.Series(lows), pd.Series(closes), lcfg)["state"].iloc[-1])
            # a position the last run opened and never closed is still open: pick it up, or its exit would never fire
            last = store.last_signal(lane.key("st2"), name)
            if cfg.st2_enabled and last and last["action"] == "ENTER" and last["candle_time"][:10] == now.strftime("%Y-%m-%d"):
                lane.st2_position = 1 if last["side"] == "BUY_CE" else -1
                lane.st2_day = last["candle_time"][:10]
                lane.st2_option = ({"tradingsymbol": last["tradingsymbol"], "expiry": last["expiry"], "strike": last["strike"]}
                                   if last.get("tradingsymbol") else None)
                print(f"[{name}] {minutes}-min: resuming the open Strategy 2 {last['side'].replace('_', ' ')} from {last['candle_time']}")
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

    def handle_closed(st: UnderlyingState, lane: Lane, candle) -> None:
        name = st.index.name
        lcfg = lane.cfg
        store.upsert_candles(name, [candle_row(candle, True)], minutes=lane.minutes)
        lane.closes.append(candle.close)
        lane.highs.append(candle.high)
        lane.lows.append(candle.low)
        if cfg.st2_enabled:
            try:
                handle_st2(st, lane, candle)
            except Exception as e:  # strategy 2 must never stop strategy 1
                print(f"[{candle.start:%H:%M}] {name}{lane.tag} strategy 2 error: {type(e).__name__}: {e}", flush=True)
        sig = evaluate(pd.DataFrame({"high": lane.highs, "low": lane.lows, "close": lane.closes}), candle.start, lcfg)
        if lane.minutes == BASE_TIMEFRAME:  # the 1-minute lane would print a line a minute per index
            print(f"[{candle.start:%H:%M}] {name} close={candle.close:.2f}", flush=True)
        if sig is None:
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

    def handle_st2(st: UnderlyingState, lane: Lane, candle) -> None:
        """Strategy 2 on a closed candle: both Supertrends green -> CE, both red -> PE, they disagree -> exit."""
        name = st.index.name
        skey = lane.key("st2")
        frame = pd.DataFrame({"high": lane.highs, "low": lane.lows, "close": lane.closes})
        now_state = latest(frame, lane.cfg)
        if now_state is None:
            return
        day = f"{candle.start:%Y-%m-%d}"
        if lane.st2_position != FLAT and lane.st2_day != day:
            lane.st2_position = FLAT  # yesterday's position was intraday: paper trading squared it off at the close
        action, new_pos = step(lane.st2_position, lane.st2_state, now_state.state)
        old_pos = lane.st2_position
        if action and "ENTER" in action and not entry_allowed(
                st.index, candle.start + timedelta(minutes=lane.minutes), cfg.no_trade_minutes):
            print(f"[{candle.start:%H:%M}] {name}{lane.tag} strategy 2 entry skipped, within {cfg.no_trade_minutes} min of the open/close", flush=True)
            action, new_pos = ("EXIT" if action.startswith("EXIT") else None), FLAT
        lane.st2_state = now_state.state
        if action is None:
            return
        spot = candle.close
        if store.signal_exists(skey, name, candle.start, "BUY_CE" if (old_pos if action.startswith("EXIT") else new_pos) == 1 else "BUY_PE",
                               "EXIT" if action.startswith("EXIT") else "ENTER"):
            lane.st2_position, lane.st2_day = new_pos, day
            return  # this candle was already acted on before a restart
        base = dict(candle_time=candle.start, underlying=name, spot=spot, st_fast=now_state.fast_line,
                    st_slow=now_state.slow_line, strategy=skey)
        if action.startswith("EXIT"):
            side = "BUY_CE" if old_pos == 1 else "BUY_PE"
            why = "the two Supertrends no longer agree" if now_state.state == FLAT else "the trend flipped"
            opt = lane.st2_option or {}
            ltp = None
            if opt.get("tradingsymbol"):
                key = f"{st.index.option_exchange}:{opt['tradingsymbol']}"
                try:
                    ltp = kite.ltp([key])[key]["last_price"]
                except Exception:
                    ltp = None
            store.add_signal(**base, side=side, action="EXIT", note=why, tradingsymbol=opt.get("tradingsymbol"),
                             expiry=opt.get("expiry"), strike=opt.get("strike"), option_ltp=ltp)
            closed = paper.close_position(skey, name, "SIGNAL", spot) if paper else 0
            notifier.send(f"EXIT {side.replace('_', ' ')}: {opt.get('tradingsymbol', name)}"
                          f"{f' @ ₹{ltp}' if ltp is not None else ''}\n{name} {spot:.2f} | {why}"
                          + (f"\nPaper trade: closing {closed} position(s)" if closed else ""),
                          title=f"{name} EXIT (Supertrend){lane.tag}")
            lane.st2_option = None
        if "ENTER" in action:
            side = "BUY_CE" if new_pos == 1 else "BUY_PE"
            opt = pick_option(st.options, spot, side, st.index.strike_step)
            ltp = None
            if opt is not None:
                key = f"{st.index.option_exchange}:{opt['tradingsymbol']}"
                try:
                    ltp = kite.ltp([key])[key]["last_price"]
                except Exception:
                    ltp = None
            lane.st2_option = opt
            extra = dict(tradingsymbol=opt["tradingsymbol"], expiry=str(opt["expiry"]), strike=float(opt["strike"]),
                         option_ltp=ltp) if opt is not None else {}
            sid = store.add_signal(**base, side=side, action="ENTER", note="both Supertrends " +
                                   ("green" if new_pos == 1 else "red"), **extra)
            paper_line = ""
            if paper:
                try:
                    from .levels import Levels
                    sg = Signal(side, candle.start, spot, 0.0, 0.0, 0.0, 0.0)
                    row = paper.open_from_signal(sid, sg, Levels(None, None, None, None, None), st.index, opt, ltp, skey)
                    paper_line = (f"\nPaper trade: opened {row['lots']} lots @ ₹{row['entry_premium']:.2f}"
                                  if row["status"] == "OPEN" else f"\nPaper trade: skipped ({row['note']})")
                except Exception as e:
                    paper_line = f"\nPaper trade: error ({type(e).__name__}: {e})"
            notifier.send(
                f"{side.replace('_', ' ')}: {opt['tradingsymbol'] if opt is not None else name}"
                f"{f' @ ₹{ltp}' if ltp is not None else ''}\n{name} {spot:.2f} | Supertrend({cfg.st2_period}, "
                f"{cfg.st2_fast_mult:g}) and ({cfg.st2_period}, {cfg.st2_slow_mult:g}) both "
                f"{'green' if new_pos == 1 else 'red'} on {lane.minutes}-min candles\nExit when the two disagree (no fixed stop or target)" + paper_line,
                title=f"{name} {side.replace('_', ' ')} (Supertrend){lane.tag}")
        lane.st2_position, lane.st2_day = new_pos, day

    def emit_signal(st: UnderlyingState, lane: Lane, sig: Signal) -> None:
        name = st.index.name
        lcfg = lane.cfg
        skey = lane.key("bbrsi")
        fires = sig.time + timedelta(minutes=lane.minutes + (lcfg.confirm_minutes if sig.confirmed else 0))
        if not entry_allowed(st.index, fires, cfg.no_trade_minutes):
            print(f"[{sig.time:%H:%M}] {name}{lane.tag} {sig.side} skipped, within {cfg.no_trade_minutes} min of the open/close", flush=True)
            return
        if store.signal_exists(skey, name, sig.time, sig.side, "ENTER"):
            print(f"[{sig.time:%H:%M}] {name}{lane.tag} {sig.side} already alerted for this candle, not repeating", flush=True)
            return
        opt = pick_option(st.options, sig.spot, sig.side, st.index.strike_step)
        title = f"{name} {sig.side.replace('_', ' ')}{lane.tag}"
        record = dict(
            candle_time=sig.time, underlying=name, side=sig.side, spot=sig.spot,
            bb_lower=sig.bb_lower, bb_mid=sig.bb_mid, bb_upper=sig.bb_upper, rsi=sig.rsi,
            trend=sig.trend, st_line=sig.st_line, strategy=skey,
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
                row = paper.open_from_signal(signal_id, sig, lv, st.index, opt_row, ltp, skey)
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
                title=title,
            )
            return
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
            title=title,
        )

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
