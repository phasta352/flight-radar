"""The e-ink screens shown while the radar is being set up.

The setup service (portal.py, runs as root) writes its state to STATE_FILE;
the radar app reads it every loop and shows these screens instead of the
radar while the setup hotspot is on.
"""
from __future__ import annotations

import json
from pathlib import Path

from PIL import Image, ImageDraw

from .render import BLACK, WHITE, _font

STATE_FILE = Path("/run/flightradar/state.json")
SETUP_MODES = ("hotspot", "connecting")


def read_state(path: Path = STATE_FILE) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _qr_escape(s: str) -> str:
    for ch in "\\;,:\"":
        s = s.replace(ch, "\\" + ch)
    return s


def wifi_qr(ssid: str, password: str, size: int) -> Image.Image | None:
    """A QR code that joins the Wi-Fi network when scanned with a phone camera."""
    try:
        import qrcode
    except ImportError:
        return None
    data = f"WIFI:T:WPA;S:{_qr_escape(ssid)};P:{_qr_escape(password)};;"
    qr = qrcode.QRCode(border=1, error_correction=qrcode.constants.ERROR_CORRECT_M)
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    img = img.get_image() if hasattr(img, "get_image") else img._img   # qrcode 7.x vs 8.x
    img = img.convert("1")
    return img.resize((size, size), Image.NEAREST)


def _wrap(d, text, font, max_w):
    words, lines, cur = text.split(), [], ""
    for w in words:
        test = f"{cur} {w}".strip()
        if d.textlength(test, font=font) <= max_w or not cur:
            cur = test
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def render_setup(state: dict, width: int, height: int) -> Image.Image:
    img = Image.new("1", (width, height), WHITE)
    d = ImageDraw.Draw(img)
    f_title, f_big = _font(22, bold=True), _font(30, bold=True)
    f_step, f_text, f_small = _font(19, bold=True), _font(18), _font(15)
    f_mono = _font(24, bold=True)

    d.rectangle([0, 0, width, 38], fill=BLACK)
    d.text((12, 19), "FLIGHT RADAR · SETUP", font=f_title, fill=WHITE, anchor="lm")

    if state.get("mode") == "connecting":
        target = state.get("target") or "your Wi-Fi"
        cy = height // 2
        d.text((width // 2, cy - 30), f"Connecting to {target}…", font=f_big, fill=BLACK, anchor="mm")
        d.text((width // 2, cy + 14), "This takes up to a minute. The radar starts when it's done.",
               font=f_text, fill=BLACK, anchor="mm")
        d.text((width // 2, cy + 44), "If this setup screen comes back, the password was probably wrong.",
               font=f_small, fill=BLACK, anchor="mm")
        return img

    ssid, pw = state.get("ssid", ""), state.get("password", "")
    ip = state.get("ip", "10.42.0.1")
    qr_size = min(height - 110, int(width * 0.38))
    qr = wifi_qr(ssid, pw, qr_size)
    x = 24
    if qr is not None:
        top = 38 + (height - 38 - qr_size) // 2
        img.paste(qr, (24, top))
        x = 24 + qr_size + 28
    max_w = width - x - 20

    y = 58
    steps = [
        ("1  Join the setup Wi-Fi", "Scan the code with your phone's camera, or join this network:"),
        ("2  The setup page opens", f"If it doesn't, open a browser and go to  http://{ip}"),
        ("3  Choose your home Wi-Fi", "Enter its password and your address. That's it!"),
    ]
    for i, (title, text) in enumerate(steps):
        d.text((x, y), title, font=f_step, fill=BLACK)
        y += 28
        for line in _wrap(d, text, f_text, max_w - 22):
            d.text((x + 22, y), line, font=f_text, fill=BLACK)
            y += 24
        if i == 0:
            for label, value in (("Wi-Fi", ssid), ("Password", pw)):
                d.text((x + 22, y + 4), label, font=f_small, fill=BLACK)
                d.text((x + 120, y), value, font=f_mono, fill=BLACK)
                y += 32
        y += 14

    err = state.get("error")
    if err:
        lines = _wrap(d, err, f_text, width - 40)[:2]
        box_top = height - 14 - 26 * len(lines)
        d.rectangle([0, box_top - 8, width, height], fill=BLACK)
        for i, line in enumerate(lines):
            d.text((20, box_top + i * 26), line, font=f_text, fill=WHITE)
    return img
