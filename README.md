# `whatsapp-phone`

Turnkey, appliance-grade standalone Linux software stack for a **Raspberry Pi 4 Model B (4 GB RAM, 32 GB microSD)** that turns a regular landline telephone plugged into a **Grandstream HT801 v2 Analog Telephone Adapter (ATA)** (connected directly to the Pi via Ethernet) into a reliable 24/7 **WhatsApp Voice Phone**.

> **Emergency Calling Notice:** This device places voice calls over WhatsApp only and **cannot dial emergency services (`911`, `112`, `999`)**. Always keep a mobile phone or standard telephone line available for emergencies.

## Hardware Wiring

```text
[Home Wi-Fi Router] ~~~ (wlan0) ~~~ [Raspberry Pi 4] --- (eth0 direct Ethernet) --- [Grandstream HT801 v2 (NET)] --- (PHONE RJ11) --- [Landline Telephone]
```

- **Raspberry Pi `wlan0`**: Connects to home Wi-Fi for internet access and serves the local Admin Web UI at `http://whatsapp-phone.local` (or `WhatsAppPhone-Setup` captive portal at `192.168.4.1`).
- **Raspberry Pi `eth0`**: Dedicated point-to-point static link (`10.77.0.1/24`, `ipv4.never-default=yes`) running a dedicated DHCP server (`whatsapp-phone-ata-dhcp.service`) with DHCP Option 66 & 160 auto-provisioning (`http://10.77.0.1/provision`).
- **Grandstream HT801 v2**: Factory-default unit gets a `10.77.0.x` IP automatically, fetches `cfg.xml` from the Pi, registers over SIP UDP port `5060`, and drives the analog landline telephone (dial tone, DTMF, 45–90 Vrms ring voltage, FSK Caller ID, and full-duplex G.711 audio).

## Supported Operating System

**Raspberry Pi OS Lite (64-bit) — Debian 13 (Trixie) only**
- **Why Trixie (64-bit):** Long-term Chromium WebRTC & security support (WhatsApp Web aggressively deprecates older Chromium builds), PipeWire 1.4 + WirePlumber 0.5, NetworkManager by default, and Python 3.13.
- **Why Lite (headless):** Zero desktop bloat, lower RAM footprint for Chromium WebRTC (paired with `zram` swap), and deterministic `Xvfb` virtual display.

## Quick Start & Installation

1. **Flash the SD card** with **Raspberry Pi OS Lite (64-bit) — Debian 13 (Trixie)** using Raspberry Pi Imager. Configure initial Wi-Fi and SSH so you can run the one-time installer.
2. **SSH into the Pi, clone the repository, and run the installer:**
   ```bash
   git clone https://github.com/Niklasmelton/whatsapp-phone.git
   cd whatsapp-phone
   sudo bash install/install.sh --timezone Europe/Dublin --wifi-country IE
   ```
   *(Replace `--timezone` and `--wifi-country` with your local timezone and 2-letter regulatory country code if outside Ireland.)*
3. **Wire the phone hardware:**
   - Connect an Ethernet cable directly between the Raspberry Pi's Ethernet port (`eth0`) and the Grandstream HT801 v2 **NET** port.
   - Plug your analog landline telephone into the HT801 v2 **PHONE** port and power on the HT801 v2 (wait ~30 seconds for DHCP + XML auto-provisioning).
4. **Configure via the local Web UI (zero SSH required after install):**
   - Open `http://whatsapp-phone.local` from a phone or laptop on the same Wi-Fi (or join the `WhatsAppPhone-Setup` hotspot and open `http://192.168.4.1`).
   - Confirm **Grandstream HT801 v2** shows **Registered** and click **Test Ring Handset**.
   - Link your WhatsApp account using the **8-Character Phone Code** or **Live QR Code** tab.
   - Add Speed Dial shortcuts (e.g. `1` → family member) and adjust handset ear/mic volume.
5. **Optional — Enable remote maintenance via Tailscale:**
   ```bash
   sudo bash install/setup-tailscale.sh
   sudo tailscale up --hostname=whatsapp-phone --ssh
   ```

## Handset Service Codes & Everyday Use

