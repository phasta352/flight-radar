"""Setup hotspot + settings web page.

Runs as its own service (flightradar-setup, as root) next to the radar:

* When the Pi is on Wi-Fi, http://flightradar.local shows a settings page
  (location, display mode, Wi-Fi networks...).
* When it can't join any saved Wi-Fi for a couple of minutes (first boot at a
  friend's house, new router...), it starts its own Wi-Fi network,
  "FlightRadar-XXXX". The e-ink screen shows its name, password and a QR
  code. Joining it from a phone opens a setup page (like hotel Wi-Fi) where
  you pick your home Wi-Fi and type your address.
* While the hotspot is on and nobody is using it, it checks every few minutes
  whether a saved network is back (e.g. after a router restart).

Try it on a computer without touching any Wi-Fi:
    python -m flightradar.portal --fake-wifi --port 8080
"""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import logging
import os
import secrets
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from .config import load_config
from .settings import load_settings, update_settings
from .setupscreen import STATE_FILE
from .wifi import HOTSPOT_IP, FakeWifi, NmcliWifi

log = logging.getLogger("flightradar.portal")

BOOT_GRACE = 90       # s after start-up before giving up on saved Wi-Fi
LOST_GRACE = 120      # s without Wi-Fi (e.g. router restarting) before the hotspot starts
RETRY_IDLE = 180      # hotspot on with no phone connected this long: look for saved Wi-Fi
RETRY_MAX = 900       # ...and at the latest after this long, even with a phone connected
PW_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i look-alikes
USER_AGENT = "flightradar-pi/1.0 (+https://github.com/phasta352/flight-radar)"


def e(s) -> str:
    return html.escape(str(s), quote=True)


def geocode(address: str, timeout: int = 10) -> dict | None:
    """Address -> {latitude, longitude, name} with OpenStreetMap's Nominatim."""
    import requests
    r = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": address, "format": "jsonv2", "limit": 1, "addressdetails": 1},
        headers={"User-Agent": USER_AGENT}, timeout=timeout,
    )
    r.raise_for_status()
    hits = r.json()
    if not hits:
        return None
    hit = hits[0]
    a = hit.get("address", {})
    name = (a.get("suburb") or a.get("village") or a.get("town") or a.get("city")
            or hit.get("display_name", "Home").split(",")[0])
    return {"latitude": round(float(hit["lat"]), 5),
            "longitude": round(float(hit["lon"]), 5), "name": name}


