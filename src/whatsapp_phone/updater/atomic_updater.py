"""Atomic release updater with call-idle gating, SHA-256 verification, and auto-rollback."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from whatsapp_phone.config import ConfigStore, atomic_write_json, resolve_state_dir
from whatsapp_phone.updater.infra_manager import InfraApplyResult, apply_infra_manifest
from whatsapp_phone.updater.release_client import (
    GitHubReleaseClient,
    ReleaseClient,
    is_newer_version,
    parse_sha256sums,
    verify_sha256,
)

logger = logging.getLogger("whatsapp_phone.updater")

DEFAULT_INSTALL_ROOT = Path("/opt/whatsapp-phone")
DEFAULT_PIP_CACHE_DIR = Path("/var/cache/whatsapp-phone/pip")

HealthChecker = Callable[[], Awaitable[dict[str, Any] | None]]
ServiceRestarter = Callable[[], Awaitable[bool]]
ReleasePreparer = Callable[[Path], Awaitable[bool]]
InfraApplier = Callable[[Path, bool], Awaitable[InfraApplyResult]]


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    # status: up_to_date | deferred_busy | skipped_blocklisted | updated | rolled_back | failed
    status: str
    from_version: str | None
    to_version: str | None
    message: str


def atomic_symlink_swap(link_path: Path, target: Path) -> None:
    """Atomically replace symlink `link_path` to point to `target` via os.replace."""
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.next.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(str(target), str(tmp_link))
    os.replace(str(tmp_link), str(link_path))


def safe_extract_tarball(tarball_path: Path, dest_dir: Path) -> None:
    """Safely extract a release tarball while blocking path traversal attacks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    with tarfile.open(tarball_path, "r:gz") as tf:
        for member in tf.getmembers():
            member_path = (dest_dir / member.name).resolve()
            if not str(member_path).startswith(str(resolved_dest)):
                raise ValueError(f"Unsafe path in release tarball: {member.name!r}")
        tf.extractall(path=dest_dir, filter="data")


