"""Read-only dashboard: suggestions log, live index charts, and the strategy setup.

Run:  python -m optalerts.web [--port 8000]   then open http://127.0.0.1:8000
Binds to localhost only. There are no order or trade endpoints, by design (the paper-trading page only displays simulated trades).
The only write is POST /api/settings, which flips the desktop-notification switch.
"""
from __future__ import annotations

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List, Optional
from urllib.parse import parse_qs, urlparse

import pandas as pd

import re

from . import settings
from .backtest import RESULT_DIR, result_path
from .config import (BASE_TIMEFRAME, DUAL_STRATEGIES, INDICES, LANE_LABELS, LANES, STRATEGIES, TIMEFRAMES, Config, dual_params, for_candles,
                     load_config)
from .indicators import bollinger, rsi, supertrend
from .paper import paper_payload
from .store import DEFAULT_DB, get_contracts, list_candles, list_paper_trades, list_signals

STATIC = Path(__file__).parent / "static"
PAGES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/chart": "chart.html",
    "/paper": "paper.html",
    "/backtest": "backtest.html",
    "/strategy": "strategy.html",
}
PAGE_BYTES = {path: (STATIC / name).read_bytes() for path, name in PAGES.items()}

# Shared theme assets. Explicit allow-list: no other file under static/ is ever served.
ASSETS = {
    "/static/theme.css": ("theme.css", "text/css; charset=utf-8"),
    "/static/theme.js": ("theme.js", "application/javascript; charset=utf-8"),
}
ASSET_BYTES = {path: ((STATIC / name).read_bytes(), ctype) for path, (name, ctype) in ASSETS.items()}

# six indices x six lanes x entries and exits add up fast (the busy 1-minute lanes alone give hundreds a day); a low cap hid the older
# indices, and cut trades in half so an entry and its exit no longer paired
SIGNAL_LIMIT = 5000
CHART_BARS = 150     # candles sent to the chart
CHART_HISTORY = 600  # candles used to settle the indicators before the visible window


def public_config(db_path: Path = DEFAULT_DB) -> dict:
    """Explicit allow-list: the API key and secret must never be served."""
    cfg = load_config()
    contracts = get_contracts(db_path)
    return {
        "underlyings": [
            {"name": n, "strike_step": INDICES[n].strike_step, "option_exchange": INDICES[n].option_exchange,
             "contract": contracts.get(n)}  # the instrument actually streamed, e.g. GOLD26DECFUT
            for n in cfg.underlyings
        ],
        "candle_minutes": cfg.candle_minutes,
        "timeframes": list(TIMEFRAMES),
        "bb_period": cfg.bb_period,
        "bb_std": cfg.bb_std,
        "rsi_period": cfg.rsi_period,
        "rsi_oversold": cfg.rsi_oversold,
        "rsi_overbought": cfg.rsi_overbought,
        # Strategy 1's RSI differs by candle size (1-minute is faster with wider thresholds)
        "rsi_by_timeframe": {str(m): {"period": for_candles(cfg, m).rsi_period, "oversold": for_candles(cfg, m).rsi_oversold,
                                      "overbought": for_candles(cfg, m).rsi_overbought} for m in TIMEFRAMES},
        "sl_buffer": cfg.sl_buffer,
        "option_delta": cfg.option_delta,
        "supertrend": cfg.supertrend,
        "st_period": cfg.st_period,
        "st_mult": cfg.st_mult,
        # Strategy 1's trend filter per candle size: the pair of Supertrends that must agree (absent = the single one above)
        "filter_pair_by_timeframe": {str(m): dict(zip(("fast_period", "fast_mult", "slow_period", "slow_mult"), for_candles(cfg, m).filter_dual))
                                     for m in TIMEFRAMES if for_candles(cfg, m).filter_dual},
        "confirm_candle": cfg.confirm_candle,
        "confirm_minutes": cfg.confirm_minutes,
        "no_trade_minutes": cfg.no_trade_minutes,
        "st2_enabled": cfg.st2_enabled,
        "st2_period": cfg.st2_period,
        "st2_fast_mult": cfg.st2_fast_mult,
        "st2_slow_mult": cfg.st2_slow_mult,
        "st3_enabled": cfg.st3_enabled,
        # the two dual-Supertrend strategies' settings, so the pages never hard-code them
        "dual": {s: dict(zip(("fast_period", "fast_mult", "slow_period", "slow_mult"), dual_params(cfg, s))) for s in DUAL_STRATEGIES},
    }


