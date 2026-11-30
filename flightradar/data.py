"""Fetches live aircraft positions from free ADS-B community APIs.

airplanes.live, adsb.fi and adsb.lol all return the same JSON format
(the "ADSBExchange v2" format), so one parser handles all three.
Each aircraft is a dict with keys like:
    hex       ICAO 24-bit transponder address, e.g. "4ca87c"
    flight    callsign, e.g. "LGL4TV  " (padded with spaces)
    r         registration, e.g. "LX-LGA"
    t         ICAO type code, e.g. "DH8D"
    lat, lon  position
    alt_baro  barometric altitude in feet, or the string "ground"
    gs        ground speed in knots
    track     direction of travel in degrees (0 = north)
    baro_rate climb/descent rate in feet per minute
    squawk    transponder code (7500/7600/7700 = emergency)
"""
from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

import requests

log = logging.getLogger(__name__)

KM_PER_NM = 1.852

# {lat} {lon} {nm} are filled in; radius is in nautical miles (max 250).
SOURCES = {
    "airplanes.live": "https://api.airplanes.live/v2/point/{lat}/{lon}/{nm}",
    "adsb.fi": "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{nm}",
    "adsb.lol": "https://api.adsb.lol/v2/lat/{lat}/lon/{lon}/dist/{nm}",
}

ROUTE_URL = "https://api.adsbdb.com/v0/callsign/{callsign}"
# fallback route source, used when adsbdb has no route or a stale one
HEXDB_ROUTE_URL = "https://hexdb.io/api/v1/route/icao/{callsign}"
HEXDB_AIRPORT_URL = "https://hexdb.io/api/v1/airport/icao/{icao}"
# FlightRadar24 API (paid, optional): main route source when a token is set
FR24_SUMMARY_URL = "https://fr24api.flightradar24.com/api/flight-summary/light"
APP_DIR = Path(__file__).resolve().parent.parent


def load_fr24_token(cfg: dict) -> str:
    """The FR24 API token from $FR24_API_TOKEN or the token file (never from git)."""
    token = os.environ.get("FR24_API_TOKEN", "").strip()
    if token:
        return token
    path = Path(cfg["data"].get("fr24_token_file") or "fr24_token")
    if not path.is_absolute():
        path = APP_DIR / path
    try:
        return path.read_text().strip()
    except OSError:
        return ""
USER_AGENT = "pi-eink-flightradar/0.1 (hobby project)"

TRAIL_SECONDS = 300        # how much of each plane's recent path to remember

EMERGENCY_SQUAWKS = {"7500": "HIJACK", "7600": "RADIO FAIL", "7700": "EMERGENCY"}


@dataclass
class Route:
    origin: str          # airport code, e.g. "LUX"
    origin_city: str     # e.g. "Luxembourg"
    destination: str
    destination_city: str
    airline: str = ""
    # airport positions (lat, lon), used to sanity-check the route against
    # where the plane actually is; None if unknown
    origin_pos: tuple[float, float] | None = None
    destination_pos: tuple[float, float] | None = None

    @property
    def codes(self) -> str:
        return f"{self.origin}→{self.destination}"

    @property
    def cities(self) -> str:
        return f"{self.origin_city} → {self.destination_city}"


@dataclass
class Aircraft:
    hex: str
    callsign: str
    registration: str
    type_code: str
    lat: float
    lon: float
    altitude_ft: int | None
    on_ground: bool
    speed_kt: float | None
    track: float | None
    vertical_rate: int | None
    squawk: str
    distance_km: float = 0.0
    bearing: float = 0.0
    route: Route | None = None
    cpa_km: float | None = None        # closest it will come to you on its current path
    overhead_in: float | None = None   # seconds until it passes over you, if it will
    trail: list = field(default_factory=list)   # recent positions [(lat, lon), ...], oldest first

    @property
    def label(self) -> str:
        """Best available name: callsign, else registration, else hex code."""
        return self.callsign or self.registration or self.hex.upper()

    @property
    def emergency(self) -> str | None:
        return EMERGENCY_SQUAWKS.get(self.squawk)


