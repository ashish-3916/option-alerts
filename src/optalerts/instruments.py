"""Find the ATM option contract for a signal from Kite's instrument dump."""
from __future__ import annotations

from datetime import date
from typing import Dict, Optional, Tuple

import pandas as pd


def resolve_underlying(kite, index, dumps: Dict[str, list], today: Optional[date] = None) -> Tuple[int, str]:
    """The instrument to stream for this underlying: (token, tradingsymbol).

    Indices (NIFTY 50, NIFTY BANK, SENSEX) are looked up directly. MCX commodities have no spot price, their options sit
    on a futures contract: the one expiring on or after the nearest option expiry, which is that option series' own
    underlying (e.g. GOLD options expiring 27 Nov are on the GOLD December future).
    """
    if index.spot_exchange not in dumps:
        dumps[index.spot_exchange] = kite.instruments(index.spot_exchange)
    rows = dumps[index.spot_exchange]
    if index.kind == "future":
        today = today or date.today()
        mine = [r for r in rows if r["name"] == index.name]
        futs = sorted((r for r in mine if r["instrument_type"] == "FUT" and r["expiry"] >= today), key=lambda r: r["expiry"])
        if not futs:
            raise LookupError(f"no live {index.name} future on {index.spot_exchange}")
        opt_expiries = [r["expiry"] for r in mine if r["instrument_type"] in ("CE", "PE") and r["expiry"] >= today]
        nearest = min(opt_expiries) if opt_expiries else today
        fut = next((f for f in futs if f["expiry"] >= nearest), futs[0])
        return int(fut["instrument_token"]), fut["tradingsymbol"]
    for row in rows:
        if row["tradingsymbol"] == index.spot_tradingsymbol and row["segment"] == "INDICES":
            return int(row["instrument_token"]), row["tradingsymbol"]
    raise LookupError(f"index {index.spot_exchange}:{index.spot_tradingsymbol} not found in instrument dump")


def resolve_token(kite, index, dumps: Dict[str, list]) -> int:
    return resolve_underlying(kite, index, dumps)[0]


def load_options(kite, underlying: str, exchange: str = "NFO") -> pd.DataFrame:
    """Download the exchange's F&O instruments (NFO or BFO) and keep only this underlying's options."""
    df = pd.DataFrame(kite.instruments(exchange))
    df = df[(df["name"] == underlying) & (df["instrument_type"].isin(["CE", "PE"]))].copy()
    df["expiry"] = pd.to_datetime(df["expiry"]).dt.date
    return df


def atm_strike(spot: float, step: int) -> int:
    return int(round(spot / step) * step)


def pick_option(options: pd.DataFrame, spot: float, side: str, step: int, today: Optional[date] = None) -> Optional[dict]:
    """Nearest-expiry ATM CE (for BUY_CE) or PE (for BUY_PE)."""
    today = today or date.today()
    opt_type = "CE" if side == "BUY_CE" else "PE"
    live = options[options["expiry"] >= today]
    if live.empty:
        return None
    expiry = live["expiry"].min()
    strike = atm_strike(spot, step)
    row = live[(live["expiry"] == expiry) & (live["strike"] == strike) & (live["instrument_type"] == opt_type)]
    if row.empty:
        return None
    return row.iloc[0].to_dict()
