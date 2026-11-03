from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Index:
    name: str               # underlying name as it appears in the option instrument dump
    spot_exchange: str      # exchange the index itself is listed on
    spot_tradingsymbol: str  # index tradingsymbol there (token is looked up at start-up)
    option_exchange: str    # exchange its options trade on
    strike_step: int        # gap between strikes, used to round to the ATM strike
    kind: str = "index"     # "index": the index itself is streamed. "future": MCX commodity, its futures contract is streamed
    multiplier: Optional[int] = None  # rupees per 1.00 of option price per lot, when the dump's lot_size is not it (MCX)
    tick: float = 0.05      # option price tick, used to round estimated option levels
    open: Tuple[int, int] = (9, 15)    # (hour, minute) the market opens; ticks before this are not trading
    close: Tuple[int, int] = (15, 30)  # (hour, minute) the market closes; ticks from here on are not trading, and it is
                                       # also when the paper-trading square-off is measured from


INDICES = {
    "NIFTY": Index("NIFTY", "NSE", "NIFTY 50", "NFO", 50),
    "BANKNIFTY": Index("BANKNIFTY", "NSE", "NIFTY BANK", "NFO", 100),
    "SENSEX": Index("SENSEX", "BSE", "SENSEX", "BFO", 100),
    # MCX options are options on a futures contract. Kite lists every MCX lot_size as 1, so the per-lot value of a
    # 1.00 price move is set here from the contract specs: GOLD 1 kg quoted per 10 g (100), SILVER 30 kg per kg (30),
    # CRUDEOIL 100 barrels (100). Strike steps and ticks match Kite's instrument dump.
    "GOLD": Index("GOLD", "MCX", "GOLD", "MCX", 500, kind="future", multiplier=100, tick=0.5, open=(9, 0), close=(23, 30)),
    "SILVER": Index("SILVER", "MCX", "SILVER", "MCX", 1000, kind="future", multiplier=30, tick=0.5, open=(9, 0), close=(23, 30)),
    "CRUDEOIL": Index("CRUDEOIL", "MCX", "CRUDEOIL", "MCX", 50, kind="future", multiplier=100, tick=0.1, open=(9, 0), close=(23, 30)),
}


def in_session(index: Index, ts) -> bool:
    """Is this timestamp inside the market's trading hours? After the close Kite keeps repeating the last price, and
    that must never be turned into candles."""
    minutes = ts.hour * 60 + ts.minute
    return index.open[0] * 60 + index.open[1] <= minutes < index.close[0] * 60 + index.close[1]


def entry_allowed(index: Index, ts, minutes: int) -> bool:
    """May a NEW position be entered at this time? Not in the first or last `minutes` of the session, when prices are
    erratic and spreads wide. `ts` is the moment the entry would be made (a candle's close). Exits are never blocked."""
    m = ts.hour * 60 + ts.minute
    return index.open[0] * 60 + index.open[1] + minutes <= m < index.close[0] * 60 + index.close[1] - minutes


# The strategies the app runs; every alert, paper trade and backtest is tagged with one of these keys.
STRATEGIES = {
    "bbrsi": "Bollinger + RSI",
    "st2": "Dual Supertrend",
}

# Every strategy runs on each of these candle sizes (minutes), each with its own alerts and its own paper account.
# A "lane" is one strategy on one candle size. The 5-minute lane keeps the plain strategy key ("bbrsi", "st2") so all the
# data recorded before 1-minute candles were added still belongs to it; other sizes are tagged "<strategy>@<minutes>".
TIMEFRAMES = (5, 1)
BASE_TIMEFRAME = 5


def lane_key(strategy: str, minutes: int) -> str:
    return strategy if minutes == BASE_TIMEFRAME else f"{strategy}@{minutes}"


def split_lane(key: str):
    """'st2@1' -> ('st2', 1); 'st2' -> ('st2', 5)."""
    strategy, _, minutes = key.partition("@")
    return strategy, int(minutes) if minutes.isdigit() else BASE_TIMEFRAME


LANES = {lane_key(s, m): (s, m) for m in TIMEFRAMES for s in STRATEGIES}   # 5-minute lanes first
LANE_LABELS = {k: f"{STRATEGIES[s]} · {m}-min" for k, (s, m) in LANES.items()}


