"""Speed dial store, service code routing, and E.164 phone normalization (+353 default)."""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from whatsapp_phone.config import atomic_write_json, resolve_state_dir


class DialKind(StrEnum):
    PHONE = "phone"
    SPEED_DIAL = "speed_dial"
    SERVICE_STATUS = "service_status"  # *0# -> speak device status & IP
    SERVICE_WIFI_SETUP = "service_wifi_setup"  # **999# -> start Wi-Fi setup AP
    EMERGENCY = "emergency"  # 911 / 112 / 999 -> explicit spoken warning
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class SpeedDialEntry:
    key: str
    name: str
    phone: str  # Normalized E.164, e.g. "+353871234567"


@dataclass(frozen=True, slots=True)
class DialResolution:
    kind: DialKind
    raw_input: str
    e164: str | None = None
    display_name: str | None = None
    speed_dial_key: str | None = None
    reason: str | None = None

    @property
    def phone_digits(self) -> str | None:
        """Return E.164 digits without leading '+' for https://web.whatsapp.com/send?phone=..."""
        if not self.e164:
            return None
        return self.e164.lstrip("+")


_SERVICE_CODES: dict[str, DialKind] = {
    "*0#": DialKind.SERVICE_STATUS,
    "*0": DialKind.SERVICE_STATUS,
    "**999#": DialKind.SERVICE_WIFI_SETUP,
    "**999": DialKind.SERVICE_WIFI_SETUP,
}

# Standard emergency numbers reserved across US/UK/EU so they never get shadowed
# by speed dial shortcuts or silently fail with a generic invalid-number prompt.
_EMERGENCY_NUMBERS: frozenset[str] = frozenset({"911", "112", "999"})

_SMART_US_UK_IE_COUNTRY_CODES: frozenset[str] = frozenset({"1", "44", "353"})

# Country codes that drop their national trunk '0' in E.164 (excludes countries like Italy +39
# where landlines legitimately retain a leading '0' after the country code).
_TRUNK_ZERO_COUNTRY_CODES: tuple[str, ...] = (
    "353",
    "44",
    "33",
    "49",
    "31",
    "32",
    "41",
    "43",
    "46",
    "61",
    "64",
    "27",
    "81",
    "82",
)


def _strip_invisible_format_chars(value: str) -> str:
    """Remove invisible Unicode format/bidi characters often pasted from Contacts/WhatsApp."""
    return "".join(ch for ch in value if unicodedata.category(ch) != "Cf")


def _strip_redundant_trunk_zero(candidate: str) -> str:
    """Drop a stray national trunk '0' right after country codes that forbid it."""
    for cc in _TRUNK_ZERO_COUNTRY_CODES:
        if candidate.startswith(f"{cc}0") and len(candidate) >= len(cc) + 8:
            rest = candidate[len(cc) + 1 :]
            if rest and not rest.startswith("0"):
                return cc + rest
    return candidate


def _canonicalize_stored_phone(phone: str) -> str:
    """Repair legacy stored E.164 speed-dial numbers (e.g. stray trunk '0' or bidi marks)."""
    cleaned = _strip_invisible_format_chars(phone).strip()
    if not cleaned:
        return ""
    if cleaned.startswith("+"):
        digits = re.sub(r"\D", "", cleaned)
        if digits:
            repaired = _strip_redundant_trunk_zero(digits)
            if 7 <= len(repaired) <= 15 and not repaired.startswith("0"):
                return f"+{repaired}"
    return cleaned


