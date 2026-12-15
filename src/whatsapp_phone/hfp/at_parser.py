"""Pure-Python HFP 1.7 Audio Gateway (AG) AT command parser and formatter.

Handles the complete RFCOMM Service Level Connection (SLC) and telephony AT
command flow expected by Cell2Jack and standard Bluetooth Hands-Free (HF) units.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import IntEnum


class HFPCodec(IntEnum):
    CVSD = 1  # 8 kHz narrowband
    MSBC = 2  # 16 kHz wideband


class HFPIndicator(IntEnum):
    """1-based indicator indices matching our +CIND descriptor."""

    SERVICE = 1
    CALL = 2
    CALLSETUP = 3
    CALLHELD = 4
    SIGNAL = 5
    ROAM = 6
    BATTCHG = 7


class CallSetupState(IntEnum):
    NONE = 0
    INCOMING = 1
    OUTGOING_DIALING = 2
    OUTGOING_ALERTING = 3


# HFP 1.7 AG Supported Features bitmask (+BRSF):
# Bit 5 (32): Reject a call
# Bit 6 (64): Enhanced call status (+CLCC)
# Bit 7 (128): Enhanced call control
# Bit 9 (512): Codec negotiation (AT+BAC / +BCS)
AG_SUPPORTED_FEATURES = (1 << 5) | (1 << 6) | (1 << 7) | (1 << 9)


@dataclass(frozen=True, slots=True)
class DialCommandEvent:
    digits: str


@dataclass(frozen=True, slots=True)
class RedialCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class AnswerCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class HangupCommandEvent:
    pass


@dataclass(frozen=True, slots=True)
class DtmfCommandEvent:
    tone: str


@dataclass(frozen=True, slots=True)
class VolumeChangedEvent:
    kind: str  # "speaker" | "mic"
    hfp_level: int  # 0..15


@dataclass(frozen=True, slots=True)
class SlcReadyEvent:
    hf_features: int
    supported_codecs: tuple[HFPCodec, ...]


@dataclass(frozen=True, slots=True)
class CodecSelectedEvent:
    codec: HFPCodec


@dataclass(frozen=True, slots=True)
class ScoRequestedEvent:
    preferred_codec: HFPCodec


HFPEvent = (
    DialCommandEvent
    | RedialCommandEvent
    | AnswerCommandEvent
    | HangupCommandEvent
    | DtmfCommandEvent
    | VolumeChangedEvent
    | SlcReadyEvent
    | CodecSelectedEvent
    | ScoRequestedEvent
)


@dataclass(slots=True)
class ActiveCallSnapshot:
    """Minimal call info used to answer AT+CLCC queries accurately."""

    direction: int  # 0 = outgoing (MO), 1 = incoming (MT)
    status: int  # 0 = active, 2 = dialing, 3 = alerting, 4 = incoming
    number: str = ""


@dataclass(slots=True)
class HFPATSession:
    """Stateful HFP 1.7 AG AT-command parser for a single RFCOMM connection."""

    preferred_codec: str = "auto"  # "auto" | "msbc" | "cvsd"
    hf_features: int = 0
    hf_codecs: list[HFPCodec] = field(default_factory=lambda: [HFPCodec.CVSD])
    selected_codec: HFPCodec = HFPCodec.CVSD
    cmer_enabled: bool = False
    clip_enabled: bool = False
    slc_ready: bool = False
    service_active: int = 1
    call_active: int = 0
    callsetup: CallSetupState = CallSetupState.NONE
    callheld: int = 0
    speaker_gain: int = 12
    mic_gain: int = 12
    active_call: ActiveCallSnapshot | None = None
    _rx_buffer: bytearray = field(default_factory=bytearray)

    def feed(self, data: bytes) -> tuple[list[bytes], list[HFPEvent]]:
        """Feed raw RFCOMM bytes and return (outbound_at_responses, parsed_events)."""
        self._rx_buffer.extend(data)
        responses: list[bytes] = []
        events: list[HFPEvent] = []

        while True:
            cr_idx = self._rx_buffer.find(b"\r")
            lf_idx = self._rx_buffer.find(b"\n")
            indices = [idx for idx in (cr_idx, lf_idx) if idx != -1]
            if not indices:
                break
            cut = min(indices)
            raw_line = bytes(self._rx_buffer[:cut])
            del self._rx_buffer[: cut + 1]

            line = raw_line.decode("ascii", errors="ignore").strip()
            if not line:
                continue
            line_responses, line_events = self.handle_line(line)
            responses.extend(line_responses)
            events.extend(line_events)

        return responses, events

    def handle_line(self, raw_line: str) -> tuple[list[bytes], list[HFPEvent]]:
        """Process one complete AT command line from the Hands-Free unit."""
        line = raw_line.strip()
        upper = line.upper()
        responses: list[bytes] = []
        events: list[HFPEvent] = []

        if upper.startswith("AT+BRSF="):
            self.hf_features = _parse_int(line[8:], default=0)
            responses.append(_at_frame(f"+BRSF: {AG_SUPPORTED_FEATURES}"))
            responses.append(_at_frame("OK"))
            return responses, events

        if upper.startswith("AT+BAC="):
            parsed_codecs: list[HFPCodec] = []
            for part in line[7:].split(","):
                val = _parse_int(part, default=-1)
                if val == int(HFPCodec.CVSD):
                    parsed_codecs.append(HFPCodec.CVSD)
                elif val == int(HFPCodec.MSBC):
                    parsed_codecs.append(HFPCodec.MSBC)
            self.hf_codecs = parsed_codecs or [HFPCodec.CVSD]
            self.selected_codec = self.choose_codec()
            responses.append(_at_frame("OK"))
            return responses, events

        if upper == "AT+CIND=?":
            responses.append(
                _at_frame(
                    '+CIND: ("service",(0,1)),("call",(0,1)),("callsetup",(0-3)),'
                    '("callheld",(0-2)),("signal",(0-5)),("roam",(0,1)),("battchg",(0-5))'
                )
            )
            responses.append(_at_frame("OK"))
            return responses, events

        if upper == "AT+CIND?":
            responses.append(
                _at_frame(
                    f"+CIND: {self.service_active},{self.call_active},"
                    f"{int(self.callsetup)},{self.callheld},5,0,5"
                )
            )
            responses.append(_at_frame("OK"))
            return responses, events

        if upper.startswith("AT+CMER="):
            parts = [p.strip() for p in line[8:].split(",")]
            if len(parts) >= 4:
                self.cmer_enabled = parts[3] == "1"
            responses.append(_at_frame("OK"))
            if not self.slc_ready:
                self.slc_ready = True
                events.append(
                    SlcReadyEvent(
                        hf_features=self.hf_features,
                        supported_codecs=tuple(self.hf_codecs),
                    )
                )
            return responses, events

        if upper == "AT+CHLD=?":
            responses.append(_at_frame("+CHLD: (0,1,2)"))
            responses.append(_at_frame("OK"))
            return responses, events

        if upper.startswith("AT+CLIP="):
            self.clip_enabled = line[8:].strip() == "1"
            responses.append(_at_frame("OK"))
            return responses, events

        if upper.startswith("ATD"):
            # Standard HFP dial: ATD<digits>;  (also accept without trailing ';')
            digits = line[3:].strip()
            if digits.endswith(";"):
                digits = digits[:-1].strip()
            if digits:
                responses.append(_at_frame("OK"))
                events.append(DialCommandEvent(digits=digits))
            else:
                responses.append(_at_frame("ERROR"))
            return responses, events

        if upper == "AT+BLDN":
            responses.append(_at_frame("OK"))
            events.append(RedialCommandEvent())
            return responses, events

        if upper == "ATA":
            responses.append(_at_frame("OK"))
            events.append(AnswerCommandEvent())
            return responses, events

        if upper == "AT+CHUP":
            responses.append(_at_frame("OK"))
            events.append(HangupCommandEvent())
            return responses, events

        if upper.startswith("AT+VTS="):
            tone = line[7:].strip().strip('"')
            if tone:
                responses.append(_at_frame("OK"))
                events.append(DtmfCommandEvent(tone=tone[0]))
            else:
                responses.append(_at_frame("ERROR"))
            return responses, events

        if upper.startswith("AT+VGS="):
            level = max(0, min(15, _parse_int(line[7:], default=self.speaker_gain)))
            self.speaker_gain = level
            responses.append(_at_frame("OK"))
            events.append(VolumeChangedEvent(kind="speaker", hfp_level=level))
            return responses, events

        if upper.startswith("AT+VGM="):
            level = max(0, min(15, _parse_int(line[7:], default=self.mic_gain)))
            self.mic_gain = level
            responses.append(_at_frame("OK"))
            events.append(VolumeChangedEvent(kind="mic", hfp_level=level))
            return responses, events

        if upper == "AT+BCC":
            codec = self.choose_codec()
            self.selected_codec = codec
            responses.append(_at_frame("OK"))
            responses.append(self.format_bcs(codec))
            events.append(ScoRequestedEvent(preferred_codec=codec))
            return responses, events

        if upper.startswith("AT+BCS="):
            val = _parse_int(line[7:], default=int(HFPCodec.CVSD))
            codec = HFPCodec.MSBC if val == int(HFPCodec.MSBC) else HFPCodec.CVSD
            self.selected_codec = codec
            responses.append(_at_frame("OK"))
            events.append(CodecSelectedEvent(codec=codec))
            return responses, events

        if upper == "AT+CLCC":
            if self.active_call is not None:
                num = _sanitize_at_string(self.active_call.number)
                num_type = 145 if num.startswith("+") else 129
                responses.append(
                    _at_frame(
                        f'+CLCC: 1,{self.active_call.direction},'
                        f'{self.active_call.status},0,0,"{num}",{num_type}'
                    )
                )
            responses.append(_at_frame("OK"))
            return responses, events

        if upper == "AT+COPS?":
            responses.append(_at_frame('+COPS: 0,0,"WhatsApp"'))
            responses.append(_at_frame("OK"))
            return responses, events

        if upper.startswith(
            (
                "AT+COPS=",
                "AT+CMEE=",
                "AT+CCWA=",
                "AT+BIA=",
                "AT+NREC=",
                "AT+BTRH?",
                "AT+CNUM",
                "AT+BIND",
                "AT+BIEV=",
                "AT+XAPL=",
                "AT+IPHONEACCEV=",
                "AT+CHLD=",
            )
        ) or upper == "AT":
            responses.append(_at_frame("OK"))
            return responses, events

        # Unknown vendor AT command: reply ERROR without tearing down RFCOMM
        responses.append(_at_frame("ERROR"))
        return responses, events

    def choose_codec(self) -> HFPCodec:
        """Select mSBC or CVSD based on config preference and HF capabilities."""
        pref = self.preferred_codec.lower()
        if pref == "cvsd":
            return HFPCodec.CVSD
        if HFPCodec.MSBC in self.hf_codecs and pref in {"auto", "msbc"}:
            return HFPCodec.MSBC
        return HFPCodec.CVSD

    def set_call_indicators(
        self,
        *,
        call: int | None = None,
        callsetup: CallSetupState | None = None,
        active_call: ActiveCallSnapshot | None = None,
        update_active_call: bool = False,
    ) -> list[bytes]:
        """Update AG call indicators and return any +CIEV frames to transmit."""
        frames: list[bytes] = []
        if update_active_call:
            self.active_call = active_call

        if call is not None and call != self.call_active:
            self.call_active = call
            if self.cmer_enabled:
                frames.append(self.format_ciev(HFPIndicator.CALL, call))

        if callsetup is not None and callsetup != self.callsetup:
            self.callsetup = callsetup
            if self.cmer_enabled:
                frames.append(self.format_ciev(HFPIndicator.CALLSETUP, int(callsetup)))

        return frames

    def format_ciev(self, indicator: HFPIndicator, value: int) -> bytes:
        return _at_frame(f"+CIEV: {int(indicator)},{value}")

    def format_ring(self, number: str = "", caller_name: str = "") -> list[bytes]:
        """Format RING and optional +CLIP frames for an incoming call ring pulse."""
        frames = [_at_frame("RING")]
        if self.clip_enabled:
            safe_num = _sanitize_at_string(number)
            safe_name = _sanitize_at_string(caller_name)
            num_type = 145 if safe_num.startswith("+") else 129
            if safe_name:
                frames.append(_at_frame(f'+CLIP: "{safe_num}",{num_type},,,"{safe_name}"'))
            else:
                frames.append(_at_frame(f'+CLIP: "{safe_num}",{num_type}'))
        return frames

    def format_bcs(self, codec: HFPCodec) -> bytes:
        return _at_frame(f"+BCS: {int(codec)}")

    def format_vgs(self, level: int) -> bytes:
        clamped = max(0, min(15, level))
        self.speaker_gain = clamped
        return _at_frame(f"+VGS: {clamped}")

    def format_vgm(self, level: int) -> bytes:
        clamped = max(0, min(15, level))
        self.mic_gain = clamped
        return _at_frame(f"+VGM: {clamped}")


def _at_frame(body: str) -> bytes:
    return f"\r\n{body}\r\n".encode("ascii")


def _parse_int(text: str, default: int = 0) -> int:
    match = re.search(r"-?\d+", text)
    if not match:
        return default
    return int(match.group(0))


def _sanitize_at_string(value: str) -> str:
    # Strip quotes and control chars so +CLIP / +CLCC frames stay valid ASCII
    cleaned = re.sub(r'["\r\n]', " ", value)
    ascii_only = cleaned.encode("ascii", errors="ignore").decode("ascii")
    return " ".join(ascii_only.split())[:64]
