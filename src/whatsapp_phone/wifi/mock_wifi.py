"""In-memory mock Wi-Fi manager simulating scanning, connect, and AP rollback."""

from __future__ import annotations

from whatsapp_phone.wifi.manager import WiFiConnectResult, WiFiNetwork, WiFiStatus


class MockWiFiManager:
    """Deterministic Wi-Fi manager for macOS dev and CI tests."""

    def __init__(
        self,
        *,
        connected: bool = True,
        ssid: str | None = "MockHomeWiFi",
        ip_address: str | None = "192.168.1.42",
        ap_ssid: str = "WhatsAppPhone-Setup",
        ap_ip: str = "192.168.4.1",
    ) -> None:
        self.ap_ssid = ap_ssid
        self.ap_ip = ap_ip
        self.valid_credentials: dict[str, str] = {
            "HomeWiFi": "goodpass123",
            "MockHomeWiFi": "password123",
            "EirFiber_5G": "ireland2026",
        }
        self.available_networks: list[WiFiNetwork] = [
            WiFiNetwork(ssid="EirFiber_5G", signal=88, security="WPA2"),
            WiFiNetwork(ssid="HomeWiFi", signal=74, security="WPA2"),
            WiFiNetwork(ssid="VirginMedia-2.4", signal=52, security="WPA2"),
        ]
        self._status = WiFiStatus(
            connected=connected,
            ap_mode=not connected,
            ssid=ssid if connected else ap_ssid,
            ip_address=ip_address if connected else ap_ip,
        )
        self.ap_start_count = 0

    def cached_status(self) -> WiFiStatus:
        return self._status

    async def refresh_status(self) -> WiFiStatus:
        return self._status

    async def scan_networks(self) -> list[WiFiNetwork]:
        return list(self.available_networks)

    async def start_ap_mode(self) -> WiFiStatus:
        self.ap_start_count += 1
        self._status = WiFiStatus(
            connected=False,
            ap_mode=True,
            ssid=self.ap_ssid,
            ip_address=self.ap_ip,
            last_message="Setup hotspot active",
        )
        return self._status

    async def connect_with_rollback(self, ssid: str, password: str) -> WiFiConnectResult:
        expected = self.valid_credentials.get(ssid)
        if expected is not None and password == expected:
            self._status = WiFiStatus(
                connected=True,
                ap_mode=False,
                ssid=ssid,
                ip_address="192.168.1.55",
                last_message=f"Connected to {ssid}",
            )
            return WiFiConnectResult(
                success=True,
                rolled_back_to_ap=False,
                ssid=ssid,
                ip_address="192.168.1.55",
                message=f"Connected to {ssid} (192.168.1.55).",
            )

        # Bad password or unreachable SSID -> automatic rollback to AP
        await self.start_ap_mode()
        return WiFiConnectResult(
            success=False,
            rolled_back_to_ap=True,
            ssid=self.ap_ssid,
            ip_address=self.ap_ip,
            message=f"Could not connect to '{ssid}'. Rolled back to '{self.ap_ssid}'.",
        )

    async def forget_wifi_and_start_ap(self) -> WiFiStatus:
        self.forgotten_count = getattr(self, "forgotten_count", 0) + 1
        return await self.start_ap_mode()

    async def forget_current_wifi_and_start_ap(self) -> WiFiStatus:
        self.forgotten_current_count = getattr(self, "forgotten_current_count", 0) + 1
        return await self.start_ap_mode()
