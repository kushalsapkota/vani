"""Live call control (transfer, conference, supervisor spy, hangup) over AMI.

Safety rules, because every channel here may be somebody's emergency call:

* A call is selected only by the requesting extension's own channel and the
  Asterisk bridge that channel is in. If that is not unique, nothing is touched.
* Everything that can be checked (target exists, is reachable, AMI rights) is
  checked before the first command that changes a call.
* Values travel as validated AMI fields, never as Asterisk CLI strings.
* Asterisk's "Success" only means accepted, so moves are verified afterwards.
  An unconfirmed command is reported as "outcome unknown" and never retried.

Whether the person asking may do this (roles, own extension) is the HTTP
layer's job; this module only decides what is technically safe.
"""

from __future__ import annotations

import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

# --------------------------------------------------------------------------
# AMI client
# --------------------------------------------------------------------------


class AmiError(Exception):
    """Base class for every AMI failure."""


class AmiConnectionError(AmiError):
    """Could not connect, or the connection was lost."""


class AmiTimeout(AmiError):
    """Asterisk did not answer in time."""


class AmiLoginError(AmiError):
    """Asterisk refused the manager credentials."""


class AmiProtocolError(AmiError):
    """The answer was malformed or incomplete."""


class AmiActionError(AmiError):
    """Asterisk answered an action with an error."""

    def __init__(self, action: str, message: str) -> None:
        super().__init__(f"{action}: {message}")
        self.action = action
        self.message = message


class AmiMessage(dict):
    """One AMI block. Keys are lower case; the first of repeated keys wins."""

    @classmethod
    def parse(cls, block: bytes) -> "AmiMessage":
        msg = cls()
        for line in block.decode("utf-8", errors="replace").split("\r\n"):
            key, sep, value = line.partition(":")
            if sep:
                msg.setdefault(key.strip().lower(), value.strip())
        return msg


_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*\Z")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _encode_action(fields: list[tuple[str, Any]]) -> bytes:
    lines = []
    for key, value in fields:
        value = str(value)
        if not _FIELD_NAME.match(key) or _CONTROL.search(value):
            raise ValueError(f"Illegal characters in AMI field {key!r}")
        lines.append(f"{key}: {value}\r\n")
    return ("".join(lines) + "\r\n").encode("utf-8")


