import Foundation
import Contacts

public struct SpeedDialEntry: Codable {
    public let key: String
    public let name: String
    public let phone: String
}

public struct SpeedDialConfig: Codable {
    public var defaultCountryCode: String
    public var bluetoothAudioDevice: String?
    public var entries: [SpeedDialEntry]

    public static var `default`: SpeedDialConfig {
        SpeedDialConfig(defaultCountryCode: "1", bluetoothAudioDevice: nil, entries: [])
    }
}

public struct ResolvedTarget: Codable {
    public let input: String
    public let source: String          // "speed_dial_key", "speed_dial_name", "phone_number", "macos_contacts"
    public let displayName: String?
    public let rawPhone: String
    public let e164Digits: String      // digits only (no '+'), ready for whatsapp://send?phone=<digits>
    public let whatsappURL: String
}

public struct ContactMatch: Codable {
    public let name: String
    public let phones: [String]
}

public final class SpeedDialManager {
    public let configURL: URL

    public init(configURL: URL) {
        self.configURL = configURL
    }

    public func loadConfig() -> SpeedDialConfig {
        guard let data = try? Data(contentsOf: configURL),
              let cfg = try? JSONDecoder().decode(SpeedDialConfig.self, from: data) else {
            return .default
        }
        return cfg
    }