@dataclass
class Snapshot:
    aircraft: list[Aircraft]
    source: str
    fetched_at: float
    error: str | None = None


# --------------------------------------------------------------------------
# Geometry helpers
# --------------------------------------------------------------------------

def distance_km(lat1, lon1, lat2, lon2) -> float:
    """Great-circle distance (haversine formula)."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    """Compass direction from point 1 to point 2 (0 = north, 90 = east)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def parse_aircraft(raw: dict, home_lat: float, home_lon: float) -> Aircraft | None:
    lat, lon = raw.get("lat"), raw.get("lon")
    if lat is None or lon is None:
        return None  # no position (yet) - nothing to plot
    if raw.get("seen_pos", 0) > 60:
        return None  # position is stale

    alt = raw.get("alt_baro")
    on_ground = alt == "ground"
    if on_ground:
        altitude = 0
    elif isinstance(alt, (int, float)):
        altitude = int(alt)
    elif isinstance(raw.get("alt_geom"), (int, float)):
        altitude = int(raw["alt_geom"])
    else:
        altitude = None

    vr = raw.get("baro_rate", raw.get("geom_rate"))
    ac = Aircraft(
        hex=str(raw.get("hex", "")).strip().lstrip("~"),
        callsign=str(raw.get("flight", "")).strip(),
        registration=str(raw.get("r", "")).strip(),
        type_code=str(raw.get("t", "")).strip(),
        lat=float(lat),
        lon=float(lon),
        altitude_ft=altitude,
        on_ground=on_ground,
        speed_kt=raw.get("gs"),
        track=raw.get("track", raw.get("true_heading")),
        vertical_rate=int(vr) if isinstance(vr, (int, float)) else None,
        squawk=str(raw.get("squawk", "")),
    )
    ac.distance_km = distance_km(home_lat, home_lon, ac.lat, ac.lon)
    ac.bearing = bearing_deg(home_lat, home_lon, ac.lat, ac.lon)
    return ac


def predict_overhead(ac: Aircraft, radius_km: float, horizon_s: float = 300) -> None:
    """Works out when the plane will pass closest to you if it keeps flying
    straight at its current speed ("closest point of approach"). Sets
    ac.cpa_km, and ac.overhead_in when it will pass within radius_km."""
    if ac.on_ground or not ac.speed_kt or ac.track is None:
        return
    # position relative to home in km (east, north) and velocity in km/s
    b, t = math.radians(ac.bearing), math.radians(ac.track)
    e, n = ac.distance_km * math.sin(b), ac.distance_km * math.cos(b)
    v = ac.speed_kt * KM_PER_NM / 3600
    ve, vn = v * math.sin(t), v * math.cos(t)
    secs = -(e * ve + n * vn) / (ve * ve + vn * vn)
    if secs < 0:                      # flying away: it is as close as it'll get
        ac.cpa_km = ac.distance_km
        return
    ac.cpa_km = math.hypot(e + ve * secs, n + vn * secs)
    if ac.cpa_km <= radius_km and secs <= horizon_s:
        ac.overhead_in = secs


def low_enough(ac: Aircraft, cfg: dict) -> bool:
    """In "nearest" mode only planes below nearest_max_altitude_ft are featured
    (the ones you can actually hear). Always True in "list" mode."""
    if cfg["display"].get("mode") not in ("nearest", "auto"):
        return True
    if ac.on_ground or ac.altitude_ft is None:
        return False
    return ac.altitude_ft <= cfg["display"]["nearest_max_altitude_ft"]


# Free route databases match on callsign only, and airlines reuse callsigns for
# different routes, so a looked-up route can be stale. Only show it if it fits
# where the plane actually is.
LOW_ALT_FT = 10000          # below this a plane is climbing out or coming in to land...
NEAR_AIRPORT_KM = 80        # ...so it must be this close to one end of its route
MAX_DETOUR_KM = 150         # cruising planes: how far off the direct line is still believable
MAX_DETOUR_RATIO = 0.3


