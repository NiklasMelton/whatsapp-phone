"""NetworkManager + dnsmasq Wi-Fi provisioning with automatic AP rollback."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from whatsapp_phone.config import (
    WiFiConfig,
    resolve_control_socket_path,
    resolve_state_dir,
)
from whatsapp_phone.wifi.control_ipc import send_control_request

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class WiFiNetwork:
    ssid: str
    signal: int  # 0..100
    security: str


@dataclass(frozen=True, slots=True)
class WiFiStatus:
    connected: bool
    ap_mode: bool
    ssid: str | None = None
    ip_address: str | None = None
    last_message: str | None = None


@dataclass(frozen=True, slots=True)
class WiFiConnectResult:
    success: bool
    rolled_back_to_ap: bool
    ssid: str | None = None
    ip_address: str | None = None
    message: str = ""


class WiFiManager(Protocol):
    def cached_status(self) -> WiFiStatus:
        ...

    async def refresh_status(self) -> WiFiStatus:
        ...

    async def scan_networks(self) -> list[WiFiNetwork]:
        ...

    async def start_ap_mode(self) -> WiFiStatus:
        ...

    async def connect_with_rollback(self, ssid: str, password: str) -> WiFiConnectResult:
        ...

    async def forget_wifi_and_start_ap(self) -> WiFiStatus:
        """Delete saved Wi-Fi connection(s) and start WhatsAppPhone-Setup captive portal AP."""
        ...

    async def forget_current_wifi_and_start_ap(self) -> WiFiStatus:
        """Delete only the active Wi-Fi connection and start WhatsAppPhone-Setup AP."""
        ...


class NetworkManagerWiFi:
    """Manages Wi-Fi via nmcli + dnsmasq on Raspberry Pi OS.

    When running as the non-root `whatsapp-phone` service user, privileged AP
    and connect operations are delegated to the root `whatsapp-phone-wifi-watchdog`
    over a restricted Unix-domain control socket.
    """

    AP_CONNECTION_NAME = "whatsapp-phone-ap"

    def __init__(
        self,
        wifi_config: WiFiConfig,
        *,
        state_dir: Path | str | None = None,
        control_socket_path: Path | str | None = None,
        interface: str = "wlan0",
        dnsmasq_conf: Path | None = None,
    ) -> None:
        self.wifi_config = wifi_config
        self.state_dir = resolve_state_dir(state_dir)
        self.control_socket_path = resolve_control_socket_path(self.state_dir, control_socket_path)
        self.interface = interface
        self.dnsmasq_conf = dnsmasq_conf or Path("/etc/whatsapp-phone/dnsmasq-ap.conf")
        self._status = WiFiStatus(connected=False, ap_mode=False)
        self._dnsmasq_proc: asyncio.subprocess.Process | None = None
        self._cached_scan: list[WiFiNetwork] = []
        self._active_connection_name: str | None = None

    def cached_status(self) -> WiFiStatus:
        return self._status

    async def refresh_status(self) -> WiFiStatus:
        if not shutil.which("nmcli"):
            return self._status

        rc, out, _ = await _run_cmd(
            "nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev", "status"
        )
        connected = False
        ap_mode = False
        ssid: str | None = None
        active_conn: str | None = None

        if rc == 0:
            for line in out.splitlines():
                parts = _split_nmcli_terse(line)
                if len(parts) < 4:
                    continue
                dev, dev_type, state, conn = parts[0], parts[1], parts[2], parts[3]
                if dev != self.interface and dev_type != "wifi":
                    continue
                if state == "connected":
                    if conn == self.AP_CONNECTION_NAME:
                        ap_mode = True
                        ssid = self.wifi_config.ap_ssid
                    else:
                        connected = True
                        active_conn = conn or None
                        ssid = await self._resolve_connection_ssid(conn) or conn or None
                break

        self._active_connection_name = active_conn
        ip_addr = await self._get_ipv4()
        self._status = WiFiStatus(
            connected=connected,
            ap_mode=ap_mode,
            ssid=ssid,
            ip_address=ip_addr,
            last_message=self._status.last_message,
        )
        return self._status

    async def _resolve_connection_ssid(self, conn_name: str) -> str | None:
        """Resolve the actual Wi-Fi SSID for an active NetworkManager connection profile."""
        if not conn_name:
            return None
        rc, out, _ = await _run_cmd(
            "nmcli", "-g", "802-11-wireless.ssid", "con", "show", "id", conn_name
        )
        if rc == 0:
            resolved = out.strip()
            if resolved:
                return resolved
        return None

    async def scan_networks(self) -> list[WiFiNetwork]:
        if not shutil.which("nmcli"):
            return list(self._cached_scan)
        rc, out, _ = await _run_cmd(
            "nmcli",
            "-t",
            "-f",
            "SSID,SIGNAL,SECURITY",
            "dev",
            "wifi",
            "list",
            "--rescan",
            "yes",
        )
        if rc != 0:
            return list(self._cached_scan)

        best_by_ssid: dict[str, WiFiNetwork] = {}
        for line in out.splitlines():
            parts = _split_nmcli_terse(line)
            if len(parts) < 3:
                continue
            ssid, sig_str, sec = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if not ssid or ssid == self.wifi_config.ap_ssid:
                continue
            signal = int(sig_str) if sig_str.isdigit() else 0
            net = WiFiNetwork(ssid=ssid, signal=signal, security=sec or "OPEN")
            prev = best_by_ssid.get(ssid)
            if prev is None or net.signal > prev.signal:
                best_by_ssid[ssid] = net

        results = sorted(best_by_ssid.values(), key=lambda n: n.signal, reverse=True)
        if results:
            self._cached_scan = results
        return results or list(self._cached_scan)

    async def start_ap_mode(self) -> WiFiStatus:
        if os.geteuid() != 0:
            reply = await self._delegate_to_watchdog({"action": "start_ap"})
            st = await self.refresh_status()
            if not reply.get("success", False):
                self._status = WiFiStatus(
                    connected=st.connected,
                    ap_mode=st.ap_mode,
                    ssid=st.ssid,
                    ip_address=st.ip_address,
                    last_message=str(reply.get("message", "Failed to start setup hotspot.")),
                )
                return self._status
            return st
        return await self.start_ap_mode_privileged()

    async def connect_with_rollback(self, ssid: str, password: str) -> WiFiConnectResult:
        if os.geteuid() != 0:
            reply = await self._delegate_to_watchdog(
                {"action": "connect", "ssid": ssid, "password": password},
                timeout_sec=self.wifi_config.switch_connect_timeout_sec + 25,
            )
            await self.refresh_status()
            return WiFiConnectResult(
                success=bool(reply.get("success", False)),
                rolled_back_to_ap=bool(reply.get("rolled_back_to_ap", False)),
                ssid=reply.get("ssid"),
                ip_address=reply.get("ip_address"),
                message=str(reply.get("message", "")),
            )
        return await self.connect_with_rollback_privileged(ssid, password)

    async def forget_wifi_and_start_ap(self) -> WiFiStatus:
        if os.geteuid() != 0:
            reply = await self._delegate_to_watchdog(
                {"action": "forget_all_wifi"}, timeout_sec=25.0
            )
            st = await self.refresh_status()
            if not reply.get("success", False):
                self._status = WiFiStatus(
                    connected=st.connected,
                    ap_mode=st.ap_mode,
                    ssid=st.ssid,
                    ip_address=st.ip_address,
                    last_message=str(reply.get("message", "Failed to forget Wi-Fi.")),
                )
                return self._status
            return st
        return await self.forget_wifi_and_start_ap_privileged()

    async def forget_current_wifi_and_start_ap(self) -> WiFiStatus:
        if os.geteuid() != 0:
            reply = await self._delegate_to_watchdog(
                {"action": "forget_current_wifi"}, timeout_sec=25.0
            )
            st = await self.refresh_status()
            if not reply.get("success", False):
                self._status = WiFiStatus(
                    connected=st.connected,
                    ap_mode=st.ap_mode,
                    ssid=st.ssid,
                    ip_address=st.ip_address,
                    last_message=str(reply.get("message", "Failed to forget current Wi-Fi.")),
                )
                return self._status
            return st
        return await self.forget_current_wifi_and_start_ap_privileged()

    async def _list_saved_wifi_profiles(self) -> list[tuple[str, str]]:
        """Return list of (uuid, name) for all saved non-AP Wi-Fi client profiles."""
        rc, out, _ = await _run_cmd("nmcli", "-t", "-f", "UUID,NAME,TYPE", "con", "show")
        if rc != 0:
            return []
        profiles: list[tuple[str, str]] = []
        for line in out.splitlines():
            parts = _split_nmcli_terse(line)
            if len(parts) < 3:
                continue
            uuid, name, conn_type = parts[0].strip(), parts[1].strip(), parts[2].strip()
            if conn_type == "802-11-wireless" and name != self.AP_CONNECTION_NAME:
                profiles.append((uuid, name))
        return profiles

    async def has_saved_wifi_profiles(self) -> bool:
        return bool(await self._list_saved_wifi_profiles())

    async def has_active_ap_clients(self) -> bool:
        """Return True if any Wi-Fi client station is currently associated with our AP."""
        if not shutil.which("iw"):
            return False
        rc, out, _ = await _run_cmd("iw", "dev", self.interface, "station", "dump", timeout_sec=5.0)
        return rc == 0 and "Station " in out

    async def try_reconnect_saved_wifi(self, timeout_sec: float = 25.0) -> WiFiStatus:
        """Attempt to reconnect to any saved Wi-Fi client profile without starting AP."""
        await self.stop_ap_mode_privileged()
        await asyncio.sleep(0.5)
        await _run_cmd(
            "nmcli", "dev", "connect", self.interface, timeout_sec=min(15.0, timeout_sec)
        )
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            st = await self.refresh_status()
            if st.connected and st.ip_address:
                return st
            await asyncio.sleep(2.0)
        return await self.refresh_status()

    async def forget_current_wifi_and_start_ap_privileged(self) -> WiFiStatus:
        """Root-only: delete ONLY the currently active Wi-Fi client profile and start setup AP."""
        await self.refresh_status()
        target_conn = self._active_connection_name
        deleted_any = False
        if target_conn and target_conn != self.AP_CONNECTION_NAME:
            profiles = await self._list_saved_wifi_profiles()
            for uuid, name in profiles:
                if name == target_conn:
                    logger.info("Deleting active Wi-Fi profile %r (%s)", name, uuid)
                    if uuid:
                        await _run_cmd("nmcli", "con", "delete", "uuid", uuid)
                    else:
                        await _run_cmd("nmcli", "con", "delete", name)
                    deleted_any = True
                    break
        if not deleted_any:
            return await self.forget_wifi_and_start_ap_privileged()
        await asyncio.sleep(0.5)
        return await self.start_ap_mode_privileged()

    async def forget_wifi_and_start_ap_privileged(self) -> WiFiStatus:
        """Root-only: delete all saved Wi-Fi client profiles and start setup AP."""
        logger.warning("Forgetting saved Wi-Fi connection(s) and starting setup AP")
        deleted_any = False
        for uuid, name in await self._list_saved_wifi_profiles():
            if uuid:
                logger.info("Deleting saved Wi-Fi profile %r (%s)", name, uuid)
                await _run_cmd("nmcli", "con", "delete", "uuid", uuid)
                deleted_any = True
            elif name:
                logger.info("Deleting saved Wi-Fi profile %r", name)
                await _run_cmd("nmcli", "con", "delete", name)
                deleted_any = True
        if deleted_any:
            await asyncio.sleep(0.5)
        return await self.start_ap_mode_privileged()

    async def start_ap_mode_privileged(self) -> WiFiStatus:
        """Root-only: bring up WhatsAppPhone-Setup AP (192.168.4.1) + captive portal dnsmasq."""
        # Cache nearby SSIDs before entering AP mode (brcmfmac often cannot scan while hosting AP)
        if not self._status.ap_mode:
            await self.scan_networks()

        await self.stop_ap_mode_privileged()
        logger.warning(
            "Starting Wi-Fi setup hotspot '%s' (%s)",
            self.wifi_config.ap_ssid,
            self.wifi_config.ap_ip,
        )

        await _run_cmd("nmcli", "con", "delete", self.AP_CONNECTION_NAME)
        await _run_cmd(
            "nmcli",
            "con",
            "add",
            "type",
            "wifi",
            "ifname",
            self.interface,
            "con-name",
            self.AP_CONNECTION_NAME,
            "autoconnect",
            "no",
            "ssid",
            self.wifi_config.ap_ssid,
        )
        await _run_cmd(
            "nmcli",
            "con",
            "modify",
            self.AP_CONNECTION_NAME,
            "802-11-wireless.mode",
            "ap",
            "802-11-wireless.band",
            "bg",
            "ipv4.method",
            "manual",
            "ipv4.addresses",
            f"{self.wifi_config.ap_ip}/24",
            "ipv6.method",
            "disabled",
        )
        rc, _, err = await _run_cmd("nmcli", "con", "up", self.AP_CONNECTION_NAME)
        if rc != 0:
            logger.error("Failed to start AP connection: %s", err)
            self._status = WiFiStatus(
                connected=False,
                ap_mode=False,
                ssid=None,
                ip_address=None,
                last_message=f"Failed to start setup hotspot: {err.strip() or f'nmcli exit {rc}'}",
            )
            return self._status

        await self._start_dnsmasq()
        self._status = WiFiStatus(
            connected=False,
            ap_mode=True,
            ssid=self.wifi_config.ap_ssid,
            ip_address=self.wifi_config.ap_ip,
            last_message="Setup hotspot active",
        )
        return self._status

    async def stop_ap_mode_privileged(self) -> None:
        if self._dnsmasq_proc is not None and self._dnsmasq_proc.returncode is None:
            self._dnsmasq_proc.terminate()
            try:
                await asyncio.wait_for(self._dnsmasq_proc.wait(), timeout=2.0)
            except TimeoutError:
                self._dnsmasq_proc.kill()
                await self._dnsmasq_proc.wait()
        self._dnsmasq_proc = None
        await _run_cmd("nmcli", "con", "down", self.AP_CONNECTION_NAME)

    async def connect_with_rollback_privileged(
        self, ssid: str, password: str
    ) -> WiFiConnectResult:
        """Root-only: connect to target Wi-Fi; restore prior Wi-Fi or AP on failure."""
        clean_ssid = ssid.strip()
        if not clean_ssid:
            return WiFiConnectResult(
                success=False,
                rolled_back_to_ap=False,
                message="Wi-Fi network name (SSID) cannot be empty.",
            )

        # Remember any currently working client profile so a typo never destroys it
        prev_st = await self.refresh_status()
        prev_conn = self._active_connection_name if prev_st.connected else None
        prev_uuid: str | None = None
        if prev_conn:
            for uuid, name in await self._list_saved_wifi_profiles():
                if name == prev_conn and uuid:
                    prev_uuid = uuid
                    break

        await self.stop_ap_mode_privileged()
        await asyncio.sleep(1.0)

        # Use a temporary profile name when retrying the already-saved SSID so we
        # never delete a working profile before verifying the new credentials.
        temp_profile = clean_ssid == prev_conn and prev_uuid is not None
        profile_name = f"{clean_ssid}-pending" if temp_profile else clean_ssid
        await _run_cmd("nmcli", "con", "delete", profile_name)

        cmd = [
            "nmcli",
            "--wait",
            str(self.wifi_config.switch_connect_timeout_sec),
            "dev",
            "wifi",
            "connect",
            clean_ssid,
            "ifname",
            self.interface,
            "name",
            profile_name,
        ]
        if password:
            cmd.extend(["password", password])

        timeout = self.wifi_config.switch_connect_timeout_sec + 5
        rc, _, err = await _run_cmd(*cmd, timeout_sec=timeout)
        if rc == 0:
            # Confirm an IPv4 address is assigned
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                st = await self.refresh_status()
                if st.connected and st.ip_address:
                    if temp_profile and prev_uuid:
                        await _run_cmd("nmcli", "con", "delete", "uuid", prev_uuid)
                        await _run_cmd(
                            "nmcli", "con", "modify", profile_name, "connection.id", clean_ssid
                        )
                    return WiFiConnectResult(
                        success=True,
                        rolled_back_to_ap=False,
                        ssid=clean_ssid,
                        ip_address=st.ip_address,
                        message=f"Connected to {clean_ssid} ({st.ip_address}).",
                    )
                await asyncio.sleep(1.0)

        logger.warning(
            "Failed connecting to Wi-Fi %r (%s); deleting failed profile and rolling back",
            clean_ssid,
            err.strip(),
        )
        await _run_cmd("nmcli", "con", "delete", profile_name)

        # Try restoring the previously working Wi-Fi connection first
        if prev_uuid:
            rec_rc, _, _ = await _run_cmd("nmcli", "con", "up", "uuid", prev_uuid, timeout_sec=15.0)
            if rec_rc == 0:
                restored = await self.refresh_status()
                if restored.connected and restored.ip_address:
                    return WiFiConnectResult(
                        success=False,
                        rolled_back_to_ap=False,
                        ssid=restored.ssid,
                        ip_address=restored.ip_address,
                        message=(
                            f"Could not connect to '{clean_ssid}' (check Wi-Fi password). "
                            f"Restored previous Wi-Fi '{restored.ssid}' ({restored.ip_address})."
                        ),
                    )

        ap_st = await self.start_ap_mode_privileged()
        return WiFiConnectResult(
            success=False,
            rolled_back_to_ap=ap_st.ap_mode,
            ssid=ap_st.ssid,
            ip_address=ap_st.ip_address,
            message=(
                f"Could not connect to '{clean_ssid}' (check Wi-Fi password). "
                f"Restarted '{self.wifi_config.ap_ssid}' setup hotspot."
                if ap_st.ap_mode
                else f"Could not connect to '{clean_ssid}', and failed to start setup hotspot."
            ),
        )

    async def _start_dnsmasq(self) -> None:
        if not shutil.which("dnsmasq"):
            logger.warning("dnsmasq not found; captive portal DHCP/DNS unavailable")
            return
        cmd = [
            "dnsmasq",
            "--no-daemon",
            "--keep-in-foreground",
            "--bind-interfaces",
            f"--interface={self.interface}",
            f"--listen-address={self.wifi_config.ap_ip}",
            "--dhcp-authoritative",
            "--dhcp-range=192.168.4.10,192.168.4.50,255.255.255.0,1h",
            f"--dhcp-option=3,{self.wifi_config.ap_ip}",
            f"--dhcp-option=6,{self.wifi_config.ap_ip}",
            "--address=/mask.icloud.com/",
            "--address=/mask-h2.icloud.com/",
            "--address=/use-application-dns.net/",
            f"--address=/#/{self.wifi_config.ap_ip}",
            "--no-resolv",
            "--no-hosts",
            "--pid-file=",
        ]
        if self.dnsmasq_conf.is_file():
            cmd = [
                "dnsmasq",
                "--no-daemon",
                "--keep-in-foreground",
                f"--conf-file={self.dnsmasq_conf}",
            ]

        self._dnsmasq_proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )

    async def _get_ipv4(self) -> str | None:
        if not shutil.which("ip"):
            return None
        rc, out, _ = await _run_cmd("ip", "-4", "-o", "addr", "show", "dev", self.interface)
        if rc != 0:
            return None
        for line in out.splitlines():
            tokens = line.split()
            if "inet" in tokens:
                idx = tokens.index("inet")
                if idx + 1 < len(tokens):
                    return tokens[idx + 1].split("/")[0]
        return None

    async def _delegate_to_watchdog(
        self, payload: dict[str, Any], *, timeout_sec: float = 20.0
    ) -> dict[str, Any]:
        return await send_control_request(
            self.control_socket_path, payload, timeout_sec=timeout_sec
        )


async def _run_cmd(*args: str, timeout_sec: float = 15.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "Command timed out"
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="ignore"),
        stderr.decode("utf-8", errors="ignore"),
    )


def _split_nmcli_terse(line: str) -> list[str]:
    """Split an `nmcli -t` line on unescaped ':' and unescape '\\:' / '\\\\'."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def wifi_connect_result_to_dict(result: WiFiConnectResult) -> dict[str, Any]:
    return asdict(result)
