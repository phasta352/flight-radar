# ✈ Raspberry Pi E-Ink Flight Radar

A Raspberry Pi with an e-ink screen that shows the aircraft flying over you right now: a radar view on the left, and details on the right: callsign, airline, route (airport codes and city names), aircraft type, altitude, speed and distance.

There are two display layouts, plus an `auto` mode that switches between them:

| `mode = "list"`: the nearest 5–6 flights | `mode = "nearest"`: the closest aircraft in detail |
|---|---|
| ![List mode](docs/mode-list.png) | ![Nearest mode](docs/mode-nearest.png) |

*(These pictures were made with the built-in demo data. The real screen shows live traffic.)*

Flight data comes from free community ADS-B networks ([airplanes.live](https://airplanes.live), [adsb.fi](https://adsb.fi), [adsb.lol](https://adsb.lol)), and routes come from [adsbdb.com](https://www.adsbdb.com). You don't need an API key or account. If one source is down, the app tries the next one.

---

## 1. What to buy

| Part | Notes |
|---|---|
| **Raspberry Pi Zero 2 WH** or **Pi 3 Model A+** | Both come with the GPIO pin header pre-soldered, so you don't need to solder anything (with the Zero, make sure it's the "WH"). A Pi 3 B, 4 or 5 works too, but won't fit the case. |
| **Waveshare 7.5inch e-Paper HAT (V2)**, 800×480, black/white | The "HAT" version plugs straight onto the Pi's pins. Other Waveshare sizes also work (see section 7). |
| **microSD card**, 16 GB or larger | |
| **Power supply** | Zero 2 W: 5 V / 2.5 A **micro-USB**. Pi 4/5: the official USB-C supply. |
| Optional: a case or frame | Print the ready-made case in [`case/`](case/) (no supports needed), or use an IKEA RÖDALM 13×18 cm frame. |

## 2. Assemble the hardware (power OFF)

1. The display comes as two parts: a thin **glass panel** with a ribbon cable, and a small **driver board (the HAT)**. Lift the little black latch on the HAT's connector, slide the ribbon in (contacts facing the board), and press the latch down. Go gently, because the ribbon is fragile.
2. Some driver boards have small switches. Set them as the [Waveshare wiki page for your display](https://www.waveshare.com/wiki/7.5inch_e-Paper_HAT_Manual) says (usually 4-line SPI).
3. Push the HAT onto the Pi's 40-pin header so it lines up with the board.

## 3. Set up the Raspberry Pi

1. On your computer, install **[Raspberry Pi Imager](https://www.raspberrypi.com/software/)** and insert the microSD card.
2. Choose your Pi model, then **Raspberry Pi OS Lite (64-bit)**. You don't need a desktop, because you'll control the Pi from your computer over Wi-Fi.
3. When Imager offers to **customise settings**, set:
   - hostname: `flightradar`
   - a username and password (write them down)
   - your Wi-Fi name and password, and your country
   - **enable SSH** (password authentication)
4. Write the card, put it in the Pi, and plug in the power. The first boot takes a couple of minutes.
5. From your computer, open a terminal (on Windows: PowerShell; on Mac: Terminal) and connect:
   ```bash
   ssh yourusername@flightradar.local
   ```
   Type `yes` the first time, then your password. You're now typing commands on the Pi.

## 4. Install the app on the Pi

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/phasta352/flight-radar.git
cd flight-radar
bash install.sh
sudo reboot
```

`install.sh` enables the SPI interface, installs the libraries, downloads the Waveshare driver, and sets the app up to start automatically on boot.

## 5. Configure and test

Reconnect with `ssh` after the reboot, then:

```bash
cd flight-radar
nano config.toml          # set your latitude/longitude and radius. Ctrl+O saves, Ctrl+X exits
.venv/bin/python -m flightradar --once      # draws one frame on the screen
sudo systemctl start flightradar            # run continuously (also starts on every boot)
```

Useful commands:

| What | Command |
|---|---|
| See live logs | `journalctl -u flightradar -f` |
| Restart the app | `sudo systemctl restart flightradar` |
| Stop | `sudo systemctl stop flightradar` |
| Update to the latest code | `cd ~/flight-radar && git pull && sudo systemctl restart flightradar flightradar-setup` |

## 6. Settings page and Wi-Fi setup (no SSH needed)

**Settings page.** On a phone or computer on the same Wi-Fi, open **http://flightradar.local**. You can change the address the radar is centred on, the display mode, radius and other options, and save extra Wi-Fi networks. Changes are saved to `settings.toml` (next to `config.toml`, not in git) and the screen redraws with them within a few seconds, without restarting the app. Edits to `config.toml` are picked up the same way.

**Setup hotspot.** If the radar can't join any saved Wi-Fi for about two minutes (a new home, a new router, or a radar you give to someone), it starts its own Wi-Fi network called **FlightRadar-XXXX**. The screen shows the network name, its password and a QR code:

1. Scan the QR code with a phone camera (or join the network by hand).
2. The setup page opens by itself. If it doesn't, go to `http://10.42.0.1` in a browser.
3. Pick the home Wi-Fi, type its password and the address, and tap **Connect**.

The radar joins that network and starts. If the password was wrong, the setup screen comes back with a message. While the hotspot is on and no phone is connected, the radar checks every few minutes whether a saved network is back, so a router restart doesn't leave it stuck in setup mode.

To try it, use **Start setup mode** at the bottom of the settings page. If you don't join the hotspot, the radar goes back to your Wi-Fi after about 3 minutes.

Logs: `journalctl -u flightradar-setup -f`. To turn it off: `sudo systemctl disable --now flightradar-setup`.

To try the settings page on a computer without touching its Wi-Fi: `python -m flightradar.portal --fake-wifi --port 8080`, then open http://localhost:8080.

## 7. Configuration file

Everything the settings page doesn't cover lives in [`config.toml`](config.toml) (values saved from the settings page in `settings.toml` take priority). Changes apply within a few seconds of saving the file; only a new display `driver`, `model` or size needs `sudo systemctl restart flightradar`. The settings you're most likely to change:

- **`mode`**: `"list"` shows the nearest flights (set how many with `max_list`; 5 or 6 fits the 7.5" screen). `"nearest"` shows one big card for a plane low enough to hear: the next one due overhead, otherwise the closest. `"auto"` works like `"nearest"`, but when no low plane has been around for a while it switches to the list, so the screen isn't stuck on "Scanning…". As soon as a plane below `nearest_max_altitude_ft` shows up, the big card comes back.
  - **`nearest_max_altitude_ft`** (default 5000): only planes at or below this height get the card. Higher planes still show on the radar but don't trigger early "overhead" redraws. Altitudes are above sea level and Luxembourg sits about 1,000 ft up, so 5,000 ft is roughly 4,000 ft above you. Findel arrivals and departures over Gasperich are usually around 2,000–3,500 ft.
  - **`auto_list_after_seconds`** (default 60, `auto` mode only): how long "Scanning…" stays up before the list replaces it. If the radar is completely empty, it stays on "Scanning…".
  - **`nearest_hold_seconds`** (default 120): after the last low plane has gone, its card stays up with a **"LAST HEARD · 1 MIN AGO"** tag, so you can check what just flew over. If another low plane comes along, it takes over the card straight away. When the time runs out with no new plane, the card switches to **"Scanning…"**.
- **`frame`**: the screen style. `"boxes"` (default) puts the radar and the flights in two rounded boxes; `"none"` has no border or dividing line, `"thin"` adds a thin line round the edge, `"bold"` a black frame joined to the header. Also on the settings page.
- **`units`**: `"aviation"` (feet and knots) or `"metric"` (metres and km/h). **`speed_units`** overrides just the speed: `"km/h"` or `"kt"`, so you can keep altitude in feet with speed in km/h (the default).
- **`latitude` / `longitude`**: your home. In Google Maps, right-click your house and click the numbers to copy them.
- **`radius_km`**: how far around you to look. 15–30 km feels like "overhead"; 50+ km shows more traffic. Near an airport, 10–15 km keeps the radar from getting crowded.
- **`min_altitude_ft`**: raise it to hide helicopters and light aircraft.
- **`[overhead]`**: makes the screen match what you hear. The app checks flight data every 10 s and predicts when each plane will pass over you. About 30 s before one arrives (`lead_seconds`), it redraws the screen with an **"overhead ~30 s"** tag, a ring around the plane on the radar, and in `nearest` mode that plane featured. `radius_km` (default 1.5) sets how close its path must come to count as "overhead": raise it if you live beside a flight path, lower it if too many planes trigger. Each early redraw is logged, so `journalctl -u flightradar -f` shows how often it fires.
- **`[map]`**: draws the runways of every airport within the radar circle, to scale (found automatically for any address, from [OurAirports](https://ourairports.com) data that the app downloads once and refreshes twice a year), plus a dotted trail showing the last 5 minutes of the featured plane's path (the next plane due overhead, otherwise the nearest). Runway numbers (06/24) are hidden; `runway_numbers = true` (or the settings page) shows them. Set `auto_runways = false` to draw only the `[[map.runways]]` you list by hand, or `trail = false` to hide the trail.
- **`refresh_seconds`**: how often the screen redraws (default 45, minimum 30). A cruising jet covers about 14 km a minute, so 30–60 s keeps the radar close to reality. Each redraw makes the e-ink flash briefly; raise it if that bothers you.
- **`model`**: the Waveshare driver name. Some common ones:

  | Display | `model` |
  |---|---|
  | 7.5" V2 (800×480) | `epd7in5_V2` |
  | 7.5" HD (880×528) | `epd7in5_HD` |
  | 5.83" V2 (648×480) | `epd5in83_V2` |
  | 4.2" V2 (400×300) | `epd4in2_V2` |

  The layout is built for 800×480. Smaller screens work but will feel cramped, so use `mode = "nearest"` or lower `max_list` to 3–4.

## 8. Try it on your computer first (optional)

You don't need the Pi to see what the app does. With Python 3.11+:

```bash
git clone https://github.com/phasta352/flight-radar.git && cd flight-radar
python3 -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m flightradar --demo --once     # fake aircraft → preview.png
python -m flightradar --demo --once --mode nearest   # try the other layout (or --mode auto)
python -m flightradar --once            # live aircraft around you → preview.png
```

Open `preview.png` to see exactly what the e-ink screen would show.

## Troubleshooting

- **A route looks wrong**: the free route database matches on callsign only, and airlines reuse callsigns, so its data can be stale. The app checks each route against where the plane actually is. If adsbdb's route doesn't fit (or it has none), it asks [hexdb.io](https://hexdb.io) instead, and if that doesn't fit either it shows "Route unknown" rather than a wrong route. Rejected routes are logged as "Ignoring … route". Set `route_fallback = false` under `[data]` to only use adsbdb.
- **Better routes with FlightRadar24 (optional, paid).** With an [FR24 API](https://fr24api.flightradar24.com) token, routes come from FlightRadar24 first (including most private jets), with adsbdb and hexdb as backups. Each new plane costs 1 credit (flight summary light), and routes are cached for 6 hours, so the $9 Explorer plan's 30,000 credits a month is plenty. Save the token on the Pi (never in git): `nano ~/flight-radar/fr24_token`, paste it, save, then restart. `fr24_daily_limit` under `[data]` (default 400) caps lookups per day; past it, the free sources take over until midnight UTC.
- **Screen stays blank**: check that SPI is on (`ls /dev/spi*` should list devices), that you rebooted after `install.sh`, that the ribbon is seated, and that `model` matches your display.
- **"Can't reach flight data"**: check the Pi's internet with `ping -c 3 api.airplanes.live`.
- **No route or cities shown**: private, military and some cargo flights have no published route. That's normal.
- **Faint ghost images**: normal for e-ink. The app does a full refresh each time and blanks the screen when stopped.

## How the code is organised

```
flightradar/
  __main__.py   main loop: fetch → render → display → sleep
  config.py     reads config.toml (+ settings.toml from the settings page)
  portal.py     setup hotspot + settings web page (flightradar-setup service)
  wifi.py       Wi-Fi control through NetworkManager (nmcli)
  setupscreen.py  the setup screen with the Wi-Fi QR code
  settings.py   reads/writes settings.toml
  runways.py    finds the airport runways around you (OurAirports data)
  data.py       downloads aircraft, computes distance/bearing, filters, looks up routes
  render.py     draws the 1-bit image with Pillow (radar + list)
  display.py    "preview" (saves PNG) and "waveshare" (real screen) drivers
  sample_data.json   fake aircraft for --demo
install.sh      one-time Raspberry Pi setup + systemd services
case/           3D-printable case (STL files + generator script)
```

Please respect the data providers: the free APIs are for **non-commercial use** and are rate-limited (about 1 request/second). This app makes about one request a minute. If you enjoy the app, consider [feeding data](https://airplanes.live) back to the network with a cheap USB SDR receiver.
