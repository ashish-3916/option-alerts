"""Settings the dashboard can change while the engine runs, kept in data/settings.json (git-ignored).

Two settings: the `desktop_notify` switch, and `notify_lanes`, the strategies (per candle size) whose alerts are pushed at all. The file wins over the .env value once it exists; with no file the .env value
(DESKTOP_NOTIFY) applies. The engine reads it on every alert, so a change takes effect at once with no restart.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

from .config import LANES, ROOT

SETTINGS_FILE = ROOT / "data" / "settings.json"
BOOLEAN_KEYS = ("desktop_notify",)   # the only keys the dashboard may write


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def get(key: str, default: Any = None, path: Optional[Path] = None) -> Any:
    return _read(path or SETTINGS_FILE).get(key, default)


def notify_lanes(path: Optional[Path] = None) -> list:
    """The lanes (strategy + candle size) whose alerts are pushed to desktop / Telegram. Every lane until a filter is saved."""
    saved = get("notify_lanes", None, path)
    if not isinstance(saved, list):
        return list(LANES)
    return [k for k in saved if k in LANES]


def set_notify_lanes(lanes, path: Optional[Path] = None) -> None:
    unknown = [k for k in lanes if k not in LANES]
    if unknown:
        raise KeyError(unknown[0])
    data = _read(path or SETTINGS_FILE)
    data["notify_lanes"] = [k for k in LANES if k in set(lanes)]   # stored in the app's own order, no duplicates
    _write(path or SETTINGS_FILE, data)


def set_bool(key: str, value: bool, path: Optional[Path] = None) -> None:
    if key not in BOOLEAN_KEYS:
        raise KeyError(key)
    data = _read(path or SETTINGS_FILE)
    data[key] = bool(value)
    _write(path or SETTINGS_FILE, data)


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    os.replace(tmp, path)   # atomic: the engine never reads a half-written file
