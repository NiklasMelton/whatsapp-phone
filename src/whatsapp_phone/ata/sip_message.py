"""Minimal, strict-typed RFC 3261 SIP, RFC 2617 Digest Auth, and SDP helpers.

Tailored for a direct point-to-point Ethernet link between the Raspberry Pi 4
and a Grandstream HT801 v2 ATA (UDP SIP + G.711 PCMA/PCMU RTP + RFC 4733 DTMF).
"""

from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass, field
from urllib.parse import unquote

# Compact SIP header aliases (RFC 3261 Section 7.3.3)
_COMPACT_HEADERS: dict[str, str] = {
    "v": "via",
    "f": "from",
    "t": "to",
    "i": "call-id",
    "m": "contact",
    "l": "content-length",
    "c": "content-type",
    "s": "subject",
    "k": "supported",
}

CODEC_PCMU = "pcmu"
CODEC_PCMA = "pcma"
PT_PCMU = 0
PT_PCMA = 8
DEFAULT_DTMF_PT = 101


@dataclass(slots=True)
class SipMessage:
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: str = ""

    def get_header(self, name: str) -> str | None:
        target = name.lower()
        for k, v in self.headers:
            if k.lower() == target:
                return v
        return None

    def get_headers(self, name: str) -> list[str]:
        target = name.lower()
        return [v for k, v in self.headers if k.lower() == target]

    @property
    def call_id(self) -> str:
        return (self.get_header("call-id") or "").strip()

    @property
    def cseq(self) -> tuple[int, str]:
        raw = (self.get_header("cseq") or "").strip()
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            return int(parts[0]), parts[1].strip().upper()
        return 0, ""

    @property
    def from_header(self) -> str:
        return (self.get_header("from") or "").strip()

    @property
    def to_header(self) -> str:
        return (self.get_header("to") or "").strip()

    @property
    def via_headers(self) -> list[str]:
        return self.get_headers("via")


@dataclass(slots=True)
class SipRequest(SipMessage):
    method: str = ""
    uri: str = ""
    version: str = "SIP/2.0"

    def to_bytes(self) -> bytes:
        body_bytes = self.body.encode("utf-8")
        lines = [f"{self.method} {self.uri} {self.version}"]
        has_cl = False
        for k, v in self.headers:
            if k.lower() == "content-length":
                lines.append(f"Content-Length: {len(body_bytes)}")
                has_cl = True
            else:
                lines.append(f"{k}: {v}")
        if not has_cl:
            lines.append(f"Content-Length: {len(body_bytes)}")
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode("utf-8") + body_bytes


@dataclass(slots=True)
class SipResponse(SipMessage):
    status_code: int = 200
    reason: str = "OK"
    version: str = "SIP/2.0"

    def to_bytes(self) -> bytes:
        body_bytes = self.body.encode("utf-8")
        lines = [f"{self.version} {self.status_code} {self.reason}"]
        has_cl = False
        for k, v in self.headers:
            if k.lower() == "content-length":
                lines.append(f"Content-Length: {len(body_bytes)}")
                has_cl = True
            else:
                lines.append(f"{k}: {v}")
        if not has_cl:
            lines.append(f"Content-Length: {len(body_bytes)}")
        head = "\r\n".join(lines) + "\r\n\r\n"
        return head.encode("utf-8") + body_bytes


@dataclass(frozen=True, slots=True)
class SdpOffer:
    ip: str
    port: int
    payload_types: tuple[int, ...]
    dtmf_pt: int | None = None


