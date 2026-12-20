"""Pure-Python SIP UDP Engine & Sequential Hunt-Group Router for Vani.

Used for:
1. Local testing & simulation without physical IP phones or Asterisk installed.
2. Real UDP SIP REGISTER / INVITE / BYE / OPTIONS handling for softphones/IP phones
   when Asterisk is not running.
"""

from __future__ import annotations

import re
import socket
import threading
import time
import uuid
from typing import Any

from vani.db import Database


def parse_sip_message(raw: str) -> dict[str, Any]:
    """Parse a SIP request or response into start_line, headers, and body."""
    parts = raw.split("\r\n\r\n", 1)
    head = parts[0]
    body = parts[1] if len(parts) > 1 else ""
    lines = [ln for ln in head.split("\r\n") if ln]
    if not lines:
        return {"start_line": "", "headers": {}, "body": body}

    start_line = lines[0]
    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return {"start_line": start_line, "headers": headers, "body": body}


def extract_sip_user(header_val: str) -> str:
    """Extract user part from a SIP URI like '<sip:1001@127.0.0.1:5060>;tag=...'."""
    m = re.search(r"sip:([^@>;:\s]+)", header_val, re.IGNORECASE)
    return m.group(1) if m else ""


def build_sip_response(
    status_code: int,
    reason: str,
    req_headers: dict[str, str],
    body: str = "",
    extra_headers: dict[str, str] | None = None,
) -> bytes:
    """Build a minimal RFC 3261 SIP response preserving Via, From, To, Call-ID, CSeq."""
    lines = [f"SIP/2.0 {status_code} {reason}"]
    for h in ("via", "from", "to", "call-id", "cseq"):
        if h in req_headers:
            title = "Call-ID" if h == "call-id" else "CSeq" if h == "cseq" else h.title()
            val = req_headers[h]
            if h == "to" and "tag=" not in val.lower() and status_code >= 200:
                val = f"{val};tag=vani-{uuid.uuid4().hex[:8]}"
            lines.append(f"{title}: {val}")
    lines.append("Server: Vani-PBX/1.0")
    if extra_headers:
        for k, v in extra_headers.items():
            lines.append(f"{k}: {v}")
    lines.append(f"Content-Length: {len(body.encode('utf-8'))}")
    if body:
        lines.append("Content-Type: application/sdp")
    lines.append("")
    lines.append(body)
    return "\r\n".join(lines).encode("utf-8")


