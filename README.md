# `whatsapp-phone`

Turnkey, appliance-grade standalone Linux software stack for a **Raspberry Pi 4 Model B (4 GB RAM, 32 GB microSD)** that turns a regular landline telephone plugged into a **Grandstream HT801 v2 Analog Telephone Adapter (ATA)** (connected directly to the Pi via Ethernet) into a reliable 24/7 **WhatsApp Voice Phone**.

## Hardware Wiring

```text
[Home Wi-Fi Router] ~~~ (wlan0) ~~~ [Raspberry Pi 4] --- (eth0 direct Ethernet) --- [Grandstream HT801 v2 (NET)] --- (PHONE RJ11) --- [Landline Telephone]
```

- **Raspberry Pi `wlan0`**: Connects to home Wi-Fi for internet access and serves the local Admin Web UI at `http://whatsapp-phone.local` (or `WhatsAppPhone-Setup` captive portal at `192.168.4.1`).
- **Raspberry Pi `eth0`**: Dedicated point-to-point static link (`10.77.0.1/24`, `ipv4.never-default=yes`) running a dedicated DHCP server (`whatsapp-phone-ata-dhcp.service`) with DHCP Option 66 & 160 auto-provisioning (`http://10.77.0.1/provision`).
- **Grandstream HT801 v2**: Factory-default unit gets a `10.77.0.x` IP automatically, fetches `cfg.xml` from the Pi, registers over SIP UDP port `5060`, and drives the analog landline telephone (dial tone, DTMF, 45–90 Vrms ring voltage, FSK Caller ID, and full-duplex G.711 audio).

## Recommended Operating System

**Raspberry Pi OS Lite (64-bit) — Debian 13 (Trixie)**
- **Why Trixie (64-bit) over Bookworm:** Long-term Chromium WebRTC & security support (WhatsApp Web aggressively deprecates older Chromium builds), modern PipeWire 1.4 + WirePlumber 0.5, NetworkManager by default, and Python 3.13.
- **Why Lite (headless):** Zero desktop bloat, lower RAM footprint for Chromium WebRTC (paired with `zram` swap), and deterministic `Xvfb` virtual display.

## Architecture Summary

- **Grandstream HT801 v2 SIP/RTP Gateway (`ata/` + `native/rtp_bridge/`):**
  - Lightweight built-in RFC 3261 UDP SIP server + B2BUA (`GrandstreamSIPGateway`) with MD5 Digest auth, `OPTIONS` keepalives, early-media `183 Session Progress` (so WhatsApp Web's own ringback tone plays in the handset), full Caller ID (`From` + `P-Asserted-Identity`), and `Test Ring` support.
  - Zero-touch XML auto-provisioning (`/provision/cfg.xml` and `/provision/cfg<MAC>.xml`) delivered automatically via DHCP Option 66 & 160 over `eth0`.
  - Native C `wp-rtp-bridge` pumps low-latency G.711 (`PCMA` / `PCMU`, 8 kHz, 20 ms frames) RTP audio and RFC 4733 DTMF directly between the HT801 v2 and permanent PipeWire virtual nodes (`whatsapp_handset_sink` / `whatsapp_handset_mic`), so Chromium WebRTC never loses its audio device when the ATA reboots.
- **WhatsApp Web Controller (`whatsapp/`):**
  - Headless Chromium (`Xvfb`) controlled semantically via Playwright/CDP with externalized [`selectors.json`](selectors.json).
  - Supports both **8-character phone-number pairing code** and **live QR code** linking.
- **Zero-SSH Wi-Fi Provisioning & Local Admin UI (`wifi/` + `web/`):**
  - Passwordless mobile-first UI at `http://whatsapp-phone.local` (port 80) or `WhatsAppPhone-Setup` captive portal (`192.168.4.1`) with automatic rollback to AP mode if Wi-Fi credentials fail.
- **Atomic Auto-Updater (`updater/` + `infra.json`):**
  - Pulls GitHub Releases from `Niklasmelton/whatsapp-phone`, verifies SHA-256, never updates mid-call, applies declarative Chromium/system package updates via [`infra.json`](infra.json), swaps `/opt/whatsapp-phone/current` atomically, and auto-rolls back + blocklists broken releases on health-check failure.
- **WhatsApp Web UI Change Detection:**
  - Externalized [`selectors.json`](selectors.json) with hot-reloadable on-device override (`selectors_override.json`) inside the collapsed **Advanced Configuration** Web UI drawer.
  - Nightly GitHub Actions canary ([`.github/workflows/whatsapp-canary.yml`](.github/workflows/whatsapp-canary.yml)) verifies live `web.whatsapp.com` login/QR/phone-linking selectors daily, plus an optional authenticated burner-account check (`WHATSAPP_CANARY_PROFILE_B64` & `WHATSAPP_CANARY_TEST_PHONE` repository secrets, skipped automatically if unset).

## Running Tests Locally (macOS / Linux CI)

```bash
pytest
mypy src
```