class AmiClient:
    """Small synchronous AMI client; use as a context manager, one per request.

    `timeout` bounds each whole exchange, not each recv(), so a server that
    dribbles bytes or unrelated events cannot hold a request open.
    """

    MAX_BLOCK = 256 * 1024
    MAX_LIST = 20000

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 5038,
        username: str = "vani",
        secret: str = "",
        timeout: float = 3.0,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self._secret = secret
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._buf = b""
        self._prefix = secrets.token_hex(6)
        self._seq = 0

    def __enter__(self) -> "AmiClient":
        self.connect()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def connect(self) -> None:
        deadline = time.monotonic() + self.timeout
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        except OSError as exc:
            raise AmiConnectionError(f"Cannot connect to Asterisk: {exc}") from exc
        try:
            banner = self._read_until(b"\r\n", deadline)
            if not banner.startswith(b"Asterisk Call Manager"):
                raise AmiProtocolError("The manager port did not identify itself as Asterisk")
            try:
                self.action(
                    "Login", Username=self.username, Secret=self._secret, Events="off"
                )
            except AmiActionError as exc:
                raise AmiLoginError(f"Asterisk refused the manager login: {exc.message}") from None
        except BaseException:
            self._drop()
            raise

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.settimeout(0.5)
                self._sock.sendall(_encode_action([("Action", "Logoff")]))
            except OSError:
                pass
            self._drop()

    def action(self, name: str, **fields: Any) -> AmiMessage:
        """Send one action and return its Success response, else raise."""
        deadline = time.monotonic() + self.timeout
        return self._response(name, self._send(name, fields), deadline)

    def list(
        self, name: str, item_event: str, complete_event: str, **fields: Any
    ) -> list[AmiMessage]:
        """Run a list action. Raises unless the complete list was received."""
        deadline = time.monotonic() + self.timeout
        action_id = self._send(name, fields)
        self._response(name, action_id, deadline)
        items: list[AmiMessage] = []
        while True:
            msg = self._read_message(deadline)
            if msg.get("actionid") != action_id:
                continue
            event = msg.get("event", "").lower()
            if event == item_event.lower():
                items.append(msg)
                if len(items) > self.MAX_LIST:
                    raise AmiProtocolError(f"{name}: list is too long")
            elif event == complete_event.lower():
                if msg.get("eventlist", "complete").lower() != "complete":
                    raise AmiProtocolError(f"{name}: list was cancelled")
                expected = msg.get("listitems", "")
                if expected.isdigit() and int(expected) != len(items):
                    raise AmiProtocolError(
                        f"{name}: received {len(items)} of {expected} entries"
                    )
                return items

    # -- internals ---------------------------------------------------------

    def _drop(self) -> None:
        sock, self._sock = self._sock, None
        if sock is not None:
            sock.close()

    def _send(self, name: str, fields: dict[str, Any]) -> str:
        if self._sock is None:
            raise AmiConnectionError("Not connected to Asterisk")
        self._seq += 1
        action_id = f"{self._prefix}-{self._seq}"
        data = _encode_action([("Action", name), ("ActionID", action_id), *fields.items()])
        try:
            self._sock.settimeout(self.timeout)
            self._sock.sendall(data)
        except OSError as exc:
            self._drop()
            raise AmiConnectionError(f"Lost the connection to Asterisk: {exc}") from exc
        return action_id

    def _response(self, name: str, action_id: str, deadline: float) -> AmiMessage:
        while True:
            msg = self._read_message(deadline)
            if "response" not in msg or msg.get("actionid") != action_id:
                continue
            if msg["response"].lower() != "success":
                raise AmiActionError(name, msg.get("message") or msg["response"])
            return msg

    def _read_message(self, deadline: float) -> AmiMessage:
        return AmiMessage.parse(self._read_until(b"\r\n\r\n", deadline))

    def _read_until(self, marker: bytes, deadline: float) -> bytes:
        while marker not in self._buf:
            if len(self._buf) > self.MAX_BLOCK:
                self._drop()
                raise AmiProtocolError("Oversized message from Asterisk")
            remaining = deadline - time.monotonic()
            if self._sock is None:
                raise AmiConnectionError("Not connected to Asterisk")
            try:
                if remaining <= 0:
                    raise TimeoutError
                self._sock.settimeout(remaining)
                data = self._sock.recv(65536)
            except TimeoutError:
                # A late answer must never be mistaken for a later one.
                self._drop()
                raise AmiTimeout("Asterisk did not answer in time") from None
            except OSError as exc:
                self._drop()
                raise AmiConnectionError(f"Lost the connection to Asterisk: {exc}") from exc
            if not data:
                self._drop()
                raise AmiConnectionError("Asterisk closed the connection")
            self._buf += data
        block, _, self._buf = self._buf.partition(marker)
        return block


def ami_factory_from_env() -> AmiClient:
    """Client for the local Asterisk, configured like ami_client.AsteriskMonitor."""
    return AmiClient(secret=os.environ.get("VANI_AMI_SECRET") or "vani-ami-local")


# --------------------------------------------------------------------------
# Errors for the HTTP layer
# --------------------------------------------------------------------------


class CallControlError(Exception):
    """Nothing was done unless the subclass says otherwise.

    `status` is the HTTP status, str(exc) a sentence for the operator, and
    `details` extra JSON-safe fields to merge into the error body.
    """

    status = 503

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


class InvalidRequest(CallControlError):
    status = 400


class CallNotFound(CallControlError):
    """The extension has no call this operation could apply to."""

    status = 409


class AmbiguousCall(CallControlError):
    """More than one call or party fits; details["calls"] lists the choices."""

    status = 409


class TargetUnavailable(CallControlError):
    """The target could not be rung, so the caller was left where they are."""

    status = 409


class CallChanged(CallControlError):
    """Asterisk rejected the command, normally because the call just ended."""

    status = 409


class PartyLost(CallControlError):
    """The command was accepted but a party's channel is gone: they hung up."""

    status = 409


class PhoneSystemUnavailable(CallControlError):
    """Asterisk is unreachable, refused the login or lacks a permission."""

    status = 503


class OutcomeUnknown(CallControlError):
    """The command was sent but not confirmed: it may have taken effect."""

    status = 503

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message, outcome="unknown", **details)


