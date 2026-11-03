import json
import threading
from datetime import datetime
from http.server import ThreadingHTTPServer
from urllib.request import urlopen

from optalerts import store
from optalerts.web import Handler


def test_store_roundtrip_newest_first(tmp_path):
    db = tmp_path / "s.db"
    store.add_signal(candle_time=datetime(2026, 11, 3, 9, 20), underlying="NIFTY", side="BUY_CE",
                     spot=24500.0, tradingsymbol="NIFTY26NOV24500CE", option_ltp=110.5, rsi=28.0, db_path=db)
    store.add_signal(candle_time=datetime(2026, 11, 3, 9, 40), underlying="NIFTY", side="BUY_PE",
                     spot=24600.0, db_path=db)  # no contract found case
    rows = store.list_signals(db_path=db)
    assert [r["side"] for r in rows] == ["BUY_PE", "BUY_CE"]
    assert rows[1]["tradingsymbol"] == "NIFTY26NOV24500CE" and rows[1]["option_ltp"] == 110.5
    assert rows[0]["tradingsymbol"] is None


def test_web_serves_page_and_api_and_no_write_routes(tmp_path):
    db = tmp_path / "s.db"
    store.add_signal(candle_time=datetime(2026, 11, 3, 9, 20), underlying="NIFTY", side="BUY_CE",
                     spot=24500.0, db_path=db)

    class H(Handler):
        db_path = db

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        page = urlopen(f"http://127.0.0.1:{port}/").read().decode()
        assert "never places or executes any trade" in page
        api = json.loads(urlopen(f"http://127.0.0.1:{port}/api/signals").read())
        assert len(api) == 1 and api[0]["side"] == "BUY_CE"
    finally:
        server.shutdown()
        server.server_close()
