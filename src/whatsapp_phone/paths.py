"""Release root resolution that works in both editable dev checkouts and installed venvs."""

from __future__ import annotations

import os
from pathlib import Path

DEFAULT_CURRENT_RELEASE = Path("/opt/whatsapp-phone/current")


def resolve_release_root(anchor_file: str | Path | None = None) -> Path:
    """Locate the release directory containing VERSION, selectors.json, assets/, and native/.

    Search order:
      1. WHATSAPP_PHONE_RELEASE_DIR environment variable (set by systemd units)
      2. Walking upward from `anchor_file` (works in git checkouts and pytest)
      3. /opt/whatsapp-phone/current (standard Pi install symlink)
      4. Current working directory fallback
    """
    env_dir = os.environ.get("WHATSAPP_PHONE_RELEASE_DIR")
    if env_dir:
        candidate = Path(env_dir)
        if candidate.is_dir():
            return candidate

    start = Path(anchor_file).resolve() if anchor_file is not None else Path(__file__).resolve()
    for parent in (start, *start.parents):
        if (parent / "selectors.json").is_file() and (parent / "VERSION").is_file():
            return parent

    if (DEFAULT_CURRENT_RELEASE / "selectors.json").is_file():
        return DEFAULT_CURRENT_RELEASE

    return Path.cwd()
