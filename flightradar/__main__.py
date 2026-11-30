"""Entry point:  python -m flightradar [--config config.toml] [--once] [--demo]"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import time
from pathlib import Path

from .config import load_config
from .settings import settings_path
from .data import DemoFetcher, FlightFetcher
from .display import make_display
from .render import Renderer
from .runways import RunwayFinder
from .setupscreen import SETUP_MODES, read_state, render_setup

log = logging.getLogger("flightradar")


def main() -> int:
    ap = argparse.ArgumentParser(description="E-ink flight radar")
    ap.add_argument("--config", default="config.toml", help="path to config file")
    ap.add_argument("--once", action="store_true", help="draw one frame and exit")
    ap.add_argument("--demo", action="store_true", help="use built-in fake aircraft (no internet)")
    ap.add_argument("--driver", choices=["preview", "waveshare"], help="override display driver")
    ap.add_argument("--mode", choices=["list", "nearest", "auto"], help="override display mode")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    def overrides(c: dict) -> dict:
        if args.driver:
            c["display"]["driver"] = args.driver
        if args.mode:
            c["display"]["mode"] = args.mode
        return c

    cfg = overrides(load_config(args.config))
    fetcher = DemoFetcher(cfg) if args.demo else FlightFetcher(cfg)
    display = make_display(cfg)
    renderer = Renderer(cfg)
    runways = RunwayFinder(args.config)   # finds the airports around you by itself
    runways.update(cfg)
    if args.once:                         # one frame: wait for the runways first
        for _ in range(90):
            if runways.result is not None or not cfg["map"].get("auto_runways", True):
                break
            time.sleep(1)
    runways_applied = -1

    # Shut down cleanly when systemd stops us (SIGTERM) or on Ctrl+C.
    def stop(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)

    # Overhead alerts: check the data often, but only redraw the (slow, flashy)
    # e-ink screen on the regular interval or just before a plane arrives.
    def timing(c: dict):
        interval = max(30, int(c["display"]["refresh_seconds"]))
        ov = c["overhead"]
        poll = max(5, int(ov["poll_seconds"])) if ov["enabled"] else interval
        return interval, poll, ov["lead_seconds"] + ov["display_delay_seconds"], \
            ov["min_refresh_gap_seconds"]

    interval, poll, lead, min_gap = timing(cfg)

    # Settings changes (from the settings page, or editing config.toml) are
    # picked up while running: no restart needed.
    watched = [Path(args.config), settings_path(args.config)]

    def stamps():
        return [p.stat().st_mtime if p.exists() else None for p in watched]

    seen = stamps()

    def nap(seconds: float) -> None:
        """Sleep, but wake up early if a settings file changes."""
        end = time.monotonic() + max(1, seconds)
        while time.monotonic() < end and stamps() == seen:
            time.sleep(min(1, end - time.monotonic()))

    def reload() -> bool:
        nonlocal seen, interval, poll, lead, min_gap
        seen = stamps()
        try:
            new = overrides(load_config(args.config))
        except Exception as exc:  # noqa: BLE001 - e.g. a typo while editing config.toml
            log.error("Settings not applied, the file has an error: %s", exc)
            return False
        old_loc = (cfg["location"]["latitude"], cfg["location"]["longitude"])
        old_disp = {k: cfg["display"].get(k) for k in ("driver", "model", "width", "height")}
        cfg.clear()
        cfg.update(new)          # fetcher and renderer read this same dict
        renderer.set_mode(cfg["display"]["mode"])
        if (cfg["location"]["latitude"], cfg["location"]["longitude"]) != old_loc:
            renderer.held = None   # a plane from the old location isn't "overhead" any more
        display.rotate = cfg["display"].get("rotate", 0)
        if any(cfg["display"].get(k) != v for k, v in old_disp.items()):
            log.warning("Display driver/model/size changed: restart the app to apply")
        interval, poll, lead, min_gap = timing(cfg)
        runways.update(cfg)
        log.info("Settings reloaded")
        return True

    announced: dict[str, float] = {}   # aircraft already shown as "overhead soon"
    last_refresh = None
    last_was_empty = False
    shown_setup = None                 # setup screen currently on the display
    try:
        while True:
            if stamps() != seen and reload():
                last_refresh, last_was_empty = None, False   # redraw with the new settings now
                runways_applied = -1                          # (the reload replaced cfg["map"])
            if runways.version != runways_applied:
                if runways.result is not None:
                    cfg["map"]["runways"] = runways.result
                    if runways_applied != -1:
                        last_refresh = None                  # new runways: redraw now
                runways_applied = runways.version
            # While the setup hotspot is on (see portal.py), show how to join it.
            state = read_state()
            if state.get("mode") in SETUP_MODES and not args.once:
                key = tuple(state.get(k) for k in ("mode", "ssid", "password", "target", "error"))
                if key != shown_setup:
                    log.info("Showing the setup screen (%s)", state["mode"])
                    display.show(render_setup(state, display.width, display.height))
                    shown_setup = key
                nap(3)
                continue
            if shown_setup is not None:
                shown_setup, last_refresh, last_was_empty = None, None, False   # redraw the radar now
            started = time.monotonic()
            snap = fetcher.fetch()
            renderer.observe(snap)
            now = time.monotonic()
            announced = {h: t for h, t in announced.items() if t > now}
            due = [a for a in snap.aircraft
                   if a.overhead_in is not None and a.overhead_in <= lead
                   and a.hex not in announced]
            since = None if last_refresh is None else now - last_refresh
            regular = since is None or since >= interval
            early = bool(due) and (since is None or since >= min_gap)
            # If a plane will need an early refresh in the next few seconds,
            # hold the regular one and do a single refresh at the right moment.
            upcoming = [a.overhead_in - lead for a in snap.aircraft
                        if a.overhead_in is not None and a.hex not in announced
                        and a.overhead_in > lead]
            if regular and not early and since is not None and upcoming \
                    and min(upcoming) <= min_gap:
                regular = False
            # (in nearest mode the screen still has to change from "last heard" to "Scanning")
            # (in auto mode, a radar with no aircraft stays on "Scanning" rather than an empty list)
            empty = not snap.aircraft and not renderer.holding()

            if args.once or regular or early:
                # Skip redundant refreshes of an empty sky: saves flashing at night.
                if args.once or not (empty and last_was_empty):
                    if early and not regular:
                        log.info("Early refresh: %s overhead in ~%.0f s",
                                 due[0].label, due[0].overhead_in)
                    img = renderer.render(snap, display.width, display.height)
                    display.show(img)
                    last_refresh = now
                    # planes already shown as arriving don't trigger another redraw
                    for a in snap.aircraft:
                        if a.overhead_in is not None and a.overhead_in <= lead + poll:
                            announced[a.hex] = now + a.overhead_in + 60
                last_was_empty = empty
            if args.once:
                break
            # Sleep until the next poll, or wake up exactly when a plane will be
            # `lead` seconds away, whichever comes first.
            wait = poll - (time.monotonic() - started)
            if last_refresh is not None:   # don't overshoot the regular refresh
                wait = min(wait, interval - (time.monotonic() - last_refresh))
            for a in snap.aircraft:
                if a.overhead_in is not None and a.hex not in announced:
                    until = a.overhead_in - lead - (time.monotonic() - now)
                    if 0 < until < wait:
                        wait = until
            nap(wait)
    except KeyboardInterrupt:
        log.info("Stopping")
        if not args.once:
            display.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
