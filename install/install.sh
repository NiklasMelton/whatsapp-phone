#!/usr/bin/env bash
# Reproducible, fast, idempotent installer for Raspberry Pi OS Lite (64-bit, Debian 13 Trixie)
# with a directly connected Grandstream HT801 v2 ATA over Ethernet (eth0).
# Run on the Pi as root: sudo bash install/install.sh [--clean] [--upgrade-apt]
set -euo pipefail

CLEAN_INSTALL=0
UPGRADE_APT=0
SKIP_OS_CHECK=0
TARGET_HOSTNAME="whatsapp-phone"
TARGET_TIMEZONE="Europe/Dublin"
TARGET_WIFI_COUNTRY="IE"

usage() {
  cat <<'EOF'
Usage: sudo bash install/install.sh [OPTIONS]

Options:
  --clean                  Wipe and rebuild the release directory, virtualenv, and native binary
  --upgrade-apt            Run apt-get update/install even if all required packages are already installed
  --timezone TZ            System timezone (default: Europe/Dublin)
  --wifi-country CC        2-letter Wi-Fi regulatory domain (default: IE)
  --hostname NAME          Device mDNS hostname (default: whatsapp-phone)
  --skip-os-check          Bypass the Debian 13 (Trixie) arm64 OS check
  -h, --help               Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --clean)
      CLEAN_INSTALL=1
      shift
      ;;
    --upgrade-apt)
      UPGRADE_APT=1
      shift
      ;;
    --skip-os-check)
      SKIP_OS_CHECK=1
      shift
      ;;
    --timezone)
      TARGET_TIMEZONE="$2"
      shift 2
      ;;
    --wifi-country)
      TARGET_WIFI_COUNTRY="$2"
      shift 2
      ;;
    --hostname)
      TARGET_HOSTNAME="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "Please run as root: sudo bash $0" >&2
  exit 1
fi

if [[ "${SKIP_OS_CHECK}" -eq 0 ]]; then
  ARCH="$(uname -m 2>/dev/null || true)"
  OS_CODENAME=""
  if [[ -r /etc/os-release ]]; then
    # shellcheck disable=SC1091
    OS_CODENAME="$(. /etc/os-release && echo "${VERSION_CODENAME:-}")"
  fi
  if [[ "${ARCH}" != "aarch64" || "${OS_CODENAME}" != "trixie" ]]; then
    echo "ERROR: whatsapp-phone requires Raspberry Pi OS Lite (64-bit) — Debian 13 (Trixie)." >&2
    echo "Detected: arch=${ARCH:-unknown}, codename=${OS_CODENAME:-unknown}." >&2
    echo "Flash Raspberry Pi OS Lite (64-bit) Trixie, or pass --skip-os-check to override." >&2
    exit 1
  fi
fi

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="$(tr -d '[:space:]' < "${REPO_ROOT}/VERSION")"
INSTALL_ROOT="/opt/whatsapp-phone"
RELEASE_DIR="${INSTALL_ROOT}/releases/${VERSION}"
STATE_DIR="/var/lib/whatsapp-phone"
PIP_CACHE_DIR="${PIP_CACHE_DIR:-/var/cache/whatsapp-phone/pip}"
APP_USER="whatsapp-phone"

# Granular change flags so repeat installs only restart affected services
APP_CODE_CHANGED=0
AUDIO_CHANGED=0
ATA_DHCP_CHANGED=0
AVAHI_CHANGED=0
JOURNALD_CHANGED=0
BROWSER_CHANGED=0
XVFB_CHANGED=0
DAEMON_CHANGED=0
WATCHDOG_CHANGED=0
UPDATER_TIMER_CHANGED=0
UPDATE_TRIGGER_CHANGED=0
SYSTEMD_RELOAD_NEEDED=0
APT_UPDATED=0

pkg_installed() {
  dpkg-query -W -f='${Status}\n' "$1" 2>/dev/null | grep -qx 'install ok installed'
}

install_file_if_changed() {
  local mode="$1" src="$2" dest="$3"
  if [[ -f "${dest}" ]] && cmp -s "${src}" "${dest}"; then
    return 1
  fi
  install -Dm"${mode}" "${src}" "${dest}"
  return 0
}

chown_if_needed() {
  local owner="$1" group="$2" target="$3"
  # Use chown -h so symlinks (e.g. inside Python venvs) NEVER alter target system binaries!
  find "${target}" \( ! -user "${owner}" -o ! -group "${group}" \) -exec chown -h "${owner}:${group}" {} +
}

