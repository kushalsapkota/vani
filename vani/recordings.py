"""Call recording archive: browse, search, stream, organize, look up and recoverable delete.

Rules this module keeps:
* Nothing outside the recordings directory is ever read or changed. Paths are walked one
  component at a time without following symlinks.
* A recording that is still being written is never moved or deleted.
* No operation overwrites an existing file, and "delete" means "move to .trash".
* One broken, vanished or oddly named file never breaks a listing.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import datetime
import errno
import fcntl
import functools
import os
import re
import signal
import sqlite3
import stat
import struct
import threading
import time
from typing import Any, Callable, Iterable, Iterator
from urllib.parse import parse_qs, quote

AUDIO_EXTS = (".wav", ".wav16", ".mp3")
TRASH_DIR = ".trash"

DELETE_SETTLE_SEC = 60
ORGANIZE_SETTLE_SEC = 300
# The dialplan uploads triage audio by its original path, possibly from the hangup handler.
TRIAGE_SETTLE_SEC = 3600

DEFAULT_LIMIT = 200
MAX_LIMIT = 500
CHUNK_SIZE = 64 * 1024

_REFRESH_SEC = 0.5  # how long a listing may lag behind the disk
_RACY_NS = 2_000_000_000  # a directory changed this close to its scan is scanned again
_HOT_SEC = 600  # files this young are re-checked for growth on every refresh

# Columns of other modules that hold recording paths (skipped when absent).
_LINK_COLUMNS = (("triage_notes", "audio_path"), ("call_logs", "recording_path"))
# WAV codecs browsers decode: PCM, float, A-law, mu-law, extensible.
_PLAYABLE_TAGS = {1, 3, 6, 7, 0xFFFE}

_UID = r"(?:[A-Za-z][\w-]*-)?\d{9,}\.\d+"
_CALL_NAME = re.compile(
    rf"^(?P<caller>.*?)[-_](?P<dialed>\*?\d{{2,15}})_(?P<ts>\d{{8}}-\d{{6}})(?:_(?P<uid>{_UID}))?(?:_\d+)?$",
    re.ASCII | re.DOTALL,
)
_TRIAGE_NAME = re.compile(
    rf"^triage-(?:(?P<uid>{_UID})|(?P<hex>[0-9a-f]{{10}}))(?:_\d+)?$", re.ASCII
)
_DAY = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", re.ASCII)
_RANGE = re.compile(r"^\s*bytes\s*=\s*(\d{0,18})\s*-\s*(\d{0,18})\s*$", re.ASCII | re.IGNORECASE)

AuditCallback = Callable[[str, str, str, str, str], Any]


class RecordingError(Exception):
    """A failure to report to the client: str(e) is the message, e.status the HTTP status."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _not_found() -> RecordingError:
    return RecordingError("Recording not found.", 404)


# ---------------------------------------------------------------- pure helpers


def parse_query(query: str) -> dict[str, str]:
    """First value of each parameter, keeping bytes that are not valid UTF-8."""
    parsed = parse_qs(query, keep_blank_values=True, errors="surrogateescape")
    return {k: v[0] for k, v in parsed.items()}


def _db_errors(method: Callable[..., Any]) -> Callable[..., Any]:
    """Report a database failure as a 503 the client can show."""

    @functools.wraps(method)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except sqlite3.Error as exc:
            raise RecordingError("The database is unavailable. Try again.", 503) from exc

    return wrapper


def display(text: str) -> str:
    """A file name that is safe to encode as UTF-8 (undecodable bytes become U+FFFD)."""
    return os.fsencode(text).decode("utf-8", "replace")


