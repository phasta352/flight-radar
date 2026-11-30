"""Wi-Fi control through NetworkManager's command-line tool, nmcli.

Raspberry Pi OS (Bookworm and later) uses NetworkManager, so Wi-Fi networks
added in Raspberry Pi Imager show up here as saved networks too.
`FakeWifi` stands in for it when testing the settings page on a computer.
"""
from __future__ import annotations

import logging
import subprocess
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

HOTSPOT_CON = "FlightRadar-Setup"   # NetworkManager connection name for the hotspot
HOTSPOT_IP = "10.42.0.1"            # NetworkManager's default address in "shared" mode


@dataclass
class Network:
    ssid: str
    signal: int = 0          # 0-100
    secure: bool = True


def _split(line: str) -> list[str]:
    """Splits one line of `nmcli -t` output (fields joined by ':', with
    ':' and '\\' inside values escaped by a backslash)."""
    out, cur, esc = [], [], False
    for ch in line:
        if esc:
            cur.append(ch)
            esc = False
        elif ch == "\\":
            esc = True
        elif ch == ":":
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return out


class NmcliWifi:
    def __init__(self):
        self.device = self._find_device()

    # ------------------------------------------------------------ helpers
    def _run(self, *args: str, timeout: int = 30, check: bool = False) -> subprocess.CompletedProcess:
        cmd = ["nmcli", *args]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            log.warning("nmcli timed out: %s", " ".join(args[:3]))
            return subprocess.CompletedProcess(cmd, 124, "", "timed out")
        if res.returncode != 0:
            log.debug("nmcli %s failed: %s", " ".join(args[:3]), res.stderr.strip())
            if check:
                raise RuntimeError(res.stderr.strip() or "nmcli failed")
        return res

    def _rows(self, *args: str, timeout: int = 30) -> list[list[str]]:
        res = self._run("-t", *args, timeout=timeout)
        return [_split(l) for l in res.stdout.splitlines() if l.strip()]

    def _find_device(self) -> str:
        for row in self._rows("-f", "DEVICE,TYPE", "device"):
            if len(row) >= 2 and row[1] == "wifi":
                return row[0]
        return "wlan0"

    def mac_suffix(self) -> str:
        """Last 4 hex digits of the Wi-Fi MAC address, to make the hotspot name unique."""
        try:
            mac = open(f"/sys/class/net/{self.device}/address").read().strip()
            return mac.replace(":", "")[-4:].upper()
        except OSError:
            return "0000"

    # ------------------------------------------------------------- status
    def _active(self) -> list[tuple[str, str]]:
        """Active connections as (name, type), excluding the hotspot."""
        return [(r[0], r[1]) for r in self._rows("-f", "NAME,TYPE", "connection", "show", "--active")
                if len(r) >= 2 and r[0] != HOTSPOT_CON]

    def online(self) -> bool:
        """Connected to a normal Wi-Fi network (or a network cable)."""
        return any(t in ("802-11-wireless", "802-3-ethernet") for _, t in self._active())

    def current_ssid(self) -> str | None:
        for name, t in self._active():
            if t == "802-11-wireless":
                return self._ssid_of(name) or name
        return None

    def hotspot_active(self) -> bool:
        return any(r and r[0] == HOTSPOT_CON
                   for r in self._rows("-f", "NAME", "connection", "show", "--active"))

    def hotspot_clients(self) -> int | None:
        """Phones connected to the hotspot, or None if we can't tell."""
        try:
            res = subprocess.run(["iw", "dev", self.device, "station", "dump"],
                                 capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode != 0:
            return None
        return sum(1 for l in res.stdout.splitlines() if l.startswith("Station "))

    def _ssid_of(self, con_name: str) -> str | None:
        res = self._run("-g", "802-11-wireless.ssid", "connection", "show", con_name)
        if res.returncode != 0 or not res.stdout.strip():
            return None
        return _split(res.stdout.strip())[0] or None

    # ----------------------------------------------------------- networks
    def scan(self, fresh: bool = True) -> list[Network]:
        """Nearby networks, strongest first. Doesn't work while the hotspot is on
        (the Pi has one Wi-Fi radio), so scan before starting it."""
        rows = self._rows("-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                          "ifname", self.device, "--rescan", "yes" if fresh else "auto",
                          timeout=40)
        best: dict[str, Network] = {}
        for r in rows:
            if len(r) < 3 or not r[0] or r[0].startswith("FlightRadar-"):
                continue
            try:
                sig = int(r[1])
            except ValueError:
                sig = 0
            net = Network(r[0], sig, r[2] not in ("", "--"))
            if r[0] not in best or sig > best[r[0]].signal:
                best[r[0]] = net
        return sorted(best.values(), key=lambda n: -n.signal)

    def saved(self) -> list[str]:
        """Names of saved Wi-Fi connections (not the hotspot)."""
        return [r[0] for r in self._rows("-f", "NAME,TYPE", "connection", "show")
                if len(r) >= 2 and r[1] == "802-11-wireless" and r[0] != HOTSPOT_CON]

    def saved_ssids(self) -> dict[str, str]:
        """{SSID: connection name} for every saved Wi-Fi network."""
        return {(self._ssid_of(n) or n): n for n in self.saved()}

    def add(self, ssid: str, password: str, hidden: bool = False) -> str:
        """Saves a network (replacing an old one with the same SSID) and returns
        the connection name. Doesn't switch to it."""
        for s, name in self.saved_ssids().items():
            if s == ssid:
                self._run("connection", "delete", name)
        name = ssid
        args = ["connection", "add", "type", "wifi", "ifname", self.device,
                "con-name", name, "ssid", ssid, "connection.autoconnect", "yes"]
        if password:
            args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]
        if hidden:
            args += ["802-11-wireless.hidden", "yes"]
        self._run(*args, check=True)
        return name

    def connect(self, name: str, wait: int = 40) -> bool:
        res = self._run("--wait", str(wait), "connection", "up", name, timeout=wait + 15)
        return res.returncode == 0

    def forget(self, name: str) -> None:
        self._run("connection", "delete", name)

    # ------------------------------------------------------------ hotspot
    def start_hotspot(self, ssid: str, password: str) -> bool:
        self._run("connection", "delete", HOTSPOT_CON)
        self._run(
            "connection", "add", "type", "wifi", "ifname", self.device,
            "con-name", HOTSPOT_CON, "ssid", ssid,
            "connection.autoconnect", "no",
            "802-11-wireless.mode", "ap", "802-11-wireless.band", "bg",
            "ipv4.method", "shared", "ipv4.addresses", f"{HOTSPOT_IP}/24",
            "ipv6.method", "disabled",
            # WPA2 settings that the Pi's Wi-Fi chip handles reliably in hotspot mode
            "wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password,
            "wifi-sec.proto", "rsn", "wifi-sec.pairwise", "ccmp", "wifi-sec.group", "ccmp",
            "wifi-sec.pmf", "disable",
            check=True,
        )
        ok = self.connect(HOTSPOT_CON, wait=30)
        log.info("Hotspot %s %s", ssid, "started" if ok else "FAILED to start")
        return ok

    def stop_hotspot(self) -> None:
        self._run("connection", "down", HOTSPOT_CON)