echo "=== Installing whatsapp-phone v${VERSION} (Grandstream HT801 v2) ==="

# 1. Hostname, timezone, and Wi-Fi regulatory domain
if [[ "$(hostname 2>/dev/null || true)" != "${TARGET_HOSTNAME}" ]]; then
  hostnamectl set-hostname "${TARGET_HOSTNAME}" || true
fi
if [[ "$(timedatectl show -p Timezone --value 2>/dev/null || true)" != "${TARGET_TIMEZONE}" ]]; then
  timedatectl set-timezone "${TARGET_TIMEZONE}" || true
fi
if command -v raspi-config >/dev/null 2>&1; then
  CURRENT_WIFI_COUNTRY="$(raspi-config nonint get_wifi_country 2>/dev/null || true)"
  if [[ "${CURRENT_WIFI_COUNTRY}" != "${TARGET_WIFI_COUNTRY}" ]]; then
    raspi-config nonint do_wifi_country "${TARGET_WIFI_COUNTRY}" || true
  fi
fi

# 2. System packages (Raspberry Pi OS Lite 64-bit, Debian 13 Trixie)
export DEBIAN_FRONTEND=noninteractive
REQUIRED_PKGS=(
  python3 python3-venv python3-pip
  build-essential pkg-config
  pipewire pipewire-pulse wireplumber pipewire-audio-client-libraries
  pulseaudio-utils libpulse-dev
  chromium xvfb fonts-dejavu-core
  network-manager dnsmasq-base avahi-daemon
  espeak-ng uhubctl curl ca-certificates
)

MISSING_PKGS=()
for pkg in "${REQUIRED_PKGS[@]}"; do
  if ! pkg_installed "${pkg}"; then
    MISSING_PKGS+=("${pkg}")
  fi
done

if [[ "${UPGRADE_APT}" -eq 1 ]]; then
  echo "Refreshing and installing/upgrading system packages (--upgrade-apt)..."
  apt-get update
  APT_UPDATED=1
  apt-get install -y --no-install-recommends "${REQUIRED_PKGS[@]}"
elif [[ "${#MISSING_PKGS[@]}" -gt 0 ]]; then
  echo "Installing missing system packages: ${MISSING_PKGS[*]}"
  apt-get update
  APT_UPDATED=1
  apt-get install -y --no-install-recommends "${MISSING_PKGS[@]}"
else
  echo "All required system packages are already installed; skipping apt."
fi

# Only install zram-tools if the OS doesn't already provide zram swap (e.g. Pi OS Trixie rpi-swap)
if ! swapon --show 2>/dev/null | grep -qi zram; then
  if [[ "${UPGRADE_APT}" -eq 1 ]] || ! pkg_installed zram-tools; then
    if [[ "${APT_UPDATED}" -eq 0 ]]; then
      apt-get update
      APT_UPDATED=1
    fi
    apt-get install -y --no-install-recommends zram-tools || true
  fi
fi

# 3. Create dedicated non-root appliance user with persistent PipeWire user session
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "/home/${APP_USER}" \
    --shell /usr/sbin/nologin --groups audio "${APP_USER}"
elif ! id -nG "${APP_USER}" | tr ' ' '\n' | grep -qx audio; then
  usermod -aG audio "${APP_USER}"
fi
if [[ ! -f "/var/lib/systemd/linger/${APP_USER}" ]]; then
  loginctl enable-linger "${APP_USER}" || true
fi

# 4. Persistent state directory (untouched across software updates)
mkdir -p "${STATE_DIR}/chrome-profile"
chown_if_needed "${APP_USER}" "${APP_USER}" "${STATE_DIR}"

# 5. Release installation under /opt/whatsapp-phone/releases/<version>
mkdir -p "${INSTALL_ROOT}/releases" "${PIP_CACHE_DIR}"

PREV_CURRENT="$(readlink -f "${INSTALL_ROOT}/current" 2>/dev/null || true)"
if [[ "${PREV_CURRENT}" != "${RELEASE_DIR}" ]]; then
  APP_CODE_CHANGED=1
  AUDIO_CHANGED=1
fi

if [[ "${CLEAN_INSTALL}" -eq 1 ]]; then
  echo "Clean install requested; removing existing ${RELEASE_DIR}..."
  rm -rf "${RELEASE_DIR}"
  APP_CODE_CHANGED=1
  AUDIO_CHANGED=1
