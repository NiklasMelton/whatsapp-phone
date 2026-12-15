import Cocoa
import ApplicationServices

public enum CallPhase: String, Codable {
    case idle
    case incoming
    case outgoing
    case active
    case unknown
}

public struct CallStatus: Codable {
    public let whatsappRunning: Bool
    public let whatsappPID: Int32?
    public let accessibilityTrusted: Bool
    public let phase: CallPhase
    public let peerName: String?
    public let statusText: String?
    public let isMuted: Bool?
    public let hasCallWindow: Bool
    public let hasIncomingNotification: Bool
    public let canStartVoiceCallInCurrentChat: Bool?
    public let canEndCallViaMenu: Bool?
}

public struct WindowSummary: Codable {
    public let windowID: UInt32
    public let title: String
    public let layer: Int
    public let width: Double
    public let height: Double
}

public struct MenuItemInfo: Codable {
    public let menu: String
    public let title: String
    public let enabled: Bool
    public let checked: Bool
    public let shortcut: String?
}

public struct WhatsAppAudioDevices: Codable {
    public let microphones: [MenuItemInfo]
    public let speakers: [MenuItemInfo]
}

public struct ButtonInfo: Codable {
    public let windowIndex: Int
    public let windowTitle: String
    public let role: String
    public let identifier: String
    public let title: String
    public let description: String
    public let help: String
    public let enabled: Bool
}

public final class WhatsAppController {
    public static let bundleID = "net.whatsapp.WhatsApp"

    // Known stable WhatsApp Mac Catalyst AXIdentifiers discovered from WhatsApp 26.46.74
    private static let acceptButtonIDs: Set<String> = [
        "AcceptVoiceCallButton",
        "CallUI_AcceptButton",
        "CallUI_AVAcceptButton",
        "CallUI_JoinButton",
        "CallUI_EndAcceptButton"
    ]
    private static let declineButtonIDs: Set<String> = [
        "DeclineCallButton",
        "CallUI_DeclineButton",
        "CallUI_AVDeclineButton",
        "CallUI_Decline",
        "CallUI_IgnoreButton"
    ]
    private static let endCallButtonIDs: Set<String> = [
        "CallUI_EndCallButton",
        "CallUI_EndButton",
        "CallUI_LeaveButton",
        "VoiceCall_RootHeader_EndCallButton"
    ]
    private static let muteButtonIDs: Set<String> = [
        "CallUI_MuteButton",
        "VoiceCall_RootHeader_MuteButton"
    ]
    private static let chatVoiceCallButtonIDs: Set<String> = [
        "NavigationBar_CallButton",
        "NavigationBar_StartCallButton",
        "NavigationBar_BusinessCallButton"
    ]
    private static let chatHeaderTitleIDs: Set<String> = [
        "NavigationBar_HeaderViewButton"
    ]

    public init() {}

    public func isAccessibilityTrusted(prompt: Bool = false) -> Bool {
        if prompt {
            let opts = [kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String: true] as CFDictionary
            return AXIsProcessTrustedWithOptions(opts)
        }
        return AXIsProcessTrusted()
    }

    public func runningApp() -> NSRunningApplication? {
        NSWorkspace.shared.runningApplications.first { $0.bundleIdentifier == Self.bundleID }
    }

