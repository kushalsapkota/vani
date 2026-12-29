"""Live event fan-out for the Vani web UI (Server-Sent Events).

Rules this module keeps:

* ``publish()`` never blocks on a client and never raises. It is called from
  call-handling code, where a UI problem must not affect a live call.
* A client either sees every event in order, or is told that it missed some.
  A client that falls behind is disconnected and catches up from
  ``Last-Event-ID`` when it reconnects. If the missed events are no longer
  held, it receives a ``reset`` event and must reload its data over the API.
* Every stream thread ends in bounded time after a client vanishes, stalls,
  loses its session, or the server shuts down.

Server integration (one hub per server, shared by the HTTP and HTTPS ports)::

    # GET /api/events, after the session check
    serve_sse(self, ctx.events, authorized=lambda: ctx.session_valid(token))
    return

    # on shutdown, before server_close()
    ctx.events.close()

Besides published types, clients can receive two control events:

* ``heartbeat`` ``{"time": epoch, "interval": seconds}``: on connect and then
  whenever the stream is quiet. No message for about 2.5 intervals means that
  the connection is dead, even if the browser has not noticed.
* ``reset`` ``{"reason": "events_missed"}``: reload everything.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

__all__ = [
    "Event",
    "EventHub",
    "HubUnavailable",
    "Subscription",
    "parse_last_event_id",
    "serve_sse",
    "sse_format",
    "stream",
]

log = logging.getLogger("vani.events")

HISTORY_SIZE = 200
QUEUE_SIZE = 256
MAX_SUBSCRIBERS = 200
HEARTBEAT_SECONDS = 15.0
WRITE_TIMEOUT_SECONDS = 10.0
RETRY_MS = 3000
BATCH_SIZE = 64
MAX_AUTH_ERRORS = 3

_TYPE_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,63}")
_ID_RE = re.compile(r"[0-9]{1,18}")
_RESERVED_TYPES = frozenset({"heartbeat", "reset", "error", "open", "message"})


class HubUnavailable(RuntimeError):
    """No subscription is possible now (shutting down or full): answer 503."""


class Event:
    """One immutable event. The payload is a JSON snapshot taken at publish."""

    __slots__ = ("id", "type", "json")

    def __init__(self, event_id: int | None, event_type: str, payload_json: bytes) -> None:
        self.id = event_id
        self.type = event_type
        self.json = payload_json

    @property
    def data(self) -> Any:
        """A fresh copy of the payload."""
        return json.loads(self.json)

    def __repr__(self) -> str:  # payloads can hold caller details: leave them out
        return f"<Event {self.id} {self.type}>"


def _encode(data: Any) -> bytes:
    # allow_nan=False: NaN is not JSON and would make JSON.parse throw.
    text = json.dumps(
        data, ensure_ascii=False, allow_nan=False, default=str, separators=(",", ":")
    )
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:  # lone surrogate from badly decoded input
        return json.dumps(data, allow_nan=False, default=str).encode("ascii")


def sse_format(event: Event) -> bytes:
    """Encode an event as one SSE frame. JSON never contains a raw newline."""
    head = "" if event.id is None else f"id: {event.id}\n"
    return f"{head}event: {event.type}\ndata: ".encode("ascii") + event.json + b"\n\n"


def _heartbeat(interval: float) -> bytes:
    # No id, so it does not move the client's Last-Event-ID.
    return sse_format(
        Event(None, "heartbeat", _encode({"time": int(time.time()), "interval": interval}))
    )


class Subscription:
    """One client's bounded mailbox. Create it with ``EventHub.subscribe()``."""

    def __init__(self, hub: "EventHub", backlog: list[Event], queue_size: int) -> None:
        self._hub = hub
        self._cond = threading.Condition()
        # The backlog is separate so that replay cannot use up the live queue.
        self._backlog = deque(backlog)
        self._live: deque[Event] = deque()
        self._queue_size = queue_size
        self._ended: str | None = None

    @property
    def ended(self) -> str | None:
        """None while active, else 'closed', 'slow' or 'shutdown'."""
        return self._ended

    @property
    def finished(self) -> bool:
        """True once the subscription has ended and nothing is left to read."""
        with self._cond:
            return self._ended is not None and not self._backlog and not self._live

    def _offer(self, event: Event) -> bool:
        """Queue an event without waiting. False if the client is too slow."""
        with self._cond:
            if self._ended is not None:
                return True
            if len(self._live) >= self._queue_size:
                self._finish_locked("slow")
                return False
            self._live.append(event)
            self._cond.notify()
            return True

    def _finish(self, reason: str) -> None:
        with self._cond:
            if self._ended is None:
                self._finish_locked(reason)

    def _finish_locked(self, reason: str) -> None:
        self._ended = reason
        if reason != "shutdown":  # on shutdown, let the client read what is queued
            self._backlog.clear()
            self._live.clear()
        self._cond.notify_all()

    def get_many(self, timeout: float | None = None, limit: int = BATCH_SIZE) -> list[Event]:
        """Wait for events. An empty list means timeout or end of stream."""
        with self._cond:
            self._cond.wait_for(
                lambda: self._backlog or self._live or self._ended is not None, timeout
            )
            batch: list[Event] = []
            for queue in (self._backlog, self._live):
                while queue and len(batch) < limit:
                    batch.append(queue.popleft())
            return batch

    def get(self, timeout: float | None = None) -> Event | None:
        """Wait for one event. None means timeout or end (see ``finished``)."""
        batch = self.get_many(timeout, 1)
        return batch[0] if batch else None

    def close(self) -> None:
        self._hub.unsubscribe(self)

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class EventHub:
    """Thread-safe publish/subscribe with bounded memory and short replay."""

    def __init__(
        self,
        history: int = HISTORY_SIZE,
        queue_size: int = QUEUE_SIZE,
        max_subscribers: int = MAX_SUBSCRIBERS,
        first_id: int | None = None,
    ) -> None:
        if history < 1 or queue_size < 1 or max_subscribers < 1:
            raise ValueError("history, queue_size and max_subscribers must be at least 1")
        self._lock = threading.Lock()
        self._history: deque[Event] = deque(maxlen=history)
        self._subs: set[Subscription] = set()
        self._queue_size = queue_size
        self._max_subscribers = max_subscribers
        self._closed = False
        # Ids start at the clock in milliseconds, so they keep increasing across
        # restarts and an id from an earlier run is recognised as a gap. They
        # stay far below 2**53, so JavaScript numbers hold them exactly.
        self._last_id = (int(time.time() * 1000) if first_id is None else first_id) - 1
        self._published = 0
        self._rejected = 0
        self._dropped_slow = 0

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._last_id

    @property
    def closed(self) -> bool:
        return self._closed

    def publish(self, event_type: str, data: Any = None) -> int | None:
        """Send an event to every subscriber and return its id.

        Never blocks on a client and never raises. An unusable event is logged
        (without its payload) and None is returned, as after ``close()``.
        """
        try:
            if not _TYPE_RE.fullmatch(event_type) or event_type in _RESERVED_TYPES:
                raise ValueError("invalid or reserved event type")
            payload = _encode(data)
        except Exception as exc:  # noqa: BLE001 - must not reach call handling
            log.error("event %.80r not published: %s", event_type, type(exc).__name__)
            with self._lock:
                self._rejected += 1
            return None
        with self._lock:
            if self._closed:
                return None
            self._last_id += 1
            event = Event(self._last_id, event_type, payload)
            self._published += 1
            self._history.append(event)
            slow = [sub for sub in self._subs if not sub._offer(event)]
            self._subs.difference_update(slow)
            self._dropped_slow += len(slow)
        if slow:
            log.warning("disconnected %d slow event client(s)", len(slow))
        return event.id

    def subscribe(self, last_event_id: int | None = None) -> Subscription:
        """Start receiving events, first replaying those after last_event_id.

        Replay and live delivery join without a gap or a duplicate. If some of
        the missed events are gone, a ``reset`` event comes first, followed by
        the events that are still held. Raises HubUnavailable.
        """
        with self._lock:
            if self._closed:
                raise HubUnavailable("Live updates are shutting down.")
            if len(self._subs) >= self._max_subscribers:
                raise HubUnavailable("Too many live update connections are open.")
            sub = Subscription(self, self._backlog_locked(last_event_id), self._queue_size)
            self._subs.add(sub)
            return sub

    def _backlog_locked(self, last_event_id: int | None) -> list[Event]:
        if last_event_id is None or last_event_id == self._last_id:
            return []
        before_oldest = self._history[0].id - 1 if self._history else self._last_id
        if before_oldest <= last_event_id < self._last_id:
            return [event for event in self._history if event.id > last_event_id]
        # Too old, from another run, or ahead of us (the clock was set back).
        # The reset's id makes a reconnect in mid-replay resume correctly.
        reset = Event(before_oldest, "reset", b'{"reason":"events_missed"}')
        return [reset, *self._history]

    def unsubscribe(self, sub: Subscription) -> None:
        """Stop a subscription. Safe to call more than once."""
        with self._lock:
            self._subs.discard(sub)
        sub._finish("closed")

    def close(self) -> None:
        """End every stream after its queued events. Safe to call repeatedly."""
        with self._lock:
            self._closed = True
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            sub._finish("shutdown")

    def stats(self) -> dict[str, Any]:
        """Counters for the health check."""
        with self._lock:
            return {
                "closed": self._closed,
                "subscribers": len(self._subs),
                "published": self._published,
                "rejected": self._rejected,
                "dropped_slow": self._dropped_slow,
                "last_id": self._last_id,
            }