fi

mkdir -p "${RELEASE_DIR}"

if [[ ! -f "${RELEASE_DIR}/scripts/run_audio_stack.sh" ]] \
   || ! cmp -s "${REPO_ROOT}/scripts/run_audio_stack.sh" "${RELEASE_DIR}/scripts/run_audio_stack.sh"; then
  AUDIO_CHANGED=1
fi

if [[ ! -f "${RELEASE_DIR}/selectors.json" ]] \
   || ! cmp -s "${REPO_ROOT}/selectors.json" "${RELEASE_DIR}/selectors.json"; then
  APP_CODE_CHANGED=1
fi

# Sync source files cleanly while preserving .venv, compiled wp-rtp-bridge, and generated WAV prompts
cp -f "${REPO_ROOT}/VERSION" "${REPO_ROOT}/pyproject.toml" "${REPO_ROOT}/README.md" \
      "${REPO_ROOT}/selectors.json" "${REPO_ROOT}/infra.json" "${RELEASE_DIR}/"
rm -rf "${RELEASE_DIR}/src" "${RELEASE_DIR}/install" "${RELEASE_DIR}/scripts"
cp -a "${REPO_ROOT}/src" "${REPO_ROOT}/install" "${REPO_ROOT}/scripts" "${RELEASE_DIR}/"
find "${RELEASE_DIR}/src" -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true

mkdir -p "${RELEASE_DIR}/assets/prompts"
if [[ -d "${REPO_ROOT}/assets/prompts" ]]; then
  cp -r "${REPO_ROOT}/assets/prompts/." "${RELEASE_DIR}/assets/prompts/" || true
fi

# Build wp-rtp-bridge only if missing or native sources changed
RTP_SRC_HASH="$(python3 - "${REPO_ROOT}/native/rtp_bridge" <<'PY'
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
h = hashlib.sha256()
for p in sorted(root.rglob("*")):
    if p.is_file() and p.name != "wp-rtp-bridge" and not p.name.endswith(".o") and not p.name.startswith("."):
        h.update(str(p.relative_to(root)).encode())
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
print(h.hexdigest())
PY
)"

RTP_BIN="${RELEASE_DIR}/native/rtp_bridge/wp-rtp-bridge"
RTP_STAMP="${RELEASE_DIR}/native/rtp_bridge/.build_hash"
if [[ "${CLEAN_INSTALL}" -eq 0 && -x "${RTP_BIN}" && -f "${RTP_STAMP}" ]] \
   && [[ "$(cat "${RTP_STAMP}")" == "${RTP_SRC_HASH}" ]]; then
  echo "wp-rtp-bridge is up to date; skipping compile."
else
  echo "Building wp-rtp-bridge (native C G.711 RTP <-> PipeWire audio pump)..."
  rm -rf "${RELEASE_DIR}/native"
  cp -a "${REPO_ROOT}/native" "${RELEASE_DIR}/"
  rm -f "${RTP_BIN}"
  make -C "${RELEASE_DIR}/native/rtp_bridge"
  printf '%s\n' "${RTP_SRC_HASH}" > "${RTP_STAMP}"
  APP_CODE_CHANGED=1
fi

echo "Checking offline voice prompts..."
# Preserve bundled high-quality Kokoro WAV prompts; only synthesize missing or modified clips
python3 "${RELEASE_DIR}/scripts/generate_prompts.py" || true

# Fingerprint Python dependencies vs local package source so we only reinstall what changed
VENV_DIR="${RELEASE_DIR}/.venv"
VENV_PYTHON="${VENV_DIR}/bin/python"
VENV_PIP="${VENV_DIR}/bin/pip"
DEPS_STAMP="${VENV_DIR}/.whatsapp-phone-deps.sha256"
CODE_STAMP="${VENV_DIR}/.whatsapp-phone-code.sha256"

DEPS_HASH="$(python3 - "${RELEASE_DIR}/pyproject.toml" <<'PY'
import hashlib, json, sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
payload = {
    "schema": 1,
    "python": f"{sys.version_info.major}.{sys.version_info.minor}",
    "build_requires": data.get("build-system", {}).get("requires", []),
    "dependencies": data.get("project", {}).get("dependencies", []),
}
print(hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest())
PY
)"

