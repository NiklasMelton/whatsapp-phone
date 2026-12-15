"""GitHub Releases API client, semver comparison, and SHA-256 verification."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class ReleaseInfo:
    version: str
    tag_name: str
    tarball_name: str
    tarball_url: str
    checksums_url: str
    body: str = ""


class ReleaseClient(Protocol):
    async def fetch_latest_release(self) -> ReleaseInfo | None:
        ...

    async def download_file(self, url: str, dest: Path) -> Path:
        ...

    async def fetch_text(self, url: str) -> str:
        ...


def parse_semver(version: str) -> tuple[int, int, int]:
    cleaned = version.strip().lstrip("vV")
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)", cleaned)
    if not match:
        raise ValueError(f"Invalid semantic version: {version!r}")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(candidate: str, current: str) -> bool:
    return parse_semver(candidate) > parse_semver(current)


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard `sha256sum` output lines (`<64-hex>  <filename>`)."""
    result: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) != 2:
            continue
        digest, fname = parts[0].lower(), parts[1].lstrip("*").strip()
        if re.fullmatch(r"[0-9a-f]{64}", digest):
            result[fname] = digest
    return result


def compute_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def verify_sha256(path: Path, expected_hex: str) -> bool:
    actual = compute_sha256(path)
    return actual == expected_hex.strip().lower()


class GitHubReleaseClient:
    """Minimal stdlib-backed GitHub Releases client (works without extra runtime deps)."""

    def __init__(self, repo: str, *, timeout_sec: float = 30.0) -> None:
        self.repo = repo
        self.timeout_sec = timeout_sec

    async def fetch_latest_release(self) -> ReleaseInfo | None:
        url = f"https://api.github.com/repos/{self.repo}/releases/latest"
        raw = await self.fetch_text(url)
        data: dict[str, Any] = json.loads(raw)
        if data.get("draft") or data.get("prerelease"):
            return None

        tag_name = str(data.get("tag_name", "")).strip()
        version = tag_name.lstrip("vV")
        assets = data.get("assets", [])
        tarball_url = ""
        tarball_name = ""
        checksums_url = ""

        for asset in assets:
            name = str(asset.get("name", ""))
            dl = str(asset.get("browser_download_url", ""))
            if name.endswith(".tar.gz") and "whatsapp-phone" in name:
                tarball_name = name
                tarball_url = dl
            elif name == "SHA256SUMS":
                checksums_url = dl

        if not (version and tarball_url and checksums_url):
            return None

        return ReleaseInfo(
            version=version,
            tag_name=tag_name,
            tarball_name=tarball_name,
            tarball_url=tarball_url,
            checksums_url=checksums_url,
            body=str(data.get("body") or ""),
        )

    async def fetch_text(self, url: str) -> str:
        return await asyncio.to_thread(self._sync_fetch_text, url)

    async def download_file(self, url: str, dest: Path) -> Path:
        return await asyncio.to_thread(self._sync_download_file, url, dest)

    def _sync_fetch_text(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": "whatsapp-phone-updater",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
            raw: bytes = resp.read()
        return raw.decode("utf-8")

    def _sync_download_file(self, url: str, dest: Path) -> Path:
        dest.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "whatsapp-phone-updater"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp, dest.open("wb") as out:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                out.write(chunk)
        return dest
