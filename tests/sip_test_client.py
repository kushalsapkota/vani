#!/usr/bin/env python3
"""SIP UDP test phones and callers for the local Vani engine.

Plays both sides over real SIP packets: desk phones that register with their password and
answer (or ignore, or refuse) calls, and callers that dial an emergency number. The engine
rings registered phones only, so a caller is answered only if one of these phones answers.

    python3 tests/sip_test_client.py --port 5062 --phones 1001=PASSWORD 1002=PASSWORD
    python3 tests/sip_test_client.py --port 5062 --phones 1001=PASSWORD --silent 1001

Signalling only, no audio. Use it with the local engine, never against a live system.
"""

from __future__ import annotations

import argparse
import os
import re
import socket
import sys
import threading
import time
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vani.sip_engine import SipMessage, digest_response, extract_tag, parse_sip_message  # noqa: E402

SDP = "v=0\r\no={0} 1 1 IN IP4 127.0.0.1\r\ns={0}\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 40000 RTP/AVP 0 8\r\n"


class SipEndpoint:
    """A UDP socket with a receive thread that keeps every message it got."""

    def __init__(self, server: tuple[str, int], bind: str = "127.0.0.1") -> None:
        self.server = server
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((bind, 0))
        self.sock.settimeout(0.1)
        self.host, self.port = self.sock.getsockname()
        self.received: list[SipMessage] = []
        self._cond = threading.Condition()
        self._closed = False
        self._thread = threading.Thread(target=self._receive, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._closed = True
        self._thread.join(2)
        self.sock.close()

    def __enter__(self) -> "SipEndpoint":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _receive(self) -> None:
        while not self._closed:
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                return
            msg = parse_sip_message(data.decode("utf-8", "surrogateescape"))
            self.on_message(msg)
            with self._cond:
                self.received.append(msg)
                self._cond.notify_all()

    def on_message(self, msg: SipMessage) -> None:
        """Hook for automatic behaviour."""

    def send(self, start_line: str, headers: list[tuple[str, str]], body: str = "") -> bytes:
        lines = [start_line] + [f"{k}: {v}" for k, v in headers]
        if body:
            lines.append("Content-Type: application/sdp")
        lines.append(f"Content-Length: {len(body)}")
        data = ("\r\n".join(lines) + "\r\n\r\n" + body).encode()
        self.sock.sendto(data, self.server)
        return data

    def find(self, pattern: str, cseq: str = "") -> list[SipMessage]:
        """Messages whose start line matches, optionally with this exact CSeq."""
        with self._cond:
            return [m for m in self.received
                    if re.match(pattern, m.start_line) and (not cseq or m.get("cseq") == cseq)]

    def wait_for(self, pattern: str, cseq: str = "", timeout: float = 3.0, count: int = 1) -> SipMessage | None:
        deadline = time.monotonic() + timeout
        while True:
            found = self.find(pattern, cseq)
            if len(found) >= count:
                return found[count - 1]
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            with self._cond:
                self._cond.wait(min(left, 0.05))


class Phone(SipEndpoint):
    """A desk phone. mode: answer | ring | busy | dead (never replies)."""

    def __init__(self, server: tuple[str, int], ext: str, password: str, mode: str = "answer") -> None:
        self.ext, self.password, self.mode = ext, password, mode
        self.tag = uuid.uuid4().hex[:8]
        self.reg_call_id, self.reg_cseq = f"reg-{uuid.uuid4().hex}", 0
        self.invite: SipMessage | None = None
        super().__init__(server)

    @property
    def contact(self) -> str:
        return f"<sip:{self.ext}@{self.host}:{self.port}>"

    def _register_once(self, expires: int, auth: str, contact: str) -> SipMessage:
        self.reg_cseq += 1
        headers = [
            ("Via", f"SIP/2.0/UDP {self.host}:{self.port};rport;branch=z9hG4bK{uuid.uuid4().hex}"),
            ("From", f"<sip:{self.ext}@vani>;tag={self.tag}"),
            ("To", f"<sip:{self.ext}@vani>"),
            ("Call-ID", self.reg_call_id),
            ("CSeq", f"{self.reg_cseq} REGISTER"),
            ("Contact", contact),
            ("Expires", str(expires)),
        ]
        if auth:
            headers.append(("Authorization", auth))
        self.send("REGISTER sip:vani SIP/2.0", headers)
        resp = self.wait_for("SIP/2.0 ", f"{self.reg_cseq} REGISTER")
        if resp is None:
            raise TimeoutError(f"no reply to REGISTER {self.ext}")
        return resp

    def authorization(self, challenge: SipMessage, method: str, uri: str) -> str:
        nonce = re.search(r'nonce="([^"]+)"', challenge.get("www-authenticate")).group(1)  # type: ignore[union-attr]
        value = digest_response(self.ext, self.password, method, uri, nonce, "00000001", "c0ffee", "auth")
        return (f'Digest username="{self.ext}", realm="vani", nonce="{nonce}", uri="{uri}", '
                f'response="{value}", algorithm=MD5, qop=auth, nc=00000001, cnonce="c0ffee"')

    def register(self, expires: int = 120, contact: str = "") -> SipMessage:
        contact = contact or self.contact
        resp = self._register_once(expires, "", contact)
        if resp.start_line.startswith("SIP/2.0 401"):
            resp = self._register_once(expires, self.authorization(resp, "REGISTER", "sip:vani"), contact)
        return resp

    def reply(self, req: SipMessage, code: int, reason: str, body: str = "") -> None:
        to = req.get("to") if extract_tag(req.get("to")) else f"{req.get('to')};tag={self.tag}"
        self.send(f"SIP/2.0 {code} {reason}", [
            *[("Via", v) for v in req.all("via")], ("From", req.get("from")), ("To", to),
            ("Call-ID", req.call_id), ("CSeq", req.get("cseq")), ("Contact", self.contact)], body)

    def on_message(self, msg: SipMessage) -> None:
        method = msg.start_line.split(" ", 1)[0]
        if self.mode == "dead" or method.startswith("SIP/"):
            return
        if method == "INVITE":
            self.invite = msg
            if self.mode == "busy":
                self.reply(msg, 486, "Busy Here")
                return
            self.reply(msg, 180, "Ringing")
            if self.mode == "answer":
                self.answer()
        elif method == "CANCEL":
            self.reply(msg, 200, "OK")
            if self.invite:
                self.reply(self.invite, 487, "Request Terminated")
        elif method == "BYE":
            self.reply(msg, 200, "OK")

    def answer(self) -> None:
        assert self.invite is not None
        self.reply(self.invite, 200, "OK", SDP.format(f"phone{self.ext}"))

    def bye(self) -> None:
        assert self.invite is not None
        inv = self.invite
        self.send(f"BYE sip:vani@{self.server[0]} SIP/2.0", [
            ("Via", f"SIP/2.0/UDP {self.host}:{self.port};branch=z9hG4bK{uuid.uuid4().hex}"),
            ("From", f"{inv.get('to')};tag={self.tag}"), ("To", inv.get("from")),
            ("Call-ID", inv.call_id), ("CSeq", "7 BYE")])


class Caller(SipEndpoint):
    """Someone dialling an emergency number."""

    def __init__(self, server: tuple[str, int], number: str = "9841000001") -> None:
        super().__init__(server)
        self.number = number
        self.call_id, self.tag = uuid.uuid4().hex, uuid.uuid4().hex[:8]
        self.branch = f"z9hG4bK{uuid.uuid4().hex}"
        self.dialed = "100"

    def headers(self, method: str, cseq: int, branch: str = "", to_tag: str = "") -> list[tuple[str, str]]:
        return [
            ("Via", f"SIP/2.0/UDP {self.host}:{self.port};branch={branch or 'z9hG4bK' + uuid.uuid4().hex}"),
            ("From", f"<sip:{self.number}@caller>;tag={self.tag}"),
            ("To", f"<sip:{self.dialed}@vani>" + (f";tag={to_tag}" if to_tag else "")),
            ("Call-ID", self.call_id),
            ("CSeq", f"{cseq} {method}"),
            ("Contact", f"<sip:{self.number}@{self.host}:{self.port}>"),
        ]

    def invite(self, dialed: str = "100", body: str | None = None) -> bytes:
        self.dialed = dialed
        return self.send(f"INVITE sip:{dialed}@vani SIP/2.0", self.headers("INVITE", 1, self.branch),
                         SDP.format("caller") if body is None else body)

    def final(self, timeout: float = 3.0) -> SipMessage | None:
        return self.wait_for(r"SIP/2\.0 [2-6]", "1 INVITE", timeout)

    def ack(self, final: SipMessage, body: str = "") -> None:
        ok = final.start_line.startswith("SIP/2.0 2")
        self.send(f"ACK sip:{self.dialed}@vani SIP/2.0",
                  self.headers("ACK", 1, "" if ok else self.branch, extract_tag(final.get("to"))), body)

    def cancel(self) -> None:
        self.send(f"CANCEL sip:{self.dialed}@vani SIP/2.0", self.headers("CANCEL", 1, self.branch))

    def bye(self, to_tag: str) -> None:
        self.send(f"BYE sip:{self.dialed}@vani SIP/2.0", self.headers("BYE", 2, to_tag=to_tag))


def main() -> int:
    parser = argparse.ArgumentParser(description="Test the local Vani SIP engine with software phones")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5062)
    parser.add_argument("--dial", default="100")
    parser.add_argument("--calls", type=int, default=4, help="simultaneous calls to place")
    parser.add_argument("--wait", type=float, default=60.0, help="seconds to wait for each call's outcome")
    parser.add_argument("--phones", nargs="*", default=[], metavar="EXT=PASSWORD",
                        help="desk phones to play; none shows what a caller gets with no phone registered")
    parser.add_argument("--silent", nargs="*", default=[], metavar="EXT", help="phones that ring but never answer")
    args = parser.parse_args()

    server = (args.host, args.port)
    phones: list[Phone] = []
    callers: list[tuple[Caller, SipMessage | None]] = []
    failed = False
    try:
        for item in args.phones:
            ext, _, password = item.partition("=")
            phone = Phone(server, ext, password, "ring" if ext in args.silent else "answer")
            phones.append(phone)
            result = phone.register().start_line
            failed |= not result.startswith("SIP/2.0 200")
            print(f"REGISTER {ext}: {result}")
        for idx in range(1, args.calls + 1):
            caller = Caller(server, f"98410000{idx:02d}")
            caller.invite(args.dial)
            callers.append((caller, None))
        for idx, (caller, _) in enumerate(callers, start=1):
            final = caller.final(args.wait)
            callers[idx - 1] = (caller, final)
            if final:
                caller.ack(final)
            by = re.search(r"s=phone(\S+)", final.body) if final else None
            print(f"CALL #{idx} -> {args.dial}: {final.start_line if final else 'no final answer'}"
                  + (f" (answered by {by.group(1)})" if by else ""))
            failed |= final is None
        for idx, (caller, final) in enumerate(callers, start=1):
            if final and final.start_line.startswith("SIP/2.0 200"):
                caller.bye(extract_tag(final.get("to")))
                bye = caller.wait_for("SIP/2.0 ", "2 BYE")
                print(f"BYE #{idx}: {bye.start_line if bye else 'no reply'}")
                failed |= bye is None
    except TimeoutError as exc:
        print(f"Failed: {exc}. Is the local engine running on {args.host}:{args.port}?")
        return 1
    finally:
        for phone in phones:
            try:
                phone.register(expires=0)
            except TimeoutError:
                pass
        for endpoint in [*phones, *[c for c, _ in callers]]:
            endpoint.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