def parse_last_event_id(headers: Mapping[str, str], path: str = "") -> int | None:
    """Read the resume position from a request, or None if absent or invalid.

    Browsers send the Last-Event-ID header only on automatic reconnects. A page
    that opens a new EventSource itself passes ``?last_event_id=`` instead.
    """
    value = headers.get("Last-Event-ID")
    if value is None:
        try:
            value = parse_qs(urlsplit(path).query).get("last_event_id", [""])[-1]
        except ValueError:
            return None
    value = value.strip()
    return int(value) if _ID_RE.fullmatch(value) else None


def stream(
    sub: Subscription,
    wfile: Any,
    *,
    heartbeat: float = HEARTBEAT_SECONDS,
    authorized: Callable[[], bool] | None = None,
) -> str:
    """Write a subscription to ``wfile`` until it ends, and always close it.

    Returns why it ended: 'disconnected' (client gone, or a write timed out),
    'unauthorized', 'slow', 'shutdown' or 'closed'. ``wfile`` needs a socket
    timeout, or a stalled client can hold this thread; ``serve_sse`` sets one.

    ``authorized`` is checked at the start and once per heartbeat interval, so
    a logged-out session stops receiving events within that time. If the check
    itself fails (database busy), the stream survives until the third failure
    in a row.
    """
    auth_errors = 0
    next_check = time.monotonic()
    try:
        wfile.write(f"retry: {RETRY_MS}\n\n".encode("ascii") + _heartbeat(heartbeat))
        wfile.flush()
        while True:
            now = time.monotonic()
            if authorized is not None and now >= next_check:
                try:
                    allowed = bool(authorized())
                    auth_errors = 0
                except Exception as exc:  # noqa: BLE001
                    auth_errors += 1
                    allowed = auth_errors < MAX_AUTH_ERRORS
                    log.warning("event stream session check failed: %s", type(exc).__name__)
                if not allowed:
                    return "unauthorized"
                next_check = now + heartbeat
            batch = sub.get_many(heartbeat)
            if batch:
                wfile.write(b"".join(map(sse_format, batch)))
            elif sub.ended is None:
                wfile.write(_heartbeat(heartbeat))
            elif sub.finished:
                return sub.ended
            else:
                continue  # events arrived just as the hub closed: send them first
            wfile.flush()
    except (OSError, ValueError):  # ValueError: wfile was already closed
        return "disconnected"
    finally:
        sub.close()