- **Speed Dial:** Pick up the handset and dial `1#` (instant) or `1` (waits 4s).
- **Direct Dialing:** Dial local US/UK/IE numbers directly when Smart Dialing is enabled (for `+1`/`+44`/`+353` default country codes), or use `00` / `011` for international calls.
- **`*0#`**: Speaks Wi-Fi/WhatsApp readiness and current IP address into the handset.
- **`**999#`**: Starts the `WhatsAppPhone-Setup` Wi-Fi setup hotspot.

## Troubleshooting & Diagnostics

- **On-device diagnostic script:** `sudo bash /opt/whatsapp-phone/current/scripts/verify_pi_ht801.sh`
- **Web UI diagnostics:** Click **Download Diagnostics** for a sanitized ZIP containing status, config, updater state, and filtered `journalctl` logs (with secrets excluded).
- **Power-outage recovery:** If the home router takes longer than the Pi to boot after a power cut, the watchdog retries saved home Wi-Fi automatically every 3 minutes whenever no setup client is connected to the hotspot.
- **Factory-resetting a previously configured HT801 v2:** Pick up the handset, dial `***`, then `99`, then enter the encoded MAC address when prompted—or configure the HT801 v2 manually using the values shown in the Web UI.

## Architecture Summary

- **Grandstream HT801 v2 SIP/RTP Gateway (`ata/` + `native/rtp_bridge/`):**
  - Lightweight built-in RFC 3261 UDP SIP server + B2BUA (`GrandstreamSIPGateway`) scoped to the direct-Ethernet ATA subnet, with MD5 Digest auth, `OPTIONS` keepalives, early-media `183 Session Progress`, full Caller ID (`From` + `P-Asserted-Identity`), and `Test Ring` support.
  - Zero-touch XML auto-provisioning (`/provision/cfg.xml` and `/provision/cfg<MAC>.xml`) served exclusively to the direct-Ethernet ATA subnet via DHCP Option 66 & 160 over `eth0`.
  - Native C `wp-rtp-bridge` pumps low-latency G.711 (`PCMA` / `PCMU`, 8 kHz, 20 ms frames) RTP audio and RFC 4733 DTMF directly between the HT801 v2 and permanent PipeWire virtual nodes (`whatsapp_handset_sink` / `whatsapp_handset_mic`).
- **WhatsApp Web Controller (`whatsapp/`):**
  - Headless Chromium (`Xvfb`) with camera capture disabled via Chromium managed policy, controlled via Playwright/CDP with externalized [`selectors.json`](selectors.json).
  - Supports both **8-character phone-number pairing code** and **live QR code** linking.
- **Zero-SSH Wi-Fi Provisioning & Local Admin UI (`wifi/` + `web/`):**
  - Mobile-first UI at `http://whatsapp-phone.local` (port 80) or `WhatsAppPhone-Setup` captive portal (`192.168.4.1`) backed by a root Unix-domain control socket, server-side AP route allowlist, and automatic rollback on bad Wi-Fi credentials.
- **Atomic Auto-Updater (`updater/` + `infra.json`):**
  - Pulls GitHub Releases from `Niklasmelton/whatsapp-phone` (pinned), verifies SHA-256, never updates mid-call, uses a TTL-bounded maintenance lease and crash-loop-aware recovery gate, swaps `/opt/whatsapp-phone/current` atomically, syncs systemd units and restarts `wifi-watchdog`, and auto-rolls back + blocklists broken releases on health-check failure. Rolling `apt` upgrades are decoupled from app releases by default.
- **WhatsApp Web UI Change Detection:**
  - Externalized [`selectors.json`](selectors.json) with versioned, hot-reloadable on-device override (`selectors_override.json`) inside the collapsed **Advanced Configuration** Web UI drawer.
  - Nightly GitHub Actions canary ([`.github/workflows/whatsapp-canary.yml`](.github/workflows/whatsapp-canary.yml)) verifies live `web.whatsapp.com` login/QR/phone-linking selectors daily.

## Running Tests Locally (macOS / Linux CI)

```bash
pytest
mypy src
ruff check src tests
```