# ---------------------------------------------------------------- manager
class Manager:
    """Decides when to run the hotspot. One background thread; the web page
    asks it to do things through request_* methods."""

    def __init__(self, wifi, config_path: Path, state_file: Path):
        self.wifi = wifi
        self.config_path = config_path
        self.state_file = state_file
        self.lock = threading.Lock()
        self.ssid = f"FlightRadar-{wifi.mac_suffix()}"
        self.password = self._load_password()
        self.networks = []              # last Wi-Fi scan, shown on the setup page
        self.error: str | None = None   # shown on the setup page and the screen
        self.notice: str | None = None  # shown on the settings page
        self.pending_join = None        # (ssid, password, hidden) from the setup page
        self.force_hotspot = False
        self.target = None
        self.next_geocode = 0.0
        self.offline_since = time.monotonic()
        self.grace = BOOT_GRACE
        if wifi.hotspot_active():       # service restarted while the hotspot was on
            self.mode = "hotspot"
            self.hotspot_since = self.last_client = time.monotonic()
        else:
            self.mode = "waiting"
        self.publish()

    def _load_password(self) -> str:
        p = self.config_path.resolve().with_name("hotspot_password")
        try:
            pw = p.read_text().strip()
            if len(pw) >= 8:
                return pw
        except OSError:
            pass
        pw = "".join(secrets.choice(PW_ALPHABET) for _ in range(8))
        try:
            p.write_text(pw + "\n")
            os.chmod(p, 0o600)
        except OSError as exc:
            log.warning("Couldn't save the hotspot password: %s", exc)
        return pw

    # ------------------------------------------------------------ state
    def publish(self, mode: str | None = None) -> None:
        """Writes the state the radar app reads to decide what to draw."""
        state = {"mode": mode or self.mode, "ssid": self.ssid, "password": self.password,
                 "ip": HOTSPOT_IP, "target": self.target, "error": self.error,
                 "updated": time.time()}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.state_file)
        except OSError as exc:
            log.warning("Couldn't write %s: %s", self.state_file, exc)

    # ------------------------------------------------------ web requests
    def request_join(self, ssid: str, password: str, hidden: bool) -> None:
        with self.lock:
            self.pending_join = (ssid, password, hidden)

    def request_hotspot(self) -> None:
        with self.lock:
            self.force_hotspot = True

    # -------------------------------------------------------------- loop
    def run(self) -> None:
        while True:
            try:
                self.step()
            except Exception:  # noqa: BLE001 - keep the service alive whatever happens
                log.exception("Setup manager error")
                time.sleep(10)
            time.sleep(3)

    def step(self) -> None:
        now = time.monotonic()
        with self.lock:
            join, self.pending_join = self.pending_join, None
            force, self.force_hotspot = self.force_hotspot, False

        if self.mode == "hotspot":
            if join:
                self._join(*join)
                return
            clients = self.wifi.hotspot_clients()
            if clients:
                self.last_client = now
            idle = clients == 0 and now - self.last_client >= RETRY_IDLE
            if (idle or now - self.hotspot_since >= RETRY_MAX) and self.wifi.saved():
                self._try_saved()
            return

        if force:
            log.info("Setup mode requested from the settings page")
            self._start_hotspot()
            return
        if self.wifi.online():
            if self.mode != "online":
                log.info("Online (%s)", self.wifi.current_ssid() or "cable")
                self.mode, self.error, self.offline_since = "online", None, None
                self.publish()
            self._geocode_pending()
            return
        if self.offline_since is None:
            log.info("Lost the Wi-Fi connection; waiting %d s before starting the hotspot", LOST_GRACE)
            self.offline_since, self.grace, self.mode = now, LOST_GRACE, "waiting"
            self.publish()
        if now - self.offline_since >= self.grace:
            self._start_hotspot()

    # ----------------------------------------------------------- actions
    def _start_hotspot(self, scan: bool = True) -> None:
        if scan:
            try:
                self.networks = self.wifi.scan()
            except Exception as exc:  # noqa: BLE001
                log.warning("Wi-Fi scan failed: %s", exc)
        self.mode, self.target = "hotspot", None
        try:
            ok = self.wifi.start_hotspot(self.ssid, self.password)
        except Exception as exc:  # noqa: BLE001
            log.error("Couldn't start the hotspot: %s", exc)
            ok = False
        if not ok:
            self.mode, self.offline_since, self.grace = "waiting", time.monotonic(), LOST_GRACE
            self.publish()
            return
        self.hotspot_since = self.last_client = time.monotonic()
        self.publish()

    def _try_saved(self) -> None:
        """Hotspot off for a moment: is one of the saved networks back?
        The screen keeps showing the setup page unless one works."""
        log.info("Looking for saved Wi-Fi networks")
        self.wifi.stop_hotspot()
        time.sleep(3)
        try:
            self.networks = self.wifi.scan()
        except Exception:  # noqa: BLE001
            pass
        visible = {n.ssid for n in self.networks}
        for ssid, name in self.wifi.saved_ssids().items():
            if ssid in visible and self.wifi.connect(name, wait=30):
                log.info("Reconnected to %s", ssid)
                self.mode, self.error, self.offline_since = "online", None, None
                self.publish()
                return
        self._start_hotspot(scan=False)

    def _join(self, ssid: str, password: str, hidden: bool) -> None:
        log.info("Joining %s", ssid)
        self.target, self.mode = ssid, "connecting"
        self.publish()
        time.sleep(4)      # let the phone receive the "Connecting..." page first
        self.wifi.stop_hotspot()
        was_saved = ssid in self.wifi.saved_ssids()
        try:
            name = self.wifi.add(ssid, password, hidden)
            ok = self.wifi.connect(name, wait=45)
        except Exception as exc:  # noqa: BLE001
            log.warning("Adding %s failed: %s", ssid, exc)
            name, ok = None, False
        if ok:
            log.info("Connected to %s", ssid)
            self.mode, self.error, self.offline_since = "online", None, None
            self.publish()
            return
        if name and not was_saved:
            self.wifi.forget(name)  # don't keep retrying a wrong password
        self.error = f"Couldn't join “{ssid}”. Check the password and try again."
        log.warning("Couldn't join %s", ssid)
        self._start_hotspot()

    def _geocode_pending(self) -> None:
        s = load_settings(self.config_path)
        if not s.get("setup", {}).get("geocode_pending") or time.monotonic() < self.next_geocode:
            return
        address = s.get("location", {}).get("address", "")
        try:
            hit = geocode(address) if address else None
        except Exception as exc:  # noqa: BLE001 - network hiccup: try again next loop
            log.warning("Address lookup failed (will retry in 5 min): %s", exc)
            self.next_geocode = time.monotonic() + 300
            return
        if hit:
            log.info("Found %s at %.5f, %.5f", address, hit["latitude"], hit["longitude"])
            update_settings(self.config_path, {"location": hit}, {"setup": ["geocode_pending"]})
        else:
            self.notice = f"Couldn't find the address “{address}”. Try adding the town, or set the coordinates by hand."
            update_settings(self.config_path, {}, {"setup": ["geocode_pending"]})


