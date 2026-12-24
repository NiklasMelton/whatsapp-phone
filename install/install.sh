#!/usr/bin/env bash
# Reproducible, idempotent installer for Raspberry Pi OS Lite (64-bit, Trixie/Bookworm)
# with a directly connected Grandstream HT801 v2 ATA over Ethernet (eth0).
# Run on the Pi as root: sudo bash install/install.sh
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(cat "${REPO_ROOT}/VERSION" | tr -d '[:space:]')"
INSTALL_ROOT="/opt/whatsapp-phone"
RELEASE_DIR="${INSTALL_ROOT}/releases/${VERSION}"
STATE_DIR="/var/lib/whatsapp-phone"
APP_USER="whatsapp-phone"

echo "=== Installing whatsapp-phone v${VERSION} (Grandstream HT801 v2) ==="

# 1. Hostname, timezone (Ireland), Wi-Fi regulatory domain (IE)
hostnamectl set-hostname whatsapp-phone || true
timedatectl set-timezone Europe/Dublin || true
if command -v raspi-config >/dev/null 2>&1; then
  raspi-config nonint do_wifi_country IE || true
fi

# 2. System packages (Pi OS Lite 64-bit Trixie / Bookworm)
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip \
  build-essential pkg-config \
  pipewire pipewire-pulse wireplumber pipewire-audio-client-libraries \
  pulseaudio-utils libpulse-dev \
  chromium xvfb fonts-dejavu-core \
  network-manager dnsmasq-base avahi-daemon \
  espeak-ng uhubctl curl ca-certificates

# Only install zram-tools if the OS doesn't already provide zram swap (e.g. Pi OS Trixie rpi-swap)
if ! swapon --show 2>/dev/null | grep -qi zram; then
  apt-get install -y --no-install-recommends zram-tools || true
fi

# 3. Create dedicated non-root appliance user with persistent PipeWire user session
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/${APP_USER}" \
    --shell /usr/sbin/nologin --groups audio "${APP_USER}"
else
  usermod -aG audio "${APP_USER}"
fi
loginctl enable-linger "${APP_USER}" || true

# 4. Persistent state directory (untouched across software updates)
mkdir -p "${STATE_DIR}/chrome-profile"
chown -R "${APP_USER}:${APP_USER}" "${STATE_DIR}"

# 5. Immutable release installation under /opt/whatsapp-phone/releases/<version>
mkdir -p "${INSTALL_ROOT}/releases"
rm -rf "${RELEASE_DIR}"
mkdir -p "${RELEASE_DIR}"
cp -r "${REPO_ROOT}/VERSION" "${REPO_ROOT}/pyproject.toml" "${REPO_ROOT}/README.md" \
      "${REPO_ROOT}/selectors.json" "${REPO_ROOT}/infra.json" "${REPO_ROOT}/src" "${REPO_ROOT}/native" \
      "${REPO_ROOT}/install" "${REPO_ROOT}/scripts" "${RELEASE_DIR}/"
mkdir -p "${RELEASE_DIR}/assets/prompts"
if [[ -d "${REPO_ROOT}/assets/prompts" ]]; then
  cp -r "${REPO_ROOT}/assets/prompts/." "${RELEASE_DIR}/assets/prompts/" || true
fi

echo "Building wp-rtp-bridge (native C G.711 RTP <-> PipeWire audio pump)..."
make -C "${RELEASE_DIR}/native/rtp_bridge"

echo "Generating offline voice prompts..."
python3 "${RELEASE_DIR}/scripts/generate_prompts.py" || true

echo "Creating isolated Python virtualenv..."
python3 -m venv "${RELEASE_DIR}/.venv"
"${RELEASE_DIR}/.venv/bin/pip" install --no-cache-dir --upgrade pip
"${RELEASE_DIR}/.venv/bin/pip" install --no-cache-dir "${RELEASE_DIR}"

chown -R "${APP_USER}:${APP_USER}" "${RELEASE_DIR}"

# Atomic symlink swap to /opt/whatsapp-phone/current
ln -sfn "${RELEASE_DIR}" "${INSTALL_ROOT}/.current.next"
mv -Tf "${INSTALL_ROOT}/.current.next" "${INSTALL_ROOT}/current"

# 6. Install PipeWire, WirePlumber, dnsmasq (AP + ATA), Avahi, Journald, NetworkManager, and Watchdog configs
install -Dm644 "${REPO_ROOT}/install/config/pipewire/51-whatsapp-phone-audio.conf" \
  /etc/pipewire/pipewire.conf.d/51-whatsapp-phone-audio.conf
install -Dm644 "${REPO_ROOT}/install/config/pipewire/51-whatsapp-phone-pulse.conf" \
  /etc/pipewire/pipewire-pulse.conf.d/51-whatsapp-phone-pulse.conf
install -Dm644 "${REPO_ROOT}/install/config/wireplumber/51-whatsapp-phone-audio.conf" \
  /etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-audio.conf
rm -f /etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-bt.conf \
  /etc/wireplumber/bluetooth.lua.d/51-whatsapp-phone-bt.lua
install -Dm644 "${REPO_ROOT}/install/config/dnsmasq/whatsapp-phone-ap.conf" \
  /etc/whatsapp-phone/dnsmasq-ap.conf
install -Dm644 "${REPO_ROOT}/install/config/dnsmasq/whatsapp-phone-ata.conf" \
  /etc/whatsapp-phone/dnsmasq-ata.conf
