"""Atomic release updater with call-idle gating, SHA-256 verification, and auto-rollback."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import inspect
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

from whatsapp_phone.config import (
    DEFAULT_GITHUB_REPO,
    ConfigStore,
    atomic_write_json,
    resolve_state_dir,
)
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
MAINTENANCE_LEASE_TTL_SEC = 600.0

HealthChecker = Callable[[], Awaitable[dict[str, Any] | None]]
ServiceRestarter = Callable[[], Awaitable[bool]]
ReleasePreparer = Callable[[Path], Awaitable[bool]]
InfraApplier = Callable[[Path, bool], Awaitable[InfraApplyResult]]
ServiceStateChecker = Callable[[], Awaitable[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class UpdateOutcome:
    # status: up_to_date | disabled | deferred_busy | deferred_unhealthy |
    #         skipped_blocklisted | updated | rolled_back | failed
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
    supports_filter = "filter" in inspect.signature(tarfile.TarFile.extractall).parameters
    with tarfile.open(tarball_path, "r:gz") as tf:
        for member in tf.getmembers():
            member_path = (dest_dir / member.name).resolve()
            if not member_path.is_relative_to(resolved_dest):
                raise ValueError(f"Unsafe path in release tarball: {member.name!r}")
        if supports_filter:
            tf.extractall(path=dest_dir, filter="data")
        else:
            tf.extractall(path=dest_dir)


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
        service_state_checker: ServiceStateChecker | None = None,
        health_timeout_sec: float | None = None,
        health_poll_sec: float = 2.0,
        keep_releases: int | None = None,
        require_cdp_healthy: bool = True,
        force: bool = False,
    ) -> None:
        self.install_root = install_root
        self.releases_dir = install_root / "releases"
        self.current_link = install_root / "current"
        self.state_dir = resolve_state_dir(state_dir)
        self.blocklist_path = self.state_dir / "blocklist.json"
        self.state_path = self.state_dir / "updater_state.json"
        self.lease_path = self.state_dir / "maintenance_lease.json"

        cfg = ConfigStore(self.state_dir).load()
        self.auto_update_enabled = cfg.updater.auto_update_enabled
        self.auto_upgrade_chromium = cfg.updater.auto_upgrade_chromium
        self.force = force
        # Always pin GitHub repo to DEFAULT_GITHUB_REPO unless explicitly passed a custom client
        self.release_client = release_client or GitHubReleaseClient(DEFAULT_GITHUB_REPO)
        self.health_checker = health_checker or _default_http_health_checker
        self.service_restarter = service_restarter or _default_systemd_restarter
        self.release_preparer = release_preparer or _default_release_preparer
        self.infra_applier = infra_applier or _default_infra_applier
        self.service_state_checker = service_state_checker or _default_service_state_checker
        self.health_timeout_sec = (
            float(cfg.updater.health_check_timeout_sec)
            if health_timeout_sec is None
            else health_timeout_sec
        )
        self.health_poll_sec = health_poll_sec
        self.keep_releases = max(
            2, cfg.updater.keep_releases if keep_releases is None else keep_releases
        )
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
            mode=0o644,
        )

    def _record_state(self, outcome: UpdateOutcome) -> None:
        payload = {
            **asdict(outcome),
            "last_checked": int(time.time()),
            "current_version": self.current_version(),
        }
        atomic_write_json(self.state_path, payload, mode=0o644)

    def _acquire_maintenance_lease(self, target_version: str) -> None:
        now = int(time.time())
        atomic_write_json(
            self.lease_path,
            {
                "target_version": target_version,
                "acquired_at": now,
                "expires_at": now + int(MAINTENANCE_LEASE_TTL_SEC),
                "pid": os.getpid(),
            },
            mode=0o644,
        )

    def _release_maintenance_lease(self) -> None:
        with contextlib.suppress(OSError):
            self.lease_path.unlink(missing_ok=True)

    async def _check_call_idle_gate(
        self,
    ) -> tuple[bool, str, str, dict[str, Any] | None]:
        """Return (can_proceed, defer_status, reason, health_payload).

        Never interrupts an active call, and when `/api/health` is unreachable,
        only permits a recovery update if systemd confirms the daemon is failed,
        inactive, or crash-looping AND no `wp-rtp-bridge` call process is running.
        """
        health = await self.health_checker()
        if health is not None:
            call_state = str(health.get("call_state", "unknown"))
            if health.get("busy_for_update") or call_state != "idle":
                return (
                    False,
                    "deferred_busy",
                    f"Update deferred because phone is busy ({call_state}).",
                    health,
                )
            return True, "", "", health

        svc = await self.service_state_checker()
        if svc.get("rtp_bridge_running"):
            return (
                False,
                "deferred_busy",
                "Health endpoint unreachable while wp-rtp-bridge is active; deferring update.",
                None,
            )
        active_state = str(svc.get("active_state", "unknown"))
        sub_state = str(svc.get("sub_state", ""))
        n_restarts = int(svc.get("n_restarts", 0))
        if active_state in {"failed", "inactive"} or (
            sub_state == "auto-restart" and n_restarts >= 5
        ):
            logger.warning(
                "Health unreachable with daemon state=%s/%s (restarts=%d); "
                "permitting recovery update",
                active_state,
                sub_state,
                n_restarts,
            )
            return True, "", "", None

        return (
            False,
            "deferred_unhealthy",
            f"Health endpoint unreachable while service state is {active_state}; deferring update.",
            None,
        )

    async def check_and_apply(self) -> UpdateOutcome:
        # Detect and clear any manual UI update trigger file
        trigger_path = self.state_dir / "update_request.json"
        manual_trigger = trigger_path.is_file()
        trigger_path.unlink(missing_ok=True)

        current_ver = self.current_version()
        previous_target = self.current_link.resolve() if self.current_link.exists() else None

        # Honor auto_update_enabled config for scheduled runs (manual/forced runs still proceed)
        if not self.auto_update_enabled and not manual_trigger and not self.force:
            outcome = UpdateOutcome(
                status="disabled",
                from_version=current_ver,
                to_version=None,
                message="Automatic updates are disabled in settings.",
            )
            self._record_state(outcome)
            return outcome

        # 1. Strictly refuse to update if a call is active, dialing, ringing, or daemon is busy
        can_proceed, defer_status, defer_msg, pre_health = await self._check_call_idle_gate()
        if not can_proceed:
            outcome = UpdateOutcome(
                status=defer_status,
                from_version=current_ver,
                to_version=None,
                message=defer_msg,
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
                # Re-verify call-idle immediately before running apt/browser upgrades
                ok_idle, d_status, d_msg, _ = await self._check_call_idle_gate()
                if not ok_idle:
                    outcome = UpdateOutcome(
                        status=d_status,
                        from_version=current_ver,
                        to_version=current_ver,
                        message=d_msg,
                    )
                    self._record_state(outcome)
                    return outcome
                self._acquire_maintenance_lease(current_ver or "infra")
                try:
                    infra_res = await self.infra_applier(previous_target, True)
                finally:
                    self._release_maintenance_lease()
                if not infra_res.ok:
                    outcome = UpdateOutcome(
                        status="failed",
                        from_version=current_ver,
                        to_version=current_ver,
                        message=f"Infrastructure check failed: {infra_res.message}",
                    )
                    self._record_state(outcome)
                    return outcome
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
        ok_pre, pre_status, pre_msg, health_pre_swap = await self._check_call_idle_gate()
        if not ok_pre:
            outcome = UpdateOutcome(
                status=pre_status,
                from_version=current_ver,
                to_version=release.version,
                message=pre_msg or "Call started during download; deferring swap until idle.",
            )
            self._record_state(outcome)
            return outcome

        prev_instance_id = (
            str(health_pre_swap.get("instance_id", ""))
            if health_pre_swap and health_pre_swap.get("instance_id")
            else (
                str(pre_health.get("instance_id", ""))
                if pre_health and pre_health.get("instance_id")
                else None
            )
        )

        # 7. Acquire TTL-bounded maintenance lease, apply configs/infra, swap symlink & restart
        target_dir = self.releases_dir / release.version
        self._acquire_maintenance_lease(release.version)
        try:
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
            healthy = restarted and await self._wait_for_healthy(
                release.version,
                previous_instance_id=prev_instance_id,
            )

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
                if current_ver:
                    rb_ok = await self._wait_for_healthy(current_ver)
                    if not rb_ok:
                        logger.error("Rollback to v%s did not pass health check!", current_ver)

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
        finally:
            self._release_maintenance_lease()

    async def _wait_for_healthy(
        self,
        expected_version: str,
        *,
        previous_instance_id: str | None = None,
    ) -> bool:
        deadline = time.monotonic() + self.health_timeout_sec
        while time.monotonic() < deadline:
            health = await self.health_checker()
            if health is not None and health.get("ok") is True:
                version_ok = str(health.get("version", "")) == expected_version
                cdp_ok = (not self.require_cdp_healthy) or bool(health.get("cdp_connected"))
                cur_instance = health.get("instance_id")
                instance_ok = (
                    previous_instance_id is None
                    or not cur_instance
                    or str(cur_instance) != previous_instance_id
                )
                if version_ok and cdp_ok and instance_ok:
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


async def _default_service_state_checker() -> dict[str, Any]:
    """Inspect systemd unit state and wp-rtp-bridge activity when /api/health is unreachable."""
    result: dict[str, Any] = {
        "active_state": "unknown",
        "sub_state": "",
        "n_restarts": 0,
        "rtp_bridge_running": False,
    }
    if shutil.which("pgrep"):
        proc = await asyncio.create_subprocess_exec(
            "pgrep",
            "-x",
            "wp-rtp-bridge",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await proc.wait()
        result["rtp_bridge_running"] = proc.returncode == 0

    if shutil.which("systemctl"):
        proc = await asyncio.create_subprocess_exec(
            "systemctl",
            "show",
            "-p",
            "ActiveState",
            "-p",
            "SubState",
            "-p",
            "NRestarts",
            "whatsapp-phone.service",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        if proc.returncode == 0:
            for line in out.decode("utf-8", errors="ignore").splitlines():
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k == "ActiveState":
                    result["active_state"] = v.strip()
                elif k == "SubState":
                    result["sub_state"] = v.strip()
                elif k == "NRestarts" and v.strip().isdigit():
                    result["n_restarts"] = int(v.strip())
    return result


async def _default_systemd_restarter() -> bool:
    proc = await asyncio.create_subprocess_exec(
        "systemctl",
        "restart",
        "whatsapp-phone-wifi-watchdog.service",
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
        if rtp_dir.is_dir():
            needs_build = not rtp_bin.is_file()
            if not needs_build:
                # Smoke-test any prebuilt binary on this Pi (catches glibc/ABI mismatches)
                probe = subprocess.run(
                    [str(rtp_bin), "--self-test"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if probe.returncode != 0:
                    logger.warning(
                        "Prebuilt wp-rtp-bridge failed --self-test (rc=%d); rebuilding locally",
                        probe.returncode,
                    )
                    rtp_bin.unlink(missing_ok=True)
                    needs_build = True
            if needs_build:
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
    parser.add_argument(
        "--force", action="store_true", help="Run even if auto_update_enabled=false"
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    updater = AtomicUpdater(
        install_root=args.install_root,
        state_dir=args.state_dir,
        force=args.force,
    )
    outcome = asyncio.run(updater.check_and_apply())
    logger.info("Updater finished: %s (%s)", outcome.status, outcome.message)


if __name__ == "__main__":
    main()
