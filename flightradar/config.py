"""Loads config.toml into a simple dictionary with defaults filled in."""
from __future__ import annotations

import copy
import tomllib
from pathlib import Path

from .settings import load_settings

DEFAULTS = {
    "location": {"name": "Home", "latitude": 49.6116, "longitude": 6.1319},
    "filter": {
        "radius_km": 12,
        "min_altitude_ft": 0,
        "max_altitude_ft": 60000,
        "include_ground": False,
    },
    "data": {
        "sources": ["airplanes.live", "adsb.fi", "adsb.lol"],
        "lookup_routes": True,
        "route_fallback": True,      # try hexdb.io when adsbdb's route is missing or stale
        "fr24_token_file": "fr24_token",   # FlightRadar24 API token (not in git)
        "fr24_daily_limit": 400,          # max FR24 lookups a day (1 credit each)
        "timeout_seconds": 10,
    },
    "overhead": {
        "enabled": True,
        "radius_km": 1.5,
        "lead_seconds": 30,
        "poll_seconds": 10,
        "min_refresh_gap_seconds": 15,
        "display_delay_seconds": 4,
    },
    "map": {
        "runways": [
            {"name": "LUX", "ends": [[49.617669, 6.187456], [49.635528, 6.235556]],
             "labels": ["06", "24"], "width_m": 60},
        ],
        "trail": True,
        "auto_runways": True,
        "runway_numbers": False,
    },
    "display": {
        "driver": "preview",
        "mode": "list",
        "model": "epd7in5_V2",
        "width": 800,
        "height": 480,
        "preview_path": "preview.png",
        "refresh_seconds": 45,
        "max_list": 6,
        "nearest_max_altitude_ft": 5000,
        "nearest_hold_seconds": 120,
        "heard_within_km": 3.0,
        "auto_list_after_seconds": 60,
        "units": "aviation",
        "speed_units": "",
        "rotate": 0,
        "frame": "boxes",
    },
}


def load_config(path: str | Path) -> dict:
    """config.toml on top of the defaults, then settings.toml (from the
    settings page) on top of that."""
    cfg = copy.deepcopy(DEFAULTS)
    path = Path(path)
    layers = []
    if path.exists():
        with path.open("rb") as f:
            layers.append(tomllib.load(f))
    layers.append(load_settings(path))
    for user in layers:
        for section, values in user.items():
            if isinstance(values, dict):
                cfg.setdefault(section, {}).update(values)
    return cfg
