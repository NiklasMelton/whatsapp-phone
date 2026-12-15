"""Tests for the HFP 1.7 Audio Gateway AT command parser & formatter."""

from __future__ import annotations

from whatsapp_phone.hfp.at_parser import (
    ActiveCallSnapshot,
    AnswerCommandEvent,
    CallSetupState,
    CodecSelectedEvent,
    DialCommandEvent,
    DtmfCommandEvent,
    HangupCommandEvent,
    HFPATSession,
    HFPCodec,
    RedialCommandEvent,
    ScoRequestedEvent,
    SlcReadyEvent,
    VolumeChangedEvent,
)


def test_full_cell2jack_slc_handshake_and_codec_negotiation() -> None:
    session = HFPATSession(preferred_codec="auto")

    resp, events = session.feed(b"AT+BRSF=127\r")
    assert b"+BRSF:" in b"".join(resp)
    assert b"OK" in b"".join(resp)
    assert events == []

    resp, _ = session.feed(b"AT+BAC=1,2\r")
    assert b"OK" in b"".join(resp)
    assert session.selected_codec == HFPCodec.MSBC

    resp, _ = session.feed(b"AT+CIND=?\r")
    assert b'("callsetup",(0-3))' in b"".join(resp)

    resp, _ = session.feed(b"AT+CIND?\r")
    assert b"+CIND: 1,0,0,0,5,0,5" in b"".join(resp)

    resp, events = session.feed(b"AT+CMER=3,0,0,1\r")
    assert session.slc_ready is True
    assert session.cmer_enabled is True
    assert events == [
        SlcReadyEvent(hf_features=127, supported_codecs=(HFPCodec.CVSD, HFPCodec.MSBC))
    ]

    resp, _ = session.feed(b"AT+CHLD=?\rAT+CLIP=1\r")
    assert b"+CHLD: (0,1,2)" in b"".join(resp)
    assert session.clip_enabled is True


def test_fragmented_rfcomm_chunks_and_call_commands() -> None:
    session = HFPATSession()
    # Feed ATD split across arbitrary byte chunks
    r1, e1 = session.feed(b"ATD087")
    assert r1 == [] and e1 == []
    r2, e2 = session.feed(b"1234567;\r\nAT+BLDN\rATA\rAT+CHUP\rAT+VTS=5\r")
    assert e2 == [
        DialCommandEvent(digits="0871234567"),
        RedialCommandEvent(),
        AnswerCommandEvent(),
        HangupCommandEvent(),
        DtmfCommandEvent(tone="5"),
    ]
    assert b"".join(r2).count(b"OK") == 5


def test_volume_clcc_and_codec_selection_commands() -> None:
    session = HFPATSession(preferred_codec="auto")
    session.feed(b"AT+BAC=1,2\rAT+CMER=3,0,0,1\rAT+CLIP=1\r")

    _, vol_events = session.feed(b"AT+VGS=10\rAT+VGM=8\r")
    assert vol_events == [
        VolumeChangedEvent(kind="speaker", hfp_level=10),
        VolumeChangedEvent(kind="mic", hfp_level=8),
    ]

    ciev = session.set_call_indicators(
        callsetup=CallSetupState.INCOMING,
        active_call=ActiveCallSnapshot(direction=1, status=4, number="+353871234567"),
        update_active_call=True,
    )
    assert b"+CIEV: 3,1" in b"".join(ciev)

    clcc_resp, _ = session.feed(b"AT+CLCC\r")
    assert b'+CLCC: 1,1,4,0,0,"+353871234567",145' in b"".join(clcc_resp)

    ring_frames = session.format_ring(number="+353871234567", caller_name='Mom "Home"\n')
    ring_text = b"".join(ring_frames).decode("ascii")
    assert "RING" in ring_text
    assert '+CLIP: "+353871234567",145,,,"Mom Home"' in ring_text

    bcc_resp, bcc_events = session.feed(b"AT+BCC\r")
    assert b"+BCS: 2" in b"".join(bcc_resp)
    assert bcc_events == [ScoRequestedEvent(preferred_codec=HFPCodec.MSBC)]

    _, bcs_events = session.feed(b"AT+BCS=2\r")
    assert bcs_events == [CodecSelectedEvent(codec=HFPCodec.MSBC)]


def test_forced_cvsd_codec_preference() -> None:
    session = HFPATSession(preferred_codec="cvsd")
    session.feed(b"AT+BAC=1,2\r")
    assert session.selected_codec == HFPCodec.CVSD


def test_dbus_fast_bluez_interfaces_instantiate_when_installed() -> None:
    try:
        import dbus_fast  # noqa: F401
    except ImportError:
        return  # Verified in CI where `pip install -e .[dev]` installs dbus-fast

    from whatsapp_phone.hfp.dbus_interfaces import build_bluez_interfaces

    profile_iface, agent_iface = build_bluez_interfaces(gateway=object())
    assert profile_iface.name == "org.bluez.Profile1"
    assert agent_iface.name == "org.bluez.Agent1"
