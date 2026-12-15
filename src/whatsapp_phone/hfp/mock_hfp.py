"""In-memory mock HFP Audio Gateway backed by the real HFPATSession parser."""

from __future__ import annotations

from whatsapp_phone.hfp.at_parser import (
    ActiveCallSnapshot,
    CallSetupState,
    HFPATSession,
    HFPEvent,
)
from whatsapp_phone.hfp.interface import (
    BluetoothDeviceInfo,
    HandsetStatus,
    HFPEventCallback,
)


class MockHFPBackend:
    """Simulates a connected Cell2Jack using the real HFP 1.7 AT parser.

    Tests can inject raw AT commands (e.g. ``ATD1;\r``, ``ATA\r``, ``AT+CHUP\r``)
    and inspect exact AG AT frames emitted back to the Cell2Jack.
    """

    def __init__(self, *, connected: bool = True, auto_slc: bool = True) -> None:
        self.session = HFPATSession()
        self._callback: HFPEventCallback | None = None
        self._connected = connected
        self.sco_active = False
        self.ringing = False
        self.tx_frames: list[bytes] = []
        self.test_ring_count = 0
        self.devices: dict[str, BluetoothDeviceInfo] = {
            "00:11:22:33:44:55": BluetoothDeviceInfo(
                address="00:11:22:33:44:55",
                name="Cell2Jack(E77)-Mock",
                paired=connected,
                connected=connected,
                trusted=connected,
                rssi=-45,
                is_cell2jack=True,
            ),
            "AA:BB:CC:DD:EE:FF": BluetoothDeviceInfo(
                address="AA:BB:CC:DD:EE:FF",
                name="Cell2Jack(E77)",
                paired=False,
                connected=False,
                trusted=False,
                rssi=-52,
                is_cell2jack=True,
            ),
        }

        if connected and auto_slc:
            # Perform a realistic Cell2Jack SLC handshake immediately
            for cmd in (
                b"AT+BRSF=127\r",
                b"AT+BAC=1,2\r",
                b"AT+CIND=?\r",
                b"AT+CIND?\r",
                b"AT+CMER=3,0,0,1\r",
                b"AT+CLIP=1\r",
            ):
                responses, _ = self.session.feed(cmd)
                self.tx_frames.extend(responses)
            self.tx_frames.clear()

    def set_event_callback(self, callback: HFPEventCallback) -> None:
        self._callback = callback

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.sco_active = False
        self.ringing = False

    def status(self) -> HandsetStatus:
        return HandsetStatus(
            connected=self._connected,
            slc_ready=self.session.slc_ready if self._connected else False,
            sco_active=self.sco_active,
            device_name="Cell2Jack(E77)-Mock" if self._connected else None,
            device_address="00:11:22:33:44:55" if self._connected else None,
            codec=self.session.selected_codec.name.lower() if self._connected else None,
        )

    async def inject_at(self, raw: bytes | str) -> list[bytes]:
        """Simulate bytes sent by Cell2Jack over RFCOMM and dispatch parsed events."""
        data = raw.encode("ascii") if isinstance(raw, str) else raw
        responses, events = self.session.feed(data)
        self.tx_frames.extend(responses)
        for event in events:
            await self._dispatch(event)
        return responses

    async def _dispatch(self, event: HFPEvent) -> None:
        if self._callback is not None:
            await self._callback(event)

    async def notify_outgoing_dialing(self, number: str) -> None:
        self.ringing = False
        frames = self.session.set_call_indicators(
            callsetup=CallSetupState.OUTGOING_DIALING,
            active_call=ActiveCallSnapshot(direction=0, status=2, number=number),
            update_active_call=True,
        )
        self.tx_frames.extend(frames)
        self.sco_active = True

    async def notify_outgoing_alerting(self, number: str) -> None:
        frames = self.session.set_call_indicators(
            callsetup=CallSetupState.OUTGOING_ALERTING,
            active_call=ActiveCallSnapshot(direction=0, status=3, number=number),
            update_active_call=True,
        )
        self.tx_frames.extend(frames)
        self.sco_active = True

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        self.ringing = False
        frames = self.session.set_call_indicators(
            call=1,
            callsetup=CallSetupState.NONE,
            active_call=ActiveCallSnapshot(
                direction=1 if incoming else 0, status=0, number=number
            ),
            update_active_call=True,
        )
        self.tx_frames.extend(frames)
        self.sco_active = True

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        self.ringing = True
        frames = self.session.set_call_indicators(
            callsetup=CallSetupState.INCOMING,
            active_call=ActiveCallSnapshot(direction=1, status=4, number=number),
            update_active_call=True,
        )
        self.tx_frames.extend(frames)
        self.tx_frames.extend(self.session.format_ring(number=number, caller_name=caller_name))

    async def stop_ringing(self) -> None:
        self.ringing = False

    async def notify_call_ended(self) -> None:
        self.ringing = False
        self.sco_active = False
        frames = self.session.set_call_indicators(
            call=0,
            callsetup=CallSetupState.NONE,
            active_call=None,
            update_active_call=True,
        )
        self.tx_frames.extend(frames)

    async def open_sco_for_prompt(self) -> None:
        self.sco_active = True

    async def close_sco(self) -> None:
        self.sco_active = False

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        self.test_ring_count += 1
        await self.notify_incoming_ring("+3530000000", "Test Ring")
        await self.notify_call_ended()

    async def list_bluetooth_devices(self) -> list[BluetoothDeviceInfo]:
        return sorted(
            self.devices.values(),
            key=lambda d: (not d.is_cell2jack, not d.paired, -(d.rssi or -999)),
        )

    async def scan_bluetooth_devices(self, duration_sec: float = 8.0) -> list[BluetoothDeviceInfo]:
        return await self.list_bluetooth_devices()

    async def pair_and_connect(self, address: str) -> tuple[bool, str]:
        addr = address.strip().upper()
        dev = self.devices.get(addr)
        if dev is None:
            return False, f"Bluetooth device {addr} not found. Run a scan first."
        updated = BluetoothDeviceInfo(
            address=dev.address,
            name=dev.name,
            paired=True,
            connected=True,
            trusted=True,
            rssi=dev.rssi,
            is_cell2jack=dev.is_cell2jack,
        )
        self.devices[addr] = updated
        self._connected = True
        return True, f"Paired and connected to {dev.name} ({addr})."

    async def forget_device(self, address: str) -> tuple[bool, str]:
        addr = address.strip().upper()
        removed = self.devices.pop(addr, None)
        if removed is None:
            return False, f"Device {addr} not found."
        if removed.connected:
            self._connected = False
        return True, f"Removed Bluetooth device {removed.name} ({addr})."

    def tx_text(self) -> str:
        """Convenience helper for assertions on emitted AT text."""
        return b"".join(self.tx_frames).decode("ascii", errors="replace")
