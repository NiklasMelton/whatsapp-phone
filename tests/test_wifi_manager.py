"""Tests for Wi-Fi scanning, connection, and automatic rollback to AP mode."""

from __future__ import annotations

import asyncio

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
