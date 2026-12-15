# `whatsapp-phone`

Turnkey, appliance-grade standalone Linux software stack for a **Raspberry Pi 4 Model B (4 GB RAM, 32 GB microSD)** that turns a regular landline telephone plugged into a **Cell2Jack Bluetooth phone adapter** into a reliable 24/7 **WhatsApp Voice Phone**.

## Recommended Operating System

**Raspberry Pi OS Lite (64-bit) — Debian 13 (Trixie)**
- **Why Trixie (64-bit) over Bookworm:** Long-term Chromium WebRTC & security support (WhatsApp Web aggressively deprecates older Chromium builds), modern PipeWire 1.4 + WirePlumber 0.5 (SPA-JSON configs), BlueZ 5.79+, NetworkManager by default, and Python 3.13.
- **Why Lite (headless):** Zero desktop bloat, lower RAM footprint for Chromium WebRTC (paired with `zram` swap), and deterministic `Xvfb` virtual display.

## Architecture Summary

- **Bluetooth HFP Audio Gateway (`hfp/` + `native/sco_bridge/`):**
  - Owns BlueZ `Profile1` (`0x111F`) directly (WirePlumber HFP AG disabled — zero profile conflicts).
  - Full HFP 1.7 AT command control (`ATD`, `AT+BLDN`, `ATA`, `AT+CHUP`, `AT+VTS`, `+CIEV`, `RING`, `+CLIP`).
  - Permanent PipeWire virtual nodes (`whatsapp_handset_sink` / `whatsapp_handset_source`) ensure Chromium WebRTC never loses its audio device when Cell2Jack power-cycles.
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

## Legacy Prototype

The earlier macOS Swift prototype is archived under [`legacy/macos-prototype/`](legacy/macos-prototype/).
