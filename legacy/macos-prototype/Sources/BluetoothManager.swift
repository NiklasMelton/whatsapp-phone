import Foundation
import IOBluetooth

public struct BTServiceInfo: Codable {
    public let name: String
    public let rfcommChannelID: UInt8?
    public let uuids: [String]
}

public struct BTDeviceInfo: Codable {
    public let name: String
    public let address: String
    public let connected: Bool
    public let paired: Bool
    public let services: [BTServiceInfo]
}

/// Subclass of Apple's IOBluetoothHandsFreeAudioGateway that captures raw HFP AT commands
/// (ATD<num>;, ATA, AT+CHUP, AT+BLDN, AT+VTS=<dtmf>, etc.) sent by a hands-free device like Cell2Jack.
public final class Cell2JackHFPWatcher: IOBluetoothHandsFreeAudioGateway {
    public var onATCommand: ((String) -> Void)?

    public override func process(atCommand: String!) {
        if let cmd = atCommand {
            onATCommand?(cmd)
        }
        super.process(atCommand: atCommand)
    }
}

public final class HFPDelegateBridge: NSObject, IOBluetoothHandsFreeDelegate, IOBluetoothHandsFreeAudioGatewayDelegate {
    public var onEvent: ((String, String) -> Void)?

    public func handsFree(_ device: IOBluetoothHandsFree!, connected status: NSNumber!) {
        onEvent?("hfp_connected", "status=\(status.intValue)")
    }

    public func handsFree(_ device: IOBluetoothHandsFree!, disconnected status: NSNumber!) {
        onEvent?("hfp_disconnected", "status=\(status.intValue)")
    }

    public func handsFree(_ device: IOBluetoothHandsFree!, scoConnectionOpened status: NSNumber!) {
        onEvent?("sco_opened", "status=\(status.intValue)")
    }

    public func handsFree(_ device: IOBluetoothHandsFree!, scoConnectionClosed status: NSNumber!) {
        onEvent?("sco_closed", "status=\(status.intValue)")
    }

    public func handsFree(_ device: IOBluetoothHandsFreeAudioGateway!, hangup: NSNumber!) {
        onEvent?("hfp_hangup", "hangup=\(hangup.intValue)")
    }

    public func handsFree(_ device: IOBluetoothHandsFreeAudioGateway!, redial: NSNumber!) {
        onEvent?("hfp_redial", "redial=\(redial.intValue)")
    }
}

public final class BluetoothManager {
    private var activeGateway: Cell2JackHFPWatcher?
    private var activeDelegate: HFPDelegateBridge?

    public init() {}