def route_plausible(route: "Route", ac: "Aircraft") -> bool:
    if route.origin_pos is None or route.destination_pos is None:
        return True   # can't check
    d_o = distance_km(ac.lat, ac.lon, *route.origin_pos)
    d_d = distance_km(ac.lat, ac.lon, *route.destination_pos)
    if ac.on_ground or (ac.altitude_ft is not None and ac.altitude_ft < LOW_ALT_FT):
        return min(d_o, d_d) <= NEAR_AIRPORT_KM
    direct = distance_km(*route.origin_pos, *route.destination_pos)
    return d_o + d_d - direct <= max(MAX_DETOUR_KM, MAX_DETOUR_RATIO * direct)


def filter_and_sort(aircraft: list[Aircraft], cfg: dict) -> list[Aircraft]:
    f = cfg["filter"]
    out = []
    for ac in aircraft:
        if ac.distance_km > f["radius_km"]:
            continue
        if ac.on_ground and not f["include_ground"]:
            continue
        if ac.altitude_ft is not None and not ac.on_ground:
            if not (f["min_altitude_ft"] <= ac.altitude_ft <= f["max_altitude_ft"]):
                continue
        out.append(ac)
    out.sort(key=lambda a: a.distance_km)
    ov = cfg.get("overhead", {})
    if ov.get("enabled"):
        for ac in out:
            # in "nearest" mode, high planes don't trigger "overhead" redraws
            if low_enough(ac, cfg):
                predict_overhead(ac, ov["radius_km"])
    return out


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------

