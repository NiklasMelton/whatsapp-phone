# `wa-phone` — macOS WhatsApp Phone Control & Audio Routing Prototype

A native Swift CLI and event-driven bridge daemon for controlling **WhatsApp Desktop for Mac** (`net.whatsapp.WhatsApp`, Mac Catalyst) reliably without fragile coordinate-based click scripting, designed to integrate with a Bluetooth phone adapter.

## Architecture & Control Surface Findings (WhatsApp Mac 26.46.74)

We inspected the installed `/Applications/WhatsApp.app` bundle before choosing any automation mechanism:

| Control Surface | Status on macOS | Notes |
|---|---|---|
| **CoreAudio API** | **Works (0 permissions)** | Full audio device enumeration, hot-plug notifications (`AudioObjectAddPropertyListenerBlock`), and instant default mic/speaker switching. WhatsApp defaults to "System Default" (`shouldUseSystemSetting`), so switching CoreAudio defaults routes WhatsApp calls live. |
| **AppleScript (`sdef`)** | Not supported | WhatsApp exposes no scripting dictionary (`OSAScriptingDefinition`). |
| **Direct Call URL (`whatsapp://call?...`)** | Business-only | Binary inspection of `WACallPhoneNumberDeepLink` and `WAClickToCallDeepLink` confirmed direct call URLs are gated to WhatsApp Business Click-to-Call (`wa_isBizCallLink`) and reject regular personal numbers. |
| **Chat URL (`whatsapp://send?phone=<E164>`)** | **Works (0 permissions)** | `WASendDeepLink` resolves any phone number (saved contact or newly dialed number) and opens its exact 1:1 chat without fragile search typing. |
| **SiriKit (`INStartAudioCallIntent`)** | Not externally triggerable on macOS | WhatsApp ships `Intents.appex`, but macOS has no public third-party API or Shortcuts action to dispatch `INStartAudioCallIntent` directly into WhatsApp. |
| **Native Menu Bar via `AXMenuItem` (`AXPress`)** | **Verified live** | Zero coordinates. WhatsApp builds native menus: `Chat → Close Chat`, `Chat → Voice Call`, `Call → End Call` (`⌃⌘W`), `Call → Mute Microphone` (`⌃⌘M`), plus **WhatsApp-only** audio submenus `Call → Microphone → <device>` and `Call → Speaker → <device>`. |
| **Semantic `AXIdentifier` Call & Chat Controls (`AXPress`)** | **Verified live** | Zero coordinates. Stable identifiers confirmed live: `NavigationBar_HeaderViewButton` (open chat name), `NavigationBar_CallButton` (initiates voice call immediately without waiting on Catalyst menu bar rebuilds), `AcceptVoiceCallButton` / `CallUI_AcceptButton` (verified live answering calls), `DeclineCallButton` / `CallUI_DeclineButton`, `CallUI_EndCallButton`, `CallUI_MuteButton`. |
| **Event-Driven Monitoring (`AXObserver`)** | **Works (Accessibility)** | Push notifications on `kAXWindowCreatedNotification` / `kAXUIElementDestroyedNotification` / `kAXTitleChangedNotification` detect incoming/outgoing/ended calls immediately without polling. |
| **Custom Keyboard Shortcuts (`NSUserKeyEquivalents`)** | Optional fallback | macOS allows binding custom keystrokes directly to `Voice Call`, `End Call`, and `Mute` menu items via `defaults write net.whatsapp.WhatsApp NSUserKeyEquivalents`. |

## Build

```bash
make
```

Produces the single native binary `./wa-phone`.

## Permissions Needed for Full Control

- **Audio routing & URL chat opening**: No special permissions required.
- **Triggering calls, answering/declining/ending calls, and event-driven call monitoring**: Grant **Accessibility** permission to your terminal app (e.g., Terminal / iTerm2) or `wa-phone` in **System Settings → Privacy & Security → Accessibility**.
- **Contact-name lookup (optional)**: Grant **Contacts** permission if using `wa-phone contacts search` or dialing by macOS Contact name instead of `speed_dial.json`.

## Usage

### 1. Inspect status, audio devices, and WhatsApp menus
```bash
./wa-phone status
./wa-phone audio list
./wa-phone inspect --menus --windows
```

### 2. Configure Speed Dial
Copy the example or add entries directly:
```bash
cp speed_dial.example.json speed_dial.json
./wa-phone speed-dial add 1 "Mom" "+15551234567"
./wa-phone speed-dial list
./wa-phone speed-dial resolve 1
```

### 3. Audio Routing (Bluetooth Phone Adapter)
WhatsApp Mac exposes native **WhatsApp-only** audio menus (`Call → Microphone` and `Call → Speaker`), so you can route **only WhatsApp calls** to the Bluetooth phone adapter while keeping MacBook Speakers for music/system audio:
```bash
./wa-phone wa-audio list                         # inspect WhatsApp Call -> Microphone & Speaker submenus
./wa-phone wa-audio use "Bluetooth Phone"        # route ONLY WhatsApp mic & speaker to BT adapter
```
Or, if you prefer system-wide CoreAudio switching:
```bash
./wa-phone audio use "Bluetooth Phone Adapter"   # saves current defaults & switches system in/out
./wa-phone audio restore                         # restores MacBook mic & speakers
```

### 4. Dialing & Call Control (with safe dry-run & open-only modes)
```bash
./wa-phone dial 1 --dry-run                      # resolve target & show execution plan (no action)
./wa-phone dial "+1 (555) 123-4567" --open-only  # open WhatsApp chat only (does NOT call)
./wa-phone dial 1 --audio "Bluetooth Phone"      # switch audio, open chat, trigger Chat -> Voice Call
./wa-phone answer --audio "Bluetooth Phone"      # answer incoming call & route audio
./wa-phone decline                               # decline incoming call
./wa-phone mute toggle                           # toggle mute via Call -> Mute menu
./wa-phone hangup --restore-audio                # end call via Call -> End Call & restore audio
```

### 5. Event-Driven Bluetooth Bridge Daemon
When connecting the Bluetooth phone adapter (HFP AT commands / HID hook-switch & keypad), run:
```bash
./wa-phone bridge --audio "Bluetooth Phone Adapter" --auto-switch-audio
```
- **Stdout** emits newline-delimited JSON events (`call_state`, `audio_devices_changed`, `response`).
- **Stdin** accepts line commands: `STATUS`, `AUDIO_LIST`, `AUDIO_USE <query>`, `AUDIO_RESTORE`, `RESOLVE <query>`, `OPEN <target>`, `DIAL <target>`, `ANSWER`, `DECLINE`, `HANGUP`, `MUTE [on|off|toggle]`, `QUIT`.
