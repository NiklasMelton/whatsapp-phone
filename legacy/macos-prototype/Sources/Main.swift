import Foundation
import Cocoa
import ApplicationServices

struct CLIError: Error, LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

func jsonString<T: Encodable>(_ value: T, pretty: Bool = true) -> String {
    let enc = JSONEncoder()
    enc.outputFormatting = pretty ? [.prettyPrinted, .sortedKeys] : [.sortedKeys]
    guard let data = try? enc.encode(value), let s = String(data: data, encoding: .utf8) else {
        return "{}"
    }
    return s
}

func printUsage() {
    let usage = """
    wa-phone — Native macOS WhatsApp Phone Control & Audio Routing Prototype

    USAGE:
      wa-phone status [--json]
          Show WhatsApp process state, Accessibility status, live call state, and audio defaults.

      wa-phone inspect [--menus] [--windows] [--ax] [--depth N] [--prompt-ax]
          Inspect WhatsApp windows (CGWindowList), native Menu Bar items, and semantic AXUIElement tree.

      wa-phone audio list [--json]
      wa-phone audio use <device-name-or-uid> [--no-save]
      wa-phone audio restore
          List/switch macOS system-wide CoreAudio default input/output devices.

      wa-phone wa-audio list [--json]
      wa-phone wa-audio use <device-name> [--mic-only] [--speaker-only]
          List/select WhatsApp-ONLY Microphone & Speaker via native Call -> Microphone / Speaker menus
          (keeps macOS system audio untouched while routing WhatsApp calls to the Bluetooth phone adapter!).

      wa-phone bt list [query] [--refresh-sdp] [--json]
      wa-phone bt monitor [query] [--hfp-gateway]
          Inspect paired Bluetooth devices/SDP channels, or monitor Cell2Jack HFP dial/hook events.

      wa-phone speed-dial list [--json]
      wa-phone speed-dial add <key> <name> <phone>
      wa-phone speed-dial remove <key>
      wa-phone speed-dial resolve <input> [--no-contacts]
          Manage speed-dial mappings (in speed_dial.json) and test target resolution without placing a call.

      wa-phone contacts search <query> [--json]
          Search macOS Contacts.framework by name for phone numbers.

      wa-phone dial <target> [--dry-run] [--open-only] [--audio <device>] [--no-contacts]
          Dial a phone number, speed-dial key (e.g. 1), speed-dial name, or macOS Contact.
          --dry-run   : Resolve target & verify prerequisites without touching WhatsApp.
          --open-only : Open chat via whatsapp://send?phone=... without placing a call.
          (Without --dry-run or --open-only, initiates a voice call via Chat -> Voice Call.)

      wa-phone answer [--audio <device>]
          Answer an incoming WhatsApp call via semantic AXIdentifier / Notification action.

      wa-phone decline
          Decline an incoming WhatsApp call.

      wa-phone hangup [--restore-audio]
          End the active call via native Call -> End Call menu (or semantic End button).

      wa-phone mute [on|off|toggle]
          Mute/unmute the active call via native Call -> Mute menu.

      wa-phone watch [--audio <device>] [--auto-switch-audio]
          Event-driven AXObserver + CoreAudio hot-plug monitor emitting JSON lines on state changes.

      wa-phone bridge [--audio <device>] [--auto-switch-audio]
          Bidirectional daemon for Bluetooth adapter integration (JSON events out, commands on stdin):
          Commands: STATUS | AUDIO_LIST | AUDIO_USE <q> | AUDIO_RESTORE | WA_AUDIO_LIST | WA_AUDIO_USE <q> |
                    RESOLVE <q> | OPEN <target> | DIAL <target> | ANSWER | DECLINE | HANGUP | MUTE [on|off|toggle] | QUIT
    """
    print(usage)
}

func flagValue(_ args: [String], _ flag: String) -> String? {
    guard let idx = args.firstIndex(of: flag), idx + 1 < args.count else { return nil }
    return args[idx + 1]
}