CODE_HASH="$(python3 - "${RELEASE_DIR}" <<'PY'
import hashlib, sys
from pathlib import Path
root = Path(sys.argv[1])
h = hashlib.sha256()
for rel in ("VERSION", "pyproject.toml"):
    p = root / rel
    if p.is_file():
        h.update(rel.encode() + b"\0" + p.read_bytes() + b"\0")
src_root = root / "src"
for p in sorted(src_root.rglob("*")):
    if p.is_file() and "__pycache__" not in p.parts and not p.name.endswith((".pyc", ".pyo")):
        h.update(str(p.relative_to(root)).encode() + b"\0" + p.read_bytes() + b"\0")
print(h.hexdigest())
PY
)"

if [[ ! -x "${VENV_PYTHON}" || ! -x "${VENV_PIP}" ]] \
   || ! "${VENV_PYTHON}" -c 'import sys' >/dev/null 2>&1; then
  echo "Creating isolated Python virtualenv..."
  rm -rf "${VENV_DIR}"
  python3 -m venv "${VENV_DIR}"
fi

# Only upgrade pip if the system venv ships an older pip (<22)
if ! "${VENV_PYTHON}" -c 'import pip, sys; sys.exit(0 if int(pip.__version__.split(".")[0]) >= 22 else 1)' 2>/dev/null; then
  echo "Upgrading pip inside virtualenv..."
  PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
    "${VENV_PIP}" install --upgrade pip
fi

if [[ "${CLEAN_INSTALL}" -eq 1 || ! -f "${DEPS_STAMP}" ]] \
   || [[ "$(cat "${DEPS_STAMP}")" != "${DEPS_HASH}" ]] \
   || ! "${VENV_PYTHON}" -c 'import whatsapp_phone' >/dev/null 2>&1; then
  echo "Installing Python dependencies (pip cache: ${PIP_CACHE_DIR})..."
  BUILD_REQS=()
  while IFS= read -r req; do
    [[ -n "${req}" ]] && BUILD_REQS+=("${req}")
  done < <(python3 - "${RELEASE_DIR}/pyproject.toml" <<'PY'
import sys, tomllib
with open(sys.argv[1], "rb") as f:
    data = tomllib.load(f)
for req in data.get("build-system", {}).get("requires", ["setuptools>=77.0"]):
    print(req)
PY
)
  if [[ "${#BUILD_REQS[@]}" -gt 0 ]]; then
    PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
      "${VENV_PIP}" install "${BUILD_REQS[@]}"
    PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
      "${VENV_PIP}" install --no-build-isolation "${RELEASE_DIR}"
  else
    PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
      "${VENV_PIP}" install "${RELEASE_DIR}"
  fi
  printf '%s\n' "${DEPS_HASH}" > "${DEPS_STAMP}"
  printf '%s\n' "${CODE_HASH}" > "${CODE_STAMP}"
  APP_CODE_CHANGED=1
elif [[ ! -f "${CODE_STAMP}" ]] || [[ "$(cat "${CODE_STAMP}")" != "${CODE_HASH}" ]]; then
  echo "Python dependencies unchanged; reinstalling local whatsapp-phone package only..."
  if ! PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
      "${VENV_PIP}" install --no-deps --no-build-isolation "${RELEASE_DIR}"; then
    PIP_CACHE_DIR="${PIP_CACHE_DIR}" PIP_DISABLE_PIP_VERSION_CHECK=1 \
      "${VENV_PIP}" install --no-deps "${RELEASE_DIR}"
  fi
  printf '%s\n' "${CODE_HASH}" > "${CODE_STAMP}"
  APP_CODE_CHANGED=1
else
  echo "Python virtualenv and package are up to date; skipping pip install."
fi

# Keep immutable release code & .venv root-owned (readable/executable by whatsapp-phone)
# because root services (updater & wifi-watchdog) execute from /opt/whatsapp-phone/current.
chown_if_needed root root "${RELEASE_DIR}"
chmod -R a+rX "${RELEASE_DIR}"

# Atomic symlink swap to /opt/whatsapp-phone/current
if [[ "${PREV_CURRENT}" != "${RELEASE_DIR}" ]]; then
  ln -sfn "${RELEASE_DIR}" "${INSTALL_ROOT}/.current.next"
  mv -Tf "${INSTALL_ROOT}/.current.next" "${INSTALL_ROOT}/current"
fi