class FlightFetcher:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.session = requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self._route_cache: dict[str, tuple[Route | None, float]] = {}
        self._rejected: set[str] = set()   # (source, callsign) already logged as implausible
        self._fallback_cache: dict[str, tuple[Route | None, float]] = {}
        self._airports: dict[str, tuple[str, str, tuple[float, float] | None] | None] = {}
        self._fr24_cache: dict[str, tuple[Route | None, float]] = {}
        self._fr24_token = load_fr24_token(cfg) if cfg["data"]["lookup_routes"] else ""
        self._fr24_day, self._fr24_used = "", 0
        if self._fr24_token:
            log.info("FlightRadar24 route lookups on (max %d a day)",
                     cfg["data"]["fr24_daily_limit"])
        self._history: dict[str, deque] = {}   # hex -> deque[(time, lat, lon)]

    def fetch(self) -> Snapshot:
        loc = self.cfg["location"]
        lat, lon = loc["latitude"], loc["longitude"]
        # ask for a slightly bigger circle than we show, then filter precisely
        nm = min(250, math.ceil(self.cfg["filter"]["radius_km"] / KM_PER_NM) + 1)
        errors = []
        for name in self.cfg["data"]["sources"]:
            url = SOURCES.get(name)
            if not url:
                log.warning("Unknown source %r - skipping", name)
                continue
            try:
                resp = self.session.get(
                    url.format(lat=lat, lon=lon, nm=nm),
                    timeout=self.cfg["data"]["timeout_seconds"],
                )
                resp.raise_for_status()
                payload = resp.json()
            except (requests.RequestException, ValueError) as exc:
                log.warning("Source %s failed: %s", name, exc)
                errors.append(f"{name}: {exc}")
                continue
            raw_list = payload.get("ac") or payload.get("aircraft") or []
            aircraft = [a for a in (parse_aircraft(r, lat, lon) for r in raw_list) if a]
            self._add_trails(aircraft)
            aircraft = filter_and_sort(aircraft, self.cfg)
            if self.cfg["data"]["lookup_routes"]:
                mode = self.cfg["display"]["mode"]
                wanted = []
                if mode in ("nearest", "auto"):
                    # the card shows the next low plane due overhead, else the
                    # nearest low one: look up both
                    low = [a for a in aircraft if low_enough(a, self.cfg)]
                    soon = sorted((a for a in low if a.overhead_in is not None),
                                  key=lambda a: a.overhead_in)
                    wanted += soon[:1] + low[:1]
                if mode != "nearest":
                    # list (or auto, which falls back to the list): the top few
                    wanted += aircraft[: self.cfg["display"]["max_list"]]
                self._add_routes(list({id(a): a for a in wanted}.values()))
                # Planes we already know the route for keep it, even once they're
                # no longer featured (e.g. climbed above the height limit).
                self._apply_cached_routes(aircraft)
            log.info("Got %d aircraft from %s", len(aircraft), name)
            return Snapshot(aircraft, name, time.time())
        return Snapshot([], "", time.time(), error="; ".join(errors) or "no sources")

    def _add_trails(self, aircraft: list[Aircraft]) -> None:
        """Remember each plane's recent positions so we can draw its trail."""
        now = time.time()
        for ac in aircraft:
            if not ac.hex:
                continue
            hist = self._history.setdefault(ac.hex, deque(maxlen=120))
            hist.append((now, ac.lat, ac.lon))
            while hist and now - hist[0][0] > TRAIL_SECONDS:
                hist.popleft()
            ac.trail = [(lat, lon) for _, lat, lon in list(hist)[:-1]]
        for h in [h for h, d in self._history.items() if not d or now - d[-1][0] > 2 * TRAIL_SECONDS]:
            del self._history[h]

    # Route lookup: callsign -> origin/destination airports + cities. Cached, because routes rarely change
    # and we only want to make a handful of extra requests per refresh.
    def _add_routes(self, aircraft: list[Aircraft]) -> None:
        for ac in aircraft:
            if ac.callsign:
                ac.route = self._route_for(ac, network=True)

    def _apply_cached_routes(self, aircraft: list[Aircraft]) -> None:
        """Attach already-known routes to every plane, without any network requests."""
        for ac in aircraft:
            if ac.route is None and ac.callsign:
                ac.route = self._route_for(ac, network=False)

    def _route_for(self, ac: Aircraft, network: bool) -> Route | None:
        """FlightRadar24's route (if a token is set), else adsbdb's, else hexdb's,
        each only if it fits where the plane is; None if none do."""
        primary = self._cached(self._route_cache, ac.callsign, self._lookup_route, network)
        if self._fr24_token:
            fr = self._checked(self._cached(self._fr24_cache, ac.callsign,
                                            lambda cs: self._lookup_route_fr24(cs, ac.hex),
                                            network), ac, "FlightRadar24")
            if fr is not None:
                if not fr.airline and primary is not None:
                    # FR24's light summary has no airline names; adsbdb's comes
                    # from the callsign prefix, so it still holds
                    fr = dataclasses.replace(fr, airline=primary.airline)
                return fr
        route = self._checked(primary, ac, "adsbdb")
        if route is None and self.cfg["data"].get("route_fallback", True):
            route = self._checked(self._cached(self._fallback_cache, ac.callsign,
                                               self._lookup_route_hexdb, network), ac, "hexdb")
            if route is not None and primary is not None and not route.airline:
                # hexdb has no airline names; adsbdb's comes from the callsign, so it still holds
                route = dataclasses.replace(route, airline=primary.airline)
        return route

    @staticmethod
    def _cached(cache, callsign, lookup, network):
        now = time.time()
        hit = cache.get(callsign)
        if hit and hit[1] > now:
            return hit[0]
        if not network:
            return None
        route, ttl = lookup(callsign)
        cache[callsign] = (route, now + ttl)
        return route

    def _checked(self, route: Route | None, ac: Aircraft, source: str = "") -> Route | None:
        """The route, or None if it doesn't fit where the plane is (stale data)."""
        if route is None or route_plausible(route, ac):
            return route
        if (source, ac.callsign) not in self._rejected:
            self._rejected.add((source, ac.callsign))
            log.info("Ignoring %s route %s for %s: doesn't match the plane's position",
                     source, route.codes, ac.callsign)
        return None

    def _lookup_route(self, callsign: str) -> tuple[Route | None, float]:
        try:
            resp = self.session.get(ROUTE_URL.format(callsign=callsign), timeout=5)
            if resp.status_code == 404:
                return None, 6 * 3600
            resp.raise_for_status()
            fr = resp.json().get("response", {})
            fr = fr.get("flightroute") if isinstance(fr, dict) else None
            if not fr:
                return None, 6 * 3600  # unknown callsign (private / military)

            def code(ap):
                return ap.get("iata_code") or ap.get("icao_code") or "?"

            def city(ap):
                return ap.get("municipality") or ap.get("name") or ""

            def pos(ap):
                try:
                    return float(ap["latitude"]), float(ap["longitude"])
                except (KeyError, TypeError, ValueError):
                    return None

            o, dst = fr["origin"], fr["destination"]
            airline = fr.get("airline") if isinstance(fr.get("airline"), dict) else {}
            route = Route(code(o), city(o), code(dst), city(dst), airline.get("name") or "",
                          pos(o), pos(dst))
            return route, 6 * 3600
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            log.debug("Route lookup failed for %s: %s", callsign, exc)
            return None, 15 * 60  # try again later

    def _lookup_route_hexdb(self, callsign: str) -> tuple[Route | None, float]:
        try:
            resp = self.session.get(HEXDB_ROUTE_URL.format(callsign=callsign), timeout=5)
            if resp.status_code == 404:
                return None, 6 * 3600
            resp.raise_for_status()
            legs = str(resp.json().get("route") or "").split("-")
            if len(legs) < 2 or not all(legs):
                return None, 6 * 3600
            o, d = self._airport(legs[0]), self._airport(legs[-1])
            if o is None or d is None:
                return None, 15 * 60   # airport lookup failed: try again later
            if o[2] is None or d[2] is None:
                return None, 6 * 3600  # unknown airport: can't check the route, so skip it
            return Route(o[0], o[1], d[0], d[1], "", o[2], d[2]), 6 * 3600
        except (requests.RequestException, ValueError, AttributeError, TypeError) as exc:
            log.debug("hexdb route lookup failed for %s: %s", callsign, exc)
            return None, 15 * 60

    def _lookup_route_fr24(self, callsign: str, hex_code: str) -> tuple[Route | None, float]:
        """Route from FlightRadar24's flight summary (1 credit per call)."""
        day = time.strftime("%Y-%m-%d", time.gmtime())
        if day != self._fr24_day:
            self._fr24_day, self._fr24_used = day, 0
        if self._fr24_used >= self.cfg["data"]["fr24_daily_limit"]:
            if self._fr24_used == self.cfg["data"]["fr24_daily_limit"]:
                log.warning("FlightRadar24 daily limit reached; using the free sources until midnight UTC")
                self._fr24_used += 1
            return None, 15 * 60
        self._fr24_used += 1
        now = time.time()
        fmt = "%Y-%m-%dT%H:%M:%S"
        params = {
            "callsigns": callsign,
            "flight_datetime_from": time.strftime(fmt, time.gmtime(now - 24 * 3600)),
            "flight_datetime_to": time.strftime(fmt, time.gmtime(now + 600)),
        }
        headers = {"Accept": "application/json", "Accept-Version": "v1",
                   "Authorization": f"Bearer {self._fr24_token}"}
        try:
            resp = self.session.get(FR24_SUMMARY_URL, params=params, headers=headers, timeout=8)
            if resp.status_code in (401, 403):
                log.error("FlightRadar24 rejected the API token (HTTP %d); check the "
                          "fr24_token file. Using the free route sources.", resp.status_code)
                self._fr24_token = ""
                return None, 15 * 60
            if resp.status_code == 429:
                log.info("FlightRadar24 rate limit hit; will retry later")
                return None, 2 * 60
            resp.raise_for_status()
            flights = resp.json().get("data") or []
        except (requests.RequestException, ValueError, AttributeError) as exc:
            log.debug("FlightRadar24 lookup failed for %s: %s", callsign, exc)
            return None, 15 * 60
        # prefer this exact aircraft, then flights still in the air, then the latest
        hx = (hex_code or "").upper()
        flights = [f for f in flights if isinstance(f, dict) and f.get("orig_icao")
                   and (f.get("dest_icao_actual") or f.get("dest_icao"))]
        if not flights:
            return None, 3600
        flights.sort(key=lambda f: (str(f.get("hex") or "").upper() == hx,
                                    not f.get("flight_ended"),
                                    str(f.get("datetime_takeoff") or "")), reverse=True)
        f = flights[0]
        o = self._airport(f["orig_icao"])
        d = self._airport(f.get("dest_icao_actual") or f["dest_icao"])
        if o is None or d is None:
            return None, 15 * 60
        if o[2] is None or d[2] is None:
            return None, 6 * 3600
        return Route(o[0], o[1], d[0], d[1], "", o[2], d[2]), 6 * 3600

    def _airport(self, icao: str):
        """(code, city, (lat, lon)) for an ICAO airport code; looked up once, then kept."""
        if icao in self._airports:
            return self._airports[icao]
        try:
            resp = self.session.get(HEXDB_AIRPORT_URL.format(icao=icao), timeout=5)
            if resp.status_code == 404:
                info = (icao, "", None)          # unknown airport: show the ICAO code
            else:
                resp.raise_for_status()
                a = resp.json()
                try:
                    pos = (float(a["latitude"]), float(a["longitude"]))
                except (KeyError, TypeError, ValueError):
                    pos = None
                code = a.get("iata") or icao
                city = AIRPORT_CITIES.get(code) or airport_city(a.get("airport") or "")
                info = (code, city, pos)
        except (requests.RequestException, ValueError, AttributeError) as exc:
            log.debug("hexdb airport lookup failed for %s: %s", icao, exc)
            return None                          # not cached: retry next time
        self._airports[icao] = info
        return info


