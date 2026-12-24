"""Power-loss-safe configuration and persistent state management."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_STATE_DIR = Path("/var/lib/whatsapp-phone")
DEFAULT_CONTROL_SOCKET = Path("/run/whatsapp-phone-control/control.sock")
DEFAULT_GITHUB_REPO = "Niklasmelton/whatsapp-phone"
LEGACY_DEFAULT_ATA_DIAL_PLAN = "{ x+ | *x+ | **x+ | *xx*x+ }"
DEFAULT_ATA_DIAL_PLAN = "auto"


def atomic_write_json(path: Path, payload: Any, *, mode: int | None = None) -> None:
    """Write JSON atomically using temp file + fsync + os.replace.

    Protects persistent state on microSD cards from sudden power outages.
    Pass ``mode=0o644`` when a root-owned service writes non-secret status files
    that the unprivileged ``whatsapp-phone`` daemon must read.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of a directory after atomic rename."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def resolve_state_dir(override: Path | str | None = None) -> Path:
    """Resolve persistent state directory from override, env, or default."""
    if override is not None:
        return Path(override)
    env_dir = os.environ.get("WHATSAPP_PHONE_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return DEFAULT_STATE_DIR


def resolve_control_socket_path(
    state_dir: Path | str | None = None,
    override: Path | str | None = None,
) -> Path:
    """Resolve the root watchdog Unix-domain control socket path."""
    if override is not None:
        return Path(override)
    env_sock = os.environ.get("WHATSAPP_PHONE_CONTROL_SOCKET")
    if env_sock:
        return Path(env_sock)
    resolved_state = resolve_state_dir(state_dir)
    if resolved_state == DEFAULT_STATE_DIR:
        return DEFAULT_CONTROL_SOCKET
    return resolved_state / "control.sock"


@dataclass(slots=True)
class AudioConfig:
    speaker_volume: float = 0.85  # 0.0 .. 1.5
    mic_gain: float = 0.85  # 0.0 .. 1.5
    rtp_codec: str = "auto"  # "auto" (PCMA/PCMU matching HT801 v2 offer) | "pcma" | "pcmu"
    virtual_sink: str = "whatsapp_handset_sink"
    virtual_source: str = "whatsapp_handset_mic"
    virtual_mic_sink: str = "whatsapp_mic_sink"


@dataclass(slots=True)
class ATAConfig:
    """Direct-Ethernet Grandstream HT801 v2 SIP/RTP settings."""

    ethernet_interface: str = "eth0"
    server_ip: str = "10.77.0.1"
    sip_bind_host: str = "0.0.0.0"
    sip_port: int = 5060
    sip_user: str = "1001"
    sip_password: str = ""
    rtp_port_min: int = 16384
    rtp_port_max: int = 16484
    options_interval_sec: float = 15.0
    dhcp_lease_file: str = "/run/whatsapp-phone-ata-dhcp/leases"
    dial_plan: str = DEFAULT_ATA_DIAL_PLAN
    no_key_timeout_sec: int = 4
    smart_us_uk_ie_dialing: bool = True


@dataclass(slots=True)
class WiFiConfig:
    ap_ssid: str = "WhatsAppPhone-Setup"
    ap_ip: str = "192.168.4.1"
    boot_connect_timeout_sec: int = 60
    switch_connect_timeout_sec: int = 30
    ap_retry_interval_sec: int = 180
    offline_ap_fallback_sec: int = 180
    hostname: str = "whatsapp-phone"


@dataclass(slots=True)
class UpdaterConfig:
    github_repo: str = DEFAULT_GITHUB_REPO
    auto_update_enabled: bool = True
    auto_upgrade_chromium: bool = False
    check_hour_local: int = 4
    health_check_timeout_sec: int = 90
    keep_releases: int = 3


@dataclass(slots=True)
class AppConfig:
    default_country_code: str = "+353"
    timezone: str = "Europe/Dublin"
    cdp_url: str = "http://127.0.0.1:9222"
    web_host: str = "0.0.0.0"
    web_port: int = 80
    audio: AudioConfig = field(default_factory=AudioConfig)
    ata: ATAConfig = field(default_factory=ATAConfig)
    wifi: WiFiConfig = field(default_factory=WiFiConfig)
    updater: UpdaterConfig = field(default_factory=UpdaterConfig)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AppConfig:
        audio_raw: dict[str, Any] = (
            audio_val if isinstance(audio_val := data.get("audio"), dict) else {}
        )
        ata_raw: dict[str, Any] = ata_val if isinstance(ata_val := data.get("ata"), dict) else {}
        wifi_raw: dict[str, Any] = (
            wifi_val if isinstance(wifi_val := data.get("wifi"), dict) else {}
        )
        upd_raw: dict[str, Any] = (
            upd_val if isinstance(upd_val := data.get("updater"), dict) else {}
        )
        rtp_min = max(1024, min(65000, _safe_int(ata_raw.get("rtp_port_min"), 16384)))
        rtp_max = max(rtp_min + 2, min(65534, _safe_int(ata_raw.get("rtp_port_max"), 16484)))
        return cls(
            default_country_code=_normalize_country_code(
                str(data.get("default_country_code", "+353"))
            ),
            timezone=str(data.get("timezone", "Europe/Dublin")),
            cdp_url=str(data.get("cdp_url", "http://127.0.0.1:9222")),
            web_host=str(data.get("web_host", "0.0.0.0")),
            web_port=_safe_int(data.get("web_port"), 80),
            audio=AudioConfig(
                speaker_volume=_clamp(_safe_float(audio_raw.get("speaker_volume"), 0.85), 0.0, 1.5),
                mic_gain=_clamp(_safe_float(audio_raw.get("mic_gain"), 0.85), 0.0, 1.5),
                rtp_codec=_validate_rtp_codec(str(audio_raw.get("rtp_codec", "auto"))),
                virtual_sink=str(audio_raw.get("virtual_sink", "whatsapp_handset_sink")),
                virtual_source=_migrate_virtual_source(
                    str(audio_raw.get("virtual_source", "whatsapp_handset_mic"))
                ),
                virtual_mic_sink=str(audio_raw.get("virtual_mic_sink", "whatsapp_mic_sink")),
            ),
            ata=ATAConfig(
                ethernet_interface=str(ata_raw.get("ethernet_interface", "eth0")).strip() or "eth0",
                server_ip=str(ata_raw.get("server_ip", "10.77.0.1")).strip() or "10.77.0.1",
                sip_bind_host=str(ata_raw.get("sip_bind_host", "0.0.0.0")).strip() or "0.0.0.0",
                sip_port=max(1024, min(65535, _safe_int(ata_raw.get("sip_port"), 5060))),
                sip_user=str(ata_raw.get("sip_user", "1001")).strip() or "1001",
                sip_password=str(ata_raw.get("sip_password", "")),
                rtp_port_min=rtp_min,
                rtp_port_max=rtp_max,
                options_interval_sec=max(
                    5.0, min(120.0, _safe_float(ata_raw.get("options_interval_sec"), 15.0))
                ),
                dhcp_lease_file=str(
                    ata_raw.get("dhcp_lease_file", "/run/whatsapp-phone-ata-dhcp/leases")
                ),
                dial_plan=_migrate_dial_plan(str(ata_raw.get("dial_plan", DEFAULT_ATA_DIAL_PLAN))),
                no_key_timeout_sec=max(1, min(15, _safe_int(ata_raw.get("no_key_timeout_sec"), 4))),
                smart_us_uk_ie_dialing=bool(ata_raw.get("smart_us_uk_ie_dialing", True)),
            ),
            wifi=WiFiConfig(
                ap_ssid=str(wifi_raw.get("ap_ssid", "WhatsAppPhone-Setup")),
                ap_ip=str(wifi_raw.get("ap_ip", "192.168.4.1")),
                boot_connect_timeout_sec=max(
                    5, _safe_int(wifi_raw.get("boot_connect_timeout_sec"), 60)
                ),
                switch_connect_timeout_sec=max(
                    10, _safe_int(wifi_raw.get("switch_connect_timeout_sec"), 30)
                ),
                ap_retry_interval_sec=max(
                    30, _safe_int(wifi_raw.get("ap_retry_interval_sec"), 180)
                ),
                offline_ap_fallback_sec=max(
                    30, _safe_int(wifi_raw.get("offline_ap_fallback_sec"), 180)
                ),
                hostname=str(wifi_raw.get("hostname", "whatsapp-phone")),
            ),
            updater=UpdaterConfig(
                github_repo=str(upd_raw.get("github_repo", DEFAULT_GITHUB_REPO)),
                auto_update_enabled=bool(upd_raw.get("auto_update_enabled", True)),
                auto_upgrade_chromium=bool(upd_raw.get("auto_upgrade_chromium", False)),
                check_hour_local=_safe_int(upd_raw.get("check_hour_local"), 4) % 24,
                health_check_timeout_sec=max(
                    15, _safe_int(upd_raw.get("health_check_timeout_sec"), 90)
                ),
                keep_releases=max(2, _safe_int(upd_raw.get("keep_releases"), 3)),
            ),
        )


class ConfigStore:
    """Loads and atomically saves AppConfig under <state_dir>/config.json."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.path = self.state_dir / "config.json"

    def load(self) -> AppConfig:
        if not self.path.is_file():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            # Never crash on corrupted JSON; return safe defaults.
            return AppConfig()
        if not isinstance(raw, dict):
            return AppConfig()
        try:
            return AppConfig.from_dict(raw)
        except (TypeError, ValueError):
            return AppConfig()

    def save(self, config: AppConfig) -> None:
        atomic_write_json(self.path, config.to_dict(), mode=0o640)


def _safe_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_country_code(raw: str) -> str:
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return "+353"
    return f"+{digits}"


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _validate_rtp_codec(codec: str) -> str:
    normalized = codec.strip().lower()
    if normalized in {"auto", "pcma", "pcmu"}:
        return normalized
    return "auto"


def _migrate_virtual_source(name: str) -> str:
    if not name or name == "whatsapp_handset_source":
        return "whatsapp_handset_mic"
    return name


def _migrate_dial_plan(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned or cleaned == LEGACY_DEFAULT_ATA_DIAL_PLAN:
        return DEFAULT_ATA_DIAL_PLAN
    return cleaned