# 6. Install PipeWire, WirePlumber, Chromium policy, dnsmasq (AP + ATA), Avahi, Journald, NetworkManager, and Watchdog configs
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/chromium/policies/managed/whatsapp-phone.json" \
  /etc/chromium/policies/managed/whatsapp-phone.json; then
  BROWSER_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/pipewire/51-whatsapp-phone-audio.conf" \
  /etc/pipewire/pipewire.conf.d/51-whatsapp-phone-audio.conf; then
  AUDIO_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/pipewire/51-whatsapp-phone-pulse.conf" \
  /etc/pipewire/pipewire-pulse.conf.d/51-whatsapp-phone-pulse.conf; then
  AUDIO_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/wireplumber/51-whatsapp-phone-audio.conf" \
  /etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-audio.conf; then
  AUDIO_CHANGED=1
fi
if [[ -e /etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-bt.conf \
   || -e /etc/wireplumber/bluetooth.lua.d/51-whatsapp-phone-bt.lua ]]; then
  rm -f /etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-bt.conf \
    /etc/wireplumber/bluetooth.lua.d/51-whatsapp-phone-bt.lua
  AUDIO_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/dnsmasq/whatsapp-phone-ap.conf" \
  /etc/whatsapp-phone/dnsmasq-ap.conf; then
  DAEMON_CHANGED=1
  WATCHDOG_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/dnsmasq/whatsapp-phone-ata.conf" \
  /etc/whatsapp-phone/dnsmasq-ata.conf; then
  ATA_DHCP_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/avahi/whatsapp-phone.service" \
  /etc/avahi/services/whatsapp-phone.service; then
  AVAHI_CHANGED=1
fi

# Publish IPv4 only over mDNS on wlan0 (exclude eth0 ATA subnet so whatsapp-phone.local never resolves to 10.77.0.1)
if [[ -f /etc/avahi/avahi-daemon.conf ]]; then
  AVAHI_TMP="$(mktemp)"
  cp /etc/avahi/avahi-daemon.conf "${AVAHI_TMP}"
  sed -i 's/^#*use-ipv6=.*/use-ipv6=no/' "${AVAHI_TMP}"
  sed -i 's/^#*publish-aaaa-on-ipv4=.*/publish-aaaa-on-ipv4=no/' "${AVAHI_TMP}"
  if grep -qE '^#*deny-interfaces=' "${AVAHI_TMP}"; then
    sed -i 's/^#*deny-interfaces=.*/deny-interfaces=eth0/' "${AVAHI_TMP}"
  else
    sed -i '/^\[server\]/a deny-interfaces=eth0' "${AVAHI_TMP}"
  fi
  if install_file_if_changed 644 "${AVAHI_TMP}" /etc/avahi/avahi-daemon.conf; then
    AVAHI_CHANGED=1
  fi
  rm -f "${AVAHI_TMP}"
fi

if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/journald/whatsapp-phone.conf" \
  /etc/systemd/journald.conf.d/whatsapp-phone.conf; then
  JOURNALD_CHANGED=1
fi
if install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/systemd/watchdog.conf" \
  /etc/systemd/system.conf.d/whatsapp-phone-watchdog.conf; then
  SYSTEMD_RELOAD_NEEDED=1
fi
install_file_if_changed 644 \
  "${REPO_ROOT}/install/config/networkmanager/50-whatsapp-phone-wifi-powersave.conf" \
  /etc/NetworkManager/conf.d/50-whatsapp-phone-wifi-powersave.conf || true
if command -v iw >/dev/null 2>&1; then
  if iw dev wlan0 get power_save 2>/dev/null | grep -qi 'on'; then
    iw dev wlan0 set power_save off 2>/dev/null || true
  fi
fi