func positionalArgs(_ args: [String], valueFlags: Set<String> = ["--audio", "--depth", "--config", "--serial"]) -> [String] {
    var result: [String] = []
    var skipNext = false
    for arg in args {
        if skipNext {
            skipNext = false
            continue
        }
        if valueFlags.contains(arg) {
            skipNext = true
            continue
        }
        if arg.hasPrefix("--") { continue }
        result.append(arg)
    }
    return result
}

func emitEvent(_ type: String, payload: [String: Any]) {
    var obj = payload
    obj["event"] = type
    obj["ts"] = ISO8601DateFormatter().string(from: Date())
    if let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
       let str = String(data: data, encoding: .utf8) {
        print(str)
        fflush(stdout)
    }
}

func run() throws {
    let allArgs = Array(CommandLine.arguments.dropFirst())
    guard let cmd = allArgs.first else {
        printUsage()
        return
    }
    let rest = Array(allArgs.dropFirst())
    let wantJSON = rest.contains("--json")

    let cwdURL = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    let configURL = flagValue(rest, "--config").map { URL(fileURLWithPath: $0) }
        ?? cwdURL.appendingPathComponent("speed_dial.json")

    let audio = AudioManager(stateDirectory: cwdURL)
    let bt = BluetoothManager()
    let speedDial = SpeedDialManager(configURL: configURL)
    let wa = WhatsAppController()
    let cfg = speedDial.loadConfig()
    let configuredAudio = flagValue(rest, "--audio") ?? cfg.bluetoothAudioDevice

    switch cmd {
    case "help", "-h", "--help":
        printUsage()

    case "status":
        let st = wa.getStatus()
        let devices = audio.listDevices()
        if wantJSON {
            struct FullStatus: Codable {
                let whatsapp: CallStatus
                let defaultInput: AudioDeviceInfo?
                let defaultOutput: AudioDeviceInfo?
                let savedAudioDefaults: SavedAudioDefaults?
                let windows: [WindowSummary]
            }
            let out = FullStatus(
                whatsapp: st,
                defaultInput: devices.first(where: { $0.isDefaultInput }),
                defaultOutput: devices.first(where: { $0.isDefaultOutput }),
                savedAudioDefaults: audio.loadSavedDefaults(),
                windows: wa.listCGWindows()
            )
            print(jsonString(out))
        } else {
            print("WhatsApp running : \(st.whatsappRunning) (pid=\(st.whatsappPID.map(String.init) ?? "none"))")
            print("Accessibility AX : \(st.accessibilityTrusted ? "GRANTED" : "NOT GRANTED")")
            print("Call phase       : \(st.phase.rawValue)")
            if let peer = st.peerName { print("Peer             : \(peer)") }
            if let statusText = st.statusText { print("Status detail    : \(statusText)") }
            if let muted = st.isMuted { print("Muted            : \(muted)") }
            if let canVoice = st.canStartVoiceCallInCurrentChat { print("Chat->Voice Call : \(canVoice ? "enabled" : "disabled")") }
            if let canEnd = st.canEndCallViaMenu { print("Call->End Call   : \(canEnd ? "enabled" : "disabled")") }
            let defIn = devices.first(where: { $0.isDefaultInput })?.name ?? "none"
            let defOut = devices.first(where: { $0.isDefaultOutput })?.name ?? "none"
            print("Default Input    : \(defIn)")
            print("Default Output   : \(defOut)")
            if let saved = audio.loadSavedDefaults() {
                print("Saved Restore    : in=\(saved.inputName ?? "nil"), out=\(saved.outputName ?? "nil")")
            }
        }

    case "inspect":
        if rest.contains("--prompt-ax") {
            let trusted = wa.isAccessibilityTrusted(prompt: true)
            print("AXIsProcessTrusted (prompted): \(trusted)")
        }
        let showMenus = rest.contains("--menus") || (!rest.contains("--windows") && !rest.contains("--ax") && !rest.contains("--buttons"))
        let showWindows = rest.contains("--windows") || (!rest.contains("--menus") && !rest.contains("--ax") && !rest.contains("--buttons"))
        let showButtons = rest.contains("--buttons")
        let showAX = rest.contains("--ax")
        let depth = flagValue(rest, "--depth").flatMap(Int.init) ?? 8

        if showWindows {
            let wins = wa.listCGWindows()
            print("=== CGWINDOWS (\(wins.count)) ===")
            for w in wins {
                print("  id=\(w.windowID) layer=\(w.layer) size=\(Int(w.width))x\(Int(w.height)) title=\"\(w.title)\"")
            }
        }
        if showMenus {
            let items = try wa.listMenus()
            print("\n=== WHATSAPP MENU BAR (\(items.count) items) ===")
            for item in items {
                let state = item.enabled ? "enabled " : "disabled"
                let chk = item.checked ? " [✓]" : ""
                let sc = item.shortcut.map { " (\($0))" } ?? ""
                print("  [\(item.menu)] \(item.title)\(sc) — \(state)\(chk)")
            }
        }
        if showButtons {
            let buttons = try wa.listWindowButtons(maxDepth: 16)
            print("\n=== WHATSAPP WINDOW BUTTONS (\(buttons.count)) ===")
            for b in buttons {
                var parts: [String] = ["[W\(b.windowIndex)]", b.role]
                if !b.identifier.isEmpty { parts.append("id=\"\(b.identifier)\"") }
                if !b.title.isEmpty { parts.append("title=\"\(b.title)\"") }
                if !b.description.isEmpty { parts.append("desc=\"\(b.description)\"") }
                if !b.help.isEmpty { parts.append("help=\"\(b.help)\"") }
                if !b.enabled { parts.append("disabled") }
                print("  \(parts.joined(separator: " "))")
            }
        }
        if showAX {
            print("\n=== AXUIELEMENT TREE (depth=\(depth)) ===")
            print(try wa.dumpAXTree(maxDepth: depth, includeMenus: false))
        }

    case "audio":
        guard let sub = rest.first else {
            throw CLIError(message: "Usage: wa-phone audio list | use <query> | restore")
        }
        let subRest = Array(rest.dropFirst())
        switch sub {
        case "list":
            let devs = audio.listDevices()
            if wantJSON {
                print(jsonString(devs))
            } else {
                for d in devs {
                    var flags: [String] = []
                    if d.isDefaultInput { flags.append("DEFAULT_IN") }
                    if d.isDefaultOutput { flags.append("DEFAULT_OUT") }
                    if d.isDefaultSystemOutput { flags.append("DEFAULT_SYS") }
                    print("  id=\(d.id) [\(d.transport)] in=\(d.inputStreams) out=\(d.outputStreams) name=\"\(d.name)\" uid=\"\(d.uid)\" \(flags.joined(separator: ","))")
                }
            }
        case "use":
            let pos = positionalArgs(subRest)
            guard let query = pos.first else {
                throw CLIError(message: "Usage: wa-phone audio use <device-name-or-uid>")
            }
            let savePrev = !subRest.contains("--no-save")
            let switched = try audio.switchToDevice(query: query, savePrevious: savePrev)
            print("Switched audio -> input=\"\(switched.input?.name ?? "unchanged")\", output=\"\(switched.output?.name ?? "unchanged")\"")
        case "restore":
            let restored = try audio.restoreSavedDefaults()
            print("Restored audio -> input=\"\(restored.inputName ?? "unchanged")\", output=\"\(restored.outputName ?? "unchanged")\"")
        default:
            throw CLIError(message: "Unknown audio subcommand '\(sub)'")
        }

    case "wa-audio":
        guard let sub = rest.first else {
            throw CLIError(message: "Usage: wa-phone wa-audio list | use <device-name> [--mic-only] [--speaker-only]")
        }
        let subRest = Array(rest.dropFirst())
        switch sub {
        case "list":
            let waDevs = try wa.listWhatsAppAudioDevices()
            if wantJSON {
                print(jsonString(waDevs))
            } else {
                print("=== WHATSAPP MICROPHONES (Call -> Microphone) ===")
                for m in waDevs.microphones {
                    let chk = m.checked ? " [✓]" : ""
                    print("  \(m.title)\(chk) — \(m.enabled ? "enabled" : "disabled")")
                }
                print("=== WHATSAPP SPEAKERS (Call -> Speaker) ===")
                for s in waDevs.speakers {
                    let chk = s.checked ? " [✓]" : ""
                    print("  \(s.title)\(chk) — \(s.enabled ? "enabled" : "disabled")")
                }
                if waDevs.microphones.isEmpty && waDevs.speakers.isEmpty {
                    print("  (debug: \(wa.debugMenuBarSummary()))")
                }
            }
        case "use":
            let pos = positionalArgs(subRest)
            guard let query = pos.first else {
                throw CLIError(message: "Usage: wa-phone wa-audio use <device-name> [--mic-only] [--speaker-only]")
            }
            let micOnly = subRest.contains("--mic-only")
            let spkOnly = subRest.contains("--speaker-only")
            let res = try wa.selectWhatsAppAudioDevice(
                query: query,
                selectMic: !spkOnly,
                selectSpeaker: !micOnly
            )
            print("WhatsApp audio selected -> mic=\"\(res.mic ?? "unchanged")\", speaker=\"\(res.speaker ?? "unchanged")\"")
        default:
            throw CLIError(message: "Unknown wa-audio subcommand '\(sub)'")
        }

    case "bt":
        guard let sub = rest.first else {
            throw CLIError(message: "Usage: wa-phone bt list [query] [--refresh-sdp] [--json] | monitor [query] [--hfp-gateway]")
        }
        let subRest = Array(rest.dropFirst())
        switch sub {
        case "list":
            let pos = positionalArgs(subRest)
            let query = pos.first
            let refresh = subRest.contains("--refresh-sdp")
            let devs = bt.listPairedDevices(query: query, refreshSDP: refresh)
            if wantJSON {
                print(jsonString(devs))
            } else if devs.isEmpty {
                print("No paired Bluetooth devices matched.")
            } else {
                for d in devs {
                    let conn = d.connected ? "CONNECTED" : "disconnected"
                    print("  \(d.name) [\(d.address)] — \(conn)")
                    for s in d.services {
                        let ch = s.rfcommChannelID.map { "RFCOMM ch=\($0)" } ?? "no-RFCOMM"
                        print("    • \(s.name) (\(ch)) UUIDs=\(s.uuids.joined(separator: ","))")
                    }
                }
            }
        case "monitor":
            let pos = positionalArgs(subRest)
            let query = pos.first ?? "Cell2Jack"
            if let serialPath = flagValue(subRest, "--serial") {
                print("Listening passively on serial port \(serialPath) (Ctrl+C to stop)...")
                fflush(stdout)
                try bt.runSerialMonitor(devicePath: serialPath) { data in
                    let hex = data.map { String(format: "%02x", $0) }.joined(separator: " ")
                    let txt = String(data: data, encoding: .utf8)?.debugDescription ?? "<binary>"
                    print("RX [\(data.count)B] text=\(txt) hex=\(hex)")
                    fflush(stdout)
                }
            } else if subRest.contains("--hfp-gateway") {
                let reconnect = subRest.contains("--reconnect")
                print("Attaching IOBluetoothHandsFreeAudioGateway to '\(query)' (reconnect=\(reconnect), Ctrl+C to stop)...")
                fflush(stdout)
                try bt.startHFPGateway(
                    query: query,
                    reconnect: reconnect,
                    onATCommand: { cmd in
                        emitEvent("hfp_at_command", payload: ["raw": cmd])
                    },
                    onEvent: { evt, detail in
                        emitEvent(evt, payload: ["detail": detail])
                    }
                )
                RunLoop.current.run()
            } else {
                print("Monitoring macOS Bluetooth/HFP logs passively for '\(query)' (pick up handset & dial digits, Ctrl+C to stop)...")
                fflush(stdout)
                try bt.runPassiveHFPMonitor { line in
                    print(line)
                    fflush(stdout)
                }
            }
        default:
            throw CLIError(message: "Unknown bt subcommand '\(sub)'")
        }

    case "speed-dial":
        guard let sub = rest.first else {
            throw CLIError(message: "Usage: wa-phone speed-dial list | add <key> <name> <phone> | remove <key> | resolve <input>")
        }
        let subRest = Array(rest.dropFirst())
        switch sub {
        case "list":
            let c = speedDial.loadConfig()
            if wantJSON {
                print(jsonString(c))
            } else {
                print("Config: \(configURL.path) (defaultCountryCode=+\(c.defaultCountryCode), bluetoothAudioDevice=\(c.bluetoothAudioDevice ?? "unset"))")
                if c.entries.isEmpty {
                    print("  (no speed-dial entries configured)")
                } else {
                    for e in c.entries {
                        print("  [\(e.key)] \(e.name) -> \(e.phone)")
                    }
                }
            }
        case "add":
            let pos = positionalArgs(subRest)
            guard pos.count >= 3 else {
                throw CLIError(message: "Usage: wa-phone speed-dial add <key> <name> <phone>")
            }
            let entry = try speedDial.addEntry(key: pos[0], name: pos[1], phone: pos[2])
            print("Added speed-dial [\(entry.key)] \(entry.name) -> \(entry.phone)")
        case "remove":
            let pos = positionalArgs(subRest)
            guard let key = pos.first else {
                throw CLIError(message: "Usage: wa-phone speed-dial remove <key>")
            }
            let removed = try speedDial.removeEntry(key: key)
            print(removed ? "Removed speed-dial [\(key)]" : "No speed-dial entry found for [\(key)]")
        case "resolve":
            let pos = positionalArgs(subRest)
            guard let query = pos.first else {
                throw CLIError(message: "Usage: wa-phone speed-dial resolve <input>")
            }
            let target = try speedDial.resolve(query, searchContacts: !subRest.contains("--no-contacts"))
            print(jsonString(target))
        default:
            throw CLIError(message: "Unknown speed-dial subcommand '\(sub)'")
        }

    case "contacts":
        guard rest.first == "search" else {
            throw CLIError(message: "Usage: wa-phone contacts search <query>")
        }
        let pos = positionalArgs(Array(rest.dropFirst()))
        guard let query = pos.first else {
            throw CLIError(message: "Usage: wa-phone contacts search <query>")
        }
        let matches = try speedDial.searchMacOSContacts(query: query)
        if wantJSON {
            print(jsonString(matches))
        } else if matches.isEmpty {
            print("No macOS contacts matched '\(query)'.")
        } else {
            for m in matches {
                print("  \(m.name): \(m.phones.joined(separator: ", "))")
            }
        }

    case "dial":
        let pos = positionalArgs(rest)
        guard let input = pos.first else {
            throw CLIError(message: "Usage: wa-phone dial <number-or-speed-dial-or-contact> [--dry-run] [--open-only] [--audio <device>]")
        }
        let dryRun = rest.contains("--dry-run")
        let openOnly = rest.contains("--open-only")
        let target = try speedDial.resolve(input, searchContacts: !rest.contains("--no-contacts"))

        if dryRun {
            struct DryRunPlan: Codable {
                let target: ResolvedTarget
                let audioDeviceRequested: String?
                let matchedAudioInput: String?
                let matchedAudioOutput: String?
                let whatsappRunning: Bool
                let accessibilityTrusted: Bool
                let steps: [String]
            }
            let match = configuredAudio.map { audio.findMatchingDevices(query: $0) }
            let plan = DryRunPlan(
                target: target,
                audioDeviceRequested: configuredAudio,
                matchedAudioInput: match?.input?.name,
                matchedAudioOutput: match?.output?.name,
                whatsappRunning: wa.runningApp() != nil,
                accessibilityTrusted: wa.isAccessibilityTrusted(),
                steps: [
                    configuredAudio != nil ? "Switch CoreAudio default input/output to '\(configuredAudio!)'" : "Keep current CoreAudio devices",
                    "Open URL: \(target.whatsappURL)",
                    "Wait for chat to load & verify no error alert",
                    "Invoke native menu: Chat -> Voice Call (AXPress)"
                ]
            )
            print(jsonString(plan))
            return
        }

        if let devQuery = configuredAudio, !openOnly {
            let sw = try audio.switchToDevice(query: devQuery, savePrevious: true)
            print("Audio routed -> in=\"\(sw.input?.name ?? "unchanged")\", out=\"\(sw.output?.name ?? "unchanged")\"")
        }

        let msg = try wa.startVoiceCall(e164Digits: target.e164Digits, openOnly: openOnly)
        print(msg)

    case "answer":
        if let devQuery = configuredAudio {
            let sw = try audio.switchToDevice(query: devQuery, savePrevious: true)
            print("Audio routed -> in=\"\(sw.input?.name ?? "unchanged")\", out=\"\(sw.output?.name ?? "unchanged")\"")
        }
        print(try wa.answerIncomingCall())

    case "decline":
        print(try wa.declineIncomingCall())

    case "hangup":
        print(try wa.endCall())
        if rest.contains("--restore-audio") || audio.loadSavedDefaults() != nil {
            if let restored = try? audio.restoreSavedDefaults() {
                print("Restored audio -> in=\"\(restored.inputName ?? "unchanged")\", out=\"\(restored.outputName ?? "unchanged")\"")
            }
        }

    case "mute":
        let mode = positionalArgs(rest).first ?? "toggle"
        print(try wa.setMute(mode: mode))

    case "watch":
        let autoSwitch = rest.contains("--auto-switch-audio")
        var previousPhase: CallPhase = .idle

        audio.startObservingDeviceChanges { devs in
            emitEvent("audio_devices_changed", payload: [
                "count": devs.count,
                "devices": devs.map { ["name": $0.name, "uid": $0.uid, "transport": $0.transport, "in": $0.inputStreams, "out": $0.outputStreams] }
            ])
        }

        let observer = try wa.startObserving { st in
            if autoSwitch, let devQuery = configuredAudio {
                if (st.phase == .active || st.phase == .outgoing) && previousPhase == .idle {
                    _ = try? audio.switchToDevice(query: devQuery, savePrevious: true)
                } else if st.phase == .idle && previousPhase != .idle {
                    _ = try? audio.restoreSavedDefaults()
                }
            }
            previousPhase = st.phase
            if let data = try? JSONEncoder().encode(st),
               let dict = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                emitEvent("call_state", payload: dict)
            }
        }
        _ = observer
        emitEvent("watch_started", payload: ["audioDevice": configuredAudio ?? NSNull(), "autoSwitchAudio": autoSwitch])
        RunLoop.current.run()

    case "bridge":
        let autoSwitch = rest.contains("--auto-switch-audio")
        var previousPhase: CallPhase = .idle

        audio.startObservingDeviceChanges { devs in
            emitEvent("audio_devices_changed", payload: [
                "count": devs.count,
                "devices": devs.map { ["name": $0.name, "uid": $0.uid, "transport": $0.transport, "in": $0.inputStreams, "out": $0.outputStreams] }
            ])
        }

        var retainedObserver: AXObserver?
        if wa.isAccessibilityTrusted() && wa.runningApp() != nil {
            retainedObserver = try? wa.startObserving { st in
                if autoSwitch, let devQuery = configuredAudio {
                    if (st.phase == .active || st.phase == .outgoing) && previousPhase == .idle {
                        _ = try? audio.switchToDevice(query: devQuery, savePrevious: true)
                    } else if st.phase == .idle && previousPhase != .idle {
                        _ = try? audio.restoreSavedDefaults()
                    }
                }
                previousPhase = st.phase
                if let data = try? JSONEncoder().encode(st),
                   let dict = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] {
                    emitEvent("call_state", payload: dict)
                }
            }
        }
        _ = retainedObserver

        emitEvent("bridge_ready", payload: [
            "accessibilityTrusted": wa.isAccessibilityTrusted(),
            "audioDevice": configuredAudio ?? NSNull(),
            "autoSwitchAudio": autoSwitch
        ])

        // Read line-oriented commands on a background thread and execute on main runloop
        DispatchQueue.global(qos: .userInitiated).async {
            while let line = readLine(strippingNewline: true) {
                let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.isEmpty { continue }
                let parts = trimmed.split(separator: " ", maxSplits: 1, omittingEmptySubsequences: true).map(String.init)
                let op = parts[0].uppercased()
                let arg = parts.count > 1 ? parts[1] : ""

                DispatchQueue.main.sync {
                    do {
                        switch op {
                        case "QUIT", "EXIT":
                            emitEvent("bridge_stopped", payload: [:])
                            exit(0)
                        case "STATUS":
                            let st = wa.getStatus()
                            let data = try JSONEncoder().encode(st)
                            let dict = (try JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
                            emitEvent("response", payload: ["cmd": op, "ok": true, "result": dict])
                        case "AUDIO_LIST":
                            let devs = audio.listDevices()
                            let data = try JSONEncoder().encode(devs)
                            let arr = (try JSONSerialization.jsonObject(with: data)) as? [[String: Any]] ?? []
                            emitEvent("response", payload: ["cmd": op, "ok": true, "devices": arr])
                        case "AUDIO_USE":
                            let sw = try audio.switchToDevice(query: arg, savePrevious: true)
                            emitEvent("response", payload: ["cmd": op, "ok": true, "input": sw.input?.name ?? NSNull(), "output": sw.output?.name ?? NSNull()])
                        case "AUDIO_RESTORE":
                            let r = try audio.restoreSavedDefaults()
                            emitEvent("response", payload: ["cmd": op, "ok": true, "input": r.inputName ?? NSNull(), "output": r.outputName ?? NSNull()])
                        case "WA_AUDIO_LIST":
                            let d = try wa.listWhatsAppAudioDevices()
                            let data = try JSONEncoder().encode(d)
                            let dict = (try JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
                            emitEvent("response", payload: ["cmd": op, "ok": true, "result": dict])
                        case "WA_AUDIO_USE":
                            let res = try wa.selectWhatsAppAudioDevice(query: arg)
                            emitEvent("response", payload: ["cmd": op, "ok": true, "mic": res.mic ?? NSNull(), "speaker": res.speaker ?? NSNull()])
                        case "RESOLVE":
                            let t = try speedDial.resolve(arg, searchContacts: true)
                            let data = try JSONEncoder().encode(t)
                            let dict = (try JSONSerialization.jsonObject(with: data)) as? [String: Any] ?? [:]
                            emitEvent("response", payload: ["cmd": op, "ok": true, "target": dict])
                        case "OPEN":
                            let t = try speedDial.resolve(arg, searchContacts: true)
                            let msg = try wa.startVoiceCall(e164Digits: t.e164Digits, openOnly: true)
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        case "DIAL":
                            let t = try speedDial.resolve(arg, searchContacts: true)
                            if autoSwitch, let devQuery = configuredAudio {
                                _ = try? audio.switchToDevice(query: devQuery, savePrevious: true)
                            }
                            let msg = try wa.startVoiceCall(e164Digits: t.e164Digits, openOnly: false)
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        case "ANSWER":
                            if autoSwitch, let devQuery = configuredAudio {
                                _ = try? audio.switchToDevice(query: devQuery, savePrevious: true)
                            }
                            let msg = try wa.answerIncomingCall()
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        case "DECLINE":
                            let msg = try wa.declineIncomingCall()
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        case "HANGUP":
                            let msg = try wa.endCall()
                            if autoSwitch { _ = try? audio.restoreSavedDefaults() }
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        case "MUTE":
                            let msg = try wa.setMute(mode: arg.isEmpty ? "toggle" : arg.lowercased())
                            emitEvent("response", payload: ["cmd": op, "ok": true, "message": msg])
                        default:
                            emitEvent("response", payload: ["cmd": op, "ok": false, "error": "Unknown command '\(op)'"])
                        }
                    } catch {
                        emitEvent("response", payload: ["cmd": op, "ok": false, "error": error.localizedDescription])
                    }
                }
            }
            DispatchQueue.main.async { exit(0) }
        }

        RunLoop.current.run()

    default:
        throw CLIError(message: "Unknown command '\(cmd)'. Run 'wa-phone help' for usage.")
    }
}

@main
enum WAPhoneCLI {
    static func main() {
        do {
            try run()
        } catch {
            fputs("Error: \(error.localizedDescription)\n", stderr)
            exit(1)
        }
    }
}
