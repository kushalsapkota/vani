#!/usr/bin/env python3
"""Standalone SIP UDP test client for Vani.

Registers Phone 1 (1001), Phone 2 (1002), Phone 3 (1003) and sends 3 simultaneous
SIP INVITEs to emergency number 100 to demonstrate sequential failover.
"""

from __future__ import annotations

import argparse
import socket
import uuid


def send_sip(host: str, port: int, msg: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(3.0)
    try:
        sock.sendto(msg.encode("utf-8"), (host, port))
        resp, _ = sock.recvfrom(4096)
        text = resp.decode("utf-8", errors="replace")
        if text.startswith("SIP/2.0 100"):
            resp2, _ = sock.recvfrom(4096)
            text = resp2.decode("utf-8", errors="replace")
        return text.splitlines()[0]
    finally:
        sock.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Test Vani SIP Hunt Group over UDP")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5062)
    args = parser.parse_args()

    for ext in ("1001", "1002", "1003"):
        reg = (
            f"REGISTER sip:{args.host}:{args.port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5090;branch=z9hG4bK-{ext}\r\n"
            f"From: <sip:{ext}@{args.host}>;tag=reg-{ext}\r\n"
            f"To: <sip:{ext}@{args.host}>\r\n"
            f"Call-ID: reg-{ext}\r\n"
            f"CSeq: 1 REGISTER\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        print(f"REGISTER {ext}: {send_sip(args.host, args.port, reg)}")

    call_ids = []
    for idx in range(1, 5):
        cid = f"test-{uuid.uuid4().hex[:8]}"
        call_ids.append(cid)
        inv = (
            f"INVITE sip:100@{args.host}:{args.port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5090;branch=z9hG4bK-call{idx}\r\n"
            f"From: <sip:98410000{idx}@{args.host}>;tag=c{idx}\r\n"
            f"To: <sip:100@{args.host}>\r\n"
            f"Call-ID: {cid}\r\n"
            f"CSeq: 1 INVITE\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        print(f"INVITE #{idx} -> 100: {send_sip(args.host, args.port, inv)}")

    for idx, cid in enumerate(call_ids, start=1):
        bye = (
            f"BYE sip:100@{args.host}:{args.port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5090;branch=z9hG4bK-bye{idx}\r\n"
            f"From: <sip:98410000{idx}@{args.host}>;tag=c{idx}\r\n"
            f"To: <sip:100@{args.host}>\r\n"
            f"Call-ID: {cid}\r\n"
            f"CSeq: 2 BYE\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        print(f"BYE #{idx}: {send_sip(args.host, args.port, bye)}")


if __name__ == "__main__":
    main()