# 7. Configure direct-Ethernet static IPv4 on eth0 for Grandstream HT801 v2 (never default route!)
if command -v nmcli >/dev/null 2>&1; then
  ATA_CON_OK=0
  if nmcli -t -f NAME con show 2>/dev/null | grep -qx 'whatsapp-phone-ata'; then
    CUR_IFACE="$(nmcli -g connection.interface-name con show whatsapp-phone-ata 2>/dev/null || true)"
    CUR_METHOD="$(nmcli -g ipv4.method con show whatsapp-phone-ata 2>/dev/null || true)"
    CUR_ADDR="$(nmcli -g ipv4.addresses con show whatsapp-phone-ata 2>/dev/null || true)"
    CUR_NEVER_DEF="$(nmcli -g ipv4.never-default con show whatsapp-phone-ata 2>/dev/null || true)"
    CUR_IPV6="$(nmcli -g ipv6.method con show whatsapp-phone-ata 2>/dev/null || true)"
    if [[ "${CUR_IFACE}" == "eth0" \
       && "${CUR_METHOD}" == "manual" \
       && "${CUR_ADDR}" == "10.77.0.1/24" \
       && "${CUR_NEVER_DEF}" == "yes" \
       && "${CUR_IPV6}" == "disabled" ]]; then
      ATA_CON_OK=1
    fi
  fi

  if [[ "${ATA_CON_OK}" -eq 1 ]]; then
    if ! nmcli -t -f NAME con show --active 2>/dev/null | grep -qx 'whatsapp-phone-ata'; then
      nmcli con up whatsapp-phone-ata >/dev/null 2>&1 || true
    fi
  else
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
fi

# 8. Configure zram compressed RAM swap only when OS hasn't already configured native zram (e.g. rpi-swap)
if swapon --show 2>/dev/null | grep -qi zram && ! systemctl is-active --quiet zramswap.service 2>/dev/null; then
  echo "Native OS zram swap already active; skipping zramswap.service."
  if systemctl is-enabled --quiet zramswap.service 2>/dev/null; then
    systemctl disable --now zramswap.service 2>/dev/null || true
  fi
elif [[ -f /etc/default/zramswap ]]; then
  ZRAM_TMP="$(mktemp)"
  cp /etc/default/zramswap "${ZRAM_TMP}"
  sed -i 's/^#*ALGO=.*/ALGO=lz4/' "${ZRAM_TMP}"
  sed -i 's/^#*PERCENT=.*/PERCENT=50/' "${ZRAM_TMP}"
  ZRAM_CHANGED=0
  if install_file_if_changed 644 "${ZRAM_TMP}" /etc/default/zramswap; then
    ZRAM_CHANGED=1
  fi
  rm -f "${ZRAM_TMP}"
  if ! systemctl is-enabled --quiet zramswap.service 2>/dev/null \
     || ! systemctl is-active --quiet zramswap.service 2>/dev/null; then
    systemctl enable --now zramswap.service || true
  elif [[ "${ZRAM_CHANGED}" -eq 1 ]]; then
    systemctl restart zramswap.service || true
  fi
fi

# 9. Ensure tmpfs on /tmp if not already configured (keeps Chromium cache off SD card)
if ! grep -qE '^tmpfs\s+/tmp\s' /etc/fstab; then
  echo 'tmpfs /tmp tmpfs defaults,noatime,nosuid,size=256m 0 0' >> /etc/fstab
fi

# 10. Install and selectively enable/restart systemd services, timer, and manual update path trigger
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
  if install_file_if_changed 644 "${REPO_ROOT}/install/systemd/${unit}" "/etc/systemd/system/${unit}"; then
    SYSTEMD_RELOAD_NEEDED=1
    case "${unit}" in
      whatsapp-phone-ata-dhcp.service) ATA_DHCP_CHANGED=1 ;;
      whatsapp-phone-audio.service) AUDIO_CHANGED=1 ;;
      whatsapp-phone-xvfb.service) XVFB_CHANGED=1 ;;
      whatsapp-phone-browser.service) BROWSER_CHANGED=1 ;;
      whatsapp-phone.service) DAEMON_CHANGED=1 ;;
      whatsapp-phone-wifi-watchdog.service) WATCHDOG_CHANGED=1 ;;
      whatsapp-phone-updater.timer) UPDATER_TIMER_CHANGED=1 ;;
      whatsapp-phone-update-trigger.path) UPDATE_TRIGGER_CHANGED=1 ;;
    esac
  fi
done

if [[ "${SYSTEMD_RELOAD_NEEDED}" -eq 1 ]]; then
  systemctl daemon-reload
fi

if [[ "${JOURNALD_CHANGED}" -eq 1 ]]; then
  systemctl restart systemd-journald || true
fi

if ! systemctl is-enabled --quiet avahi-daemon 2>/dev/null \
   || ! systemctl is-active --quiet avahi-daemon 2>/dev/null; then
  systemctl enable --now avahi-daemon || true
elif [[ "${AVAHI_CHANGED}" -eq 1 ]]; then
  systemctl restart avahi-daemon || true