class AtomicUpdater:
    """Manages safe, zero-brick updates under /opt/whatsapp-phone/releases/<version>."""

    def __init__(
        self,
        *,
        install_root: Path = DEFAULT_INSTALL_ROOT,
        state_dir: Path | str | None = None,
        release_client: ReleaseClient | None = None,
        health_checker: HealthChecker | None = None,
        service_restarter: ServiceRestarter | None = None,
        release_preparer: ReleasePreparer | None = None,
        infra_applier: InfraApplier | None = None,
        health_timeout_sec: float = 90.0,
        health_poll_sec: float = 2.0,
        keep_releases: int = 3,
        require_cdp_healthy: bool = True,
    ) -> None:
        self.install_root = install_root
        self.releases_dir = install_root / "releases"
        self.current_link = install_root / "current"
        self.state_dir = resolve_state_dir(state_dir)
        self.blocklist_path = self.state_dir / "blocklist.json"
        self.state_path = self.state_dir / "updater_state.json"

        cfg = ConfigStore(self.state_dir).load()
        self.auto_upgrade_chromium = cfg.updater.auto_upgrade_chromium
        self.release_client = release_client or GitHubReleaseClient(cfg.updater.github_repo)
        self.health_checker = health_checker or _default_http_health_checker
        self.service_restarter = service_restarter or _default_systemd_restarter
        self.release_preparer = release_preparer or _default_release_preparer
        self.infra_applier = infra_applier or _default_infra_applier
        self.health_timeout_sec = health_timeout_sec
        self.health_poll_sec = health_poll_sec
        self.keep_releases = max(2, keep_releases)
        self.require_cdp_healthy = require_cdp_healthy

    def current_version(self) -> str | None:
        if not self.current_link.exists():
            return None
        version_file = self.current_link / "VERSION"
        if version_file.is_file():
            return version_file.read_text(encoding="utf-8").strip()
        try:
            return self.current_link.resolve().name
        except OSError:
            return None

    def load_blocklist(self) -> set[str]:
        if not self.blocklist_path.is_file():
            return set()
        try:
            data = json.loads(self.blocklist_path.read_text(encoding="utf-8"))
            return {str(v) for v in data.get("blocked_versions", [])}
        except (OSError, json.JSONDecodeError, AttributeError):
            return set()

    def add_to_blocklist(self, version: str, reason: str) -> None:
        existing = self.load_blocklist()
        existing.add(version)
        atomic_write_json(
            self.blocklist_path,
            {
                "blocked_versions": sorted(existing),
                "last_blocked": {"version": version, "reason": reason, "at": int(time.time())},
            },
        )

    def _record_state(self, outcome: UpdateOutcome) -> None:
        payload = {
            **asdict(outcome),
            "last_checked": int(time.time()),
            "current_version": self.current_version(),
        }
        atomic_write_json(self.state_path, payload)

    async def check_and_apply(self) -> UpdateOutcome:
        # Clear any manual UI update trigger file
        (self.state_dir / "update_request.json").unlink(missing_ok=True)

        current_ver = self.current_version()
        previous_target = self.current_link.resolve() if self.current_link.exists() else None

        # 1. Strictly refuse to update if a call is active, dialing, or ringing
        health = await self.health_checker()
        if health is not None and (
            health.get("busy_for_update") or health.get("call_state", "idle") != "idle"
        ):
            outcome = UpdateOutcome(
                status="deferred_busy",
                from_version=current_ver,
                to_version=None,
                message=f"Update deferred because phone is busy ({health.get('call_state')}).",
            )
            self._record_state(outcome)
            return outcome

        # 2. Check latest GitHub release
        try:
            release = await self.release_client.fetch_latest_release()
        except Exception as exc:
            outcome = UpdateOutcome(
                status="failed",
                from_version=current_ver,
                to_version=None,
                message=f"Failed to check latest release: {exc}",
            )
            self._record_state(outcome)
            return outcome

        if release is None or (current_ver and not is_newer_version(release.version, current_ver)):
            infra_note = ""
            if previous_target is not None and self.auto_upgrade_chromium:
                infra_res = await self.infra_applier(previous_target, True)
                if infra_res.message:
                    infra_note = f" {infra_res.message}"
            outcome = UpdateOutcome(
                status="up_to_date",
                from_version=current_ver,
                to_version=release.version if release else current_ver,
                message=f"Already running latest version ({current_ver}).{infra_note}",
            )
            self._record_state(outcome)
            return outcome

        # 3. Skip blocklisted versions
        if release.version in self.load_blocklist():
            outcome = UpdateOutcome(
                status="skipped_blocklisted",
                from_version=current_ver,
                to_version=release.version,
                message=f"Skipping blocklisted release v{release.version}.",
            )
            self._record_state(outcome)
            return outcome

        # 4. Download tarball + SHA256SUMS and verify checksum
        with tempfile.TemporaryDirectory(prefix="wp-update-") as tmp_dir_str:
            tmp_dir = Path(tmp_dir_str)
            tarball_path = tmp_dir / release.tarball_name
            try:
                sums_text = await self.release_client.fetch_text(release.checksums_url)
                sums = parse_sha256sums(sums_text)
                expected_hash = sums.get(release.tarball_name)
                if not expected_hash:
                    raise ValueError(f"SHA256SUMS missing entry for {release.tarball_name}")

                await self.release_client.download_file(release.tarball_url, tarball_path)
                if not verify_sha256(tarball_path, expected_hash):
                    raise ValueError(f"SHA-256 verification failed for {release.tarball_name}")

                # 5. Extract to immutable release dir
                target_dir = self.releases_dir / release.version
                if target_dir.exists():
                    shutil.rmtree(target_dir)
                safe_extract_tarball(tarball_path, target_dir)

                # Flatten single top-level directory if tarball wrapped files in one folder
                children = list(target_dir.iterdir())
                if (
                    len(children) == 1
                    and children[0].is_dir()
                    and (children[0] / "VERSION").is_file()
                ):
                    nested = children[0]
                    for item in list(nested.iterdir()):
                        shutil.move(str(item), str(target_dir / item.name))
                    nested.rmdir()

                prepared = await self.release_preparer(target_dir)
                if not prepared:
                    raise RuntimeError("Release preparation (venv/native build) failed")
            except Exception as exc:
                outcome = UpdateOutcome(
                    status="failed",
                    from_version=current_ver,
                    to_version=release.version,
                    message=f"Download/prepare failed before switch: {exc}",
                )
                self._record_state(outcome)
                return outcome

        # 6. Re-verify call-idle gate immediately before atomic swap!
        health_pre_swap = await self.health_checker()
        if health_pre_swap is not None and (
            health_pre_swap.get("busy_for_update")
            or health_pre_swap.get("call_state", "idle") != "idle"
        ):
            outcome = UpdateOutcome(
                status="deferred_busy",
                from_version=current_ver,
                to_version=release.version,
                message="Call started during download; deferring swap until idle.",
            )
            self._record_state(outcome)
            return outcome

        # 7. Apply release infra.json (Chromium / apt packages), then atomic symlink swap + restart
        target_dir = self.releases_dir / release.version
        infra_res = await self.infra_applier(target_dir, self.auto_upgrade_chromium)
        if not infra_res.ok:
            outcome = UpdateOutcome(
                status="failed",
                from_version=current_ver,
                to_version=release.version,
                message=f"Infrastructure update failed before switch: {infra_res.message}",
            )
            self._record_state(outcome)
            return outcome

        atomic_symlink_swap(self.current_link, target_dir)
        restarted = await self.service_restarter()
        healthy = restarted and await self._wait_for_healthy(release.version)

        if healthy:
            self._prune_old_releases(keep_dir=target_dir)
            outcome = UpdateOutcome(
                status="updated",
                from_version=current_ver,
                to_version=release.version,
                message=f"Updated cleanly from v{current_ver} to v{release.version}.",
            )
            self._record_state(outcome)
            return outcome

        # 8. Automatic rollback + blocklisting!
        reason = f"Post-restart health check failed for v{release.version}"
        logger.error("%s — initiating automatic rollback!", reason)
        self.add_to_blocklist(release.version, reason)

        if previous_target is not None and previous_target.exists():
            atomic_symlink_swap(self.current_link, previous_target)
            await self.service_restarter()

        outcome = UpdateOutcome(
            status="rolled_back",
            from_version=current_ver,
            to_version=release.version,
            message=(
                f"v{release.version} failed health checks; "
                f"rolled back to v{current_ver} and blocklisted."
            ),
        )
        self._record_state(outcome)
        return outcome

    async def _wait_for_healthy(self, expected_version: str) -> bool:
        deadline = time.monotonic() + self.health_timeout_sec
        while time.monotonic() < deadline:
            health = await self.health_checker()
            if health is not None and health.get("ok") is True:
                version_ok = str(health.get("version", "")) == expected_version
                cdp_ok = (not self.require_cdp_healthy) or bool(health.get("cdp_connected"))
                if version_ok and cdp_ok:
                    return True
            await asyncio.sleep(self.health_poll_sec)
        return False

    def _prune_old_releases(self, *, keep_dir: Path) -> None:
        if not self.releases_dir.is_dir():
            return
        candidates = sorted(
            [p for p in self.releases_dir.iterdir() if p.is_dir()],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        kept = 0
        for rel_dir in candidates:
            if rel_dir.resolve() == keep_dir.resolve():
                kept += 1
                continue
            if kept < self.keep_releases:
                kept += 1
                continue
            shutil.rmtree(rel_dir, ignore_errors=True)


async def _default_http_health_checker() -> dict[str, Any] | None:
    def _fetch() -> dict[str, Any] | None:
        try:
            with urllib.request.urlopen("http://127.0.0.1/api/health", timeout=3) as resp:
                if resp.status != 200:
                    return None
                data: dict[str, Any] = json.loads(resp.read().decode("utf-8"))
                return data
        except Exception:
            return None

    return await asyncio.to_thread(_fetch)


async def _default_systemd_restarter() -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl",
        "restart",
        "whatsapp-phone.service",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        logger.error("systemctl restart failed: %s", err.decode("utf-8", errors="ignore"))
        return False
    return True


async def _default_infra_applier(release_dir: Path, allow_apt: bool) -> InfraApplyResult:
    return await apply_infra_manifest(release_dir, allow_apt_upgrades=allow_apt)


def _pip_env(cache_dir: Path | None = None) -> dict[str, str]:
    """Build environment for pip with a persistent wheel/HTTP cache."""
    env = {**os.environ, "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    target = cache_dir or Path(os.environ.get("PIP_CACHE_DIR", str(DEFAULT_PIP_CACHE_DIR)))
    with contextlib.suppress(OSError):
        # Non-root or read-only /var/cache: fall back to pip's default user cache
        target.mkdir(parents=True, exist_ok=True)
        env["PIP_CACHE_DIR"] = str(target)
    return env


def _pip_needs_upgrade(venv_python: Path, min_major: int = 22) -> bool:
    """Return True if pip in `venv_python` is missing or older than `min_major`."""
    try:
        out = subprocess.check_output(
            [str(venv_python), "-c", "import pip; print(pip.__version__)"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        major = int(out.split(".", 1)[0])
        return major < min_major
    except Exception:
        return True


async def _default_release_preparer(release_dir: Path) -> bool:
    """Create isolated venv inside immutable release dir and build wp-rtp-bridge if needed."""
    venv_dir = release_dir / ".venv"
    python_bin = shutil.which("python3") or "/usr/bin/python3"

    def _prepare() -> bool:
        if not (venv_dir / "bin" / "python").is_file():
            subprocess.run([python_bin, "-m", "venv", str(venv_dir)], check=True)
        venv_python = venv_dir / "bin" / "python"
        pip = str(venv_dir / "bin" / "pip")
        env = _pip_env()
        if _pip_needs_upgrade(venv_python):
            subprocess.run([pip, "install", "--upgrade", "pip"], env=env, check=True)
        subprocess.run([pip, "install", str(release_dir)], env=env, check=True)
        rtp_dir = release_dir / "native" / "rtp_bridge"
        rtp_bin = rtp_dir / "wp-rtp-bridge"
        if rtp_dir.is_dir() and not rtp_bin.is_file():
            subprocess.run(["make", "-C", str(rtp_dir)], check=True)
        return True

    try:
        return await asyncio.to_thread(_prepare)
    except Exception:
        logger.exception("Failed preparing release at %s", release_dir)
        return False


def main() -> None:
    parser = argparse.ArgumentParser(description="whatsapp-phone atomic auto-updater")
    parser.add_argument("--install-root", type=Path, default=DEFAULT_INSTALL_ROOT)
    parser.add_argument("--state-dir", type=Path, default=None)
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    updater = AtomicUpdater(install_root=args.install_root, state_dir=args.state_dir)
    outcome = asyncio.run(updater.check_and_apply())
    logger.info("Updater finished: %s (%s)", outcome.status, outcome.message)


if __name__ == "__main__":
    main()
