"""Lightweight Asterisk Manager Interface (AMI) & CLI status sync for Vani."""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
from typing import Any

from vani.db import Database


def map_asterisk_state(raw_state: str) -> str:
    """Map Asterisk PJSIP/DeviceState strings to Vani statuses."""
    s = raw_state.strip().lower()
    if "unavailable" in s or "invalid" in s or "offline" in s:
        return "OFFLINE"
    if "not in use" in s or "not_inuse" in s or "avail" in s:
        return "IDLE"
    if "ring" in s:
        return "RINGING"
    if "in use" in s or "inuse" in s or "busy" in s:
        return "BUSY"
    return "OFFLINE"


def parse_pjsip_endpoints_cli(output: str) -> dict[str, str]:
    """Parse `asterisk -rx 'pjsip show endpoints'` output into {ext: VaniStatus}."""
    states: dict[str, str] = {}
    # Example line: " Endpoint:  1001/1001                                            Not in use    0 of 1"
    pattern = re.compile(
        r"^\s*Endpoint:\s+([A-Za-z0-9_-]+)(?:/\S+)?\s+(Not in use|In use|Busy|Ringing|Unavailable|Invalid)",
        re.IGNORECASE | re.MULTILINE,
    )
    for m in pattern.finditer(output):
        ep, st = m.group(1), m.group(2)
        states[ep] = map_asterisk_state(st)
    return states


class AsteriskMonitor:
    """Background monitor that syncs real Asterisk PJSIP endpoint states into Vani DB."""

    def __init__(
        self,
        db: Database,
        host: str = "127.0.0.1",
        port: int = 5038,
        username: str = "vani",
        secret: str = "",
        poll_interval: float = 2.0,
    ) -> None:
        self.db = db
        self.host = host
        self.port = port
        self.username = username
        self.secret = secret or os.environ.get("VANI_AMI_SECRET", "vani-ami-local")
        self.poll_interval = poll_interval
        self._running = False
        self._thread: threading.Thread | None = None
        self.last_sync_ok = False

    def start(self) -> None:
        if self._running or not shutil.which("asterisk"):
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True, name="vani-ami-sync")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while self._running:
            try:
                self.sync_once()
            except Exception:
                self.last_sync_ok = False
            time.sleep(self.poll_interval)

    def sync_once(self) -> dict[str, str]:
        """Fetch endpoint states from Asterisk CLI (or AMI) and update DB."""
        states: dict[str, str] = {}
        if shutil.which("asterisk"):
            res = subprocess.run(
                ["asterisk", "-rx", "pjsip show endpoints"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if res.returncode == 0:
                states = parse_pjsip_endpoints_cli(res.stdout)
                self.last_sync_ok = True
        elif self.secret:
            states = self._ami_query_endpoints()

        if states:
            for ext_row in self.db.list_extensions():
                ext = ext_row["ext"]
                if ext in states:
                    self.db.set_extension_status(ext, states[ext])
        return states

    def _ami_query_endpoints(self) -> dict[str, str]:
        """Query AMI over TCP 127.0.0.1:5038 if Asterisk CLI is unavailable."""
        states: dict[str, str] = {}
        sock = socket.create_connection((self.host, self.port), timeout=2.0)
        try:
            sock.recv(1024)  # banner
            login = (
                f"Action: Login\r\nUsername: {self.username}\r\nSecret: {self.secret}\r\n\r\n"
            )
            sock.sendall(login.encode("utf-8"))
            sock.recv(2048)
            sock.sendall(b"Action: PJSIPShowEndpoints\r\n\r\n")
            chunks = []
            sock.settimeout(0.5)
            while True:
                try:
                    data = sock.recv(4096)
                    if not data:
                        break
                    text = data.decode("utf-8", errors="replace")
                    chunks.append(text)
                    if "Event: EndpointListComplete" in text:
                        break
                except socket.timeout:
                    break
            raw = "".join(chunks)
            for block in raw.split("\r\n\r\n"):
                if "Event: EndpointList" not in block:
                    continue
                obj_m = re.search(r"ObjectName:\s*(\S+)", block)
                st_m = re.search(r"DeviceState:\s*(.+)", block)
                if obj_m and st_m:
                    states[obj_m.group(1)] = map_asterisk_state(st_m.group(1))
            sock.sendall(b"Action: Logoff\r\n\r\n")
            self.last_sync_ok = True
        finally:
            sock.close()
        return states

    def get_active_channels(self) -> list[dict[str, Any]]:
        """Return active Asterisk channels via CLI if available."""
        if not shutil.which("asterisk"):
            return []
        res = subprocess.run(
            ["asterisk", "-rx", "core show channels concise"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if res.returncode != 0:
            return []
        channels = []
        for line in res.stdout.splitlines():
            parts = line.split("!")
            if len(parts) >= 8:
                channels.append(
                    {
                        "channel": parts[0],
                        "context": parts[1],
                        "exten": parts[2],
                        "state": parts[4],
                        "caller_id": parts[7],
                    }
                )
        return channels