def _num(x) -> Optional[float]:
    return None if pd.isna(x) else round(float(x), 2)


def candles_payload(underlying: str, cfg: Config, db_path: Path = DEFAULT_DB, minutes: int = BASE_TIMEFRAME) -> List[dict]:
    """Candles plus Bollinger/RSI values, from the same indicator code the engine uses."""
    rows = list_candles(underlying, CHART_HISTORY, db_path, minutes)
    if not rows:
        return []
    closes = pd.Series([r["close"] for r in rows], dtype=float)
    bb = bollinger(closes, cfg.bb_period, cfg.bb_std)
    r = rsi(closes, cfg.rsi_period)
    st = supertrend(pd.Series([x["high"] for x in rows], dtype=float), pd.Series([x["low"] for x in rows], dtype=float),
                    closes, cfg.st_period, cfg.st_mult)
    first = max(len(rows) - CHART_BARS, 0)
    return [
        {
            "t": rows[i]["start"], "o": rows[i]["open"], "h": rows[i]["high"], "l": rows[i]["low"],
            "c": rows[i]["close"], "closed": bool(rows[i]["closed"]),
            "bb_lower": _num(bb["lower"].iloc[i]), "bb_mid": _num(bb["mid"].iloc[i]),
            "bb_upper": _num(bb["upper"].iloc[i]), "rsi": _num(r.iloc[i]),
            "st_line": _num(st["line"].iloc[i]), "st_dir": None if pd.isna(st["direction"].iloc[i]) else int(st["direction"].iloc[i]),
        }
        for i in range(first, len(rows))
    ]


