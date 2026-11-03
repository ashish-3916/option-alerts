import json
import subprocess
import threading
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from optalerts import notifier, store
from optalerts.config import INDICES, load_config
from optalerts.web import Handler, candles_payload


def test_default_underlyings_cover_all_three(monkeypatch):
    monkeypatch.delenv("UNDERLYINGS", raising=False)
    assert load_config().underlyings == ("NIFTY", "BANKNIFTY", "SENSEX")


def test_bad_underlying_rejected(monkeypatch):
    monkeypatch.setenv("UNDERLYINGS", "NIFTY,FINNIFTY")
    with pytest.raises(ValueError):
        load_config()


def test_index_table():
    assert INDICES["SENSEX"].option_exchange == "BFO" and INDICES["SENSEX"].spot_exchange == "BSE"
    assert INDICES["NIFTY"].option_exchange == "NFO" and INDICES["NIFTY"].strike_step == 50
    assert INDICES["BANKNIFTY"].strike_step == 100


def test_candle_upsert_keeps_open_widens_range_and_stays_closed(tmp_path):
    db = tmp_path / "s.db"
    t = datetime(2026, 11, 3, 10, 0)
    store.upsert_candles("NIFTY", [dict(start=t, open=100, high=105, low=99, close=101, closed=False)], db)
    # engine joined mid-candle: its "open" is just the first tick it saw
    store.upsert_candles("NIFTY", [dict(start=t, open=103, high=104, low=98, close=102, closed=True)], db)
    # a late forming-candle write must not reopen a closed candle
    store.upsert_candles("NIFTY", [dict(start=t, open=103, high=104, low=98, close=102.5, closed=False)], db)
    (row,) = store.list_candles("NIFTY", db_path=db)
    assert (row["open"], row["high"], row["low"], row["closed"]) == (100, 105, 98, 1)
    assert store.list_candles("BANKNIFTY", db_path=db) == []


def _seed(db, underlying, n=60):
    t0 = datetime(2026, 11, 3, 9, 15)
    store.upsert_candles(underlying, [
        dict(start=t0 + timedelta(minutes=5 * i), open=100 + i, high=101 + i, low=99 + i, close=100.5 + i, closed=i < n - 1)
        for i in range(n)
    ], db)


def test_candles_payload_has_indicators_and_is_strict_json(tmp_path, monkeypatch):
    monkeypatch.setenv("UNDERLYINGS", "NIFTY")
    db = tmp_path / "s.db"
    _seed(db, "NIFTY")
    out = candles_payload("NIFTY", load_config(), db)
    json.dumps(out, allow_nan=False)  # NaN would break the browser's JSON.parse
    assert len(out) == 60
    assert out[0]["bb_mid"] is None and out[0]["rsi"] is None   # not enough bars yet
    assert out[-1]["bb_mid"] is not None and out[-1]["rsi"] is not None
    assert out[-1]["closed"] is False and out[-2]["closed"] is True


def test_web_endpoints_and_no_secret_leak(tmp_path, monkeypatch):
    monkeypatch.setenv("UNDERLYINGS", "NIFTY,SENSEX")
    monkeypatch.setenv("KITE_API_SECRET", "s3cr3t-do-not-serve")
    monkeypatch.setenv("KITE_API_KEY", "key-do-not-serve")
    db = tmp_path / "s.db"
    _seed(db, "SENSEX")

    class H(Handler):
        db_path = db

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    try:
        for page in ("/", "/chart", "/strategy"):
            assert b"never places or executes any trade" in urlopen(base + page).read()
        raw = urlopen(base + "/api/config").read().decode()
        assert "s3cr3t-do-not-serve" not in raw and "key-do-not-serve" not in raw
        assert [u["name"] for u in json.loads(raw)["underlyings"]] == ["NIFTY", "SENSEX"]
        assert len(json.loads(urlopen(base + "/api/candles?underlying=SENSEX").read())) == 60
        assert json.loads(urlopen(base + "/api/candles?underlying=NIFTY").read()) == []
        with pytest.raises(HTTPError) as e:
            urlopen(base + "/api/candles?underlying=BANKNIFTY")  # not configured
        assert e.value.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_desktop_notify_passes_text_as_argv_not_script(monkeypatch):
    calls = []
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    monkeypatch.setattr(notifier.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    evil = 'He said "hi" \\ end run\ndo shell script "echo pwned"'
    assert notifier.desktop_notify("NIFTY BUY CE", evil) is True
    cmd = calls[0]
    assert cmd[0] == "osascript" and cmd[-2:] == ["NIFTY BUY CE", evil]
    assert "pwned" not in cmd[2]  # the script itself never contains the alert text


def test_desktop_notify_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(notifier.sys, "platform", "darwin")
    def boom(cmd, **kw): raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(notifier.subprocess, "run", boom)
    assert notifier.desktop_notify("t", "b") is False
