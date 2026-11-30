#!/usr/bin/env bash
# One-time setup on the Raspberry Pi. Run from inside the project folder:
#     cd ~/flight-radar && bash install.sh
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_USER="$(whoami)"
cd "$APP_DIR"

echo "==> 1/6 Enabling the SPI interface (the display talks over SPI)"
sudo raspi-config nonint do_spi 0

echo "==> 2/6 Installing system packages"
sudo apt-get update
sudo apt-get install -y git python3-venv python3-pil python3-numpy python3-requests \
    python3-gpiozero python3-lgpio python3-spidev fonts-dejavu-core \
    python3-qrcode iw dnsmasq-base

echo "==> 3/6 Creating Python virtual environment (.venv)"
# --system-site-packages lets the venv use the hardware libraries installed above
python3 -m venv --system-site-packages .venv

echo "==> 4/6 Downloading the Waveshare e-Paper driver"
if [ ! -d waveshare_epd ]; then
    TMP="$(mktemp -d)"
    # sparse checkout: only fetch the Python driver, not the whole (large) repo
    git clone --depth 1 --filter=blob:none --sparse \
        https://github.com/waveshareteam/e-Paper.git "$TMP/e-Paper"
    git -C "$TMP/e-Paper" sparse-checkout set RaspberryPi_JetsonNano/python/lib
    cp -r "$TMP/e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd" .
    rm -rf "$TMP"
fi

# switch the config from "preview" to the real display
sed -i 's/^driver = "preview"/driver = "waveshare"/' config.toml

echo "==> 5/6 Installing the background service (starts on boot)"
sudo tee /etc/systemd/system/flightradar.service > /dev/null <<EOF
[Unit]
Description=E-ink flight radar
After=network-online.target
Wants=network-online.target

[Service]
User=$APP_USER
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python -m flightradar
Restart=always
RestartSec=30

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable flightradar

echo "==> 6/6 Installing the setup hotspot and settings page"
if ! command -v nmcli > /dev/null; then
    echo "    NetworkManager not found (needs Raspberry Pi OS Bookworm or newer): skipping."
else
    # While the setup hotspot is on, answer every web address with the setup
    # page, so phones open it by themselves (like hotel Wi-Fi).
    sudo mkdir -p /etc/NetworkManager/dnsmasq-shared.d
    sudo tee /etc/NetworkManager/dnsmasq-shared.d/flightradar-portal.conf > /dev/null <<EOF
address=/#/10.42.0.1
dhcp-option=114,http://10.42.0.1/
EOF
    sudo tee /etc/systemd/system/flightradar-setup.service > /dev/null <<EOF
[Unit]
Description=Flight radar setup hotspot and settings page
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/.venv/bin/python -m flightradar.portal
Restart=always
RestartSec=10
RuntimeDirectory=flightradar
RuntimeDirectoryMode=0755

[Install]
WantedBy=multi-user.target
EOF
    sudo systemctl daemon-reload
    sudo systemctl enable flightradar-setup
    sudo systemctl restart flightradar-setup
fi

echo
echo "Done! Next steps:"
echo "  1. Settings (address, mode, Wi-Fi): open http://$(hostname).local on your phone or computer"
echo "  2. Test once:   .venv/bin/python -m flightradar --once"
echo "  3. Start:       sudo systemctl start flightradar"
echo "  Logs:           journalctl -u flightradar -f"
echo "If this was the first time enabling SPI, run 'sudo reboot' before testing."