def normalize_phone_number(
    raw: str,
    default_country_code: str = "+353",
    *,
    smart_us_uk_ie: bool = False,
) -> str | None:
    """Normalize a dialed or entered phone number into strict E.164 (+<7..15 digits>).

    Handles standard national/international conventions cleanly:
      - Leading '+' kept as-is: "+353 87 123 4567" -> "+353871234567"
      - Leading '00' international exit code: "0044 7911 123456" -> "+447911123456"
      - Leading '011' when default country code is +1 (or smart_us_uk_ie is enabled)
      - When ``smart_us_uk_ie=True``, also distinguishes US (+1), UK (+44), and Ireland (+353)
        local & bare-country-code formats without needing '+' or exit codes:
          * Ireland with country code: 10-12 digits starting 353 (or 13d 3530...) -> +353...
          * UK with country code: 11-12 digits starting 44 (or 13d 440...) -> +44...
          * US/CA: 10 digits starting 2-9 (except 353) or 11 digits starting 1[2-9] -> +1...
          * Ireland mobile: 10 digits starting 08[35679] or 9 digits starting 8[35679] -> +353...
          * UK mobile & landline: 11 digits starting 01/02/03/07 (and 10-digit 01) -> +44...
          * Ireland landline: 8-10 digits starting 0 (e.g. 01 9d, 021/071/074/091) -> +353...
      - Otherwise uses ``default_country_code`` for national trunk '0' or bare local numbers.
    """
    cc_digits = "".join(ch for ch in default_country_code if ch.isdigit()) or "353"
    # Only apply US/UK/IE smart local heuristics when the configured country is US, UK, or IE
    # so users in other countries (e.g. +49, +33, +91) never have local numbers hijacked.
    use_smart = smart_us_uk_ie and cc_digits in _SMART_US_UK_IE_COUNTRY_CODES

    cleaned = _strip_invisible_format_chars(raw).strip()
    # Handsets / ATAs may append ';' or '#' as a send terminator
    cleaned = cleaned.rstrip(";#").strip()
    if not cleaned:
        return None

    # Reject non-dialable star/hash codes here (handled separately as service codes)
    if "*" in cleaned or "#" in cleaned:
        return None

    has_plus = cleaned.startswith("+")
    digits = re.sub(r"\D", "", cleaned)
    if not digits:
        return None

    if has_plus:
        candidate = digits
    elif digits.startswith("00") and len(digits) > 4:
        candidate = digits[2:]
    elif (
        use_smart
        and digits.startswith("011")
        and len(digits) == 11
        and digits[3] in "345678"
    ):
        # UK 011x cities (Leeds 0113 .. Reading 0118) are 11 digits
        candidate = "44" + digits[1:]
    elif (cc_digits == "1" or use_smart) and digits.startswith("011") and len(digits) > 6:
        candidate = digits[3:]
    elif use_smart and digits.startswith("353") and (
        10 <= len(digits) <= 12 or (digits.startswith("3530") and len(digits) == 13)
    ):
        # Ireland country code dialed directly without '+'/'00'/'011'
        # (353 is not an assigned NANP area code, so 10-12d and 13d 3530... are unambiguously +353)
        candidate = digits
    elif use_smart and digits.startswith("44") and (
        len(digits) in {11, 12} or (digits.startswith("440") and len(digits) == 13)
    ):
        # UK country code dialed directly without '+'/'00'/'011'
        # (US/CA 44x numbers are 10 digits, so 11-12d and 13d 440... are unambiguously +44)
        candidate = digits
    elif use_smart and len(digits) == 10 and digits[0] in "23456789":
        candidate = "1" + digits
    elif use_smart and len(digits) == 11 and digits[0] == "1" and digits[1] in "23456789":
        candidate = digits
    elif (
        use_smart
        and len(digits) == 10
        and digits.startswith("08")
        and digits[2] in "35679"
    ):
        candidate = "353" + digits[1:]
    elif (
        use_smart
        and len(digits) == 9
        and digits[0] == "8"
        and digits[1] in "35679"
    ):
        # Irish mobile dialed without '353' or leading '0' (e.g. 83 197 7232 -> +353831977232)
        candidate = "353" + digits
    elif use_smart and (
        (len(digits) == 11 and digits[:2] in {"01", "02", "03", "07"})
        or (len(digits) == 10 and digits.startswith("01"))
    ):
        candidate = "44" + digits[1:]
    elif use_smart and digits.startswith("0") and 8 <= len(digits) <= 10:
        candidate = "353" + digits.lstrip("0")
    elif digits.startswith("0") and len(digits) >= 7:
        # Strip national trunk prefix '0' (e.g. Irish 0871234567 -> 353871234567)
        candidate = cc_digits + digits.lstrip("0")
    elif digits.startswith(cc_digits) and len(digits) >= len(cc_digits) + 7:
        # User already entered country code without '+' (e.g. 353871234567)
        candidate = digits
    elif 7 <= len(digits) <= 11:
        candidate = cc_digits + digits
    else:
        return None

    candidate = _strip_redundant_trunk_zero(candidate)

    # ITU-T E.164 allows 7 to 15 digits (no leading zero in country code)
    if not (7 <= len(candidate) <= 15) or candidate.startswith("0"):
        return None

    return f"+{candidate}"


