# Offline Voice Prompts

Pre-recorded 16 kHz mono PCM WAV prompts played into the landline handset over RTP (Grandstream HT801 v2)
when WhatsApp isn't linked, a number isn't on WhatsApp, Wi-Fi is offline, or when
the user dials `*0#` (status/IP readout) or `**999#` (Wi-Fi setup hotspot).

Generated automatically during `install/install.sh` and GitHub Releases CI via:

```bash
python3 scripts/generate_prompts.py
```

You can also replace any `.wav` file here with custom warm voice recordings.