fi

ENABLED_UNITS=(
  whatsapp-phone-ata-dhcp.service
  whatsapp-phone-audio.service
  whatsapp-phone-xvfb.service
  whatsapp-phone-browser.service
  whatsapp-phone.service
  whatsapp-phone-wifi-watchdog.service
  whatsapp-phone-updater.timer
  whatsapp-phone-update-trigger.path
)

UNITS_TO_ENABLE=()
for unit in "${ENABLED_UNITS[@]}"; do
  if ! systemctl is-enabled --quiet "${unit}" 2>/dev/null; then
    UNITS_TO_ENABLE+=("${unit}")
  fi
done
if [[ "${#UNITS_TO_ENABLE[@]}" -gt 0 ]]; then
  systemctl enable "${UNITS_TO_ENABLE[@]}"
fi

if [[ "${CLEAN_INSTALL}" -eq 1 ]]; then
  ATA_DHCP_CHANGED=1
  AUDIO_CHANGED=1
  BROWSER_CHANGED=1
  DAEMON_CHANGED=1
  WATCHDOG_CHANGED=1
fi

if [[ "${APP_CODE_CHANGED}" -eq 1 ]]; then
  DAEMON_CHANGED=1
  WATCHDOG_CHANGED=1
fi
if [[ "${AUDIO_CHANGED}" -eq 1 ]]; then
  BROWSER_CHANGED=1
  DAEMON_CHANGED=1
fi
if [[ "${XVFB_CHANGED}" -eq 1 ]]; then
  BROWSER_CHANGED=1
fi

SERVICES_TO_RESTART=()
[[ "${ATA_DHCP_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-ata-dhcp.service)
[[ "${AUDIO_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-audio.service)
[[ "${XVFB_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-xvfb.service)
[[ "${BROWSER_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-browser.service)
[[ "${DAEMON_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone.service)
[[ "${WATCHDOG_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-wifi-watchdog.service)
[[ "${UPDATER_TIMER_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-updater.timer)
[[ "${UPDATE_TRIGGER_CHANGED}" -eq 1 ]] && SERVICES_TO_RESTART+=(whatsapp-phone-update-trigger.path)

if [[ "${#SERVICES_TO_RESTART[@]}" -gt 0 ]]; then
  echo "Restarting updated services: ${SERVICES_TO_RESTART[*]}"
  systemctl restart "${SERVICES_TO_RESTART[@]}" || true
fi

UNITS_TO_START=()
for unit in "${ENABLED_UNITS[@]}"; do
  if ! systemctl is-active --quiet "${unit}" 2>/dev/null; then
    UNITS_TO_START+=("${unit}")
  fi
done
if [[ "${#UNITS_TO_START[@]}" -gt 0 ]]; then
  echo "Starting inactive units: ${UNITS_TO_START[*]}"
  systemctl start "${UNITS_TO_START[@]}" || true
fi

if [[ "${#SERVICES_TO_RESTART[@]}" -eq 0 && "${#UNITS_TO_START[@]}" -eq 0 ]]; then
  echo "All services already up to date and running; no restarts needed."
fi

FAILED_UNITS=()
for unit in "${ENABLED_UNITS[@]}"; do
  if ! systemctl is-active --quiet "${unit}" 2>/dev/null; then
    FAILED_UNITS+=("${unit}")
  fi
done
if [[ "${#FAILED_UNITS[@]}" -gt 0 ]]; then
  echo "" >&2
  echo "WARNING: The following units are not active after installation: ${FAILED_UNITS[*]}" >&2
  echo "Inspect logs with: journalctl -u <unit> -n 50 --no-pager" >&2
  exit 1
fi

echo ""
echo "=== whatsapp-phone v${VERSION} installed successfully! ==="
echo "Next steps (zero SSH required):"
echo "  1. Plug an Ethernet cable directly from Raspberry Pi eth0 to Grandstream HT801 v2 NET port"
echo "  2. Plug your landline telephone into the HT801 v2 PHONE port and power on the HT801 v2"
echo "  3. Open http://whatsapp-phone.local (or join 'WhatsAppPhone-Setup' Wi-Fi at http://192.168.4.1)"
echo "  4. Verify HT801 v2 shows 'Registered', link WhatsApp, and add speed dials in the Web UI"
echo "  5. Optional remote support: sudo bash ${REPO_ROOT}/install/setup-tailscale.sh"