@dataclass(frozen=True)
class Config:
    api_key: str
    api_secret: str
    telegram_bot_token: str
    telegram_chat_id: str
    desktop_notify: bool
    underlyings: Tuple[str, ...]
    candle_minutes: int
    bb_period: int
    bb_std: float
    rsi_period: int
    rsi_oversold: float
    rsi_overbought: float
    sl_buffer: float = 0.25   # stop buffer, as a fraction of half the Bollinger band width
    option_delta: float = 0.5  # assumed option delta for premium estimates
    supertrend: bool = True    # require the Supertrend trend to agree with the signal
    st_period: int = 10
    st_mult: float = 3.0
    confirm_candle: bool = False  # wait for a red (PE) / green (CE) candle after the setup candle
    confirm_minutes: int = 1      # size of that confirmation candle (never larger than candle_minutes)
    no_trade_minutes: int = 10    # no NEW entries in the first / last this-many minutes of the session (exits still happen)
    # Strategy 2: two Supertrends on the same candles. Both green = hold a CE, both red = hold a PE, disagree = flat.
    st2_enabled: bool = True
    st2_period: int = 13
    st2_fast_mult: float = 2.0
    st2_slow_mult: float = 4.0
    # Paper trading: every alert opens a SIMULATED position. Nothing here ever reaches a broker.
    paper_trading: bool = True
    paper_capital: float = 1_000_000.0       # starting balance of the simulated account (rupees)
    paper_lots: int = 2                      # lots per simulated trade
    paper_slippage_pct: float = 0.5          # fill worse than the quoted price by this much, on entry and on exit
    paper_brokerage: float = 20.0            # flat rupees per executed order (entry and exit are one order each)
    paper_max_open_per_underlying: int = 1   # a new alert is skipped while this index already has a position open
    paper_squareoff_minutes: int = 5         # close everything this many minutes before the market closes


def load_config() -> Config:
    raw = os.getenv("UNDERLYINGS", "NIFTY,BANKNIFTY,SENSEX")
    underlyings = tuple(u.strip().upper() for u in raw.split(",") if u.strip())
    unknown = [u for u in underlyings if u not in INDICES]
    if not underlyings or unknown:
        raise ValueError(f"UNDERLYINGS must be a comma-separated subset of {list(INDICES)}, got {raw!r}")
    candle_minutes = int(os.getenv("CANDLE_MINUTES", "5"))
    return Config(
        api_key=os.getenv("KITE_API_KEY", ""),
        api_secret=os.getenv("KITE_API_SECRET", ""),
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        desktop_notify=os.getenv("DESKTOP_NOTIFY", "1").strip().lower() not in ("0", "false", "no", "off"),
        underlyings=underlyings,
        candle_minutes=candle_minutes,
        bb_period=int(os.getenv("BB_PERIOD", "20")),
        bb_std=float(os.getenv("BB_STD", "2")),
        rsi_period=int(os.getenv("RSI_PERIOD", "14")),
        rsi_oversold=float(os.getenv("RSI_OVERSOLD", "30")),
        rsi_overbought=float(os.getenv("RSI_OVERBOUGHT", "70")),
        sl_buffer=float(os.getenv("SL_BUFFER", "0.25")),
        option_delta=float(os.getenv("OPTION_DELTA", "0.5")),
        supertrend=os.getenv("SUPERTREND", "1").strip().lower() not in ("0", "false", "no", "off"),
        st_period=int(os.getenv("ST_PERIOD", "10")),
        st_mult=float(os.getenv("ST_MULT", "3")),
        confirm_candle=os.getenv("CONFIRM_CANDLE", "0").strip().lower() in ("1", "true", "yes", "on"),
        confirm_minutes=max(1, min(int(os.getenv("CONFIRM_MINUTES", "1")), candle_minutes)),
        no_trade_minutes=max(0, int(os.getenv("NO_TRADE_MINUTES", "10"))),
        st2_enabled=os.getenv("STRATEGY_ST2", "1").strip().lower() not in ("0", "false", "no", "off"),
        st2_period=int(os.getenv("ST2_PERIOD", "13")),
        st2_fast_mult=float(os.getenv("ST2_FAST_MULT", "2")),
        st2_slow_mult=float(os.getenv("ST2_SLOW_MULT", "4")),
        paper_trading=os.getenv("PAPER_TRADING", "1").strip().lower() not in ("0", "false", "no", "off"),
        paper_capital=float(os.getenv("PAPER_CAPITAL", "1000000")),
        paper_lots=max(1, int(os.getenv("PAPER_LOTS", "2"))),
        paper_slippage_pct=max(0.0, float(os.getenv("PAPER_SLIPPAGE_PCT", "0.5"))),
        paper_brokerage=max(0.0, float(os.getenv("PAPER_BROKERAGE", "20"))),
        paper_max_open_per_underlying=max(1, int(os.getenv("PAPER_MAX_OPEN_PER_UNDERLYING", "1"))),
        paper_squareoff_minutes=max(0, int(os.getenv("PAPER_SQUAREOFF_MINUTES", "5"))),
    )
