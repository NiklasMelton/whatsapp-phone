"""Tests for atomic release updater, SHA-256 verification, call-idle gate, and auto-rollback."""

from __future__ import annotations

import asyncio
import io
import tarfile
from pathlib import Path
from typing import Any

import pytest

from whatsapp_phone.updater.atomic_updater import (
    AtomicUpdater,
    _pip_env,
    _pip_needs_upgrade,
    atomic_symlink_swap,
    safe_extract_tarball,
)
from whatsapp_phone.updater.release_client import (
    ReleaseInfo,
    compute_sha256,
    is_newer_version,
)


def _build_release_tarball(dest_dir: Path, version: str) -> tuple[Path, str]:
    """Create a realistic versioned release tarball and return (path, sha256)."""
    tar_path = dest_dir / f"whatsapp-phone-{version}.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        v_bytes = f"{version}\n".encode()
        info = tarfile.TarInfo(name=f"whatsapp-phone-{version}/VERSION")
        info.size = len(v_bytes)
        tf.addfile(info, io.BytesIO(v_bytes))
    return tar_path, compute_sha256(tar_path)


class _FakeReleaseClient:
    def __init__(
        self, release: ReleaseInfo | None, tarball_path: Path, checksums_text: str
    ) -> None:
        self.release = release
        self.tarball_path = tarball_path
        self.checksums_text = checksums_text

    async def fetch_latest_release(self) -> ReleaseInfo | None:
        return self.release

    async def fetch_text(self, _url: str) -> str:
        return self.checksums_text

    async def download_file(self, _url: str, dest: Path) -> Path:
        dest.write_bytes(self.tarball_path.read_bytes())
        return dest


def _seed_initial_install(install_root: Path, version: str = "0.1.0") -> Path:
    rel = install_root / "releases" / version
    rel.mkdir(parents=True)
    (rel / "VERSION").write_text(f"{version}\n", encoding="utf-8")
    atomic_symlink_swap(install_root / "current", rel)
    return rel


def test_semver_comparison() -> None:
    assert is_newer_version("0.2.0", "0.1.0") is True
    assert is_newer_version("v1.0.0", "0.9.9") is True
    assert is_newer_version("0.1.0", "0.1.0") is False
    assert is_newer_version("0.0.9", "0.1.0") is False


def test_updater_defers_when_call_is_active(tmp_path: Path) -> None:
    async def _run() -> None:
        install_root = tmp_path / "opt"
        state_dir = tmp_path / "state"
        _seed_initial_install(install_root, "0.1.0")
        tar_path, sha = _build_release_tarball(tmp_path, "0.2.0")
        rel = ReleaseInfo(
            version="0.2.0",
            tag_name="v0.2.0",
            tarball_name=tar_path.name,
            tarball_url="https://example/tar",
            checksums_url="https://example/sums",
        )
        client = _FakeReleaseClient(rel, tar_path, f"{sha}  {tar_path.name}\n")

        async def _busy_health() -> dict[str, Any]:
            return {
                "ok": True,
                "version": "0.1.0",
                "call_state": "in_call",
                "busy_for_update": True,
            }

        async def _noop_restart() -> bool:
            return True

        async def _noop_prepare(_p: Path) -> bool:
            return True

        updater = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=client,
            health_checker=_busy_health,
            service_restarter=_noop_restart,
            release_preparer=_noop_prepare,
        )
        outcome = await updater.check_and_apply()
        assert outcome.status == "deferred_busy"
        assert updater.current_version() == "0.1.0"

    asyncio.run(_run())


def test_updater_rejects_bad_sha256_before_switch(tmp_path: Path) -> None:
    async def _run() -> None:
        install_root = tmp_path / "opt"
        state_dir = tmp_path / "state"
        _seed_initial_install(install_root, "0.1.0")
        tar_path, _sha = _build_release_tarball(tmp_path, "0.2.0")
        rel = ReleaseInfo(
            version="0.2.0",
            tag_name="v0.2.0",
            tarball_name=tar_path.name,
            tarball_url="https://example/tar",
            checksums_url="https://example/sums",
        )
        bad_sha = "0" * 64
        client = _FakeReleaseClient(rel, tar_path, f"{bad_sha}  {tar_path.name}\n")

        async def _idle_health() -> dict[str, Any]:
            return {
                "ok": True,
                "version": "0.1.0",
                "call_state": "idle",
                "busy_for_update": False,
                "cdp_connected": True,
            }

        async def _restart() -> bool:
            raise AssertionError("Service must never be restarted on SHA mismatch")

        async def _prepare(_p: Path) -> bool:
            return True

        updater = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=client,
            health_checker=_idle_health,
            service_restarter=_restart,
            release_preparer=_prepare,
        )
        outcome = await updater.check_and_apply()
        assert outcome.status == "failed"
        assert "SHA-256" in outcome.message
        assert updater.current_version() == "0.1.0"

    asyncio.run(_run())