# --------------------------------------------------------------- web page
CSS = """
*{box-sizing:border-box}body{font:16px/1.45 -apple-system,system-ui,sans-serif;margin:0;
background:#f4f4f2;color:#111}main{max-width:560px;margin:0 auto;padding:16px}
h1{font-size:24px;margin:8px 0 4px}h2{font-size:18px;margin:0 0 10px}
.card{background:#fff;border-radius:12px;padding:16px;margin:14px 0;box-shadow:0 1px 3px #0001}
label{display:block;font-weight:600;margin:12px 0 4px}small,.hint{color:#666;font-weight:400}
input[type=text],input[type=password],input[type=number],select{width:100%;padding:11px;
font-size:16px;border:1px solid #ccc;border-radius:8px;background:#fff}
button{width:100%;padding:13px;font-size:17px;font-weight:600;border:0;border-radius:10px;
background:#111;color:#fff;margin-top:16px}button.light{background:#e9e9e6;color:#111}
button.small{width:auto;padding:7px 12px;font-size:14px;margin:0}
.net{display:flex;align-items:center;gap:10px;padding:10px 4px;border-bottom:1px solid #eee}
.net:last-child{border:0}.net input{width:20px;height:20px}.net span{flex:1}
.row{display:flex;justify-content:space-between;align-items:center;padding:8px 0;border-bottom:1px solid #eee}
.row:last-child{border:0}.ok{background:#e6f4ea;color:#14532d}.err{background:#fde8e8;color:#7f1d1d}
.msg{padding:12px 14px;border-radius:10px;margin:12px 0}.grid{display:grid;grid-template-columns:1fr 1fr;gap:0 12px}
details summary{cursor:pointer;color:#444;margin-top:12px}a{color:#0b57d0}
"""

SHOW_PW_JS = """<script>function pw(c){document.querySelectorAll('input[name=password]')
.forEach(i=>i.type=c.checked?'text':'password')}</script>"""


def page(title: str, body: str) -> bytes:
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)}</title><style>{CSS}</style></head>"
            f"<body><main>{body}</main>{SHOW_PW_JS}</body></html>").encode()


