"""Finds the airport runways around your location, so any address gets its
airports drawn on the radar without setting them up by hand.

Runway data comes from OurAirports (https://ourairports.com, public domain).
The first time, the app downloads it (~16 MB) and keeps a compact copy in
runways_db.json next to config.toml (~1-2 MB); it's refreshed twice a year.
"""
from __future__ import annotations

import csv
import json
import logging
import tempfile
import threading
import time
from pathlib import Path

import requests

from .data import distance_km

log = logging.getLogger(__name__)

BASE = "https://raw.githubusercontent.com/davidmegginson/ourairports-data/main/"
DB_NAME = "runways_db.json"
MAX_AGE_DAYS = 180
SMALL_MIN_FT = 3000          # small airfields: only runways at least this long
USER_AGENT = "flightradar-pi/1.0 (+https://github.com/phasta352/flight-radar)"


def _download(name: str, folder: Path) -> Path:
    path = folder / name
    with requests.get(BASE + name, stream=True, timeout=60,
                      headers={"User-Agent": USER_AGENT}) as r:
        r.raise_for_status()
        with path.open("wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
    return path


def _float(s: str) -> float | None:
    try:
        return float(s)
    except ValueError:
        return None


def build_db(db_path: Path) -> None:
    """Downloads OurAirports and writes the compact runway list."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        airports: dict[str, tuple[str, str]] = {}   # id -> (label, type)
        with _download("airports.csv", tmp).open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                kind = row["type"]
                if kind in ("large_airport", "medium_airport", "small_airport"):
                    label = row["iata_code"] or row["icao_code"] or row["ident"]
                    airports[row["id"]] = (label, kind)
        runways = []
        with _download("runways.csv", tmp).open(encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                ap = airports.get(row["airport_ref"])
                if ap is None or row["closed"] == "1":
                    continue
                coords = [_float(row[k]) for k in ("le_latitude_deg", "le_longitude_deg",
                                                  "he_latitude_deg", "he_longitude_deg")]
                if None in coords:
                    continue
                length = _float(row["length_ft"]) or 0
                if ap[1] == "small_airport" and length < SMALL_MIN_FT:
                    continue
                width_m = round((_float(row["width_ft"]) or 150) * 0.3048)
                runways.append([ap[0], int(length), width_m, *[round(c, 6) for c in coords],
                                row["le_ident"], row["he_ident"]])
    tmp_db = db_path.with_suffix(".tmp")
    tmp_db.write_text(json.dumps({"built": time.time(), "runways": runways}, separators=(",", ":")))
    tmp_db.replace(db_path)
    log.info("Runway database ready: %d runways", len(runways))


def nearby(db: dict, lat: float, lon: float, radius_km: float) -> list[dict]:
    """Runways with at least one end inside the radar circle, in the format
    of [[map.runways]]. Each airport's longest runway carries its name."""
    found = []
    for label, length, width_m, la1, lo1, la2, lo2, id1, id2 in db["runways"]:
        if abs(la1 - lat) > 2 or abs(lo1 - lon) > 3:     # quick reject before the maths
            continue
        if min(distance_km(lat, lon, la1, lo1), distance_km(lat, lon, la2, lo2)) <= radius_km + 1:
            found.append((label, length, {"name": "", "ends": [[la1, lo1], [la2, lo2]],
                                          "labels": [id1, id2], "width_m": width_m}))
    longest: dict[str, tuple[int, dict]] = {}
    for label, length, rw in found:
        if label not in longest or length > longest[label][0]:
            longest[label] = (length, rw)
    for label, (_, rw) in longest.items():
        rw["name"] = label
    return [rw for _, _, rw in found]


class RunwayFinder:
    """Looks up nearby runways in the background (the first download takes a
    little while). `result` changes when a new list is ready."""

    def __init__(self, config_path: str | Path):
        self.db_path = Path(config_path).resolve().with_name(DB_NAME)
        self.result: list[dict] | None = None
        self.version = 0
        self._wanted = None
        self._lock = threading.Lock()
        self._busy = False

    def update(self, cfg: dict) -> None:
        """Call at start-up and whenever settings change."""
        if not cfg.get("map", {}).get("auto_runways", True):
            with self._lock:
                self._wanted, self.result = None, None
                self.version += 1
            return
        loc = cfg["location"]
        key = (loc["latitude"], loc["longitude"], cfg["filter"]["radius_km"])
        with self._lock:
            if key == self._wanted and self.result is not None:
                return
            self._wanted = key
            if self._busy:
                return          # the running job picks up the new location when it's done
            self._busy = True
        threading.Thread(target=self._work, daemon=True, name="runways").start()

    def _work(self) -> None:
        delay = 60
        while True:
            try:
                db = self._load_db()
                with self._lock:
                    key = self._wanted
                if key is None:
                    break
                result = nearby(db, *key)
                with self._lock:
                    if key == self._wanted:
                        self.result = result
                        self.version += 1
                        log.info("Found %d runway(s) within %s km", len(result), key[2])
                        break
            except Exception as exc:  # noqa: BLE001 - no internet yet: try again later
                log.warning("Couldn't get runway data (retrying in %d s): %s", delay, exc)
                time.sleep(delay)
                delay = min(delay * 2, 3600)
        with self._lock:
            self._busy = False

    def _load_db(self) -> dict:
        p = self.db_path
        fresh = p.exists() and time.time() - p.stat().st_mtime < MAX_AGE_DAYS * 86400
        if not fresh:
            try:
                log.info("Downloading runway data from OurAirports")
                build_db(p)
            except Exception:
                if not p.exists():
                    raise
                log.warning("Couldn't refresh runway data; using the old copy")
        return json.loads(p.read_text())
