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


@pytest.mark.parametrize(
    ("raw", "default_cc", "expected"),
    [
        # USA / Canada without country or exit code (works even when default_cc is +353)
        ("816 695 0982", "+353", "+18166950982"),
        ("1 816 695 0982", "+353", "+18166950982"),
        ("8166950982", "+44", "+18166950982"),
        ("352 555 1234", "+1", "+13525551234"),
        ("440 555 1234", "+1", "+14405551234"),
        ("447 555 1234", "+353", "+14475551234"),
        ("832 555 1234", "+1", "+18325551234"),
        # Ireland mobile & landline without country or exit code (even when default_cc is +1)
        ("087 123 4567", "+1", "+353871234567"),
        ("0861234567", "+44", "+353861234567"),
        ("831977232", "+1", "+353831977232"),
        ("87 123 4567", "+1", "+353871234567"),
        ("851234567", "+44", "+353851234567"),
        ("861234567", "+1", "+353861234567"),
        ("891234567", "+1", "+353891234567"),
        ("01 234 5678", "+1", "+35312345678"),
        ("021 412 3456", "+1", "+353214123456"),
        ("074 912 3456", "+1", "+353749123456"),
        ("091 567 890", "+1", "+35391567890"),
        # Ireland dialed with bare 353 country code (no +, 00, or 011), even when default_cc is +1
        ("353831977232", "+1", "+353831977232"),
        ("353 83 197 7232", "+44", "+353831977232"),
        ("3530831977232", "+1", "+353831977232"),
        ("35312345678", "+1", "+35312345678"),
        ("3531234567", "+1", "+3531234567"),
        ("353214123456", "+1", "+353214123456"),
        # UK dialed with bare 44 country code (no +, 00, or 011), even when default_cc is +1
        ("447911123456", "+1", "+447911123456"),
        ("4407911123456", "+1", "+447911123456"),
        ("442079460000", "+1", "+442079460000"),
        ("44169772345", "+1", "+44169772345"),
        # UK mobile & landline without country or exit code (even when default_cc is +1 or +353)
        ("07911 123456", "+1", "+447911123456"),
        ("07911 123456", "+353", "+447911123456"),
        ("020 7946 0000", "+353", "+442079460000"),
        ("028 9012 3456", "+353", "+442890123456"),
        ("0121 496 0000", "+1", "+441214960000"),
        ("0300 123 4567", "+1", "+443001234567"),
        ("0113 496 0000", "+1", "+441134960000"),
        # Regular international exit codes (00 and 011) still work for any country
        ("0033 6 12 34 56 78", "+353", "+33612345678"),
        ("011 49 30 12345678", "+353", "+493012345678"),
        ("001 816 695 0982", "+353", "+18166950982"),
        ("011 353 87 123 4567", "+1", "+353871234567"),
        # Stray national trunk '0' after country code is stripped cleanly (but Italy +39 kept)
        ("+353 083 197 7232", "+353", "+353831977232"),
        ("003530831977232", "+1", "+353831977232"),
        ("0113530831977232", "+1", "+353831977232"),
        ("3530831977232", "+353", "+353831977232"),
        ("004407911123456", "+353", "+447911123456"),
        ("+44 020 7946 0000", "+1", "+442079460000"),
        ("00390612345678", "+353", "+390612345678"),
        # Invisible Unicode bidi/format marks pasted from Apple Contacts / WhatsApp
        ("\u200e+353 83 197 7232", "+353", "+353831977232"),
        ("\u202a+1 (816) 695-0982\u202c", "+353", "+18166950982"),
        ("\u200e+353 1 234 567", "+353", "+3531234567"),
        ("\ufeff+44 7911 123456", "+353", "+447911123456"),
    ],
)
def test_smart_us_uk_ie_normalization(raw: str, default_cc: str, expected: str) -> None:
    assert (
        normalize_phone_number(raw, default_country_code=default_cc, smart_us_uk_ie=True)
        == expected
    )


def test_speed_dial_repairs_legacy_stored_numbers(tmp_path: Path) -> None:
    import json

    store = SpeedDialStore(tmp_path)
    store.path.write_text(
        json.dumps(
            {
                "entries": [
                    {"key": "1", "name": "Irish Legacy", "phone": "+3530831977232"},
                    {"key": "2", "name": "UK Legacy", "phone": "\u200e+44 07911 123456"},
                    {"key": "3", "name": "Italy Valid", "phone": "+390612345678"},
                    {"key": "4", "name": "Local Raw", "phone": "087 555 1234"},
                ]
            }
        ),
        encoding="utf-8",
    )

    entries = {e.key: e.phone for e in store.list_entries()}
    assert entries["1"] == "+353831977232"
    assert entries["2"] == "+447911123456"
    assert entries["3"] == "+390612345678"

    r1 = resolve_dial_input("1", store, default_country_code="+353", smart_us_uk_ie=True)
    assert r1.kind == DialKind.SPEED_DIAL
    assert r1.e164 == "+353831977232"

    r2 = resolve_dial_input("2#", store, default_country_code="+353", smart_us_uk_ie=True)
    assert r2.kind == DialKind.SPEED_DIAL
    assert r2.e164 == "+447911123456"

    r4 = resolve_dial_input("4", store, default_country_code="+353", smart_us_uk_ie=True)
    assert r4.kind == DialKind.SPEED_DIAL
    assert r4.e164 == "+353875551234"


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
