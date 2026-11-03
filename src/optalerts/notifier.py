from __future__ import annotations

import shutil
import subprocess
import sys
from typing import Optional

import requests

from . import settings
from .config import Config

# Text goes in as argv, never spliced into the script, so quotes/backslashes in it are harmless.
_APPLESCRIPT = (
    "on run argv\n"
    "  display notification (item 2 of argv) with title (item 1 of argv) sound name \"Glass\"\n"
    "end run"
)


def desktop_notify(title: str, body: str) -> bool:
    """Show a native desktop notification. Returns False if the platform has no supported tool."""
    try:
        if sys.platform == "darwin":
            cmd = ["osascript", "-e", _APPLESCRIPT, title, body]
        elif shutil.which("notify-send"):
            cmd = ["notify-send", title, body]
        else:
            return False
        subprocess.run(cmd, check=True, timeout=5, capture_output=True)
        return True
    except (subprocess.SubprocessError, OSError) as e:
        print(f"[desktop] notification failed: {e}")
        return False


class Notifier:
    def __init__(self, cfg: Config):
        self.token = cfg.telegram_bot_token
        self.chat_id = cfg.telegram_chat_id
        self.desktop = cfg.desktop_notify

    def send(self, text: str, title: str = "OptionsRec", lane: Optional[str] = None) -> None:
        """Always printed to the engine log. Pushed to the desktop / Telegram only for the lanes (strategy + candle size) the dashboard's
        notification filter lets through; `lane` None (not tied to a strategy) is never filtered."""
        print(f"\n🔔 {text}\n", flush=True)
        if lane is not None and lane not in settings.notify_lanes():
            return
        if settings.get("desktop_notify", self.desktop):   # the dashboard's switch, else the .env value
            desktop_notify(title, text)
        if not (self.token and self.chat_id):
            return
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text},
                timeout=5,
            )
        except requests.RequestException as e:
            print(f"[telegram] send failed: {e}")