def serve_sse(
    handler: Any,
    hub: EventHub,
    *,
    authorized: Callable[[], bool] | None = None,
    heartbeat: float = HEARTBEAT_SECONDS,
    write_timeout: float = WRITE_TIMEOUT_SECONDS,
) -> str:
    """Answer a BaseHTTPRequestHandler GET with an event stream.

    Check authentication first. Blocks until the stream ends and returns the
    reason, or 'unavailable' after answering 503.
    """
    handler.close_connection = True  # the stream has no length: closing ends it
    try:
        # Bounds every write, so a stalled client cannot hold the thread.
        handler.connection.settimeout(write_timeout)
        try:
            sub = hub.subscribe(parse_last_event_id(handler.headers, handler.path))
        except HubUnavailable as exc:
            body = json.dumps({"error": str(exc)}).encode("utf-8")
            handler.send_response(503)
            handler.send_header("Content-Type", "application/json; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Retry-After", "5")
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(body)
            return "unavailable"
        with sub:
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
            handler.send_header("Cache-Control", "no-store, no-transform")
            handler.send_header("X-Accel-Buffering", "no")
            handler.send_header("X-Content-Type-Options", "nosniff")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return stream(sub, handler.wfile, heartbeat=heartbeat, authorized=authorized)
    except OSError:
        return "disconnected"
