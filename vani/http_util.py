"""HTTP plumbing for the Vani server: routing, limits, safe responses and file streaming.

Nothing in here knows about calls or dispatch; vani/server.py supplies the routes.
"""

from __future__ import annotations

import gzip
import io
import json
import mimetypes
import os
import re
import socket
import socketserver
import ssl
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit

JSON_LIMIT = 64 * 1024
FILE_CHUNK = 64 * 1024
HEADER_SECONDS = 20.0  # whole request line + headers
IDLE_SECONDS = 60.0  # keep-alive wait for the next request
BODY_SECONDS = 30.0  # whole body
WRITE_SECONDS = 30.0  # one blocked send
TLS_HANDSHAKE_SECONDS = 10.0
MAX_CONNECTIONS = 300
MAX_CONNECTIONS_PER_IP = 80
GZIP_MIN = 1024

LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class HttpError(Exception):
    """An error that is reported to the client as {"error": message}."""

    def __init__(
        self,
        status: int,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.headers = headers or {}
        self.extra = extra or {}


# ── Route table ─────────────────────────────────────────────────────────────


@dataclass
class Route:
    method: str
    pattern: str
    handler: Callable[["Request"], Any]
    role: str | None  # None means public
    body: str = "json"  # json, or raw when the handler reads the body itself
    max_body: int = JSON_LIMIT
    internal: bool = False  # accepts the X-Vani-Internal token
    regex: re.Pattern[str] = field(init=False)

    def __post_init__(self) -> None:
        parts = re.split(r"(<[a-z_]+>)", self.pattern)
        self.regex = re.compile(
            "".join(f"(?P{p}[^/]+)" if p.startswith("<") else re.escape(p) for p in parts)
        )


class RouteTable:
    def __init__(self) -> None:
        self.routes: list[Route] = []

    def add(self, method: str, pattern: str, handler: Callable, role: str | None, **kw: Any) -> None:
        self.routes.append(Route(method, pattern, handler, role, **kw))

    def match(self, method: str, raw_path: str) -> tuple[Route | None, dict[str, str], list[str]]:
        """Return (route, decoded params, methods allowed on this path if none matched)."""
        allowed: set[str] = set()
        for route in self.routes:
            m = route.regex.fullmatch(raw_path)
            if not m:
                continue
            if route.method == method:
                return route, {k: unquote(v) for k, v in m.groupdict().items()}, []
            allowed.add(route.method)
        return None, {}, sorted(allowed)


@dataclass
class Request:
    handler: "BaseHandler"
    route: Route
    params: dict[str, str]
    query: dict[str, list[str]]
    ip: str
    user: dict[str, Any] | None = None
    token: str = ""
    internal: bool = False
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def headers(self) -> Any:
        return self.handler.headers

    def q(self, name: str, default: str = "") -> str:
        return (self.query.get(name, [default])[0] or default).strip()

    @property
    def username(self) -> str:
        if self.user:
            return str(self.user.get("username", ""))
        return "asterisk" if self.internal else ""


# ── Response helpers ────────────────────────────────────────────────────────


def content_disposition(name: str) -> str:
    """Attachment header value that is safe for any on-disk file name."""
    raw = os.fsencode(name)
    ascii_name = re.sub(r"[^A-Za-z0-9._+-]", "_", raw.decode("ascii", "replace")) or "file"
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(raw, safe='')}"


def parse_range(value: str | None, size: int) -> tuple[int, int] | None:
    """Parse one byte range into (start, end inclusive).

    None means "send everything": no header, or a form a server may ignore.
    Raises HttpError 416 when the range cannot be satisfied.
    """
    m = re.fullmatch(r"bytes=([0-9]{0,18})-([0-9]{0,18})", (value or "").strip())
    if not m or not (m.group(1) or m.group(2)):
        return None
    first, last = m.groups()
    if first:
        start, end = int(first), int(last) if last else size - 1
        if last and end < start:
            return None
    else:
        start, end = (max(0, size - int(last)) if int(last) else size), size - 1
    if start >= size:
        raise HttpError(416, "Requested range is not available", headers={"Content-Range": f"bytes */{size}"})
    return start, min(end, size - 1)