def parse_sip_message(raw: bytes) -> SipRequest | SipResponse | None:
    """Parse a raw UDP SIP datagram into a SipRequest or SipResponse."""
    text = raw.decode("utf-8", errors="replace")
    if "\r\n\r\n" in text:
        head_text, body = text.split("\r\n\r\n", 1)
        lines = head_text.split("\r\n")
    elif "\n\n" in text:
        head_text, body = text.split("\n\n", 1)
        lines = head_text.split("\n")
    else:
        lines = text.splitlines()
        body = ""

    # Ignore blank keepalive datagrams (\r\n\r\n)
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        return None

    start_line = lines[0].strip()
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if not line:
            continue
        if line[0] in (" ", "\t") and headers:
            prev_k, prev_v = headers[-1]
            headers[-1] = (prev_k, f"{prev_v} {line.strip()}")
            continue
        if ":" not in line:
            continue
        raw_name, raw_val = line.split(":", 1)
        name = raw_name.strip()
        canonical = _COMPACT_HEADERS.get(name.lower(), name)
        headers.append((canonical, raw_val.strip()))

    # Respect Content-Length if present so trailing bytes don't corrupt SDP
    cl_val = next((v for k, v in headers if k.lower() == "content-length"), None)
    if cl_val is not None and cl_val.strip().isdigit():
        body = body.encode("utf-8")[: int(cl_val.strip())].decode("utf-8", errors="replace")

    if start_line.startswith("SIP/"):
        parts = start_line.split(" ", 2)
        if len(parts) < 2 or not parts[1].isdigit():
            return None
        return SipResponse(
            version=parts[0],
            status_code=int(parts[1]),
            reason=parts[2] if len(parts) > 2 else "",
            headers=headers,
            body=body,
        )

    parts = start_line.split(" ", 2)
    if len(parts) != 3 or not parts[2].startswith("SIP/"):
        return None
    return SipRequest(
        method=parts[0].upper(),
        uri=parts[1],
        version=parts[2],
        headers=headers,
        body=body,
    )


def parse_uri_user(uri_or_header: str) -> str:
    """Extract and URL-decode the SIP user part from a URI or From/To header."""
    match = re.search(r"sips?:([^@>;\s]+)@", uri_or_header, re.IGNORECASE)
    if not match:
        return ""
    return unquote(match.group(1)).strip()


def parse_contact_uri(header: str) -> str | None:
    """Extract the bare sip:... URI from a Contact header."""
    angle = re.search(r"<(sips?:[^>]+)>", header, re.IGNORECASE)
    if angle:
        return angle.group(1).strip()
    bare = re.search(r"(sips?:[^;\s,]+)", header, re.IGNORECASE)
    return bare.group(1).strip() if bare else None


def parse_contact_host_port(header: str, default_port: int = 5060) -> tuple[str, int] | None:
    """Extract (host, port) from a SIP Contact URI."""
    uri = parse_contact_uri(header)
    if not uri:
        return None
    without_scheme = re.sub(r"^sips?:", "", uri, flags=re.IGNORECASE)
    host_part = without_scheme.split("@", 1)[-1].split(";", 1)[0].split("?", 1)[0]
    if ":" in host_part:
        host, port_str = host_part.rsplit(":", 1)
        if port_str.isdigit():
            return host.strip(), int(port_str)
    return host_part.strip(), default_port


def parse_expires(msg: SipMessage, default_sec: int = 3600) -> int:
    """Extract registration expiry seconds from Contact ;expires= or Expires header."""
    contact = msg.get_header("contact") or ""
    m = re.search(r";\s*expires\s*=\s*(\d+)", contact, re.IGNORECASE)
    if m:
        return int(m.group(1))
    exp = (msg.get_header("expires") or "").strip()
    if exp.isdigit():
        return int(exp)
    return default_sec


def parse_tag(header_val: str) -> str | None:
    m = re.search(r";\s*tag=([^;\s]+)", header_val, re.IGNORECASE)
    return m.group(1) if m else None


def ensure_tag(header_val: str, tag: str) -> str:
    if parse_tag(header_val):
        return header_val
    return f"{header_val};tag={tag}"


def patch_via_for_response(via: str, src_ip: str, src_port: int) -> str:
    """Add RFC 3581 received/rport values to the top Via header on responses."""
    out = via
    if re.search(r";\s*rport(?=$|;|\s)", out, re.IGNORECASE):
        out = re.sub(
            r";\s*rport(?=$|;|\s)",
            f";rport={src_port}",
            out,
            count=1,
            flags=re.IGNORECASE,
        )
    if not re.search(r";\s*received=", out, re.IGNORECASE):
        out = f"{out};received={src_ip}"
    return out