class Handler(BaseHTTPRequestHandler):
    db_path = DEFAULT_DB
    backtest_dir = RESULT_DIR
    settings_path = settings.SETTINGS_FILE

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        path = url.path
        if path in PAGE_BYTES:
            self._send(200, PAGE_BYTES[path], "text/html; charset=utf-8")
        elif path in ASSET_BYTES:
            body, ctype = ASSET_BYTES[path]
            self._send(200, body, ctype)
        elif path == "/api/config":
            self._json(public_config(self.db_path))
        elif path == "/api/settings":
            self._json(self._settings())
        elif path == "/api/backtests":
            found = sorted(int(m.group(1)) for f in Path(self.backtest_dir).glob("backtest_*min.json")
                           if (m := re.fullmatch(r"backtest_(\d+)min\.json", f.name)))
            live = load_config().candle_minutes
            # which strategies have a saved result, and for which candle sizes
            strategies = {}
            for key in STRATEGIES:
                have = [m for m in (3, 5) if result_path(m, Path(self.backtest_dir), key).exists()]
                if have:
                    strategies[key] = have
            self._json({"available": found, "default": live if live in found else (found[0] if found else None),
                        "strategies": strategies})
        elif path == "/api/backtest":
            # only a plain number is accepted, so the query can never name an arbitrary file
            raw = parse_qs(url.query).get("minutes", [""])[0]
            minutes = int(raw) if raw.isdigit() else load_config().candle_minutes
            strategy = parse_qs(url.query).get("strategy", ["bbrsi"])[0]
            if strategy not in STRATEGIES:  # only a known key ever reaches the file name
                strategy = "bbrsi"
            try:
                body = result_path(minutes, Path(self.backtest_dir), strategy).read_bytes()
                json.loads(body)  # never serve a corrupt file
            except (OSError, ValueError):
                body = b"{}"
            self._send(200, body, "application/json")
        elif path == "/api/trade-charts":
            # fixed file name (the one-year Strategy 2 run in index points): the query never names a file
            try:
                body = (Path(self.backtest_dir) / "backtest_st2_nifty_365d_points.json").read_bytes()
                json.loads(body)
            except (OSError, ValueError):
                body = b"{}"
            self._send(200, body, "application/json")
        elif path == "/api/paper":
            key = parse_qs(url.query).get("strategy", ["bbrsi"])[0]
            day = parse_qs(url.query).get("date", [""])[0]
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):   # only a plain date ever reaches the filter
                day = None
            cfg = load_config()
            und = parse_qs(url.query).get("underlying", [""])[0].upper()
            side = parse_qs(url.query).get("side", [""])[0]
            self._json(paper_payload(cfg, self.db_path, key if key in LANES else "bbrsi", day,
                                     und if und in cfg.underlyings else None, side if side in ("BUY_CE", "BUY_PE") else None))
        elif path == "/api/signals":
            rows = list_signals(SIGNAL_LIMIT, db_path=self.db_path)
            # each alert carries the paper trade it opened (how it ended: target, stop, signal, end of day), so the page can show
            # a suggestion and its outcome as one row
            keep = ("status", "exit_reason", "entry_premium", "exit_premium", "entry_spot", "exit_spot", "closed_at", "pnl_net", "note")
            by_signal = {t["signal_id"]: t for t in list_paper_trades(self.db_path) if t.get("signal_id") is not None}
            for r in rows:
                t = by_signal.get(r["id"])
                r["paper"] = {k: t.get(k) for k in keep} if t else None
            self._json(rows)
        elif path == "/api/candles":
            cfg = load_config()
            default = cfg.underlyings[0]
            underlying = parse_qs(url.query).get("underlying", [default])[0].upper()
            raw = parse_qs(url.query).get("minutes", [str(BASE_TIMEFRAME)])[0]
            minutes = int(raw) if raw.isdigit() and int(raw) in TIMEFRAMES else BASE_TIMEFRAME
            if underlying not in cfg.underlyings:
                self._json({"error": f"unknown underlying {underlying!r}"}, 400)
            else:
                self._json(candles_payload(underlying, cfg, self.db_path, minutes))
        else:
            self._send(404, b"not found", "text/plain")

    def _settings(self) -> dict:
        return {"desktop_notify": bool(settings.get("desktop_notify", load_config().desktop_notify, self.settings_path)),
                "notify_lanes": settings.notify_lanes(self.settings_path),
                "lanes": [{"key": k, "label": v} for k, v in LANE_LABELS.items()]}

    def do_POST(self) -> None:  # noqa: N802
        """The one write the dashboard allows: the desktop-notification switch. Nothing here can place or change a trade.
        It needs a JSON body and a localhost Host header; a web page on another site cannot send that (the JSON content type
        forces a cross-site preflight, which this server never answers)."""
        host = (self.headers.get("Host") or "").split(":")[0]
        if urlparse(self.path).path != "/api/settings":
            self._send(404, b"not found", "text/plain")
        elif host not in ("127.0.0.1", "localhost") or (self.headers.get("Content-Type") or "").split(";")[0] != "application/json":
            self._send(403, b"forbidden", "text/plain")
        else:
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 4096)) or b"{}")
                known = ("desktop_notify", "notify_lanes")
                if not isinstance(body, dict) or not body or any(k not in known for k in body):
                    raise ValueError("send desktop_notify and/or notify_lanes")
                if "desktop_notify" in body and not isinstance(body["desktop_notify"], bool):
                    raise ValueError("desktop_notify must be true or false")
                if "notify_lanes" in body and not (isinstance(body["notify_lanes"], list) and all(k in LANES for k in body["notify_lanes"])):
                    raise ValueError("notify_lanes must be a list of lane keys")
            except (ValueError, TypeError) as e:
                self._json({"error": str(e)}, 400)
                return
            if "desktop_notify" in body:
                settings.set_bool("desktop_notify", body["desktop_notify"], self.settings_path)
            if "notify_lanes" in body:
                settings.set_notify_lanes(body["notify_lanes"], self.settings_path)
            self._json(self._settings())

    def log_message(self, fmt, *args) -> None:  # keep the terminal quiet
        pass


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite file to read (default: data/signals.db)")
    args = ap.parse_args()
    Handler.db_path = args.db
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Dashboard: http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