def csv_cell(value: Any) -> str:
    """One CSV field, quoted, and never read as a formula by a spreadsheet."""
    text = "" if value is None else str(value)
    if not re.fullmatch(r"[+-]?[0-9.]+", text) and text.lstrip()[:1] in ("=", "+", "-", "@"):
        text = "'" + text
    return '"' + text.replace('"', '""') + '"'


def to_csv(header: list[str], rows: list[list[Any]]) -> bytes:
    lines = [",".join(csv_cell(c) for c in row) for row in [header, *rows]]
    # The BOM makes Excel read Nepali text as UTF-8.
    return ("\ufeff" + "\r\n".join(lines) + "\r\n").encode("utf-8", "replace")


def safe_join(root: str, rel: str) -> str | None:
    """Real path of rel inside root, or None if it escapes root (including through symlinks)."""
    if "\x00" in rel:
        return None
    base = os.path.realpath(root)
    target = os.path.realpath(os.path.join(base, rel.lstrip("/\\")))
    try:
        return target if os.path.commonpath([base, target]) == base else None
    except ValueError:
        return None


def parse_target(target: str) -> tuple[str, dict[str, list[str]]]:
    """Split a request target into (raw path, query). Non-UTF-8 bytes survive as surrogates."""
    path, _, query = target.partition("?")
    try:
        parsed = parse_qs(query, keep_blank_values=True, errors="surrogateescape", max_num_fields=50)
    except ValueError:
        raise HttpError(400, "Too many query parameters") from None
    return path, parsed


class _DeadlineSocketReader(io.RawIOBase):
    """Socket reader with one deadline for a whole phase, so slow senders cannot hold a thread."""

    def __init__(self, sock: socket.socket) -> None:
        super().__init__()
        self._sock = sock
        self.deadline = time.monotonic() + HEADER_SECONDS

    def readable(self) -> bool:
        return True

    def readinto(self, buf: Any) -> int:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("request took too long")
        self._sock.settimeout(remaining)
        return self._sock.recv_into(buf)