install -Dm644 "${REPO_ROOT}/install/config/avahi/whatsapp-phone.service" \
  /etc/avahi/services/whatsapp-phone.service

# Publish IPv4 only over mDNS on wlan0 (exclude eth0 ATA subnet so whatsapp-phone.local never resolves to 10.77.0.1)
if [[ -f /etc/avahi/avahi-daemon.conf ]]; then
  sed -i 's/^#*use-ipv6=.*/use-ipv6=no/' /etc/avahi/avahi-daemon.conf
  sed -i 's/^#*publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/' /etc/avahi/avahi-daemon.conf
  if grep -qE '^#*deny-interfaces=' /etc/avahi/avahi-daemon.conf; then
    sed -i 's/^#*deny-interfaces=.*/deny-interfaces=eth0/' /etc/avahi/avahi-daemon.conf
  else
    sed -i '/^\[server\]/a deny-interfaces=eth0' /etc/avahi/avahi-daemon.conf
  fi
fi

install -Dm644 "${REPO_ROOT}/install/config/journald/whatsapp-phone.conf" \
  /etc/systemd/journald.conf.d/whatsapp-phone.conf
install -Dm644 "${REPO_ROOT}/install/config/systemd/watchdog.conf" \
  /etc/systemd/system.conf.d/whatsapp-phone-watchdog.conf
install -Dm644 "${REPO_ROOT}/install/config/networkmanager/50-whatsapp-phone-wifi-powersave.conf" \
  /etc/NetworkManager/conf.d/50-whatsapp-phone-wifi-powersave.conf
if command -v iw >/dev/null 2>&1; then
  iw dev wlan0 set power_save off 2>/dev/null || true
fi

# 7. Configure direct-Ethernet static IPv4 on eth0 for Grandstream HT801 v2 (never default route!)
if command -v nmcli >/dev/null 2>&1; then
  nmcli con delete whatsapp-phone-ata >/dev/null 2>&1 || true
  nmcli con add type ethernet ifname eth0 con-name whatsapp-phone-ata \
    autoconnect yes \
    ipv4.method manual \
    ipv4.addresses 10.77.0.1/24 \
    ipv4.never-default yes \
    ipv6.method disabled || true
  nmcli con modify whatsapp-phone-ata connection.autoconnect-retries 0 || true
  nmcli con up whatsapp-phone-ata >/dev/null 2>&1 || true
fi

# 8. Configure zram compressed RAM swap only when OS hasn't already configured zram
if swapon --show 2>/dev/null | grep -qi zram; then
  echo "Native zram swap already active; skipping zramswap.service."
  systemctl disable --now zramswap.service 2>/dev/null || true
elif [[ -f /etc/default/zramswap ]]; then
  sed -i 's/^#*ALGO=.*/ALGO=lz4/' /etc/default/zramswap
  sed -i 's/^#*PERCENT=.*/PERCENT=50/' /etc/default/zramswap
  systemctl enable --now zramswap.service || true
fi

# 9. Ensure tmpfs on /tmp if not already configured (keeps Chromium cache off SD card)
if ! grep -qE '^tmpfs\s+/tmp\s' /etc/fstab; then
  echo 'tmpfs /tmp tmpfs defaults,noatime,nosuid,size=256m 0 0' >> /etc/fstab
fi

# 10. Install and enable systemd services, timer, and manual update path trigger
for unit in \
  whatsapp-phone-ata-dhcp.service \
  whatsapp-phone-audio.service \
  whatsapp-phone-xvfb.service \
  whatsapp-phone-browser.service \
  whatsapp-phone.service \
  whatsapp-phone-wifi-watchdog.service \
  whatsapp-phone-updater.service \
  whatsapp-phone-updater.timer \
  whatsapp-phone-update-trigger.path; do
  install -Dm644 "${REPO_ROOT}/install/systemd/${unit}" "/etc/systemd/system/${unit}"
done

systemctl daemon-reload
systemctl restart systemd-journald || true
systemctl enable --now avahi-daemon || true
systemctl restart avahi-daemon || true

systemctl enable --now \
  whatsapp-phone-ata-dhcp.service \
  whatsapp-phone-audio.service \
  whatsapp-phone-xvfb.service \
  whatsapp-phone-browser.service \
  whatsapp-phone.service \
  whatsapp-phone-wifi-watchdog.service \
  whatsapp-phone-updater.timer \
  whatsapp-phone-update-trigger.path
systemctl restart \
  whatsapp-phone-ata-dhcp.service \
  whatsapp-phone-audio.service \
  whatsapp-phone-browser.service \
  whatsapp-phone.service \
  whatsapp-phone-wifi-watchdog.service || true

echo ""
echo "=== whatsapp-phone v${VERSION} installed successfully! ==="
echo "Next steps (zero SSH required):"
echo "  1. Plug an Ethernet cable directly from Raspberry Pi eth0 to Grandstream HT801 v2 NET port"
echo "  2. Plug your landline telephone into the HT801 v2 PHONE port and power on the HT801 v2"
echo "  3. Open http://whatsapp-phone.local (or join 'WhatsAppPhone-Setup' Wi-Fi at http://192.168.4.1)"
echo "  4. Verify HT801 v2 shows 'Registered', link WhatsApp, and add speed dials in the Web UI"
echo "  5. Optional remote support: sudo bash ${REPO_ROOT}/install/setup-tailscale.sh"
