"""Local SIP engine and sequential hunt-group router for Vani.

This is the simulator / test engine. Production calls are carried by Asterisk.

Two kinds of call share one state machine:

* Simulated calls (``route_incoming_call``, used by /api/simulate/call). No phone is
  involved, and every result and active call carries ``simulated: True``.
* Network calls: a SIP INVITE received over UDP. The engine rings phones that are really
  registered with it, one after another, and tells the caller "200 OK" only after a
  phone itself answered. Audio flows directly between the caller and the phone (SDP is
  passed through unchanged; there is no media relay, recording or NAT traversal). With no
  registered phone the caller is refused with 503, never "answered".

All state changes happen while holding ``HuntGroupRouter._lock``.
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import ipaddress
import itertools
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable

from vani.db import Database

Addr = tuple[str, int]

ALLOW = "INVITE, ACK, BYE, CANCEL, OPTIONS, REGISTER"
REALM = "vani"
MAX_CACHED_RESPONSES = 4096
MAX_RETRANSMITTERS = 1024
MAX_FINISHED_CALLS = 512

_COMPACT = {
    "v": "via", "f": "from", "t": "to", "i": "call-id", "m": "contact",
    "l": "content-length", "c": "content-type", "s": "subject", "k": "supported",
}
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')


def _log(message: str) -> None:
    sys.stderr.write(f"[vani-sip] {message}\n")


# ── Message parsing and building ────────────────────────────────────────────


class SipMessage:
    """A parsed SIP message. Header names are lower case, order is preserved."""

    def __init__(self, start_line: str, headers: list[tuple[str, str]], body: str) -> None:
        self.start_line = start_line
        self.header_list = headers
        self.body = body

    def get(self, name: str, default: str = "") -> str:
        """First value of a header."""
        return next((v for k, v in self.header_list if k == name), default)

    def all(self, name: str) -> list[str]:
        return [v for k, v in self.header_list if k == name]

    @property
    def call_id(self) -> str:
        return self.get("call-id")

    @property
    def cseq(self) -> tuple[int, str]:
        m = re.fullmatch(r"(\d{1,10})\s+(\S+)", self.get("cseq"))
        return (int(m.group(1)), m.group(2).upper()) if m else (-1, "")

    @property
    def branch(self) -> str:
        m = re.search(r";\s*branch=([^;,\s]+)", self.get("via").split(",")[0], re.IGNORECASE)
        return m.group(1) if m else ""


def parse_sip_message(raw: str) -> SipMessage:
    """Parse a SIP message: repeated headers, compact names and folded lines included."""
    raw = raw.lstrip("\r\n")
    m = re.search(r"\r?\n\r?\n", raw)
    head, body = (raw[: m.start()], raw[m.end():]) if m else (raw, "")
    lines: list[str] = []
    for line in re.split(r"\r?\n", head):
        if line[:1] in (" ", "\t") and len(lines) > 1:
            lines[-1] += " " + line.strip()
        elif line:
            lines.append(line)
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            key = name.strip().lower()
            headers.append((_COMPACT.get(key, key), value.strip()))
    msg = SipMessage(lines[0] if lines else "", headers, body)
    length = msg.get("content-length")
    if length.isdecimal():
        data = body.encode("utf-8", "surrogateescape")[: int(length)]
        msg.body = data.decode("utf-8", "surrogateescape")
    return msg


def _uri_of(header_val: str) -> str:
    """The URI in a From/To/Contact value, ignoring any display name."""
    bare = _QUOTED.sub("", header_val)
    m = re.search(r"<([^>]*)>", bare)
    return (m.group(1) if m else bare.split(";", 1)[0]).strip()


def _params_of(header_val: str) -> str:
    """The header parameters (outside the angle brackets) of an address header."""
    bare = _QUOTED.sub("", header_val)
    return bare.rsplit(">", 1)[1] if ">" in bare else ";" + bare.partition(";")[2]


def extract_tag(header_val: str) -> str:
    m = re.search(r";\s*tag=([^;,\s]+)", _params_of(header_val), re.IGNORECASE)
    return m.group(1) if m else ""


def extract_sip_user(header_val: str) -> str:
    """User part of a sip:, sips: or tel: URI, bare or inside a From/To header."""
    m = re.match(r"(?:sips?:([^@>;:\s]+)(?::[^@>\s]*)?@|tel:([^;>\s]+))", _uri_of(header_val), re.IGNORECASE)
    return (m.group(1) or m.group(2)) if m else ""


def _clean_number(value: str) -> str:
    """Caller-controlled identity reduced to characters that are safe everywhere."""
    return re.sub(r"[^0-9A-Za-z+*#._-]", "", value)[:64]


def _compose(start_line: str, headers: list[tuple[str, str]], body: str = "") -> bytes:
    lines = [start_line] + [f"{k}: {v}" for k, v in headers]
    if body:
        lines.append("Content-Type: application/sdp")
    data = body.encode("utf-8", "surrogateescape")
    lines.append(f"Content-Length: {len(data)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("utf-8", "surrogateescape") + data


def build_sip_response(
    status_code: int,
    reason: str,
    req: SipMessage,
    body: str = "",
    extra_headers: list[tuple[str, str]] | None = None,
    *,
    to_tag: str = "",
    source: Addr | None = None,
) -> bytes:
    """Build a response that echoes every Via in order, From, To, Call-ID and CSeq.

    ``source`` fills received/rport in the top Via (RFC 3261 18.2.1, RFC 3581).
    """
    headers: list[tuple[str, str]] = []
    for idx, via in enumerate(req.all("via")):
        if idx == 0 and source:
            top, comma, rest = via.partition(",")
            sent_by = re.match(r"\S+\s+([^;:\s]+)", top)
            has_rport = re.search(r";\s*rport(?=\s*(?:;|$))", top, re.IGNORECASE)
            if has_rport:
                top = f"{top[:has_rport.start()]};rport={source[1]}{top[has_rport.end():]}"
            if has_rport or not sent_by or sent_by.group(1) != source[0]:
                top += f";received={source[0]}"
            via = top + comma + rest
        headers.append(("Via", via))
    if 100 < status_code < 300 and req.cseq[1] == "INVITE":
        headers += [("Record-Route", v) for v in req.all("record-route")]
    headers.append(("From", req.get("from")))
    to = req.get("to")
    if to_tag and status_code > 100 and not extract_tag(to):
        to += f";tag={to_tag}"
    headers += [("To", to), ("Call-ID", req.call_id), ("CSeq", req.get("cseq")), ("Server", "Vani-PBX/1.0")]
    return _compose(f"SIP/2.0 {status_code} {reason}", headers + (extra_headers or []), body)


def digest_response(
    username: str, password: str, method: str, uri: str, nonce: str,
    nc: str = "", cnonce: str = "", qop: str = "", realm: str = REALM,
) -> str:
    """RFC 2617 MD5 digest, the one algorithm every SIP desk phone supports."""

    def md5(text: str) -> str:
        return hashlib.md5(text.encode("utf-8", "surrogateescape")).hexdigest()

    ha1, ha2 = md5(f"{username}:{realm}:{password}"), md5(f"{method}:{uri}")
    return md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}" if qop else f"{ha1}:{nonce}:{ha2}")


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# ── State records ───────────────────────────────────────────────────────────


class _Timer:
    def __init__(self, due: float, fn: Callable[..., None], args: tuple[Any, ...]) -> None:
        self.due, self.fn, self.args, self.cancelled = due, fn, args, False


class _Retransmit:
    def __init__(self, payload: bytes, addr: Addr, interval: float, cap: float, deadline: float,
                 on_timeout: Callable[[], None] | None) -> None:
        self.payload, self.addr, self.interval, self.cap = payload, addr, interval, cap
        self.deadline, self.on_timeout = deadline, on_timeout
        self.timer: _Timer | None = None


class _Contact:
    def __init__(self, addr: Addr, uri: str, expires_at: float) -> None:
        self.addr, self.uri, self.expires_at = addr, uri, expires_at
        self.timer: _Timer | None = None


class _PhoneLeg:
    """The engine's outgoing INVITE to one registered phone."""

    def __init__(self, call: "_Call", ext: str, contact: _Contact) -> None:
        self.call, self.ext, self.addr, self.target = call, ext, contact.addr, contact.uri
        self.invite_uri = contact.uri
        self.sip_call_id = f"{uuid.uuid4().hex}@vani"
        self.local_tag = secrets.token_hex(8)
        self.branch = f"z9hG4bK{secrets.token_hex(8)}"
        self.from_hdr = self.to_hdr = ""
        self.routes: list[str] = []
        self.responded = self.answered = self.cancelled = self.cancel_sent = self.closed = False
        self.ack: bytes | None = None


