# Offline Voice Prompts

Pre-recorded 16 kHz mono 16-bit PCM WAV prompts played into the landline handset
over RTP (Grandstream HT801 v2) when WhatsApp isn't linked, a number isn't on
WhatsApp, Wi-Fi is offline, or when the user dials `*0#` (status/IP readout) or
`**999#` (Wi-Fi setup hotspot).

## Voice & Generation

The bundled `.wav` clips are pre-generated offline using **Kokoro-82M**
(`kokoro-onnx`) with British female voice **`bf_emma`**:

- **Sad / apologetic tone** (softer prosody & slower cadence): error prompts
  (`whatsapp_not_linked`, `number_not_on_whatsapp`, `no_internet`,
  `call_failed`, `invalid_number`, `emergency_not_supported`).
- **Neutral tone** (clear, poised cadence): informational & call-progress prompts
  (`ready`, `wifi_setup_started`, `connecting`, `answering_video_call`) and IP
  address digit clips (`digits/0`–`9`, `digits/dot`).

Because the generated `.wav` files and `.prompts_manifest.json` are committed
here, `install/install.sh` and GitHub Releases CI keep these neural prompts as-is
and only synthesize missing or newly edited clips.

To regenerate all prompts locally with Kokoro-82M:

```bash
pip install kokoro-onnx soundfile
# Place kokoro-v1.0.onnx and voices-v1.0.bin in ~/.cache/kokoro-onnx/
python3 scripts/generate_prompts.py --force --backend kokoro --voice bf_emma
```

You can also replace any `.wav` file here with custom voice recordings.
