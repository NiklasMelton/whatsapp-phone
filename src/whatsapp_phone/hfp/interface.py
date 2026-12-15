"""Abstract interface for the HFP Audio Gateway backend."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from whatsapp_phone.hfp.at_parser import HFPEvent

HFPEventCallback = Callable[[HFPEvent], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class HandsetStatus:
    connected: bool
    slc_ready: bool
    sco_active: bool
    device_name: str | None = None
    device_address: str | None = None
    codec: str | None = None


@dataclass(frozen=True, slots=True)
class BluetoothDeviceInfo:
    address: str
    name: str
    paired: bool
    connected: bool
    trusted: bool
    rssi: int | None = None
    is_cell2jack: bool = False


class HFPBackend(Protocol):
    def set_event_callback(self, callback: HFPEventCallback) -> None:
        ...

    async def start(self) -> None:
        ...

    async def stop(self) -> None:
        ...

    def status(self) -> HandsetStatus:
        ...

    async def notify_outgoing_dialing(self, number: str) -> None:
        """Send +CIEV callsetup=2 and open SCO for outgoing call audio."""
        ...

    async def notify_outgoing_alerting(self, number: str) -> None:
        """Send +CIEV callsetup=3 when remote party is ringing."""
        ...

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        """Send +CIEV call=1, callsetup=0 and ensure SCO audio link is open."""
        ...

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        """Start ringing physical landline phone (+CIEV callsetup=1 + periodic RING/+CLIP)."""
        ...

    async def stop_ringing(self) -> None:
        """Stop periodic RING pulses without necessarily tearing down active call."""
        ...

    async def notify_call_ended(self) -> None:
        """Send +CIEV call=0, callsetup=0 and close SCO link."""
        ...

    async def open_sco_for_prompt(self) -> None:
        """Open SCO audio channel to play an offline voice prompt into the handset."""
        ...

    async def close_sco(self) -> None:
        """Close SCO audio channel when prompt or call finishes."""
        ...

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        """Ring the physical handset briefly from the Web UI 'Test Ring' button."""
        ...

    async def list_bluetooth_devices(self) -> list[BluetoothDeviceInfo]:
        """List known/paired Bluetooth devices without starting an active scan."""
        ...

    async def scan_bluetooth_devices(self, duration_sec: float = 8.0) -> list[BluetoothDeviceInfo]:
        """Run an active Bluetooth discovery scan for nearby Cell2Jack devices."""
        ...

    async def pair_and_connect(self, address: str) -> tuple[bool, str]:
        """Pair, trust, and connect a Bluetooth device by MAC address."""
        ...

    async def forget_device(self, address: str) -> tuple[bool, str]:
        """Disconnect and unpair/remove a Bluetooth device by MAC address."""
        ...