class BaseHandler(BaseHTTPRequestHandler):
    """Reads requests with limits and always answers in JSON on failure."""

    protocol_version = "HTTP/1.1"
    server_version = "Vani"
    sys_version = ""
    csp = "default-src 'self'"
    _responded = False
    _send_body = True
    _body_left = 0

    def dispatch(self, method: str) -> None:
        raise NotImplementedError

    def setup(self) -> None:
        super().setup()
        self.rfile.close()
        self._raw = _DeadlineSocketReader(self.connection)
        self.rfile = io.BufferedReader(self._raw, FILE_CHUNK)
        self._first = True

    def handle_one_request(self) -> None:
        self._responded = False
        self._body_left = 0
        self._raw.deadline = time.monotonic() + (HEADER_SECONDS if self._first else IDLE_SECONDS)
        self._first = False
        try:
            # Wait for the first byte with the idle allowance, then time the headers.
            if not self.rfile.peek(1):
                self.close_connection = True
                return
            self._raw.deadline = time.monotonic() + HEADER_SECONDS
            super().handle_one_request()
        except (TimeoutError, ConnectionError, ssl.SSLError):
            self.close_connection = True

    def _run(self) -> None:
        self._send_body = self.command != "HEAD"
        try:
            lengths = self.headers.get_all("Content-Length") or ["0"]
            if self.headers.get("Transfer-Encoding"):
                self._body_left = 1  # unknown amount follows: the connection must close
                raise HttpError(411, "Chunked uploads are not supported; send Content-Length")
            if len(set(lengths)) != 1 or not re.fullmatch(r"[0-9]{1,15}", lengths[0].strip()):
                self._body_left = 1
                raise HttpError(400, "Invalid Content-Length")
            self._body_left = int(lengths[0])
            self.dispatch("GET" if self.command == "HEAD" else self.command)
        except HttpError as exc:
            self._fail(exc)
        except (ConnectionError, ssl.SSLError):
            self.close_connection = True
        except TimeoutError:
            self._fail(HttpError(408, "The request took too long"))
            self.close_connection = True
        except Exception as exc:  # noqa: BLE001 - last line of defence: always log and answer
            self.log_exception(exc)
            self._fail(HttpError(500, "Internal server error. Details are in the server log."))
            self.close_connection = True
        finally:
            if self._body_left > 0:  # unread bytes must never be parsed as the next request
                self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _run

    def _fail(self, exc: HttpError) -> None:
        if self._responded:  # headers are already out: only closing is honest
            self.close_connection = True
            return
        try:
            self.send_json({"error": exc.message, **exc.extra}, exc.status, exc.headers)
        except OSError:
            self.close_connection = True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Errors raised inside http.server (bad request line, unknown method), as JSON."""
        self.close_connection = True
        self._send_body = getattr(self, "command", "") != "HEAD"
        text = self.responses.get(code, ("Request failed",))[0]
        try:
            self.send_json({"error": str(text)}, int(code))
        except OSError:
            pass

    def log_exception(self, exc: BaseException) -> None:
        path = urlsplit(getattr(self, "path", "")).path
        sys.stderr.write(f"[vani-http] ERROR {getattr(self, 'command', '')} {path!a}: {exc!a}\n")
        traceback.print_exception(type(exc), exc, exc.__traceback__)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("VANI_QUIET_LOGS") != "1":
            text = re.sub(r"[^\x20-\x7e]", "?", format % args)
            sys.stderr.write(f"[vani-http] {self.address_string()} - {text}\n")

    # Reading

    def copy_body(self, out: Any, limit: int, seconds: float = BODY_SECONDS) -> int:
        """Stream the request body into out without holding it in memory."""
        if self._body_left > limit:
            raise HttpError(413, f"Request is too large (limit {limit // 1024} KB)")
        self._raw.deadline = time.monotonic() + seconds
        total = 0
        while self._body_left > 0:
            chunk = self.rfile.read1(min(FILE_CHUNK, self._body_left))
            if not chunk:
                raise HttpError(400, "The request body ended early")
            self._body_left -= len(chunk)
            total += len(chunk)
            out.write(chunk)
        return total

    def read_json(self, limit: int = JSON_LIMIT) -> dict[str, Any]:
        buf = io.BytesIO()
        self.copy_body(buf, limit)
        raw = buf.getvalue()
        if not raw.strip():
            return {}
        try:
            text = raw.decode("utf-8")
            data = json.loads(text)
            if "\\u" in text:
                json.dumps(data, ensure_ascii=False).encode("utf-8")  # rejects lone surrogates
        except (ValueError, RecursionError):
            raise HttpError(400, "Invalid JSON body") from None
        if not isinstance(data, dict):
            raise HttpError(400, "The JSON body must be an object")
        return data

    # Writing

    def begin(self, status: int, ctype: str, length: int | None, headers: dict[str, Any] | None = None) -> None:
        merged: dict[str, Any] = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "same-origin",
            "Cross-Origin-Resource-Policy": "same-origin",
            "Content-Security-Policy": self.csp,
        }
        merged.update(headers or {})
        self.connection.settimeout(WRITE_SECONDS)
        if self._body_left > 0:
            self.close_connection = True
        self._responded = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if length is not None:
            self.send_header("Content-Length", str(length))
        for key, value in merged.items():
            for line in value if isinstance(value, list) else [value]:
                self.send_header(key, re.sub(r"[\r\n]", "", line))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def send_bytes(self, data: bytes, ctype: str, status: int = 200, headers: dict[str, Any] | None = None) -> None:
        self.begin(status, ctype, len(data), headers)
        if self._send_body:
            self.wfile.write(data)

    def send_json(self, payload: Any, status: int = 200, headers: dict[str, Any] | None = None) -> None:
        # "replace" keeps one odd file name from breaking a whole listing.
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
        out = dict(headers or {})
        request_headers = getattr(self, "headers", None)
        if len(body) > GZIP_MIN:
            out["Vary"] = "Accept-Encoding"
            if request_headers and re.search(r"\bgzip\b(?!\s*;\s*q=0(\.0*)?\s*(,|$))", request_headers.get("Accept-Encoding", "")):
                body = gzip.compress(body, 5)
                out["Content-Encoding"] = "gzip"
        self.send_bytes(body, "application/json; charset=utf-8", status, out)

    def redirect(self, location: str) -> None:
        self.send_bytes(b"", "text/plain; charset=utf-8", 303, {"Location": location})

    def send_file(
        self,
        path: str,
        ctype: str | None = None,
        *,
        download_name: str | None = None,
        cache: str = "no-store",
    ) -> None:
        """Stream a file, with Range and ETag support and constant memory use."""
        try:
            f = open(path, "rb")  # noqa: SIM115 - closed below
        except OSError:
            raise HttpError(404, "File not found") from None
        with f:
            st = os.fstat(f.fileno())
            size = st.st_size
            ctype = ctype or mimetypes.guess_type(path)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
                ctype += "; charset=utf-8"
            etag = f'"{st.st_mtime_ns:x}-{size:x}"'
            headers = {"Accept-Ranges": "bytes", "Cache-Control": cache, "ETag": etag}
            if download_name is not None:
                headers["Content-Disposition"] = content_disposition(download_name)
            if etag in [t.strip() for t in self.headers.get("If-None-Match", "").split(",")]:
                self.begin(304, ctype, None, headers)
                return
            wanted = self.headers.get("Range")
            if self.headers.get("If-Range") not in (None, etag):
                wanted = None
            rng = parse_range(wanted, size)
            start, end = rng or (0, size - 1)
            if rng:
                headers["Content-Range"] = f"bytes {start}-{end}/{size}"
            left = end - start + 1
            self.begin(206 if rng else 200, ctype, left, headers)
            if not self._send_body:
                return
            f.seek(start)
            while left > 0:
                chunk = f.read(min(FILE_CHUNK, left))
                if not chunk:  # the file shrank while being sent
                    self.close_connection = True
                    return
                self.wfile.write(chunk)
                left -= len(chunk)


# ── Listening server ────────────────────────────────────────────────────────


class VaniHTTPServer(ThreadingHTTPServer):
    """Threaded server whose accept loop never waits on a client."""

    daemon_threads = True
    block_on_close = False
    request_queue_size = 128

    def __init__(self, address: tuple[str, int], handler: type, tls: ssl.SSLContext | None = None) -> None:
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        self.tls = tls
        self._conn_lock = threading.Lock()
        self._conns: dict[str, int] = {}
        super().__init__(address, handler)

    def server_bind(self) -> None:
        # HTTPServer.server_bind does a reverse DNS lookup, which can hang on an isolated LAN.
        socketserver.TCPServer.server_bind(self)
        self.server_name = str(self.server_address[0])
        self.server_port = int(self.server_address[1])

    def process_request(self, request: Any, client_address: Any) -> None:
        ip = client_address[0]
        with self._conn_lock:
            # Loopback (Asterisk, health checks) is never turned away.
            full = ip not in LOOPBACK and (
                self._conns.get(ip, 0) >= MAX_CONNECTIONS_PER_IP
                or sum(self._conns.values()) >= MAX_CONNECTIONS
            )
            if not full:
                self._conns[ip] = self._conns.get(ip, 0) + 1
        if full:
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._release(ip)
            raise

    def _release(self, ip: str) -> None:
        with self._conn_lock:
            left = self._conns.get(ip, 1) - 1
            if left > 0:
                self._conns[ip] = left
            else:
                self._conns.pop(ip, None)

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            if self.tls is not None:
                # Handshake here, in the worker thread, so an idle client blocks nobody else.
                try:
                    request.settimeout(TLS_HANDSHAKE_SECONDS)
                    request = self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                    request.do_handshake()
                except (OSError, ValueError):
                    self.shutdown_request(request)
                    return
            super().process_request_thread(request, client_address)
        finally:
            self._release(client_address[0])

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError, ssl.SSLError)):
            super().handle_error(request, client_address)
