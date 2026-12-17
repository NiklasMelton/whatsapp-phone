"""Linux BlueZ Profile1 (HFP 1.7 Audio Gateway) + Cell2Jack auto-reconnect + SCO bridge."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import socket
from pathlib import Path
from typing import Any

from whatsapp_phone.config import AudioConfig, BluetoothConfig
from whatsapp_phone.paths import resolve_release_root
from whatsapp_phone.hfp.at_parser import (
    ActiveCallSnapshot,
    CallSetupState,
    CodecSelectedEvent,
    HFPATSession,
    HFPCodec,
    HFPEvent,
    ScoRequestedEvent,
)
from whatsapp_phone.hfp.interface import (
    BluetoothDeviceInfo,
    HandsetStatus,
    HFPEventCallback,
)

logger = logging.getLogger(__name__)

HFP_AG_UUID = "0000111f-0000-1000-8000-00805f9b34fb"
HFP_HF_UUID = "0000111e-0000-1000-8000-00805f9b34fb"
PROFILE_OBJECT_PATH = "/com/whatsappphone/hfp_ag"
AGENT_OBJECT_PATH = "/com/whatsappphone/bt_agent"
BLUEZ_BUS_NAME = "org.bluez"


class BlueZHFPGateway:
    """BlueZ HFP Audio Gateway owning RFCOMM AT signaling and wp-sco-bridge SCO audio.

    Coexists cleanly with PipeWire because WirePlumber's HFP AG backend is disabled
    (bluez5.hfphsp-backend = "none"), leaving UUID 0x111F exclusively to this daemon.
    """

    def __init__(
        self,
        bt_config: BluetoothConfig,
        audio_config: AudioConfig,
        *,
        sco_bridge_bin: Path | str | None = None,
    ) -> None:
        self.bt_config = bt_config
        self.audio_config = audio_config
        self.sco_bridge_bin = self._resolve_sco_bridge(sco_bridge_bin)

        self._callback: HFPEventCallback | None = None
        self._bus: Any = None
        self._session: HFPATSession | None = None
        self._rfcomm_sock: socket.socket | None = None
        self._rfcomm_fd: int | None = None
        self._device_path: str | None = None
        self._device_address: str | None = None
        self._device_name: str | None = None

        self._sco_proc: asyncio.subprocess.Process | None = None
        self._sco_stderr_task: asyncio.Task[None] | None = None
        self._sco_lock = asyncio.Lock()
        self._codec_confirmed_event = asyncio.Event()

        self._ring_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._scan_lock = asyncio.Lock()
        self._running = False
        self._profile_registered = False
        self._loop: asyncio.AbstractEventLoop | None = None

    @staticmethod
    def _resolve_sco_bridge(override: Path | str | None) -> Path:
        if override is not None:
            return Path(override)
        env_path = os.environ.get("WP_SCO_BRIDGE_BIN")
        if env_path:
            return Path(env_path)
        repo_bin = resolve_release_root(__file__) / "native" / "sco_bridge" / "wp-sco-bridge"
        if repo_bin.is_file():
            return repo_bin
        found = shutil.which("wp-sco-bridge")
        return Path(found) if found else repo_bin

    def set_event_callback(self, callback: HFPEventCallback) -> None:
        self._callback = callback

    def status(self) -> HandsetStatus:
        connected = self._rfcomm_sock is not None
        slc_ready = bool(self._session and self._session.slc_ready)
        sco_active = self._sco_proc is not None and self._sco_proc.returncode is None
        codec = self._session.selected_codec.name.lower() if self._session else None
        return HandsetStatus(
            connected=connected,
            slc_ready=slc_ready,
            sco_active=sco_active,
            device_name=self._device_name if connected else None,
            device_address=self._device_address if connected else None,
            codec=codec if connected else None,
        )

    async def start(self) -> None:
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus

        from whatsapp_phone.hfp.dbus_interfaces import build_bluez_interfaces

        self._loop = asyncio.get_running_loop()
        self._running = True
        self._bus = await MessageBus(
            bus_type=BusType.SYSTEM, negotiate_unix_fd=True
        ).connect()

        profile_iface, agent_iface = build_bluez_interfaces(self)
        self._bus.export(PROFILE_OBJECT_PATH, profile_iface)
        self._bus.export(AGENT_OBJECT_PATH, agent_iface)

        await self._register_bluez_profile_and_agent()
        await self._ensure_adapter_powered()

        self._reconnect_task = asyncio.create_task(self._auto_reconnect_loop())

    async def _register_bluez_profile_and_agent(self) -> None:
        from dbus_fast import Variant

        if self._bus is None:
            return
        introspection = await self._bus.introspect(BLUEZ_BUS_NAME, "/org/bluez")
        obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, "/org/bluez", introspection)

        with contextlib.suppress(Exception):
            agent_mgr = obj.get_interface("org.bluez.AgentManager1")
            await agent_mgr.call_register_agent(AGENT_OBJECT_PATH, "NoInputNoOutput")
            await agent_mgr.call_request_default_agent(AGENT_OBJECT_PATH)
            logger.info("Registered headless BlueZ Agent1 (%s)", AGENT_OBJECT_PATH)

        profile_mgr = obj.get_interface("org.bluez.ProfileManager1")

        # NOTE: Do NOT set "Role": "server" on HFP AG (0x111F); omitting Role lets
        # BlueZ match local 0x111F <-> remote 0x111E for BOTH incoming connections
        # and outbound Device1.Connect() / ConnectProfile(0x111E).
        options = {
            "Name": Variant("s", "WhatsApp Phone HFP Audio Gateway"),
            "Version": Variant("q", 0x0107),
            "Features": Variant("q", 0x002F),
            "AutoConnect": Variant("b", True),
            "RequireAuthentication": Variant("b", True),
            "RequireAuthorization": Variant("b", False),
        }
        try:
            await profile_mgr.call_register_profile(PROFILE_OBJECT_PATH, HFP_AG_UUID, options)
        except Exception as exc:
            if "AlreadyExists" not in str(exc):
                raise
        self._profile_registered = True
        logger.info("Registered BlueZ HFP AG Profile1 (%s)", HFP_AG_UUID)

    def _on_profile_released(self) -> None:
        self._profile_registered = False
        self._close_rfcomm()
        if self._loop is not None:
            self._loop.create_task(self.stop_ringing())
            self._loop.create_task(self.close_sco())

    async def _ensure_adapter_powered(self) -> bool:
        from dbus_fast import Variant

        if self._bus is None:
            return False
        adapter_path = await self._get_adapter_path()
        if not adapter_path:
            return False
        try:
            intro = await self._bus.introspect(BLUEZ_BUS_NAME, adapter_path)
            adapter_obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, adapter_path, intro)
            props = adapter_obj.get_interface("org.freedesktop.DBus.Properties")
            powered_val = await props.call_get("org.bluez.Adapter1", "Powered")
            if not bool(powered_val.value):
                logger.info("Bluetooth adapter %s is off; powering it on", adapter_path)
                await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
                await asyncio.sleep(0.5)
            return True
        except Exception as exc:
            logger.warning("Could not power on Bluetooth adapter %s: %s", adapter_path, exc)
            return False

    async def stop(self) -> None:
        self._running = False
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
            await asyncio.gather(self._reconnect_task, return_exceptions=True)
            self._reconnect_task = None
        await self.stop_ringing()
        await self.close_sco()
        self._close_rfcomm()
        if self._bus is not None:
            self._bus.disconnect()
            self._bus = None

    def _on_new_connection(self, device_path: str, fd: int, _props: dict[str, Any]) -> None:
        self._close_rfcomm()
        # Duplicate the passed FD so Python owns its lifecycle safely
        dup_fd = os.dup(fd)
        os.close(fd)
        af_bt = int(getattr(socket, "AF_BLUETOOTH", 31))
        proto_rfcomm = int(getattr(socket, "BTPROTO_RFCOMM", 3))
        sock = socket.fromfd(dup_fd, af_bt, socket.SOCK_STREAM, proto_rfcomm)
        os.close(dup_fd)
        sock.setblocking(False)

        self._rfcomm_sock = sock
        self._rfcomm_fd = sock.fileno()
        self._device_path = device_path
        self._device_address = _bdaddr_from_bluez_path(device_path)
        self._device_name = self.bt_config.device_name_prefix
        self._session = HFPATSession(preferred_codec=self.audio_config.sco_codec)

        if self._loop is not None:
            self._loop.add_reader(self._rfcomm_fd, self._on_rfcomm_readable)
            self._loop.create_task(self._refresh_device_name(device_path))

    def _on_disconnection(self, device_path: str) -> None:
        if self._device_path == device_path:
            self._close_rfcomm()
            if self._loop is not None:
                self._loop.create_task(self.stop_ringing())
                self._loop.create_task(self.close_sco())

    def _close_rfcomm(self) -> None:
        if self._loop is not None and self._rfcomm_fd is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_reader(self._rfcomm_fd)
        if self._rfcomm_sock is not None:
            with contextlib.suppress(OSError):
                self._rfcomm_sock.close()
        self._rfcomm_sock = None
        self._rfcomm_fd = None
        self._session = None

    def _on_rfcomm_readable(self) -> None:
        if self._rfcomm_sock is None or self._session is None:
            return
        try:
            data = self._rfcomm_sock.recv(1024)
        except BlockingIOError:
            return
        except OSError as exc:
            logger.warning("RFCOMM read error (%s); closing link", exc)
            self._close_rfcomm()
            return

        if not data:
            logger.info("Cell2Jack closed RFCOMM connection")
            self._close_rfcomm()
            if self._loop is not None:
                self._loop.create_task(self.close_sco())
            return

        raw_text = data.decode("ascii", errors="ignore").strip()
        responses, events = self._session.feed(data)
        if raw_text and (events or any(b"ERROR" in r for r in responses)):
            logger.info("HFP RX %r -> events=%s", raw_text, [type(e).__name__ for e in events])
        self._send_frames(responses)
        for event in events:
            if isinstance(event, CodecSelectedEvent):
                self._codec_confirmed_event.set()
            elif isinstance(event, ScoRequestedEvent) and self._loop is not None:
                self._loop.create_task(self._open_sco(negotiate=False))
            if self._callback is not None and self._loop is not None:
                self._loop.create_task(self._safe_dispatch(event))

    async def _safe_dispatch(self, event: HFPEvent) -> None:
        if self._callback is None:
            return
        try:
            await self._callback(event)
        except Exception:
            logger.exception("Unhandled error dispatching HFP event %r", event)

    def _send_frames(self, frames: list[bytes]) -> None:
        if self._rfcomm_sock is None or not frames:
            return
        payload = b"".join(frames)
        try:
            self._rfcomm_sock.sendall(payload)
        except OSError as exc:
            logger.warning("RFCOMM send failed (%s); closing link", exc)
            self._close_rfcomm()

    async def _refresh_device_name(self, device_path: str) -> None:
        if self._bus is None:
            return
        try:
            intro = await self._bus.introspect(BLUEZ_BUS_NAME, device_path)
            proxy = self._bus.get_proxy_object(BLUEZ_BUS_NAME, device_path, intro)
            props = proxy.get_interface("org.freedesktop.DBus.Properties")
            alias = await props.call_get("org.bluez.Device1", "Alias")
            self._device_name = str(alias.value)
        except Exception:
            pass

    async def _auto_reconnect_loop(self) -> None:
        """Periodically discovers paired Cell2Jack devices and reconnects if disconnected."""
        while self._running:
            try:
                if self._bus is not None:
                    if not self._profile_registered:
                        await self._register_bluez_profile_and_agent()
                    if self._rfcomm_sock is None:
                        await self._try_connect_cell2jack()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Error in Cell2Jack auto-reconnect loop")
            await asyncio.sleep(self.bt_config.reconnect_interval_sec)

    async def _try_connect_cell2jack(self) -> None:
        if self._bus is None:
            return
        if not await self._ensure_adapter_powered():
            return
        intro = await self._bus.introspect(BLUEZ_BUS_NAME, "/")
        root = self._bus.get_proxy_object(BLUEZ_BUS_NAME, "/", intro)
        om = root.get_interface("org.freedesktop.DBus.ObjectManager")
        objects: dict[str, dict[str, dict[str, Any]]] = await om.call_get_managed_objects()

        prefix = self.bt_config.device_name_prefix.lower()
        target_addr = (self.bt_config.paired_address or "").upper()

        for path, ifaces in objects.items():
            dev_props = ifaces.get("org.bluez.Device1")
            if not dev_props:
                continue
            paired_v = dev_props.get("Paired")
            paired = bool(paired_v.value) if paired_v is not None else False
            if not paired:
                continue
            addr_v = dev_props.get("Address")
            name_v = dev_props.get("Alias")
            addr = str(addr_v.value).upper() if addr_v is not None else ""
            name = str(name_v.value) if name_v is not None else ""
            matches = (target_addr and addr == target_addr) or (
                not target_addr and prefix in name.lower()
            )
            if not matches:
                continue

            logger.info("Attempting auto-connect to paired Cell2Jack %s (%s)", name, addr)
            dev_intro = await self._bus.introspect(BLUEZ_BUS_NAME, path)
            dev_obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, path, dev_intro)
            dev_iface = dev_obj.get_interface("org.bluez.Device1")
            try:
                await dev_iface.call_connect_profile(HFP_HF_UUID)
                self._device_name = name
                self._device_address = addr
                return
            except Exception as exc:
                logger.warning("ConnectProfile(HFP) to %s failed: %s", addr, exc)
                with contextlib.suppress(Exception):
                    await dev_iface.call_connect()
                    self._device_name = name
                    self._device_address = addr
                    return

    # --- HFPBackend telephony actions ---

    async def notify_outgoing_dialing(self, number: str) -> None:
        await self.stop_ringing()
        if self._session:
            frames = self._session.set_call_indicators(
                callsetup=CallSetupState.OUTGOING_DIALING,
                active_call=ActiveCallSnapshot(direction=0, status=2, number=number),
                update_active_call=True,
            )
            self._send_frames(frames)
        await self._open_sco(negotiate=True)

    async def notify_outgoing_alerting(self, number: str) -> None:
        if self._session:
            frames = self._session.set_call_indicators(
                callsetup=CallSetupState.OUTGOING_ALERTING,
                active_call=ActiveCallSnapshot(direction=0, status=3, number=number),
                update_active_call=True,
            )
            self._send_frames(frames)

    async def notify_call_active(self, number: str, *, incoming: bool) -> None:
        await self.stop_ringing()
        if self._session:
            frames = self._session.set_call_indicators(
                call=1,
                callsetup=CallSetupState.NONE,
                active_call=ActiveCallSnapshot(
                    direction=1 if incoming else 0, status=0, number=number
                ),
                update_active_call=True,
            )
            self._send_frames(frames)
        await self._open_sco(negotiate=True)

    async def notify_incoming_ring(self, number: str, caller_name: str) -> None:
        await self.stop_ringing()
        if self._session:
            # Coalesce +CIEV (callsetup=1) + initial RING + +CLIP into a single
            # RFCOMM burst so Cell2Jack wakes from Bluetooth Sniff mode once and
            # starts ringing immediately without an extra round-trip.
            frames = self._session.set_call_indicators(
                callsetup=CallSetupState.INCOMING,
                active_call=ActiveCallSnapshot(direction=1, status=4, number=number),
                update_active_call=True,
            )
            frames.extend(self._session.format_ring(number=number, caller_name=caller_name))
            self._send_frames(frames)
            logger.info("Sent initial HFP RING burst to Cell2Jack (%s)", caller_name or number)

        async def _ring_loop() -> None:
            while True:
                await asyncio.sleep(self.bt_config.ring_cadence_sec)
                if self._session:
                    self._send_frames(
                        self._session.format_ring(number=number, caller_name=caller_name)
                    )

        self._ring_task = asyncio.create_task(_ring_loop())

    async def stop_ringing(self) -> None:
        if self._ring_task is not None:
            self._ring_task.cancel()
            await asyncio.gather(self._ring_task, return_exceptions=True)
            self._ring_task = None

    async def notify_call_ended(self) -> None:
        await self.stop_ringing()
        await self.close_sco()
        if self._session:
            frames = self._session.set_call_indicators(
                call=0,
                callsetup=CallSetupState.NONE,
                active_call=None,
                update_active_call=True,
            )
            self._send_frames(frames)

    async def open_sco_for_prompt(self) -> None:
        await self._open_sco(negotiate=True)

    async def close_sco(self) -> None:
        async with self._sco_lock:
            proc = self._sco_proc
            stderr_task = self._sco_stderr_task
            self._sco_proc = None
            self._sco_stderr_task = None
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            if stderr_task is not None:
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)

    async def test_ring(self, duration_sec: float = 4.0) -> None:
        await self.notify_incoming_ring("+3530000000", "WhatsApp Phone Test")
        try:
            await asyncio.sleep(duration_sec)
        finally:
            await self.notify_call_ended()

    # --- Zero-SSH Web UI Bluetooth Discovery & Pairing ---

    async def _get_adapter_path(self) -> str | None:
        if self._bus is None:
            return None
        intro = await self._bus.introspect(BLUEZ_BUS_NAME, "/")
        root = self._bus.get_proxy_object(BLUEZ_BUS_NAME, "/", intro)
        om = root.get_interface("org.freedesktop.DBus.ObjectManager")
        objects: dict[str, dict[str, dict[str, Any]]] = await om.call_get_managed_objects()
        for path, ifaces in objects.items():
            if "org.bluez.Adapter1" in ifaces:
                return path
        return None

    async def list_bluetooth_devices(self) -> list[BluetoothDeviceInfo]:
        if self._bus is None:
            return []
        intro = await self._bus.introspect(BLUEZ_BUS_NAME, "/")
        root = self._bus.get_proxy_object(BLUEZ_BUS_NAME, "/", intro)
        om = root.get_interface("org.freedesktop.DBus.ObjectManager")
        objects: dict[str, dict[str, dict[str, Any]]] = await om.call_get_managed_objects()

        prefix = self.bt_config.device_name_prefix.lower()
        devices: list[BluetoothDeviceInfo] = []
        for _path, ifaces in objects.items():
            props = ifaces.get("org.bluez.Device1")
            if not props:
                continue
            addr_v = props.get("Address")
            if addr_v is None:
                continue
            addr = str(addr_v.value).upper()
            real_name_v = props.get("Name")
            alias_v = props.get("Alias")
            real_name = str(real_name_v.value).strip() if real_name_v is not None else ""
            alias = str(alias_v.value).strip() if alias_v is not None else ""
            # BlueZ defaults Alias to AA-BB-CC-DD-EE-FF when a BLE beacon has no name
            alias_is_mac = alias.replace("-", ":").upper() == addr
            name = real_name or ("" if alias_is_mac else alias)
            paired = bool(props["Paired"].value) if "Paired" in props else False
            connected = bool(props["Connected"].value) if "Connected" in props else False
            trusted = bool(props["Trusted"].value) if "Trusted" in props else False
            if not name and not paired:
                continue
            display_name = name or addr
            rssi_v = props.get("RSSI")
            rssi = int(rssi_v.value) if rssi_v is not None else None
            is_c2j = prefix in display_name.lower()
            devices.append(
                BluetoothDeviceInfo(
                    address=addr,
                    name=display_name,
                    paired=paired,
                    connected=connected,
                    trusted=trusted,
                    rssi=rssi,
                    is_cell2jack=is_c2j,
                )
            )

        return sorted(
            devices,
            key=lambda d: (
                not d.is_cell2jack,
                not d.paired,
                -(d.rssi if d.rssi is not None else -999),
            ),
        )

    async def scan_bluetooth_devices(self, duration_sec: float = 8.0) -> list[BluetoothDeviceInfo]:
        from dbus_fast import Variant

        if self._bus is None:
            return []
        async with self._scan_lock:
            adapter_path = await self._get_adapter_path()
            if not adapter_path:
                logger.error("No Bluetooth adapter found on org.bluez")
                return []
            intro = await self._bus.introspect(BLUEZ_BUS_NAME, adapter_path)
            adapter_obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, adapter_path, intro)
            props = adapter_obj.get_interface("org.freedesktop.DBus.Properties")
            adapter = adapter_obj.get_interface("org.bluez.Adapter1")

            with contextlib.suppress(Exception):
                await props.call_set("org.bluez.Adapter1", "Powered", Variant("b", True))
                await props.call_set("org.bluez.Adapter1", "Pairable", Variant("b", True))

            # Filter to Bluetooth Classic (BR/EDR) so Cell2Jack resolves its real Name
            # quickly and random unnamed BLE MAC beacons don't clutter the scan list.
            with contextlib.suppress(Exception):
                await adapter.call_set_discovery_filter({"Transport": Variant("s", "bredr")})

            started = False
            try:
                await adapter.call_start_discovery()
                started = True
            except Exception as exc:
                logger.warning("Bluetooth StartDiscovery failed: %s", exc)

            try:
                await asyncio.sleep(max(2.0, min(20.0, duration_sec)))
            finally:
                if started:
                    with contextlib.suppress(Exception):
                        await adapter.call_stop_discovery()

            return await self.list_bluetooth_devices()

    async def pair_and_connect(self, address: str) -> tuple[bool, str]:
        from dbus_fast import Variant

        if self._bus is None:
            return False, "Bluetooth service is not running."
        target_addr = address.strip().upper()
        dev_path, dev_name = await self._find_device_path(target_addr)
        if not dev_path:
            return (
                False,
                f"Device {target_addr} not found. Put Cell2Jack in pairing mode and scan again.",
            )

        try:
            intro = await self._bus.introspect(BLUEZ_BUS_NAME, dev_path)
            dev_obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, dev_path, intro)
            dev = dev_obj.get_interface("org.bluez.Device1")
            props = dev_obj.get_interface("org.freedesktop.DBus.Properties")

            paired_val = await props.call_get("org.bluez.Device1", "Paired")
            if not bool(paired_val.value):
                logger.info("Pairing with Bluetooth device %s (%s)", dev_name, target_addr)
                await asyncio.wait_for(dev.call_pair(), timeout=25.0)

            await props.call_set("org.bluez.Device1", "Trusted", Variant("b", True))
            # Give Cell2Jack a moment to settle or initiate HFP AG connection itself
            await asyncio.sleep(1.5)
            if self._rfcomm_sock is not None and self._device_address == target_addr:
                return True, f"Paired and connected to {dev_name} ({target_addr})."

            logger.info("Connecting HFP profile to %s (%s)", dev_name, target_addr)
            last_err: Exception | None = None
            for attempt in range(2):
                try:
                    await asyncio.wait_for(dev.call_connect_profile(HFP_HF_UUID), timeout=15.0)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    if self._rfcomm_sock is not None and self._device_address == target_addr:
                        last_err = None
                        break
                    if attempt == 0:
                        await asyncio.sleep(2.0)

            if last_err is not None:
                await asyncio.wait_for(dev.call_connect(), timeout=15.0)
            self._device_name = dev_name
            self._device_address = target_addr
            return True, f"Paired and connected to {dev_name} ({target_addr})."
        except Exception as exc:
            logger.warning("Failed pairing/connecting %s: %s", target_addr, exc)
            return False, f"Pairing failed for {dev_name}: {exc}"

    async def forget_device(self, address: str) -> tuple[bool, str]:
        if self._bus is None:
            return False, "Bluetooth service is not running."
        target_addr = address.strip().upper()
        dev_path, dev_name = await self._find_device_path(target_addr)
        adapter_path = await self._get_adapter_path()
        if not dev_path or not adapter_path:
            return False, f"Device {target_addr} not found."

        try:
            if self._device_address == target_addr:
                await self.notify_call_ended()
                self._close_rfcomm()
            intro = await self._bus.introspect(BLUEZ_BUS_NAME, adapter_path)
            adapter_obj = self._bus.get_proxy_object(BLUEZ_BUS_NAME, adapter_path, intro)
            adapter = adapter_obj.get_interface("org.bluez.Adapter1")
            await adapter.call_remove_device(dev_path)
            return True, f"Forgot Bluetooth device {dev_name} ({target_addr})."
        except Exception as exc:
            return False, f"Could not remove {dev_name}: {exc}"

    async def _find_device_path(self, target_addr: str) -> tuple[str | None, str]:
        if self._bus is None:
            return None, target_addr
        intro = await self._bus.introspect(BLUEZ_BUS_NAME, "/")
        root = self._bus.get_proxy_object(BLUEZ_BUS_NAME, "/", intro)
        om = root.get_interface("org.freedesktop.DBus.ObjectManager")
        objects: dict[str, dict[str, dict[str, Any]]] = await om.call_get_managed_objects()
        for path, ifaces in objects.items():
            props = ifaces.get("org.bluez.Device1")
            if not props or "Address" not in props:
                continue
            addr = str(props["Address"].value).upper()
            if addr == target_addr:
                name_v = props.get("Alias") or props.get("Name")
                return path, (str(name_v.value) if name_v is not None else addr)
        return None, target_addr

    async def _open_sco(self, *, negotiate: bool) -> None:
        async with self._sco_lock:
            if self._sco_proc is not None and self._sco_proc.returncode is None:
                return
            if not self._device_address or self._session is None:
                return

            # Pick up live SCO codec changes from Advanced Web UI without restart
            self._session.preferred_codec = self.audio_config.sco_codec
            preferred = self._session.choose_codec()
            codecs_to_try = (
                [HFPCodec.MSBC, HFPCodec.CVSD]
                if preferred == HFPCodec.MSBC
                else [HFPCodec.CVSD]
            )

            for codec in codecs_to_try:
                if negotiate and HFPCodec.MSBC in self._session.hf_codecs:
                    self._codec_confirmed_event.clear()
                    self._send_frames([self._session.format_bcs(codec)])
                    try:
                        await asyncio.wait_for(self._codec_confirmed_event.wait(), timeout=1.5)
                    except TimeoutError:
                        logger.warning("Timed out waiting for AT+BCS=%d confirmation", int(codec))

                started = await self._spawn_sco_bridge(self._device_address, codec)
                if started:
                    self._session.selected_codec = codec
                    return
                logger.warning("SCO bridge failed with codec=%s; trying fallback", codec.name)

    async def _spawn_sco_bridge(self, bdaddr: str, codec: HFPCodec) -> bool:
        if not self.sco_bridge_bin.is_file():
            logger.error("wp-sco-bridge binary not found at %s", self.sco_bridge_bin)
            return False

        cmd = [
            str(self.sco_bridge_bin),
            "--bdaddr",
            bdaddr,
            "--codec",
            codec.name.lower(),
            "--sink-monitor",
            f"{self.audio_config.virtual_sink}.monitor",
            "--source",
            self.audio_config.virtual_mic_sink,
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
        except TimeoutError:
            proc.terminate()
            await proc.wait()
            return False

        if line.startswith(b"READY"):
            self._sco_proc = proc
            logger.info("SCO bridge active: %s", line.decode("ascii", errors="ignore").strip())
            if proc.stderr is not None:
                self._sco_stderr_task = asyncio.create_task(self._drain_sco_stderr(proc.stderr))
            return True

        stderr_out = b""
        if proc.stderr is not None:
            stderr_out = await proc.stderr.read()
        await proc.wait()
        logger.warning(
            "wp-sco-bridge exited (%s): %s",
            proc.returncode,
            stderr_out.decode("utf-8", errors="ignore").strip(),
        )
        return False

    async def _drain_sco_stderr(self, stream: asyncio.StreamReader) -> None:
        """Continuously drain wp-sco-bridge stderr into daemon logs so the pipe never blocks."""
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                msg = raw.decode("utf-8", errors="ignore").strip()
                if not msg:
                    continue
                if msg.startswith("ERROR"):
                    logger.warning("wp-sco-bridge: %s", msg)
                else:
                    logger.info("wp-sco-bridge: %s", msg)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("wp-sco-bridge stderr reader ended", exc_info=True)


def _bdaddr_from_bluez_path(path: str) -> str:
    # /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF -> AA:BB:CC:DD:EE:FF
    tail = path.rsplit("/", 1)[-1]
    if tail.startswith("dev_"):
        return tail[4:].replace("_", ":").upper()
    return tail
