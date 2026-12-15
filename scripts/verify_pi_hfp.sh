#!/usr/bin/env bash
# Quick Pi 4 + Cell2Jack hardware verification helper (Milestone 2 check).
set -euo pipefail

echo "=== 1. PipeWire virtual handset nodes ==="
sudo -u whatsapp-phone XDG_RUNTIME_DIR=/run/whatsapp-phone-audio PULSE_SERVER=unix:/run/whatsapp-phone-audio/pulse/native pactl list short sinks | grep whatsapp_handset || echo "MISSING whatsapp_handset_sink"
sudo -u whatsapp-phone XDG_RUNTIME_DIR=/run/whatsapp-phone-audio PULSE_SERVER=unix:/run/whatsapp-phone-audio/pulse/native pactl list short sources | grep whatsapp_handset_mic || echo "MISSING whatsapp_handset_mic"

echo "=== 2. Bluetooth paired Cell2Jack devices ==="
bluetoothctl devices Paired | grep -i Cell2Jack || echo "No paired Cell2Jack found"

echo "=== 3. Active whatsapp-phone services ==="
systemctl is-active \
  whatsapp-phone-audio.service \
  whatsapp-phone-xvfb.service \
  whatsapp-phone-browser.service \
  whatsapp-phone.service \
  whatsapp-phone-wifi-watchdog.service || true

echo "=== 4. Local health API ==="
curl -fsS http://127.0.0.1/api/health || echo "Health endpoint unreachable"
echo ""