class FakeWifi:
    """Pretend Wi-Fi for trying the settings page on a laptop (--fake-wifi)."""

    device = "wlan0"

    def __init__(self):
        self._online = True
        self._hotspot = False
        self._saved = {"HomeNetwork": "HomeNetwork"}
        self._current = "HomeNetwork"

    def mac_suffix(self): return "1A2B"
    def online(self): return self._online
    def current_ssid(self): return self._current if self._online else None
    def hotspot_active(self): return self._hotspot
    def hotspot_clients(self): return 1
    def saved(self): return list(self._saved.values())
    def saved_ssids(self): return dict(self._saved)

    def scan(self, fresh=True):
        return [Network("HomeNetwork", 82), Network("Neighbour 5G", 54),
                Network("CafeFree", 31, secure=False)]

    def add(self, ssid, password, hidden=False):
        self._saved[ssid] = ssid
        return ssid

    def connect(self, name, wait=40):
        time.sleep(2)
        ok = name in self._saved and name != "WrongPassword"
        if ok:
            self._online, self._hotspot, self._current = True, False, name
        return ok

    def forget(self, name):
        self._saved = {s: n for s, n in self._saved.items() if n != name}

    def start_hotspot(self, ssid, password):
        self._online, self._hotspot = False, True
        return True

    def stop_hotspot(self):
        self._hotspot = False
