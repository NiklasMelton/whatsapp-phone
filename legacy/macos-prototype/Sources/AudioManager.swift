import Foundation
import CoreAudio

public struct AudioDeviceInfo: Codable {
    public let id: AudioDeviceID
    public let name: String
    public let uid: String
    public let transport: String
    public let inputStreams: Int
    public let outputStreams: Int
    public let isDefaultInput: Bool
    public let isDefaultOutput: Bool
    public let isDefaultSystemOutput: Bool

    public var isBluetooth: Bool {
        transport == "blue" || transport == "blle" ||
            (transport != "bltn" && (name.lowercased().contains("bluetooth") || name.lowercased().contains("hands-free")))
    }
}

public struct SavedAudioDefaults: Codable {
    public let inputUID: String?
    public let outputUID: String?
    public let inputName: String?
    public let outputName: String?
    public let savedAt: String
}

public final class AudioManager {
    private let statePath: URL
    private var deviceListListener: AudioObjectPropertyListenerBlock?

    public init(stateDirectory: URL) {
        self.statePath = stateDirectory.appendingPathComponent(".saved_audio_defaults.json")
    }

    public func listDevices() -> [AudioDeviceInfo] {
        var propAddr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dataSize: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize) == noErr else {
            return []
        }
        let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
        guard count > 0 else { return [] }
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &propAddr, 0, nil, &dataSize, &ids) == noErr else {
            return []
        }

        let defIn = getDefaultDeviceID(kAudioHardwarePropertyDefaultInputDevice)
        let defOut = getDefaultDeviceID(kAudioHardwarePropertyDefaultOutputDevice)
        let defSys = getDefaultDeviceID(kAudioHardwarePropertyDefaultSystemOutputDevice)

        return ids.map { dev in
            AudioDeviceInfo(
                id: dev,
                name: getStringProperty(dev, kAudioObjectPropertyName) ?? "Unknown",
                uid: getStringProperty(dev, kAudioDevicePropertyDeviceUID) ?? "",
                transport: fourCCString(getUInt32Property(dev, kAudioDevicePropertyTransportType) ?? 0),
                inputStreams: getStreamCount(dev, scope: kAudioDevicePropertyScopeInput),
                outputStreams: getStreamCount(dev, scope: kAudioDevicePropertyScopeOutput),
                isDefaultInput: dev == defIn,
                isDefaultOutput: dev == defOut,
                isDefaultSystemOutput: dev == defSys
            )
        }
    }

    public func findMatchingDevices(query: String) -> (input: AudioDeviceInfo?, output: AudioDeviceInfo?) {
        let devices = listDevices()
        let q = query.lowercased()

        // Match by exact UID first, then case-insensitive name substring.
        // Note: Some Bluetooth HFP devices expose separate input and output AudioDeviceIDs with the same name!
        let exactUID = devices.filter { $0.uid.lowercased() == q }
        let matched = exactUID.isEmpty ? devices.filter {
            $0.name.lowercased().contains(q) || $0.uid.lowercased().contains(q)
        } : exactUID

        // Prefer devices with both in/out, otherwise pick best input and best output matching query.
        let inputDev = matched.first(where: { $0.inputStreams > 0 && $0.outputStreams > 0 })
            ?? matched.first(where: { $0.inputStreams > 0 })
        let outputDev = matched.first(where: { $0.outputStreams > 0 && $0.inputStreams > 0 })
            ?? matched.first(where: { $0.outputStreams > 0 })
        return (inputDev, outputDev)
    }

    public func findFirstBluetoothPhoneDevice() -> (input: AudioDeviceInfo?, output: AudioDeviceInfo?) {
        let devices = listDevices().filter { $0.transport == "blue" || $0.transport == "blle" }
        let inputDev = devices.first(where: { $0.inputStreams > 0 })
        let outputDev = devices.first(where: { $0.outputStreams > 0 })
        return (inputDev, outputDev)
    }

    @discardableResult
    public func saveCurrentDefaultsIfNotSaved() -> SavedAudioDefaults? {
        if FileManager.default.fileExists(atPath: statePath.path) {
            return loadSavedDefaults()
        }
        let devices = listDevices()
        let curIn = devices.first(where: { $0.isDefaultInput })
        let curOut = devices.first(where: { $0.isDefaultOutput })
        let saved = SavedAudioDefaults(
            inputUID: curIn?.uid,
            outputUID: curOut?.uid,
            inputName: curIn?.name,
            outputName: curOut?.name,
            savedAt: ISO8601DateFormatter().string(from: Date())
        )
        if let data = try? JSONEncoder().encode(saved) {
            try? data.write(to: statePath, options: .atomic)
        }
        return saved
    }

    public func loadSavedDefaults() -> SavedAudioDefaults? {
        guard let data = try? Data(contentsOf: statePath) else { return nil }
        return try? JSONDecoder().decode(SavedAudioDefaults.self, from: data)
    }

    public func switchToDevice(query: String, savePrevious: Bool = true) throws -> (input: AudioDeviceInfo?, output: AudioDeviceInfo?) {
        let match = findMatchingDevices(query: query)
        if match.input == nil && match.output == nil {
            throw NSError(domain: "AudioManager", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "No CoreAudio device matched '\(query)'."
            ])
        }
        if savePrevious {
            saveCurrentDefaultsIfNotSaved()
        }
        if let inDev = match.input {
            try setDefaultDevice(inDev.id, selector: kAudioHardwarePropertyDefaultInputDevice)
        }
        if let outDev = match.output {
            try setDefaultDevice(outDev.id, selector: kAudioHardwarePropertyDefaultOutputDevice)
        }
        return match
    }

    public func restoreSavedDefaults() throws -> SavedAudioDefaults {
        guard let saved = loadSavedDefaults() else {
            throw NSError(domain: "AudioManager", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "No saved audio defaults to restore."
            ])
        }
        let devices = listDevices()
        if let inUID = saved.inputUID, let dev = devices.first(where: { $0.uid == inUID && $0.inputStreams > 0 }) {
            try setDefaultDevice(dev.id, selector: kAudioHardwarePropertyDefaultInputDevice)
        }
        if let outUID = saved.outputUID, let dev = devices.first(where: { $0.uid == outUID && $0.outputStreams > 0 }) {
            try setDefaultDevice(dev.id, selector: kAudioHardwarePropertyDefaultOutputDevice)
        }
        try? FileManager.default.removeItem(atPath: statePath.path)
        return saved
    }

    public func startObservingDeviceChanges(onChange: @escaping ([AudioDeviceInfo]) -> Void) {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            guard let self = self else { return }
            onChange(self.listDevices())
        }
        self.deviceListListener = block
        AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, DispatchQueue.main, block)
    }

    public func stopObservingDeviceChanges() {
        guard let block = deviceListListener else { return }
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, DispatchQueue.main, block)
        deviceListListener = nil
    }

    // MARK: - Low-level CoreAudio helpers

    private func getDefaultDeviceID(_ selector: AudioObjectPropertySelector) -> AudioDeviceID {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var id: AudioDeviceID = 0
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &id)
        return status == noErr ? id : 0
    }

    private func setDefaultDevice(_ deviceID: AudioDeviceID, selector: AudioObjectPropertySelector) throws {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var dev = deviceID
        let status = AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr,
            0,
            nil,
            UInt32(MemoryLayout<AudioDeviceID>.size),
            &dev
        )
        if status != noErr {
            throw NSError(domain: "AudioManager", code: Int(status), userInfo: [
                NSLocalizedDescriptionKey: "CoreAudio AudioObjectSetPropertyData failed with OSStatus \(status)"
            ])
        }
    }

    private func getStringProperty(_ deviceID: AudioDeviceID, _ selector: AudioObjectPropertySelector) -> String? {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var cfStr: Unmanaged<CFString>?
        var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
        let status = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &cfStr)
        guard status == noErr, let str = cfStr?.takeRetainedValue() else { return nil }
        return str as String
    }

    private func getUInt32Property(_ deviceID: AudioDeviceID, _ selector: AudioObjectPropertySelector) -> UInt32? {
        var addr = AudioObjectPropertyAddress(
            mSelector: selector,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var val: UInt32 = 0
        var size = UInt32(MemoryLayout<UInt32>.size)
        let status = AudioObjectGetPropertyData(deviceID, &addr, 0, nil, &size, &val)
        return status == noErr ? val : nil
    }

    private func getStreamCount(_ deviceID: AudioDeviceID, scope: AudioObjectPropertyScope) -> Int {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreams,
            mScope: scope,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(deviceID, &addr, 0, nil, &size) == noErr else { return 0 }
        return Int(size) / MemoryLayout<AudioStreamID>.size
    }

    private func fourCCString(_ code: UInt32) -> String {
        let bytes: [UInt8] = [
            UInt8((code >> 24) & 0xFF),
            UInt8((code >> 16) & 0xFF),
            UInt8((code >> 8) & 0xFF),
            UInt8(code & 0xFF)
        ]
        return String(bytes: bytes, encoding: .ascii)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? String(format: "0x%08X", code)
    }
}
