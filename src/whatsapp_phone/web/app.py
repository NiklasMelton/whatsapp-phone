"""FastAPI passwordless local Admin Web UI, HT801 v2 auto-provisioning, and health API.

Zero external CDN dependencies so the entire UI renders cleanly offline while in
WhatsAppPhone-Setup AP mode (192.168.4.1).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import ipaddress
import json
import logging
import secrets
import subprocess
import time
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from whatsapp_phone import get_version
from whatsapp_phone.ata.interface import ATABackend
from whatsapp_phone.ata.provisioning import (
    build_effective_dial_plan,
    build_ht801_provisioning_xml,
)
from whatsapp_phone.audio import PromptPlayer
from whatsapp_phone.config import (
    AppConfig,
    ConfigStore,
    atomic_write_json,
    resolve_control_socket_path,
)
from whatsapp_phone.speed_dial import SpeedDialStore, normalize_phone_number
from whatsapp_phone.state_machine import CallOrchestrator
from whatsapp_phone.updater.release_client import is_newer_version
from whatsapp_phone.whatsapp.interface import WhatsAppController, WhatsAppLinkState
from whatsapp_phone.whatsapp.selectors import (
    SelectorBundle,
    clear_selectors_override,
    load_selectors,
    save_selectors_override,
)
from whatsapp_phone.wifi.control_ipc import send_control_request
from whatsapp_phone.wifi.manager import WiFiManager, wifi_connect_result_to_dict

try:
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.responses import (
        HTMLResponse,
        JSONResponse,
        RedirectResponse,
        Response,
    )
    from fastapi.staticfiles import StaticFiles
    from fastapi.templating import Jinja2Templates
except ImportError:  # pragma: no cover - optional when running core-only unit tests
    FastAPI = Any  # type: ignore[misc, assignment]
    HTTPException = Exception  # type: ignore[misc, assignment]
    Request = Any  # type: ignore[misc, assignment]
    HTMLResponse = Any  # type: ignore[misc, assignment]
    JSONResponse = Any  # type: ignore[misc, assignment]
    RedirectResponse = Any  # type: ignore[misc, assignment]
    Response = Any  # type: ignore[misc, assignment]
    StaticFiles = Any  # type: ignore[misc, assignment]
    Jinja2Templates = Any  # type: ignore[misc, assignment]

logger = logging.getLogger(__name__)

_WEB_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _WEB_DIR / "templates"
_STATIC_DIR = _WEB_DIR / "static"

_CAPTIVE_NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}
_LOCAL_ASSET_PROBE_PATHS = frozenset(
    {
        "favicon.ico",
        "apple-touch-icon.png",
        "apple-touch-icon-precomposed.png",
        "robots.txt",
    }
)


def _captive_portal_target(services: AppServices) -> str:
    wifi = services.wifi.cached_status()
    ap_ip = services.orchestrator.config.wifi.ap_ip
    if wifi.ap_mode:
        host = wifi.ip_address or ap_ip
    elif not wifi.connected:
        host = ap_ip
    else:
        host = wifi.ip_address or ap_ip
    return f"http://{host}/"


def _is_local_portal_host(raw_host: str, services: AppServices) -> bool:
    host = raw_host.strip().lower().split(":", 1)[0]
    if not host:
        return True
    cfg = services.orchestrator.config
    wifi = services.wifi.cached_status()
    local_hosts = {
        "localhost",
        "127.0.0.1",
        "testserver",
        cfg.wifi.ap_ip.lower(),
        cfg.ata.server_ip.lower(),
        cfg.wifi.hostname.lower(),
        f"{cfg.wifi.hostname.lower()}.local",
    }
    if wifi.ip_address:
        local_hosts.add(wifi.ip_address.lower())
    return host in local_hosts


def _is_ata_or_local_client(client_host: str | None, server_ip: str) -> bool:
    """Allow provisioning XML only from the direct-Ethernet ATA subnet or local host."""
    if not client_host or client_host in {"127.0.0.1", "::1", "localhost", "testclient"}:
        return True
    try:
        peer = ipaddress.ip_address(client_host)
        if peer.is_loopback:
            return True
        ata_net = ipaddress.ip_network(f"{server_ip}/24", strict=False)
        return peer in ata_net
    except ValueError:
        return False


_AP_MODE_RESTRICTED_PREFIXES = (
    "/api/advanced",
    "/api/speed-dial",
    "/api/whatsapp",
    "/api/updates",
    "/api/diagnostics.zip",
    "/api/handset",
    "/api/ata",
    "/api/settings",
    "/api/wifi/forget",
)


def _is_ap_restricted_path(path: str) -> bool:
    return any(
        path == prefix or path.startswith(prefix + "/") for prefix in _AP_MODE_RESTRICTED_PREFIXES
    )


def _is_same_origin_request(request: Any, services: AppServices) -> bool:
    """Lightweight CSRF guard for state-mutating endpoints (Origin / Sec-Fetch-Site)."""
    fetch_site = str(request.headers.get("sec-fetch-site", "")).strip().lower()
    if fetch_site == "cross-site":
        return False
    origin = str(request.headers.get("origin", "")).strip()
    if not origin or origin == "null":
        return origin != "null"
    parsed = urlparse(origin)
    origin_host = (parsed.hostname or "").lower()
    req_host = str(request.headers.get("host", "")).strip().lower().split(":", 1)[0]
    if not origin_host:
        return False
    if req_host and origin_host == req_host:
        return True
    return _is_local_portal_host(origin_host, services)


@dataclass(slots=True)
class AppServices:
    """Shared in-process service references for the Web UI and health API."""

    config_store: ConfigStore
    speed_dial: SpeedDialStore
    orchestrator: CallOrchestrator
    ata: ATABackend
    whatsapp: WhatsAppController
    prompts: PromptPlayer
    wifi: WiFiManager
    state_dir: Path
    started_at: float = 0.0
    boot_version: str = ""
    instance_id: str = ""
    control_socket_path: Path | None = None

    def __post_init__(self) -> None:
        if self.started_at == 0.0:
            self.started_at = time.monotonic()
        if not self.boot_version:
            self.boot_version = get_version()
        if not self.instance_id:
            self.instance_id = secrets.token_hex(8)
        if self.control_socket_path is None:
            self.control_socket_path = resolve_control_socket_path(self.state_dir)

    def build_status_payload(self) -> dict[str, Any]:
        cfg = self.orchestrator.config
        call_snap = self.orchestrator.snapshot()
        handset = self.ata.status()
        wa = self.whatsapp.status()
        wifi = self.wifi.cached_status()
        updater_state = self._read_updater_state()

        return {
            "version": self.boot_version,
            "instance_id": self.instance_id,
            "uptime_sec": int(max(0.0, time.monotonic() - self.started_at)),
            "call": {
                "state": call_snap.state.value,
                "peer_name": call_snap.peer_name,
                "peer_number": call_snap.peer_number,
                "last_dialed_number": call_snap.last_dialed_number,
                "last_dialed_name": call_snap.last_dialed_name,
                "busy_for_update": call_snap.busy_for_update,
            },
            "handset": asdict(handset),
            "whatsapp": {
                "link_state": wa.link_state.value,
                "linked": wa.link_state == WhatsAppLinkState.LINKED,
                "cdp_connected": wa.cdp_connected,
                "last_error": wa.last_error,
                "selector_source": wa.selector_source,
                "selector_warnings": list(wa.selector_warnings),
            },
            "wifi": asdict(wifi),
            "settings": {
                "default_country_code": cfg.default_country_code,
                "speaker_volume": cfg.audio.speaker_volume,
                "mic_gain": cfg.audio.mic_gain,
                "rtp_codec": cfg.audio.rtp_codec,
                "github_repo": cfg.updater.github_repo,
                "auto_update_enabled": cfg.updater.auto_update_enabled,
                "auto_upgrade_chromium": cfg.updater.auto_upgrade_chromium,
                "check_hour_local": cfg.updater.check_hour_local,
                "ata_interface": cfg.ata.ethernet_interface,
                "ata_server_ip": cfg.ata.server_ip,
                "sip_port": cfg.ata.sip_port,
                "sip_user": cfg.ata.sip_user,
                "sip_password": "",
                "sip_password_set": bool(cfg.ata.sip_password),
                "dial_plan": cfg.ata.dial_plan,
                "effective_dial_plan": build_effective_dial_plan(
                    cfg.ata.dial_plan,
                    default_country_code=cfg.default_country_code,
                    smart_us_uk_ie_dialing=cfg.ata.smart_us_uk_ie_dialing,
                ),
                "no_key_timeout_sec": cfg.ata.no_key_timeout_sec,
                "smart_us_uk_ie_dialing": cfg.ata.smart_us_uk_ie_dialing,
                "ata_config_in_sync": not self.ata_needs_reprovision(),
                "options_interval_sec": cfg.ata.options_interval_sec,
                "ap_ssid": cfg.wifi.ap_ssid,
                "ap_ip": cfg.wifi.ap_ip,
                "hostname": cfg.wifi.hostname,
            },
            "updater": updater_state,
            "blocklist": self.read_blocklist(),
        }

    def build_health_payload(self) -> dict[str, Any]:
        """Machine-readable health gate checked by atomic_updater after every restart."""
        status = self.build_status_payload()
        wa_cdp = bool(status["whatsapp"]["cdp_connected"])
        return {
            "ok": True,
            "version": self.boot_version,
            "instance_id": self.instance_id,
            "call_state": status["call"]["state"],
            "busy_for_update": status["call"]["busy_for_update"],
            "cdp_connected": wa_cdp,
            "whatsapp_link_state": status["whatsapp"]["link_state"],
            "handset_connected": status["handset"]["connected"],
            "wifi_connected": status["wifi"]["connected"],
            "ap_mode": status["wifi"]["ap_mode"],
        }

    def build_diagnostics_zip(self) -> bytes:
        """Build a sanitized diagnostic ZIP bundle.

        Strictly EXCLUDES chrome-profile (WhatsApp session/keys), Wi-Fi PSKs,
        and SIP authentication passwords.
        """
        buf = io.BytesIO()
        status = self.build_status_payload()
        if isinstance(status.get("settings"), dict):
            status["settings"]["sip_password"] = "***"
        cfg = self.config_store.load().to_dict()
        if isinstance(cfg.get("ata"), dict) and cfg["ata"].get("sip_password"):
            cfg["ata"]["sip_password"] = "***"
        entries = self.speed_dial.list_entries()

        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("status.json", json.dumps(status, indent=2) + "\n")
            zf.writestr("config_sanitized.json", json.dumps(cfg, indent=2) + "\n")
            zf.writestr(
                "speed_dial_summary.json",
                json.dumps({"count": len(entries), "keys": [e.key for e in entries]}, indent=2)
                + "\n",
            )
            zf.writestr(
                "updater_state.json",
                json.dumps(self._read_updater_state(), indent=2) + "\n",
            )
            zf.writestr("recent_logs.txt", _collect_recent_logs())

        return buf.getvalue()

    def build_provisioning_xml(self, *, mac: str | None = None) -> str:
        cfg = self.config_store.load()
        return build_ht801_provisioning_xml(
            cfg.ata,
            cfg.audio,
            default_country_code=cfg.default_country_code,
            mac=mac,
        )

    def provision_xml_hash(self) -> str:
        """Stable SHA-256 hash of the logical HT801 v2 provisioning XML (independent of MAC)."""
        canonical = self.build_provisioning_xml(mac=None).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def record_ata_provisioned_hash(self) -> str:
        """Persist the latest provisioning hash fetched by the HT801 v2."""
        digest = self.provision_xml_hash()
        atomic_write_json(
            self.state_dir / "ata_provision_hash.json",
            {"sha256": digest, "fetched_at": int(time.time())},
        )
        return digest

    def read_ata_provisioned_hash(self) -> str | None:
        path = self.state_dir / "ata_provision_hash.json"
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            val = raw.get("sha256") if isinstance(raw, dict) else None
            return str(val) if val else None
        except (OSError, json.JSONDecodeError):
            return None

    def ata_needs_reprovision(self) -> bool:
        return self.read_ata_provisioned_hash() != self.provision_xml_hash()

    async def sync_ata_config(
        self,
        *,
        force: bool = False,
        reboot: bool = False,
    ) -> tuple[bool, str]:
        """Trigger immediate HT801 v2 config re-fetch via SIP NOTIFY (Event: check-sync)."""
        if self.orchestrator.is_busy_for_update:
            return False, "Cannot sync HT801 v2 while a call is active."
        if not self.ata.status().registered:
            return False, "Grandstream HT801 v2 is not registered yet."
        if not force and not self.ata_needs_reprovision():
            return True, "HT801 v2 configuration is already up to date."
        accepted = await self.ata.request_reprovision(reboot=reboot)
        if accepted:
            return True, "Sent config sync command to HT801 v2 over Ethernet."
        return (
            False,
            "HT801 v2 did not accept SIP check-sync yet (use USB Power-Cycle once to apply "
            "the updated provisioning profile, after which future updates sync automatically).",
        )

    def _read_updater_state(self) -> dict[str, Any]:
        path = self.state_dir / "updater_state.json"
        if not path.is_file():
            return {"status": "idle", "last_checked": None, "available_version": None}
        try:
            raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
            return raw
        except (OSError, json.JSONDecodeError):
            return {"status": "unknown", "last_checked": None, "available_version": None}

    def save_config(self, cfg: AppConfig) -> None:
        self.orchestrator.config = cfg
        if hasattr(self.ata, "audio_config"):
            self.ata.audio_config = cfg.audio
        if hasattr(self.ata, "ata_config"):
            self.ata.ata_config = cfg.ata
        self.config_store.save(cfg)

    async def trigger_system_action_async(self, action: str) -> tuple[bool, str]:
        """Request a root-managed restart/reboot cleanly via watchdog Unix control socket."""
        sock = self.control_socket_path
        if sock is not None and sock.exists():
            reply = await send_control_request(sock, {"action": action}, timeout_sec=10.0)
            ok = bool(reply.get("ok", reply.get("success", False)))
            msg = str(reply.get("message", ""))
            return ok, msg
        # Fallback for mock/unit tests where no root watchdog socket is running
        self.trigger_system_action(action)
        return True, ""

    def trigger_system_action(self, action: str) -> None:
        """Legacy/mock fallback writing system_command.json when no Unix socket is present."""
        atomic_write_json(
            self.state_dir / "system_command.json",
            {"requested_at": int(time.time()), "action": action},
            mode=0o640,
        )

    def read_blocklist(self) -> list[str]:
        path = self.state_dir / "blocklist.json"
        if not path.is_file():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return [str(v) for v in raw.get("blocked_versions", [])]
        except (OSError, json.JSONDecodeError, AttributeError):
            return []

    def clear_blocklist(self) -> None:
        (self.state_dir / "blocklist.json").unlink(missing_ok=True)

    def update_advanced_config(self, updates: dict[str, Any]) -> AppConfig:
        cfg = self.config_store.load()
        if "rtp_codec" in updates:
            codec = str(updates["rtp_codec"]).strip().lower()
            if codec not in {"auto", "pcma", "pcmu"}:
                raise ValueError("rtp_codec must be one of: auto, pcma, pcmu")
            cfg.audio.rtp_codec = codec
        if "ata_interface" in updates:
            iface = str(updates["ata_interface"]).strip()
            if iface:
                cfg.ata.ethernet_interface = iface
        if "ata_server_ip" in updates:
            ip = str(updates["ata_server_ip"]).strip()
            if ip:
                cfg.ata.server_ip = ip
        if "sip_port" in updates:
            port = int(updates["sip_port"])
            if not (1024 <= port <= 65535):
                raise ValueError("sip_port must be between 1024 and 65535")
            cfg.ata.sip_port = port
        if "sip_user" in updates:
            user = str(updates["sip_user"]).strip()
            if not user:
                raise ValueError("sip_user cannot be empty")
            cfg.ata.sip_user = user
        if "sip_password" in updates:
            raw_pass = str(updates["sip_password"])
            if updates.get("clear_sip_password"):
                cfg.ata.sip_password = ""
            elif raw_pass != "":
                cfg.ata.sip_password = raw_pass
        if "dial_plan" in updates:
            dp = str(updates["dial_plan"]).strip()
            if dp:
                cfg.ata.dial_plan = dp
        if "no_key_timeout_sec" in updates:
            cfg.ata.no_key_timeout_sec = max(1, min(15, int(updates["no_key_timeout_sec"])))
        if "smart_us_uk_ie_dialing" in updates:
            cfg.ata.smart_us_uk_ie_dialing = bool(updates["smart_us_uk_ie_dialing"])
        if "options_interval_sec" in updates:
            cfg.ata.options_interval_sec = max(
                5.0, min(120.0, float(updates["options_interval_sec"]))
            )
        if "github_repo" in updates:
            repo = str(updates["github_repo"]).strip()
            if repo != cfg.updater.github_repo:
                raise ValueError("github_repo is pinned and cannot be changed from the Web UI")
        if "auto_update_enabled" in updates:
            cfg.updater.auto_update_enabled = bool(updates["auto_update_enabled"])
        if "auto_upgrade_chromium" in updates:
            cfg.updater.auto_upgrade_chromium = bool(updates["auto_upgrade_chromium"])
        if "check_hour_local" in updates:
            cfg.updater.check_hour_local = int(updates["check_hour_local"]) % 24
        self.save_config(cfg)
        return cfg

    def get_active_selectors(self) -> SelectorBundle:
        return load_selectors(state_dir=self.state_dir)

    def apply_selectors_override(self, raw: dict[str, Any]) -> SelectorBundle:
        bundle = save_selectors_override(self.state_dir, raw)
        self.whatsapp.reload_selectors(bundle)
        return bundle

    def reset_selectors_override(self) -> SelectorBundle:
        bundle = clear_selectors_override(self.state_dir)
        self.whatsapp.reload_selectors(bundle)
        return bundle

    async def trigger_update_apply_async(self) -> tuple[bool, str]:
        """Trigger the root updater via the control socket (falling back to path trigger)."""
        sock = self.control_socket_path
        if sock is not None and sock.exists():
            reply = await send_control_request(
                sock, {"action": "trigger_update"}, timeout_sec=10.0
            )
            ok = bool(reply.get("ok", reply.get("success", False)))
            msg = str(reply.get("message", ""))
            return ok, msg
        self.trigger_update_apply_request()
        return True, ""

    def trigger_update_apply_request(self) -> None:
        """Write atomic trigger file watched by systemd/root updater helper."""
        atomic_write_json(
            self.state_dir / "update_request.json",
            {"requested_at": int(time.time()), "action": "apply_latest"},
            mode=0o644,
        )


def _collect_recent_logs() -> str:
    """Collect recent sanitized journalctl output on Linux; graceful fallback elsewhere."""
    try:
        proc = subprocess.run(
            [
                "journalctl",
                "-u",
                "whatsapp-phone*",
                "-n",
                "400",
                "--no-pager",
                "-o",
                "short-iso",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            # Keep real operational events by filtering repetitive 5s RTP STATS lines
            lines = [
                line
                for line in proc.stdout.splitlines()
                if "wp-rtp-bridge: STATS " not in line
            ]
            return "\n".join(lines[-250:]) + "\n"
    except (OSError, subprocess.SubprocessError):
        pass
    return "journalctl logs not available on this host.\n"


def create_app(services: AppServices) -> Any:
    """Create the FastAPI application wired to AppServices."""
    app = FastAPI(title="WhatsApp Phone", version=services.boot_version)
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    @app.middleware("http")
    async def security_and_ap_guard(request: Request, call_next: Any) -> Response:
        # 1. Lightweight same-origin CSRF guard for state-mutating requests
        if request.method in {"POST", "PUT", "DELETE", "PATCH"} and not _is_same_origin_request(
            request, services
        ):
            return JSONResponse(
                status_code=403,
                content={"ok": False, "detail": "Cross-site requests are not allowed."},
            )

        # 2. Server-side AP-mode route allowlist (replaces CSS-only hiding during setup hotspot)
        wifi = services.wifi.cached_status()
        client_host = request.client.host if request.client else None
        if (
            wifi.ap_mode
            and _is_ap_restricted_path(request.url.path)
            and not _is_ata_or_local_client(client_host, services.orchestrator.config.ata.server_ip)
        ):
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "detail": (
                        "Connect to home Wi-Fi first; only Wi-Fi setup is available "
                        "in hotspot mode."
                    ),
                },
            )

        resp: Response = await call_next(request)
        return resp

    # --- Captive Portal Auto-Popup Endpoints (iOS, Android, Windows, Firefox/Linux) ---
    @app.api_route("/hotspot-detect.html", methods=["GET", "HEAD"])
    @app.api_route("/library/test/success.html", methods=["GET", "HEAD"])
    @app.api_route("/generate_204", methods=["GET", "HEAD"])
    @app.api_route("/gen_204", methods=["GET", "HEAD"])
    @app.api_route("/connecttest.txt", methods=["GET", "HEAD"])
    @app.api_route("/ncsi.txt", methods=["GET", "HEAD"])
    @app.api_route("/redirect", methods=["GET", "HEAD"])
    @app.api_route("/canonical.html", methods=["GET", "HEAD"])
    @app.api_route("/success.txt", methods=["GET", "HEAD"])
    @app.api_route("/mobile/status.php", methods=["GET", "HEAD"])
    @app.api_route("/check_network_status.txt", methods=["GET", "HEAD"])
    async def captive_portal_redirect() -> Response:
        await services.wifi.refresh_status()
        return RedirectResponse(
            url=_captive_portal_target(services),
            status_code=302,
            headers=_CAPTIVE_NO_CACHE_HEADERS,
        )

    # --- Grandstream HT801 v2 HTTP Auto-Provisioning (DHCP Option 66 / 160) ---
    @app.get("/provision/cfg.xml")
    async def provision_ht801_generic(request: Request) -> Response:
        client_host = request.client.host if request.client else None
        if not _is_ata_or_local_client(client_host, services.orchestrator.config.ata.server_ip):
            raise HTTPException(
                status_code=403,
                detail="HT801 v2 provisioning is only served over the direct Ethernet link.",
            )
        xml_body = services.build_provisioning_xml()
        ua = str(request.headers.get("user-agent", "")).lower()
        if not ua.startswith("mozilla/"):
            services.record_ata_provisioned_hash()
        return Response(
            content=xml_body,
            media_type="application/xml",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/provision/cfg{mac}.xml")
    async def provision_ht801_mac(mac: str, request: Request) -> Response:
        client_host = request.client.host if request.client else None
        if not _is_ata_or_local_client(client_host, services.orchestrator.config.ata.server_ip):
            raise HTTPException(
                status_code=403,
                detail="HT801 v2 provisioning is only served over the direct Ethernet link.",
            )
        xml_body = services.build_provisioning_xml(mac=mac)
        ua = str(request.headers.get("user-agent", "")).lower()
        if not ua.startswith("mozilla/"):
            services.record_ata_provisioned_hash()
        return Response(
            content=xml_body,
            media_type="application/xml",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> Response:
        wifi = await services.wifi.refresh_status()
        host_header = str(request.headers.get("host", ""))
        if (wifi.ap_mode or not wifi.connected) and not _is_local_portal_host(
            host_header, services
        ):
            return RedirectResponse(
                url=_captive_portal_target(services),
                status_code=302,
                headers=_CAPTIVE_NO_CACHE_HEADERS,
            )
        headers = _CAPTIVE_NO_CACHE_HEADERS if (wifi.ap_mode or not wifi.connected) else None
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "status": services.build_status_payload(),
                "speed_dial": [asdict(e) for e in services.speed_dial.list_entries()],
            },
            headers=headers,
        )

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return services.build_health_payload()

    @app.get("/api/status")
    async def api_status(refresh: bool = False) -> dict[str, Any]:
        if refresh:
            await services.wifi.refresh_status()
            await services.ata.refresh_link_status()
        return services.build_status_payload()

    @app.get("/api/ata/status")
    async def api_ata_status() -> dict[str, Any]:
        handset = await services.ata.refresh_link_status()
        cfg = services.config_store.load()
        return {
            "handset": asdict(handset),
            "provisioning": {
                "server_ip": cfg.ata.server_ip,
                "sip_port": cfg.ata.sip_port,
                "sip_user": cfg.ata.sip_user,
                "sip_password": "",
                "sip_password_set": bool(cfg.ata.sip_password),
                "dial_plan": cfg.ata.dial_plan,
                "effective_dial_plan": build_effective_dial_plan(
                    cfg.ata.dial_plan,
                    default_country_code=cfg.default_country_code,
                    smart_us_uk_ie_dialing=cfg.ata.smart_us_uk_ie_dialing,
                ),
                "no_key_timeout_sec": cfg.ata.no_key_timeout_sec,
                "smart_us_uk_ie_dialing": cfg.ata.smart_us_uk_ie_dialing,
                "config_in_sync": not services.ata_needs_reprovision(),
                "config_url": f"http://{cfg.ata.server_ip}/provision/cfg.xml",
            },
        }

    @app.post("/api/ata/resync")
    async def api_ata_resync(payload: dict[str, Any] | None = None) -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot sync HT801 v2 while a call is active."},
            )
        reboot = bool((payload or {}).get("reboot", False))
        ok, message = await services.sync_ata_config(force=True, reboot=reboot)
        return JSONResponse(
            status_code=200 if ok else 503,
            content={"ok": ok, "message": message},
        )

    @app.post("/api/ata/usb-power-cycle")
    async def api_ata_usb_power_cycle() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "message": "Cannot power-cycle HT801 v2 while a call is active.",
                },
            )
        ok, msg = await services.trigger_system_action_async("power_cycle_ata_usb")
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "ok": ok,
                "message": msg
                or (
                    "Power-cycling Raspberry Pi USB-A ports for 3 seconds to reboot HT801 v2 "
                    "(re-registers in ~20 seconds)..."
                ),
            },
        )

    # --- WhatsApp Linking (8-char code & QR) ---
    @app.post("/api/whatsapp/pair-code")
    async def api_whatsapp_pair_code(payload: dict[str, Any]) -> dict[str, Any]:
        if services.whatsapp.status().link_state == WhatsAppLinkState.LINKED:
            raise HTTPException(
                status_code=409,
                detail="WhatsApp is already linked.",
            )
        raw_phone = str(payload.get("phone", "")).strip()
        e164 = normalize_phone_number(
            raw_phone,
            default_country_code=services.orchestrator.config.default_country_code,
            smart_us_uk_ie=services.orchestrator.config.ata.smart_us_uk_ie_dialing,
        )
        if not e164:
            raise HTTPException(
                status_code=400,
                detail="Please enter a valid phone number (e.g. 087 123 4567 or +353871234567).",
            )
        try:
            code = await services.whatsapp.request_phone_pairing_code(e164)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return {"phone": e164, "code": code}

    @app.get("/api/whatsapp/qr.png")
    async def api_whatsapp_qr() -> Response:
        png = await services.whatsapp.get_qr_code_png()
        if not png:
            raise HTTPException(status_code=404, detail="QR code not currently available")
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/whatsapp/disconnect")
    async def api_whatsapp_disconnect() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={
                    "ok": False,
                    "message": "Cannot disconnect WhatsApp while a call is active.",
                },
            )
        disconnected = await services.whatsapp.disconnect_account()
        wa = services.whatsapp.status()
        if not disconnected:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "message": "Could not disconnect WhatsApp — browser is not connected.",
                },
            )
        return JSONResponse(
            content={
                "ok": True,
                "whatsapp": {
                    "link_state": wa.link_state.value,
                    "linked": wa.link_state == WhatsAppLinkState.LINKED,
                },
                "message": "WhatsApp disconnected. You can now link a new account below.",
            }
        )

    # --- Speed Dial CRUD ---
    @app.get("/api/speed-dial")
    async def api_list_speed_dial() -> dict[str, Any]:
        return {"entries": [asdict(e) for e in services.speed_dial.list_entries()]}

    @app.post("/api/speed-dial")
    async def api_upsert_speed_dial(payload: dict[str, Any]) -> dict[str, Any]:
        key = str(payload.get("key", "")).strip()
        name = str(payload.get("name", "")).strip()
        phone = str(payload.get("phone", "")).strip()
        try:
            entry = services.speed_dial.upsert(
                key,
                name,
                phone,
                default_country_code=services.orchestrator.config.default_country_code,
                smart_us_uk_ie=services.orchestrator.config.ata.smart_us_uk_ie_dialing,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"entry": asdict(entry)}

    @app.delete("/api/speed-dial/{key}")
    async def api_delete_speed_dial(key: str) -> dict[str, Any]:
        deleted = services.speed_dial.delete(key)
        if not deleted:
            raise HTTPException(status_code=404, detail=f"Speed dial '{key}' not found")
        return {"deleted": True, "key": key}

    # --- Settings & Handset Controls ---
    @app.post("/api/settings/country-code")
    async def api_set_country_code(payload: dict[str, Any]) -> dict[str, Any]:
        raw = str(payload.get("default_country_code", "")).strip()
        digits = "".join(ch for ch in raw if ch.isdigit())
        if not digits or len(digits) > 4:
            raise HTTPException(status_code=400, detail="Enter a valid country code like +353")
        cfg = services.config_store.load()
        cfg.default_country_code = f"+{digits}"
        services.save_config(cfg)
        if not services.orchestrator.is_busy_for_update and services.ata.status().registered:
            asyncio.create_task(services.sync_ata_config())
        return {"default_country_code": cfg.default_country_code}

    @app.post("/api/settings/audio")
    async def api_set_audio(payload: dict[str, Any]) -> dict[str, Any]:
        cfg = services.config_store.load()
        if "speaker_volume" in payload:
            cfg.audio.speaker_volume = max(0.0, min(1.5, float(payload["speaker_volume"])))
            await services.prompts.set_speaker_volume(cfg.audio.speaker_volume)
        if "mic_gain" in payload:
            cfg.audio.mic_gain = max(0.0, min(1.5, float(payload["mic_gain"])))
            await services.prompts.set_mic_gain(cfg.audio.mic_gain)
        services.save_config(cfg)
        return {
            "speaker_volume": cfg.audio.speaker_volume,
            "mic_gain": cfg.audio.mic_gain,
        }

    @app.post("/api/handset/test-ring")
    async def api_test_ring() -> dict[str, Any]:
        if services.orchestrator.is_busy_for_update:
            raise HTTPException(status_code=409, detail="Cannot test ring while a call is active.")
        if not services.ata.status().registered:
            raise HTTPException(
                status_code=503,
                detail="Grandstream HT801 v2 is not registered yet. Check the Ethernet cable.",
            )
        asyncio.create_task(services.ata.test_ring(duration_sec=4.0))
        return {"ok": True, "message": "Ringing landline phone for 4 seconds."}

    # --- Wi-Fi Setup ---
    @app.get("/api/wifi/scan")
    async def api_wifi_scan() -> dict[str, Any]:
        nets = await services.wifi.scan_networks()
        return {"networks": [asdict(n) for n in nets]}

    @app.post("/api/wifi/connect")
    async def api_wifi_connect(payload: dict[str, Any]) -> dict[str, Any]:
        if services.orchestrator.is_busy_for_update:
            raise HTTPException(
                status_code=409,
                detail="Cannot change Wi-Fi while a call is active.",
            )
        ssid = str(payload.get("ssid", "")).strip()
        password = str(payload.get("password", ""))
        if not ssid:
            raise HTTPException(status_code=400, detail="Please select or enter a Wi-Fi name.")
        result = await services.wifi.connect_with_rollback(ssid, password)
        return wifi_connect_result_to_dict(result)

    @app.post("/api/wifi/start-ap")
    async def api_wifi_start_ap() -> dict[str, Any]:
        if services.orchestrator.is_busy_for_update:
            raise HTTPException(
                status_code=409,
                detail="Cannot start setup hotspot while a call is active.",
            )
        st = await services.wifi.start_ap_mode()
        return asdict(st)

    @app.post("/api/wifi/forget")
    async def api_wifi_forget(payload: dict[str, Any] | None = None) -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot forget Wi-Fi while a call is active."},
            )
        forget_all = bool((payload or {}).get("all", False))
        prev = services.wifi.cached_status()
        forgotten_ssid = prev.ssid if prev.connected and prev.ssid else None
        if not forget_all and hasattr(services.wifi, "forget_current_wifi_and_start_ap"):
            st = await services.wifi.forget_current_wifi_and_start_ap()
        else:
            st = await services.wifi.forget_wifi_and_start_ap()
        if not st.ap_mode:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "wifi": asdict(st),
                    "message": st.last_message
                    or "Could not forget Wi-Fi and start setup hotspot.",
                },
            )
        label = (
            "All saved Wi-Fi networks"
            if forget_all
            else (f"Wi-Fi '{forgotten_ssid}'" if forgotten_ssid else "Saved Wi-Fi")
        )
        return JSONResponse(
            content={
                "ok": True,
                "forgotten_ssid": forgotten_ssid,
                "forgot_all": forget_all,
                "wifi": asdict(st),
                "message": (
                    f"{label} forgotten. Reconnect your phone to '{st.ssid}' "
                    f"and open http://{st.ip_address or '192.168.4.1'}."
                ),
            }
        )

    # --- Diagnostics & Updates ---
    @app.get("/api/diagnostics.zip")
    async def api_diagnostics() -> Response:
        blob = await asyncio.to_thread(services.build_diagnostics_zip)
        return Response(
            content=blob,
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="whatsapp-phone-diagnostics.zip"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/api/updates/check")
    async def api_check_updates() -> dict[str, Any]:
        from whatsapp_phone.updater.release_client import GitHubReleaseClient

        cfg = services.config_store.load()
        client = GitHubReleaseClient(cfg.updater.github_repo)
        current = services.boot_version
        try:
            release = await client.fetch_latest_release()
        except Exception as exc:
            return {
                "ok": False,
                "current_version": current,
                "update_available": False,
                "message": f"Could not check GitHub Releases: {exc}",
            }

        available = False
        blocklisted = False
        if release is not None:
            try:
                available = is_newer_version(release.version, current)
            except ValueError:
                available = release.version != current
            blocklisted = release.version in services.read_blocklist()
        return {
            "ok": True,
            "current_version": current,
            "latest_version": release.version if release else current,
            "update_available": available and not blocklisted,
            "blocklisted": blocklisted,
            "release_notes": release.body if release else "",
        }

    @app.post("/api/updates/apply")
    async def api_apply_update() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "A call is active. Update deferred until idle."},
            )
        ok, msg = await services.trigger_update_apply_async()
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "ok": ok,
                "message": msg
                or (
                    "Update scheduled. The phone will update automatically "
                    "if a newer version is ready."
                ),
            },
        )

    # --- Collapsed Advanced Configuration API ---
    @app.get("/api/advanced/config")
    async def api_get_advanced_config() -> dict[str, Any]:
        cfg_dict = services.config_store.load().to_dict()
        if isinstance(cfg_dict.get("ata"), dict):
            cfg_dict["ata"]["sip_password_set"] = bool(cfg_dict["ata"].get("sip_password"))
            cfg_dict["ata"]["sip_password"] = ""
        return {
            "config": cfg_dict,
            "blocklist": services.read_blocklist(),
        }

    @app.post("/api/advanced/config")
    async def api_set_advanced_config(payload: dict[str, Any]) -> dict[str, Any]:
        try:
            cfg = services.update_advanced_config(payload)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not services.orchestrator.is_busy_for_update and services.ata.status().registered:
            asyncio.create_task(services.sync_ata_config())
        cfg_dict = cfg.to_dict()
        if isinstance(cfg_dict.get("ata"), dict):
            cfg_dict["ata"]["sip_password_set"] = bool(cfg_dict["ata"].get("sip_password"))
            cfg_dict["ata"]["sip_password"] = ""
        return {"ok": True, "config": cfg_dict}

    @app.get("/api/advanced/selectors")
    async def api_get_selectors() -> dict[str, Any]:
        bundle = services.get_active_selectors()
        return {"source": bundle.source, "selectors": bundle.to_dict()}

    @app.post("/api/advanced/selectors")
    async def api_set_selectors(payload: dict[str, Any]) -> dict[str, Any]:
        raw_selectors = payload.get("selectors", payload)
        if not isinstance(raw_selectors, dict):
            raise HTTPException(status_code=400, detail="Selectors payload must be a JSON object")
        try:
            bundle = services.apply_selectors_override(raw_selectors)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "source": bundle.source,
            "message": "Selectors override saved and hot-reloaded immediately.",
        }

    @app.delete("/api/advanced/selectors")
    async def api_reset_selectors() -> dict[str, Any]:
        bundle = services.reset_selectors_override()
        return {
            "ok": True,
            "source": bundle.source,
            "selectors": bundle.to_dict(),
            "message": "Reset to bundled selectors.json.",
        }

    @app.delete("/api/advanced/blocklist")
    async def api_clear_blocklist() -> dict[str, Any]:
        services.clear_blocklist()
        return {"ok": True, "message": "Update blocklist cleared."}

    @app.post("/api/advanced/reload-whatsapp")
    async def api_reload_whatsapp() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot reload WhatsApp during an active call."},
            )
        reloaded = await services.whatsapp.reload_page()
        return JSONResponse(
            content={
                "ok": reloaded,
                "message": (
                    "WhatsApp Web reloaded."
                    if reloaded
                    else "Browser not connected — try 'Restart Audio & Browser' below."
                ),
            }
        )

    @app.post("/api/advanced/restart-service")
    async def api_restart_service() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot restart during an active call."},
            )
        ok, msg = await services.trigger_system_action_async("restart_service")
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "ok": ok,
                "message": msg or "Restarting phone service (takes ~5 seconds)...",
            },
        )

    @app.post("/api/advanced/restart-browser")
    async def api_restart_browser() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot restart during an active call."},
            )
        ok, msg = await services.trigger_system_action_async("restart_browser")
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "ok": ok,
                "message": msg
                or "Restarting audio stack, browser, and phone service (~10 seconds)...",
            },
        )

    @app.post("/api/advanced/reboot")
    async def api_reboot_device() -> Response:
        if services.orchestrator.is_busy_for_update:
            return JSONResponse(
                status_code=409,
                content={"ok": False, "message": "Cannot reboot during an active call."},
            )
        ok, msg = await services.trigger_system_action_async("reboot")
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "ok": ok,
                "message": msg or "Rebooting Raspberry Pi (back online in ~30 seconds)...",
            },
        )

    # Catch-all for randomized iOS/OS captive portal probe paths (e.g. captive.apple.com/<token>)
    @app.api_route("/{full_path:path}", methods=["GET", "HEAD"])
    async def captive_portal_catchall(full_path: str, request: Request) -> Response:
        if full_path.startswith(("api/", "static/", "provision/")) or full_path in {
            "api",
            "static",
            "provision",
        }:
            raise HTTPException(status_code=404, detail="Not Found")

        wifi = await services.wifi.refresh_status()
        host_header = str(request.headers.get("host", ""))
        if _is_local_portal_host(host_header, services) and full_path in _LOCAL_ASSET_PROBE_PATHS:
            raise HTTPException(status_code=404, detail="Not Found")

        if wifi.ap_mode or not wifi.connected:
            return RedirectResponse(
                url=_captive_portal_target(services),
                status_code=302,
                headers=_CAPTIVE_NO_CACHE_HEADERS,
            )
        raise HTTPException(status_code=404, detail="Not Found")

    return app