# airports whose names don't start with their city (hexdb only gives the name)
AIRPORT_CITIES = {
    "LHR": "London", "LGW": "London", "STN": "London", "LTN": "London", "LCY": "London",
    "CDG": "Paris", "ORY": "Paris", "BVA": "Paris", "MXP": "Milan", "LIN": "Milan",
    "BGY": "Bergamo", "FCO": "Rome", "CIA": "Rome", "JFK": "New York", "EWR": "New York",
    "SXF": "Berlin", "BER": "Berlin", "HHN": "Frankfurt-Hahn", "CRL": "Charleroi",
    "EIN": "Eindhoven", "AMS": "Amsterdam", "IST": "Istanbul", "SAW": "Istanbul",
    "KEF": "Reykjavik", "DXB": "Dubai", "DOH": "Doha", "TFS": "Tenerife", "TFN": "Tenerife",
}


def airport_city(name: str) -> str:
    """Rough city from an airport name: "Munich Airport" -> "Munich",
    "Luxembourg-Findel International Airport" -> "Luxembourg"."""
    for word in ("International", "Intl", "Airport", "Airfield", "Aeroport", "Aeropuerto"):
        name = name.replace(word, "")
    for sep in (" - ", "-", "/", "(", ","):
        name = name.split(sep)[0]
    return " ".join(name.split())


class DemoFetcher:
    """Offline fake data so you can test the layout without internet."""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sample = json.loads(
            (Path(__file__).parent / "sample_data.json").read_text()
        )

    def fetch(self) -> Snapshot:
        loc = self.cfg["location"]
        aircraft = [
            a
            for a in (
                parse_aircraft(r, loc["latitude"], loc["longitude"])
                for r in self.sample["ac"]
            )
            if a
        ]
        for ac in aircraft:   # fake trail: where it would have been, every 20 s
            if ac.speed_kt and ac.track is not None and not ac.on_ground:
                v = ac.speed_kt * KM_PER_NM / 3600
                pts = []
                for t in range(240, 0, -20):
                    back = v * t
                    dlat = -back * math.cos(math.radians(ac.track)) / 111.32
                    dlon = -back * math.sin(math.radians(ac.track)) / (111.32 * math.cos(math.radians(ac.lat)))
                    pts.append((ac.lat + dlat, ac.lon + dlon))
                ac.trail = pts
        aircraft = filter_and_sort(aircraft, self.cfg)
        for ac in aircraft:
            r = self.sample.get("routes", {}).get(ac.callsign)
            ac.route = Route(*r) if r else None
        return Snapshot(aircraft, "demo data", time.time())
