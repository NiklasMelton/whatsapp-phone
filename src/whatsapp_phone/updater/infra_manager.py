"""Declarative release-driven system package & Chromium update manager.

Applies `infra.json` from a release directory safely (root-only, gated on
call-idle by AtomicUpdater) so Debian's `chromium`, PipeWire, and ATA DHCP
configs stay current without ever restarting the browser mid-call.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger("whatsapp_phone.updater.infra")

DEFAULT_CHROMIUM_ENV_PATH = Path("/etc/whatsapp-phone/chromium-extra-flags.env")
DEFAULT_CHROMIUM_POLICY_PATH = Path("/etc/chromium/policies/managed/whatsapp-phone.json")
DEFAULT_AP_DHCP_CONF_PATH = Path("/etc/whatsapp-phone/dnsmasq-ap.conf")
DEFAULT_ATA_DHCP_CONF_PATH = Path("/etc/whatsapp-phone/dnsmasq-ata.conf")
DEFAULT_PIPEWIRE_AUDIO_CONF_PATH = Path(
    "/etc/pipewire/pipewire.conf.d/51-whatsapp-phone-audio.conf"
)
DEFAULT_PIPEWIRE_PULSE_CONF_PATH = Path(
    "/etc/pipewire/pipewire-pulse.conf.d/51-whatsapp-phone-pulse.conf"
)
DEFAULT_WIREPLUMBER_CONF_PATH = Path(
    "/etc/wireplumber/wireplumber.conf.d/51-whatsapp-phone-audio.conf"
)
DEFAULT_SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")

MANAGED_SYSTEMD_UNITS: tuple[str, ...] = (
    "whatsapp-phone-ata-dhcp.service",
    "whatsapp-phone-audio.service",
    "whatsapp-phone-xvfb.service",
    "whatsapp-phone-browser.service",
    "whatsapp-phone.service",
    "whatsapp-phone-wifi-watchdog.service",
    "whatsapp-phone-updater.service",
    "whatsapp-phone-updater.timer",
    "whatsapp-phone-update-trigger.path",
)


@dataclass(frozen=True, slots=True)
class InfraManifest:
    schema_version: int = 1
    apt_ensure: tuple[str, ...] = ()
    apt_upgrade: tuple[str, ...] = ()
    apt_pins: dict[str, str] = field(default_factory=dict)
    chromium_extra_flags: tuple[str, ...] = ()

    @classmethod
    def load(cls, path: Path) -> InfraManifest:
        if not path.is_file():
            return cls()
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        schema_version = int(raw.get("schema_version", 1))
        if schema_version < 1:
            raise ValueError(f"Unsupported infra.json schema_version: {schema_version}")
        return cls(
            schema_version=schema_version,
            apt_ensure=tuple(str(p).strip() for p in raw.get("apt_ensure", []) if str(p).strip()),
            apt_upgrade=tuple(str(p).strip() for p in raw.get("apt_upgrade", []) if str(p).strip()),
            apt_pins={
                str(k).strip(): str(v).strip()
                for k, v in dict(raw.get("apt_pins", {})).items()
                if str(k).strip() and str(v).strip()
            },
            chromium_extra_flags=tuple(
                str(f).strip() for f in raw.get("chromium_extra_flags", []) if str(f).strip()
            ),
        )


@dataclass(frozen=True, slots=True)
class InfraApplyResult:
    ok: bool
    browser_restart_needed: bool = False
    audio_restart_needed: bool = False
    systemd_reloaded: bool = False
    upgraded_packages: tuple[str, ...] = ()
    message: str = ""


def write_chromium_flags_env(
    flags: tuple[str, ...], env_path: Path = DEFAULT_CHROMIUM_ENV_PATH
) -> bool:
    """Write CHROMIUM_EXTRA_FLAGS env file if changed; returns True if content changed."""
    quoted = " ".join(shlex.quote(f) for f in flags)
    content = f'CHROMIUM_EXTRA_FLAGS="{quoted}"\n'
    if env_path.is_file() and env_path.read_text(encoding="utf-8") == content:
        return False
    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_path.with_suffix(".env.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, env_path)
    return True


def _sync_file_if_changed(src: Path, dest: Path) -> bool:
    """Atomically copy a config file if source exists and content differs."""
    if not src.is_file():
        return False
    new_content = src.read_text(encoding="utf-8")
    if dest.is_file() and dest.read_text(encoding="utf-8") == new_content:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".tmp")
    tmp.write_text(new_content, encoding="utf-8")
    os.replace(tmp, dest)
    return True


def sync_ap_dhcp_config(
    release_dir: Path, dhcp_dest: Path = DEFAULT_AP_DHCP_CONF_PATH
) -> bool:
    """Sync setup hotspot captive-portal dnsmasq config from release if changed."""
    src = release_dir / "install" / "config" / "dnsmasq" / "whatsapp-phone-ap.conf"
    return _sync_file_if_changed(src, dhcp_dest)


def sync_ata_dhcp_config(
    release_dir: Path, dhcp_dest: Path = DEFAULT_ATA_DHCP_CONF_PATH
) -> bool:
    """Sync direct-Ethernet Grandstream HT801 v2 dnsmasq DHCP config from release if changed."""
    src = release_dir / "install" / "config" / "dnsmasq" / "whatsapp-phone-ata.conf"
    return _sync_file_if_changed(src, dhcp_dest)


def sync_pipewire_configs(
    release_dir: Path,
    audio_dest: Path = DEFAULT_PIPEWIRE_AUDIO_CONF_PATH,
    pulse_dest: Path = DEFAULT_PIPEWIRE_PULSE_CONF_PATH,
    wireplumber_dest: Path = DEFAULT_WIREPLUMBER_CONF_PATH,
) -> bool:
    """Sync PipeWire, pipewire-pulse, and WirePlumber configs from release if changed."""
    audio_src = release_dir / "install" / "config" / "pipewire" / "51-whatsapp-phone-audio.conf"
    pulse_src = release_dir / "install" / "config" / "pipewire" / "51-whatsapp-phone-pulse.conf"
    wp_src = release_dir / "install" / "config" / "wireplumber" / "51-whatsapp-phone-audio.conf"
    audio_changed = _sync_file_if_changed(audio_src, audio_dest)
    pulse_changed = _sync_file_if_changed(pulse_src, pulse_dest)
    wp_changed = _sync_file_if_changed(wp_src, wireplumber_dest)
    return audio_changed or pulse_changed or wp_changed


def sync_chromium_policy(
    release_dir: Path, policy_dest: Path = DEFAULT_CHROMIUM_POLICY_PATH
) -> bool:
    """Sync Chromium managed policy (disables video capture, allows audio capture)."""
    src = (
        release_dir
        / "install"
        / "config"
        / "chromium"
        / "policies"
        / "managed"
        / "whatsapp-phone.json"
    )
    return _sync_file_if_changed(src, policy_dest)


def sync_systemd_units(
    release_dir: Path, unit_dir: Path = DEFAULT_SYSTEMD_UNIT_DIR
) -> list[str]:
    """Sync managed systemd unit files from a release; return names of changed units."""
    src_dir = release_dir / "install" / "systemd"
    if not src_dir.is_dir():
        return []
    changed: list[str] = []
    for unit_name in MANAGED_SYSTEMD_UNITS:
        src = src_dir / unit_name
        dest = unit_dir / unit_name
        if _sync_file_if_changed(src, dest):
            changed.append(unit_name)
    return changed


async def apply_infra_manifest(
    release_dir: Path,
    *,
    allow_apt_upgrades: bool = False,
    chromium_env_path: Path = DEFAULT_CHROMIUM_ENV_PATH,
    chromium_policy_path: Path = DEFAULT_CHROMIUM_POLICY_PATH,
    ap_dhcp_conf_path: Path = DEFAULT_AP_DHCP_CONF_PATH,
    ata_dhcp_conf_path: Path = DEFAULT_ATA_DHCP_CONF_PATH,
    pipewire_audio_conf_path: Path = DEFAULT_PIPEWIRE_AUDIO_CONF_PATH,
    pipewire_pulse_conf_path: Path = DEFAULT_PIPEWIRE_PULSE_CONF_PATH,
    systemd_unit_dir: Path = DEFAULT_SYSTEMD_UNIT_DIR,
) -> InfraApplyResult:
    """Apply infra.json configs, systemd units, Chromium policy/flags, and optional apt upgrades."""
    manifest_path = release_dir / "infra.json"
    if not manifest_path.is_file():
        return InfraApplyResult(ok=True, message="No infra.json in release.")

    try:
        manifest = InfraManifest.load(manifest_path)
    except Exception as exc:
        return InfraApplyResult(ok=False, message=f"Invalid infra.json: {exc}")

    flags_changed = False
    try:
        flags_changed = write_chromium_flags_env(manifest.chromium_extra_flags, chromium_env_path)
    except OSError as exc:
        logger.warning("Could not write %s: %s", chromium_env_path, exc)

    audio_restart_needed = False
    policy_changed = False
    systemd_reloaded = False
    if os.geteuid() == 0:
        try:
            policy_changed = sync_chromium_policy(release_dir, chromium_policy_path)
        except OSError as exc:
            logger.warning("Could not sync Chromium policy %s: %s", chromium_policy_path, exc)

        try:
            changed_units = sync_systemd_units(release_dir, systemd_unit_dir)
            if changed_units and shutil.which("systemctl"):
                proc = await asyncio.create_subprocess_exec(
                    "systemctl",
                    "daemon-reload",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
                systemd_reloaded = True
                if "whatsapp-phone-audio.service" in changed_units:
                    audio_restart_needed = True
                if "whatsapp-phone-browser.service" in changed_units:
                    flags_changed = True
        except OSError as exc:
            logger.warning("Could not sync systemd units: %s", exc)

        try:
            sync_ap_dhcp_config(release_dir, ap_dhcp_conf_path)
        except OSError as exc:
            logger.warning("Could not sync AP DHCP config %s: %s", ap_dhcp_conf_path, exc)

        try:
            if sync_ata_dhcp_config(release_dir, ata_dhcp_conf_path) and shutil.which("systemctl"):
                proc = await asyncio.create_subprocess_exec(
                    "systemctl",
                    "restart",
                    "whatsapp-phone-ata-dhcp.service",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
        except OSError as exc:
            logger.warning("Could not sync ATA DHCP config %s: %s", ata_dhcp_conf_path, exc)

        try:
            if sync_pipewire_configs(
                release_dir,
                audio_dest=pipewire_audio_conf_path,
                pulse_dest=pipewire_pulse_conf_path,
            ):
                audio_restart_needed = True
            if audio_restart_needed and shutil.which("systemctl"):
                proc = await asyncio.create_subprocess_exec(
                    "systemctl",
                    "restart",
                    "whatsapp-phone-audio.service",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await proc.wait()
        except OSError as exc:
            logger.warning("Could not sync PipeWire configs: %s", exc)

    browser_restart_needed = flags_changed or policy_changed or audio_restart_needed
    if not allow_apt_upgrades or not shutil.which("apt-get") or os.geteuid() != 0:
        if browser_restart_needed and os.geteuid() == 0 and shutil.which("systemctl"):
            proc = await asyncio.create_subprocess_exec(
                "systemctl",
                "restart",
                "whatsapp-phone-browser.service",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            await proc.wait()
        return InfraApplyResult(
            ok=True,
            browser_restart_needed=browser_restart_needed,
            audio_restart_needed=audio_restart_needed,
            systemd_reloaded=systemd_reloaded,
            message="Applied configs and Chromium flags (apt upgrades skipped).",
        )

    def _run_apt() -> InfraApplyResult:
        env = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
        before_chromium = _dpkg_version("chromium")

        # Only install MISSING packages from apt_ensure (plus explicitly pinned versions)
        # so apt_ensure never silently upgrades already-installed Chromium/PipeWire.
        install_specs: list[str] = []
        for pkg in manifest.apt_ensure:
            pin = manifest.apt_pins.get(pkg)
            if pin:
                if _dpkg_version(pkg) != pin:
                    install_specs.append(f"{pkg}={pin}")
            elif not _is_pkg_installed(pkg):
                install_specs.append(pkg)

        upgrade_pkgs = [p for p in manifest.apt_upgrade if p not in manifest.apt_pins]

        if install_specs or upgrade_pkgs:
            subprocess.run(["apt-get", "update", "-qq"], env=env, check=True)

        if install_specs:
            subprocess.run(
                [
                    "apt-get",
                    "install",
                    "-y",
                    "--no-install-recommends",
                    "--allow-downgrades",
                    *install_specs,
                ],
                env=env,
                check=True,
            )

        if upgrade_pkgs:
            subprocess.run(
                [
                    "apt-get",
                    "install",
                    "-y",
                    "--only-upgrade",
                    "--no-install-recommends",
                    *upgrade_pkgs,
                ],
                env=env,
                check=True,
            )

        after_chromium = _dpkg_version("chromium")
        chromium_changed = before_chromium != after_chromium
        upgraded = ("chromium",) if chromium_changed else ()
        return InfraApplyResult(
            ok=True,
            browser_restart_needed=browser_restart_needed or chromium_changed,
            audio_restart_needed=audio_restart_needed,
            systemd_reloaded=systemd_reloaded,
            upgraded_packages=upgraded,
            message=(
                f"Chromium updated {before_chromium} -> {after_chromium}"
                if chromium_changed
                else "System infrastructure packages up to date."
            ),
        )

    try:
        result = await asyncio.to_thread(_run_apt)
    except Exception as exc:
        logger.exception("Failed applying infra.json via apt-get")
        return InfraApplyResult(ok=False, message=f"apt-get infra update failed: {exc}")

    if result.browser_restart_needed and shutil.which("systemctl"):
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "restart",
            "whatsapp-phone-browser.service",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        await proc.wait()

    return result


def _is_pkg_installed(pkg: str) -> bool:
    try:
        out = subprocess.check_output(
            ["dpkg-query", "-W", "-f=${Status}", pkg],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip() == "install ok installed"
    except Exception:
        return False


def _dpkg_version(pkg: str) -> str:
    try:
        out = subprocess.check_output(
            ["dpkg-query", "-W", "-f=${Version}", pkg],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return ""