    public func findDevice(query: String) -> IOBluetoothDevice? {
        guard let devices = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] else {
            return nil
        }
        let q = query.lowercased()
        return devices.first {
            ($0.name ?? "").lowercased().contains(q) || ($0.addressString ?? "").lowercased().contains(q)
        }
    }

    public func listPairedDevices(query: String? = nil, refreshSDP: Bool = false) -> [BTDeviceInfo] {
        guard let devices = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice] else {
            return []
        }
        let q = query?.lowercased()
        return devices.compactMap { dev in
            let name = dev.name ?? dev.nameOrAddress ?? "Unknown"
            let addr = dev.addressString ?? ""
            if let q = q, !name.lowercased().contains(q) && !addr.lowercased().contains(q) {
                return nil
            }
            if refreshSDP && dev.isConnected() {
                _ = dev.performSDPQuery(nil)
            }
            var svcInfos: [BTServiceInfo] = []
            if let svcs = dev.services as? [IOBluetoothSDPServiceRecord] {
                for svc in svcs {
                    let sName = svc.getServiceName() ?? "(unnamed service)"
                    var chID: BluetoothRFCOMMChannelID = 0
                    let hasRFCOMM = (svc.getRFCOMMChannelID(&chID) == kIOReturnSuccess)
                    var uuids: [String] = []
                    if let attrs = svc.attributes as? [NSNumber: IOBluetoothSDPDataElement] {
                        for (_, elem) in attrs {
                            extractUUIDs(from: elem, into: &uuids)
                        }
                    }
                    svcInfos.append(BTServiceInfo(
                        name: sName,
                        rfcommChannelID: hasRFCOMM ? chID : nil,
                        uuids: Array(Set(uuids)).sorted()
                    ))
                }
            }
            return BTDeviceInfo(
                name: name,
                address: addr,
                connected: dev.isConnected(),
                paired: dev.isPaired(),
                services: svcInfos
            )
        }
    }

    /// Attaches an IOBluetoothHandsFreeAudioGateway to intercept raw HFP AT commands from Cell2Jack.
    /// If `reconnect` is true and the device is currently held by macOS's built-in HFP, closes the ACL first
    /// so our Audio Gateway can claim RFCOMM ch=4 directly.
    public func startHFPGateway(query: String, reconnect: Bool = false, onATCommand: @escaping (String) -> Void, onEvent: @escaping (String, String) -> Void) throws {
        guard let dev = findDevice(query: query) else {
            throw NSError(domain: "BluetoothManager", code: 404, userInfo: [
                NSLocalizedDescriptionKey: "No paired Bluetooth device matched '\(query)'."
            ])
        }
        if reconnect && dev.isConnected() {
            onEvent("bt_disconnecting", "Closing existing ACL connection to \(dev.name ?? query)...")
            let res = dev.closeConnection()
            onEvent("bt_close_result", "IOReturn=\(res)")
            let deadline = Date().addingTimeInterval(3.0)
            while dev.isConnected() && Date() < deadline {
                RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.05))
            }
            Thread.sleep(forTimeInterval: 0.4)
        }
        let del = HFPDelegateBridge()
        del.onEvent = onEvent
        guard let gw = Cell2JackHFPWatcher(device: dev, delegate: del) else {
            throw NSError(domain: "BluetoothManager", code: 500, userInfo: [
                NSLocalizedDescriptionKey: "IOBluetoothHandsFreeAudioGateway init failed for \(dev.name ?? query)."
            ])
        }
        gw.supportedFeatures = UInt32(
            IOBluetoothHandsFreeAudioGatewayFeatures.rejectCallCapability.rawValue |
            IOBluetoothHandsFreeAudioGatewayFeatures.enhancedCallStatus.rawValue |
            IOBluetoothHandsFreeAudioGatewayFeatures.enhancedCallControl.rawValue |
            IOBluetoothHandsFreeAudioGatewayFeatures.ecAndOrNRFunction.rawValue
        )
        gw.createIndicator(IOBluetoothHandsFreeIndicatorService, min: 0, max: 1, currentValue: 1)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorCall, min: 0, max: 1, currentValue: 0)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorCallSetup, min: 0, max: 3, currentValue: 0)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorCallHeld, min: 0, max: 2, currentValue: 0)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorSignal, min: 0, max: 5, currentValue: 5)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorRoam, min: 0, max: 1, currentValue: 0)
        gw.createIndicator(IOBluetoothHandsFreeIndicatorBattChg, min: 0, max: 5, currentValue: 5)
        gw.onATCommand = onATCommand
        self.activeDelegate = del
        self.activeGateway = gw
        onEvent("hfp_connecting", "Connecting IOBluetoothHandsFreeAudioGateway to \(dev.name ?? query)...")
        gw.connect()
    }

    /// Passive zero-disruption monitor: streams macOS bluetoothaudiod / callservicesd / BT HFP logs
    /// (explicitly excluding BLE scanning noise) to observe HFP AT commands (ATD, ATA, AT+CHUP, AT+BLDN).
    public func runPassiveHFPMonitor(onLine: @escaping (String) -> Void) throws {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/log")
        proc.arguments = [
            "stream", "--style", "compact", "--level", "info",
            "--predicate",
            "(process == \"bluetoothaudiod\" OR process == \"callservicesd\" OR (process == \"bluetoothd\" AND NOT category CONTAINS \"LE.Scan\" AND NOT category CONTAINS \"Scanner\" AND NOT category CONTAINS \"Proximity\"))"
        ]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        try proc.run()

        let handle = pipe.fileHandleForReading
        var buffer = Data()
        let regex = try NSRegularExpression(
            pattern: "(?i)(\\bATD|\\bATA\\b|AT\\+CHUP|AT\\+BLDN|AT\\+BVRA|AT\\+VTS|\\+CIEV|\\bHFP\\b|HandsFree|RFCOMM|Cell2Jack|06[:\\-]04[:\\-]11|\\bSCO\\b|dialNumber|answerCall|hangup)",
            options: []
        )

        while true {
            let chunk = handle.availableData
            if chunk.isEmpty { break }
            buffer.append(chunk)
            while let nl = buffer.firstIndex(of: 0x0A) {
                let lineData = buffer.subdata(in: buffer.startIndex..<nl)
                buffer.removeSubrange(buffer.startIndex...nl)
                if let line = String(data: lineData, encoding: .utf8) {
                    if line.contains("Translation:AssetObservation") || line.contains("CFBundle") || line.contains("isHIDShimDevice") { continue }
                    let range = NSRange(line.startIndex..<line.endIndex, in: line)
                    if regex.firstMatch(in: line, options: [], range: range) != nil {
                        onLine(line)
                    }
                }
            }
        }
    }

    /// Listen passively on a Bluetooth serial port (e.g. /dev/cu.Cell2JackE77) without transmitting any bytes.
    public func runSerialMonitor(devicePath: String, onData: @escaping (Data) -> Void) throws {
        let fd = open(devicePath, O_RDONLY | O_NOCTTY)
        if fd < 0 {
            throw NSError(domain: "BluetoothManager", code: Int(errno), userInfo: [
                NSLocalizedDescriptionKey: "Failed to open \(devicePath): \(String(cString: strerror(errno)))"
            ])
        }
        defer { close(fd) }
        var buf = [UInt8](repeating: 0, count: 1024)
        while true {
            let n = read(fd, &buf, buf.count)
            if n > 0 {
                onData(Data(buf[0..<n]))
            } else if n == 0 {
                Thread.sleep(forTimeInterval: 0.05)
            } else if errno != EINTR && errno != EAGAIN {
                throw NSError(domain: "BluetoothManager", code: Int(errno), userInfo: [
                    NSLocalizedDescriptionKey: "Read error on \(devicePath): \(String(cString: strerror(errno)))"
                ])
            }
        }
    }

    private func extractUUIDs(from elem: IOBluetoothSDPDataElement, into out: inout [String]) {
        if let uuid = elem.getUUIDValue() {
            let bytes = UnsafeBufferPointer(
                start: uuid.bytes.assumingMemoryBound(to: UInt8.self),
                count: Int(uuid.length)
            )
            let hex = bytes.map { String(format: "%02X", $0) }.joined()
            out.append("0x" + hex)
        } else if let arr = elem.getArrayValue() as? [IOBluetoothSDPDataElement] {
            for item in arr {
                extractUUIDs(from: item, into: &out)
            }
        }
    }
}