def normalize_number(number: str) -> str:
    """Comparable digits: +977 984-1000100, 009779841000100 and 9841000100 are one caller."""
    digits = re.sub(r"[^0-9]", "", str(number or ""))
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("977") and len(digits) >= 11:
        digits = digits[3:]
    if digits.startswith("0") and len(digits) >= 8:
        digits = digits[1:]
    return digits if len(digits) >= 2 else ""


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Inclusive (start, end) of a single byte range; None means "send the whole file".

    Malformed and multi-part ranges are ignored, as RFC 9110 allows. Raises RecordingError
    with status 416 when the range lies outside the file.
    """
    match = _RANGE.match(header or "")
    if not match or match.groups() == ("", ""):
        return None
    first, last = match.groups()
    if first == "":
        start, end = max(0, size - int(last)), size - 1
        if int(last) == 0:
            start = size
    else:
        start = int(first)
        if last and int(last) < start:
            return None
        end = min(int(last), size - 1) if last else size - 1
    if start >= size:
        raise RecordingError("Requested range is outside the recording.", 416)
    return start, end


def content_disposition(name: str) -> str:
    shown = display(name)
    ascii_name = re.sub(r"[^A-Za-z0-9._+-]", "_", shown)
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(shown, safe='')}"


def _valid_day(text: str) -> datetime.date | None:
    try:
        return datetime.datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def _day_filter(text: str, label: str) -> str:
    if text and not (_DAY.fullmatch(text) and _valid_day(text)):
        raise RecordingError(f"The {label} date must look like 2026-12-28.")
    return text


def _week_of(day: datetime.date) -> str:
    iso = day.isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _is_audio(name: str) -> bool:
    return not name.startswith(".") and name.lower().endswith(AUDIO_EXTS)


# ------------------------------------------------------------------------ WAV


class WavInfo:
    """Where the audio sits in a WAV file, plus a corrected header when the stored one is wrong.

    Asterisk fills in the sizes only when it closes the file, so a recording in progress, or
    one cut short by a crash, claims to hold zero bytes of audio and players show nothing.
    """

    __slots__ = ("data_offset", "data_len", "duration", "playable", "header")

    def __init__(self, fmt: bytes, data_offset: int, declared: int, size: int) -> None:
        tag, _channels, _rate, byte_rate, block = struct.unpack("<HHIIH", fmt[:14])
        available = max(0, size - data_offset)
        broken = declared > available or (declared == 0 and available > 0)
        length = available if broken else declared
        if broken and block:
            length -= length % block
        self.data_offset = data_offset
        self.data_len = length
        self.duration = round(length / byte_rate, 2) if byte_rate else 0.0
        self.playable = tag in _PLAYABLE_TAGS and length > 0
        self.header: bytes | None = None
        if broken and length + len(fmt) + 20 < 2**32:
            pad = b"\0" * (len(fmt) % 2)
            chunk = b"fmt " + struct.pack("<I", len(fmt)) + fmt + pad
            riff_size = 4 + len(chunk) + 8 + length
            self.header = (
                b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + chunk
                + b"data" + struct.pack("<I", length)
            )


def read_wav(fd: int, size: int) -> WavInfo | None:
    """Parse the headers of an open WAV file; None if it is not a usable WAV."""
    head = os.pread(fd, 12, 0)
    if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return None
    offset, fmt = 12, b""
    for _ in range(64):
        chunk = os.pread(fd, 8, offset)
        if len(chunk) < 8:
            return None
        kind, length = chunk[:4], struct.unpack("<I", chunk[4:])[0]
        offset += 8
        if kind == b"data":
            if len(fmt) < 14:
                return None
            if length == 0 and os.pread(fd, 4, offset) in (b"LIST", b"id3 ", b"fact"):
                size = offset  # really empty: metadata follows, not audio
            return WavInfo(fmt, offset, length, size)
        if kind == b"fmt ":
            if not 14 <= length <= 1024:
                return None
            fmt = os.pread(fd, length, offset)
        offset += length + (length & 1)
    return None


def _has_writer(fd: int) -> bool | None:
    """Whether any process has this file open for writing; None when the kernel will not say.

    Linux refuses a read lease on a file with a writer. Taking one needs ownership of the file
    (or CAP_LEASE, which Docker withholds from root) and a local filesystem, so callers must
    also check the modification time.
    """
    owner = os.fstat(fd).st_uid
    # Recordings belong to the asterisk user. Root borrows that identity for file access, in
    # this thread only.
    borrow = os.geteuid() == 0 and owner != 0
    libc = ctypes.CDLL(None) if borrow else None
    if libc:
        libc.setfsuid(owner)
    try:
        # A lease break would send SIGIO, which kills the process by default; SIGURG is ignored.
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
    except (OSError, AttributeError) as exc:
        return True if getattr(exc, "errno", None) == errno.EAGAIN else None
    else:
        with contextlib.suppress(OSError):
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        return False
    finally:
        if libc:
            libc.setfsuid(0)


# ------------------------------------------------------------------ streaming


class RecordingStream:
    """An open recording ready to send: status, headers and body. Use as a context manager."""

    def __init__(
        self, fd: int, status: int, headers: list[tuple[str, str]],
        prefix: bytes, file_offset: int, file_len: int,
    ) -> None:
        self._fd = fd
        self.status = status
        self.headers = headers
        self._prefix = prefix
        self._offset = file_offset
        self._len = file_len

    def __enter__(self) -> "RecordingStream":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def chunks(self) -> Iterator[bytes]:
        if self._prefix:
            yield self._prefix
        offset, left = self._offset, self._len
        while left > 0:
            data = os.pread(self._fd, min(CHUNK_SIZE, left), offset)
            if not data:
                raise EOFError("recording became shorter while it was being sent")
            yield data
            offset += len(data)
            left -= len(data)

    def write_to(self, out: Any) -> bool:
        """Send the body. False means it is incomplete and the connection must be closed."""
        try:
            for data in self.chunks():
                out.write(data)
            return True
        except (OSError, EOFError):
            return False


# ---------------------------------------------------------------------- index


class _Entry:
    __slots__ = (
        "rel", "name", "size", "mtime_ns", "day", "caller", "number", "dialed",
        "started_at", "call_id", "kind", "search", "wav", "wav_key",
    )

    def __init__(self, rel: str, name: str, size: int, mtime_ns: int) -> None:
        self.rel = rel
        self.name = name
        self.size = size
        self.mtime_ns = mtime_ns
        self.caller = self.dialed = self.call_id = ""
        self.started_at: int | None = None
        self.kind = "other"
        self.wav: WavInfo | None = None
        self.wav_key: tuple[int, int] | None = None
        self.search = display(rel).lower()

        stem = name.rsplit(".", 1)[0]
        named_day = ""
        if match := _CALL_NAME.match(stem):
            try:
                when = datetime.datetime.strptime(match["ts"], "%Y%m%d-%H%M%S")
                self.started_at = int(when.timestamp())
                named_day = when.strftime("%Y-%m-%d")
            except (ValueError, OverflowError):
                pass
            self.kind = "call"
            self.caller = display(match["caller"])
            self.dialed = match["dialed"]
            self.call_id = match["uid"] or ""
        elif match := _TRIAGE_NAME.match(stem):
            self.kind = "triage"
            self.call_id = match["uid"] or f"triage-{match['hex']}"
        self.number = normalize_number(self.caller)
        folder_day = next((d for d in _DAY.findall(rel[: -len(name)]) if _valid_day(d)), "")
        # Empty when neither the folder nor the name gives a date.
        self.day = folder_day or named_day

    @property
    def key(self) -> tuple[int, str]:
        return (self.mtime_ns, self.rel)

    @property
    def any_day(self) -> str:
        return self.day or time.strftime("%Y-%m-%d", time.localtime(self.mtime_ns // 10**9))


class _Dir:
    __slots__ = ("mtime_ns", "scanned_ns", "files", "subdirs", "bytes")

    def __init__(self) -> None:
        self.mtime_ns = -1
        self.scanned_ns = 0
        self.files: dict[str, _Entry] = {}
        self.subdirs: list[str] = []
        self.bytes = 0


class _Snapshot:
    """An immutable view of the archive; readers use it without holding a lock."""

    def __init__(self, dirs: dict[str, _Dir]) -> None:
        self.entries = sorted(
            (e for d in dirs.values() for e in d.files.values()), key=lambda e: e.key, reverse=True
        )
        self.by_rel = {e.rel: e for e in self.entries}
        self.children: dict[str, list[str]] = {p: list(d.subdirs) for p, d in dirs.items()}
        self.totals: dict[str, list[int]] = {}  # folder -> [files, bytes], subfolders included
        for path, d in dirs.items():
            if not d.files:
                continue
            while True:
                total = self.totals.setdefault(path, [0, 0])
                total[0] += len(d.files)
                total[1] += d.bytes
                if not path:
                    break
                path = path.rpartition("/")[0]
        self._by_name: dict[str, list[str]] | None = None

    def by_name(self, name: str) -> list[str]:
        if self._by_name is None:
            names: dict[str, list[str]] = {}
            for e in self.entries:
                names.setdefault(e.name, []).append(e.rel)
            self._by_name = names
        return self._by_name.get(name, [])


class RecordingArchive:
    """All access to one recordings directory. Thread-safe; keep one instance per server."""

    def __init__(self, root: str, db: Any = None, audit: AuditCallback | None = None) -> None:
        self.root = os.path.abspath(root)
        self._db = db
        self._audit = audit
        self._index_lock = threading.Lock()
        self._dirs: dict[str, _Dir] = {}
        self._snapshot = _Snapshot({})
        self._checked = float("-inf")
        self._file_lock = threading.RLock()  # held for each single move
        self._organizing = threading.Lock()
        if db is not None:
            self._init_schema()

    # ------------------------------------------------------------- database

    def _init_schema(self) -> None:
        with self._db.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS recording_trash (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_path BLOB NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    recorded_at INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    deleted_by TEXT NOT NULL DEFAULT '',
                    deleted_ip TEXT NOT NULL DEFAULT '',
                    deleted_at INTEGER NOT NULL,
                    closed_by TEXT NOT NULL DEFAULT '',
                    closed_at INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            # Settle deletions that a crash interrupted between the record and the move.
            for row in conn.execute(
                "SELECT id, original_path FROM recording_trash WHERE state = 'PENDING'"
            ).fetchall():
                moved = os.path.lexists(
                    os.path.join(self.root, *self._trash_parts(row[0], os.fsdecode(row[1])))
                )
                conn.execute(
                    "UPDATE recording_trash SET state = ? WHERE id = ?",
                    ("TRASHED" if moved else "FAILED", row[0]),
                )

    def _read(self, sql: str, args: Iterable[Any] = ()) -> list[Any]:
        # A separate connection: searching the archive never delays storing a call.
        with self._db.reader() as conn:
            return conn.execute(sql, tuple(args)).fetchall()

    def _link_columns(self) -> list[tuple[str, str]]:
        if self._db is None:
            return []
        return [
            (table, column)
            for table, column in _LINK_COLUMNS
            if any(r[1] == column for r in self._read(f"PRAGMA table_info({table})"))
        ]

    def _stored_forms(self, rel: str) -> list[str]:
        """Every spelling under which another module may have stored this recording."""
        forms = [os.path.join(self.root, rel), os.path.join(os.path.realpath(self.root), rel), rel]
        # SQLite text cannot hold undecodable names, so no link to them can exist.
        return [f for f in dict.fromkeys(forms) if display(f) == f]

    def _update_links(self, old: str, new: str) -> int:
        """Point stored paths at a moved recording, keeping absolute or relative style."""
        olds, news = self._stored_forms(old), self._stored_forms(new)
        columns = self._link_columns()
        if not columns or len(olds) != len(news):
            return 0
        changed = 0
        with self._db.transaction() as conn:
            for table, column in columns:
                for before, after in zip(olds, news):
                    changed += conn.execute(
                        f"UPDATE {table} SET {column} = ? WHERE {column} = ?", (after, before)
                    ).rowcount
        return changed

    def _linked_paths(self) -> set[str]:
        linked: set[str] = set()
        for table, column in self._link_columns():
            for (path,) in self._read(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != ''"
            ):
                if rel := self.to_rel(path):
                    linked.add(rel)
        return linked

    def _locate(self, stored: str, snap: _Snapshot) -> str | None:
        """Current place of a stored path, even if the file was moved behind our back."""
        rel = self.to_rel(stored)
        if rel in snap.by_rel:
            return rel
        same_name = snap.by_name(os.path.basename(stored))
        return same_name[0] if len(same_name) == 1 else None

    def _linked_by_number(self, digits: str, snap: _Snapshot, exact: bool) -> set[str]:
        """Recordings whose call or triage record names this caller."""
        if not digits:
            return set()
        found = set()
        for table, column in self._link_columns():
            rows = self._read(
                f"SELECT caller, {column} FROM {table} WHERE {column} IS NOT NULL AND {column} != '' "
                "AND replace(replace(replace(replace(caller, ' ', ''), '-', ''), '(', ''), ')', '') LIKE ?",
                (f"%{digits}%",),
            )
            for caller, path in rows:
                if exact and normalize_number(caller) != digits:
                    continue
                if rel := self._locate(path, snap):
                    found.add(rel)
        return found

    def _audit_or_fail(self, user: str, action: str, target: str, detail: str, ip: str) -> None:
        if self._audit is None:
            return
        try:
            stored = self._audit(user, action, target, detail, ip) is not False
        except Exception:  # noqa: BLE001 - any callback failure means there is no record
            stored = False
        if not stored:
            raise RecordingError("The audit log is unavailable, so nothing was changed.", 503)

    def _audit_quietly(self, user: str, action: str, target: str, detail: str, ip: str) -> None:
        """For events that already happened: an audit failure must not misreport them."""
        with contextlib.suppress(Exception):
            if self._audit is not None:
                self._audit(user, action, target, detail, ip)

    # ---------------------------------------------------------------- paths

    @staticmethod
    def _parts(rel: str) -> list[str]:
        """Path components, refusing anything absolute, upward, hidden or malformed."""
        if not isinstance(rel, str) or not rel or "\0" in rel or rel.startswith("/"):
            raise _not_found()
        parts = [p for p in rel.split("/") if p]
        if not parts or any(p.startswith(".") for p in parts):
            raise _not_found()
        return parts

    def to_rel(self, path: str) -> str | None:
        """Relative path of a stored path, or None if it is not inside the archive."""
        path = str(path or "")
        if not path or "\0" in path:
            return None
        if os.path.isabs(path):
            real_root = os.path.realpath(self.root)
            for base, full in (
                (self.root, os.path.normpath(path)),
                (real_root, os.path.normpath(path)),
                (real_root, os.path.realpath(path)),
            ):
                if full.startswith(base.rstrip("/") + "/"):
                    path = full[len(base.rstrip("/")) + 1 :]
                    break
            else:
                return None
        try:
            return "/".join(self._parts(path))
        except RecordingError:
            return None

    def _open_dir(self, parts: Iterable[str], create: bool = False) -> int:
        """Open a directory under the root without following symlinks inside it."""
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts:
                if create:
                    top = os.fstat(fd)
                    try:
                        mode = 0o700 if part == TRASH_DIR else stat.S_IMODE(top.st_mode) | 0o700
                        os.mkdir(part, mode, dir_fd=fd)
                        if os.geteuid() == 0:
                            # Asterisk runs as another user and must be able to record here.
                            os.chown(part, top.st_uid, top.st_gid, dir_fd=fd, follow_symlinks=False)
                    except FileExistsError:
                        pass
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _open_file(self, parts: list[str]) -> tuple[int, os.stat_result]:
        try:
            parent = self._open_dir(parts[:-1])
            try:
                # O_NONBLOCK: opening a FIFO planted in the folder must not hang the server.
                fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            finally:
                os.close(parent)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM, errno.EIO, errno.EMFILE, errno.ENFILE):
                raise RecordingError("The recording cannot be read right now.", 503) from exc
            raise _not_found() from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise _not_found()
        return fd, st

    def _resolve(self, path: str) -> list[str]:
        """Components of a requested recording, accepting the display form of odd names."""
        parts = self._parts(path)
        if not _is_audio(parts[-1]):
            raise _not_found()
        if "\ufffd" in path:
            shown = "/".join(parts)
            matches = [e.rel for e in self._refresh().entries if display(e.rel) == shown]
            if len(matches) == 1:
                return matches[0].split("/")
        return parts

    def _move(self, src: list[str], dst_dir: list[str], name: str) -> str:
        """Move a file without ever replacing another one; returns the name it got."""
        src_fd = self._open_dir(src[:-1])
        try:
            dst_fd = self._open_dir(dst_dir, create=True)
            try:
                base, ext = os.path.splitext(name)
                for n in range(10_000):
                    target = f"{base}_{n}{ext}" if n else name
                    try:
                        # link() fails if the target exists; rename() would destroy it.
                        os.link(src[-1], target, src_dir_fd=src_fd, dst_dir_fd=dst_fd, follow_symlinks=False)
                    except FileExistsError:
                        continue
                    except OSError as exc:
                        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK):
                            raise
                        # No hard links on this filesystem; _file_lock covers our own moves.
                        try:
                            os.stat(target, dir_fd=dst_fd, follow_symlinks=False)
                            continue
                        except FileNotFoundError:
                            os.rename(src[-1], target, src_dir_fd=src_fd, dst_dir_fd=dst_fd)
                            return target
                    try:
                        os.unlink(src[-1], dir_fd=src_fd)
                    except OSError:
                        os.unlink(target, dir_fd=dst_fd)
                        raise
                    return target
                raise FileExistsError(errno.EEXIST, "too many files with this name", name)
            finally:
                os.close(dst_fd)
        finally:
            os.close(src_fd)

    def _remove_empty(self, parts: list[str], keep: Iterable[str] = ()) -> None:
        """Remove a folder and its parents while they are empty."""
        while parts and "/".join(parts) not in keep:
            try:
                parent = self._open_dir(parts[:-1])
                try:
                    os.rmdir(parts[-1], dir_fd=parent)
                finally:
                    os.close(parent)
            except OSError:
                return
            parts = parts[:-1]

    @staticmethod
    def _is_active(fd: int, st: os.stat_result, settle: float) -> bool:
        return abs(time.time() - st.st_mtime) < settle or _has_writer(fd) is True

    # ---------------------------------------------------------------- index

    def warm(self) -> int:
        """Build the index ahead of the first request; returns the number of recordings."""
        return len(self._refresh().entries)

    def _refresh(self) -> _Snapshot:
        if time.monotonic() - self._checked < _REFRESH_SEC:
            return self._snapshot
        with self._index_lock:
            if time.monotonic() - self._checked < _REFRESH_SEC:
                return self._snapshot
            started = time.monotonic()
            found: dict[str, _Dir] = {}
            changed = False
            pending = [""]
            while pending:
                path = pending.pop()
                full = os.path.join(self.root, path) if path else self.root
                try:
                    st = os.stat(full) if not path else os.lstat(full)
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                    known = self._dirs.get(path)
                    if (
                        known is None
                        or known.mtime_ns != st.st_mtime_ns
                        or known.scanned_ns - known.mtime_ns < _RACY_NS
                    ):
                        current, differs = self._scan(path, full, known)
                        changed |= differs
                    else:
                        current = known
                        changed |= self._recheck_hot(full, known)
                except OSError:
                    continue  # vanished or unreadable: leave it out, keep the rest
                found[path] = current
                pending.extend(current.subdirs)
            if changed or found.keys() != self._dirs.keys():
                self._snapshot = _Snapshot(found)
            self._dirs = found
            self._checked = started
            return self._snapshot

    @staticmethod
    def _scan(path: str, full: str, known: _Dir | None) -> tuple[_Dir, bool]:
        new = _Dir()
        new.scanned_ns = time.time_ns()
        new.mtime_ns = os.stat(full).st_mtime_ns
        old_files = known.files if known else {}
        differs = known is None
        with os.scandir(full) as listing:
            for item in listing:
                if item.name.startswith("."):
                    continue
                rel = f"{path}/{item.name}" if path else item.name
                try:
                    if item.is_dir(follow_symlinks=False):
                        new.subdirs.append(rel)
                        continue
                    if not _is_audio(item.name) or not item.is_file(follow_symlinks=False):
                        continue
                    st = item.stat(follow_symlinks=False)
                except OSError:
                    continue
                entry = old_files.get(item.name)
                if entry is None or entry.size != st.st_size or entry.mtime_ns != st.st_mtime_ns:
                    # New object, never an update in place: older snapshots stay consistent.
                    entry = _Entry(rel, item.name, st.st_size, st.st_mtime_ns)
                    differs = True
                new.files[item.name] = entry
                new.bytes += entry.size
        differs = differs or len(old_files) != len(new.files)
        return new, differs or (known is not None and set(known.subdirs) != set(new.subdirs))

    @staticmethod
    def _recheck_hot(full: str, known: _Dir) -> bool:
        """Files being written grow without touching their directory."""
        limit = time.time_ns() - _HOT_SEC * 10**9
        changed = False
        for name, entry in list(known.files.items()):
            if entry.mtime_ns < limit:
                continue
            try:
                st = os.lstat(os.path.join(full, name))
            except OSError:
                continue  # the directory change is picked up on the next refresh
            if st.st_size != entry.size or st.st_mtime_ns != entry.mtime_ns:
                known.files[name] = _Entry(entry.rel, name, st.st_size, st.st_mtime_ns)
                known.bytes += st.st_size - entry.size
                changed = True
        return changed

    def _forget(self) -> None:
        self._checked = float("-inf")

    # ------------------------------------------------------------- listings

    def _item(self, entry: _Entry, links: dict[str, tuple[str, str, str]]) -> dict[str, Any] | None:
        full = os.path.join(self.root, entry.rel)
        try:
            st = os.lstat(full)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        age = abs(time.time() - st.st_mtime)
        key = (st.st_mtime_ns, st.st_size)
        in_progress = False
        if entry.wav_key != key or age < TRIAGE_SETTLE_SEC:
            try:
                fd = os.open(full, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except OSError:
                pass
            else:
                try:
                    if entry.wav_key != key:
                        is_mp3 = entry.name.lower().endswith(".mp3")
                        entry.wav = None if is_mp3 else read_wav(fd, st.st_size)
                        entry.wav_key = key
                    if age < TRIAGE_SETTLE_SEC:
                        writer = _has_writer(fd)
                        in_progress = age < 15 if writer is None else writer
                except (OSError, struct.error):
                    pass
                finally:
                    os.close(fd)
        wav = entry.wav
        caller, dialed, call_id = links.get(entry.rel, ("", "", ""))
        shown = display(entry.rel)
        return {
            "name": display(entry.name),
            "filename": display(entry.name),
            "path": shown,
            "url": "/api/recordings/file?path=" + quote(os.fsencode(entry.rel)),
            "date": entry.any_day,
            "size_bytes": st.st_size,
            "duration_sec": wav.duration if wav else 0.0,
            "mtime": int(st.st_mtime),
            "started_at": entry.started_at,
            "caller": caller or entry.caller,
            "dialed_number": dialed or entry.dialed,
            "call_id": call_id or entry.call_id,
            "kind": entry.kind,
            "in_progress": in_progress,
            "playable": wav.playable if wav else entry.name.lower().endswith(".mp3") and st.st_size > 0,
        }

    def _items(self, entries: list[_Entry]) -> list[dict[str, Any]]:
        """Describe one page of recordings, adding caller details known only to the database."""
        links: dict[str, tuple[str, str, str]] = {}
        spelled = {form: e.rel for e in entries for form in self._stored_forms(e.rel)}
        forms = list(spelled)
        try:
            for table, column in self._link_columns():
                for i in range(0, len(forms), 500):
                    part = forms[i : i + 500]
                    for row in self._read(
                        f"SELECT {column}, caller, dialed_number, call_id FROM {table} "
                        f"WHERE {column} IN ({','.join('?' * len(part))})",
                        part,
                    ):
                        links[spelled[row[0]]] = (row[1] or "", row[2] or "", row[3] or "")
        except sqlite3.Error:
            pass  # the files are still worth listing
        return [item for e in entries if (item := self._item(e, links))]

    def _page(self, entries: list[_Entry], limit: int, cursor: str) -> tuple[list[dict[str, Any]], str | None]:
        """Newest first. The cursor names a file, so new recordings do not shift the pages."""
        try:
            limit = max(1, min(int(limit), MAX_LIMIT))
        except (TypeError, ValueError):
            raise RecordingError("The limit must be a number.") from None
        if cursor:
            try:
                raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
                stamp, _, name = raw.partition(b":")
                after = (int(stamp), os.fsdecode(name))
            except ValueError:
                raise RecordingError("The page cursor is not valid.") from None
            entries = [e for e in entries if e.key < after]
        page = entries[:limit]
        following = None
        if len(entries) > limit:
            last = page[-1]
            raw = str(last.mtime_ns).encode() + b":" + os.fsencode(last.rel)
            following = base64.urlsafe_b64encode(raw).decode("ascii")
        return self._items(page), following

    def _filter(
        self, snap: _Snapshot, q: str, date_from: str, date_to: str
    ) -> list[_Entry]:
        date_from = _day_filter(date_from.strip(), "start")
        date_to = _day_filter(date_to.strip(), "end")
        entries = snap.entries
        for term in q.lower().split():
            linked: set[str] = set()
            digits = re.sub(r"[+()-]", "", term)
            if re.fullmatch(r"[0-9]{3,20}", digits):
                with contextlib.suppress(sqlite3.Error):
                    linked = self._linked_by_number(digits, snap, exact=False)
            entries = [e for e in entries if term in e.search or e.rel in linked]
        if date_from or date_to:
            entries = [e for e in entries if (date_from or "0") <= e.any_day <= (date_to or "9")]
        return entries

    def browse(
        self, path: str = "", mode: str = "weekly", q: str = "", limit: int = DEFAULT_LIMIT,
        cursor: str = "", date_from: str = "", date_to: str = "",
    ) -> dict[str, Any]:
        """One folder of the archive, or search results when q or a date filter is given."""
        snap = self._refresh()
        path = (path or "").strip("/")
        folders: list[dict[str, Any]] = []
        crumbs: list[dict[str, str]] = []

        if q.strip() or date_from or date_to:
            entries, path = self._filter(snap, q, date_from, date_to), ""
        elif mode == "daily" and not path:
            days: dict[str, dict[str, Any]] = {}
            entries = []
            for e in snap.entries:
                if not e.day:
                    entries.append(e)
                    continue
                folder = days.setdefault(
                    e.day, {"name": e.day, "path": e.day, "item_count": 0, "total_bytes": 0}
                )
                folder["item_count"] += 1
                folder["total_bytes"] += e.size
            folders = sorted(days.values(), key=lambda f: f["name"], reverse=True)
        elif _DAY.fullmatch(path) and (mode == "daily" or path not in snap.children):
            # A day gathers every folder that holds recordings of that date.
            entries = [e for e in snap.entries if e.day == path]
            crumbs = [{"name": path, "path": path}]
        else:
            real = path
            if "\ufffd" in path:
                real = next((p for p in snap.children if display(p) == path), path)
            if real not in snap.children:
                return {
                    "path": "", "breadcrumbs": [], "folders": [], "files": [],
                    "total": 0, "next_cursor": None,
                }
            entries = [e for e in snap.entries if e.rel[: -len(e.name)].rstrip("/") == real]
            for sub in sorted(snap.children[real], reverse=True):
                if sub in snap.totals:
                    count, size = snap.totals[sub]
                    folders.append({
                        "name": display(sub.rpartition("/")[2]), "path": display(sub),
                        "item_count": count, "total_bytes": size,
                    })
            path = display(real)
            parts = path.split("/") if path else []
            crumbs = [{"name": p, "path": "/".join(parts[: i + 1])} for i, p in enumerate(parts)]

        files, following = self._page(entries, limit, cursor)
        return {
            "path": path, "breadcrumbs": crumbs, "folders": folders, "files": files,
            "total": len(entries), "next_cursor": following,
        }

    def list(
        self, date: str = "", q: str = "", limit: int = DEFAULT_LIMIT, cursor: str = "",
        date_from: str = "", date_to: str = "",
    ) -> dict[str, Any]:
        """Flat list with a per-day summary. date may be a day or a top-level folder."""
        snap = self._refresh()
        days: dict[str, dict[str, Any]] = {}
        for e in snap.entries:
            day = days.setdefault(e.any_day, {"date": e.any_day, "count": 0, "total_bytes": 0})
            day["count"] += 1
            day["total_bytes"] += e.size
        entries = self._filter(snap, q, date_from, date_to)
        if date := date.strip():
            entries = [e for e in entries if e.any_day == date or e.search.startswith(date.lower() + "/")]
        files, following = self._page(entries, limit, cursor)
        return {
            "dates": sorted(days.values(), key=lambda d: d["date"], reverse=True),
            "recordings": files, "total": len(entries), "next_cursor": following,
        }

    # -------------------------------------------------------------- look-up

    def for_caller(self, number: str, limit: int = 50) -> list[dict[str, Any]]:
        """Recordings of one caller, from file names and from linked call and triage records."""
        wanted = normalize_number(number)
        if not wanted:
            return []  # "anonymous" is not one person
        snap = self._refresh()
        try:
            linked = self._linked_by_number(wanted, snap, exact=True)
        except sqlite3.Error:
            linked = set()
        return self._page([e for e in snap.entries if e.number == wanted or e.rel in linked], limit, "")[0]

    @_db_errors
    def for_call(self, call_id: str) -> dict[str, Any]:
        """Recordings of one call, each with how it was matched, plus links to absent files."""
        call_id = str(call_id or "").strip()
        result: dict[str, Any] = {"recordings": [], "missing": []}
        if not call_id:
            return result
        snap = self._refresh()
        matches: dict[str, str] = {}
        for table, column in self._link_columns():
            for (stored,) in self._read(
                f"SELECT DISTINCT {column} FROM {table} WHERE call_id = ? "
                f"AND {column} IS NOT NULL AND {column} != ''",
                (call_id,),
            ):
                if rel := self._locate(stored, snap):
                    matches[rel] = "linked"
                    continue
                rel = self.to_rel(stored)
                trashed = rel and self._read(
                    "SELECT id FROM recording_trash WHERE original_path = ? AND state = 'TRASHED' "
                    "ORDER BY id DESC LIMIT 1",
                    (os.fsencode(rel),),
                )
                result["missing"].append(
                    {"path": display(rel or os.path.basename(stored)), "trash_id": trashed[0][0] if trashed else None}
                )
        for e in snap.entries:
            if e.call_id == call_id:
                matches.setdefault(e.rel, "call_id")

        if self._db is not None and not any(snap.by_rel[r].kind == "call" for r in matches):
            for row in self._read(
                "SELECT caller, dialed_number, started_at, ended_at, duration_sec "
                "FROM call_logs WHERE call_id = ?",
                (call_id,),
            ):
                caller = normalize_number(row[0])
                # Some writers store the hangup time as started_at, so reach back by the duration.
                earliest = row[2] - (row[4] or 0) - 60
                latest = max(row[2], row[3] or 0) + 60
                for e in snap.entries:
                    if (
                        caller and e.number == caller and e.dialed == row[1]
                        and not e.call_id  # a name that states another call is not this one
                        and e.started_at is not None and earliest <= e.started_at <= latest
                    ):
                        matches.setdefault(e.rel, "probable")

        by_url = {quote(os.fsencode(rel)): how for rel, how in matches.items()}
        found = sorted((snap.by_rel[r] for r in matches), key=lambda e: e.key, reverse=True)
        for item in self._items(found):
            item["match"] = by_url[item["url"].partition("path=")[2]]
            result["recordings"].append(item)
        return result

    # ------------------------------------------------------------ streaming

    def open_stream(
        self, path: str, range_header: str | None = None, if_range: str | None = None,
        download: bool = False,
    ) -> RecordingStream:
        """Open a recording for sending, in a form browsers can play.

        .wav16 is ordinary 16 kHz WAV under a name nothing else knows, so it is sent as
        audio/wav and downloaded as .wav. A wrong size header is corrected on the fly.
        """
        parts = self._resolve(path)
        fd, st = self._open_file(parts)
        try:
            name = parts[-1]
            is_mp3 = name.lower().endswith(".mp3")
            header, offset, length = b"", 0, st.st_size
            wav = None if is_mp3 else read_wav(fd, st.st_size)
            if wav and wav.header:
                header, offset, length = wav.header, wav.data_offset, wav.data_len
            size = len(header) + length
            etag = f'"{st.st_ino:x}-{st.st_mtime_ns:x}-{size:x}"'
            headers = [
                ("Content-Type", "audio/mpeg" if is_mp3 else "audio/wav"),
                ("Accept-Ranges", "bytes"),
                ("ETag", etag),
                ("Cache-Control", "private, no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ]
            if download:
                if name.lower().endswith(".wav16"):
                    name = name[:-2]
                headers.append(("Content-Disposition", content_disposition(name)))

            status, start, end = 200, 0, size - 1
            try:
                # If-Range: a part of a file that has since changed must not be spliced in.
                wanted = parse_range(range_header, size) if not if_range or if_range.strip() == etag else None
            except RecordingError:
                headers += [("Content-Range", f"bytes */{size}"), ("Content-Length", "0")]
                return RecordingStream(fd, 416, headers, b"", 0, 0)
            if wanted:
                status, (start, end) = 206, wanted
                headers.append(("Content-Range", f"bytes {start}-{end}/{size}"))
            headers.append(("Content-Length", str(end - start + 1)))
            prefix = header[start : end + 1]
            skip = max(0, start - len(header))
            return RecordingStream(
                fd, status, headers, prefix, offset + skip, end - start + 1 - len(prefix)
            )
        except BaseException:
            os.close(fd)
            raise

    # ------------------------------------------------------------- organize

    @staticmethod
    def _is_filed(parts: list[str]) -> bool:
        if len(parts) != 3 or not _DAY.fullmatch(parts[1]):
            return False
        day = _valid_day(parts[1])
        return day is not None and parts[0] == _week_of(day)

    @staticmethod
    def _folders_in_use() -> set[str]:
        """Folders the dialplan may have just created for a call that is starting."""
        keep = set()
        for shift in (-1, 0, 1):
            day = datetime.date.today() + datetime.timedelta(days=shift)
            name = day.isoformat()
            for week in (_week_of(day), day.strftime("%Y-W%V")):
                keep.update((week, f"{week}/{name}"))
            keep.add(name)
        return keep

    @_db_errors
    def organize(self, user: str = "", ip: str = "") -> dict[str, int]:
        """File scattered recordings under YYYY-Www/YYYY-MM-DD and update links to them."""
        if not self._organizing.acquire(blocking=False):
            raise RecordingError("Recordings are already being organized.", 409)
        try:
            self._forget()
            counts = {"moved": 0, "skipped_active": 0, "renamed": 0, "links_updated": 0, "failed": 0}
            linked = self._linked_paths()
            keep = self._folders_in_use()
            for entry in self._refresh().entries:
                parts = entry.rel.split("/")
                if self._is_filed(parts):
                    continue
                day = _valid_day(entry.any_day) or datetime.date.today()
                dest = [_week_of(day), day.isoformat()]
                try:
                    with self._file_lock:
                        fd, st = self._open_file(parts)
                        try:
                            settle = TRIAGE_SETTLE_SEC if entry.kind == "triage" else ORGANIZE_SETTLE_SEC
                            active = self._is_active(fd, st, settle)
                        finally:
                            os.close(fd)
                        if active:
                            counts["skipped_active"] += 1
                            continue
                        name = self._move(parts, dest, parts[-1])
                        if entry.rel in linked:
                            try:
                                counts["links_updated"] += self._update_links(entry.rel, "/".join([*dest, name]))
                            except sqlite3.Error:
                                # Better unfiled than unlinked from its emergency record.
                                self._move([*dest, name], parts[:-1], parts[-1])
                                raise
                    counts["moved"] += 1
                    counts["renamed"] += name != parts[-1]
                    self._remove_empty(parts[:-1], keep)
                except RecordingError as exc:
                    counts["failed"] += exc.status != 404  # 404: gone since the scan
                except (OSError, sqlite3.Error):
                    counts["failed"] += 1
            if counts["moved"]:
                detail = ", ".join(f"{k}={v}" for k, v in counts.items())
                self._audit_quietly(user, "recording.organize", "recordings", detail, ip)
            return counts
        finally:
            self._forget()
            self._organizing.release()

    # ---------------------------------------------------------------- trash

    @staticmethod
    def _trash_parts(trash_id: int, rel: str) -> list[str]:
        """The original path is kept inside the trash, so files are recoverable by hand too."""
        return [TRASH_DIR, f"{trash_id:06d}", *rel.split("/")]

    def _set_trash_state(self, trash_id: int, state: str, user: str = "") -> None:
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE recording_trash SET state = ?, closed_by = ?, closed_at = ? WHERE id = ?",
                (state, user, 0 if state == "TRASHED" else int(time.time()), trash_id),
            )

    def _require_db(self) -> None:
        if self._db is None:
            raise RecordingError("The recording trash is unavailable.", 503)

    def _has_open_triage(self, rel: str) -> bool:
        forms = self._stored_forms(rel)
        if not forms:
            return False
        return bool(self._read(
            f"SELECT 1 FROM triage_notes WHERE audio_path IN ({','.join('?' * len(forms))}) "
            "AND status != 'RESOLVED' LIMIT 1",
            forms,
        ))

    @_db_errors
    def delete(self, path: str, user: str = "", ip: str = "", reason: str = "") -> dict[str, Any]:
        """Move a recording to the trash. The audit entry is written before the file moves."""
        self._require_db()
        parts = self._resolve(path)
        rel = "/".join(parts)
        try:
            with self._file_lock:
                fd, st = self._open_file(parts)
                try:
                    if self._is_active(fd, st, DELETE_SETTLE_SEC):
                        raise RecordingError("This recording is still being written. Try again in a minute.", 409)
                finally:
                    os.close(fd)
                if self._has_open_triage(rel):
                    raise RecordingError(
                        "This recording belongs to an open triage note. Resolve the note first.", 409
                    )
                with self._db.transaction() as conn:
                    trash_id = conn.execute(
                        "INSERT INTO recording_trash (original_path, size_bytes, recorded_at, state, "
                        "reason, deleted_by, deleted_ip, deleted_at) VALUES (?, ?, ?, 'PENDING', ?, ?, ?, ?)",
                        (os.fsencode(rel), st.st_size, int(st.st_mtime), str(reason)[:500], user, ip, int(time.time())),
                    ).lastrowid
                target = self._trash_parts(trash_id, rel)
                detail = f"trash_id={trash_id} size={st.st_size} reason={str(reason)[:500]}"
                try:
                    self._audit_or_fail(user, "recording.delete", display(rel), detail, ip)
                    self._move(parts, target[:-1], target[-1])
                except RecordingError:
                    self._set_trash_state(trash_id, "FAILED")
                    raise
                except OSError as exc:
                    self._set_trash_state(trash_id, "FAILED")
                    self._audit_quietly(user, "recording.delete_failed", display(rel), f"trash_id={trash_id}", ip)
                    raise RecordingError("The recording could not be moved to the trash.", 503) from exc
                # If this write fails the row stays PENDING and is settled at the next start.
                self._set_trash_state(trash_id, "TRASHED")
        finally:
            self._forget()
        return {"deleted": display(rel), "trash_id": trash_id}

    @_db_errors
    def list_trash(self, limit: int = 100, before_id: int | None = None) -> dict[str, Any]:
        self._require_db()
        rows = self._read(
            "SELECT * FROM recording_trash WHERE state = 'TRASHED' AND id < ? ORDER BY id DESC LIMIT ?",
            (before_id or 2**62, max(1, min(int(limit), MAX_LIMIT))),
        )
        total = self._read("SELECT COALESCE(SUM(size_bytes), 0) FROM recording_trash WHERE state = 'TRASHED'")
        return {
            "items": [
                {
                    "id": r["id"], "path": display(os.fsdecode(r["original_path"])),
                    "size_bytes": r["size_bytes"], "recorded_at": r["recorded_at"], "reason": r["reason"],
                    "deleted_by": r["deleted_by"], "deleted_at": r["deleted_at"],
                }
                for r in rows
            ],
            "total_bytes": total[0][0],
        }

    @_db_errors
    def restore(self, trash_id: int, user: str = "", ip: str = "") -> dict[str, Any]:
        """Put a deleted recording back where it was (renamed if that name is taken again)."""
        self._require_db()
        try:
            with self._file_lock:
                rows = self._read(
                    "SELECT original_path FROM recording_trash WHERE id = ? AND state = 'TRASHED'", (trash_id,)
                )
                if not rows:
                    raise RecordingError("That recording is not in the trash.", 404)
                rel = os.fsdecode(rows[0][0])
                source = self._trash_parts(trash_id, rel)
                parts = rel.split("/")
                try:
                    os.close(self._open_file(source)[0])
                except RecordingError as exc:
                    if exc.status == 404:  # removed by the retention job or by hand
                        self._set_trash_state(trash_id, "PURGED")
                        raise RecordingError("That recording no longer exists.", 404) from exc
                    raise
                self._audit_or_fail(user, "recording.restore", display(rel), f"trash_id={trash_id}", ip)
                try:
                    name = self._move(source, parts[:-1], parts[-1])
                except OSError as exc:
                    raise RecordingError("The recording could not be restored.", 503) from exc
                now_at = "/".join([*parts[:-1], name])
                self._set_trash_state(trash_id, "RESTORED", user)
                # If the name was taken, links by that path belong to the newer file: leave them.
                self._remove_empty(source[:-1], keep=(TRASH_DIR,))
        finally:
            self._forget()
        return {"restored": True, "path": display(now_at), "trash_id": trash_id}

    @_db_errors
    def purge_trash(
        self, older_than_days: int, user: str = "", ip: str = "", dry_run: bool = True
    ) -> dict[str, Any]:
        """Permanently remove old trash. Only ever runs when an administrator asks for it."""
        self._require_db()
        if not isinstance(older_than_days, int) or isinstance(older_than_days, bool) or older_than_days < 1:
            raise RecordingError("The trash age must be at least 1 day.")
        rows = self._read(
            "SELECT id, original_path, size_bytes FROM recording_trash "
            "WHERE state = 'TRASHED' AND deleted_at < ? ORDER BY id",
            (int(time.time()) - older_than_days * 86400,),
        )
        result = {"count": 0, "bytes": 0, "dry_run": dry_run, "failed": 0}
        for trash_id, raw, size in rows:
            if not dry_run:
                rel = os.fsdecode(raw)
                source = self._trash_parts(trash_id, rel)
                with self._file_lock:
                    # Another request may have restored it since the query.
                    if not self._read(
                        "SELECT 1 FROM recording_trash WHERE id = ? AND state = 'TRASHED'", (trash_id,)
                    ):
                        continue
                    self._audit_or_fail(user, "recording.purge", display(rel), f"trash_id={trash_id}", ip)
                    try:
                        parent = self._open_dir(source[:-1])
                        try:
                            os.unlink(source[-1], dir_fd=parent)
                        finally:
                            os.close(parent)
                    except FileNotFoundError:
                        pass  # already gone: the record should say so
                    except OSError:
                        result["failed"] += 1
                        continue
                    self._set_trash_state(trash_id, "PURGED", user)
                    self._remove_empty(source[:-1], keep=(TRASH_DIR,))
            result["count"] += 1
            result["bytes"] += size
        return result