def generate_token(nbytes: int = 8) -> str:
    return secrets.token_hex(nbytes)


def build_digest_challenge(realm: str, nonce: str) -> str:
    return f'Digest realm="{realm}", nonce="{nonce}", algorithm=MD5, qop="auth"'


def _parse_auth_params(header: str) -> dict[str, str]:
    params: dict[str, str] = {}
    body = re.sub(r"^\s*Digest\s+", "", header, flags=re.IGNORECASE)
    for match in re.finditer(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', body):
        key = match.group(1).lower()
        val = match.group(2) if match.group(2) is not None else match.group(3)
        params[key] = val
    return params


def verify_digest_auth(
    auth_header: str,
    *,
    method: str,
    expected_user: str,
    password: str,
    realm: str,
    valid_nonces: set[str],
) -> bool:
    """Verify RFC 2617 MD5 Digest Authorization header (supports both qop=auth and RFC 2069)."""
    if not auth_header.lower().startswith("digest "):
        return False
    params = _parse_auth_params(auth_header)
    username = params.get("username", "")
    nonce = params.get("nonce", "")
    uri = params.get("uri", "")
    response = params.get("response", "").lower()
    if (
        username != expected_user
        or not nonce
        or nonce not in valid_nonces
        or not uri
        or not response
    ):
        return False

    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method.upper()}:{uri}".encode()).hexdigest()

    qop = params.get("qop")
    if qop:
        nc = params.get("nc", "")
        cnonce = params.get("cnonce", "")
        if not nc or not cnonce:
            return False
        expected = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode()).hexdigest()
    else:
        expected = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()

    return secrets.compare_digest(expected, response)


def build_digest_authorization(
    www_authenticate: str,
    *,
    method: str,
    username: str,
    password: str,
    uri: str,
    nc: str = "00000001",
    cnonce: str | None = None,
) -> str | None:
    """Build an RFC 2617 MD5 Digest Authorization header from a 401/407 challenge."""
    if not www_authenticate.lower().startswith("digest "):
        return None
    params = _parse_auth_params(www_authenticate)
    realm = params.get("realm")
    nonce = params.get("nonce")
    if realm is None or not nonce:
        return None

    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method.upper()}:{uri}".encode()).hexdigest()

    qop_raw = params.get("qop", "")
    qop_tokens = [tok.strip().lower() for tok in qop_raw.split(",") if tok.strip()]
    opaque = params.get("opaque")
    opaque_part = f', opaque="{opaque}"' if opaque else ""

    if "auth" in qop_tokens:
        client_nonce = cnonce or generate_token(6)
        resp = hashlib.md5(f"{ha1}:{nonce}:{nc}:{client_nonce}:auth:{ha2}".encode()).hexdigest()
        return (
            f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
            f'uri="{uri}", response="{resp}", algorithm=MD5, '
            f'qop=auth, nc={nc}, cnonce="{client_nonce}"{opaque_part}'
        )

    resp = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
    return (
        f'Digest username="{username}", realm="{realm}", nonce="{nonce}", '
        f'uri="{uri}", response="{resp}", algorithm=MD5{opaque_part}'
    )


def parse_sdp(sdp: str) -> SdpOffer | None:
    """Parse connection IP, audio RTP port, offered payload types, and DTMF payload type."""
    conn_ip: str | None = None
    audio_port: int | None = None
    payload_types: list[int] = []
    dtmf_pt: int | None = None
    in_audio = False

    for raw_line in sdp.splitlines():
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, val = line.split("=", 1)
        if key == "c":
            parts = val.split()
            if len(parts) >= 3 and parts[1] == "IP4":
                conn_ip = parts[2].split("/", 1)[0]
        elif key == "m":
            parts = val.split()
            in_audio = len(parts) >= 4 and parts[0].lower() == "audio"
            if in_audio and parts[1].isdigit():
                audio_port = int(parts[1])
                payload_types = [int(p) for p in parts[3:] if p.isdigit()]
        elif key == "a" and in_audio and val.lower().startswith("rtpmap:"):
            rtpmap = val[7:].strip()
            parts = rtpmap.split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                pt = int(parts[0])
                if parts[1].lower().startswith("telephone-event/"):
                    dtmf_pt = pt

    if not conn_ip or audio_port is None or audio_port <= 0:
        return None
    return SdpOffer(
        ip=conn_ip,
        port=audio_port,
        payload_types=tuple(payload_types),
        dtmf_pt=dtmf_pt,
    )


