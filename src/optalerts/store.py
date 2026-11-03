"""SQLite log of every suggestion. The app only records suggestions; it never places orders."""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .config import BASE_TIMEFRAME, ROOT, TIMEFRAMES

DEFAULT_DB = ROOT / "data" / "signals.db"

SIGNALS_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    candle_time   TEXT NOT NULL,
    underlying    TEXT NOT NULL,
    side          TEXT NOT NULL,
    tradingsymbol TEXT,
    expiry        TEXT,
    strike        REAL,
    option_ltp    REAL,
    spot          REAL NOT NULL,
    bb_lower      REAL,
    bb_mid        REAL,
    bb_upper      REAL,
    rsi           REAL,
    stop_spot     REAL,
    target_spot   REAL,
    stop_premium  REAL,
    target_premium REAL,
    risk_reward   REAL,
    trend         REAL,
    st_line       REAL
)
"""

# Columns added after the first release; existing databases are migrated in _connect().
SIGNAL_EXTRA_COLUMNS = ("stop_spot", "target_spot", "stop_premium", "target_premium", "risk_reward", "trend", "st_line",
                        "st_fast", "st_slow")
# Text columns added later, with the default that old rows (all from the Bollinger + RSI strategy) take.
SIGNAL_TEXT_COLUMNS = {"strategy": "'bbrsi'", "action": "'ENTER'", "note": "NULL"}
PAPER_TEXT_COLUMNS = {"strategy": "'bbrsi'"}

CANDLES_SCHEMA = """
CREATE TABLE IF NOT EXISTS candles (
    underlying TEXT NOT NULL,
    start      TEXT NOT NULL,
    open       REAL NOT NULL,
    high       REAL NOT NULL,
    low        REAL NOT NULL,
    close      REAL NOT NULL,
    closed     INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (underlying, start)
)
"""

def candle_table(minutes: int = BASE_TIMEFRAME) -> str:
    """The 5-minute candles keep the original table; other sizes get one table each (a fixed set, never user input)."""
    if minutes == BASE_TIMEFRAME:
        return "candles"
    if minutes not in TIMEFRAMES:
        raise ValueError(f"unsupported candle size: {minutes}")
    return f"candles_{minutes}m"


CONTRACTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS contracts (
    underlying TEXT PRIMARY KEY,
    symbol     TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

PAPER_COLUMNS = (
    "strategy", "signal_id", "opened_at", "underlying", "side", "tradingsymbol", "expiry", "strike", "exchange",
    "lots", "multiplier", "qty", "entry_premium", "entry_spot", "stop_spot", "target_spot", "stop_premium",
    "target_premium", "status", "note", "last_premium", "last_spot", "last_updated",
    "closed_at", "exit_premium", "exit_spot", "exit_reason", "charges", "pnl_gross", "pnl_net",
)
PAPER_SCHEMA = """
CREATE TABLE IF NOT EXISTS paper_trades (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id      INTEGER,
    opened_at      TEXT NOT NULL,
    underlying     TEXT NOT NULL,
    side           TEXT NOT NULL,
    tradingsymbol  TEXT,
    expiry         TEXT,
    strike         REAL,
    exchange       TEXT,
    lots           INTEGER,
    multiplier     INTEGER,
    qty            INTEGER,
    entry_premium  REAL,
    entry_spot     REAL,
    stop_spot      REAL,
    target_spot    REAL,
    stop_premium   REAL,
    target_premium REAL,
    status         TEXT NOT NULL,
    note           TEXT,
    last_premium   REAL,
    last_spot      REAL,
    last_updated   TEXT,
    closed_at      TEXT,
    exit_premium   REAL,
    exit_spot      REAL,
    exit_reason    TEXT,
    charges        REAL,
    pnl_gross      REAL,
    pnl_net        REAL
)
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # lets the UI read while the app writes
    conn.execute(SIGNALS_SCHEMA)
    have = {r["name"] for r in conn.execute("PRAGMA table_info(signals)")}
    for col in SIGNAL_EXTRA_COLUMNS:
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE signals ADD COLUMN {col} REAL")
            except sqlite3.OperationalError:
                pass  # the engine and dashboard can race to migrate; the loser sees "duplicate column"
    _add_text_columns(conn, "signals", SIGNAL_TEXT_COLUMNS)
    for m in TIMEFRAMES:
        conn.execute(CANDLES_SCHEMA.replace("candles", candle_table(m), 1))
    conn.execute(CONTRACTS_SCHEMA)
    conn.execute(PAPER_SCHEMA)
    _add_text_columns(conn, "paper_trades", PAPER_TEXT_COLUMNS)
    return conn


def _add_text_columns(conn: sqlite3.Connection, table: str, columns: dict) -> None:
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col, default in columns.items():
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT {default}")
            except sqlite3.OperationalError:
                pass  # the engine and dashboard can race to migrate


def add_signal(
    *,
    candle_time: datetime,
    underlying: str,
    side: str,
    spot: float,
    tradingsymbol: Optional[str] = None,
    expiry: Optional[str] = None,
    strike: Optional[float] = None,
    option_ltp: Optional[float] = None,
    bb_lower: Optional[float] = None,
    bb_mid: Optional[float] = None,
    bb_upper: Optional[float] = None,
    rsi: Optional[float] = None,
    stop_spot: Optional[float] = None,
    target_spot: Optional[float] = None,
    stop_premium: Optional[float] = None,
    target_premium: Optional[float] = None,
    risk_reward: Optional[float] = None,
    trend: Optional[float] = None,
    st_line: Optional[float] = None,
    st_fast: Optional[float] = None,
    st_slow: Optional[float] = None,
    strategy: str = "bbrsi",
    action: str = "ENTER",
    note: Optional[str] = None,
    db_path: Path = DEFAULT_DB,
) -> int:
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO signals (created_at, candle_time, underlying, side, tradingsymbol, expiry,"
                " strike, option_ltp, spot, bb_lower, bb_mid, bb_upper, rsi,"
                " stop_spot, target_spot, stop_premium, target_premium, risk_reward, trend, st_line,"
                " st_fast, st_slow, strategy, action, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    datetime.now().isoformat(timespec="seconds"), candle_time.isoformat(timespec="seconds"),
                    underlying, side, tradingsymbol, expiry, strike, option_ltp, spot,
                    bb_lower, bb_mid, bb_upper, rsi,
                    stop_spot, target_spot, stop_premium, target_premium, risk_reward, trend, st_line,
                    st_fast, st_slow, strategy, action, note,
                ),
            )
        return int(cur.lastrowid)
    finally:
        conn.close()


