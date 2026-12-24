"""Tests for Wi-Fi scanning, connection, and automatic rollback to AP mode."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from whatsapp_phone.config import WiFiConfig
from whatsapp_phone.wifi import manager as wifi_manager_mod
from whatsapp_phone.wifi.manager import NetworkManagerWiFi, _split_nmcli_terse
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager


def test_wifi_connect_success_and_bad_password_auto_rollback() -> None:
    async def _run() -> None:
        wifi = MockWiFiManager(connected=False)
        assert wifi.cached_status().ap_mode is True
        assert wifi.cached_status().ssid == "WhatsAppPhone-Setup"
        assert wifi.cached_status().ip_address == "192.168.4.1"

        nets = await wifi.scan_networks()
        assert len(nets) >= 2
        assert nets[0].ssid == "EirFiber_5G"

        # Wrong password -> MUST automatically roll back to setup AP
        bad = await wifi.connect_with_rollback("EirFiber_5G", "wrong-password")
        assert bad.success is False
        assert bad.rolled_back_to_ap is True
        assert wifi.cached_status().ap_mode is True
        assert wifi.cached_status().connected is False
        assert wifi.cached_status().ssid == "WhatsAppPhone-Setup"

        # Valid password -> connects cleanly and leaves AP mode
        good = await wifi.connect_with_rollback("EirFiber_5G", "ireland2026")
        assert good.success is True
        assert good.rolled_back_to_ap is False
        assert wifi.cached_status().connected is True
        assert wifi.cached_status().ap_mode is False
        assert wifi.cached_status().ssid == "EirFiber_5G"
        assert wifi.cached_status().ip_address == "192.168.1.55"

        # Forget Wi-Fi -> drops saved Wi-Fi and starts WhatsAppPhone-Setup AP
        ap = await wifi.forget_wifi_and_start_ap()
        assert ap.ap_mode is True
        assert ap.connected is False
        assert ap.ssid == "WhatsAppPhone-Setup"
        assert ap.ip_address == "192.168.4.1"

    asyncio.run(_run())


def test_split_nmcli_terse_handles_escaped_delimiters() -> None:
    assert _split_nmcli_terse("wlan0:wifi:connected:EirFiber_5G") == [
        "wlan0",
        "wifi",
        "connected",
        "EirFiber_5G",
    ]
    assert _split_nmcli_terse(r"wlan0:wifi:connected:Cafe\:5G\\Guest") == [
        "wlan0",
        "wifi",
        "connected",
        r"Cafe:5G\Guest",
    ]
    assert _split_nmcli_terse("wlan0:wifi:disconnected:") == [
        "wlan0",
        "wifi",
        "disconnected",
        "",
    ]


def test_networkmanager_refresh_resolves_actual_ssid_and_forget_starts_ap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    commands: list[tuple[str, ...]] = []
    dnsmasq_started = False

    async def _fake_run_cmd(*args: str, timeout_sec: float = 15.0) -> tuple[int, str, str]:
        commands.append(args)
        if args[:4] == ("nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION"):
            return 0, "eth0:ethernet:connected:Wired\nwlan0:wifi:connected:preconfigured\n", ""
        if args == ("nmcli", "-g", "802-11-wireless.ssid", "con", "show", "id", "preconfigured"):
            return 0, "EirFiber_5G\n", ""
        if args[:4] == ("ip", "-4", "-o", "addr"):
            return 0, "3: wlan0    inet 192.168.1.42/24 brd 192.168.1.255 scope global wlan0\n", ""
        if args == ("nmcli", "-t", "-f", "UUID,NAME,TYPE", "con", "show"):
            return (
                0,
                "\n".join(
                    [
                        "1111-aaaa:preconfigured:802-11-wireless",
                        r"2222-bbbb:Cafe\:5G:802-11-wireless",
                        "3333-cccc:whatsapp-phone-ap:802-11-wireless",
                        "4444-dddd:Wired:802-3-ethernet",
                    ]
                )
                + "\n",
                "",
            )
        return 0, "", ""

    async def _fake_start_dnsmasq(self: NetworkManagerWiFi) -> None:
        nonlocal dnsmasq_started
        dnsmasq_started = True

    monkeypatch.setattr(wifi_manager_mod, "_run_cmd", _fake_run_cmd)
    monkeypatch.setattr(wifi_manager_mod.shutil, "which", lambda _cmd: "/usr/bin/fake")
    monkeypatch.setattr(NetworkManagerWiFi, "_start_dnsmasq", _fake_start_dnsmasq)

    async def _run() -> None:
        mgr = NetworkManagerWiFi(WiFiConfig(), state_dir=tmp_path)
        st = await mgr.refresh_status()
        assert st.connected is True
        assert st.ap_mode is False
        assert st.ssid == "EirFiber_5G"
        assert st.ip_address == "192.168.1.42"

        ap = await mgr.forget_wifi_and_start_ap_privileged()
        assert ap.connected is False
        assert ap.ap_mode is True
        assert ap.ssid == "WhatsAppPhone-Setup"
        assert ap.ip_address == "192.168.4.1"
        assert dnsmasq_started is True

        # Deleted only saved Wi-Fi client profiles by UUID, not ethernet or AP profile beforehand
        assert ("nmcli", "con", "delete", "uuid", "1111-aaaa") in commands
        assert ("nmcli", "con", "delete", "uuid", "2222-bbbb") in commands
        assert ("nmcli", "con", "delete", "uuid", "3333-cccc") not in commands
        assert ("nmcli", "con", "delete", "uuid", "4444-dddd") not in commands
        assert ("nmcli", "con", "up", NetworkManagerWiFi.AP_CONNECTION_NAME) in commands

    asyncio.run(_run())
