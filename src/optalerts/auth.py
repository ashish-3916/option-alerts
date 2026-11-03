"""Kite login. Access tokens expire daily (~6 AM), so we cache one per day.

First run of the day: open the printed login URL, log in, and paste either the
full redirect URL or just the request_token. The token is cached in .token.json.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, time, timedelta
from typing import Optional
from urllib.parse import parse_qs, urlparse

from kiteconnect import KiteConnect

from .config import ROOT, Config

TOKEN_FILE = ROOT / ".token.json"
EXPIRY = time(6, 0)


def _cached_token_valid(saved_at: datetime, now: datetime) -> bool:
    """Tokens die at 06:00; valid if saved after the most recent 06:00."""
    last_expiry = datetime.combine(now.date(), EXPIRY)
    if now < last_expiry:
        last_expiry -= timedelta(days=1)
    return saved_at >= last_expiry


def _load_cached(api_key: str) -> Optional[str]:
    if not TOKEN_FILE.exists():
        return None
    data = json.loads(TOKEN_FILE.read_text())
    if data.get("api_key") != api_key:
        return None
    saved_at = datetime.fromisoformat(data["saved_at"])
    if not _cached_token_valid(saved_at, datetime.now()):
        return None
    return data["access_token"]


def _save(api_key: str, access_token: str) -> None:
    TOKEN_FILE.write_text(
        json.dumps(
            {"api_key": api_key, "access_token": access_token, "saved_at": datetime.now().isoformat()}
        )
    )
    TOKEN_FILE.chmod(0o600)


def _extract_request_token(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("http"):
        qs = parse_qs(urlparse(raw).query)
        if "request_token" not in qs:
            raise ValueError("No request_token found in that URL")
        return qs["request_token"][0]
    return raw


def _require_keys(cfg: Config) -> None:
    if not cfg.api_key or not cfg.api_secret:
        raise SystemExit("Set KITE_API_KEY and KITE_API_SECRET in .env (see .env.example)")


def login(cfg: Config, raw: str) -> KiteConnect:
    """Exchange a request_token (or full redirect URL) for an access token and cache it."""
    _require_keys(cfg)
    kite = KiteConnect(api_key=cfg.api_key)
    request_token = _extract_request_token(raw)
    session = kite.generate_session(request_token, api_secret=cfg.api_secret)
    kite.set_access_token(session["access_token"])
    _save(cfg.api_key, session["access_token"])
    return kite


def get_kite(cfg: Config) -> KiteConnect:
    _require_keys(cfg)
    kite = KiteConnect(api_key=cfg.api_key)

    token = _load_cached(cfg.api_key)
    if token:
        kite.set_access_token(token)
        try:
            kite.profile()
            return kite
        except Exception:
            pass  # stale/invalid, fall through to fresh login

    print("No valid login for today. Open this URL and log in:\n")
    print(kite.login_url(), "\n")
    if not sys.stdin.isatty():
        raise SystemExit(
            "Then run:  python -m optalerts.auth '<redirect URL or request_token>'\n"
            "and start the app again."
        )
    return login(cfg, input("Paste the redirect URL (or request_token): "))


if __name__ == "__main__":
    from .config import load_config

    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m optalerts.auth '<redirect URL or request_token>'")
    login(load_config(), sys.argv[1])
    print("Login OK. Token cached until 6 AM tomorrow. Now start: python -m optalerts.main")
