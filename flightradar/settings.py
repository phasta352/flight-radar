"""settings.toml: the settings changed from the web page.

It sits next to config.toml and is loaded on top of it, so anything in it
wins. It isn't in git, so `git pull` never conflicts with your own settings.
"""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

FILENAME = "settings.toml"


def settings_path(config_path: str | Path) -> Path:
    return Path(config_path).resolve().with_name(FILENAME)


def load_settings(config_path: str | Path) -> dict:
    p = settings_path(config_path)
    if not p.exists():
        return {}
    try:
        with p.open("rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    s = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
    return f'"{s}"'


def dumps(data: dict) -> str:
    """Writes a dict of {section: {key: simple value}} as TOML."""
    lines = ["# Saved by the Flight Radar settings page. Values here override config.toml.",
             "# Delete this file to go back to config.toml.", ""]
    for section, values in data.items():
        if not isinstance(values, dict) or not values:
            continue
        lines.append(f"[{section}]")
        for key, v in values.items():
            if isinstance(v, (str, int, float, bool)):
                lines.append(f"{key} = {_value(v)}")
        lines.append("")
    return "\n".join(lines)


def update_settings(config_path: str | Path, changes: dict, remove: dict | None = None) -> None:
    """Merges `changes` ({section: {key: value}}) into settings.toml.

    `remove` ({section: [keys]}) deletes keys. The file keeps the same owner
    as config.toml, because the settings page runs as root.
    """
    data = load_settings(config_path)
    for section, values in changes.items():
        data.setdefault(section, {}).update(values)
    for section, keys in (remove or {}).items():
        for k in keys:
            data.get(section, {}).pop(k, None)
    p = settings_path(config_path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(dumps(data), encoding="utf-8")
    try:
        st = Path(config_path).resolve().stat()
        os.chown(tmp, st.st_uid, st.st_gid)
    except (OSError, AttributeError):
        pass
    os.replace(tmp, p)
