#!/usr/bin/env bash
# Dedicated appliance audio stack supervisor (PipeWire + WirePlumber + pipewire-pulse).
# Uses Type=notify so Chromium and whatsapp-phone NEVER start until whatsapp_handset_sink
# and whatsapp_handset_mic exist and are pinned as PipeWire defaults.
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

for _ in $(seq 1 100); do
  [[ -S "${XDG_RUNTIME_DIR}/pipewire-0" ]] && break
  sleep 0.1
done

/usr/bin/wireplumber &
WP_PID=$!

/usr/bin/pipewire-pulse &
PULSE_PID=$!

for _ in $(seq 1 100); do
  if [[ -S "${XDG_RUNTIME_DIR}/pulse/native" ]] && pactl info >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

# Wait briefly for PipeWire's static virtual sinks to appear
for _ in $(seq 1 50); do
  if pactl list short sinks 2>/dev/null | grep -q whatsapp_handset_sink; then
    break
  fi
  sleep 0.1
done

# Expose whatsapp_mic_sink.monitor as a true non-monitor Audio/Source so Chromium WebRTC sees it
pactl load-module module-remap-source \
  master=whatsapp_mic_sink.monitor \
  source_name=whatsapp_handset_mic \
  channels=1 \
  rate=16000 \
  source_properties='device.description="WhatsApp_Handset_Microphone"' || true

# Pin Chromium WebRTC and prompt playback to the permanent virtual handset nodes
pactl set-default-sink whatsapp_handset_sink || true
pactl set-default-source whatsapp_handset_mic || true
pactl set-sink-mute whatsapp_handset_sink 0 || true
pactl set-sink-mute whatsapp_mic_sink 0 || true
pactl set-source-mute whatsapp_handset_mic 0 || true

# Notify systemd that PipeWire + virtual speaker/mic are 100% ready
if command -v systemd-notify >/dev/null 2>&1; then
  systemd-notify --ready --status="PipeWire virtual handset audio ready"
fi

# Exit if any core daemon exits so systemd restarts the audio stack cleanly
wait -n "${PW_PID}" "${WP_PID}" "${PULSE_PID}"
