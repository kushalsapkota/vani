"""Live monitoring of Asterisk for Vani.

A single background thread keeps a persistent Asterisk Manager Interface (AMI)
connection, follows its events and regularly re-reads the full state, so that a
missed or damaged event is corrected. While AMI is unreachable the Asterisk
command line is polled instead when the binary is present.

Freshness is explicit: ``last_sync_ok`` is only true while data is arriving from
Asterisk, and desks are written as OFFLINE once their state can not be known.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from typing import Any, Callable

from vani.db import Database

log = logging.getLogger("vani.ami")

MAX_MESSAGE_BYTES = 1024 * 1024
WEB_SUFFIX = "-web"
_STATUS_RANK = {"OFFLINE": 0, "IDLE": 1, "BUSY": 2, "RINGING": 3}
_CHANNEL_RE = re.compile(r"^PJSIP/(.+)-[0-9a-fA-F]+$")
_HUNT_CONTEXT_RE = re.compile(r"^hunt-(\d+)$")
_DIALABLE_RE = re.compile(r"^[+*#]?[0-9*#]+$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


# ── Parsing helpers ─────────────────────────────────────────────────────────


def map_asterisk_state(raw_state: str) -> str:
    """Map Asterisk PJSIP/DeviceState strings to Vani statuses."""
    s = raw_state.strip().lower().replace("_", " ")
    if "unavailable" in s or "invalid" in s or "offline" in s:
        return "OFFLINE"
    if "not in use" in s or "not inuse" in s or s in {"avail", "available"}:
        return "IDLE"
    if "ring" in s:  # includes "Ring+Inuse": a call is demanding attention
        return "RINGING"
    if "in use" in s or "inuse" in s or "busy" in s or "hold" in s:
        return "BUSY"
    return "OFFLINE"


def parse_pjsip_endpoints_cli(output: str) -> dict[str, str]:
    """Parse `asterisk -rx 'pjsip show endpoints'` output into {endpoint: VaniStatus}."""
    # Example line: " Endpoint:  1001/1001      Not in use    0 of 1"
    pattern = re.compile(
        r"^\s*Endpoint:\s+([A-Za-z0-9_-]+)(?:/\S+)?\s+(\S.*?)\s+\d+ of (?:\d+|inf)\s*$",
        re.IGNORECASE | re.MULTILINE,
    )
    return {m.group(1): map_asterisk_state(m.group(2)) for m in pattern.finditer(output)}


def merge_device_states(states: dict[str, str]) -> dict[str, str]:
    """Combine the desk phone (EXT) and softphone (EXT-web) into one status per desk."""
    merged: dict[str, str] = {}
    for endpoint, status in states.items():
        ext = endpoint.removesuffix(WEB_SUFFIX)
        merged[ext] = max(merged.get(ext, "OFFLINE"), status, key=_STATUS_RANK.__getitem__)
    return merged


def endpoint_of(channel: str) -> str:
    """'PJSIP/1001-web-0000002a' -> '1001-web'; '' when it is not a PJSIP channel."""
    m = _CHANNEL_RE.match(channel)
    return m.group(1) if m else ""


def desk_of(channel: str) -> str:
    """Extension that owns a channel, or '' for trunks, Local channels and others."""
    endpoint = endpoint_of(channel)
    return "" if endpoint.startswith("trunk-") else endpoint.removesuffix(WEB_SUFFIX)


def _clean(value: str) -> str:
    value = _CONTROL_RE.sub("", value).strip()[:80]
    return "" if value.lower() in {"<unknown>", "<null>", "(null)"} else value


def _parse_duration(value: str) -> int | None:
    """Seconds from 'HH:MM:SS' or a plain number."""
    try:
        total = 0
        for part in value.strip().split(":"):
            total = total * 60 + int(part)
        return total if total >= 0 else None
    except ValueError:
        return None


# ── AMI transport ───────────────────────────────────────────────────────────


class AmiError(Exception):
    """The AMI connection or its data can not be trusted; reconnect."""


class AmiAuthError(AmiError):
    """Asterisk refused the manager login."""


class AmiConnection:
    """Minimal AMI socket: login, send actions, read framed messages."""

    def __init__(self, host: str, port: int, timeout: float = 3.0) -> None:
        self._buf = b""
        self.malformed = 0
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._timeout = timeout

    def close(self) -> None:
        # shutdown() wakes a reader that is blocked in another thread
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self._sock.close()

    def login(self, username: str, secret: str) -> list[dict[str, str]]:
        """Authenticate. Returns messages that arrived together with the reply."""
        deadline = time.monotonic() + self._timeout
        while b"\n" not in self._buf:
            self._fill_before(deadline)
        banner, self._buf = self._buf.split(b"\n", 1)
        if not banner.startswith(b"Asterisk Call Manager"):
            raise AmiError("The configured manager port is not an Asterisk manager")
        self.send("Login", ActionID="vani-login", Username=username, Secret=secret, Events="on")
        early: list[dict[str, str]] = []
        while True:
            messages = self._take_messages()
            for i, msg in enumerate(messages):
                if "Response" not in msg:
                    early.append(msg)
                elif msg["Response"].lower() == "success":
                    return early + messages[i + 1 :]
                else:
                    raise AmiAuthError(
                        "Asterisk refused the manager login; check VANI_AMI_SECRET"
                    )
            self._fill_before(deadline)

    def send(self, action: str, **fields: str) -> None:
        lines = [f"Action: {action}"] + [f"{k}: {v}" for k, v in fields.items()]
        if any("\r" in line or "\n" in line for line in lines):
            raise ValueError("AMI values must not contain line breaks")
        self._sock.settimeout(self._timeout)
        self._sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))

    def read(self, timeout: float) -> list[dict[str, str]]:
        """Messages received within timeout, possibly none. Raises when disconnected."""
        if self._fill(timeout):
            return self._take_messages()
        return []

    def _fill_before(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._fill(remaining):
            raise AmiError("Asterisk manager did not answer in time")

    def _fill(self, timeout: float) -> bool:
        try:
            self._sock.settimeout(timeout)
            data = self._sock.recv(65536)
        except TimeoutError:
            return False
        except OSError as exc:
            raise AmiError(f"Asterisk manager connection failed: {exc}") from exc
        if not data:
            raise AmiError("Asterisk closed the manager connection")
        self._buf += data
        return True

    def _take_messages(self) -> list[dict[str, str]]:
        *blocks, self._buf = self._buf.split(b"\r\n\r\n")
        if len(self._buf) > MAX_MESSAGE_BYTES:
            raise AmiError("Asterisk manager sent an oversized message")
        messages = []
        for block in blocks:
            msg: dict[str, str] = {}
            damaged = False
            for line in block.decode("utf-8", errors="replace").split("\r\n"):
                if not line:
                    continue
                key, sep, value = line.partition(":")
                if sep and key and " " not in key:
                    msg.setdefault(key, value.strip())
                else:
                    damaged = True
            if damaged or not ("Event" in msg or "Response" in msg):
                self.malformed += 1
            if "Event" in msg or "Response" in msg:
                messages.append(msg)
        return messages


class _Resync:
    """Collects one full listing of endpoints and channels."""

    def __init__(self, number: int, deadline: float) -> None:
        self.endpoints_id = f"vani-{number}-endpoints"
        self.channels_id = f"vani-{number}-channels"
        self.pending = {self.endpoints_id, self.channels_id}
        self.rows: dict[str, list[dict[str, str]]] = {i: [] for i in self.pending}
        self.deadline = deadline
        # Changed by live events while the listing ran: the event wins.
        self.touched_channels: set[str] = set()
        self.touched_devices: set[str] = set()

    def feed(self, msg: dict[str, str]) -> bool:
        """Consume a message that belongs to this listing."""
        action_id = msg.get("ActionID", "")
        if action_id not in self.rows:
            return False
        if "Response" in msg:
            if msg["Response"].lower() != "success":
                raise AmiError(
                    f"Asterisk could not list its state: {_clean(msg.get('Message', 'error'))}"
                )
            return True
        event = msg["Event"]
        if event in ("EndpointListComplete", "CoreShowChannelsComplete"):
            expected = msg.get("ListItems", "")
            if expected.isdigit() and int(expected) != len(self.rows[action_id]):
                raise AmiError("Asterisk state listing arrived incomplete")
            self.pending.discard(action_id)
        elif event in ("EndpointList", "CoreShowChannel"):
            needed = ("ObjectName", "DeviceState") if event == "EndpointList" else ("Uniqueid", "Channel")
            if not all(msg.get(k) for k in needed):
                raise AmiError("Asterisk state listing contained a damaged entry")
            self.rows[action_id].append(msg)
        return True


# ── Monitor ─────────────────────────────────────────────────────────────────

ChangeCallback = Callable[[str, dict[str, Any]], Any]
CliRunner = Callable[[str], str]


def _run_asterisk_cli(command: str) -> str:
    res = subprocess.run(
        ["asterisk", "-rx", command],
        capture_output=True,
        text=True,
        errors="replace",
        timeout=3,
        check=False,
    )
    if res.returncode != 0:
        raise AmiError("Asterisk is not running or its command line did not answer")
    return res.stdout


class AsteriskMonitor:
    """Follows desk states and live calls and mirrors desk states into the DB.

    ``on_change(type, data)`` has the signature of ``EventHub.publish`` and runs on
    the monitor thread:

    - ``"status"``: ``{"synced", "mode", "error", "extensions": {ext: status}}`` where
      extensions holds only the desks whose status changed.
    - ``"call"``: ``{"action": "started"|"updated"|"ended", "call": {...}}``.
    """

    def __init__(
        self,
        db: Database,
        host: str | None = None,
        port: int | None = None,
        username: str = "vani",
        secret: str = "",
        poll_interval: float = 2.0,
        on_change: ChangeCallback | None = None,
        cli_runner: CliRunner | None = None,
        resync_interval: float = 30.0,
        ping_interval: float = 3.0,
        reply_timeout: float = 3.0,
        stale_after: float = 6.0,
        max_backoff: float = 5.0,
    ) -> None:
        self.db = db
        self.host = host or os.environ.get("VANI_AMI_HOST") or "127.0.0.1"
        self.port = port or int(os.environ.get("VANI_AMI_PORT") or 5038)
        self.username = username
        self.secret = secret or os.environ.get("VANI_AMI_SECRET") or "vani-ami-local"
        self.poll_interval = poll_interval
        self.on_change = on_change
        self.resync_interval = resync_interval
        self.ping_interval = ping_interval
        self.reply_timeout = reply_timeout
        self.stale_after = stale_after
        self.max_backoff = max_backoff

        has_binary = shutil.which("asterisk") is not None
        self._cli = cli_runner or (_run_asterisk_cli if has_binary else None)
        # Without Asterisk (simulator mode) desk states belong to the simulator.
        self.enabled = bool(
            has_binary or host or cli_runner or os.environ.get("VANI_AMI_HOST")
        )

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: AmiConnection | None = None

        # Everything below is guarded by _lock
        self._synced = False
        self._db_ok = True
        self._mode = "off"
        self._error = ""
        self._last_ok = time.monotonic()
        self._last_sync_at: int | None = None
        self._devices: dict[str, str] = {}
        self._channels: dict[str, dict[str, Any]] = {}
        self._call_meta: dict[str, dict[str, Any]] = {}
        self._hung_up: deque[str] = deque(maxlen=500)

        # Monitor thread only
        self._resync: _Resync | None = None
        self._resync_no = 0
        self._resync_wanted = threading.Event()
        self._resync_started = 0.0
        self._last_reconcile = 0.0
        self._desks_dirty = False
        self._published_calls: dict[str, dict[str, Any]] = {}
        self._published_state: tuple[bool, str, str] | None = None
        self._changed_desks: dict[str, str] = {}

    # ── Public API ──────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread or not self.enabled:
            return
        self._stop.clear()
        with self._lock:
            self._mode = "connecting"
            self._last_ok = time.monotonic()  # grace period before desks go OFFLINE
        self._thread = threading.Thread(target=self._loop, daemon=True, name="vani-ami-sync")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        conn = self._conn
        if conn:
            conn.close()
        if self._thread:
            self._thread.join(timeout=8.0)
            self._thread = None
        with self._lock:
            self._synced = False

    @property
    def last_sync_ok(self) -> bool:
        """True only while live data is arriving and reaching the DB."""
        with self._lock:
            max_age = max(self.ping_interval + self.reply_timeout, 2 * self.poll_interval) + 2.0
            return self._synced and self._db_ok and time.monotonic() - self._last_ok <= max_age

    def request_resync(self) -> None:
        """Ask for a full re-read soon, for example after the PBX config was reloaded."""
        self._resync_wanted.set()

    def get_active_channels(self) -> list[dict[str, Any]]:
        """Live channels from memory (never blocks on Asterisk); [] when not in sync."""
        with self._lock:
            if not self.last_sync_ok:
                return []
            return [
                {
                    "channel": ch["channel"],
                    "context": ch["context"],
                    "exten": ch["exten"],
                    "state": ch["state"],
                    "caller_id": ch["caller"],
                    "uniqueid": uid,
                    "linkedid": ch["linkedid"],
                    "bridge_id": ch["bridge"],
                    "ext": desk_of(ch["channel"]),
                    "peer_channels": [self._channels[p]["channel"] for p in self._peers(uid)],
                }
                for uid, ch in self._channels.items()
            ]

    def get_live_calls(self) -> list[dict[str, Any]]:
        """Current calls, longest waiting first; [] when not in sync."""
        with self._lock:
            return self._timed_calls() if self.last_sync_ok else []

    def snapshot(self) -> dict[str, Any]:
        """Consistent view of sync health, desks and calls.

        While out of sync every desk is UNKNOWN. The last known calls stay listed
        with ``stale: true`` for ``stale_after`` seconds and are then dropped.
        """
        with self._lock:
            synced = self.last_sync_ok
            age = time.monotonic() - self._last_ok
            calls = self._timed_calls() if synced or age <= self.stale_after else []
            for call in calls:
                call["stale"] = not synced
            desks: dict[str, dict[str, Any]] = {}
            for ext, status in merge_device_states(self._devices).items():
                if ext.startswith("trunk-"):
                    continue
                desks[ext] = {
                    "status": status if synced else "UNKNOWN",
                    "phone": self._devices.get(ext, "OFFLINE") if synced else "UNKNOWN",
                    "softphone": self._devices.get(ext + WEB_SUFFIX, "OFFLINE") if synced else "UNKNOWN",
                    "call_id": "",
                    "peer": "",
                }
            for call in calls:
                for ext, peer in call["desk_peers"].items():
                    if ext in desks:
                        desks[ext].update(call_id=call["call_id"], peer=peer)
            return {
                "synced": synced,
                "mode": self._mode,
                "error": self._error,
                "last_sync_at": self._last_sync_at,
                "age_sec": int(age) if self._last_sync_at is not None else None,
                "desks": desks,
                "calls": calls,
                "waiting": sum(
                    c["kind"] == "inbound" and c["state"] != "TALKING" for c in calls
                ),
            }

    # ── Monitor thread ──────────────────────────────────────────────────

    def _loop(self) -> None:
        failures = 0
        while not self._stop.is_set():
            established = False
            auth_failed = False
            try:
                self._session()
            except Exception as exc:  # the monitor must survive anything
                if self._stop.is_set():
                    break
                if not isinstance(exc, (AmiError, OSError)):
                    log.exception("Unexpected error while monitoring Asterisk")
                auth_failed = isinstance(exc, AmiAuthError)
                with self._lock:
                    established = self._mode == "ami" and self._synced
                    if established:
                        self._synced = False
                    self._error = (
                        str(exc)
                        if isinstance(exc, AmiError)
                        else f"Asterisk manager is unreachable: {exc}"
                    )
            failures = 1 if established else failures + 1
            delay = min(0.25 * 2 ** min(failures, 10), self.max_backoff)
            if auth_failed:
                delay = max(delay, self.max_backoff)
            # After a first drop reconnecting is quicker than the command line.
            self._wait_disconnected(delay, use_cli=failures > 1 or auth_failed)

    def _session(self) -> None:
        conn = AmiConnection(self.host, self.port, self.reply_timeout)
        self._conn = conn
        self._resync = None
        try:
            messages = conn.login(self.username, self.secret)
            self._begin_resync(conn)
            last_rx = last_ping = time.monotonic()
            next_resync = last_rx + self.resync_interval
            malformed = 0
            live = False
            while not self._stop.is_set():
                now = time.monotonic()
                if messages:
                    last_rx = now
                for msg in messages:
                    if self._handle(msg):
                        live = True
                if conn.malformed != malformed:
                    malformed = conn.malformed
                    self._resync_wanted.set()
                if live and messages:
                    self._mark_ok("ami")
                self._housekeeping()

                if self._resync and now > self._resync.deadline:
                    raise AmiError("Asterisk did not finish listing its state in time")
                if now - last_rx > self.ping_interval + self.reply_timeout:
                    raise AmiError("Asterisk manager stopped answering")
                if self._resync is None:
                    if self._resync_wanted.is_set():
                        # At most one extra listing per second, however noisy the events
                        next_resync = min(next_resync, self._resync_started + 1.0)
                    if now >= next_resync:
                        self._begin_resync(conn)
                        next_resync = now + self.resync_interval
                if now - max(last_rx, last_ping) >= self.ping_interval:
                    conn.send("Ping", ActionID="vani-ping")
                    last_ping = now
                messages = conn.read(0.2)
        finally:
            self._conn = None
            conn.close()

    def _wait_disconnected(self, delay: float, use_cli: bool) -> None:
        deadline = time.monotonic() + delay
        while not self._stop.is_set():
            if use_cli and self._cli:
                self._poll_cli()
            self._housekeeping()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop.wait(min(remaining, self.poll_interval))

    def _housekeeping(self) -> None:
        now = time.monotonic()
        with self._lock:
            synced = self._synced
            expired = not synced and now - self._last_ok > self.stale_after
        if synced or expired:
            if self._desks_dirty or now - self._last_reconcile >= self.poll_interval:
                self._last_reconcile = now
                self._write_desks(offline=expired)
        self._publish()

    def _mark_ok(self, mode: str) -> None:
        with self._lock:
            self._synced = True
            self._mode = mode
            self._last_ok = time.monotonic()
            self._last_sync_at = int(time.time())
            if mode == "ami":
                self._error = ""

    def _begin_resync(self, conn: AmiConnection) -> None:
        self._resync_wanted.clear()
        self._resync_no += 1
        self._resync_started = time.monotonic()
        self._resync = _Resync(
            self._resync_no, self._resync_started + max(self.reply_timeout, 1.0) * 2
        )
        conn.send("PJSIPShowEndpoints", ActionID=self._resync.endpoints_id)
        conn.send("CoreShowChannels", ActionID=self._resync.channels_id)

    def _handle(self, msg: dict[str, str]) -> bool:
        """Apply one message. True when it completed a full resync."""
        resync = self._resync
        if resync and resync.feed(msg):
            if resync.pending:
                return False
            self._commit_listing(
                {r["ObjectName"]: map_asterisk_state(r["DeviceState"])
                 for r in resync.rows[resync.endpoints_id]},
                resync.rows[resync.channels_id],
                resync.touched_channels,
                resync.touched_devices,
            )
            self._resync = None
            return True
        if "Event" in msg:
            with self._lock:
                self._apply_event(msg)
        return False

    # ── State ───────────────────────────────────────────────────────────

    def _commit_listing(
        self,
        devices: dict[str, str],
        rows: list[dict[str, str]],
        touched_channels: set[str] = frozenset(),
        touched_devices: set[str] = frozenset(),
    ) -> None:
        with self._lock:
            for name in touched_devices:
                devices[name] = self._devices[name]
            old = self._channels
            self._channels = {u: old[u] for u in touched_channels if u in old}
            for row in rows:
                uid = row["Uniqueid"]
                if uid in touched_channels or uid in self._hung_up:
                    continue
                if uid in old:
                    self._channels[uid] = old[uid]
                self._upsert(row)
                # Unlike an event, a listing states the bridge even when there is none
                self._channels[uid]["bridge"] = row.get("BridgeId", "")
            self._devices = devices
            self._desks_dirty = True

    def _upsert(self, msg: dict[str, str], prefix: str = "") -> dict[str, Any] | None:
        """Create or update a channel from an event or listing row."""
        uid = msg.get(prefix + "Uniqueid", "")
        name = msg.get(prefix + "Channel", "")
        if not uid or not name:
            self._resync_wanted.set()
            return None
        if uid in self._hung_up:
            return None  # late event about a finished channel
        if self._resync:
            self._resync.touched_channels.add(uid)
        ch = self._channels.get(uid)
        if ch is None:
            duration = _parse_duration(msg.get("Duration", "")) if "Duration" in msg else 0
            ch = self._channels[uid] = {
                "started_at": int(time.time()) - (duration or 0),
                "linkedid": uid, "state": "", "context": "", "exten": "", "dialed": "",
                "caller": "", "caller_name": "", "connected": "", "app": "",
                "bridge": "", "held": False,
            }
        ch["channel"] = name
        for field, key in (
            ("ChannelStateDesc", "state"), ("CallerIDNum", "caller"),
            ("CallerIDName", "caller_name"), ("ConnectedLineNum", "connected"),
            ("Context", "context"), ("Exten", "exten"), ("Application", "app"),
        ):
            if prefix + field in msg:
                ch[key] = _clean(msg[prefix + field])
        if msg.get(prefix + "Linkedid"):
            ch["linkedid"] = msg[prefix + "Linkedid"]
        hunt = _HUNT_CONTEXT_RE.match(ch["context"])
        if hunt:
            ch["dialed"] = hunt.group(1)
        elif not ch["dialed"] and _DIALABLE_RE.match(ch["exten"]):
            ch["dialed"] = ch["exten"]
        return ch

    def _apply_event(self, msg: dict[str, str]) -> None:
        event = msg["Event"]
        if event == "DeviceStateChange":
            device = msg.get("Device", "")
            if device.startswith("PJSIP/") and msg.get("State"):
                name = device[len("PJSIP/"):]
                self._devices[name] = map_asterisk_state(msg["State"])
                self._desks_dirty = True
                if self._resync:
                    self._resync.touched_devices.add(name)
        elif event == "Hangup":
            uid = msg.get("Uniqueid", "")
            if not uid:
                self._resync_wanted.set()
                return
            self._channels.pop(uid, None)
            self._hung_up.append(uid)
        elif event in ("Newchannel", "Newstate", "NewCallerid", "NewConnectedLine", "Newexten"):
            self._upsert(msg)
        elif event in ("DialBegin", "DialState", "DialEnd"):
            if msg.get("Channel"):  # absent for an originated call
                self._upsert(msg)
            self._upsert(msg, "Dest")
        elif event in ("BridgeEnter", "BridgeLeave"):
            ch = self._upsert(msg)
            if ch:
                ch["bridge"] = msg.get("BridgeUniqueid", "") if event == "BridgeEnter" else ""
        elif event in ("Hold", "Unhold"):
            ch = self._upsert(msg)
            if ch:
                ch["held"] = event == "Hold"
        elif event == "Rename":
            ch = self._channels.get(msg.get("Uniqueid", ""))
            if ch and msg.get("Newname"):
                ch["channel"] = msg["Newname"]
                if self._resync:
                    self._resync.touched_channels.add(msg["Uniqueid"])
        elif event in ("ContactStatus", "PeerStatus", "Reload", "FullyBooted"):
            self._resync_wanted.set()
        elif event == "Shutdown":
            raise AmiError("Asterisk is shutting down")

    def _peers(self, uid: str) -> list[str]:
        """Channels this one is talking to, looking through Local channel pairs."""
        by_name = {ch["channel"]: u for u, ch in self._channels.items()}
        seen = {uid}
        queue = [uid]
        peers = []
        while queue:
            bridge = self._channels[queue.pop()]["bridge"]
            for other, ch in self._channels.items():
                if not bridge or other in seen or ch["bridge"] != bridge:
                    continue
                seen.add(other)
                name = ch["channel"]
                if not name.startswith("Local/"):
                    peers.append(other)
                    continue
                half = by_name.get(name[:-1] + ("2" if name.endswith(";1") else "1"))
                if half and half not in seen:
                    seen.add(half)
                    queue.append(half)
        return peers

    def _build_calls(self) -> dict[str, dict[str, Any]]:
        """Group channels into calls; also keeps the per-call timestamps up to date."""
        groups: dict[str, list[str]] = {}
        for uid, ch in self._channels.items():
            groups.setdefault(ch["linkedid"], []).append(uid)
        for call_id in set(self._call_meta) - set(groups):
            del self._call_meta[call_id]

        now = int(time.time())
        calls = {}
        for call_id, uids in groups.items():
            uids.sort(key=lambda u: (
                u != call_id,
                not endpoint_of(self._channels[u]["channel"]).startswith("trunk-"),
                self._channels[u]["started_at"],
            ))
            root = self._channels[uids[0]]
            meta = self._call_meta.get(call_id)
            is_new = meta is None
            if meta is None:
                root_ext = desk_of(root["channel"])
                meta = self._call_meta[call_id] = {
                    "caller": "", "caller_name": "", "dialed": "",
                    "origin": root_ext,
                    "inbound": endpoint_of(root["channel"]).startswith("trunk-"),
                    "started_at": root["started_at"],
                    "answered_at": None, "waiting_since": root["started_at"], "talking": False,
                }
            if uids[0] == call_id or is_new:
                meta["caller"] = meta["caller"] or root["caller"] or meta["origin"]
                meta["caller_name"] = meta["caller_name"] or root["caller_name"]
                meta["dialed"] = root["dialed"] or meta["dialed"]

            peers = {u: self._peers(u) for u in uids}
            talking = any(peers.values())
            if talking and not meta["talking"]:
                # Found already connected: when it was answered is not known
                if meta["answered_at"] is None and not is_new:
                    meta["answered_at"] = now
            elif meta["talking"] and not talking:
                meta["waiting_since"] = now
            meta["talking"] = talking

            desk_peers: dict[str, str] = {}
            ringing: list[str] = []
            connected: list[str] = []
            for u in uids:
                ch = self._channels[u]
                ext = desk_of(ch["channel"])
                if not ext:
                    continue
                if peers[u]:
                    if ext not in connected:
                        connected.append(ext)
                    desk_peers[ext] = self._peer_label(peers[u][0], meta)
                elif u != call_id and ch["state"].lower() == "ringing":
                    if ext not in ringing:
                        ringing.append(ext)
                    desk_peers.setdefault(ext, meta["caller"])

            if meta["dialed"].startswith("*8"):
                kind = "monitor"
            elif meta["inbound"]:
                kind = "inbound"
            elif any(endpoint_of(self._channels[u]["channel"]).startswith("trunk-") for u in uids):
                kind = "outbound"
            else:
                kind = "internal"
            # The desk serving the call: whoever answered, else the desk that placed it
            answering = [e for e in connected if e != meta["origin"]]
            desk = (answering or connected or [""])[0]
            if kind == "outbound":
                desk = meta["origin"] or desk
            calls[call_id] = {
                "call_id": call_id,
                "kind": kind,
                "state": "TALKING" if talking else "RINGING" if ringing else "WAITING",
                "caller": meta["caller"],
                "caller_name": meta["caller_name"],
                "dialed": meta["dialed"],
                "desk": desk,
                "desks": connected,
                "ringing": ringing,
                "peer": desk_peers.get(desk, ""),
                "desk_peers": desk_peers,
                "held": any(self._channels[u]["held"] for u in uids),
                "started_at": meta["started_at"],
                "answered_at": meta["answered_at"],
                "waiting_since": None if talking else meta["waiting_since"],
            }
        return calls

    def _peer_label(self, uid: str, meta: dict[str, Any]) -> str:
        ch = self._channels[uid]
        ext = desk_of(ch["channel"])
        if ext:
            return ext
        if uid == ch["linkedid"]:
            return meta["caller"]
        return ch["caller"] or meta["dialed"]

    def _timed_calls(self) -> list[dict[str, Any]]:
        now = int(time.time())
        calls = list(self._build_calls().values())
        for call in calls:
            answered = call["answered_at"]
            if call["waiting_since"] is not None:
                call["waiting_sec"] = max(0, now - call["waiting_since"])
            else:
                call["waiting_sec"] = (
                    max(0, answered - call["started_at"]) if answered is not None else None
                )
            call["duration_sec"] = max(0, now - call["started_at"])
        calls.sort(key=lambda c: (c["state"] == "TALKING", c["started_at"]))
        return calls

    # ── Output ──────────────────────────────────────────────────────────

    def _write_desks(self, offline: bool) -> None:
        """Mirror desk states into the DB, writing only rows that differ."""
        self._desks_dirty = False
        with self._lock:
            desks = {} if offline else merge_device_states(self._devices)
        try:
            for row in self.db.list_extensions():
                ext, status = row["ext"], desks.get(row["ext"], "OFFLINE")
                if row["status"] != status:
                    self.db.set_extension_status(ext, status)
                    self._changed_desks[ext] = status
            ok = True
        except Exception:
            log.exception("Could not store desk states")
            ok = False
        with self._lock:
            self._db_ok = ok

    def _publish(self) -> None:
        with self._lock:
            state = (self.last_sync_ok, self._mode, self._error)
            # Out of sync nothing is known to have ended; decide after the next resync
            calls = self._build_calls() if state[0] else self._published_calls
        if state != self._published_state or self._changed_desks:
            changed, self._changed_desks = self._changed_desks, {}
            self._published_state = state
            self._emit("status", {
                "synced": state[0], "mode": state[1], "error": state[2], "extensions": changed,
            })
        previous, self._published_calls = self._published_calls, calls
        for call_id, call in calls.items():
            if call_id not in previous:
                self._emit("call", {"action": "started", "call": call})
            elif call != previous[call_id]:
                self._emit("call", {"action": "updated", "call": call})
        for call_id, call in previous.items():
            if call_id not in calls:
                self._emit("call", {"action": "ended", "call": call})

    def _emit(self, kind: str, data: dict[str, Any]) -> None:
        if self.on_change:
            try:
                self.on_change(kind, data)
            except Exception:
                log.exception("Monitor on_change callback failed")

    # ── Command line fallback ───────────────────────────────────────────

    def _poll_cli(self) -> None:
        """Read the full state through `asterisk -rx` while AMI is not usable."""
        try:
            devices = parse_pjsip_endpoints_cli(self._cli("pjsip show endpoints"))
            if not devices:
                raise AmiError("Asterisk reported no phones")
            rows = parse_channels_concise(self._cli("core show channels concise"))
        except (AmiError, OSError, subprocess.SubprocessError) as exc:
            with self._lock:
                if self._mode == "cli":
                    self._synced = False
                    self._error = str(exc)
            return
        with self._lock:
            for row in rows:
                known = self._channels.get(row["Uniqueid"])
                if known:  # AMI knew the real link; the command line only infers it
                    row["Linkedid"] = known["linkedid"]
        self._commit_listing(devices, rows)
        self._mark_ok("cli")


def parse_channels_concise(output: str) -> list[dict[str, str]]:
    """Parse `core show channels concise` into rows shaped like CoreShowChannel events."""
    rows = []
    for line in output.splitlines():
        parts = line.split("!")
        if len(parts) < 14:
            continue
        rows.append({
            "Channel": parts[0], "Context": parts[1], "Exten": parts[2],
            "ChannelStateDesc": parts[4], "Application": parts[5], "ApplicationData": parts[6],
            # A caller ID may itself contain "!"; exactly six fields follow it
            "CallerIDNum": "!".join(parts[7:-6]),
            "Duration": parts[-3], "BridgeId": parts[-2], "Uniqueid": parts[-1],
            "Linkedid": parts[-1],
        })
    # Tie each dialled leg to the call whose Dial() names its endpoint
    for leg in rows:
        if leg["Application"] != "AppDial":
            continue
        target = f"PJSIP/{endpoint_of(leg['Channel'])}"
        for row in rows:
            dialled = row["ApplicationData"].split(",")[0].split("&")
            if row["Application"] == "Dial" and target in (d.split("@")[0] for d in dialled):
                leg["Linkedid"] = row["Uniqueid"]
                break
    return rows
