"""Schema-validated loader and hot-override manager for WhatsApp Web DOM selectors."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from whatsapp_phone.config import atomic_write_json
from whatsapp_phone.paths import resolve_release_root

OVERRIDE_FILENAME = "selectors_override.json"


@dataclass(frozen=True, slots=True)
class SelectorBundle:
    schema_version: int
    updated_at: str
    urls: dict[str, str]
    app_state: dict[str, tuple[str, ...]]
    linking_phone_number: dict[str, tuple[str, ...]]
    chat_and_dial: dict[str, tuple[str, ...]]
    call_controls: dict[str, tuple[str, ...]]
    source: str = "bundled"  # "bundled" | "override"

    def send_url(self, e164_phone: str) -> str:
        digits = "".join(ch for ch in e164_phone if ch.isdigit())
        template = self.urls.get("send_phone", "https://web.whatsapp.com/send?phone={phone_digits}")
        return template.format(phone_digits=digits)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "updated_at": self.updated_at,
            "urls": dict(self.urls),
            "app_state": {k: list(v) for k, v in self.app_state.items()},
            "linking_phone_number": {k: list(v) for k, v in self.linking_phone_number.items()},
            "chat_and_dial": {k: list(v) for k, v in self.chat_and_dial.items()},
            "call_controls": {k: list(v) for k, v in self.call_controls.items()},
        }


def default_selectors_path() -> Path:
    return resolve_release_root(__file__) / "selectors.json"


def parse_selectors_dict(raw: dict[str, Any], *, source: str = "bundled") -> SelectorBundle:
    schema_version = int(raw.get("schema_version", 0))
    if schema_version < 1:
        raise ValueError(f"Unsupported selectors.json schema_version: {schema_version}")

    def _group(name: str) -> dict[str, tuple[str, ...]]:
        section = raw.get(name)
        if not isinstance(section, dict):
            raise ValueError(f"selectors.json missing required section '{name}'")
        parsed: dict[str, tuple[str, ...]] = {}
        for key, value in section.items():
            if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
                raise ValueError(
                    f"selectors.json '{name}.{key}' must be a list of selector strings"
                )
            parsed[key] = tuple(value)
        return parsed

    urls_raw = raw.get("urls")
    if not isinstance(urls_raw, dict):
        raise ValueError("selectors.json missing required section 'urls'")
    urls = {str(k): str(v) for k, v in urls_raw.items()}

    return SelectorBundle(
        schema_version=schema_version,
        updated_at=str(raw.get("updated_at", "")),
        urls=urls,
        app_state=_group("app_state"),
        linking_phone_number=_group("linking_phone_number"),
        chat_and_dial=_group("chat_and_dial"),
        call_controls=_group("call_controls"),
        source=source,
    )


def load_selectors(
    path: Path | str | None = None,
    *,
    state_dir: Path | str | None = None,
) -> SelectorBundle:
    """Load selectors, preferring `<state_dir>/selectors_override.json` unless bundled is newer."""
    target = Path(path) if path is not None else default_selectors_path()
    bundled_raw: dict[str, Any] = json.loads(target.read_text(encoding="utf-8"))
    bundled = parse_selectors_dict(bundled_raw, source="bundled")

    if state_dir is not None:
        override_path = Path(state_dir) / OVERRIDE_FILENAME
        if override_path.is_file():
            try:
                raw_override: dict[str, Any] = json.loads(override_path.read_text(encoding="utf-8"))
                base_at = str(raw_override.get("base_bundled_updated_at", ""))
                # If a newer official release updated selectors.json after this local hot-patch,
                # prefer the newer bundled selectors so stale overrides never shadow official fixes.
                if base_at and bundled.updated_at and bundled.updated_at > base_at:
                    return bundled
                return parse_selectors_dict(raw_override, source="override")
            except (OSError, json.JSONDecodeError, ValueError):
                # Never break calling due to a corrupted override; fall back to bundled
                pass

    return bundled


def save_selectors_override(state_dir: Path | str, raw: dict[str, Any]) -> SelectorBundle:
    """Validate and atomically save `<state_dir>/selectors_override.json`."""
    bundle = parse_selectors_dict(raw, source="override")
    override_path = Path(state_dir) / OVERRIDE_FILENAME
    payload = bundle.to_dict()
    try:
        bundled = load_selectors()
        if bundled.updated_at:
            payload["base_bundled_updated_at"] = bundled.updated_at
    except Exception:
        pass
    atomic_write_json(override_path, payload, mode=0o644)
    return bundle


def clear_selectors_override(state_dir: Path | str) -> SelectorBundle:
    """Remove any local override and return the bundled selectors."""
    override_path = Path(state_dir) / OVERRIDE_FILENAME
    override_path.unlink(missing_ok=True)
    return load_selectors()