def select_codec(offered_pts: tuple[int, ...], preferred: str = "auto") -> tuple[str, int]:
    """Negotiate G.711 codec (PCMA PT 8 or PCMU PT 0) against an SDP offer."""
    pref = preferred.strip().lower()
    if pref == CODEC_PCMA:
        if PT_PCMA in offered_pts or not offered_pts:
            return CODEC_PCMA, PT_PCMA
        if PT_PCMU in offered_pts:
            return CODEC_PCMU, PT_PCMU
        return CODEC_PCMA, PT_PCMA
    if pref == CODEC_PCMU:
        if PT_PCMU in offered_pts or not offered_pts:
            return CODEC_PCMU, PT_PCMU
        if PT_PCMA in offered_pts:
            return CODEC_PCMA, PT_PCMA
        return CODEC_PCMU, PT_PCMU

    # "auto": pick first supported G.711 codec in the ATA's priority order (defaulting to PCMA)
    for pt in offered_pts:
        if pt == PT_PCMA:
            return CODEC_PCMA, PT_PCMA
        if pt == PT_PCMU:
            return CODEC_PCMU, PT_PCMU
    return CODEC_PCMA, PT_PCMA


def build_sdp(
    *,
    local_ip: str,
    local_port: int,
    codecs: tuple[str, ...] = (CODEC_PCMA, CODEC_PCMU),
    dtmf_pt: int = DEFAULT_DTMF_PT,
    session_id: int = 100001,
) -> str:
    """Build a clean RFC 4566 SDP body for G.711 audio + RFC 4733 telephone-event."""
    pts: list[int] = []
    rtpmap_lines: list[str] = []
    for codec in codecs:
        c = codec.lower()
        if c == CODEC_PCMA and PT_PCMA not in pts:
            pts.append(PT_PCMA)
            rtpmap_lines.append("a=rtpmap:8 PCMA/8000")
        elif c == CODEC_PCMU and PT_PCMU not in pts:
            pts.append(PT_PCMU)
            rtpmap_lines.append("a=rtpmap:0 PCMU/8000")
    if not pts:
        pts.append(PT_PCMA)
        rtpmap_lines.append("a=rtpmap:8 PCMA/8000")

    pts.append(dtmf_pt)
    rtpmap_lines.append(f"a=rtpmap:{dtmf_pt} telephone-event/8000")
    rtpmap_lines.append(f"a=fmtp:{dtmf_pt} 0-16")

    pt_list = " ".join(str(p) for p in pts)
    lines = [
        "v=0",
        f"o=whatsapp-phone {session_id} {session_id} IN IP4 {local_ip}",
        "s=WhatsApp Phone",
        f"c=IN IP4 {local_ip}",
        "t=0 0",
        f"m=audio {local_port} RTP/AVP {pt_list}",
        *rtpmap_lines,
        "a=ptime:20",
        "a=sendrecv",
    ]
    return "\r\n".join(lines) + "\r\n"


def sanitize_caller_name(name: str) -> str:
    """Sanitize a display name for SIP From / P-Asserted-Identity headers."""
    cleaned = name.replace("\\", "").replace('"', "").replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:48] or "WhatsApp Caller"


def sanitize_sip_user(number: str) -> str:
    """Sanitize a phone number for the SIP From user part (safe RFC 3261 userinfo)."""
    cleaned = "".join(ch for ch in number if ch.isdigit() or ch == "+")
    return cleaned or "0000"