def test_updater_success_and_automatic_rollback_with_blocklist(tmp_path: Path) -> None:
    async def _run() -> None:
        install_root = tmp_path / "opt"
        state_dir = tmp_path / "state"
        _seed_initial_install(install_root, "0.1.0")

        # 1. Healthy update 0.1.0 -> 0.2.0
        tar_020, sha_020 = _build_release_tarball(tmp_path, "0.2.0")
        rel_020 = ReleaseInfo(
            version="0.2.0",
            tag_name="v0.2.0",
            tarball_name=tar_020.name,
            tarball_url="https://example/0.2.0",
            checksums_url="https://example/sums",
        )
        client_020 = _FakeReleaseClient(rel_020, tar_020, f"{sha_020}  {tar_020.name}\n")

        restarts: list[str | None] = []

        async def _health_reads_current() -> dict[str, Any]:
            ver = (install_root / "current" / "VERSION").read_text(encoding="utf-8").strip()
            return {
                "ok": True,
                "version": ver,
                "call_state": "idle",
                "busy_for_update": False,
                "cdp_connected": True,
            }

        async def _restart() -> bool:
            ver = (install_root / "current" / "VERSION").read_text(encoding="utf-8").strip()
            restarts.append(ver)
            return True

        async def _prepare(_p: Path) -> bool:
            return True

        updater = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=client_020,
            health_checker=_health_reads_current,
            service_restarter=_restart,
            release_preparer=_prepare,
            health_timeout_sec=0.2,
            health_poll_sec=0.05,
        )
        out1 = await updater.check_and_apply()
        assert out1.status == "updated"
        assert updater.current_version() == "0.2.0"
        assert restarts == ["0.2.0"]

        # 2. Broken release 0.3.0 fails health check -> rollback to 0.2.0 & blocklist 0.3.0
        tar_030, sha_030 = _build_release_tarball(tmp_path, "0.3.0")
        rel_030 = ReleaseInfo(
            version="0.3.0",
            tag_name="v0.3.0",
            tarball_name=tar_030.name,
            tarball_url="https://example/0.3.0",
            checksums_url="https://example/sums",
        )
        client_030 = _FakeReleaseClient(rel_030, tar_030, f"{sha_030}  {tar_030.name}\n")

        async def _health_broken_030() -> dict[str, Any] | None:
            ver = (install_root / "current" / "VERSION").read_text(encoding="utf-8").strip()
            if ver == "0.3.0":
                return None  # Simulated crash loop on bad release!
            return {
                "ok": True,
                "version": ver,
                "call_state": "idle",
                "busy_for_update": False,
                "cdp_connected": True,
            }

        updater_bad = AtomicUpdater(
            install_root=install_root,
            state_dir=state_dir,
            release_client=client_030,
            health_checker=_health_broken_030,
            service_restarter=_restart,
            release_preparer=_prepare,
            health_timeout_sec=0.15,
            health_poll_sec=0.03,
        )
        out2 = await updater_bad.check_and_apply()
        assert out2.status == "rolled_back"
        assert updater_bad.current_version() == "0.2.0"
        assert "0.3.0" in updater_bad.load_blocklist()
        assert restarts[-2:] == ["0.3.0", "0.2.0"]

        # 3. Subsequent check skips blocklisted 0.3.0 immediately
        out3 = await updater_bad.check_and_apply()
        assert out3.status == "skipped_blocklisted"
        assert updater_bad.current_version() == "0.2.0"

    asyncio.run(_run())


def test_safe_extract_blocks_path_traversal(tmp_path: Path) -> None:
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        data = b"pwned"
        info = tarfile.TarInfo(name="../../escape.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))

    with pytest.raises(ValueError, match="Unsafe path"):
        safe_extract_tarball(evil_tar, tmp_path / "extract")


def test_pip_cache_env_and_version_check(tmp_path: Path) -> None:
    import sys

    cache_dir = tmp_path / "pip-cache"
    env = _pip_env(cache_dir)
    assert cache_dir.is_dir()
    assert env["PIP_CACHE_DIR"] == str(cache_dir)
    assert env["PIP_DISABLE_PIP_VERSION_CHECK"] == "1"

    # Current Python environment's pip should satisfy min_major=1 and fail an absurdly high major
    py_exe = Path(sys.executable)
    assert _pip_needs_upgrade(py_exe, min_major=1) is False
    assert _pip_needs_upgrade(py_exe, min_major=999) is True