class _CallerLeg:
    """The caller's INVITE transaction and dialog."""

    def __init__(self, req: SipMessage, addr: Addr, local_tag: str) -> None:
        self.req, self.addr, self.local_tag = req, addr, local_tag
        self.key = (req.call_id, extract_tag(req.get("from")))
        self.last_response = b""
        self.acked = False


class _Call:
    def __init__(self, call_id: str, caller: str, dialed: str, *, simulated: bool,
                 auto_answer: bool = False, leg: _CallerLeg | None = None, origin_ext: str = "") -> None:
        self.call_id, self.caller, self.dialed = call_id, caller, dialed
        self.simulated, self.auto_answer = simulated, auto_answer
        self.caller_leg, self.origin_ext = leg, origin_ext
        self.phone_leg: _PhoneLeg | None = None
        self.state = "ROUTING"  # ROUTING -> RINGING -> ANSWERED -> final log status
        self.members: list[dict[str, Any]] = []
        self.ring_timeout = 20.0
        self.tried: set[str] = set()
        self.busy_override: set[str] = set()
        self.hops: list[dict[str, Any]] = []
        self.desk = ""  # extension ringing or talking
        self.timer: _Timer | None = None
        self.started_at = int(time.time())

    @property
    def ended(self) -> bool:
        return self.state not in ("ROUTING", "RINGING", "ANSWERED")

    def public(self) -> dict[str, Any]:
        """JSON-safe view. answered_by is set only once a desk has really answered."""
        return {
            "call_id": self.call_id,
            "caller": self.caller,
            "dialed_number": self.dialed,
            "status": self.state,
            "answered_by": self.desk if self.state in ("ANSWERED", "COMPLETED") else "",
            "ringing_ext": self.desk if self.state == "RINGING" else "",
            "hops": [dict(h) for h in self.hops],
            "started_at": self.started_at,
            "simulated": self.simulated,
        }