class ConferenceIncomplete(CallControlError):
    """Both parties are in the room, but ringing the third is not confirmed."""

    status = 503


# --------------------------------------------------------------------------
# Call control
# --------------------------------------------------------------------------

CONF_CONTEXT = "vani-conf"
DIAL_CONTEXT = "from-internal"
SPY_OPTIONS = {"listen": "qES", "whisper": "qwES", "barge": "qBES"}

_EXT = re.compile(r"[0-9]{2,6}\Z")
_NUMBER = re.compile(r"[0-9]{2,15}\Z")
_ROOM = re.compile(r"8[0-9]{5}\Z")
_REAL_CHANNEL = re.compile(r"PJSIP/[A-Za-z0-9_.-]+-[0-9a-f]{8,}\Z")


@dataclass(frozen=True)
class Channel:
    name: str
    state: str
    context: str
    exten: str
    bridge: str
    uniqueid: str
    linkedid: str
    connected: str  # number of the other party, for display only

    @classmethod
    def from_event(cls, e: AmiMessage) -> "Channel":
        return cls(
            name=e.get("channel", ""),
            state=e.get("channelstatedesc", "").lower(),
            context=e.get("context", ""),
            exten=e.get("exten", ""),
            bridge=e.get("bridgeid", ""),
            uniqueid=e.get("uniqueid", ""),
            linkedid=e.get("linkedid", ""),
            connected=e.get("connectedlinenum", ""),
        )

    @property
    def up(self) -> bool:
        return self.state == "up"

    def belongs_to(self, ext: str) -> bool:
        """True for PJSIP/<ext>-<hex> and PJSIP/<ext>-web-<hex> only."""
        return re.match(rf"PJSIP/{re.escape(ext)}(-web)?-[0-9a-f]{{8,}}\Z", self.name) is not None

    def same_as(self, other: "Channel") -> bool:
        return self.name == other.name or bool(self.uniqueid and self.uniqueid == other.uniqueid)


@dataclass(frozen=True)
class Target:
    number: str
    kind: str  # extension | hunt | external
    context: str
    exten: str
    members: tuple[str, ...]  # extensions that would ring
    ring_ms: int