    public func ensureRunning(activate: Bool = false, timeout: TimeInterval = 10) throws -> NSRunningApplication {
        if let app = runningApp() {
            if activate { app.activate() }
            return app
        }
        guard let url = NSWorkspace.shared.urlForApplication(withBundleIdentifier: Self.bundleID) else {
            throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "WhatsApp (\(Self.bundleID)) is not installed."
            ])
        }
        let config = NSWorkspace.OpenConfiguration()
        config.activates = activate
        let sem = DispatchSemaphore(value: 0)
        var launchedApp: NSRunningApplication?
        var launchError: Error?
        NSWorkspace.shared.openApplication(at: url, configuration: config) { app, err in
            launchedApp = app
            launchError = err
            sem.signal()
        }
        _ = sem.wait(timeout: .now() + timeout)
        if let err = launchError { throw err }
        if let app = launchedApp ?? runningApp() { return app }
        throw NSError(domain: "WhatsAppController", code: 500, userInfo: [
            NSLocalizedDescriptionKey: "Timed out launching WhatsApp."
        ])
    }

    /// Works WITHOUT Accessibility permission using CoreGraphics window list.
    public func listCGWindows() -> [WindowSummary] {
        guard let app = runningApp() else { return [] }
        let pid = app.processIdentifier
        guard let infoList = CGWindowListCopyWindowInfo([.excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return infoList.compactMap { dict in
            guard let ownerPID = dict[kCGWindowOwnerPID as String] as? Int32, ownerPID == pid else { return nil }
            let winID = dict[kCGWindowNumber as String] as? UInt32 ?? 0
            let title = dict[kCGWindowName as String] as? String ?? ""
            let layer = dict[kCGWindowLayer as String] as? Int ?? 0
            let bounds = dict[kCGWindowBounds as String] as? [String: Any]
            let w = bounds?["Width"] as? Double ?? 0
            let h = bounds?["Height"] as? Double ?? 0
            guard w > 10 && h > 10 else { return nil }
            return WindowSummary(windowID: winID, title: title, layer: layer, width: w, height: h)
        }
    }

    // MARK: - Status & Inspection

    public func getStatus() -> CallStatus {
        let trusted = isAccessibilityTrusted()
        guard let app = runningApp() else {
            return CallStatus(
                whatsappRunning: false,
                whatsappPID: nil,
                accessibilityTrusted: trusted,
                phase: .idle,
                peerName: nil,
                statusText: nil,
                isMuted: nil,
                hasCallWindow: false,
                hasIncomingNotification: false,
                canStartVoiceCallInCurrentChat: nil,
                canEndCallViaMenu: nil
            )
        }

        guard trusted else {
            // Fallback heuristic without AX: if WhatsApp has >1 normal-layer window, one may be a call window
            let wins = listCGWindows().filter { $0.layer == 0 && $0.width > 120 && $0.height > 120 }
            return CallStatus(
                whatsappRunning: true,
                whatsappPID: app.processIdentifier,
                accessibilityTrusted: false,
                phase: wins.count > 1 ? .unknown : .idle,
                peerName: nil,
                statusText: "Accessibility permission required for full call state inspection",
                isMuted: nil,
                hasCallWindow: wins.count > 1,
                hasIncomingNotification: false,
                canStartVoiceCallInCurrentChat: nil,
                canEndCallViaMenu: nil
            )
        }

        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        let voiceCallItem = findMenuItem(in: axApp, menuTitle: "Chat", itemTitles: ["Voice Call", "Audio Call", "Start Voice Call"])
        let endCallItem = findMenuItem(in: axApp, menuTitle: "Call", itemTitles: ["End Call", "Leave Call"])
        let muteItem = findMenuItem(in: axApp, menuTitle: "Call", itemTitles: ["Mute Microphone", "Unmute Microphone", "Mute", "Unmute"])

        let canStartVoice = voiceCallItem.map { axBool($0, kAXEnabledAttribute) ?? false }
        let canEndCall = endCallItem.map { axBool($0, kAXEnabledAttribute) ?? false }
        let isMuted: Bool? = muteItem.map { item in
            if let mark = axString(item, kAXMenuItemMarkCharAttribute), !mark.isEmpty { return true }
            if let title = axString(item, kAXTitleAttribute), title.lowercased().contains("unmute") { return true }
            return false
        }

        // Inspect AX windows for call window controls & identifiers
        let callWin = findCallWindow(in: axApp)
        var peerName: String? = nil
        var statusText: String? = nil
        var phase: CallPhase = .idle

        if let cw = callWin {
            peerName = findElement(in: cw, matchingIDs: ["CallUI_HeaderViewTitle"]).flatMap { axDisplayText($0) }
                ?? axString(cw, kAXTitleAttribute)
            statusText = findElement(in: cw, matchingIDs: ["CallUI_HeaderViewSubtitle"]).flatMap { axDisplayText($0) }

            let hasAccept = findElement(in: cw, matchingIDs: Self.acceptButtonIDs) != nil
                || findButton(in: cw, matchingTitles: ["Accept", "Answer", "Accept voice call", "Join"]) != nil
            let hasEnd = findElement(in: cw, matchingIDs: Self.endCallButtonIDs) != nil
                || (canEndCall == true)

            if hasAccept {
                phase = .incoming
            } else if hasEnd {
                if let st = statusText?.lowercased(), (st.contains("calling") || st.contains("ringing") || st.contains("dialing")) {
                    phase = .outgoing
                } else {
                    phase = .active
                }
            } else {
                phase = .active
            }
        } else if canEndCall == true {
            phase = .active
        }

        // Also check Notification Center banners for an incoming WhatsApp call
        let hasNotif = findWhatsAppIncomingNotificationBanner() != nil
        if phase == .idle && hasNotif {
            phase = .incoming
        }

        return CallStatus(
            whatsappRunning: true,
            whatsappPID: app.processIdentifier,
            accessibilityTrusted: true,
            phase: phase,
            peerName: peerName,
            statusText: statusText,
            isMuted: isMuted,
            hasCallWindow: callWin != nil,
            hasIncomingNotification: hasNotif,
            canStartVoiceCallInCurrentChat: canStartVoice,
            canEndCallViaMenu: canEndCall
        )
    }

    public func listMenus() throws -> [MenuItemInfo] {
        let axApp = try requireAXApp()
        guard let menuBar = axElement(axApp, kAXMenuBarAttribute) else {
            throw NSError(domain: "WhatsAppController", code: 500, userInfo: [
                NSLocalizedDescriptionKey: "Could not read WhatsApp menu bar."
            ])
        }
        var results: [MenuItemInfo] = []
        for topItem in axChildren(menuBar) {
            let menuName = axString(topItem, kAXTitleAttribute) ?? "?"
            for subMenu in axChildren(topItem) {
                collectMenuItems(from: subMenu, path: menuName, into: &results)
            }
        }
        return results
    }

    private func collectMenuItems(from menu: AXUIElement, path: String, into results: inout [MenuItemInfo]) {
        for item in axChildren(menu) {
            guard let title = axString(item, kAXTitleAttribute), !title.isEmpty else { continue }
            let enabled = axBool(item, kAXEnabledAttribute) ?? false
            let mark = axString(item, kAXMenuItemMarkCharAttribute) ?? ""
            let cmdChar = axString(item, "AXMenuItemCmdChar")
            let cmdMods = axInt(item, "AXMenuItemCmdModifiers")
            let shortcut = formatShortcut(char: cmdChar, modifiers: cmdMods)
            results.append(MenuItemInfo(menu: path, title: title, enabled: enabled, checked: !mark.isEmpty, shortcut: shortcut))

            // Recurse into submenus (e.g., Call -> Microphone -> [devices], Call -> Speaker -> [devices])
            for child in axChildren(item) {
                if axString(child, kAXRoleAttribute) == "AXMenu" {
                    collectMenuItems(from: child, path: "\(path) > \(title)", into: &results)
                }
            }
        }
    }

    // MARK: - WhatsApp-Scoped Audio Device Selection (Call -> Microphone / Speaker submenus)

    public func listWhatsAppAudioDevices() throws -> WhatsAppAudioDevices {
        let axApp = try requireAXApp()
        // Wait briefly in case macOS / WhatsApp is rebuilding audio menus right after a CoreAudio change
        var mics: [MenuItemInfo] = []
        var spks: [MenuItemInfo] = []
        let _ = waitUntil(timeout: 2.0, interval: 0.2) {
            mics = self.listSubmenuItems(in: axApp, menuTitle: "Call", submenuTitle: "Microphone")
            spks = self.listSubmenuItems(in: axApp, menuTitle: "Call", submenuTitle: "Speaker")
            return !mics.isEmpty || !spks.isEmpty
        }
        return WhatsAppAudioDevices(microphones: mics, speakers: spks)
    }

    public func debugMenuBarSummary() -> String {
        guard let axApp = try? requireAXApp() else { return "AX unavailable" }
        guard let menuBar = axElement(axApp, kAXMenuBarAttribute) else { return "AXMenuBar=nil" }
        let tops = axChildren(menuBar).map { axString($0, kAXTitleAttribute) ?? "?" }
        var callItems: [String] = []
        if let callTop = axChildren(menuBar).first(where: { axString($0, kAXTitleAttribute)?.caseInsensitiveCompare("Call") == .orderedSame }) {
            for sm in axChildren(callTop) {
                for it in axChildren(sm) {
                    if let t = axString(it, kAXTitleAttribute), !t.isEmpty {
                        let subCount = axChildren(it).count
                        callItems.append("\(t)(children=\(subCount))")
                    }
                }
            }
        }
        return "topMenus=\(tops) callItems=\(callItems)"
    }

    public func selectWhatsAppAudioDevice(query: String, selectMic: Bool = true, selectSpeaker: Bool = true) throws -> (mic: String?, speaker: String?) {
        let axApp = try requireAXApp()
        var chosenMic: String? = nil
        var chosenSpeaker: String? = nil

        if selectMic {
            var match: (String, AXUIElement)?
            _ = waitUntil(timeout: 2.0, interval: 0.2) {
                match = self.findSubmenuItemMatching(in: axApp, menuTitle: "Call", submenuTitle: "Microphone", query: query)
                return match != nil
            }
            if let (title, item) = match {
                try performPress(item, label: "Call -> Microphone -> \(title)")
                chosenMic = title
            }
        }
        if selectSpeaker {
            var match: (String, AXUIElement)?
            _ = waitUntil(timeout: 2.0, interval: 0.2) {
                match = self.findSubmenuItemMatching(in: axApp, menuTitle: "Call", submenuTitle: "Speaker", query: query)
                return match != nil
            }
            if let (title, item) = match {
                try performPress(item, label: "Call -> Speaker -> \(title)")
                chosenSpeaker = title
            }
        }

        if chosenMic == nil && chosenSpeaker == nil {
            throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "No WhatsApp Microphone/Speaker menu item matched '\(query)'. (\(debugMenuBarSummary()))"
            ])
        }
        return (chosenMic, chosenSpeaker)
    }

    public func currentOpenChatName() -> String? {
        guard let axApp = try? requireAXApp() else { return nil }
        // 1. Primary: NavigationBar_HeaderViewButton inside the main window (updates immediately, no menu rebuild lag)
        for win in axArray(axApp, kAXWindowsAttribute) {
            if let header = findElement(in: win, matchingIDs: Self.chatHeaderTitleIDs, maxDepth: 14),
               let name = axDisplayText(header), !name.isEmpty {
                return name
            }
        }
        // 2. Fallback: Chat -> Block <Name> menu item
        if let menuBar = axElement(axApp, kAXMenuBarAttribute) {
            for topItem in axChildren(menuBar) {
                guard axString(topItem, kAXTitleAttribute)?.caseInsensitiveCompare("Chat") == .orderedSame else { continue }
                for subMenu in axChildren(topItem) {
                    for item in axChildren(subMenu) {
                        if let title = axString(item, kAXTitleAttribute) {
                            if title.hasPrefix("Block ") {
                                return String(title.dropFirst("Block ".count))
                            }
                            if title.hasPrefix("Unblock ") {
                                return String(title.dropFirst("Unblock ".count))
                            }
                        }
                    }
                }
            }
        }
        return nil
    }

    private func findChatVoiceCallButton(in axApp: AXUIElement) -> AXUIElement? {
        for win in axArray(axApp, kAXWindowsAttribute) {
            if let btn = findElement(in: win, matchingIDs: Self.chatVoiceCallButtonIDs, maxDepth: 14) {
                return btn
            }
        }
        return nil
    }

    public func listWindowButtons(maxDepth: Int = 14) throws -> [ButtonInfo] {
        let axApp = try requireAXApp()
        var results: [ButtonInfo] = []
        let wins = axArray(axApp, kAXWindowsAttribute)
        for (idx, w) in wins.enumerated() {
            let wTitle = axString(w, kAXTitleAttribute) ?? ""
            var queue: [(AXUIElement, Int)] = [(w, 0)]
            var qIdx = 0
            while qIdx < queue.count {
                let (node, depth) = queue[qIdx]
                qIdx += 1
                let role = axString(node, kAXRoleAttribute) ?? ""
                if role == "AXButton" || role == "AXPopUpButton" || role == "AXMenuButton" {
                    let ident = axString(node, kAXIdentifierAttribute) ?? ""
                    let title = axString(node, kAXTitleAttribute) ?? ""
                    let desc = axString(node, kAXDescriptionAttribute) ?? ""
                    let help = axString(node, kAXHelpAttribute) ?? ""
                    let enabled = axBool(node, kAXEnabledAttribute) ?? true
                    if !ident.isEmpty || !title.isEmpty || !desc.isEmpty || !help.isEmpty {
                        results.append(ButtonInfo(
                            windowIndex: idx,
                            windowTitle: wTitle,
                            role: role,
                            identifier: ident,
                            title: title,
                            description: desc,
                            help: help,
                            enabled: enabled
                        ))
                    }
                }
                if depth < maxDepth {
                    for child in axChildren(node) {
                        queue.append((child, depth + 1))
                    }
                }
            }
        }
        return results
    }

    public func dumpAXTree(maxDepth: Int = 8, includeMenus: Bool = false) throws -> String {
        let axApp = try requireAXApp()
        var lines: [String] = []
        if includeMenus, let menuBar = axElement(axApp, kAXMenuBarAttribute) {
            lines.append("=== MENU BAR ===")
            dumpNode(menuBar, depth: 0, maxDepth: 4, into: &lines)
        }
        lines.append("=== WINDOWS ===")
        let wins = axArray(axApp, kAXWindowsAttribute)
        for (i, w) in wins.enumerated() {
            lines.append("[Window \(i)] title=\"\(axString(w, kAXTitleAttribute) ?? "")\"")
            dumpNode(w, depth: 1, maxDepth: maxDepth, into: &lines)
        }
        return lines.joined(separator: "\n")
    }

    // MARK: - Outgoing Call Flow (URL Scheme + Native Menu Bar Action)

    /// Opens the exact chat for a phone number using whatsapp://send?phone=<digits> (does NOT place a call).
    public func openChat(e164Digits: String, activate: Bool = true) throws {
        _ = try ensureRunning(activate: activate)
        guard let url = URL(string: "whatsapp://send?phone=\(e164Digits)") else {
            throw NSError(domain: "WhatsAppController", code: 400, userInfo: [
                NSLocalizedDescriptionKey: "Invalid phone digits '\(e164Digits)'."
            ])
        }
        let ok = NSWorkspace.shared.open(url)
        if !ok {
            throw NSError(domain: "WhatsAppController", code: 500, userInfo: [
                NSLocalizedDescriptionKey: "NSWorkspace failed to open \(url.absoluteString)."
            ])
        }
    }

    /// Places a voice call to the given E.164 digits using:
    ///   1. Close any currently open chat via `Chat -> Close Chat` so `NavigationBar_CallButton` resets (eliminates race conditions!)
    ///   2. Native URL scheme `whatsapp://send?phone=<digits>` to open the exact conversation (zero search fragility)
    ///   3. Wait for `NavigationBar_CallButton` (semantic AXIdentifier in chat header) or `Chat -> Voice Call` to become ready,
    ///      checking for "isn't on WhatsApp" alert sheets
    ///   4. Invoke `AXPress` on `NavigationBar_CallButton` (primary) or `Chat -> Voice Call` (fallback) — zero screen coordinates
    public func startVoiceCall(e164Digits: String, openOnly: Bool = false, timeout: TimeInterval = 8.0) throws -> String {
        if openOnly {
            if isAccessibilityTrusted(), let axApp = try? requireAXApp() {
                closeCurrentChatIfOpen(in: axApp)
            }
            try openChat(e164Digits: e164Digits, activate: true)
            if isAccessibilityTrusted() {
                let ready = waitUntil(timeout: min(timeout, 5.0)) {
                    guard let axApp = try? self.requireAXApp() else { return false }
                    if self.hasWhatsAppErrorAlert(in: axApp) { return true }
                    if let btn = self.findChatVoiceCallButton(in: axApp), self.axBool(btn, kAXEnabledAttribute) != false {
                        return true
                    }
                    if let item = self.findMenuItem(in: axApp, menuTitle: "Chat", itemTitles: ["Voice Call", "Audio Call", "Start Voice Call"]),
                       self.axBool(item, kAXEnabledAttribute) == true {
                        return true
                    }
                    return false
                }
                if let axApp = try? requireAXApp(), hasWhatsAppErrorAlert(in: axApp) {
                    throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
                        NSLocalizedDescriptionKey: "WhatsApp reported an alert/error for +\(e164Digits) (number may not be on WhatsApp)."
                    ])
                }
                let chatName = currentOpenChatName() ?? "unknown"
                let btnDesc = (try? requireAXApp()).flatMap { findChatVoiceCallButton(in: $0) }.flatMap { axDisplayText($0) } ?? "none"
                return "Opened chat for +\(e164Digits) (open-only; openChat=\"\(chatName)\", callButton=\"\(btnDesc)\", ready=\(ready))."
            }
            return "Opened chat for +\(e164Digits) (open-only; grant Accessibility permission to inspect/trigger Voice Call)."
        }

        let axApp = try requireAXApp()

        // Ensure no call is already in progress
        let current = getStatus()
        if current.phase == .active || current.phase == .outgoing || current.phase == .incoming {
            throw NSError(domain: "WhatsAppController", code: 409, userInfo: [
                NSLocalizedDescriptionKey: "Cannot start a new call while current call phase is '\(current.phase.rawValue)'."
            ])
        }

        // Step 1: Close any currently open chat so NavigationBar_CallButton disappears first.
        // This guarantees we never accidentally call a previously open chat!
        let closedPrior = closeCurrentChatIfOpen(in: axApp)
        let priorHeader = closedPrior ? nil : currentOpenChatName()

        // Step 2: Open exact target chat via URL scheme
        try openChat(e164Digits: e164Digits, activate: true)
        if !closedPrior && priorHeader != nil {
            // Give URL navigation a moment to switch away from the prior chat if Close Chat wasn't available
            _ = waitUntil(timeout: 1.2, interval: 0.1) {
                self.currentOpenChatName() != priorHeader
            }
        }

        // Step 3: Wait for target chat to load and NavigationBar_CallButton (or Chat -> Voice Call) to become available
        var callButtonToPress: AXUIElement?
        var menuItemToPress: AXUIElement?
        let ready = waitUntil(timeout: timeout) {
            if self.hasWhatsAppErrorAlert(in: axApp) {
                return true
            }
            if let btn = self.findChatVoiceCallButton(in: axApp), self.axBool(btn, kAXEnabledAttribute) != false {
                callButtonToPress = btn
                return true
            }
            if let item = self.findMenuItem(in: axApp, menuTitle: "Chat", itemTitles: ["Voice Call", "Audio Call", "Start Voice Call"]),
               self.axBool(item, kAXEnabledAttribute) == true {
                menuItemToPress = item
                return true
            }
            return false
        }

        if hasWhatsAppErrorAlert(in: axApp) {
            throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "WhatsApp displayed an alert for +\(e164Digits) (number may not be registered on WhatsApp)."
            ])
        }

        guard ready, (callButtonToPress != nil || menuItemToPress != nil) else {
            throw NSError(domain: "WhatsAppController", code: 504, userInfo: [
                NSLocalizedDescriptionKey: "Timed out waiting for Voice Call button/menu to become enabled for +\(e164Digits)."
            ])
        }

        let openedName = currentOpenChatName()

        // Step 4: Trigger semantic AXPress (prefer in-window NavigationBar_CallButton, fallback to Chat -> Voice Call menu)
        let triggerSource: String
        if let btn = callButtonToPress {
            try performPress(btn, label: "NavigationBar_CallButton")
            triggerSource = "NavigationBar_CallButton"
        } else {
            try performPress(menuItemToPress!, label: "Chat -> Voice Call")
            triggerSource = "Chat -> Voice Call"
        }

        // Step 5: Verify Call Window or Call -> End Call becomes active
        let started = waitUntil(timeout: 5.0) {
            let st = self.getStatus()
            return st.hasCallWindow || st.canEndCallViaMenu == true
        }
        let targetDesc = openedName.map { "+\(e164Digits) (\($0))" } ?? "+\(e164Digits)"
        return started
            ? "Voice call initiated to \(targetDesc) via \(triggerSource)."
            : "Triggered \(triggerSource) for \(targetDesc) (call window did not appear within 5s — check WhatsApp)."
    }

    @discardableResult
    private func closeCurrentChatIfOpen(in axApp: AXUIElement) -> Bool {
        guard let closeChat = findMenuItem(in: axApp, menuTitle: "Chat", itemTitles: ["Close Chat"]),
              axBool(closeChat, kAXEnabledAttribute) == true else {
            return false
        }
        _ = AXUIElementPerformAction(closeChat, kAXPressAction as CFString)
        return waitUntil(timeout: 2.0, interval: 0.1) {
            return self.findChatVoiceCallButton(in: axApp) == nil
        }
    }

    // MARK: - Active / Incoming Call Controls

    public func answerIncomingCall() throws -> String {
        let axApp = try requireAXApp()

        // 1. Prefer the semantic Accept button inside WhatsApp's Call Window (CatalystIncomingCallControlsView)
        if let cw = findCallWindow(in: axApp) {
            if let btn = findElement(in: cw, matchingIDs: Self.acceptButtonIDs)
                ?? findButton(in: cw, matchingTitles: ["Accept", "Answer", "Accept voice call", "Accept call", "Join"]) {
                try performPress(btn, label: "Accept Call button")
                return "Answered incoming call via WhatsApp call window."
            }
        }

        // 2. Fallback: Notification Center banner Accept button/action
        if let banner = findWhatsAppIncomingNotificationBanner() {
            if let acceptBtn = findButton(in: banner, matchingTitles: ["Accept", "Answer"]) {
                try performPress(acceptBtn, label: "Notification Accept button")
                return "Answered incoming call via macOS Notification banner."
            }
            // Check custom AXActions on the notification banner itself
            for action in axActions(banner) where action.lowercased().contains("accept") || action.lowercased().contains("answer") {
                let err = AXUIElementPerformAction(banner, action as CFString)
                if err == .success {
                    return "Answered incoming call via Notification action '\(action)'."
                }
            }
        }

        throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
            NSLocalizedDescriptionKey: "No incoming call found to answer."
        ])
    }

    public func declineIncomingCall() throws -> String {
        let axApp = try requireAXApp()

        if let cw = findCallWindow(in: axApp) {
            if let btn = findElement(in: cw, matchingIDs: Self.declineButtonIDs)
                ?? findButton(in: cw, matchingTitles: ["Decline", "Ignore", "Reject"]) {
                try performPress(btn, label: "Decline Call button")
                return "Declined incoming call via WhatsApp call window."
            }
        }

        if let banner = findWhatsAppIncomingNotificationBanner() {
            if let declineBtn = findButton(in: banner, matchingTitles: ["Decline", "Ignore", "Close"]) {
                try performPress(declineBtn, label: "Notification Decline button")
                return "Declined incoming call via macOS Notification banner."
            }
            for action in axActions(banner) where action.lowercased().contains("decline") || action.lowercased().contains("ignore") {
                let err = AXUIElementPerformAction(banner, action as CFString)
                if err == .success {
                    return "Declined incoming call via Notification action '\(action)'."
                }
            }
        }

        throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
            NSLocalizedDescriptionKey: "No incoming call found to decline."
        ])
    }

    public func endCall() throws -> String {
        let axApp = try requireAXApp()

        // 1. Primary: native macOS Menu Bar `Call -> End Call` (backed by callMenuDidEndCall)
        if let endMenu = findMenuItem(in: axApp, menuTitle: "Call", itemTitles: ["End Call", "Leave Call"]),
           axBool(endMenu, kAXEnabledAttribute) == true {
            try performPress(endMenu, label: "Call -> End Call")
            return "Ended call via Call -> End Call menu."
        }

        // 2. Fallback: semantic End Call button inside Call Window
        if let cw = findCallWindow(in: axApp),
           let btn = findElement(in: cw, matchingIDs: Self.endCallButtonIDs)
            ?? findButton(in: cw, matchingTitles: ["End call", "End Call", "Leave", "Cancel"]) {
            try performPress(btn, label: "End Call button")
            return "Ended call via Call Window button."
        }

        throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
            NSLocalizedDescriptionKey: "No active call found to end."
        ])
    }

    public func setMute(mode: String) throws -> String {
        let axApp = try requireAXApp()
        let status = getStatus()

        if mode == "on" && status.isMuted == true { return "Already muted." }
        if mode == "off" && status.isMuted == false { return "Already unmuted." }

        if let muteMenu = findMenuItem(in: axApp, menuTitle: "Call", itemTitles: ["Mute Microphone", "Unmute Microphone", "Mute", "Unmute"]),
           axBool(muteMenu, kAXEnabledAttribute) == true {
            try performPress(muteMenu, label: "Call -> Mute Microphone")
            let after = getStatus().isMuted
            return "Toggled mute via Call menu (muted=\(after.map(String.init) ?? "unknown"))."
        }

        if let cw = findCallWindow(in: axApp),
           let btn = findElement(in: cw, matchingIDs: Self.muteButtonIDs)
            ?? findButton(in: cw, matchingTitles: ["Mute", "Unmute", "Turn off microphone", "Turn on microphone"]) {
            try performPress(btn, label: "Mute button")
            return "Toggled mute via Call Window button."
        }

        throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
            NSLocalizedDescriptionKey: "No active call mute control available."
        ])
    }

    // MARK: - Event-driven Observer (AXObserver)

    public func startObserving(onStateChange: @escaping (CallStatus) -> Void) throws -> AXObserver? {
        let app = try ensureRunning(activate: false)
        guard isAccessibilityTrusted() else {
            throw NSError(domain: "WhatsAppController", code: 403, userInfo: [
                NSLocalizedDescriptionKey: "Accessibility permission is required for event-driven call monitoring."
            ])
        }

        let ctx = ObserverContext(controller: self, callback: onStateChange)
        let refcon = Unmanaged.passRetained(ctx).toOpaque()

        var observer: AXObserver?
        let err = AXObserverCreate(app.processIdentifier, { _, _, _, refcon in
            guard let refcon = refcon else { return }
            let ctx = Unmanaged<ObserverContext>.fromOpaque(refcon).takeUnretainedValue()
            ctx.emitIfChanged()
        }, &observer)

        guard err == .success, let obs = observer else {
            Unmanaged<ObserverContext>.fromOpaque(refcon).release()
            throw NSError(domain: "WhatsAppController", code: Int(err.rawValue), userInfo: [
                NSLocalizedDescriptionKey: "AXObserverCreate failed (\(err.rawValue))."
            ])
        }

        let axApp = AXUIElementCreateApplication(app.processIdentifier)
        let notifications: [String] = [
            kAXWindowCreatedNotification,
            kAXUIElementDestroyedNotification,
            kAXFocusedWindowChangedNotification,
            kAXMainWindowChangedNotification,
            kAXTitleChangedNotification
        ]
        for notif in notifications {
            AXObserverAddNotification(obs, axApp, notif as CFString, refcon)
        }
        CFRunLoopAddSource(CFRunLoopGetCurrent(), AXObserverGetRunLoopSource(obs), .defaultMode)

        // Emit initial status immediately
        ctx.emitIfChanged()
        return obs
    }

    private final class ObserverContext {
        let controller: WhatsAppController
        let callback: (CallStatus) -> Void
        var lastKey: String = ""

        init(controller: WhatsAppController, callback: @escaping (CallStatus) -> Void) {
            self.controller = controller
            self.callback = callback
        }

        func emitIfChanged() {
            let st = controller.getStatus()
            let key = "\(st.phase.rawValue)|\(st.peerName ?? "")|\(st.statusText ?? "")|\(st.isMuted.map(String.init) ?? "")|\(st.hasCallWindow)|\(st.hasIncomingNotification)"
            if key != lastKey {
                lastKey = key
                callback(st)
            }
        }
    }

    // MARK: - AX Tree Search Helpers

    private func requireAXApp() throws -> AXUIElement {
        guard isAccessibilityTrusted() else {
            throw NSError(domain: "WhatsAppController", code: 403, userInfo: [
                NSLocalizedDescriptionKey: "Accessibility permission not granted. Open System Settings -> Privacy & Security -> Accessibility and allow your terminal / wa-phone binary."
            ])
        }
        guard let app = runningApp() else {
            throw NSError(domain: "WhatsAppController", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "WhatsApp is not currently running."
            ])
        }
        return AXUIElementCreateApplication(app.processIdentifier)
    }

    private func findMenuItem(in axApp: AXUIElement, menuTitle: String, itemTitles: [String], populateIfEmpty: Bool = false) -> AXUIElement? {
        guard let menuBar = axElement(axApp, kAXMenuBarAttribute) else { return nil }
        for topItem in axChildren(menuBar) {
            guard let t = axString(topItem, kAXTitleAttribute),
                  t.caseInsensitiveCompare(menuTitle) == .orderedSame else { continue }
            var subMenus = axChildren(topItem)
            let hasItems = subMenus.contains { !axChildren($0).isEmpty }
            if !hasItems && populateIfEmpty {
                // AppKit / Mac Catalyst lazily populates dynamic menus on first open,
                // and AXPress on a menu bar item requires WhatsApp to own the active menu bar.
                // On macOS 14+, NSRunningApplication.activate() from a background CLI is ignored,
                // so open whatsapp://app via NSWorkspace to reliably bring WhatsApp frontmost.
                let prevApp = NSWorkspace.shared.frontmostApplication
                if let waApp = runningApp(), prevApp?.processIdentifier != waApp.processIdentifier {
                    if let url = URL(string: "whatsapp://app") {
                        NSWorkspace.shared.open(url)
                    }
                    _ = waitUntil(timeout: 1.5, interval: 0.05) {
                        NSWorkspace.shared.frontmostApplication?.bundleIdentifier == Self.bundleID
                    }
                    Thread.sleep(forTimeInterval: 0.15)
                }
                _ = AXUIElementPerformAction(topItem, kAXPressAction as CFString)
                _ = waitUntil(timeout: 1.0, interval: 0.05) {
                    self.axChildren(topItem).contains { !self.axChildren($0).isEmpty }
                }
                subMenus = axChildren(topItem)
                // Dismiss menu bar popup cleanly after forcing population
                _ = AXUIElementPerformAction(topItem, kAXCancelAction as CFString)
                if let prev = prevApp, prev.bundleIdentifier != Self.bundleID, let prevURL = prev.bundleURL {
                    NSWorkspace.shared.open(prevURL)
                }
            }
            for subMenu in subMenus {
                for item in axChildren(subMenu) {
                    if let title = axString(item, kAXTitleAttribute),
                       itemTitles.contains(where: { $0.caseInsensitiveCompare(title) == .orderedSame }) {
                        return item
                    }
                }
            }
        }
        return nil
    }

    private func listSubmenuItems(in axApp: AXUIElement, menuTitle: String, submenuTitle: String) -> [MenuItemInfo] {
        guard let parentItem = findMenuItem(in: axApp, menuTitle: menuTitle, itemTitles: [submenuTitle], populateIfEmpty: true) else {
            return []
        }
        var results: [MenuItemInfo] = []
        for child in axChildren(parentItem) {
            if axString(child, kAXRoleAttribute) == "AXMenu" {
                collectMenuItems(from: child, path: "\(menuTitle) > \(submenuTitle)", into: &results)
            }
        }
        return results
    }

    private func findSubmenuItemMatching(in axApp: AXUIElement, menuTitle: String, submenuTitle: String, query: String) -> (String, AXUIElement)? {
        guard let parentItem = findMenuItem(in: axApp, menuTitle: menuTitle, itemTitles: [submenuTitle], populateIfEmpty: true) else {
            return nil
        }
        let q = query.lowercased()
        let wantsSystem = q.contains("system")
        var preferredSubstring: (String, AXUIElement)? = nil
        var anySubstring: (String, AXUIElement)? = nil
        for child in axChildren(parentItem) where axString(child, kAXRoleAttribute) == "AXMenu" {
            for item in axChildren(child) {
                guard let title = axString(item, kAXTitleAttribute), !title.isEmpty else { continue }
                let lower = title.lowercased()
                let isSystemItem = lower.hasPrefix("use system setting")
                if lower == q { return (title, item) }
                if lower.contains(q) {
                    if !isSystemItem || wantsSystem {
                        if preferredSubstring == nil { preferredSubstring = (title, item) }
                    } else if anySubstring == nil {
                        anySubstring = (title, item)
                    }
                }
            }
        }
        return preferredSubstring ?? anySubstring
    }

    private func findCallWindow(in axApp: AXUIElement) -> AXUIElement? {
        let windows = axArray(axApp, kAXWindowsAttribute)
        // Prefer any window containing explicit CallUI_* / Accept / Decline / End identifiers
        let allCallIDs = Self.acceptButtonIDs
            .union(Self.declineButtonIDs)
            .union(Self.endCallButtonIDs)
            .union(["CallUI_WACallView", "CallUI_HeaderViewTitle", "CallUI_MuteButton"])

        for w in windows {
            if findElement(in: w, matchingIDs: allCallIDs) != nil {
                return w
            }
            if let title = axString(w, kAXTitleAttribute)?.lowercased(),
               (title.contains("call") || title.contains("ringing")) {
                return w
            }
        }
        return nil
    }

    private func hasWhatsAppErrorAlert(in axApp: AXUIElement) -> Bool {
        for w in axArray(axApp, kAXWindowsAttribute) {
            if let role = axString(w, kAXSubroleAttribute), role == "AXDialog" || role == "AXSheet" {
                if let text = collectStaticText(in: w, maxDepth: 6).lowercased() as String?,
                   (text.contains("isn't on whatsapp") || text.contains("not on whatsapp") || text.contains("invalid") || text.contains("couldn't")) {
                    return true
                }
            }
            for sheet in axArray(w, "AXSheets") {
                let text = collectStaticText(in: sheet, maxDepth: 6).lowercased()
                if text.contains("isn't on whatsapp") || text.contains("not on whatsapp") || text.contains("invalid") || text.contains("couldn't") {
                    return true
                }
            }
        }
        return false
    }

    private func findWhatsAppIncomingNotificationBanner() -> AXUIElement? {
        guard let ncApp = NSWorkspace.shared.runningApplications.first(where: { $0.bundleIdentifier == "com.apple.notificationcenterui" }) else {
            return nil
        }
        let axNC = AXUIElementCreateApplication(ncApp.processIdentifier)
        for win in axArray(axNC, kAXWindowsAttribute) {
            let text = collectStaticText(in: win, maxDepth: 8).lowercased()
            if text.contains("whatsapp") && (text.contains("incoming") || text.contains("voice call") || text.contains("video call")) {
                return win
            }
        }
        return nil
    }

    private func findElement(in root: AXUIElement, matchingIDs ids: Set<String>, maxDepth: Int = 14) -> AXUIElement? {
        var queue: [(AXUIElement, Int)] = [(root, 0)]
        var idx = 0
        while idx < queue.count {
            let (node, depth) = queue[idx]
            idx += 1
            if let ident = axString(node, kAXIdentifierAttribute), ids.contains(ident) {
                return node
            }
            if depth < maxDepth {
                for child in axChildren(node) {
                    queue.append((child, depth + 1))
                }
            }
        }
        return nil
    }

    private func findButton(in root: AXUIElement, matchingTitles titles: [String], maxDepth: Int = 14) -> AXUIElement? {
        let lowerTitles = Set(titles.map { $0.lowercased() })
        var queue: [(AXUIElement, Int)] = [(root, 0)]
        var idx = 0
        while idx < queue.count {
            let (node, depth) = queue[idx]
            idx += 1
            let role = axString(node, kAXRoleAttribute) ?? ""
            if role == "AXButton" || role == "AXMenuItem" {
                let candidates = [
                    axString(node, kAXTitleAttribute),
                    axString(node, kAXDescriptionAttribute),
                    axString(node, kAXHelpAttribute)
                ].compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() }
                if candidates.contains(where: { lowerTitles.contains($0) }) {
                    return node
                }
            }
            if depth < maxDepth {
                for child in axChildren(node) {
                    queue.append((child, depth + 1))
                }
            }
        }
        return nil
    }

    private func collectStaticText(in root: AXUIElement, maxDepth: Int) -> String {
        var texts: [String] = []
        var queue: [(AXUIElement, Int)] = [(root, 0)]
        var idx = 0
        while idx < queue.count {
            let (node, depth) = queue[idx]
            idx += 1
            if let role = axString(node, kAXRoleAttribute), role == "AXStaticText" {
                if let val = axString(node, kAXValueAttribute), !val.isEmpty { texts.append(val) }
                if let t = axString(node, kAXTitleAttribute), !t.isEmpty { texts.append(t) }
            }
            if depth < maxDepth {
                for child in axChildren(node) {
                    queue.append((child, depth + 1))
                }
            }
        }
        return texts.joined(separator: " ")
    }

    private func performPress(_ element: AXUIElement, label: String) throws {
        let err = AXUIElementPerformAction(element, kAXPressAction as CFString)
        if err != .success {
            throw NSError(domain: "WhatsAppController", code: Int(err.rawValue), userInfo: [
                NSLocalizedDescriptionKey: "AXPress failed on \(label) (AXError=\(err.rawValue))."
            ])
        }
    }

    private func waitUntil(timeout: TimeInterval, interval: TimeInterval = 0.2, condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if condition() { return true }
            Thread.sleep(forTimeInterval: interval)
        }
        return condition()
    }

    private func dumpNode(_ el: AXUIElement, depth: Int, maxDepth: Int, into lines: inout [String]) {
        let indent = String(repeating: "  ", count: depth)
        let role = axString(el, kAXRoleAttribute) ?? "?"
        let subrole = axString(el, kAXSubroleAttribute)
        let id = axString(el, kAXIdentifierAttribute)
        let title = axString(el, kAXTitleAttribute)
        let desc = axString(el, kAXDescriptionAttribute)
        let val = axString(el, kAXValueAttribute)
        let enabled = axBool(el, kAXEnabledAttribute)
        let actions = axActions(el)

        var parts = [role]
        if let s = subrole, !s.isEmpty { parts.append("sub=\(s)") }
        if let i = id, !i.isEmpty { parts.append("id=\"\(i)\"") }
        if let t = title, !t.isEmpty { parts.append("title=\"\(t.prefix(60))\"") }
        if let d = desc, !d.isEmpty { parts.append("desc=\"\(d.prefix(60))\"") }
        if let v = val, !v.isEmpty, role == "AXStaticText" || role == "AXTextField" { parts.append("val=\"\(v.prefix(60))\"") }
        if enabled == false { parts.append("disabled") }
        if !actions.isEmpty && (role == "AXButton" || role == "AXMenuItem") { parts.append("actions=\(actions)") }
        lines.append("\(indent)\(parts.joined(separator: " "))")

        guard depth < maxDepth else { return }
        let children = axChildren(el)
        for child in children.prefix(40) {
            dumpNode(child, depth: depth + 1, maxDepth: maxDepth, into: &lines)
        }
        if children.count > 40 {
            lines.append("\(indent)  ... (\(children.count - 40) more children)")
        }
    }

    // MARK: - Low-level AX Attribute Getters

    private func axValue(_ el: AXUIElement, _ attr: String) -> AnyObject? {
        var val: AnyObject?
        return AXUIElementCopyAttributeValue(el, attr as CFString, &val) == .success ? val : nil
    }

    private func axString(_ el: AXUIElement, _ attr: String) -> String? {
        axValue(el, attr) as? String
    }

    private func axDisplayText(_ el: AXUIElement) -> String? {
        for attr in [kAXValueAttribute, kAXTitleAttribute, kAXDescriptionAttribute] {
            if let s = axString(el, attr), !s.isEmpty { return s }
        }
        return nil
    }

    private func axBool(_ el: AXUIElement, _ attr: String) -> Bool? {
        (axValue(el, attr) as? NSNumber)?.boolValue
    }

    private func axInt(_ el: AXUIElement, _ attr: String) -> Int? {
        (axValue(el, attr) as? NSNumber)?.intValue
    }

    private func axElement(_ el: AXUIElement, _ attr: String) -> AXUIElement? {
        guard let v = axValue(el, attr), CFGetTypeID(v) == AXUIElementGetTypeID() else { return nil }
        return (v as! AXUIElement)
    }

    private func axArray(_ el: AXUIElement, _ attr: String) -> [AXUIElement] {
        (axValue(el, attr) as? [AXUIElement]) ?? []
    }

    private func axChildren(_ el: AXUIElement) -> [AXUIElement] {
        axArray(el, kAXChildrenAttribute)
    }

    private func axActions(_ el: AXUIElement) -> [String] {
        var names: CFArray?
        return AXUIElementCopyActionNames(el, &names) == .success ? ((names as? [String]) ?? []) : []
    }

    private func formatShortcut(char: String?, modifiers: Int?) -> String? {
        guard let c = char, !c.isEmpty else { return nil }
        let mods = modifiers ?? 0
        // AXMenuItemCmdModifiers bitmask: 0=Cmd, 1=Shift+Cmd, 2=Opt+Cmd, 4=Ctrl+Cmd, 8=no Cmd
        var prefix = ""
        if (mods & 4) != 0 { prefix += "⌃" }
        if (mods & 2) != 0 { prefix += "⌥" }
        if (mods & 1) != 0 { prefix += "⇧" }
        if (mods & 8) == 0 { prefix += "⌘" }
        return prefix + c
    }
}