class HuntGroupRouter:
    """Sequential Hunt-Group router & local SIP server."""

    def __init__(self, db: Database, sip_port: int = 0) -> None:
        self.db = db
        self.sip_port = sip_port
        self._lock = threading.RLock()
        # ext -> (ip, port) for real UDP SIP-registered endpoints
        self._contacts: dict[str, tuple[str, int]] = {}
        # ext -> active call_id
        self._active_calls: dict[str, str] = {}
        # call_id -> {caller, dialed_number, answered_by, hops, caller_addr, req_headers}
        self._calls: dict[str, dict[str, Any]] = {}
        self._sock: socket.socket | None = None
        self._running = False
        self._thread: threading.Thread | None = None

    def start_sip_listener(self, host: str = "0.0.0.0", port: int = 5062) -> int:
        """Start UDP SIP listener on the given host/port. Returns bound port."""
        if self._running:
            return self.sip_port
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.settimeout(0.5)
        self._sock = sock
        self.sip_port = sock.getsockname()[1]
        self._running = True
        self._thread = threading.Thread(target=self._serve_udp, daemon=True, name="vani-sip")
        self._thread.start()
        return self.sip_port

    def stop_sip_listener(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _serve_udp(self) -> None:
        assert self._sock is not None
        while self._running:
            try:
                data, addr = self._sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                raw = data.decode("utf-8", errors="replace")
                self._handle_sip_packet(raw, addr)
            except Exception:
                # Keep UDP loop resilient against malformed packets
                continue

    def _send_udp(self, payload: bytes, addr: tuple[str, int]) -> None:
        if self._sock:
            self._sock.sendto(payload, addr)

    def _handle_sip_packet(self, raw: str, addr: tuple[str, int]) -> None:
        msg = parse_sip_message(raw)
        start = msg["start_line"]
        headers = msg["headers"]
        if not start or start.startswith("SIP/2.0"):
            return

        parts = start.split(" ", 2)
        if len(parts) < 2:
            return
        method, req_uri = parts[0].upper(), parts[1]

        if method == "REGISTER":
            ext = extract_sip_user(headers.get("from", ""))
            row = self.db.get_extension(ext)
            if not row or not row["enabled"]:
                self._send_udp(build_sip_response(404, "Not Found", headers), addr)
                return
            with self._lock:
                self._contacts[ext] = addr
            if row["status"] == "OFFLINE":
                self.db.set_extension_status(ext, "IDLE", f"{addr[0]}:{addr[1]}")
            else:
                self.db.set_extension_status(ext, row["status"], f"{addr[0]}:{addr[1]}")
            self._send_udp(
                build_sip_response(
                    200,
                    "OK",
                    headers,
                    extra_headers={"Contact": f"<sip:{ext}@{addr[0]}:{addr[1]}>", "Expires": "300"},
                ),
                addr,
            )
            return

        if method == "OPTIONS":
            self._send_udp(build_sip_response(200, "OK", headers), addr)
            return

        if method == "INVITE":
            caller = extract_sip_user(headers.get("from", "")) or "unknown"
            dialed = extract_sip_user(req_uri) or extract_sip_user(headers.get("to", ""))
            call_id = headers.get("call-id", f"sip-{uuid.uuid4().hex[:10]}")
            self._send_udp(build_sip_response(100, "Trying", headers), addr)
            result = self.route_incoming_call(
                caller=caller,
                dialed_number=dialed,
                call_id=call_id,
                auto_answer=True,
            )
            if result["status"] == "ANSWERED":
                sdp = (
                    "v=0\r\no=vani 1 1 IN IP4 127.0.0.1\r\ns=Vani Emergency\r\n"
                    "c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 10000 RTP/AVP 0 8\r\n"
                )
                self._send_udp(build_sip_response(200, "OK", headers, body=sdp), addr)
            else:
                self._send_udp(build_sip_response(486, "Busy Here", headers), addr)
            return

        if method == "BYE":
            call_id = headers.get("call-id", "")
            self.hangup_call(call_id)
            self._send_udp(build_sip_response(200, "OK", headers), addr)
            return

        if method == "ACK":
            return

        self._send_udp(build_sip_response(405, "Method Not Allowed", headers), addr)

    # ── Core Sequential Hunt-Group Logic ────────────────────────────────────

    def route_incoming_call(
        self,
        caller: str,
        dialed_number: str,
        *,
        call_id: str | None = None,
        auto_answer: bool = True,
        busy_override: set[str] | None = None,
    ) -> dict[str, Any]:
        """Route an incoming call sequentially through Phone 1 -> Phone 2 -> Phone 3.

        If Phone 1 is BUSY / RINGING / OFFLINE, immediately skips to Phone 2, and so on.
        """
        cid = call_id or f"call-{uuid.uuid4().hex[:10]}"
        busy_override = busy_override or set()

        with self._lock:
            self.db.log_call_start(cid, caller, dialed_number)
            grp = self.db.get_hunt_group_by_number(dialed_number)

            # Support direct extension dialing too (e.g., 1001)
            if not grp:
                direct = self.db.get_extension(dialed_number)
                if not direct:
                    hops = [{"ext": dialed_number, "result": "NOT_FOUND"}]
                    self.db.update_call_log(cid, status="MISSED", hops=hops, ended=True)
                    return {
                        "call_id": cid,
                        "caller": caller,
                        "dialed_number": dialed_number,
                        "status": "NOT_FOUND",
                        "answered_by": "",
                        "hops": hops,
                    }
                candidates = [direct]
            else:
                candidates = [m for m in grp["members"] if m["enabled"]]

            hops: list[dict[str, Any]] = []
            answered_by = ""

            for idx, member in enumerate(candidates, start=1):
                ext = member["ext"]
                current = self.db.get_extension(ext)
                if not current or not current["enabled"]:
                    hops.append({"hop": idx, "ext": ext, "name": member["name"], "result": "SKIPPED_DISABLED"})
                    continue

                if ext in busy_override or current["status"] in ("BUSY", "RINGING"):
                    hops.append(
                        {
                            "hop": idx,
                            "ext": ext,
                            "name": current["name"],
                            "result": f"SKIPPED_{current['status']}",
                        }
                    )
                    continue

                if current["status"] == "OFFLINE":
                    hops.append(
                        {
                            "hop": idx,
                            "ext": ext,
                            "name": current["name"],
                            "result": "SKIPPED_OFFLINE",
                        }
                    )
                    continue

                # Phone is IDLE -> ring it
                if auto_answer:
                    self.db.set_extension_status(ext, "BUSY")
                    self._active_calls[ext] = cid
                    answered_by = ext
                    hops.append(
                        {
                            "hop": idx,
                            "ext": ext,
                            "name": current["name"],
                            "result": "ANSWERED",
                        }
                    )
                    break
                else:
                    # Ringing without auto-answer (manual answer in UI)
                    self.db.set_extension_status(ext, "RINGING")
                    self._active_calls[ext] = cid
                    answered_by = ext
                    hops.append(
                        {
                            "hop": idx,
                            "ext": ext,
                            "name": current["name"],
                            "result": "RINGING",
                        }
                    )
                    break

            if answered_by:
                final_status = "ANSWERED" if auto_answer else "RINGING"
                self._calls[cid] = {
                    "call_id": cid,
                    "caller": caller,
                    "dialed_number": dialed_number,
                    "answered_by": answered_by,
                    "hops": hops,
                    "started_at": int(time.time()),
                }
                self.db.update_call_log(
                    cid, status=final_status, answered_by=answered_by, hops=hops, ended=False
                )
            else:
                final_status = "BUSY_ALL"
                self.db.update_call_log(
                    cid, status="BUSY_ALL", answered_by="", hops=hops, ended=True
                )

            return {
                "call_id": cid,
                "caller": caller,
                "dialed_number": dialed_number,
                "status": final_status,
                "answered_by": answered_by,
                "hops": hops,
            }

    def answer_ringing_extension(self, ext: str) -> dict[str, Any]:
        """Answer a phone currently in RINGING state."""
        with self._lock:
            cid = self._active_calls.get(ext, "")
            self.db.set_extension_status(ext, "BUSY")
            if cid and cid in self._calls:
                self.db.update_call_log(
                    cid, status="ANSWERED", answered_by=ext, hops=self._calls[cid]["hops"], ended=False
                )
            return {"ext": ext, "call_id": cid, "status": "BUSY"}

    def hangup_extension(self, ext: str) -> dict[str, Any]:
        """Hang up any active call on an extension and return it to IDLE."""
        with self._lock:
            cid = self._active_calls.pop(ext, "")
            self.db.set_extension_status(ext, "IDLE")
            if cid and cid in self._calls:
                info = self._calls.pop(cid)
                self.db.update_call_log(
                    cid,
                    status="COMPLETED",
                    answered_by=info.get("answered_by", ext),
                    hops=info.get("hops", []),
                    ended=True,
                )
            return {"ext": ext, "call_id": cid, "status": "IDLE"}

    def hangup_call(self, call_id: str) -> bool:
        """Hang up by call_id."""
        with self._lock:
            info = self._calls.pop(call_id, None)
            if not info:
                return False
            ext = info.get("answered_by", "")
            if ext:
                self._active_calls.pop(ext, None)
                self.db.set_extension_status(ext, "IDLE")
            self.db.update_call_log(
                call_id,
                status="COMPLETED",
                answered_by=ext,
                hops=info.get("hops", []),
                ended=True,
            )
            return True

    def get_active_calls(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._calls.values())