class HuntGroupRouter:
    """Sequential hunt-group router and local SIP server.

    Calls live in memory only. After a crash the server must run
    Database.recover_after_restart() before creating the router, or desks stay BUSY.
    """

    def __init__(self, db: Database, sip_port: int = 0) -> None:
        self.db = db
        self.sip_port = sip_port
        self.sip_host = ""
        # Optional hook: on_event(call_dict) after each call state change. Must not block.
        self.on_event: Callable[[dict[str, Any]], None] | None = None

        # Timings in seconds (RFC 3261 names where they apply)
        self.t1 = 0.5
        self.t2 = 4.0
        self.unreachable_after = 4.0  # phone sent no SIP reply at all: try the next one
        self.min_expires = 60
        self.max_expires = 120
        self.nonce_ttl = 300

        self._lock = threading.RLock()
        self._wake = threading.Condition(self._lock)
        self._timers: list[tuple[float, int, _Timer]] = []
        self._timer_seq = itertools.count()
        self._timer_thread: threading.Thread | None = None

        self._contacts: dict[str, _Contact] = {}  # ext -> live registration
        self._lapsed: set[str] = set()  # registered here before, not any more
        self._active_calls: dict[str, str] = {}  # ext -> call_id; the desk reservation
        self._calls: dict[str, _Call] = {}
        self._finished: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._dialogs: dict[tuple[str, str], _Call] = {}  # caller (Call-ID, From tag)
        self._phone_legs: dict[str, _PhoneLeg] = {}  # our Call-ID towards the phone
        self._retransmits: dict[tuple[Any, ...], _Retransmit] = {}
        self._responses: OrderedDict[tuple[Any, ...], tuple[float, bytes]] = OrderedDict()
        self._secret = secrets.token_bytes(32)
        self._used_nonces: dict[str, tuple[int, float]] = {}  # nonce -> highest nc, expiry

        self._sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    # ── Small helpers ───────────────────────────────────────────────────────

    def _write(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
        """A failed status or log write must not break the call; memory state is the truth."""
        try:
            fn(*args, **kwargs)
        except sqlite3.Error as exc:
            _log(f"database write failed ({getattr(fn, '__name__', 'write')}): {exc}")

    def _emit(self, call: _Call) -> None:
        if self.on_event:
            try:
                self.on_event(call.public())
            except Exception as exc:
                _log(f"event hook failed: {exc!r}")

    # One timer thread serves everything. It exists only while something is scheduled.

    def _after(self, delay: float, fn: Callable[..., None], *args: Any) -> _Timer:
        with self._lock:
            timer = _Timer(time.monotonic() + delay, fn, args)
            heapq.heappush(self._timers, (timer.due, next(self._timer_seq), timer))
            if self._timer_thread is None:
                self._timer_thread = threading.Thread(target=self._run_timers, daemon=True, name="vani-sip-timers")
                self._timer_thread.start()
            self._wake.notify_all()
            return timer

    @staticmethod
    def _cancel(timer: _Timer | None) -> None:
        if timer:
            timer.cancelled = True

    def _run_timers(self) -> None:
        while True:
            with self._wake:
                while self._timers and self._timers[0][2].cancelled:
                    heapq.heappop(self._timers)
                if not self._timers:
                    self._timer_thread = None
                    return
                wait = self._timers[0][0] - time.monotonic()
                if wait > 0:
                    self._wake.wait(wait)
                    continue
                timer = heapq.heappop(self._timers)[2]
                try:
                    timer.fn(*timer.args)
                except Exception as exc:
                    _log(f"timer failed: {exc!r}")

    # ── Listener ────────────────────────────────────────────────────────────

    def start_sip_listener(self, host: str | None = None, port: int = 5062) -> int:
        """Start the UDP listener and return the bound port.

        Default host is VANI_SIP_HOST or 127.0.0.1. Raises OSError if the port is taken.
        """
        if self._running:
            return self.sip_port
        host = host or os.environ.get("VANI_SIP_HOST") or "127.0.0.1"
        # No SO_REUSEADDR: on Linux it would let a second process steal the port silently.
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.bind((host, port))
        except OSError:
            sock.close()
            raise
        sock.settimeout(0.25)
        self._sock = sock
        self.sip_host, self.sip_port = sock.getsockname()[:2]
        self._running = True
        self._thread = threading.Thread(target=self._serve_udp, daemon=True, name="vani-sip")
        self._thread.start()
        if not _is_loopback(self.sip_host):
            _log(f"local test engine is reachable from the network on {self.sip_host}:{self.sip_port}; "
                 "use Asterisk for real emergency calls")
        return self.sip_port

    def is_listening(self) -> bool:
        return bool(self._running and self._thread and self._thread.is_alive())

    def stop_sip_listener(self) -> None:
        """End every call, tell the phones, and release all threads and timers."""
        with self._lock:
            for call in list(self._calls.values()):
                self._finish(call, code=(503, "Service Unavailable"))
            for contact in self._contacts.values():
                self._cancel(contact.timer)
            self._contacts.clear()
            self._dialogs.clear()
            self._phone_legs.clear()
            self._retransmits.clear()
            self._responses.clear()
            self._used_nonces.clear()
            self._timers.clear()
            self._running = False
            timer_thread = self._timer_thread
            self._wake.notify_all()
        for thread in (self._thread, timer_thread):
            if thread and thread is not threading.current_thread():
                thread.join(timeout=2.0)
        self._thread = None
        if self._sock:
            self._sock.close()
            self._sock = None

    def _serve_udp(self) -> None:
        sock = self._sock
        assert sock is not None
        while self._running:
            try:
                data, addr = sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as exc:
                if self._running:
                    _log(f"receive error: {exc}")
                    time.sleep(0.1)
                continue
            try:
                self._handle_sip_packet(data.decode("utf-8", "surrogateescape"), addr)
            except Exception as exc:
                _log(f"packet from {addr[0]}:{addr[1]} not handled: {exc!r}")

    def _send_udp(self, payload: bytes, addr: Addr) -> None:
        if self._sock:
            try:
                self._sock.sendto(payload, addr)
            except OSError as exc:
                _log(f"send to {addr[0]}:{addr[1]} failed: {exc}")

    def _local_hostport(self, peer: Addr) -> str:
        """Address the peer can reach us on (the bind address may be a wildcard)."""
        host = self.sip_host
        if host == "0.0.0.0":
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.connect(peer)  # UDP connect only picks a route, nothing is sent
                    host = probe.getsockname()[0]
                except OSError:
                    host = "127.0.0.1"
        return f"{host}:{self.sip_port}"

    # ── Retransmission ──────────────────────────────────────────────────────

    def _send_reliably(self, key: tuple[Any, ...], payload: bytes, addr: Addr, *,
                       cap: float | None = None, on_timeout: Callable[[], None] | None = None,
                       already_sent: bool = False) -> None:
        """Send and repeat with back-off until _stop_retransmit(key) or 64*T1."""
        if not already_sent:
            self._send_udp(payload, addr)
        self._stop_retransmit(key)
        if on_timeout is None and len(self._retransmits) >= MAX_RETRANSMITTERS:
            return
        item = _Retransmit(payload, addr, self.t1, cap or self.t2, time.monotonic() + 64 * self.t1, on_timeout)
        self._retransmits[key] = item
        item.timer = self._after(item.interval, self._retransmit_tick, key, item)

    def _retransmit_tick(self, key: tuple[Any, ...], item: _Retransmit) -> None:
        if self._retransmits.get(key) is not item:
            return
        if time.monotonic() >= item.deadline:
            del self._retransmits[key]
            if item.on_timeout:
                item.on_timeout()
            return
        self._send_udp(item.payload, item.addr)
        item.interval = min(item.interval * 2, item.cap)
        delay = min(item.interval, max(0.0, item.deadline - time.monotonic()))
        item.timer = self._after(delay, self._retransmit_tick, key, item)

    def _stop_retransmit(self, key: tuple[Any, ...]) -> None:
        item = self._retransmits.pop(key, None)
        if item:
            self._cancel(item.timer)

    # ── Incoming packets ────────────────────────────────────────────────────

    @staticmethod
    def _txn_key(req: SipMessage, addr: Addr, method: str) -> tuple[Any, ...]:
        return (addr[0], req.branch, req.call_id, extract_tag(req.get("from")), req.cseq[0], method)

    def _dialog_tag(self, req: SipMessage) -> str:
        """Our To tag: the same for every reply in a dialog, not guessable by others."""
        text = f"{req.call_id}\0{extract_tag(req.get('from'))}".encode("utf-8", "surrogateescape")
        return hmac.new(self._secret, text, hashlib.sha256).hexdigest()[:20]

    def _reply(self, req: SipMessage, addr: Addr, code: int, reason: str, *, body: str = "",
               extra: list[tuple[str, str]] | None = None) -> bytes:
        data = build_sip_response(code, reason, req, body, extra, to_tag=self._dialog_tag(req), source=addr)
        key = self._txn_key(req, addr, req.start_line.split(" ", 1)[0].upper())
        now = time.monotonic()
        self._responses.pop(key, None)
        self._responses[key] = (now + 64 * self.t1, data)
        while self._responses:
            expires = next(iter(self._responses.values()))[0]
            if expires > now and len(self._responses) <= MAX_CACHED_RESPONSES:
                break
            self._responses.popitem(last=False)
        self._send_udp(data, addr)
        return data

    def _handle_sip_packet(self, raw: str, addr: Addr) -> None:
        msg = parse_sip_message(raw)
        number, cseq_method = msg.cseq
        if not all(msg.get(h) for h in ("via", "from", "to", "call-id")) or number < 0:
            return  # cannot be answered or matched to anything
        with self._lock:
            if msg.start_line.startswith("SIP/2.0 "):
                self._on_response(msg, addr)
                return
            parts = msg.start_line.split()
            if len(parts) != 3 or parts[2].upper() != "SIP/2.0":
                return
            method, uri = parts[0].upper(), parts[1]
            if method == "ACK":
                self._on_ack(msg)
                return
            if method != cseq_method:
                self._reply(msg, addr, 400, "CSeq Method Mismatch")
                return
            cached = self._responses.get(self._txn_key(msg, addr, method))
            if cached and cached[0] > time.monotonic():
                self._send_udp(cached[1], addr)  # retransmission: repeat the same answer
                return
            if method == "REGISTER":
                self._on_register(msg, uri, addr)
            elif method == "INVITE":
                self._on_invite(msg, uri, addr)
            elif method == "CANCEL":
                self._on_cancel(msg, addr)
            elif method == "BYE":
                self._on_bye(msg, addr)
            elif method == "OPTIONS":
                self._reply(msg, addr, 200, "OK", extra=[("Allow", ALLOW), ("Accept", "application/sdp")])
            else:
                self._reply(msg, addr, 405, "Method Not Allowed", extra=[("Allow", ALLOW)])

    # ── Digest authentication ───────────────────────────────────────────────

    def _new_nonce(self) -> str:
        stamp = f"{int(time.time()):x}-{secrets.token_hex(6)}"
        return f"{stamp}-{hmac.new(self._secret, stamp.encode(), hashlib.sha256).hexdigest()[:24]}"

    def _nonce_expiry(self, nonce: str) -> float:
        """Wall-clock expiry of a nonce issued by this process, or 0 if not ours."""
        stamp, _, mac = nonce.rpartition("-")
        good = hmac.new(self._secret, stamp.encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(mac.encode("utf-8", "surrogateescape"), good.encode()):
            return 0.0
        return int(stamp.split("-", 1)[0], 16) + self.nonce_ttl

    def _authenticate(self, req: SipMessage, method: str, uri: str, addr: Addr, required_user: str = "") -> str:
        """Return the authenticated extension, or "" after sending 401/403."""

        def challenge(stale: bool = False) -> str:
            value = f'Digest realm="{REALM}", nonce="{self._new_nonce()}", algorithm=MD5, qop="auth"'
            self._reply(req, addr, 401, "Unauthorized",
                        extra=[("WWW-Authenticate", value + (", stale=true" if stale else ""))])
            return ""

        header = next((h for h in req.all("authorization") if h[:7].lower() == "digest "), "")
        if not header:
            return challenge()
        p = {k.lower(): (q or t) for k, q, t in re.findall(r'(\w+)\s*=\s*(?:"([^"]*)"|([^\s,"]+))', header[7:])}
        nonce, now = p.get("nonce", ""), time.time()
        expiry = self._nonce_expiry(nonce)
        if p.get("realm") != REALM or not expiry:
            return challenge()
        if expiry < now:
            return challenge(stale=True)

        user, qop, nc = p.get("username", ""), p.get("qop", ""), p.get("nc", "")
        row = self.db.get_extension(user)
        expected = digest_response(user, row["password"] if row else secrets.token_hex(16), method, uri,
                                   nonce, nc, p.get("cnonce", ""), qop)
        valid = (
            hmac.compare_digest(p.get("response", "").lower().encode("utf-8", "surrogateescape"), expected.encode())
            and p.get("uri") == uri
            and p.get("algorithm", "MD5").upper() == "MD5"
            and qop in ("", "auth")
            and (not qop or re.fullmatch(r"[0-9a-fA-F]{8}", nc))
            and row and row["enabled"] and row["password"]
            and (not required_user or user == required_user)
        )
        if not valid:
            _log(f"rejected {method} credentials from {addr[0]}")
            self._reply(req, addr, 403, "Forbidden")
            return ""
        # Replay protection: nc must rise; without qop a nonce works once.
        count = int(nc, 16) if qop else 1
        if count <= self._used_nonces.get(nonce, (0, 0.0))[0]:
            return challenge(stale=True)
        self._used_nonces = {n: v for n, v in self._used_nonces.items() if v[1] > now}
        self._used_nonces[nonce] = (count, expiry)
        return user

    # ── Registration ────────────────────────────────────────────────────────

    def _live_contact(self, ext: str) -> _Contact | None:
        contact = self._contacts.get(ext)
        return contact if contact and contact.expires_at > time.monotonic() else None

    def _on_register(self, req: SipMessage, uri: str, addr: Addr) -> None:
        ext = extract_sip_user(req.get("to"))
        if not self._authenticate(req, "REGISTER", uri, addr, required_user=ext or "\0"):
            return
        value = req.get("contact")
        current = self._live_contact(ext)
        if value:
            m = re.search(r";\s*expires=(\d{1,9})", _params_of(value), re.IGNORECASE)
            text = m.group(1) if m else req.get("expires")
            expires = int(text) if re.fullmatch(r"\d{1,9}", text) else self.max_expires
            contact_uri = _uri_of(value)
            if value.strip() == "*":
                if expires != 0:
                    self._reply(req, addr, 400, "Bad Request")
                    return
                self._unregister(ext)
            elif not re.fullmatch(r"sips?:[!-;=?-~]+", contact_uri, re.IGNORECASE):
                self._reply(req, addr, 400, "Bad Contact")
                return
            elif expires == 0:
                # A rebooted phone may clear its old address after registering the new one.
                if current and current.uri == contact_uri:
                    self._unregister(ext)
            elif expires < self.min_expires:
                self._reply(req, addr, 423, "Interval Too Brief", extra=[("Min-Expires", str(self.min_expires))])
                return
            else:
                expires = min(expires, self.max_expires)
                if current:
                    self._cancel(current.timer)
                contact = _Contact(addr, contact_uri, time.monotonic() + expires)
                contact.timer = self._after(expires, self._registration_expired, ext, contact)
                self._contacts[ext] = contact
                self._lapsed.discard(ext)
                row = self.db.get_extension(ext) or {}
                status = row.get("status", "IDLE")
                # Only a new registration brings a desk online: a refresh must not undo
                # an operator who marked the desk OFFLINE.
                if status == "OFFLINE" and not current:
                    status = "IDLE"
                self._write(self.db.set_extension_status, ext, status, f"{addr[0]}:{addr[1]}")
        extra = []
        live = self._live_contact(ext)
        if live:
            extra.append(("Contact", f"<{live.uri}>;expires={max(1, round(live.expires_at - time.monotonic()))}"))
        self._reply(req, addr, 200, "OK", extra=extra)

    def _unregister(self, ext: str) -> None:
        contact = self._contacts.pop(ext, None)
        if not contact:
            return
        self._cancel(contact.timer)
        self._lapsed.add(ext)
        if ext not in self._active_calls:  # otherwise _release() marks it when the call ends
            self._write(self.db.set_extension_status, ext, "OFFLINE")

    def _registration_expired(self, ext: str, contact: _Contact) -> None:
        if self._contacts.get(ext) is contact:
            _log(f"registration of {ext} expired")
            self._unregister(ext)

    # ── Caller side ─────────────────────────────────────────────────────────

    def _on_invite(self, req: SipMessage, uri: str, addr: Addr) -> None:
        key = (req.call_id, extract_tag(req.get("from")))
        live = self._dialogs.get(key)
        if extract_tag(req.get("to")):
            # Changing a running call (hold, codec change) is not supported. 488 leaves
            # the call as it is.
            if live or self._leg_for(req):
                self._reply(req, addr, 488, "Not Acceptable Here")
            else:
                self._reply(req, addr, 481, "Call/Transaction Does Not Exist")
            return
        if live and live.caller_leg:
            if live.caller_leg.req.branch == req.branch:
                self._send_udp(live.caller_leg.last_response, addr)
            else:
                self._reply(req, addr, 482, "Loop Detected")
            return
        if req.get("require"):
            self._reply(req, addr, 420, "Bad Extension", extra=[("Unsupported", req.get("require"))])
            return
        if req.body and req.get("content-type").split(";")[0].strip().lower() != "application/sdp":
            self._reply(req, addr, 415, "Unsupported Media Type", extra=[("Accept", "application/sdp")])
            return

        caller = _clean_number(extract_sip_user(req.get("from"))) or "unknown"
        contact = self._live_contact(caller)
        origin = caller if contact and contact.addr == addr else ""
        if not _is_loopback(addr[0]):
            origin = self._authenticate(req, "INVITE", uri, addr)
            if not origin:
                return
            caller = origin
        dialed = _clean_number(extract_sip_user(uri))
        leg = _CallerLeg(req, addr, self._dialog_tag(req))
        call = _Call(f"sip-{uuid.uuid4().hex[:12]}", caller, dialed or "unknown",
                     simulated=False, leg=leg, origin_ext=origin)
        self._dialogs[leg.key] = call
        leg.last_response = self._reply(req, addr, 100, "Trying")
        try:
            self._start(call)
        except Exception:
            self._finish(call, code=(500, "Server Internal Error"))
            raise

    def _answer_caller(self, call: _Call, code: int, reason: str, body: str = "") -> None:
        leg = call.caller_leg
        if not leg:
            return
        extra = [("Allow", ALLOW)]
        if code < 300:
            extra.append(("Contact", f"<sip:{call.dialed}@{self._local_hostport(leg.addr)}>"))
        leg.last_response = self._reply(leg.req, leg.addr, code, reason, body=body, extra=extra)
        if code >= 200:
            # Over UDP a final INVITE answer is repeated until the caller's ACK arrives.
            on_timeout = (lambda: self._finish(call)) if code < 300 else None
            self._send_reliably(("final", *leg.key), leg.last_response, leg.addr,
                                on_timeout=on_timeout, already_sent=True)

    def _on_ack(self, req: SipMessage) -> None:
        if extract_tag(req.get("to")) != self._dialog_tag(req):
            return
        key = (req.call_id, extract_tag(req.get("from")))
        self._stop_retransmit(("final", *key))
        call = self._dialogs.get(key)
        if call and call.state == "ANSWERED" and call.caller_leg and call.phone_leg:
            call.caller_leg.acked = True
            if call.phone_leg.ack is None:  # INVITE without SDP: the caller's SDP is in the ACK
                self._ack_phone(call.phone_leg, req.body)

    def _on_cancel(self, req: SipMessage, addr: Addr) -> None:
        call = self._dialogs.get((req.call_id, extract_tag(req.get("from"))))
        leg = call.caller_leg if call else None
        if not call or not leg or leg.req.branch != req.branch or leg.req.cseq[0] != req.cseq[0]:
            self._reply(req, addr, 481, "Call/Transaction Does Not Exist")
            return
        self._reply(req, addr, 200, "OK")
        if call.state != "ANSWERED":  # after 200 OK a CANCEL has no effect; the caller sends BYE
            self._finish(call, code=(487, "Request Terminated"), hop_result="CALLER_HUNG_UP")

    def _on_bye(self, req: SipMessage, addr: Addr) -> None:
        # Both tags must match, so knowing a Call-ID is not enough to end someone's call.
        call = self._dialogs.get((req.call_id, extract_tag(req.get("from"))))
        if call and extract_tag(req.get("to")) == self._dialog_tag(req):
            self._reply(req, addr, 200, "OK")
            self._stop_retransmit(("final", req.call_id, extract_tag(req.get("from"))))
            self._finish(call, code=(487, "Request Terminated"), hop_result="CALLER_HUNG_UP", ended_by="caller")
            return
        leg = self._leg_for(req)
        if leg:
            self._reply(req, addr, 200, "OK")
            leg.closed = True
            self._stop_retransmit(("request", leg.sip_call_id, "BYE"))
            self._finish(leg.call, ended_by="phone")
            return
        self._reply(req, addr, 481, "Call/Transaction Does Not Exist")

    def _leg_for(self, req: SipMessage) -> _PhoneLeg | None:
        """The answered phone dialog that an in-dialog request from a phone belongs to."""
        leg = self._phone_legs.get(req.call_id)
        if (leg and leg.answered and extract_tag(req.get("to")) == leg.local_tag
                and extract_tag(req.get("from")) == extract_tag(leg.to_hdr)):
            return leg
        return None

    # ── Phone side ──────────────────────────────────────────────────────────

    def _phone_request(self, leg: _PhoneLeg, method: str, cseq: int, body: str = "") -> bytes:
        """INVITE, CANCEL and a non-2xx ACK share one branch; ACK for 2xx and BYE do not."""
        same_txn = method in ("INVITE", "CANCEL") or (method == "ACK" and not leg.answered)
        branch = leg.branch if same_txn else f"z9hG4bK{secrets.token_hex(8)}"
        host = self._local_hostport(leg.addr)
        headers = [
            ("Via", f"SIP/2.0/UDP {host};rport;branch={branch}"),
            ("Max-Forwards", "70"),
            ("From", leg.from_hdr),
            # CANCEL repeats the INVITE's To, which had no tag.
            ("To", f"<{leg.invite_uri}>" if method == "CANCEL" else leg.to_hdr),
            ("Call-ID", leg.sip_call_id),
            ("CSeq", f"{cseq} {method}"),
        ]
        if not same_txn:
            headers += [("Route", r) for r in leg.routes]
        if method == "INVITE":
            headers += [("Contact", f"<sip:vani@{host}>"), ("Allow", ALLOW), ("User-Agent", "Vani-PBX/1.0")]
        return _compose(f"{method} {leg.invite_uri if same_txn else leg.target} SIP/2.0", headers, body)

    def _invite_phone(self, call: _Call, ext: str, contact: _Contact) -> None:
        assert call.caller_leg is not None
        leg = _PhoneLeg(call, ext, contact)
        leg.from_hdr = f'"{call.caller}" <sip:{call.caller}@{self._local_hostport(leg.addr)}>;tag={leg.local_tag}'
        leg.to_hdr = f"<{leg.invite_uri}>"
        call.phone_leg = leg
        self._phone_legs[leg.sip_call_id] = leg
        payload = self._phone_request(leg, "INVITE", 1, call.caller_leg.req.body)
        self._send_reliably(("request", leg.sip_call_id, "INVITE"), payload, leg.addr, cap=64 * self.t1)
        self._after(self.unreachable_after, self._check_reachable, leg)

    def _check_reachable(self, leg: _PhoneLeg) -> None:
        if not leg.responded and not leg.cancelled and leg.call.phone_leg is leg:
            self._next_desk(leg.call, "UNREACHABLE")

    def _drop_leg(self, leg: _PhoneLeg) -> None:
        """Stop ringing or talking on a phone, and forget the leg once late replies are over."""
        self._stop_retransmit(("request", leg.sip_call_id, "INVITE"))
        if leg.answered:
            if not leg.closed:
                if leg.ack is None:
                    self._ack_phone(leg, "")
                leg.closed = True
                self._send_reliably(("request", leg.sip_call_id, "BYE"), self._phone_request(leg, "BYE", 2), leg.addr)
        elif not leg.closed:
            leg.cancelled = True
            self._send_cancel(leg)
        self._after(64 * self.t1, self._phone_legs.pop, leg.sip_call_id, None)

    def _send_cancel(self, leg: _PhoneLeg) -> None:
        # RFC 3261 9.1: not before the phone has replied; _on_response sends it then.
        if leg.responded and not leg.cancel_sent:
            leg.cancel_sent = True
            self._send_reliably(("request", leg.sip_call_id, "CANCEL"), self._phone_request(leg, "CANCEL", 1), leg.addr)

    def _ack_phone(self, leg: _PhoneLeg, body: str) -> None:
        leg.ack = self._phone_request(leg, "ACK", 1, body)
        self._send_udp(leg.ack, leg.addr)

    def _on_response(self, msg: SipMessage, addr: Addr) -> None:
        leg = self._phone_legs.get(msg.call_id)
        m = re.match(r"SIP/2\.0 ([1-6]\d\d)", msg.start_line)
        # Only the phone we called may answer for it.
        if not leg or not m or addr[0] != leg.addr[0] or extract_tag(msg.get("from")) != leg.local_tag:
            return
        code, method = int(m.group(1)), msg.cseq[1]
        if method != "INVITE":
            if code >= 200:
                self._stop_retransmit(("request", leg.sip_call_id, method))
            return
        if msg.branch != leg.branch:
            return
        self._stop_retransmit(("request", leg.sip_call_id, "INVITE"))
        call = leg.call
        current = call.phone_leg is leg and call.state == "RINGING" and not leg.cancelled
        leg.responded = True

        if code < 200:
            if leg.cancelled:
                self._send_cancel(leg)
            elif current and code >= 180:
                self._answer_caller(call, 180, "Ringing")
            return

        if code >= 300:
            if not leg.answered:
                leg.to_hdr = msg.get("to")
                leg.closed = True
                self._send_udp(self._phone_request(leg, "ACK", 1), leg.addr)
                if current:
                    self._next_desk(call, {486: "BUSY", 600: "BUSY", 603: "DECLINED"}.get(code, f"FAILED_{code}"))
            return

        if leg.answered:  # the phone repeats 200 OK until it sees our ACK
            if leg.ack:
                self._send_udp(leg.ack, leg.addr)
            return
        leg.answered = True
        leg.to_hdr = msg.get("to")
        target = _uri_of(msg.get("contact"))
        if re.fullmatch(r"sips?:[!-;=?-~]+", target, re.IGNORECASE):
            leg.target = target
        leg.routes = msg.all("record-route")[::-1]
        if not current:  # answered just as we gave up on it: hang it up properly
            leg.cancelled = False
            self._drop_leg(leg)
            return
        assert call.caller_leg is not None
        if call.caller_leg.req.body:
            self._ack_phone(leg, "")
        self._mark_answered(call)
        self._answer_caller(call, 200, "OK", msg.body)

    # ── Hunt-group state machine ────────────────────────────────────────────

    def _start(self, call: _Call) -> None:
        self._calls[call.call_id] = call
        self._write(self.db.log_call_start, call.call_id, call.caller, call.dialed,
                    simulated=call.simulated)
        group = self.db.get_hunt_group_by_number(call.dialed)
        if group and group.get("enabled", 1):
            call.members = [m for m in group["members"] if m["enabled"]]
            call.ring_timeout = min(120.0, max(1.0, float(group.get("ring_timeout") or 12)))
        elif not group:
            direct = self.db.get_extension(call.dialed)
            if direct:
                call.members = [direct]
        if not call.members and not group:
            call.hops = [{"hop": 1, "ext": call.dialed, "name": "", "result": "NOT_FOUND"}]
            self._finish(call, status="NOT_FOUND", code=(404, "Not Found"))
            return
        if call.origin_ext and call.origin_ext not in self._active_calls:
            self._active_calls[call.origin_ext] = call.call_id  # the calling desk is on the phone
            self._write(self.db.set_extension_status, call.origin_ext, "BUSY")
        self._ring_next(call)

    def _skip_reason(self, call: _Call, ext: str, row: dict[str, Any] | None) -> str:
        if not row or not row["enabled"]:
            return "SKIPPED_DISABLED"
        if ext == call.origin_ext:
            return "SKIPPED_CALLER"
        if ext in call.busy_override:
            return "SKIPPED_BUSY"
        holder = self._calls.get(self._active_calls.get(ext, ""))
        if holder:
            if call.simulated or not holder.simulated:
                return "SKIPPED_RINGING" if holder.state == "RINGING" else "SKIPPED_BUSY"
            if self._live_contact(ext):
                self._finish(holder, hop_result="PREEMPTED")  # a drill never blocks a real caller
                return ""
        if not call.simulated and not self._live_contact(ext):
            return "SKIPPED_NOT_REGISTERED"
        return "" if row["status"] == "IDLE" else f"SKIPPED_{row['status']}"

    def _ring_next(self, call: _Call) -> None:
        """Ring the first free desk not rung yet; desks that were busy earlier are rechecked."""
        for idx, member in enumerate(call.members, start=1):
            ext = member["ext"]
            if ext in call.tried:
                continue
            row = self.db.get_extension(ext)
            reason = self._skip_reason(call, ext, row)
            hop = {"hop": idx, "ext": ext, "name": (row or member)["name"], "result": reason}
            if reason:
                if hop not in call.hops:
                    call.hops.append(hop)
                continue
            hop["result"] = "RINGING"
            call.hops.append(hop)
            call.tried.add(ext)
            call.desk = ext
            call.state = "RINGING"
            self._active_calls[ext] = call.call_id
            if call.auto_answer:
                self._mark_answered(call)
                return
            self._write(self.db.set_extension_status, ext, "RINGING")
            self._write(self.db.update_call_log, call.call_id, status="RINGING", hops=call.hops)
            call.timer = self._after(call.ring_timeout, self._ring_timed_out, call, ext)
            contact = self._live_contact(ext)
            if not call.simulated and contact:
                self._invite_phone(call, ext, contact)
            self._emit(call)
            return

        if call.tried:
            self._finish(call, code=(480, "Temporarily Unavailable"))
        elif any(h["result"] in ("SKIPPED_BUSY", "SKIPPED_RINGING") for h in call.hops):
            self._finish(call, status="BUSY_ALL", code=(486, "Busy Here"))
        else:
            self._finish(call, code=(503, "Service Unavailable"))

    def _ring_timed_out(self, call: _Call, ext: str) -> None:
        if call.state == "RINGING" and call.desk == ext:
            self._next_desk(call, "NO_ANSWER")

    def _next_desk(self, call: _Call, result: str) -> None:
        """The ringing desk did not take the call: free it and ring the next one."""
        if call.state != "RINGING":
            return
        self._leave_desk(call, result)
        call.state = "ROUTING"
        self._ring_next(call)

    def _leave_desk(self, call: _Call, result: str) -> None:
        self._cancel(call.timer)
        call.hops[-1]["result"] = result
        ext, call.desk = call.desk, ""
        self._release(ext, call)
        leg, call.phone_leg = call.phone_leg, None
        if leg:
            self._drop_leg(leg)

    def _release(self, ext: str, call: _Call) -> None:
        """Free a desk, but only if this call is the one holding it."""
        if ext and self._active_calls.get(ext) == call.call_id:
            del self._active_calls[ext]
            self._write(self.db.set_extension_status, ext, "OFFLINE" if ext in self._lapsed else "IDLE")

    def _mark_answered(self, call: _Call) -> None:
        self._cancel(call.timer)
        call.state = "ANSWERED"
        call.hops[-1]["result"] = "ANSWERED"
        self._write(self.db.set_extension_status, call.desk, "BUSY")
        self._write(self.db.update_call_log, call.call_id, status="ANSWERED", answered_by=call.desk, hops=call.hops)
        self._emit(call)

    def _finish(self, call: _Call, *, status: str = "", code: tuple[int, str] = (480, "Temporarily Unavailable"),
                hop_result: str = "ABANDONED", ended_by: str = "") -> None:
        """The only way a call ends. Completed means it had been answered; otherwise missed."""
        if call.ended:
            return
        answered = call.state == "ANSWERED"
        if call.state == "RINGING":
            self._leave_desk(call, hop_result)
        call.state = "COMPLETED" if answered else (status or "MISSED")
        self._cancel(call.timer)
        self._calls.pop(call.call_id, None)
        self._release(call.desk, call)
        self._release(call.origin_ext, call)
        if call.phone_leg:
            self._drop_leg(call.phone_leg)
        leg = call.caller_leg
        if leg:
            if not answered:
                self._answer_caller(call, *code)
            elif ended_by != "caller":
                self._hang_up_caller(call, leg)
            self._dialogs.pop(leg.key, None)
        self._write(
            self.db.update_call_log, call.call_id,
            status="MISSED" if call.state == "NOT_FOUND" else call.state,
            answered_by=call.desk if answered else "", hops=call.hops, ended=True,
        )
        self._finished[call.call_id] = call.public()
        while len(self._finished) > MAX_FINISHED_CALLS:
            self._finished.popitem(last=False)
        self._emit(call)

    def _hang_up_caller(self, call: _Call, leg: _CallerLeg) -> None:
        self._stop_retransmit(("final", *leg.key))
        to = leg.req.get("from")
        target = _uri_of(leg.req.get("contact"))
        if not re.fullmatch(r"sips?:[!-;=?-~]+", target, re.IGNORECASE):
            target = f"sip:{call.caller}@{leg.addr[0]}:{leg.addr[1]}"
        headers = [
            ("Via", f"SIP/2.0/UDP {self._local_hostport(leg.addr)};rport;branch=z9hG4bK{secrets.token_hex(8)}"),
            ("Max-Forwards", "70"),
            *[("Route", r) for r in leg.req.all("record-route")],
            ("From", f"{leg.req.get('to')};tag={leg.local_tag}"),
            ("To", to),
            ("Call-ID", leg.req.call_id),
            ("CSeq", "1 BYE"),
        ]
        # Sent a few times rather than tracked: the dialog is already gone on our side.
        payload = _compose(f"BYE {target} SIP/2.0", headers)
        self._send_udp(payload, leg.addr)
        for delay in (self.t1, 3 * self.t1):
            self._after(delay, self._send_udp, payload, leg.addr)

    # ── Public API (used by vani/server.py) ─────────────────────────────────

    def route_incoming_call(
        self,
        caller: str,
        dialed_number: str,
        *,
        call_id: str | None = None,
        auto_answer: bool = True,
        busy_override: set[str] | None = None,
    ) -> dict[str, Any]:
        """Simulate an incoming call. No phone rings; the result carries simulated: True.

        auto_answer=False leaves the desk RINGING. After the group's ring timeout the call
        moves to the next free desk, and is logged MISSED when none is left. Repeating a
        call_id returns the state of that call and never takes a second desk.
        """
        cid = call_id or f"sim-{uuid.uuid4().hex[:12]}"
        with self._lock:
            if cid in self._calls:
                return self._calls[cid].public()
            if cid in self._finished:
                return dict(self._finished[cid])
            call = _Call(cid, caller, dialed_number, simulated=True, auto_answer=auto_answer)
            call.busy_override = set(busy_override or ())
            try:
                self._start(call)
            except Exception:
                self._finish(call)
                raise
            return call.public()

    def answer_ringing_extension(self, ext: str) -> dict[str, Any]:
        """Answer a simulated ringing call.

        On failure nothing changes and the result has "error" and "code" (404 or 409).
        """
        with self._lock:
            row = self.db.get_extension(ext)
            if not row:
                return {"ext": ext, "call_id": "", "status": "", "error": "Extension not found", "code": 404}
            call = self._calls.get(self._active_calls.get(ext, ""))
            error = ""
            if not call or call.state != "RINGING" or call.desk != ext:
                error = f"Extension {ext} is not ringing"
            elif not call.simulated:
                error = f"Pick up phone {ext} to answer this call"
            if error or not call:
                return {"ext": ext, "call_id": "", "status": row["status"], "error": error, "code": 409}
            self._mark_answered(call)
            return {"ext": ext, "call_id": call.call_id, "status": "BUSY"}

    def hangup_extension(self, ext: str) -> dict[str, Any]:
        """Hang up a desk. Rejecting a call that is still ringing passes it to the next desk.

        "call_status" tells what became of the call, "ringing_ext" where it rings now.
        """
        with self._lock:
            row = self.db.get_extension(ext)
            call = self._calls.get(self._active_calls.get(ext, ""))
            if not row and not call:
                return {"ext": ext, "call_id": "", "status": "", "error": "Extension not found", "code": 404}
            if not call:
                # Clears a stuck BUSY/RINGING, but never makes an offline phone look available.
                status = row["status"] if row else ""
                if status in ("BUSY", "RINGING"):
                    status = "OFFLINE" if ext in self._lapsed else "IDLE"
                    self.db.set_extension_status(ext, status)
                return {"ext": ext, "call_id": "", "status": status}
            if call.state == "RINGING" and call.desk == ext:
                self._next_desk(call, "REJECTED")
            else:
                self._finish(call)
            after = self.db.get_extension(ext) or {}
            view = call.public()
            return {
                "ext": ext,
                "call_id": call.call_id,
                "status": after.get("status", ""),
                "call_status": view["status"],
                "ringing_ext": view["ringing_ext"],
            }

    def hangup_call(self, call_id: str) -> bool:
        """The caller hung up: end the call by its Vani call_id. False if it is not active."""
        with self._lock:
            call = self._calls.get(call_id)
            if not call:
                return False
            self._finish(call, code=(487, "Request Terminated"), hop_result="CALLER_HUNG_UP")
            return True

    def set_extension_status(self, ext: str, status: str) -> dict[str, Any]:
        """Operator status change. Refused (code 409) while the desk has a call."""
        with self._lock:
            if ext in self._active_calls:
                return {"ext": ext, "error": f"Extension {ext} has a call. Hang up first.", "code": 409}
            if not self.db.set_extension_status(ext, status):  # ValueError for a bad status
                return {"ext": ext, "error": "Extension not found", "code": 404}
            return {"ext": ext, "status": status}

    def delete_extension(self, ext: str) -> dict[str, Any]:
        """Delete a desk and its registration. Refused (code 409) while it has a call."""
        with self._lock:
            if ext in self._active_calls:
                return {"ext": ext, "error": f"Extension {ext} has a call. Hang up first.", "code": 409}
            if not self.db.delete_extension(ext):
                return {"ext": ext, "error": "Extension not found", "code": 404}
            contact = self._contacts.pop(ext, None)
            if contact:
                self._cancel(contact.timer)
            self._lapsed.discard(ext)
            return {"deleted": ext}

    def get_active_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return [c.public() for c in self._calls.values()]