class CallControl:
    """`db` supplies list_extensions(), list_hunt_groups() and list_trunks().

    `transfer_context` names a dialplan context that accepts every target number
    and brings an unanswered caller back to a desk. Until the generated dialplan
    has one, leave it None: transfers then use the existing contexts, where a
    caller nobody answers is hung up when ringing ends.
    """

    def __init__(
        self,
        db: Any,
        ami_factory: Callable[[], Any] = ami_factory_from_env,
        *,
        transfer_context: str | None = None,
        min_external_digits: int = 8,
        verify_timeout: float = 3.0,
    ) -> None:
        # 8, because the generated dialplan pattern _XXXXXXX. needs 8+ digits.
        # A shorter number would match nothing and hang up on the caller.
        self.db = db
        self._ami_factory = ami_factory
        self._transfer_context = transfer_context
        self._min_external = min_external_digits
        self._verify_timeout = verify_timeout
        # Held from looking a call up until it has been changed, so two
        # operators' requests cannot act on the same snapshot.
        self._lock = threading.Lock()

    # -- public API --------------------------------------------------------

    def transfer(self, ext: str, target: str, call_id: str | None = None) -> dict[str, Any]:
        """Blind transfer: send the one party bridged with `ext` to `target`.

        Success means the caller has left `ext` and the target is being rung,
        not that anybody has answered.
        """
        ext = self._extension(ext)
        dest = self._target(target, ext)
        context, exten = dest.context, dest.exten
        if self._transfer_context:
            context, exten = self._transfer_context, dest.number
        with self._session() as ami:
            self._require_reachable(ami, dest)
            channels = self._channels(ami)
            own = self._own_call(channels, ext, call_id)
            peer = self._peer(channels, own)
            # Names our own leg: Asterisk itself moves whoever is on the other
            # side of that bridge, so a stale snapshot cannot hit a stranger.
            self._change(ami, "BlindTransfer", Channel=own.name, Context=context, Exten=exten)
            self._confirm_moved(ami, own.bridge, peer)
        return {
            "ok": True,
            "redirected": True,
            "state": "ringing",
            "ext": ext,
            "target": dest.number,
            "message": f"Transferring the caller to {dest.number}",
        }

    def conference(self, ext: str, target: str, call_id: str | None = None) -> dict[str, Any]:
        """Move `ext` and its peer into a room together and ring `target` into it.

        If `ext` is already in a room, only the new party is rung. Success means
        the target is being rung, not that it has answered.
        """
        ext = self._extension(ext)
        dest = self._target(target, ext)
        with self._session() as ami:
            self._require_actions(ami, "Redirect", "Originate")
            self._require_reachable(ami, dest)
            channels = self._channels(ami)
            own = self._own_call(channels, ext, call_id)
            if own.context == CONF_CONTEXT and _ROOM.match(own.exten):
                room, moved = own.exten, 0
            else:
                peer = self._peer(channels, own)
                room, moved = self._free_room(channels), 2
                # One action for both legs: moving them one after the other
                # ends the bridge and hangs up whoever is left behind.
                self._change(
                    ami, "Redirect",
                    Channel=own.name, Context=CONF_CONTEXT, Exten=room, Priority=1,
                    ExtraChannel=peer.name, ExtraContext=CONF_CONTEXT, ExtraExten=room,
                    ExtraPriority=1,
                )
                self._confirm_moved(ami, own.bridge, own, peer)
            try:
                self._change(
                    ami, "Originate",
                    Channel=f"Local/{dest.exten}@{dest.context}/n",
                    Context=CONF_CONTEXT, Exten=room, Priority=1,
                    Timeout=dest.ring_ms, CallerID=f"Vani <{ext}>", Async="true",
                )
            except CallControlError as exc:
                raise ConferenceIncomplete(
                    f"The call is in conference room {room}, but it is not confirmed "
                    f"that {dest.number} is being rung. {exc}",
                    **{**exc.details, "room": room, "merged": True, "invited": False},
                ) from exc
        return {
            "ok": True,
            "state": "ringing",
            "ext": ext,
            "target": dest.number,
            "room": room,
            "merged": True,
            "merged_channels": moved,
            "invited": True,
            "message": f"Ringing {dest.number} into the conference",
        }

    def spy(self, supervisor_ext: str, target_ext: str, mode: str = "listen") -> dict[str, Any]:
        """Ring the supervisor; on answer attach to the target's current call only."""
        options = SPY_OPTIONS.get(mode) if isinstance(mode, str) else None
        if options is None:
            raise InvalidRequest("Mode must be listen, whisper or barge")
        supervisor = self._extension(supervisor_ext, "Supervisor extension")
        watched = self._extension(target_ext, "Target extension")
        if supervisor == watched:
            raise InvalidRequest("A supervisor cannot monitor their own extension")
        dest = Target(supervisor, "extension", DIAL_CONTEXT, supervisor, (supervisor,), 30000)
        with self._session() as ami:
            self._require_reachable(ami, dest)
            own = self._own_call(self._channels(ami), watched, None)
            # The full channel name plus E and S pins the spy to this call; a
            # bare PJSIP/1001 prefix would drift on to the desk's next call.
            self._change(
                ami, "Originate",
                Channel=f"Local/{supervisor}@{DIAL_CONTEXT}/n",
                Application="ChanSpy", Data=f"{own.name},{options}",
                Timeout=dest.ring_ms, CallerID=f"Vani {mode} <{watched}>", Async="true",
            )
        return {
            "ok": True,
            "started": True,
            "state": "ringing",
            "supervisor_ext": supervisor,
            "target_ext": watched,
            "mode": mode,
            "message": f"Ringing supervisor {supervisor}",
        }

    def hangup(self, ext: str, call_id: str | None = None) -> dict[str, Any]:
        """End `ext`'s own leg: its answered call or, without one, its ringing call.

        Other parties' channels are never named, so a conference carries on.
        """
        ext = self._extension(ext)
        with self._session() as ami:
            mine = [c for c in self._channels(ami) if c.belongs_to(ext)]
            if call_id is not None:
                mine = [c for c in mine if call_id in (c.uniqueid, c.linkedid)]
            legs = [c for c in mine if c.up] or mine
            if not legs:
                raise CallNotFound(f"Extension {ext} has no call to end")
            # The desk phone and softphone ringing for one call share a linkedid.
            one_call = len({c.linkedid or c.uniqueid for c in legs}) == 1
            if len(legs) > 1 and (legs[0].up or not one_call):
                raise self._ambiguous(ext, legs)
            ended, failure = 0, None
            for leg in legs:
                try:
                    self._change(ami, "Hangup", Channel=leg.name)
                    ended += 1
                except CallChanged as exc:
                    failure = exc  # that leg just stopped by itself
            if not ended and failure:
                raise failure
        return {"ok": True, "ext": ext, "ended": ended, "message": f"Call on {ext} ended"}

    # -- validation --------------------------------------------------------

    def _extension(self, value: Any, label: str = "Extension") -> str:
        ext = value.strip(" ") if isinstance(value, str) else ""
        if not _EXT.match(ext):
            raise InvalidRequest(f"{label} must be 2 to 6 digits")
        if not any(e["ext"] == ext and e["enabled"] for e in self.db.list_extensions()):
            raise InvalidRequest(f"{label} {ext} does not exist or is disabled")
        return ext

    def _target(self, value: Any, ext: str) -> Target:
        number = value.strip(" ") if isinstance(value, str) else ""
        if not _NUMBER.match(number):
            raise InvalidRequest("Target number must be 2 to 15 digits")
        if number == ext:
            raise InvalidRequest("The target is the extension that already has the call")
        enabled = {e["ext"] for e in self.db.list_extensions() if e["enabled"]}
        if number in enabled:
            return Target(number, "extension", DIAL_CONTEXT, number, (number,), 45000)
        for group in self.db.list_hunt_groups():
            if group["number"] == number and group["enabled"]:
                members = tuple(
                    m["ext"] for m in group["members"] if m["enabled"] and m["ext"] in enabled
                )
                # Straight to the hunt itself: from-internal would first play the
                # triage greeting and record, to a caller already in a live call.
                return Target(number, "hunt", f"hunt-{number}", "s", members, 120000)
        if len(number) < self._min_external:
            raise InvalidRequest(f"{number} is not an active extension or service number")
        if not any(t["enabled"] for t in self.db.list_trunks()):
            raise InvalidRequest("No outside line is configured, so only internal numbers work")
        return Target(number, "external", DIAL_CONTEXT, number, (), 45000)

    # -- AMI ---------------------------------------------------------------

    def _session(self) -> "_Session":
        return _Session(self._lock, self._ami_factory)

    def _channels(self, ami: Any) -> list[Channel]:
        events = ami.list("CoreShowChannels", "CoreShowChannel", "CoreShowChannelsComplete")
        return [Channel.from_event(e) for e in events]

    def _require_actions(self, ami: Any, *names: str) -> None:
        """ListCommands shows only what this login may run; check before acting."""
        allowed = ami.action("ListCommands")
        missing = [n for n in names if n.lower() not in allowed]
        if missing:
            raise PhoneSystemUnavailable(
                f"The Asterisk manager login may not run {', '.join(missing)} (see manager.conf)"
            )

    def _require_reachable(self, ami: Any, dest: Target) -> None:
        """A transferred caller whose target cannot ring is simply cut off."""
        if dest.kind == "external":
            return
        states = {
            e.get("objectname", ""): re.sub(r"[ _]", "", e.get("devicestate", "")).lower()
            for e in ami.list("PJSIPShowEndpoints", "EndpointList", "EndpointListComplete")
        }
        blocked = {"unavailable", "invalid"}
        if dest.kind == "extension":
            blocked |= {"inuse", "busy", "ringing", "ringinuse", "onhold"}
        for member in dest.members:
            for endpoint in (member, f"{member}-web"):
                if states.get(endpoint, "unavailable") not in blocked:
                    return
        what = "is busy or offline" if dest.kind == "extension" else "has no phone online"
        raise TargetUnavailable(f"{dest.number} {what}. The call was not changed.")

    def _change(self, ami: Any, name: str, **fields: Any) -> None:
        """Run an action that alters calls, sorting refusals from lost answers."""
        try:
            ami.action(name, **fields)
        except AmiActionError as exc:
            if "permission" in exc.message.lower():
                raise PhoneSystemUnavailable(
                    f"The Asterisk manager login may not run {name} (see manager.conf)"
                ) from exc
            raise CallChanged(
                f"Asterisk refused the request, the call may just have ended ({exc.message})"
            ) from exc
        except AmiError as exc:
            raise OutcomeUnknown(
                "Asterisk did not confirm the request. Check the call before trying again."
            ) from exc

    def _confirm_moved(self, ami: Any, old_bridge: str, *parties: Channel) -> None:
        """Return once every party is alive and out of `old_bridge`, else raise."""
        deadline = time.monotonic() + self._verify_timeout
        while True:
            try:
                channels = self._channels(ami)
            except AmiError as exc:
                raise OutcomeUnknown(
                    "Asterisk accepted the request but the result could not be checked. "
                    "Check the call before trying again."
                ) from exc
            now = [next((c for c in channels if c.same_as(p)), None) for p in parties]
            if None in now:
                raise PartyLost("The other party or this phone disconnected during the request")
            if all(c.bridge != old_bridge for c in now):
                return
            if time.monotonic() >= deadline:
                raise OutcomeUnknown(
                    "Asterisk accepted the request but the call has not moved. "
                    "Check the call before trying again."
                )
            time.sleep(0.1)

    # -- call selection ----------------------------------------------------

    @staticmethod
    def _ambiguous(ext: str, legs: list[Channel]) -> AmbiguousCall:
        return AmbiguousCall(
            f"Extension {ext} has more than one call. End or choose one first.",
            calls=[{"call_id": c.uniqueid, "with": c.connected} for c in legs],
        )

    def _own_call(self, channels: list[Channel], ext: str, call_id: str | None) -> Channel:
        """The single answered, bridged leg of `ext` (desk phone or softphone).

        Hold does not unbridge a PJSIP channel, so a held call still counts, and
        an active plus a held call is ambiguous unless `call_id` picks one.
        """
        own = [c for c in channels if c.belongs_to(ext) and c.up and c.bridge]
        if call_id is not None:
            own = [
                c for c in own
                if call_id in (c.uniqueid, c.linkedid)
                or any(o.bridge == c.bridge and o.uniqueid == call_id for o in channels)
            ]
        if not own:
            raise CallNotFound(f"Extension {ext} has no connected call")
        if len(own) > 1:
            raise self._ambiguous(ext, own)
        return own[0]

    @staticmethod
    def _peer(channels: list[Channel], own: Channel) -> Channel:
        others = [c for c in channels if c.bridge == own.bridge and c.name != own.name]
        if not others:
            raise CallNotFound("Nobody else is connected to this call")
        if len(others) > 1 or own.context == CONF_CONTEXT:
            raise AmbiguousCall("This is a conference call, so there is no single party to move")
        peer = others[0]
        # A Local/ peer is an internal link, e.g. to a spy session or a
        # conference room, and not a person's phone.
        if not peer.up or not _REAL_CHANNEL.match(peer.name):
            raise CallNotFound("The other party of this call cannot be identified safely")
        return peer

    @staticmethod
    def _free_room(channels: list[Channel]) -> str:
        used = {c.exten for c in channels if c.context == CONF_CONTEXT}
        while True:
            room = f"8{secrets.randbelow(100000):05d}"
            if room not in used:
                return room


class _Session:
    """Lock plus AMI connection; turns stray AMI errors into a 503."""

    def __init__(self, lock: threading.Lock, factory: Callable[[], Any]) -> None:
        self._lock = lock
        self._factory = factory

    def __enter__(self) -> Any:
        if not self._lock.acquire(timeout=10):
            raise PhoneSystemUnavailable("The phone system is busy. Try again.")
        try:
            self._ami = self._factory()
            return self._ami.__enter__()
        except AmiError as exc:
            self._lock.release()
            raise PhoneSystemUnavailable(f"Phone system unavailable: {exc}") from exc
        except BaseException:
            self._lock.release()
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self._ami.__exit__(exc_type, exc, tb)
        finally:
            self._lock.release()
        # Only the read-only checks made before any change leave a bare
        # AmiError; _change() and _confirm_moved() wrap theirs.
        if isinstance(exc, AmiError):
            raise PhoneSystemUnavailable(
                f"Phone system unavailable, nothing was changed: {exc}"
            ) from exc