def bars(signal: int) -> str:
    return "▂▄▆█"[: max(1, min(4, signal // 25 + 1))]


# (section, key, label, kind, options/limits, hint)
FIELDS = [
    ("display", "mode", "What to show", "select",
     [("nearest", "Nearest plane (big card)"),
      ("list", "List of nearest flights"),
      ("auto", "Auto (card when a low plane is near)")], ""),
    ("display", "max_list", "Flights in the list", "int", (1, 8), "5 or 6 fits best"),
    ("filter", "radius_km", "Radar radius (km)", "float", (2, 100), "10–15 km near an airport"),
    ("display", "nearest_max_altitude_ft", "Big card: highest plane (ft)", "int", (500, 60000),
     "Planes higher than this stay on the radar but don't get the card"),
    ("display", "nearest_hold_seconds", "Keep the last plane on screen (s)", "int", (0, 1800), ""),
    ("display", "heard_within_km", "\u201cLast heard\u201d only within (km)", "float", (0.5, 20),
     "Planes that stay further away say \u201clast seen\u201d"),
    ("display", "auto_list_after_seconds", "Auto: switch to the list after (s)", "int", (10, 3600), ""),
    ("display", "refresh_seconds", "Screen refresh (s)", "int", (30, 600), "Minimum 30"),
    ("display", "units", "Units", "select",
     [("aviation", "Feet and knots"), ("metric", "Metres and km/h")], ""),
    ("display", "speed_units", "Speed", "select",
     [("km/h", "km/h"), ("kt", "knots"), ("", "Same as units")], ""),
    ("display", "frame", "Screen style", "select",
     [("boxes", "Rounded boxes"), ("none", "No border"), ("thin", "Thin border"),
      ("bold", "Black frame")], ""),
    ("map", "runway_numbers", "Runway numbers (e.g. 06 / 24)", "bool",
     [("false", "Hidden"), ("true", "Shown")], ""),
    ("display", "rotate", "Screen orientation", "select",
     [("0", "Normal"), ("180", "Upside down")], ""),
]


class Handler(BaseHTTPRequestHandler):
    manager: Manager = None
    server_version = "FlightRadar"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    # ------------------------------------------------------------ utils
    def _send(self, body: bytes, status: int = 200, ctype: str = "text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _form(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(min(n, 20000)).decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def _is_own_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].lower().rstrip(".")
        name = socket.gethostname().lower()
        if host in ("", "localhost", name, f"{name}.local"):
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    @property
    def m(self) -> Manager:
        return self.manager

    @property
    def setup_mode(self) -> bool:
        return self.m.mode in ("hotspot", "connecting")

    # ----------------------------------------------------------- routes
    def do_GET(self):
        if self.setup_mode and not self._is_own_host():
            # Phones check a known web address when joining Wi-Fi; sending them
            # here makes the setup page pop up by itself.
            return self._redirect(f"http://{HOTSPOT_IP}/")
        path = urlparse(self.path)
        if path.path in ("/", "/index.html"):
            msg = parse_qs(path.query).get("msg", [""])[0]
            body = self._setup_page() if self.setup_mode else self._settings_page(msg)
            return self._send(body)
        if path.path == "/status.json":
            return self._send(json.dumps({"mode": self.m.mode}).encode(), ctype="application/json")
        if self.setup_mode:
            return self._redirect("/")
        self._send(page("Not found", "<h1>Not found</h1><p><a href='/'>Settings</a></p>"), 404)

    def do_POST(self):
        path = urlparse(self.path).path
        f = self._form()
        routes = {"/setup": self._post_setup, "/settings": self._post_settings,
                  "/wifi/add": self._post_wifi_add, "/wifi/forget": self._post_wifi_forget,
                  "/setup-mode": self._post_setup_mode}
        handler = routes.get(path)
        if handler is None:
            return self._redirect("/")
        handler(f)

    # ------------------------------------------------------- setup page
    def _setup_page(self) -> bytes:
        m = self.m
        if m.mode == "connecting":
            return self._connecting_page(m.target or "")
        settings = load_settings(m.config_path)
        address = settings.get("location", {}).get("address", "")
        nets = "".join(
            f"<label class=net><input type=radio name=ssid value='{e(n.ssid)}'"
            f"{' checked' if i == 0 else ''}><span>{e(n.ssid)}</span>"
            f"<small>{'🔒 ' if n.secure else ''}{bars(n.signal)}</small></label>"
            for i, n in enumerate(m.networks))
        nets += ("<label class=net><input type=radio name=ssid value=''"
                 f"{'' if m.networks else ' checked'}><span>Other network…</span></label>"
                 "<input type=text name=other placeholder='Network name' autocapitalize=off>")
        err = f"<div class='msg err'>{e(m.error)}</div>" if m.error else ""
        body = f"""
<h1>Set up your Flight Radar</h1>
<p class=hint>Two quick steps, then the radar starts by itself.</p>{err}
<form method=post action=/setup>
<div class=card><h2>1. Your home Wi-Fi</h2>{nets}
<label>Password</label><input type=password name=password autocomplete=off>
<label class=hint style="font-weight:400"><input type=checkbox onclick=pw(this)> Show password</label>
</div>
<div class=card><h2>2. Where you live</h2>
<label>Address <small>street and town</small></label>
<input type=text name=address value="{e(address)}" placeholder="12 Rue de la Gare, Luxembourg">
<p class=hint>Only used to centre the radar on your home. It's looked up once the radar is online.</p>
</div>
<button>Connect</button>
</form>"""
        return page("Flight Radar setup", body)

    def _connecting_page(self, ssid: str) -> bytes:
        return page("Connecting…", f"""
<h1>Connecting to {e(ssid)}…</h1>
<div class=card><p>Your phone will now drop off the <b>{e(self.m.ssid)}</b> network.
That's normal.</p>
<p>In about a minute, the radar appears on the screen. You can then change settings any
time at <b>http://{e(socket.gethostname())}.local</b> from a phone or computer on your home Wi-Fi.</p>
<p>If the setup screen comes back instead, the password was probably wrong: join
<b>{e(self.m.ssid)}</b> again and retry.</p></div>""")

    def _post_setup(self, f: dict):
        if not self.setup_mode:
            return self._redirect("/")
        ssid = (f.get("ssid") or f.get("other") or "").strip()
        password = f.get("password", "")
        if not ssid or len(ssid.encode()) > 32:
            self.m.error = "Choose a Wi-Fi network (or type its name under “Other network”)."
            return self._redirect("/")
        if password and not 8 <= len(password) <= 63:
            self.m.error = "Wi-Fi passwords are 8 to 63 characters long. Please check it."
            return self._redirect("/")
        address = " ".join(f.get("address", "").split())[:200]
        old = load_settings(self.m.config_path).get("location", {}).get("address", "")
        if address and address != old:
            update_settings(self.m.config_path, {"location": {"address": address},
                                                 "setup": {"geocode_pending": True}})
        hidden = ssid not in {n.ssid for n in self.m.networks}
        self.m.error = None
        self.m.request_join(ssid, password, hidden)
        self._send(self._connecting_page(ssid))

    # ---------------------------------------------------- settings page
    def _settings_page(self, msg: str) -> bytes:
        m = self.m
        cfg = load_config(m.config_path)
        settings = load_settings(m.config_path)
        loc = cfg["location"]
        address = settings.get("location", {}).get("address", "")
        notes = ""
        if m.notice:
            notes += f"<div class='msg err'>{e(m.notice)}</div>"
            m.notice = None
        if msg:
            cls = "err" if msg.startswith("!") else "ok"
            notes += f"<div class='msg {cls}'>{e(msg.lstrip('!'))}</div>"
        if settings.get("setup", {}).get("geocode_pending"):
            notes += "<div class='msg ok'>Looking up your address…</div>"

        fields = ""
        for section, key, label, kind, opts, hint in FIELDS:
            val = cfg.get(section, {}).get(key, "")
            if isinstance(val, bool):
                val = "true" if val else "false"
            name = f"{section}.{key}"
            if kind in ("select", "bool"):
                options = "".join(
                    f"<option value='{e(v)}'{' selected' if str(val) == v else ''}>{e(t)}</option>"
                    for v, t in opts)
                field = f"<select name='{name}'>{options}</select>"
            else:
                lo, hi = opts
                step = "any" if kind == "float" else "1"
                field = (f"<input type=number name='{name}' value='{e(val)}' min={lo} max={hi} "
                         f"step={step} inputmode=decimal>")
            fields += f"<label>{e(label)}{f' <small>{e(hint)}</small>' if hint else ''}</label>{field}"

        osm = (f"https://www.openstreetmap.org/?mlat={loc['latitude']}&mlon={loc['longitude']}"
               f"#map=15/{loc['latitude']}/{loc['longitude']}")
        current = m.wifi.current_ssid()
        saved = "".join(
            f"<div class=row><span>{e(ssid)}{' <small>· connected</small>' if ssid == current else ''}</span>"
            + ("" if ssid == current else
               f"<form method=post action=/wifi/forget><input type=hidden name=name value='{e(name)}'>"
               f"<button class='small light'>Forget</button></form>")
            + "</div>"
            for ssid, name in sorted(m.wifi.saved_ssids().items()))
        try:
            nearby = m.wifi.scan(fresh=False)
        except Exception:  # noqa: BLE001
            nearby = []
        datalist = "".join(f"<option value='{e(n.ssid)}'>" for n in nearby)

        body = f"""
<h1>Flight Radar</h1>{notes}
<form method=post action=/settings>
<div class=card><h2>Location</h2>
<label>Address <small>street and town</small></label>
<input type=text name=address value="{e(address)}" placeholder="12 Rue de la Gare, Luxembourg">
<label>Name on screen</label><input type=text name=name value="{e(loc.get('name', ''))}" maxlength=30>
<p class=hint>Radar centre: {loc['latitude']}, {loc['longitude']} · <a href="{e(osm)}" target=_blank>check on the map</a></p>
<details><summary>Set coordinates by hand</summary><div class=grid>
<div><label>Latitude</label><input type=number name=latitude value="{e(loc['latitude'])}" step=any min=-90 max=90></div>
<div><label>Longitude</label><input type=number name=longitude value="{e(loc['longitude'])}" step=any min=-180 max=180></div>
</div></details></div>
<div class=card><h2>Display</h2>{fields}</div>
<button>Save</button>
</form>

<div class=card><h2>Wi-Fi</h2>
<p class=hint>The radar uses whichever saved network it can reach. Add the next one
before you move it (a new router, a friend's house).</p>
{saved or '<p class=hint>No saved networks.</p>'}
<form method=post action=/wifi/add>
<label>Add a network</label><input type=text name=ssid list=nets placeholder="Network name" autocapitalize=off>
<datalist id=nets>{datalist}</datalist>
<label>Password</label><input type=password name=password autocomplete=off>
<label class=hint style="font-weight:400"><input type=checkbox onclick=pw(this)> Show password</label>
<button class=light>Save network</button></form></div>

<div class=card><h2>Setup mode</h2>
<p class=hint>Leaves your Wi-Fi and starts the <b>{e(m.ssid)}</b> setup network, as if the radar
were new. If nobody joins it within a few minutes, the radar goes back to your saved Wi-Fi.</p>
<form method=post action=/setup-mode onsubmit="return confirm('Leave Wi-Fi and start setup mode?')">
<button class=light>Start setup mode</button></form></div>"""
        return page("Flight Radar settings", body)

    def _post_settings(self, f: dict):
        if self.setup_mode:
            return self._redirect("/")
        m = self.m
        cfg = load_config(m.config_path)
        changes: dict[str, dict] = {}
        for section, key, _label, kind, opts, _hint in FIELDS:
            raw = f.get(f"{section}.{key}")
            if raw is None:
                continue
            try:
                if kind in ("select", "bool"):
                    allowed = {v for v, _ in opts}
                    if raw not in allowed:
                        continue
                    val = int(raw) if key == "rotate" else raw
                    if kind == "bool":
                        val = raw == "true"
                else:
                    lo, hi = opts
                    val = float(raw) if kind == "float" else int(float(raw))
                    val = max(lo, min(hi, val))
            except ValueError:
                continue
            # only store what changed, so later config.toml edits still count
            if val != cfg.get(section, {}).get(key) or key in load_settings(m.config_path).get(section, {}):
                changes.setdefault(section, {})[key] = val

        loc_changes: dict = {}
        name = " ".join(f.get("name", "").split())[:30]
        if name and name != cfg["location"].get("name", ""):
            loc_changes["name"] = name
        msg = "Saved. The screen updates in a moment."
        address = " ".join(f.get("address", "").split())[:200]
        old_address = load_settings(m.config_path).get("location", {}).get("address", "")
        if address and address != old_address:
            try:
                hit = geocode(address)
            except Exception as exc:  # noqa: BLE001
                log.warning("Address lookup failed: %s", exc)
                hit, msg = None, "!Saved, but the address lookup failed (no internet?). Try again later."
            if hit:
                loc_changes.update(latitude=hit["latitude"], longitude=hit["longitude"],
                                   address=address)
                if name == cfg["location"].get("name", ""):
                    loc_changes["name"] = hit["name"]
                msg = f"Saved. Found your address in {hit['name']}."
            elif msg.startswith("Saved."):
                msg = "!Saved, but that address wasn't found. Try adding the town, or set the coordinates by hand."
        else:
            try:
                lat, lon = float(f.get("latitude", "")), float(f.get("longitude", ""))
                if -90 <= lat <= 90 and -180 <= lon <= 180 and (
                        lat != cfg["location"]["latitude"] or lon != cfg["location"]["longitude"]):
                    loc_changes.update(latitude=lat, longitude=lon)
            except ValueError:
                pass
            if not address and old_address:
                update_settings(m.config_path, {}, {"location": ["address"]})
        if loc_changes:
            changes["location"] = loc_changes
        update_settings(m.config_path, changes)   # the radar picks this up by itself
        self._redirect("/?msg=" + quote(msg))

    def _post_wifi_add(self, f: dict):
        ssid, password = f.get("ssid", "").strip(), f.get("password", "")
        if not ssid or len(ssid.encode()) > 32:
            return self._redirect("/?msg=" + quote("!Type the network name."))
        if password and not 8 <= len(password) <= 63:
            return self._redirect("/?msg=" + quote("!Wi-Fi passwords are 8 to 63 characters long."))
        if ssid == self.m.wifi.current_ssid():
            return self._redirect("/?msg=" + quote("!You're already connected to that network."))
        try:
            self.m.wifi.add(ssid, password, hidden=True)
            msg = f"Saved “{ssid}”. The radar will use it when it's in range."
        except Exception as exc:  # noqa: BLE001
            msg = f"!Couldn't save the network: {exc}"
        self._redirect("/?msg=" + quote(msg))

    def _post_wifi_forget(self, f: dict):
        name = f.get("name", "")
        current = self.m.wifi.current_ssid()
        ssids = {n: s for s, n in self.m.wifi.saved_ssids().items()}
        if name in ssids and ssids[name] != current:
            self.m.wifi.forget(name)
            return self._redirect("/?msg=" + quote(f"Forgot “{ssids[name]}”."))
        self._redirect("/")

    def _post_setup_mode(self, f: dict):
        if self.setup_mode:
            return self._redirect("/")
        self.m.request_hotspot()
        self._send(page("Setup mode", f"""<h1>Starting setup mode</h1>
<div class=card><p>The radar is leaving your Wi-Fi. In a few seconds, join
<b>{e(self.m.ssid)}</b> (password on the screen) to see the setup page.</p>
<p>If nobody joins within about {RETRY_IDLE // 60} minutes, it goes back to your saved Wi-Fi.</p></div>"""))


def main() -> int:
    ap = argparse.ArgumentParser(description="Flight radar setup hotspot and settings page")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--port", type=int, default=80)
    ap.add_argument("--state-file", default=str(STATE_FILE))
    ap.add_argument("--fake-wifi", action="store_true", help="pretend Wi-Fi, for testing on a computer")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    wifi = FakeWifi() if args.fake_wifi else NmcliWifi()
    mgr = Manager(wifi, Path(args.config), Path(args.state_file))
    threading.Thread(target=mgr.run, daemon=True, name="wifi-manager").start()

    Handler.manager = mgr
    server = ThreadingHTTPServer(("0.0.0.0", args.port), Handler)
    server.daemon_threads = True
    log.info("Settings page on port %d (setup Wi-Fi: %s)", args.port, mgr.ssid)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
