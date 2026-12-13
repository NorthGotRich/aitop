"""Persisted user settings: ~/.config/agenttop/config.json (XDG_CONFIG_HOME honored)."""
from __future__ import annotations

import json
import os
from pathlib import Path

# State fields that survive restarts. Everything else (selection, filter, menus) is per session.
FIELDS = ("interval_ms", "theme", "theme_bg", "graph_symbol", "ascii", "auto_scale", "layout", "split",
          "height_delta", "hidden", "metered_first", "session_order", "sort")


def path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "agenttop" / "config.json"


def snapshot(state) -> dict:
    out = {}
    for name in FIELDS:
        value = getattr(state, name)
        out[name] = sorted(value) if isinstance(value, (set, frozenset)) else value
    return out


def load(state, file: Path | None = None) -> None:
    """Apply saved values whose type matches the default; unknown or malformed entries are ignored."""
    try:
        data = json.loads((file or path()).read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    for name in FIELDS:
        if name not in data:
            continue
        current, value = getattr(state, name), data[name]
        if isinstance(current, set):
            if isinstance(value, list) and all(isinstance(v, str) for v in value):
                setattr(state, name, set(value))
        elif isinstance(current, bool):
            if isinstance(value, bool):
                setattr(state, name, value)
        elif isinstance(current, int):
            if isinstance(value, int) and not isinstance(value, bool):
                setattr(state, name, value)
        elif isinstance(current, str) and isinstance(value, str):
            setattr(state, name, value)


def save(state, file: Path | None = None) -> None:
    target = file or path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(json.dumps(snapshot(state), indent=2) + "\n")
        os.replace(tmp, target)
    except OSError:
        pass  # settings are a convenience; never break the monitor over them