    public func saveConfig(_ config: SpeedDialConfig) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        let data = try encoder.encode(config)
        try data.write(to: configURL, options: .atomic)
    }

    public func addEntry(key: String, name: String, phone: String) throws -> SpeedDialEntry {
        var cfg = loadConfig()
        cfg.entries.removeAll { $0.key.lowercased() == key.lowercased() }
        let entry = SpeedDialEntry(key: key, name: name, phone: phone)
        cfg.entries.append(entry)
        cfg.entries.sort { $0.key.localizedStandardCompare($1.key) == .orderedAscending }
        try saveConfig(cfg)
        return entry
    }

    public func removeEntry(key: String) throws -> Bool {
        var cfg = loadConfig()
        let before = cfg.entries.count
        cfg.entries.removeAll { $0.key.lowercased() == key.lowercased() }
        if cfg.entries.count == before { return false }
        try saveConfig(cfg)
        return true
    }

    /// Normalize a phone number string to WhatsApp E.164 digits (no leading '+', spaces, or punctuation).
    public static func normalizeToDigits(_ raw: String, defaultCountryCode: String = "1") -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        let hadPlus = trimmed.hasPrefix("+")
        let digits = trimmed.filter { $0.isNumber }
        guard digits.count >= 7 else { return nil }

        // Handle international prefix "00..." -> strip "00"
        if !hadPlus && digits.hasPrefix("00") && digits.count > 9 {
            return String(digits.dropFirst(2))
        }
        // If explicit '+', trust country code as given
        if hadPlus {
            return digits
        }
        // 10-digit local North American number when defaultCountryCode == "1"
        if defaultCountryCode == "1" && digits.count == 10 {
            return "1" + digits
        }
        // 11-digit starting with defaultCountryCode
        if digits.hasPrefix(defaultCountryCode) && digits.count >= 11 {
            return digits
        }
        return digits
    }

    /// Resolve an input (speed dial key like "1" or "*1", alias name, raw phone number, or macOS Contact name).
    public func resolve(_ input: String, searchContacts: Bool = true) throws -> ResolvedTarget {
        let trimmed = input.trimmingCharacters(in: .whitespacesAndNewlines)
        let cfg = loadConfig()

        // 1. Exact speed-dial key match (e.g., "1", "01", "*1")
        if let entry = cfg.entries.first(where: { $0.key.caseInsensitiveCompare(trimmed) == .orderedSame }) {
            guard let digits = Self.normalizeToDigits(entry.phone, defaultCountryCode: cfg.defaultCountryCode) else {
                throw NSError(domain: "SpeedDial", code: 400, userInfo: [
                    NSLocalizedDescriptionKey: "Speed dial entry '\(entry.key)' has invalid phone '\(entry.phone)'."
                ])
            }
            return ResolvedTarget(
                input: trimmed,
                source: "speed_dial_key",
                displayName: entry.name,
                rawPhone: entry.phone,
                e164Digits: digits,
                whatsappURL: "whatsapp://send?phone=\(digits)"
            )
        }

        // 2. Speed-dial contact name match (case-insensitive exact or prefix)
        if let entry = cfg.entries.first(where: { $0.name.caseInsensitiveCompare(trimmed) == .orderedSame })
            ?? cfg.entries.first(where: { $0.name.lowercased().hasPrefix(trimmed.lowercased()) }) {
            guard let digits = Self.normalizeToDigits(entry.phone, defaultCountryCode: cfg.defaultCountryCode) else {
                throw NSError(domain: "SpeedDial", code: 400, userInfo: [
                    NSLocalizedDescriptionKey: "Speed dial entry '\(entry.name)' has invalid phone '\(entry.phone)'."
                ])
            }
            return ResolvedTarget(
                input: trimmed,
                source: "speed_dial_name",
                displayName: entry.name,
                rawPhone: entry.phone,
                e164Digits: digits,
                whatsappURL: "whatsapp://send?phone=\(digits)"
            )
        }

        // 3. Direct phone number (contains >= 7 digits and only phone-number characters)
        let allowedPhoneChars = CharacterSet(charactersIn: "0123456789+-(). ")
        if trimmed.unicodeScalars.allSatisfy({ allowedPhoneChars.contains($0) }),
           let digits = Self.normalizeToDigits(trimmed, defaultCountryCode: cfg.defaultCountryCode) {
            return ResolvedTarget(
                input: trimmed,
                source: "phone_number",
                displayName: nil,
                rawPhone: trimmed,
                e164Digits: digits,
                whatsappURL: "whatsapp://send?phone=\(digits)"
            )
        }

        // 4. macOS Contacts.framework search
        if searchContacts {
            let matches = try searchMacOSContacts(query: trimmed)
            if matches.count == 1, let firstPhone = matches[0].phones.first,
               let digits = Self.normalizeToDigits(firstPhone, defaultCountryCode: cfg.defaultCountryCode) {
                return ResolvedTarget(
                    input: trimmed,
                    source: "macos_contacts",
                    displayName: matches[0].name,
                    rawPhone: firstPhone,
                    e164Digits: digits,
                    whatsappURL: "whatsapp://send?phone=\(digits)"
                )
            } else if matches.count > 1 {
                let summary = matches.prefix(5).map { "\($0.name) (\($0.phones.first ?? "no phone"))" }.joined(separator: ", ")
                throw NSError(domain: "SpeedDial", code: 300, userInfo: [
                    NSLocalizedDescriptionKey: "Ambiguous contact '\(trimmed)'. Matches: \(summary). Be more specific or add a speed-dial entry."
                ])
            }
        }

        throw NSError(domain: "SpeedDial", code: 404, userInfo: [
            NSLocalizedDescriptionKey: "Could not resolve '\(trimmed)' as a speed-dial entry, phone number, or macOS Contact."
        ])
    }

    public func searchMacOSContacts(query: String) throws -> [ContactMatch] {
        let status = CNContactStore.authorizationStatus(for: .contacts)
        let store = CNContactStore()

        if status == .notDetermined {
            let sem = DispatchSemaphore(value: 0)
            var granted = false
            store.requestAccess(for: .contacts) { ok, _ in
                granted = ok
                sem.signal()
            }
            _ = sem.wait(timeout: .now() + 10)
            if !granted {
                throw NSError(domain: "Contacts", code: 403, userInfo: [
                    NSLocalizedDescriptionKey: "macOS Contacts permission not granted. Enable in System Settings -> Privacy & Security -> Contacts."
                ])
            }
        } else if status != .authorized {
            throw NSError(domain: "Contacts", code: 403, userInfo: [
                NSLocalizedDescriptionKey: "macOS Contacts access denied/restricted (status=\(status.rawValue))."
            ])
        }

        let keys: [CNKeyDescriptor] = [
            CNContactGivenNameKey as CNKeyDescriptor,
            CNContactFamilyNameKey as CNKeyDescriptor,
            CNContactOrganizationNameKey as CNKeyDescriptor,
            CNContactPhoneNumbersKey as CNKeyDescriptor
        ]
        let predicate = CNContact.predicateForContacts(matchingName: query)
        let contacts = try store.unifiedContacts(matching: predicate, keysToFetch: keys)
        return contacts.compactMap { c in
            let fullName = [c.givenName, c.familyName].filter { !$0.isEmpty }.joined(separator: " ")
            let name = fullName.isEmpty ? c.organizationName : fullName
            let phones = c.phoneNumbers.map { $0.value.stringValue }.filter { !$0.isEmpty }
            guard !phones.isEmpty else { return nil }
            return ContactMatch(name: name.isEmpty ? phones[0] : name, phones: phones)
        }
    }
}
