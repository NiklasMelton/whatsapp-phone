#!/usr/bin/env bash
# Dedicated appliance audio stack supervisor (PipeWire + WirePlumber + pipewire-pulse).
# Runs under whatsapp-phone-audio.service with XDG_RUNTIME_DIR=/run/whatsapp-phone-audio
# so headless system users never depend on loginctl linger or PAM user sessions.
set -euo pipefail

export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/whatsapp-phone-audio}"
export PIPEWIRE_RUNTIME_DIR="${XDG_RUNTIME_DIR}"
export PULSE_SERVER="unix:${XDG_RUNTIME_DIR}/pulse/native"

mkdir -p "${XDG_RUNTIME_DIR}"
chmod 700 "${XDG_RUNTIME_DIR}"

cleanup() {
  kill 0 2>/dev/null || true
}
trap cleanup EXIT INT TERM

/usr/bin/pipewire &
PW_PID=$!

for _ in $(seq 1 50); do
  [[ -S "${XDG_RUNTIME_DIR}/pipewire-0" ]] && break
  sleep 0.1
done

/usr/bin/wireplumber &
WP_PID=$!

/usr/bin/pipewire-pulse &
PULSE_PID=$!

for _ in $(seq 1 50); do
  [[ -S "${XDG_RUNTIME_DIR}/pulse/native" ]] && break
  sleep 0.1
done

# Expose whatsapp_mic_sink.monitor as a true non-monitor Audio/Source so Chromium WebRTC sees it
pactl load-module module-remap-source \
  master=whatsapp_mic_sink.monitor \
  source_name=whatsapp_handset_mic \
  source_properties='device.description="WhatsApp_Handset_Microphone"' || true

# Pin Chromium WebRTC and prompt playback to the permanent virtual handset nodes
pactl set-default-sink whatsapp_handset_sink || true
pactl set-default-source whatsapp_handset_mic || true

# Exit if any core daemon exits so systemd restarts the audio stack cleanly
wait -n "${PW_PID}" "${WP_PID}" "${PULSE_PID}"
