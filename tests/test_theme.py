import re
import threading
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest

from optalerts.web import Handler

PAGES = ("/", "/chart", "/paper", "/backtest", "/strategy")


@pytest.fixture()
def base(tmp_path):
    class H(Handler):
        db_path = tmp_path / "s.db"

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_theme_assets_served_with_right_types(base):
    css = urlopen(base + "/static/theme.css")
    assert css.headers["Content-Type"].startswith("text/css")
    assert b'[data-theme="light"]' in css.read()
    js = urlopen(base + "/static/theme.js")
    assert "javascript" in js.headers["Content-Type"]
    assert b"optalerts-theme" in js.read()


def test_only_allow_listed_static_files_are_served(base):
    for bad in ("/static/web.py", "/static/index.html", "/static/../web.py", "/static/%2e%2e/config.py"):
        with pytest.raises(HTTPError) as e:
            urlopen(base + bad)
        assert e.value.code == 404, bad


@pytest.mark.parametrize("page", PAGES)
def test_every_page_loads_theme_and_defines_no_colors_of_its_own(base, page):
    html = urlopen(base + page).read().decode()
    assert '/static/theme.css' in html and '/static/theme.js' in html
    assert "--bg:" not in html  # colour variables live only in theme.css
    # the old fixed dark values must not survive in page CSS/JS
    for hard in ("#0f1419", "#141a22", "#3a2f0b", "#f2cc60", "#58a6ff", "#3a4452", "rgba(230,237,243"):
        assert hard not in html, f"{page} still hard-codes {hard}"


def test_light_theme_overrides_every_variable_the_dark_theme_defines():
    css = open("src/optalerts/static/theme.css").read()
    dark = css.split(":root[data-theme=\"light\"]")[0]
    light = css.split(":root[data-theme=\"light\"]")[1].split("}")[0]
    names = lambda block: set(re.findall(r"(--[a-z-]+):", block))
    assert names(dark) - names(light) == set()