def list_signals(limit: int = 200, db_path: Path = DEFAULT_DB) -> List[dict]:
    conn = _connect(db_path)
    try:
        rows = conn.execute("SELECT * FROM signals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def signal_exists(strategy: str, underlying: str, candle_time: datetime, side: str, action: str = "ENTER",
                  db_path: Path = DEFAULT_DB) -> bool:
    """Has this exact alert already been recorded? A restart that re-evaluates a candle must not alert twice."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM signals WHERE strategy = ? AND underlying = ? AND candle_time = ? AND side = ? AND action = ? LIMIT 1",
            (strategy, underlying, candle_time.isoformat(timespec="seconds"), side, action)).fetchone()
        return row is not None
    finally:
        conn.close()


def last_signal(strategy: str, underlying: str, db_path: Path = DEFAULT_DB) -> Optional[dict]:
    """The most recent alert of a strategy for an index (used to rebuild an open position after a restart)."""
    conn = _connect(db_path)
    try:
        row = conn.execute("SELECT * FROM signals WHERE strategy = ? AND underlying = ? ORDER BY id DESC LIMIT 1",
                           (strategy, underlying)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def upsert_candles(underlying: str, candles: List[dict], db_path: Path = DEFAULT_DB, minutes: int = BASE_TIMEFRAME) -> None:
    """Insert or merge candles. Each dict: start (datetime), open, high, low, close, closed (bool).

    On conflict the stored open is kept and high/low are widened, so a candle the engine joined
    mid-way (its first live tick is not the true open) keeps the correct open from history.
    """
    if not candles:
        return
    table = candle_table(minutes)
    conn = _connect(db_path)
    try:
        with conn:
            conn.executemany(
                f"INSERT INTO {table} (underlying, start, open, high, low, close, closed)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(underlying, start) DO UPDATE SET"
                " high=max(high, excluded.high), low=min(low, excluded.low),"
                " close=excluded.close, closed=max(closed, excluded.closed)",
                [
                    (underlying, c["start"].isoformat(timespec="seconds"), c["open"], c["high"],
                     c["low"], c["close"], 1 if c.get("closed") else 0)
                    for c in candles
                ],
            )
    finally:
        conn.close()


def list_candles(underlying: str, limit: int = 600, db_path: Path = DEFAULT_DB, minutes: int = BASE_TIMEFRAME) -> List[dict]:
    """Most recent `limit` candles of one size, oldest first."""
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            f"SELECT * FROM {candle_table(minutes)} WHERE underlying = ? ORDER BY start DESC LIMIT ?", (underlying, limit)
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
    finally:
        conn.close()


def set_contract(underlying: str, symbol: str, db_path: Path = DEFAULT_DB) -> None:
    """Remember which instrument the engine streams for an underlying (e.g. GOLD -> GOLD26DECFUT), for the charts."""
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO contracts (underlying, symbol, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(underlying) DO UPDATE SET symbol = excluded.symbol, updated_at = excluded.updated_at",
                (underlying, symbol, datetime.now().isoformat(timespec="seconds")),
            )
    finally:
        conn.close()


def get_contracts(db_path: Path = DEFAULT_DB) -> dict:
    conn = _connect(db_path)
    try:
        return {r["underlying"]: r["symbol"] for r in conn.execute("SELECT underlying, symbol FROM contracts")}
    finally:
        conn.close()


def add_paper_trade(db_path: Path = DEFAULT_DB, **fields) -> int:
    """Record a simulated trade (status OPEN, or REJECTED with a note). Returns its id."""
    unknown = set(fields) - set(PAPER_COLUMNS)
    if unknown:
        raise ValueError(f"unknown paper trade fields: {sorted(unknown)}")
    cols = list(fields)
    conn = _connect(db_path)
    try:
        with conn:
            cur = conn.execute(
                f"INSERT INTO paper_trades ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})",
                [fields[c] for c in cols],
            )
            return int(cur.lastrowid)
    finally:
        conn.close()


def update_paper_trade(trade_id: int, db_path: Path = DEFAULT_DB, **fields) -> None:
    unknown = set(fields) - set(PAPER_COLUMNS)
    if unknown:
        raise ValueError(f"unknown paper trade fields: {sorted(unknown)}")
    if not fields:
        return
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                f"UPDATE paper_trades SET {', '.join(f'{c} = ?' for c in fields)} WHERE id = ?",
                [*fields.values(), trade_id],
            )
    finally:
        conn.close()


def list_paper_trades(db_path: Path = DEFAULT_DB, status: Optional[str] = None) -> List[dict]:
    conn = _connect(db_path)
    try:
        if status:
            rows = conn.execute("SELECT * FROM paper_trades WHERE status = ? ORDER BY id DESC", (status,))
        else:
            rows = conn.execute("SELECT * FROM paper_trades ORDER BY id DESC")
        return [dict(r) for r in rows]
    finally:
        conn.close()
