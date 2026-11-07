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


def test_notification_switch_is_the_only_write_and_the_notifier_obeys_it(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from urllib.request import Request
    from optalerts import notifier, settings

    class H(Handler):
        db_path = tmp_path / "s.db"
        settings_path = tmp_path / "settings.json"

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}/api/settings"

    def post(body, ctype="application/json", path="/api/settings"):
        req = Request(f"http://127.0.0.1:{port}{path}", data=body, method="POST", headers={"Content-Type": ctype})
        return urlopen(req)
    try:
        assert json.loads(urlopen(base).read())["desktop_notify"] in (True, False)
        assert json.loads(post(b'{"desktop_notify": false}').read())["desktop_notify"] is False
        assert json.loads(urlopen(base).read())["desktop_notify"] is False
        for bad, ctype, path, code in [(b'{"desktop_notify": "yes"}', "application/json", "/api/settings", 400),
                                       (b'{"desktop_notify": true}', "text/plain", "/api/settings", 403),
                                       (b'{}', "application/json", "/api/settings", 400),
                                       (b'{"desktop_notify": true}', "application/json", "/api/signals", 404)]:
            try:
                post(bad, ctype, path)
                raise AssertionError("expected an error")
            except HTTPError as e:
                assert e.code == code
        assert json.loads(urlopen(base).read())["desktop_notify"] is False   # rejected writes changed nothing
    finally:
        server.shutdown()
        server.server_close()

    # the notifier reads the saved switch on every alert; with no file the .env value applies
    shown = []
    monkeypatch.setattr(notifier, "desktop_notify", lambda t, b: shown.append(t))
    path = tmp_path / "n.json"
    monkeypatch.setattr(settings, "SETTINGS_FILE", path)
    n = notifier.Notifier(type("C", (), {"telegram_bot_token": "", "telegram_chat_id": "", "desktop_notify": True})())
    n.send("a")
    settings.set_bool("desktop_notify", False, path)
    n.send("b")
    settings.set_bool("desktop_notify", True, path)
    n.send("c")
    assert shown == ["OptionsRec", "OptionsRec"]


def test_notification_filter_by_lane(tmp_path, monkeypatch):
    from urllib.error import HTTPError
    from urllib.request import Request
    from optalerts import notifier, settings
    from optalerts.config import LANES

    path = tmp_path / "f.json"
    monkeypatch.setattr(settings, "SETTINGS_FILE", path)
    assert settings.notify_lanes() == list(LANES)                      # no filter saved: every lane notifies
    settings.set_notify_lanes(["st3", "bbrsi", "bbrsi"])
    assert settings.notify_lanes() == ["bbrsi", "st3"]               # app order, no duplicates
    try:
        settings.set_notify_lanes(["nonsense"])
        raise AssertionError("expected KeyError")
    except KeyError:
        pass
    settings.set_notify_lanes([])
    assert settings.notify_lanes() == []                               # an empty list means none, not "all"

    shown = []
    monkeypatch.setattr(notifier, "desktop_notify", lambda t, b: shown.append(t))
    n = notifier.Notifier(type("C", (), {"telegram_bot_token": "", "telegram_chat_id": "", "desktop_notify": True})())
    n.send("x", title="none", lane="st2")
    settings.set_notify_lanes(["st2"])
    n.send("x", title="st2 yes", lane="st2")
    n.send("x", title="st3 no", lane="st3")
    n.send("x", title="old 1-min lane no", lane="st2@1")   # a lane that no longer exists is never pushed
    n.send("x", title="no lane", lane=None)                            # not tied to a strategy: never filtered
    assert shown == ["st2 yes", "no lane"]

    class H(Handler):
        db_path = tmp_path / "s.db"
        settings_path = path

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(body):
        return json.loads(urlopen(Request(f"http://127.0.0.1:{port}/api/settings", data=json.dumps(body).encode(), method="POST",
                                          headers={"Content-Type": "application/json"})).read())
    try:
        d = post({"notify_lanes": ["st3", "bbrsi"]})
        assert d["notify_lanes"] == ["bbrsi", "st3"] and len(d["lanes"]) == 3
        assert json.loads(urlopen(f"http://127.0.0.1:{port}/api/settings").read())["notify_lanes"] == ["bbrsi", "st3"]
        try:
            post({"notify_lanes": ["nope"]})
            raise AssertionError("expected 400")
        except HTTPError as e:
            assert e.code == 400
        assert settings.notify_lanes() == ["bbrsi", "st3"]
    finally:
        server.shutdown()
        server.server_close()


def test_entries_can_be_switched_off_from_a_time_and_exits_are_not_affected(tmp_path):
    from optalerts import settings
    path = tmp_path / "e.json"
    at = lambda h, m=0: datetime(2026, 11, 3, h, m)
    assert settings.entries_blocked(at(23), path) is False                      # nothing saved: no block
    settings.set_entries_blocked_from(at(22), path)
    assert settings.entries_blocked(at(21, 59), path) is False
    assert settings.entries_blocked(at(22), path) is True and settings.entries_blocked(at(23, 10), path) is True
    settings.set_entries_blocked_from(None, path)
    assert settings.entries_blocked(at(23), path) is False                      # lifted