class SpeedDialStore:
    """Manages speed dial entries under <state_dir>/speed_dial.json with atomic writes."""

    def __init__(self, state_dir: Path | str | None = None) -> None:
        self.state_dir = resolve_state_dir(state_dir)
        self.path = self.state_dir / "speed_dial.json"

    def list_entries(self) -> list[SpeedDialEntry]:
        if not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        entries_raw = raw.get("entries", []) if isinstance(raw, dict) else []
        entries: list[SpeedDialEntry] = []
        for item in entries_raw:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key", "")).strip()
            name = str(item.get("name", "")).strip()
            phone = _canonicalize_stored_phone(str(item.get("phone", "")))
            if key and phone:
                entries.append(SpeedDialEntry(key=key, name=name or phone, phone=phone))
        return sorted(entries, key=lambda e: (len(e.key), e.key))

    def save_entries(self, entries: list[SpeedDialEntry]) -> None:
        ordered = sorted(entries, key=lambda e: (len(e.key), e.key))
        payload: dict[str, Any] = {"entries": [asdict(entry) for entry in ordered]}
        atomic_write_json(self.path, payload)

    def upsert(
        self,
        key: str,
        name: str,
        phone: str,
        default_country_code: str = "+353",
        *,
        smart_us_uk_ie: bool = False,
    ) -> SpeedDialEntry:
        clean_key = re.sub(r"\D", "", key.strip())
        if not clean_key or len(clean_key) > 4:
            raise ValueError("Speed dial key must be 1 to 4 digits (e.g. '1' or '12').")
        if clean_key in _EMERGENCY_NUMBERS:
            raise ValueError(
                f"Emergency number '{clean_key}' cannot be assigned as a speed dial shortcut."
            )
        normalized = normalize_phone_number(
            phone,
            default_country_code=default_country_code,
            smart_us_uk_ie=smart_us_uk_ie,
        )
        if not normalized:
            raise ValueError(f"Invalid phone number: {phone!r}")
        clean_name = name.strip() or normalized

        existing = [e for e in self.list_entries() if e.key != clean_key]
        entry = SpeedDialEntry(key=clean_key, name=clean_name, phone=normalized)
        existing.append(entry)
        self.save_entries(existing)
        return entry

    def delete(self, key: str) -> bool:
        clean_key = re.sub(r"\D", "", key.strip())
        entries = self.list_entries()
        remaining = [e for e in entries if e.key != clean_key]
        if len(remaining) == len(entries):
            return False
        self.save_entries(remaining)
        return True

    def lookup_by_key(self, key: str) -> SpeedDialEntry | None:
        clean_key = key.strip().rstrip(";#")
        for entry in self.list_entries():
            if entry.key == clean_key:
                return entry
        return None

    def lookup_name_by_phone(
        self,
        phone: str,
        default_country_code: str = "+353",
        *,
        smart_us_uk_ie: bool = False,
    ) -> str | None:
        normalized = normalize_phone_number(
            phone,
            default_country_code=default_country_code,
            smart_us_uk_ie=smart_us_uk_ie,
        )
        if not normalized:
            return None
        for entry in self.list_entries():
            if entry.phone == normalized:
                return entry.name
        return None


def resolve_dial_input(
    raw_digits: str,
    speed_dial: SpeedDialStore,
    default_country_code: str = "+353",
    *,
    smart_us_uk_ie: bool = False,
) -> DialResolution:
    """Resolve raw digits dialed from the landline handset (via SIP INVITE).

    Priority order:
      1. Special service codes (*0#, **999#)
      2. Exact speed dial key match (with optional trailing '#')
      3. Standard E.164 phone normalization (with optional smart US/UK/IE local detection)
    """
    cleaned = raw_digits.strip().rstrip(";").replace(" ", "")
    if not cleaned:
        return DialResolution(
            kind=DialKind.INVALID,
            raw_input=raw_digits,
            reason="Empty dial string",
        )

    service_kind = _SERVICE_CODES.get(cleaned)
    if service_kind is not None:
        return DialResolution(kind=service_kind, raw_input=raw_digits)

    key_candidate = cleaned.rstrip("#")
    if key_candidate in _EMERGENCY_NUMBERS:
        return DialResolution(
            kind=DialKind.EMERGENCY,
            raw_input=raw_digits,
            reason="Emergency numbers (911, 112, 999) are not supported on WhatsApp Phone.",
        )

    if key_candidate.isdigit():
        entry = speed_dial.lookup_by_key(key_candidate)
        if entry is not None:
            resolved_e164 = (
                entry.phone
                if entry.phone.startswith("+")
                else normalize_phone_number(
                    entry.phone,
                    default_country_code=default_country_code,
                    smart_us_uk_ie=smart_us_uk_ie,
                )
            )
            if resolved_e164:
                return DialResolution(
                    kind=DialKind.SPEED_DIAL,
                    raw_input=raw_digits,
                    e164=resolved_e164,
                    display_name=entry.name,
                    speed_dial_key=entry.key,
                )

    normalized = normalize_phone_number(
        cleaned,
        default_country_code=default_country_code,
        smart_us_uk_ie=smart_us_uk_ie,
    )
    if normalized is None:
        return DialResolution(
            kind=DialKind.INVALID,
            raw_input=raw_digits,
            reason=f"Could not parse '{raw_digits}' as a valid phone number or speed dial key",
        )

    known_name = speed_dial.lookup_name_by_phone(
        normalized,
        default_country_code=default_country_code,
        smart_us_uk_ie=smart_us_uk_ie,
    )
    return DialResolution(
        kind=DialKind.PHONE,
        raw_input=raw_digits,
        e164=normalized,
        display_name=known_name or normalized,
    )
