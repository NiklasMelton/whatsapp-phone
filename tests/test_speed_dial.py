"""Tests for Irish (+353) phone normalization, speed dial store, and service codes."""

from __future__ import annotations

from pathlib import Path

import pytest

from whatsapp_phone.speed_dial import (
    DialKind,
    SpeedDialStore,
    normalize_phone_number,
    resolve_dial_input,
)


@pytest.mark.parametrize(
    ("raw", "default_cc", "expected"),
    [
        # Irish mobile & landline formats
        ("087 123 4567", "+353", "+353871234567"),
        ("0871234567#", "+353", "+353871234567"),
        ("01 234 5678", "+353", "+35312345678"),
        ("021-456-7890", "+353", "+353214567890"),
        ("+353 87 123 4567", "+353", "+353871234567"),
        ("353871234567", "+353", "+353871234567"),
        # European 00 international prefix -> +
        ("0044 7911 123456", "+353", "+447911123456"),
        ("001 555 123 4567", "+353", "+15551234567"),
        # US default country code
        ("555-123-4567", "+1", "+15551234567"),
        ("011353871234567", "+1", "+353871234567"),
        # Invalid inputs
        ("", "+353", None),
        ("123", "+353", None),
        ("*99#", "+353", None),
        ("00000000000000000", "+353", None),
    ],
)
def test_normalize_phone_number(raw: str, default_cc: str, expected: str | None) -> None:
    assert normalize_phone_number(raw, default_country_code=default_cc) == expected


def test_speed_dial_crud_and_resolution(tmp_path: Path) -> None:
    store = SpeedDialStore(tmp_path)
    entry = store.upsert("1", "Niklas", "087 555 1234", default_country_code="+353")
    assert entry.phone == "+353875551234"

    store.upsert("2", "Mary", "0044 7911 123456", default_country_code="+353")
    assert [e.key for e in store.list_entries()] == ["1", "2"]

    # Dial by key (with and without trailing # or ;)
    r1 = resolve_dial_input("1", store, default_country_code="+353")
    assert r1.kind == DialKind.SPEED_DIAL
    assert r1.e164 == "+353875551234"
    assert r1.display_name == "Niklas"
    assert r1.phone_digits == "353875551234"

    r1_hash = resolve_dial_input("1#;", store, default_country_code="+353")
    assert r1_hash.kind == DialKind.SPEED_DIAL
    assert r1_hash.e164 == "+353875551234"

    # Dial full number directly -> enriches display_name from speed dial reverse lookup
    r_full = resolve_dial_input("0875551234", store, default_country_code="+353")
    assert r_full.kind == DialKind.PHONE
    assert r_full.e164 == "+353875551234"
    assert r_full.display_name == "Niklas"

    assert store.delete("1") is True
    assert store.delete("1") is False
    assert [e.key for e in store.list_entries()] == ["2"]


def test_service_codes_take_precedence(tmp_path: Path) -> None:
    store = SpeedDialStore(tmp_path)
    assert resolve_dial_input("*0#", store).kind == DialKind.SERVICE_STATUS
    assert resolve_dial_input("*0", store).kind == DialKind.SERVICE_STATUS
    assert resolve_dial_input("**999#", store).kind == DialKind.SERVICE_WIFI_SETUP
    assert resolve_dial_input("**999", store).kind == DialKind.SERVICE_WIFI_SETUP
    assert resolve_dial_input("9", store).kind == DialKind.INVALID
