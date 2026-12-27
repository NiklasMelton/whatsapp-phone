"""Tests for Web UI AppServices, HT801 v2 provisioning routes, health API, and diagnostics ZIP."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

from whatsapp_phone.ata.mock_ata import MockATABackend
from whatsapp_phone.audio import MockPromptPlayer
from whatsapp_phone.config import ConfigStore
from whatsapp_phone.speed_dial import SpeedDialStore
from whatsapp_phone.state_machine import CallOrchestrator, NetworkSnapshot
from whatsapp_phone.web.app import (
    AppServices,
    _captive_portal_target,
    _is_local_portal_host,
    create_app,
)
from whatsapp_phone.whatsapp.mock_whatsapp import MockWhatsAppController
from whatsapp_phone.wifi.mock_wifi import MockWiFiManager


def _make_services(tmp_path: Path) -> AppServices:
    cfg_store = ConfigStore(tmp_path)
    cfg = cfg_store.load()
    sd = SpeedDialStore(tmp_path)
    sd.upsert("1", "Niklas", "087 123 4567", default_country_code="+353")
    ata = MockATABackend(connected=True)
    wa = MockWhatsAppController(linked=False)
    prompts = MockPromptPlayer()
    wifi = MockWiFiManager(connected=True, ssid="EirFiber_5G", ip_address="192.168.1.42")

    orch = CallOrchestrator(
        config=cfg,
        speed_dial=sd,
        ata=ata,
        whatsapp=wa,
        prompts=prompts,
        network_provider=lambda: NetworkSnapshot(
            wifi_connected=wifi.cached_status().connected,
            ip_address=wifi.cached_status().ip_address,
            ssid=wifi.cached_status().ssid,
            ap_mode=wifi.cached_status().ap_mode,
        ),
    )
    return AppServices(
        config_store=cfg_store,
        speed_dial=sd,
        orchestrator=orch,
        ata=ata,
        whatsapp=wa,
        prompts=prompts,
        wifi=wifi,
        state_dir=tmp_path,
    )


def test_health_status_and_sanitized_diagnostics_zip(tmp_path: Path) -> None:
    # Create a fake secret file under chrome-profile to prove diagnostics never leaks it
    secret_dir = tmp_path / "chrome-profile"
    secret_dir.mkdir(parents=True)
    (secret_dir / "Cookies").write_text("TOP_SECRET_WHATSAPP_SESSION", encoding="utf-8")

    services = _make_services(tmp_path)
    services.update_advanced_config({"sip_password": "SUPER_SECRET_SIP_PASS"})

    health = services.build_health_payload()
    assert health["ok"] is True
    assert health["call_state"] == "idle"
    assert health["busy_for_update"] is False
    assert health["cdp_connected"] is True
    assert health["handset_connected"] is True

    raw_zip = services.build_diagnostics_zip()
    with zipfile.ZipFile(io.BytesIO(raw_zip), "r") as zf:
        names = set(zf.namelist())
        assert {
            "status.json",
            "config_sanitized.json",
            "speed_dial_summary.json",
            "updater_state.json",
            "recent_logs.txt",
        } <= names
        for name in names:
            content = zf.read(name).decode("utf-8", errors="ignore")
            assert "TOP_SECRET_WHATSAPP_SESSION" not in content
            assert "SUPER_SECRET_SIP_PASS" not in content
        summary = json.loads(zf.read("speed_dial_summary.json").decode("utf-8"))
        assert summary["count"] == 1
        assert summary["keys"] == ["1"]

    services.trigger_update_apply_request()
    assert (tmp_path / "update_request.json").is_file()


def test_wifi_status_payload_and_ui_template_controls(tmp_path: Path) -> None:
    services = _make_services(tmp_path)
    status = services.build_status_payload()
    assert status["wifi"]["connected"] is True
    assert status["wifi"]["ap_mode"] is False
    assert status["wifi"]["ssid"] == "EirFiber_5G"
    assert status["wifi"]["ip_address"] == "192.168.1.42"
    assert status["settings"]["ap_ssid"] == "WhatsAppPhone-Setup"
    assert status["settings"]["ap_ip"] == "192.168.4.1"
    assert status["settings"]["hostname"] == "whatsapp-phone"

    web_dir = Path(__file__).resolve().parents[1] / "src" / "whatsapp_phone" / "web"
    html = (web_dir / "templates" / "index.html").read_text(encoding="utf-8")
    css = (web_dir / "static" / "style.css").read_text(encoding="utf-8")
    js = (web_dir / "static" / "app.js").read_text(encoding="utf-8")

    assert 'id="app-container"' in html
    assert 'id="wifi-current-box"' in html
    assert 'id="wifi-current-ssid"' in html
    assert 'id="btn-wifi-forget"' in html
    assert "Forget Network" in html
    assert 'id="btn-wa-disconnect"' in html
    assert "Disconnect WhatsApp" in html
    assert ".container.wifi-setup-only > :not(#section-wifi)" in css
    assert "btn-wifi-forget" in js
    assert "/api/wifi/forget" in js
    assert "btn-wa-disconnect" in js
    assert "/api/whatsapp/disconnect" in js
    assert "renderWifiStatus" in js
    assert "wifi-setup-only" in js


def test_hotspot_mode_renders_wifi_only_ui(tmp_path: Path) -> None:
    import asyncio

    from jinja2 import Environment, FileSystemLoader

    services = _make_services(tmp_path)
    templates_dir = (
        Path(__file__).resolve().parents[1] / "src" / "whatsapp_phone" / "web" / "templates"
    )
    env = Environment(loader=FileSystemLoader(str(templates_dir)))
    template = env.get_template("index.html")

    # Connected to Wi-Fi: full UI is available
    connected_html = template.render(status=services.build_status_payload())
    assert '<main class="container" id="app-container">' in connected_html
    assert 'id="btn-wifi-forget" class="btn danger"' in connected_html
    assert 'class="hint" id="wifi-hint-connected"' in connected_html
    assert 'class="hint hidden" id="wifi-hint-setup"' in connected_html

    # Hotspot mode: container gets wifi-setup-only so only #section-wifi is shown
    asyncio.run(services.wifi.start_ap_mode())
    ap_html = template.render(status=services.build_status_payload())
    assert '<main class="container wifi-setup-only" id="app-container">' in ap_html
    assert 'id="section-wifi"' in ap_html
    assert "Setup Hotspot Active" in ap_html
    assert 'id="btn-wifi-forget" class="btn danger hidden"' in ap_html
    assert 'class="hint hidden" id="wifi-hint-connected"' in ap_html
    assert 'class="hint" id="wifi-hint-setup"' in ap_html
    assert "http://whatsapp-phone.local" in ap_html


def test_captive_portal_helpers_and_dnsmasq_ap_config(tmp_path: Path) -> None:
    import asyncio

    services = _make_services(tmp_path)
    assert _captive_portal_target(services) == "http://192.168.1.42/"
    assert _is_local_portal_host("192.168.4.1", services) is True
    assert _is_local_portal_host("192.168.4.1:80", services) is True
    assert _is_local_portal_host("whatsapp-phone.local", services) is True
    assert _is_local_portal_host("captive.apple.com", services) is False
    assert _is_local_portal_host("www.apple.com", services) is False

    asyncio.run(services.wifi.start_ap_mode())
    assert _captive_portal_target(services) == "http://192.168.4.1/"

    repo_root = Path(__file__).resolve().parents[1]
    ap_conf = (repo_root / "install" / "config" / "dnsmasq" / "whatsapp-phone-ap.conf").read_text(
        encoding="utf-8"
    )
    assert "dhcp-authoritative" in ap_conf
    assert "address=/mask.icloud.com/" in ap_conf
    assert "address=/mask-h2.icloud.com/" in ap_conf
    assert "address=/use-application-dns.net/" in ap_conf
    assert "address=/#/192.168.4.1" in ap_conf


def test_fastapi_routes_when_installed(tmp_path: Path) -> None:
    try:
        from fastapi.testclient import TestClient  # type: ignore[import-not-found]
    except ImportError:
        return  # FastAPI/httpx exercised in CI where `pip install -e .[dev]` runs

    services = _make_services(tmp_path)
    app = create_app(services)
    client = TestClient(app)

    index_connected = client.get("/")
    assert index_connected.status_code == 200
    assert '<main class="container" id="app-container">' in index_connected.text
    assert "EirFiber_5G" in index_connected.text
    assert 'id="btn-wifi-forget"' in index_connected.text
    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/hotspot-detect.html", follow_redirects=False).status_code == 302

    # Grandstream HT801 v2 auto-provisioning XML & ATA status
    cfg_xml = client.get("/provision/cfg.xml")
    assert cfg_xml.status_code == 200
    assert "application/xml" in cfg_xml.headers["content-type"]
    assert "<P47>10.77.0.1</P47>" in cfg_xml.text

    cfg_mac = client.get("/provision/cfgc074ad112233.xml")
    assert cfg_mac.status_code == 200
    assert "<mac>c074ad112233</mac>" in cfg_mac.text

    ata_st = client.get("/api/ata/status")
    assert ata_st.status_code == 200
    assert ata_st.json()["handset"]["registered"] is True
    assert ata_st.json()["provisioning"]["server_ip"] == "10.77.0.1"
    assert ata_st.json()["provisioning"]["config_in_sync"] is True

    # With smart US/UK/IE dialing enabled, country-code change keeps the unified HT801 dial plan;
    # changing an ATA provisioning setting marks ATA pending sync.
    cc_resp = client.post("/api/settings/country-code", json={"default_country_code": "+1"})
    assert cc_resp.status_code == 200
    assert services.ata_needs_reprovision() is False

    adv_resp = client.post("/api/advanced/config", json={"no_key_timeout_sec": 5})
    assert adv_resp.status_code == 200
    assert services.ata_needs_reprovision() is True
    resync = client.post("/api/ata/resync")
    assert resync.status_code == 200
    assert resync.json()["ok"] is True

    usb_cycle = client.post("/api/ata/usb-power-cycle")
    assert usb_cycle.status_code == 200
    assert usb_cycle.json()["ok"] is True
    sys_cmd = json.loads((tmp_path / "system_command.json").read_text(encoding="utf-8"))
    assert sys_cmd["action"] == "power_cycle_ata_usb"

    # Test ring
    ring = client.post("/api/handset/test-ring")
    assert ring.status_code == 200
    assert ring.json()["ok"] is True

    # 8-char WhatsApp pairing code
    pair = client.post("/api/whatsapp/pair-code", json={"phone": "087 555 9999"})
    assert pair.status_code == 200
    assert pair.json() == {"phone": "+353875559999", "code": "ABCD-1234"}

    # QR code PNG
    qr = client.get("/api/whatsapp/qr.png")
    assert qr.status_code == 200
    assert qr.headers["content-type"] == "image/png"

    # Disconnect linked WhatsApp account (rejected during active call, succeeds when idle)
    import asyncio

    from whatsapp_phone.state_machine import CallState
    from whatsapp_phone.whatsapp.interface import WhatsAppLinkState

    asyncio.run(services.whatsapp.set_link_state(WhatsAppLinkState.LINKED))  # type: ignore[attr-defined]
    services.orchestrator._state = CallState.IN_CALL
    busy_disc = client.post("/api/whatsapp/disconnect")
    assert busy_disc.status_code == 409
    assert busy_disc.json()["ok"] is False

    services.orchestrator._state = CallState.IDLE
    disc = client.post("/api/whatsapp/disconnect")
    assert disc.status_code == 200
    assert disc.json()["ok"] is True
    assert disc.json()["whatsapp"]["linked"] is False
    assert disc.json()["whatsapp"]["link_state"] == "needs_link"
    assert services.whatsapp.disconnect_count == 1  # type: ignore[attr-defined]

    # Speed dial CRUD
    add = client.post(
        "/api/speed-dial", json={"key": "2", "name": "Mary", "phone": "086 111 2222"}
    )
    assert add.status_code == 200
    assert add.json()["entry"]["phone"] == "+353861112222"
    assert client.delete("/api/speed-dial/2").status_code == 200

    # Diagnostics download
    diag = client.get("/api/diagnostics.zip")
    assert diag.status_code == 200
    assert diag.headers["content-type"] == "application/zip"

    # Forget Wi-Fi -> transitions cleanly to WhatsAppPhone-Setup AP
    forget_wifi = client.post("/api/wifi/forget")
    assert forget_wifi.status_code == 200
    assert forget_wifi.json()["ok"] is True
    assert forget_wifi.json()["forgotten_ssid"] == "EirFiber_5G"
    assert forget_wifi.json()["wifi"]["ap_mode"] is True
    assert forget_wifi.json()["wifi"]["connected"] is False
    assert forget_wifi.json()["wifi"]["ssid"] == "WhatsAppPhone-Setup"

    index_ap = client.get("/")
    assert index_ap.status_code == 200
    assert '<main class="container wifi-setup-only" id="app-container">' in index_ap.text
    assert "Setup Hotspot Active" in index_ap.text
    assert 'id="btn-wifi-forget" class="btn danger hidden"' in index_ap.text
    assert "no-store" in index_ap.headers.get("cache-control", "")

    # Apple iOS captive portal probes (known, randomized paths, HEAD, and external Host on /)
    for probe_path in (
        "/hotspot-detect.html",
        "/library/test/success.html",
        "/random-ios-cna-token-9f8a7b",
    ):
        resp = client.get(probe_path, headers={"host": "captive.apple.com"}, follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "http://192.168.4.1/"
        assert "no-store" in resp.headers.get("cache-control", "")

    head_probe = client.head(
        "/hotspot-detect.html", headers={"host": "captive.apple.com"}, follow_redirects=False
    )
    assert head_probe.status_code == 302
    assert head_probe.headers["location"] == "http://192.168.4.1/"

    ext_root = client.get("/", headers={"host": "captive.apple.com"}, follow_redirects=False)
    assert ext_root.status_code == 302
    assert ext_root.headers["location"] == "http://192.168.4.1/"

    assert client.get("/api/does-not-exist", follow_redirects=False).status_code == 404
    favicon = client.get(
        "/favicon.ico", headers={"host": "192.168.4.1"}, follow_redirects=False
    )
    assert favicon.status_code == 404
