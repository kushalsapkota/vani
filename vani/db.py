"""SQLite persistence layer for Vani SIP PBX.

One write connection guarded by one lock, plus a read-only connection for slow
reads. WAL lets the two work at the same time, so a report never delays a call.
Every write goes through Database.transaction(): it is applied completely or
not at all.
"""

from __future__ import annotations

import contextlib
import copy
import datetime as _dt
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

log = logging.getLogger("vani.db")

_LEGACY_DB_PATH = "/tmp/vani_data/vani.db"


def default_db_path() -> str:
    """VANI_DB_PATH, else an existing old default, else a path that survives a reboot."""
    configured = os.environ.get("VANI_DB_PATH")
    if configured:
        return configured
    if os.path.exists(_LEGACY_DB_PATH):
        return _LEGACY_DB_PATH
    return os.path.join(os.path.expanduser("~"), ".local", "share", "vani", "vani.db")


DEFAULT_DB_PATH = default_db_path()

EMERGENCY_NUMBERS = ("100", "101", "102", "103")
# Used by the generated dialplan itself: 700 AI triage line, 8XXXXX conference rooms.
RESERVED_NUMBERS_RE = re.compile(r"700|8[0-9]{5}")
EXTENSION_STATUSES = frozenset({"IDLE", "RINGING", "BUSY", "OFFLINE"})
STATUS_REFRESH_SEC = 30
CACHE_TTL_SEC = 30
MAX_LIST_LIMIT = 1000

# Nepal has used UTC+5:45 without daylight saving since 1986, so a fixed offset
# is exact and does not depend on the container having time zone data.
_NPT_OFFSET = 5 * 3600 + 45 * 60
NPT = _dt.timezone(_dt.timedelta(seconds=_NPT_OFFSET), "Asia/Kathmandu")
_DAY = 86400
_MAX_TS = 253402300799

_ANONYMOUS = ("", "unknown", "anonymous", "restricted", "private", "unavailable", "withheld", "<unknown>")
_ANON_SQL = "lower(trim(caller)) IN (" + ",".join(f"'{a}'" for a in _ANONYMOUS) + ")"
_NEPALI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")


class NotFoundError(ValueError):
    """The record does not exist (HTTP 404)."""


class ConflictError(ValueError):
    """The change is not allowed in the current state (HTTP 409)."""

    def __init__(self, message: str, current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.current = current


class DatabaseCorruptError(RuntimeError):
    """The database file is damaged and there is no usable snapshot."""


# ── Passwords ───────────────────────────────────────────────────────────────

# No 0/O or 1/l/I: these are read aloud and typed on desk phones.
_LOWER = "abcdefghijkmnopqrstuvwxyz"
_UPPER = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_DIGITS = "23456789"
_COMMON_PASSWORDS = frozenset(
    {"password", "password1", "passw0rd", "changeme", "asterisk", "administrator", "qwertyui", "secret123"}
)


def generate_password(length: int = 16) -> str:
    while True:
        pw = "".join(secrets.choice(_LOWER + _UPPER + _DIGITS) for _ in range(length))
        if any(c in _LOWER for c in pw) and any(c in _UPPER for c in pw) and any(c in _DIGITS for c in pw):
            return pw


def is_weak_password(ext: str, password: str) -> bool:
    """True for passwords an attacker on the LAN would try first."""
    pw = password.lower()
    if len(pw) < 8 or pw.isdigit() or len(set(pw)) < 4 or pw in _COMMON_PASSWORDS:
        return True
    return len(pw.replace(ext.lower() or "\0", "").replace("vani", "")) < 4


# ── Time ────────────────────────────────────────────────────────────────────


def nepal_day_start(ts: float | None = None) -> int:
    """Epoch second at which the Nepal calendar day containing ts began."""
    now = int(time.time() if ts is None else ts)
    return (now + _NPT_OFFSET) // _DAY * _DAY - _NPT_OFFSET


def _parse_moment(value: Any, label: str, *, end: bool) -> int | None:
    if value is None or value == "":
        return None
    if not isinstance(value, bool):
        text = str(value).strip().translate(_NEPALI_DIGITS)
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
            with contextlib.suppress(ValueError):
                days = (_dt.date.fromisoformat(text) - _dt.date(1970, 1, 1)).days
                return days * _DAY - _NPT_OFFSET + (_DAY if end else 0)
        elif re.fullmatch(r"[0-9]{1,12}", text) and int(text) <= _MAX_TS:
            return int(text)
    raise ValueError(f"The '{label}' date is not valid. Use YYYY-MM-DD.")


def parse_range(from_: Any = None, to: Any = None) -> tuple[int | None, int | None]:
    """Nepal dates (`to` included) or epoch seconds, as start and exclusive end."""
    start = _parse_moment(from_, "from", end=False)
    end = _parse_moment(to, "to", end=True)
    if start is not None and end is not None and start >= end:
        raise ValueError("The 'from' date must be before the 'to' date.")
    return start, end


# ── Values ──────────────────────────────────────────────────────────────────


def _clean(value: Any, label: str, *, required: bool = True, limit: int = 128) -> str:
    """Strict text for configuration. Line breaks would inject Asterisk config."""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text.")
    if any(ord(c) < 32 or ord(c) == 127 or c in "\x85\u2028\u2029" or 0xD800 <= ord(c) < 0xE000 for c in value):
        raise ValueError(f"{label} must not contain line breaks or control characters.")
    text = value.strip()
    if required and not text:
        raise ValueError(f"{label} is required.")
    if len(text) > limit:
        raise ValueError(f"{label} is too long.")
    return text


def _number(value: Any, label: str) -> str:
    text = _clean(value, label)
    if not re.fullmatch(r"[0-9]{1,6}", text):
        raise ValueError(f"{label} must be 1 to 6 digits.")
    return text


def _whole(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError(f"{label} must be a whole number.")
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{label} must be a whole number.") from None


def _ring_timeout(value: Any) -> int:
    return max(3, min(60, _whole(value, "Ring time")))


def _port(value: Any) -> int:
    port = _whole(value, "Port")
    if not 1 <= port <= 65535:
        raise ValueError("Port must be from 1 to 65535.")
    return port


def _loose(value: Any, limit: int = 200) -> str:
    """Best effort text for call records: odd input must never lose a call."""
    text = "" if value is None else str(value)
    text = text.encode("utf-8", "replace").decode("utf-8")
    return "".join(c for c in text if ord(c) >= 32 and ord(c) != 127).strip()[:limit]


def _loose_int(value: Any, high: int = 7 * _DAY) -> int:
    try:
        return max(0, min(high, int(value or 0)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _limit(value: Any, default: int = 50) -> int:
    try:
        return max(1, min(MAX_LIST_LIMIT, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _row_id(value: Any) -> int:
    """An id SQLite can hold; anything else is simply an id that does not exist."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return -1
    return number if 0 < number < 2**63 else -1


def _words(value: Any) -> str:
    """Text of any length and script that SQLite can store."""
    return ("" if value is None else str(value)).encode("utf-8", "replace").decode("utf-8")


_URGENCY_RANK = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}


def _needs_review(fields: dict[str, Any]) -> int:
    from vani.transcriber import needs_human_review

    return 1 if needs_human_review(fields) else 0


_STATUS_MAP = {
    "ANSWER": "ANSWERED",
    "ANSWERED": "ANSWERED",
    "BUSY": "BUSY",
    "BUSY_ALL": "BUSY",
    "": "MISSED",
    "MISSED": "MISSED",
    "NOANSWER": "MISSED",
    "NO ANSWER": "MISSED",
    "CANCEL": "MISSED",
    "ABANDONED": "MISSED",
    "RINGING": "MISSED",
    "FAILED": "FAILED",
    "CONGESTION": "FAILED",
    "CHANUNAVAIL": "FAILED",
    "DONTCALL": "FAILED",
    "TORTURE": "FAILED",
    "INVALIDARGS": "FAILED",
}


def normalize_call_status(raw: Any, answered_by: str = "", duration: int = 0) -> str:
    """Final status of a call: ANSWERED, MISSED, BUSY or FAILED.

    Unknown words count as MISSED: a needless callback is safer than a lost caller.
    """
    status = _loose(raw, 40).upper()
    if status == "COMPLETED":
        return "ANSWERED" if answered_by or duration > 0 else "MISSED"
    if status not in _STATUS_MAP:
        log.warning("Unknown call status %r recorded as MISSED", status)
    return _STATUS_MAP.get(status, "MISSED")


# ── Schema ──────────────────────────────────────────────────────────────────

# Version 1 is the original schema. Databases from before versioning have user_version 0.
_V1 = (
    """CREATE TABLE IF NOT EXISTS extensions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ext TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            password TEXT NOT NULL,
            device_type TEXT NOT NULL DEFAULT 'IP Phone (SIP)',
            enabled INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'IDLE',
            ip_addr TEXT DEFAULT '',
            last_seen INTEGER DEFAULT 0
        )""",
    """CREATE TABLE IF NOT EXISTS hunt_groups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            ring_timeout INTEGER NOT NULL DEFAULT 15,
            fallback_action TEXT NOT NULL DEFAULT 'busy_tone',
            enabled INTEGER NOT NULL DEFAULT 1
        )""",
    """CREATE TABLE IF NOT EXISTS hunt_group_members (
            hunt_group_id INTEGER NOT NULL,
            extension_id INTEGER NOT NULL,
            priority INTEGER NOT NULL,
            PRIMARY KEY (hunt_group_id, extension_id),
            FOREIGN KEY (hunt_group_id) REFERENCES hunt_groups(id) ON DELETE CASCADE,
            FOREIGN KEY (extension_id) REFERENCES extensions(id) ON DELETE CASCADE
        )""",
    """CREATE TABLE IF NOT EXISTS sip_trunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            host TEXT NOT NULL,
            port INTEGER NOT NULL DEFAULT 5060,
            username TEXT NOT NULL DEFAULT '',
            password TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1
        )""",
    """CREATE TABLE IF NOT EXISTS call_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT NOT NULL,
            caller TEXT NOT NULL,
            dialed_number TEXT NOT NULL,
            answered_by TEXT DEFAULT '',
            hops_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL,
            started_at INTEGER NOT NULL,
            ended_at INTEGER DEFAULT 0,
            duration_sec INTEGER DEFAULT 0
        )""",
    """CREATE TABLE IF NOT EXISTS triage_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT NOT NULL,
            caller TEXT NOT NULL,
            dialed_number TEXT NOT NULL DEFAULT '100',
            transcript_ne TEXT NOT NULL DEFAULT '',
            transcript_en TEXT NOT NULL DEFAULT '',
            summary TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'GENERAL',
            urgency_score INTEGER NOT NULL DEFAULT 50,
            urgency_level TEXT NOT NULL DEFAULT 'MEDIUM',
            audio_path TEXT DEFAULT '',
            stt_backend TEXT DEFAULT 'local',
            status TEXT NOT NULL DEFAULT 'WAITING',
            assigned_ext TEXT DEFAULT '',
            created_at INTEGER NOT NULL
        )""",
    """CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )""",
    """CREATE TABLE IF NOT EXISTS forward_presets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            target_number TEXT NOT NULL UNIQUE
        )""",
    """CREATE TABLE IF NOT EXISTS caller_flags (
            number TEXT PRIMARY KEY,
            tag TEXT NOT NULL DEFAULT 'KNOWN',
            note TEXT NOT NULL DEFAULT '',
            updated_by TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL
        )""",
)


def _add_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, definition in columns.items():
        if name not in present:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def _migrate_1(conn: sqlite3.Connection) -> None:
    for statement in _V1:
        conn.execute(statement)


def _migrate_2(conn: sqlite3.Connection) -> None:
    """Call outcome, one row per call_id, simulated flag, triage history, indexes."""
    _add_columns(
        conn,
        "call_logs",
        {
            "outcome": "TEXT NOT NULL DEFAULT 'OPEN'",
            "answered_at": "INTEGER NOT NULL DEFAULT 0",
            "wait_sec": "INTEGER",
            "recording_path": "TEXT NOT NULL DEFAULT ''",
            "simulated": "INTEGER NOT NULL DEFAULT 0",
            "end_reason": "TEXT NOT NULL DEFAULT ''",
        },
    )
    _add_columns(
        conn,
        "triage_notes",
        {
            "simulated": "INTEGER NOT NULL DEFAULT 0",
            "claimed_at": "INTEGER NOT NULL DEFAULT 0",
            "resolved_at": "INTEGER NOT NULL DEFAULT 0",
            "resolved_by": "TEXT NOT NULL DEFAULT ''",
        },
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS triage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            note_id INTEGER NOT NULL REFERENCES triage_notes(id) ON DELETE CASCADE,
            action TEXT NOT NULL,
            ext TEXT NOT NULL DEFAULT '',
            actor TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL
        )"""
    )
    # Old versions could store one call_id several times. Keep every row (these are
    # emergency records); the newest keeps the id, older ones get a suffix.
    conn.execute("UPDATE call_logs SET call_id = 'legacy-' || id WHERE trim(call_id) = ''")
    conn.execute(
        "UPDATE call_logs SET call_id = call_id || '~' || id "
        "WHERE id NOT IN (SELECT MAX(id) FROM call_logs GROUP BY call_id)"
    )
    conn.execute(
        """UPDATE call_logs SET outcome = CASE
            WHEN upper(status) IN ('ANSWERED', 'ANSWER') THEN 'ANSWERED'
            WHEN upper(status) = 'COMPLETED' AND (COALESCE(answered_by, '') <> '' OR duration_sec > 0)
                THEN 'ANSWERED'
            WHEN upper(status) = 'RINGING' AND COALESCE(ended_at, 0) = 0 THEN 'OPEN'
            ELSE 'MISSED' END"""
    )
    for statement in (
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_calls_call_id ON call_logs(call_id)",
        "CREATE INDEX IF NOT EXISTS idx_calls_outcome ON call_logs(simulated, outcome)",
        "CREATE INDEX IF NOT EXISTS idx_calls_started ON call_logs(simulated, started_at, outcome)",
        "CREATE INDEX IF NOT EXISTS idx_calls_caller ON call_logs(caller, simulated, started_at)",
        "CREATE INDEX IF NOT EXISTS idx_calls_live ON call_logs(id) WHERE ended_at = 0",
        "CREATE INDEX IF NOT EXISTS idx_triage_status ON triage_notes(status, urgency_level)",
        "CREATE INDEX IF NOT EXISTS idx_triage_call ON triage_notes(call_id)",
        "CREATE INDEX IF NOT EXISTS idx_triage_caller ON triage_notes(caller, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_triage_events ON triage_events(note_id, id)",
        "CREATE INDEX IF NOT EXISTS idx_members_ext ON hunt_group_members(extension_id)",
    ):
        conn.execute(statement)
    # A database that already holds configuration must never be seeded again.
    if conn.execute(
        "SELECT EXISTS (SELECT 1 FROM extensions) OR EXISTS (SELECT 1 FROM hunt_groups)"
    ).fetchone()[0]:
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('seeded', '1')")


def _migrate_3(conn: sqlite3.Connection) -> None:
    """Background transcription: review flag and what the machine itself last wrote."""
    _add_columns(
        conn,
        "triage_notes",
        {"needs_review": "INTEGER NOT NULL DEFAULT 0", "machine_json": "TEXT NOT NULL DEFAULT ''"},
    )
    conn.execute(
        "UPDATE triage_notes SET needs_review = 1 "
        "WHERE category = 'UNKNOWN' OR stt_backend LIKE 'stt-%' OR stt_backend LIKE '%low confidence%'"
    )


# Append only. Each entry runs once, in order, inside one transaction.
_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (_migrate_1, _migrate_2, _migrate_3)
SCHEMA_VERSION = len(_MIGRATIONS)


class _OwnedLock:
    """Re-entrant lock that never lets go of a half-finished transaction.

    The connection is shared, so a transaction left open by failed code would be
    committed by whichever thread writes next. It is rolled back here instead.
    """

    def __init__(self, on_free: Callable[[], None]) -> None:
        self._lock = threading.RLock()
        self._depth = 0
        self._owner: int | None = None
        self._on_free = on_free

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not self._lock.acquire(blocking, timeout):
            return False
        self._owner = threading.get_ident()
        self._depth += 1
        return True

    def release(self) -> None:
        if not self.owned():
            raise RuntimeError("cannot release un-acquired lock")
        try:
            if self._depth == 1:
                self._on_free()
        finally:
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
            self._lock.release()

    def owned(self) -> bool:
        return self._owner == threading.get_ident()

    def __enter__(self) -> bool:
        return self.acquire()

    def __exit__(self, *_exc: object) -> None:
        self.release()


# ── Files ───────────────────────────────────────────────────────────────────


def _fsync_path(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _file_problem(path: str) -> str:
    """Empty string if the file is a sound SQLite database, else what is wrong."""
    try:
        with contextlib.closing(sqlite3.connect(path, timeout=5)) as conn:
            result = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
            return "" if result == "ok" else str(result)
    except sqlite3.OperationalError:
        raise  # locked, no permission, disk error: says nothing about the content
    except sqlite3.DatabaseError as exc:
        return str(exc)


def _copy_database(source: str, dest: str) -> None:
    """Consistent copy of a live database: complete and checked, or dest is untouched."""
    tmp = f"{dest}.{os.getpid()}-{secrets.token_hex(4)}.tmp"
    os.close(os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    try:
        # Own source connection: in WAL mode calls keep being written meanwhile.
        with contextlib.closing(sqlite3.connect(source, timeout=5)) as src:
            with contextlib.closing(sqlite3.connect(tmp)) as dst:
                src.backup(dst)
                dst.execute("PRAGMA journal_mode = DELETE").fetchone()
        problem = _file_problem(tmp)
        if problem:
            raise DatabaseCorruptError(f"The copy of the database failed its check: {problem}")
        _fsync_path(tmp)
        os.replace(tmp, dest)
        _fsync_path(os.path.dirname(os.path.abspath(dest)))
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


_EXT_COLUMNS = "id, ext, name, password, device_type, enabled, status, ip_addr, last_seen"
_TRUNK_COLUMNS = "id, name, host, port, username, password, enabled, match_ip, outbound_proxy"
_CALL_COLUMNS = (
    "id, call_id, caller, dialed_number, answered_by, hops_json, status, outcome, started_at, "
    "answered_at, ended_at, duration_sec, wait_sec, recording_path, simulated, end_reason"
)
# Presets must exist in the seeded groups or extensions below.
_SEED_EXTENSIONS = (
    ("1001", "Phone 1 - Dispatch Desk 1"),
    ("1002", "Phone 2 - Dispatch Desk 2"),
    ("1003", "Phone 3 - Dispatch Desk 3"),
    ("1004", "Phone 4 - Supervisor Desk"),
)
_SEED_GROUPS = (
    ("100", "Nepal Police Control"),
    ("101", "Fire Brigade"),
    ("102", "Ambulance Service"),
    ("103", "Traffic Police"),
)
_SEED_PRESETS = (
    ("Fire Brigade", "101"),
    ("Ambulance Service", "102"),
    ("Traffic Police", "103"),
    ("Supervisor Desk", "1004"),
    ("Dispatch Desk 2", "1002"),
    ("Dispatch Desk 3", "1003"),
)


def _public(row: dict[str, Any], *, ext: str | None = None) -> dict[str, Any]:
    out = dict(row)
    password = out.pop("password")
    out["has_password"] = bool(password)
    if ext is not None:
        out["password_weak"] = is_weak_password(ext, password)
    return out


class Database:
    """Thread-safe SQLite storage for Vani configuration and call history."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self.recovered_from = ""
        self._memory = db_path == ":memory:"
        self._read_lock = threading.RLock()
        self._read_conn: sqlite3.Connection | None = None
        self._cache: dict[Any, tuple[int, float, Any]] = {}
        self._history_version = 0
        self._history_dirty = False
        self._savepoint = 0
        self._lock = _OwnedLock(self._lock_freed)
        if not self._memory:
            self._prepare_file()
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=5)
        try:
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._use_wal()
            # FULL: an acknowledged call record survives a power cut.
            self._conn.execute("PRAGMA synchronous = FULL")
            self._conn.execute("PRAGMA journal_size_limit = 67108864")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        with self._read_lock:
            if self._read_conn is not None:
                self._read_conn.close()
                self._read_conn = None
        with self._lock:
            self._conn.close()

    # ── Opening and recovery ────────────────────────────────────────────────

    @property
    def snapshot_path(self) -> str:
        return f"{self.db_path}.snapshot"

    def _prepare_file(self) -> None:
        parent = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        if not os.path.exists(self.db_path):
            # Created private before SQLite puts passwords in it. The -wal and -shm
            # files copy this mode.
            with contextlib.suppress(FileExistsError):
                os.close(os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        else:
            self._check_file()
        for suffix in ("", "-wal", "-shm", ".snapshot"):
            try:
                os.chmod(self.db_path + suffix, 0o600)
            except FileNotFoundError:
                pass
            except OSError as exc:
                log.warning("Cannot restrict access to %s: %s", self.db_path + suffix, exc)

    def _check_file(self) -> None:
        wal = self.db_path + "-wal"
        if os.path.getsize(self.db_path) == 0:
            if not os.path.exists(self.snapshot_path) or (os.path.exists(wal) and os.path.getsize(wal)):
                return
            problem = "the file is empty although it was in use before"
        else:
            problem = _file_problem(self.db_path)
        if problem:
            self._recover_file(problem)

    def _recover_file(self, problem: str) -> None:
        """Replace a damaged database by the last snapshot, keeping the damaged files."""
        snapshot = self.snapshot_path
        if not os.path.exists(snapshot) or os.path.getsize(snapshot) == 0 or _file_problem(snapshot):
            # Starting with defaults would give every phone a new password and lock
            # all desks out, so stop and leave the last Asterisk config in place.
            raise DatabaseCorruptError(
                f"The database {self.db_path} is damaged ({problem}) and there is no usable snapshot. "
                "Restore a backup. The existing Asterisk configuration was not changed."
            )
        tmp = f"{self.db_path}.restore.tmp"
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        _copy_database(snapshot, tmp)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for suffix in ("-wal", "-shm", ""):
            with contextlib.suppress(FileNotFoundError):
                os.replace(self.db_path + suffix, f"{self.db_path}.corrupt-{stamp}{suffix}")
        os.replace(tmp, self.db_path)
        self.recovered_from = snapshot
        log.critical(
            "Database %s was damaged (%s). Restored from %s; the damaged file is %s.corrupt-%s",
            self.db_path, problem, snapshot, self.db_path, stamp,
        )

    def _use_wal(self) -> None:
        try:
            mode = self._conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        except sqlite3.OperationalError as exc:
            mode = str(exc)
        if mode != "wal" and not self._memory:
            log.warning("WAL mode is not available for %s (%s); slow reads may delay writes", self.db_path, mode)

    def _migrate(self) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            log.warning("Database %s was written by a newer Vani (schema %s)", self.db_path, version)
            return
        if version < SCHEMA_VERSION and not self._memory:
            if self._conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'extensions'").fetchone():
                dest = f"{self.db_path}.before-v{SCHEMA_VERSION}"
                if os.path.exists(dest):
                    dest += time.strftime("-%Y%m%d-%H%M%S")
                try:
                    _copy_database(self.db_path, dest)
                    log.info("Saved %s before upgrading the database", dest)
                except (OSError, sqlite3.Error, DatabaseCorruptError) as exc:
                    # The upgrade is one transaction, so it is safe without the copy.
                    log.warning("Could not save a copy before upgrading the database: %s", exc)
        with self.transaction() as conn:
            # Read again: another process may have upgraded while we waited for the lock.
            for number in range(conn.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION):
                _MIGRATIONS[number](conn)
                conn.execute(f"PRAGMA user_version = {number + 1}")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS caller_flags (
                    number TEXT PRIMARY KEY,
                    tag TEXT NOT NULL DEFAULT 'KNOWN',
                    note TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL
                )"""
            )
            _add_columns(
                conn,
                "sip_trunks",
                {"match_ip": "TEXT NOT NULL DEFAULT ''", "outbound_proxy": "TEXT NOT NULL DEFAULT ''"},
            )
            _add_columns(
                conn,
                "forward_presets",
                {"short_code": "TEXT NOT NULL DEFAULT ''"},
            )
            self._seed_defaults(conn)

    def _seed_defaults(self, conn: sqlite3.Connection) -> None:
        """Default desks and emergency groups, once in the life of a database."""
        if conn.execute("SELECT 1 FROM settings WHERE key = 'seeded'").fetchone():
            return
        conn.executemany(
            "INSERT INTO extensions (ext, name, password) VALUES (?, ?, ?)",
            [(ext, name, generate_password()) for ext, name in _SEED_EXTENSIONS],
        )
        conn.executemany(
            "INSERT INTO hunt_groups (number, name, ring_timeout, fallback_action) VALUES (?, ?, 12, 'busy_tone')",
            _SEED_GROUPS,
        )
        conn.execute(
            "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) "
            "SELECT g.id, e.id, e.id FROM hunt_groups g, extensions e"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO forward_presets (label, target_number) VALUES (?, ?)", _SEED_PRESETS
        )
        conn.execute("INSERT INTO settings (key, value) VALUES ('seeded', '1')")

    def recover_after_restart(self) -> dict[str, Any]:
        """Clear state that belonged to the previous server process.

        Call once from the server before it accepts calls. Desks left BUSY would be
        skipped by the next emergency call. Returns the callers who were still
        waiting, so that each can be called back.
        """
        with self.transaction() as conn:
            now = int(time.time())
            reset = conn.execute(
                "UPDATE extensions SET status = 'IDLE' WHERE status IN ('BUSY', 'RINGING')"
            ).rowcount
            waiting = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM call_logs WHERE ended_at = 0 AND outcome <> 'ANSWERED' AND simulated = 0"
                )
            ]
            # The real end is unknown: end_reason says so and no talk time is invented.
            answered = conn.execute(
                "UPDATE call_logs SET status = 'COMPLETED', ended_at = ?, end_reason = 'restart' "
                "WHERE ended_at = 0 AND outcome = 'ANSWERED'",
                (now,),
            ).rowcount
            conn.execute(
                "UPDATE call_logs SET status = 'MISSED', outcome = 'MISSED', answered_by = '', "
                "ended_at = ?, end_reason = 'restart' WHERE ended_at = 0",
                (now,),
            )
            self._history_dirty = True
            missed = [
                self._call(conn.execute(f"SELECT {_CALL_COLUMNS} FROM call_logs WHERE id = ?", (i,)).fetchone())
                for i in waiting
            ]
        if reset or answered or missed:
            log.warning(
                "After restart: %d desks reset, %d answered calls closed, %d callers were still waiting",
                reset, answered, len(missed),
            )
        return {"extensions_reset": reset, "answered_closed": answered, "missed_calls": missed}

    def backup_to(self, path: str) -> str:
        """Write a consistent, checked copy (mode 0600) without pausing calls."""
        if self._memory:
            raise ValueError("An in-memory database cannot be backed up.")
        if os.path.abspath(path) == os.path.abspath(self.db_path):
            raise ValueError("The backup must not replace the live database.")
        _copy_database(self.db_path, path)
        return path

    def save_snapshot(self) -> str:
        """Refresh the copy that is used automatically if the database is damaged."""
        return self.backup_to(self.snapshot_path)

    # ── Transactions and reads ──────────────────────────────────────────────

    def _lock_freed(self) -> None:
        with contextlib.suppress(sqlite3.ProgrammingError):  # already closed
            if self._conn.in_transaction:
                log.error("Rolled back a database change that was never committed")
                self._conn.rollback()
        if self._history_dirty:
            self._history_dirty = False
            self._history_version += 1

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """All or nothing. Nested use becomes part of the outer transaction."""
        with self._lock:
            conn = self._conn
            if conn.in_transaction:
                self._savepoint += 1
                name = f"vani_{self._savepoint}"
                conn.execute(f"SAVEPOINT {name}")
                try:
                    yield conn
                except BaseException:
                    if conn.in_transaction:
                        conn.execute(f"ROLLBACK TO {name}")
                        conn.execute(f"RELEASE {name}")
                    raise
                conn.execute(f"RELEASE {name}")
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    @contextlib.contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        """Read-only connection for slow queries; does not hold up call handling."""
        if self._memory or (self._lock.owned() and self._conn.in_transaction):
            with self._lock:
                yield self._conn
            return
        with self._read_lock:
            if self._read_conn is None:
                conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=5)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only = ON")
                self._read_conn = conn
            yield self._read_conn

    def _cached(self, key: Any, compute: Callable[[sqlite3.Connection], Any]) -> Any:
        with self.reader() as conn:
            version, now = self._history_version, time.monotonic()
            hit = self._cache.get(key)
            if hit is None or hit[0] != version or now - hit[1] > CACHE_TTL_SEC or conn is self._conn:
                if len(self._cache) >= 32:
                    self._cache.clear()
                hit = (version, now, compute(conn))
                self._cache[key] = hit
            return copy.deepcopy(hit[2])

    # ── Configuration health ────────────────────────────────────────────────

    def config_warnings(self) -> list[dict[str, str]]:
        """Problems an administrator should fix, without revealing any secret."""
        out: list[dict[str, str]] = []

        def warn(code: str, target: str, message: str) -> None:
            out.append({"code": code, "target": target, "message": message})

        if self.recovered_from:
            warn("recovered", "database", "The database was damaged and restored from the last snapshot. Recent changes may be missing.")
        groups = {g["number"]: g for g in self.list_hunt_groups()}
        for number in EMERGENCY_NUMBERS:
            if number not in groups:
                warn("emergency_missing", number, f"Emergency number {number} has no hunt group.")
            elif not groups[number]["enabled"]:
                warn("emergency_disabled", number, f"Emergency number {number} is turned off.")
        for number, group in groups.items():
            if group["enabled"] and not any(m["enabled"] for m in group["members"]):
                warn("group_empty", number, f"Nobody can answer {number}: it has no enabled desk.")
        for row in self.list_extensions():
            if row["enabled"] and is_weak_password(row["ext"], row["password"]):
                warn("weak_password", row["ext"], f"Extension {row['ext']} has a password that is easy to guess.")
        return out

    # ── Extensions ──────────────────────────────────────────────────────────

    def list_extensions(self) -> list[dict[str, Any]]:
        """Includes passwords: for the config generator, never for a client."""
        with self._lock:
            return [
                dict(r) for r in self._conn.execute(f"SELECT {_EXT_COLUMNS} FROM extensions ORDER BY ext ASC")
            ]

    def list_extensions_public(self) -> list[dict[str, Any]]:
        return [_public(r, ext=r["ext"]) for r in self.list_extensions()]

    def get_extension(self, ext: str) -> dict[str, Any] | None:
        """Includes the password."""
        with self._lock:
            row = self._conn.execute(f"SELECT {_EXT_COLUMNS} FROM extensions WHERE ext = ?", (ext,)).fetchone()
            return dict(row) if row else None

    def get_extension_public(self, ext: str) -> dict[str, Any] | None:
        row = self.get_extension(ext)
        return _public(row, ext=row["ext"]) if row else None

    def add_extension(
        self, ext: str, name: str, password: str | None = None, device_type: str = "IP Phone (SIP)"
    ) -> dict[str, Any]:
        """Create a desk and append it to every hunt group."""
        ext = _number(ext, "Extension number")
        name = _clean(name, "Name")
        password = generate_password() if password is None else _clean(password, "Password")
        device_type = _clean(device_type, "Device type")
        if ext in EMERGENCY_NUMBERS or RESERVED_NUMBERS_RE.fullmatch(ext):
            raise ConflictError(f"{ext} is reserved and cannot be an extension.")
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM extensions WHERE ext = ?", (ext,)).fetchone():
                raise ConflictError(f"Extension {ext} already exists.")
            if conn.execute("SELECT 1 FROM hunt_groups WHERE number = ?", (ext,)).fetchone():
                raise ConflictError(f"{ext} is already used by a hunt group.")
            ext_id = conn.execute(
                "INSERT INTO extensions (ext, name, password, device_type, status) VALUES (?, ?, ?, ?, 'IDLE')",
                (ext, name, password, device_type),
            ).lastrowid
            conn.execute(
                "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) "
                "SELECT g.id, ?, 1 + COALESCE((SELECT MAX(priority) FROM hunt_group_members m "
                "WHERE m.hunt_group_id = g.id), 0) FROM hunt_groups g",
                (ext_id,),
            )
            return self.get_extension(ext)  # type: ignore[return-value]

    @staticmethod
    def _keep_groups_staffed(conn: sqlite3.Connection, ext: str) -> None:
        """Refuse to take away the last enabled desk of a group that is in use."""
        numbers = [
            r[0]
            for r in conn.execute(
                """
                SELECT g.number FROM extensions x
                JOIN hunt_group_members m ON m.extension_id = x.id
                JOIN hunt_groups g ON g.id = m.hunt_group_id AND g.enabled = 1
                WHERE x.ext = ? AND x.enabled = 1 AND NOT EXISTS (
                    SELECT 1 FROM hunt_group_members m2
                    JOIN extensions e2 ON e2.id = m2.extension_id AND e2.enabled = 1
                    WHERE m2.hunt_group_id = g.id AND e2.id <> x.id
                )
                ORDER BY g.number
                """,
                (ext,),
            )
        ]
        if numbers:
            raise ConflictError(
                f"Extension {ext} is the last enabled desk of {', '.join(numbers)}. Add another desk there first."
            )

    def update_extension(
        self,
        ext: str,
        *,
        name: str | None = None,
        device_type: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = _clean(name, "Name")
        if device_type is not None:
            changes["device_type"] = _clean(device_type, "Device type")
        if enabled is not None:
            changes["enabled"] = 1 if enabled else 0
        with self.transaction() as conn:
            if enabled is not None and not enabled:
                self._keep_groups_staffed(conn, ext)
            for column, value in changes.items():
                conn.execute(f"UPDATE extensions SET {column} = ? WHERE ext = ?", (value, ext))
            return self.get_extension_public(ext)

    def set_extension_password(self, ext: str, password: str | None = None) -> str:
        """Store and return the new password; None makes a random one."""
        password = generate_password() if password is None else _clean(password, "Password")
        with self.transaction() as conn:
            if not conn.execute("UPDATE extensions SET password = ? WHERE ext = ?", (password, ext)).rowcount:
                raise NotFoundError(f"Extension {ext} does not exist.")
        return password

    def delete_extension(self, ext: str) -> bool:
        with self.transaction() as conn:
            self._keep_groups_staffed(conn, ext)
            return conn.execute("DELETE FROM extensions WHERE ext = ?", (ext,)).rowcount > 0

    def set_extension_status(self, ext: str, status: str, ip_addr: str | None = None) -> bool:
        if status not in EXTENSION_STATUSES:
            raise ValueError(f"Invalid status {status!r}; expected one of {sorted(EXTENSION_STATUSES)}")
        with self._lock:
            row = self._conn.execute(
                "SELECT status, ip_addr, last_seen FROM extensions WHERE ext = ?", (ext,)
            ).fetchone()
            if not row:
                return False
            now = int(time.time())
            address = row["ip_addr"] if ip_addr is None else ip_addr
            # The monitor reports every desk every 2 s; do not sync the disk for no news.
            if (row["status"], row["ip_addr"]) == (status, address) and (
                abs(now - (row["last_seen"] or 0)) < STATUS_REFRESH_SEC
            ):
                return True
            with self.transaction() as conn:
                conn.execute(
                    "UPDATE extensions SET status = ?, ip_addr = ?, last_seen = ? WHERE ext = ?",
                    (status, address, now, ext),
                )
            return True

    def set_extension_enabled(self, ext: str, enabled: bool) -> bool:
        return self.update_extension(ext, enabled=bool(enabled)) is not None

    # ── Hunt Groups ─────────────────────────────────────────────────────────

    def _hunt_groups(self, number: str | None = None) -> list[dict[str, Any]]:
        where, args = ("WHERE number = ?", (number,)) if number is not None else ("", ())
        with self._lock:
            groups = [
                {**dict(r), "members": []}
                for r in self._conn.execute(
                    "SELECT id, number, name, ring_timeout, fallback_action, enabled "
                    f"FROM hunt_groups {where} ORDER BY number ASC",
                    args,
                )
            ]
            by_id = {g["id"]: g["members"] for g in groups}
            only = "WHERE m.hunt_group_id = ?" if len(groups) == 1 else ""
            for r in self._conn.execute(
                "SELECT m.hunt_group_id, e.id, e.ext, e.name, e.status, e.enabled, m.priority "
                f"FROM hunt_group_members m JOIN extensions e ON e.id = m.extension_id {only} "
                "ORDER BY m.priority ASC, e.ext ASC",
                (groups[0]["id"],) if only else (),
            ):
                member = dict(r)
                members = by_id.get(member.pop("hunt_group_id"))
                if members is not None:
                    members.append(member)
            return groups

    def list_hunt_groups(self) -> list[dict[str, Any]]:
        return self._hunt_groups()

    def get_hunt_group_by_number(self, number: str) -> dict[str, Any] | None:
        groups = self._hunt_groups(number)
        return groups[0] if groups else None

    @staticmethod
    def _member_ids(conn: sqlite3.Connection, member_exts: Any) -> list[int]:
        """Check a complete member list; nothing is changed before this succeeds."""
        if not isinstance(member_exts, (list, tuple)) or not all(isinstance(e, str) for e in member_exts):
            raise ValueError("Members must be a list of extension numbers.")
        if not member_exts:
            raise ValueError("A hunt group needs at least one desk.")
        repeated = sorted({e for e in member_exts if member_exts.count(e) > 1})
        if repeated:
            raise ValueError(f"Listed more than once: {', '.join(repeated)[:200]}.")
        known = {r["ext"]: r for r in conn.execute("SELECT id, ext, enabled FROM extensions")}
        unknown = [e for e in member_exts if e not in known]
        if unknown:
            raise ValueError(f"Unknown extension: {', '.join(unknown)[:200]}.")
        if not any(known[e]["enabled"] for e in member_exts):
            raise ValueError("At least one desk in a hunt group must be enabled.")
        return [known[e]["id"] for e in member_exts]

    @staticmethod
    def _set_members(conn: sqlite3.Connection, group_id: int, ids: list[int]) -> None:
        conn.execute("DELETE FROM hunt_group_members WHERE hunt_group_id = ?", (group_id,))
        conn.executemany(
            "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
            [(group_id, ext_id, order) for order, ext_id in enumerate(ids, start=1)],
        )

    def update_hunt_group(
        self,
        number: str,
        *,
        name: str | None = None,
        ring_timeout: int | None = None,
        member_exts: list[str] | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = _clean(name, "Name")
        if ring_timeout is not None:
            changes["ring_timeout"] = _ring_timeout(ring_timeout)
        if enabled is not None:
            changes["enabled"] = 1 if enabled else 0
        with self.transaction() as conn:
            row = conn.execute("SELECT id, enabled FROM hunt_groups WHERE number = ?", (number,)).fetchone()
            if not row:
                return None
            if changes.get("enabled") == 0 and number in EMERGENCY_NUMBERS:
                raise ConflictError(f"Emergency number {number} cannot be turned off.")
            if member_exts is not None:
                self._set_members(conn, row["id"], self._member_ids(conn, member_exts))
            for column, value in changes.items():
                conn.execute(f"UPDATE hunt_groups SET {column} = ? WHERE id = ?", (value, row["id"]))
            group = self.get_hunt_group_by_number(number)
            if changes.get("enabled") and not any(m["enabled"] for m in group["members"]):  # type: ignore[index]
                raise ConflictError(f"{number} has no enabled desk. Add one before turning it on.")
            return group

    def create_hunt_group(
        self, number: str, name: str, ring_timeout: int = 12, member_exts: list[str] | None = None
    ) -> dict[str, Any]:
        """member_exts None means every extension, in number order."""
        number = _number(number, "Hunt group number")
        name = _clean(name, "Name")
        ring_timeout = _ring_timeout(ring_timeout)
        if RESERVED_NUMBERS_RE.fullmatch(number):
            raise ConflictError(f"{number} is reserved and cannot be a hunt group.")
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM hunt_groups WHERE number = ?", (number,)).fetchone():
                raise ConflictError(f"Hunt group {number} already exists.")
            if conn.execute("SELECT 1 FROM extensions WHERE ext = ?", (number,)).fetchone():
                raise ConflictError(f"{number} is already used by an extension.")
            if member_exts is None:
                member_exts = [r[0] for r in conn.execute("SELECT ext FROM extensions ORDER BY ext")]
            ids = self._member_ids(conn, member_exts)
            group_id = conn.execute(
                "INSERT INTO hunt_groups (number, name, ring_timeout) VALUES (?, ?, ?)",
                (number, name, ring_timeout),
            ).lastrowid
            self._set_members(conn, int(group_id or 0), ids)
            return self.get_hunt_group_by_number(number)  # type: ignore[return-value]

    def delete_hunt_group(self, number: str) -> bool:
        if number in EMERGENCY_NUMBERS:
            raise ConflictError(f"Emergency number {number} cannot be deleted.")
        with self.transaction() as conn:
            return conn.execute("DELETE FROM hunt_groups WHERE number = ?", (number,)).rowcount > 0

    # ── SIP Trunks ──────────────────────────────────────────────────────────

    def list_trunks(self) -> list[dict[str, Any]]:
        """Includes passwords: for the config generator, never for a client."""
        with self._lock:
            return [
                dict(r) for r in self._conn.execute(f"SELECT {_TRUNK_COLUMNS} FROM sip_trunks ORDER BY id ASC")
            ]

    def list_trunks_public(self) -> list[dict[str, Any]]:
        return [_public(r) for r in self.list_trunks()]

    @staticmethod
    def _trunk_name_free(conn: sqlite3.Connection, name: str, trunk_id: int = 0) -> None:
        if conn.execute("SELECT 1 FROM sip_trunks WHERE name = ? AND id <> ?", (name, trunk_id)).fetchone():
            raise ConflictError(f"A trunk named {name} already exists.")

    def add_trunk(
        self,
        name: str,
        host: str,
        port: int = 5060,
        username: str = "",
        password: str = "",
        match_ip: str = "",
        outbound_proxy: str = "",
    ) -> dict[str, Any]:
        values = (
            _clean(name, "Name"),
            _clean(host, "Host", limit=255),
            _port(port),
            _clean(username, "Username", required=False),
            _clean(password, "Password", required=False),
            _clean(match_ip, "Match IP", limit=64, required=False),
            _clean(outbound_proxy, "Outbound proxy", limit=255, required=False),
        )
        with self.transaction() as conn:
            self._trunk_name_free(conn, values[0])
            trunk_id = conn.execute(
                "INSERT INTO sip_trunks (name, host, port, username, password, match_ip, outbound_proxy) VALUES (?, ?, ?, ?, ?, ?, ?)",
                values,
            ).lastrowid
            return dict(
                conn.execute(f"SELECT {_TRUNK_COLUMNS} FROM sip_trunks WHERE id = ?", (trunk_id,)).fetchone()
            )

    def update_trunk(
        self,
        trunk_id: int,
        *,
        name: str | None = None,
        host: str | None = None,
        port: int | None = None,
        username: str | None = None,
        password: str | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        """Change a trunk in place, so the id used by the outbound route stays the same."""
        trunk_id = _row_id(trunk_id)
        changes: dict[str, Any] = {}
        if name is not None:
            changes["name"] = _clean(name, "Name")
        if host is not None:
            changes["host"] = _clean(host, "Host", limit=255)
        if port is not None:
            changes["port"] = _port(port)
        if username is not None:
            changes["username"] = _clean(username, "Username", required=False)
        if password is not None:
            changes["password"] = _clean(password, "Password", required=False)
        if enabled is not None:
            changes["enabled"] = 1 if enabled else 0
        with self.transaction() as conn:
            if name is not None:
                self._trunk_name_free(conn, changes["name"], trunk_id)
            for column, value in changes.items():
                conn.execute(f"UPDATE sip_trunks SET {column} = ? WHERE id = ?", (value, trunk_id))
            row = conn.execute(f"SELECT {_TRUNK_COLUMNS} FROM sip_trunks WHERE id = ?", (trunk_id,)).fetchone()
            return _public(dict(row)) if row else None

    def delete_trunk(self, trunk_id: int) -> bool:
        with self.transaction() as conn:
            return conn.execute("DELETE FROM sip_trunks WHERE id = ?", (_row_id(trunk_id),)).rowcount > 0

    # ── Call Logs ───────────────────────────────────────────────────────────

    @staticmethod
    def _call(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        try:
            hops = json.loads(out.pop("hops_json") or "[]")
        except json.JSONDecodeError:
            hops = []
        out["hops"] = hops if isinstance(hops, list) else []
        out["simulated"] = bool(out["simulated"])
        return out

    @staticmethod
    def _call_row(conn: sqlite3.Connection, call_id: str) -> sqlite3.Row | None:
        return conn.execute(f"SELECT {_CALL_COLUMNS} FROM call_logs WHERE call_id = ?", (call_id,)).fetchone()

    def log_call_start(self, call_id: str, caller: str, dialed_number: str, simulated: bool = False) -> int:
        """Open a call record. A repeat for a live call (SIP retransmission) changes nothing."""
        call_id = _loose(call_id) or f"call-{secrets.token_hex(8)}"
        with self.transaction() as conn:
            now = int(time.time())
            row = self._call_row(conn, call_id)
            if row:
                if not row["ended_at"] or now - row["ended_at"] < 60:
                    return int(row["id"])
                # A caller reused an old id: keep the finished record as it was.
                conn.execute("UPDATE call_logs SET call_id = ? WHERE id = ?", (f"{call_id}~{row['id']}", row["id"]))
            self._history_dirty = True
            return int(
                conn.execute(
                    "INSERT INTO call_logs (call_id, caller, dialed_number, status, outcome, started_at, simulated) "
                    "VALUES (?, ?, ?, 'RINGING', 'OPEN', ?, ?)",
                    (call_id, _loose(caller), _loose(dialed_number), now, 1 if simulated else 0),
                ).lastrowid
                or 0
            )

    def update_call_log(
        self,
        call_id: str,
        *,
        status: str,
        answered_by: str = "",
        hops: list[dict[str, Any]] | None = None,
        ended: bool = False,
    ) -> None:
        call_id = _loose(call_id)
        with self.transaction() as conn:
            row = self._call_row(conn, call_id)
            if not row:
                return
            now = int(time.time())
            status = _loose(status, 40).upper()
            answered_at, wait_sec = row["answered_at"], row["wait_sec"]
            was_answered = row["outcome"] == "ANSWERED"
            if status in ("ANSWERED", "ANSWER") and not was_answered:
                was_answered = True
                answered_at = now
                wait_sec = max(0, now - row["started_at"])
            ended_at = row["ended_at"] or (now if ended else 0)
            if was_answered:
                outcome = "ANSWERED"
                status = "COMPLETED" if ended_at else "ANSWERED"
                answered_by = _loose(answered_by) or row["answered_by"]
            elif ended_at:
                # "Completed" without an answer is a caller nobody spoke to.
                outcome = "MISSED"
                status = "MISSED" if status in ("COMPLETED", "RINGING") else status
                answered_by = ""
            else:
                outcome = "OPEN"
            duration = row["duration_sec"]
            if ended and not row["ended_at"]:
                duration = max(0, now - answered_at) if was_answered and answered_at else 0
            conn.execute(
                "UPDATE call_logs SET status = ?, outcome = ?, answered_by = ?, hops_json = ?, answered_at = ?, "
                "ended_at = ?, duration_sec = ?, wait_sec = ? WHERE id = ?",
                (
                    status,
                    outcome,
                    _loose(answered_by),
                    row["hops_json"] if hops is None else json.dumps(hops, default=str),
                    answered_at,
                    ended_at,
                    duration,
                    wait_sec,
                    row["id"],
                ),
            )
            self._history_dirty = True

    def record_completed_call(
        self,
        *,
        call_id: str,
        caller: str,
        dialed_number: str,
        answered_by: str = "",
        status: str = "ANSWERED",
        duration_sec: int = 0,
        recording_path: str = "",
        simulated: bool = False,
        started_at: int | None = None,
        wait_sec: int | None = None,
    ) -> dict[str, Any]:
        """Store a finished call, or complete the record that has this call_id."""
        call_id = _loose(call_id) or f"call-{secrets.token_hex(8)}"
        caller, dialed_number = _loose(caller), _loose(dialed_number)
        answered_by, recording_path = _loose(answered_by), _loose(recording_path, 1000)
        duration = _loose_int(duration_sec)
        wait = None if wait_sec is None else _loose_int(wait_sec)
        status = normalize_call_status(status, answered_by, duration)
        with self.transaction() as conn:
            now = int(time.time())
            row = self._call_row(conn, call_id)
            if row:
                if status != "ANSWERED" and row["outcome"] == "ANSWERED":
                    status, answered_by = "ANSWERED", ""  # somebody did talk to this caller
                caller = row["caller"] if caller.lower() in _ANONYMOUS and row["caller"] else caller
                dialed_number = dialed_number or row["dialed_number"]
                started, ended = row["started_at"], row["ended_at"] or now
                duration = duration or row["duration_sec"] or 0
                wait = row["wait_sec"] if wait is None else wait
                answered_by = answered_by or row["answered_by"]
                recording_path = recording_path or row["recording_path"]
                simulated = simulated or bool(row["simulated"])
                answered_at = row["answered_at"]
            else:
                ended, answered_at = now, 0
                started = _loose_int(started_at, now) or now - duration - (wait or 0)
            answered = status == "ANSWERED"
            if not answered:
                duration, answered_by, answered_at = 0, "", 0
            elif not answered_at:
                answered_at = max(started, ended - duration)
            values = (
                caller, dialed_number, answered_by, status, "ANSWERED" if answered else "MISSED", started,
                answered_at, ended, duration, wait, recording_path, 1 if simulated else 0, call_id,
            )
            if row:
                conn.execute(
                    "UPDATE call_logs SET caller = ?, dialed_number = ?, answered_by = ?, status = ?, outcome = ?, "
                    "started_at = ?, answered_at = ?, ended_at = ?, duration_sec = ?, wait_sec = ?, "
                    "recording_path = ?, simulated = ?, end_reason = '' WHERE call_id = ?",
                    values,
                )
            else:
                conn.execute(
                    "INSERT INTO call_logs (caller, dialed_number, answered_by, status, outcome, started_at, "
                    "answered_at, ended_at, duration_sec, wait_sec, recording_path, simulated, call_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    values,
                )
            self._history_dirty = True
            return self._call(self._call_row(conn, call_id))  # type: ignore[arg-type]

    def get_call_log(self, call_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._call_row(self._conn, call_id)
            return self._call(row) if row else None

    @staticmethod
    def _call_filter(
        q: str = "",
        status: str = "",
        from_: Any = None,
        to: Any = None,
        before_id: Any = None,
        dialed_number: str = "",
        answered_by: str = "",
        include_simulated: bool = True,
    ) -> tuple[str, list[Any]]:
        where, args = ["1"], []
        start, end = parse_range(from_, to)
        if start is not None:
            where.append("started_at >= ?")
            args.append(start)
        if end is not None:
            where.append("started_at < ?")
            args.append(end)
        text = _loose(q, 100).translate(_NEPALI_DIGITS)
        if text:
            pattern = "%" + re.sub(r"([\\%_])", r"\\\1", text) + "%"
            columns = ("caller", "dialed_number", "answered_by", "call_id")
            where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in columns) + ")")
            args.extend([pattern] * len(columns))
        wanted = _loose(status, 40).upper()
        if wanted == "OPEN":
            where.append("ended_at = 0")
        elif wanted in ("ANSWERED", "MISSED"):
            where.append("outcome = ?")
            args.append(wanted)
        elif wanted:
            where.append("status = ?")
            args.append(wanted)
        if dialed_number:
            where.append("dialed_number = ?")
            args.append(_loose(dialed_number))
        if answered_by:
            where.append("answered_by = ?")
            args.append(_loose(answered_by))
        if not include_simulated:
            where.append("simulated = 0")
        if before_id not in (None, ""):
            before = _row_id(before_id)
            if before < 0:
                raise ValueError("The page position is not valid.")
            where.append("id < ?")
            args.append(before)
        return " AND ".join(where), args

    def list_call_logs(self, limit: int = 50, **filters: Any) -> list[dict[str, Any]]:
        """Newest first. Filters: see _call_filter; page with before_id = last id."""
        where, args = self._call_filter(**filters)
        with self.reader() as conn:
            rows = conn.execute(
                f"SELECT {_CALL_COLUMNS} FROM call_logs WHERE {where} ORDER BY id DESC LIMIT ?",
                (*args, _limit(limit)),
            ).fetchall()
        return [self._call(r) for r in rows]

    def count_call_logs(self, **filters: Any) -> int:
        where, args = self._call_filter(**filters)
        with self.reader() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM call_logs WHERE {where}", args).fetchone()[0])

    def summarize_call_logs(self, **filters: Any) -> dict[str, Any]:
        """Aggregate totals, answered/missed counts, and talk duration for matching calls."""
        clean = dict(filters)
        clean.pop("before_id", None)
        where, args = self._call_filter(**clean)
        with self.reader() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS total, "
                f"COALESCE(SUM(CASE WHEN outcome = 'ANSWERED' THEN 1 ELSE 0 END), 0) AS answered, "
                f"COALESCE(SUM(CASE WHEN outcome = 'MISSED' THEN 1 ELSE 0 END), 0) AS missed, "
                f"COALESCE(SUM(CASE WHEN outcome = 'OPEN' THEN 1 ELSE 0 END), 0) AS open_calls, "
                f"COALESCE(SUM(CASE WHEN outcome = 'ANSWERED' THEN duration_sec ELSE 0 END), 0) AS total_duration_sec, "
                f"AVG(CASE WHEN outcome = 'ANSWERED' AND duration_sec > 0 THEN duration_sec END) AS avg_duration_sec, "
                f"COALESCE(SUM(CASE WHEN COALESCE(recording_path, '') <> '' THEN 1 ELSE 0 END), 0) AS with_recordings "
                f"FROM call_logs WHERE {where}",
                args,
            ).fetchone()
        total = int(row["total"] or 0)
        answered = int(row["answered"] or 0)
        missed = int(row["missed"] or 0)
        decided = answered + missed
        return {
            "total": total,
            "answered": answered,
            "missed": missed,
            "open": int(row["open_calls"] or 0),
            "answer_rate": round(100.0 * answered / decided, 1) if decided > 0 else None,
            "total_duration_sec": int(row["total_duration_sec"] or 0),
            "avg_duration_sec": round(float(row["avg_duration_sec"]), 1) if row["avg_duration_sec"] is not None else None,
            "with_recordings": int(row["with_recordings"] or 0),
        }

    def iter_call_logs(self, **filters: Any) -> Iterator[dict[str, Any]]:
        """Every matching call, in pages, so an export never blocks other requests."""
        self._call_filter(**filters)  # report bad filters now, not halfway through a download

        def pages() -> Iterator[dict[str, Any]]:
            position = dict(filters)
            while page := self.list_call_logs(MAX_LIST_LIMIT, **position):
                yield from page
                position["before_id"] = page[-1]["id"]

        return pages()

    def purge_history(self, older_than_days: int, *, dry_run: bool = True) -> dict[str, int]:
        """Delete ended calls and resolved notes past a retention period. Opt-in."""
        days = _whole(older_than_days, "Retention period")
        if not 1 <= days <= 36500:
            raise ValueError("Retention period must be from 1 to 36500 days.")
        cutoff = nepal_day_start() - days * _DAY
        calls = "FROM call_logs WHERE ended_at > 0 AND ended_at < ?"
        notes = "FROM triage_notes WHERE status = 'RESOLVED' AND created_at < ? AND resolved_at < ?"
        with self.transaction() as conn:
            counts = {
                "calls": conn.execute(f"SELECT COUNT(*) {calls}", (cutoff,)).fetchone()[0],
                "triage_notes": conn.execute(f"SELECT COUNT(*) {notes}", (cutoff, cutoff)).fetchone()[0],
            }
            if not dry_run:
                conn.execute(f"DELETE {calls}", (cutoff,))
                conn.execute(f"DELETE {notes}", (cutoff, cutoff))
                self._history_dirty = True
            return counts

    # ── AI Triage Notes (Priority Queue for Operators & Clean Phone) ────────

    @staticmethod
    def _note(row: sqlite3.Row) -> dict[str, Any]:
        note = dict(row)
        del note["machine_json"]
        note["simulated"], note["needs_review"] = bool(note["simulated"]), bool(note["needs_review"])
        return note

    def _note_row(self, conn: sqlite3.Connection, note_id: Any) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM triage_notes WHERE id = ?", (_row_id(note_id),)).fetchone()
        if not row:
            raise NotFoundError("This triage note does not exist.")
        return self._note(row)

    @staticmethod
    def _note_event(conn: sqlite3.Connection, note_id: int, action: str, ext: str, actor: str) -> None:
        conn.execute(
            "INSERT INTO triage_events (note_id, action, ext, actor, created_at) VALUES (?, ?, ?, ?, ?)",
            (note_id, action, ext, _loose(actor), int(time.time())),
        )

    def add_triage_note(
        self,
        *,
        call_id: str,
        caller: str,
        dialed_number: str = "100",
        transcript_ne: str = "",
        transcript_en: str = "",
        summary: str = "",
        category: str = "GENERAL",
        urgency_score: int = 50,
        urgency_level: str = "MEDIUM",
        audio_path: str = "",
        stt_backend: str = "local",
        simulated: bool = False,
        needs_review: bool | None = None,
    ) -> dict[str, Any]:
        """Queue a caller. For a recording still being transcribed pass **pending_triage()."""
        machine: dict[str, Any] = {
            "transcript_ne": _words(transcript_ne),
            "transcript_en": _words(transcript_en),
            "summary": _words(summary),
            "category": _loose(category),
        }
        stt_backend = _loose(stt_backend)
        machine["needs_review"] = _needs_review(
            {**machine, "stt_backend": stt_backend, "needs_review": needs_review}
        )
        with self.transaction() as conn:
            note_id = conn.execute(
                """
                INSERT INTO triage_notes (
                    call_id, caller, dialed_number, transcript_ne, transcript_en,
                    summary, category, urgency_score, urgency_level,
                    audio_path, stt_backend, status, created_at, simulated, needs_review, machine_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'WAITING', ?, ?, ?, ?)
                """,
                (
                    _loose(call_id),
                    _loose(caller),
                    _loose(dialed_number),
                    machine["transcript_ne"],
                    machine["transcript_en"],
                    machine["summary"],
                    machine["category"],
                    _loose_int(urgency_score, 100),
                    _loose(urgency_level).upper(),
                    _loose(audio_path, 1000),
                    stt_backend,
                    int(time.time()),
                    1 if simulated else 0,
                    machine["needs_review"],
                    json.dumps(machine),
                ),
            ).lastrowid
            self._note_event(conn, int(note_id or 0), "create", "", "")
            self._history_dirty = True
            return self._note_row(conn, note_id)

    def update_triage_result(self, note_id: int, result: dict[str, Any]) -> dict[str, Any] | None:
        """Add a finished transcription to a note; None if the note is gone.

        Runs while dispatchers work, so it never touches who has the note or whether
        it is resolved, only ever raises the priority, and leaves every field alone
        that no longer holds what the machine wrote.
        """
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM triage_notes WHERE id = ?", (_row_id(note_id),)).fetchone()
            if not row:
                return None
            backend = _loose(result.get("stt_backend")) or "local"
            if backend.startswith("stt-") and not row["stt_backend"].startswith("stt-"):
                return self._note_row(conn, row["id"])  # a failed retry must not erase a transcript
            fresh: dict[str, Any] = {k: _words(result.get(k)) for k in ("transcript_ne", "transcript_en", "summary")}
            fresh["category"] = _loose(result.get("category")) or row["category"]
            fresh["needs_review"] = _needs_review(
                {**fresh, "stt_backend": backend, "needs_review": result.get("needs_review")}
            )
            written = json.loads(row["machine_json"] or "{}")
            values = {k: v for k, v in fresh.items() if k not in written or row[k] == written[k]}
            written.update(values)

            score = max(int(row["urgency_score"]), _loose_int(result.get("urgency_score"), 100))
            level = max(
                row["urgency_level"],
                _loose(result.get("urgency_level")).upper(),
                key=lambda name: _URGENCY_RANK.get(name, -1),
            )
            values.update(
                urgency_score=score, urgency_level=level, stt_backend=backend, machine_json=json.dumps(written)
            )
            conn.execute(
                f"UPDATE triage_notes SET {', '.join(f'{k} = ?' for k in values)} WHERE id = ?",
                (*values.values(), row["id"]),
            )
            self._note_event(conn, row["id"], "transcribed", "", "system")
            self._history_dirty = True
            return self._note_row(conn, row["id"])

    def list_pending_transcriptions(self) -> list[dict[str, Any]]:
        """Unresolved recordings that were never tried (restart, full queue), most urgent first."""
        with self._lock:
            return [
                self._note(r)
                for r in self._conn.execute(
                    "SELECT * FROM triage_notes WHERE status IN ('WAITING', 'ASSIGNED') "
                    "AND stt_backend IN ('stt-pending', 'stt-busy', 'stt-cancelled') AND audio_path <> '' ORDER BY urgency_score DESC, id"
                )
            ]

    def list_triage_notes(
        self, *, include_resolved: bool = False, limit: int = 100, open_limit: int | None = None
    ) -> list[dict[str, Any]]:
        """Open notes (WAITING first, then by urgency), then resolved ones if asked.

        Open notes are never cut off unless open_limit is given; then CRITICAL notes
        are the last to go. limit applies to resolved notes only.
        """
        order = "CASE status WHEN 'WAITING' THEN 0 ELSE 1 END, urgency_score DESC, created_at ASC, id ASC"
        with self._lock:
            conn = self._conn
            rows = conn.execute(
                f"""
                SELECT * FROM (
                    SELECT * FROM triage_notes WHERE status IN ('WAITING', 'ASSIGNED')
                    ORDER BY urgency_level = 'CRITICAL' DESC, {order} LIMIT ?
                ) ORDER BY {order}
                """,
                (-1 if open_limit is None else _limit(open_limit, MAX_LIST_LIMIT),),
            ).fetchall()
            if include_resolved:
                rows += conn.execute(
                    "SELECT * FROM triage_notes WHERE status = 'RESOLVED' "
                    "ORDER BY resolved_at DESC, id DESC LIMIT ?",
                    (_limit(limit, 100),),
                ).fetchall()
            notes = [self._note(r) for r in rows]
            counts = {
                caller: conn.execute(
                    "SELECT COUNT(*) FROM call_logs WHERE caller = ? AND simulated = 0", (caller,)
                ).fetchone()[0]
                for caller in {n["caller"] for n in notes}
                if caller.strip().lower() not in _ANONYMOUS
            }
        for note in notes:
            note["caller_call_count"] = counts.get(note["caller"], 0)
        return notes

    def get_triage_counts(self) -> dict[str, int]:
        """True totals, whatever limit a list was read with."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, urgency_level = 'CRITICAL', COUNT(*) FROM triage_notes GROUP BY 1, 2"
            ).fetchall()

        def total(*statuses: str, critical: bool = False) -> int:
            return sum(n for status, crit, n in rows if status in statuses and (crit or not critical))

        return {
            "waiting": total("WAITING"),
            "critical_waiting": total("WAITING", critical=True),
            "assigned": total("ASSIGNED"),
            "critical": total("WAITING", "ASSIGNED", critical=True),
            "open": total("WAITING", "ASSIGNED"),
            "resolved": total("RESOLVED"),
            "total": sum(r[2] for r in rows),
        }

    def claim_triage_note(self, note_id: int, ext: str, actor: str = "", force: bool = False) -> dict[str, Any]:
        """Give an open note to one desk; only one of several simultaneous claims wins."""
        with self.transaction() as conn:
            note = self._note_row(conn, note_id)
            if not isinstance(ext, str) or not conn.execute(
                "SELECT 1 FROM extensions WHERE ext = ? AND enabled = 1", (ext,)
            ).fetchone():
                raise ValueError("Choose an existing, enabled desk.")
            if note["status"] == "RESOLVED":
                raise ConflictError("This note is already resolved.", note)
            if note["status"] == "ASSIGNED":
                if note["assigned_ext"] == ext:
                    return note
                if not force:
                    raise ConflictError(f"Desk {note['assigned_ext']} already has this note.", note)
            conn.execute(
                "UPDATE triage_notes SET status = 'ASSIGNED', assigned_ext = ?, claimed_at = ? WHERE id = ?",
                (ext, int(time.time()), note["id"]),
            )
            self._note_event(conn, note["id"], "takeover" if note["status"] == "ASSIGNED" else "claim", ext, actor)
            return self._note_row(conn, note["id"])

    def resolve_triage_note(self, note_id: int, actor: str = "", ext: str = "") -> dict[str, Any]:
        """Close a note. With ext, only if no other desk holds it."""
        with self.transaction() as conn:
            note = self._note_row(conn, note_id)
            if note["status"] == "RESOLVED":
                raise ConflictError("This note is already resolved.", note)
            if ext and note["status"] == "ASSIGNED" and note["assigned_ext"] != ext:
                raise ConflictError(f"Desk {note['assigned_ext']} has this note.", note)
            conn.execute(
                "UPDATE triage_notes SET status = 'RESOLVED', resolved_at = ?, resolved_by = ? WHERE id = ?",
                (int(time.time()), _loose(actor), note["id"]),
            )
            self._note_event(conn, note["id"], "resolve", _loose(ext) or note["assigned_ext"], actor)
            return self._note_row(conn, note["id"])

    def _to_waiting(self, conn: sqlite3.Connection, note: dict[str, Any], action: str, actor: str) -> dict[str, Any]:
        conn.execute(
            "UPDATE triage_notes SET status = 'WAITING', assigned_ext = '', claimed_at = 0, "
            "resolved_at = 0, resolved_by = '' WHERE id = ?",
            (note["id"],),
        )
        self._note_event(conn, note["id"], action, note["assigned_ext"], actor)
        return self._note_row(conn, note["id"])

    def reopen_triage_note(self, note_id: int, actor: str = "") -> dict[str, Any]:
        """Put a resolved note back in the queue for any desk."""
        with self.transaction() as conn:
            note = self._note_row(conn, note_id)
            if note["status"] != "RESOLVED":
                raise ConflictError("This note is not resolved.", note)
            return self._to_waiting(conn, note, "reopen", actor)

    def list_triage_events(self, note_id: int) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT id, note_id, action, ext, actor, created_at FROM triage_events "
                    "WHERE note_id = ? ORDER BY id",
                    (_row_id(note_id),),
                )
            ]

    def update_triage_status(self, note_id: int, status: str, assigned_ext: str = "") -> dict[str, Any] | None:
        """Older entry point; None if the note does not exist."""
        try:
            if status == "ASSIGNED":
                return self.claim_triage_note(note_id, assigned_ext)
            if status == "RESOLVED":
                return self.resolve_triage_note(note_id)
            if status == "WAITING":
                with self.transaction() as conn:
                    note = self._note_row(conn, note_id)
                    if note["status"] == "WAITING":
                        return note
                    action = "reopen" if note["status"] == "RESOLVED" else "release"
                    return self._to_waiting(conn, note, action, "")
        except NotFoundError:
            return None
        raise ValueError(f"Invalid triage status {status!r}")

    # ── Settings & Call Statistics ──────────────────────────────────────────

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def is_ai_triage_enabled(self) -> bool:
        default = "1" if os.environ.get("VANI_AI_TRIAGE", "0") == "1" else "0"
        return self.get_setting("ai_triage_enabled", default) == "1"

    def set_ai_triage_enabled(self, enabled: bool) -> bool:
        self.set_setting("ai_triage_enabled", "1" if enabled else "0")
        return enabled

    def get_call_stats(self) -> dict[str, int]:
        """All-time and today's (Nepal day) totals. answered + missed + still ringing = total."""
        today = nepal_day_start()

        def compute(conn: sqlite3.Connection) -> dict[str, int]:
            def tally(sql: str, *args: Any) -> dict[Any, int]:
                return {r[0]: r[1] for r in conn.execute(sql, args)}

            ever = tally("SELECT outcome, COUNT(*) FROM call_logs WHERE simulated = 0 GROUP BY outcome")
            day = tally(
                "SELECT outcome, COUNT(*) FROM call_logs WHERE simulated = 0 AND started_at >= ? GROUP BY outcome",
                today,
            )
            return {
                "total_calls": sum(ever.values()),
                "answered_calls": ever.get("ANSWERED", 0),
                "missed_calls": ever.get("MISSED", 0),
                "today_total": sum(day.values()),
                "today_answered": day.get("ANSWERED", 0),
                "today_missed": day.get("MISSED", 0),
                "open_calls": conn.execute(
                    "SELECT COUNT(*) FROM call_logs WHERE ended_at = 0 AND +simulated = 0"
                ).fetchone()[0],
                "simulated_calls": conn.execute("SELECT COUNT(*) FROM call_logs WHERE simulated = 1").fetchone()[0],
            }

        stats = self._cached(("stats", today), compute)
        triage = self.get_triage_counts()
        for key in ("total", "waiting", "resolved", "assigned", "critical", "critical_waiting"):
            stats[f"triage_{key}"] = triage[key]
        return stats

    def get_reports(self, from_: Any = None, to: Any = None) -> dict[str, Any]:
        """Call volume, answer performance and repeat callers; simulated calls excluded."""
        start, end = parse_range(from_, to)
        low, high = start or 0, _MAX_TS if end is None else end
        report = self._cached(("reports", low, high), lambda conn: self._report(conn, low, high))
        report["range"] = {"from": start, "to": end}
        report["stats"] = self.get_call_stats()
        return report

    @staticmethod
    def _report(conn: sqlite3.Connection, low: int, high: int) -> dict[str, Any]:
        span = (low, high)

        def rows(sql: str, *args: Any) -> list[dict[str, Any]]:
            return [dict(r) for r in conn.execute(sql, args or span)]

        calls = "FROM call_logs WHERE simulated = 0 AND started_at >= ? AND started_at < ?"
        split = "SUM(outcome = 'ANSWERED') AS answered, SUM(outcome = 'MISSED') AS missed"
        summary = rows(
            f"""SELECT COUNT(*) AS total, COALESCE(SUM(outcome = 'ANSWERED'), 0) AS answered,
                COALESCE(SUM(outcome = 'MISSED'), 0) AS missed,
                ROUND(AVG(CASE WHEN outcome = 'ANSWERED' AND duration_sec > 0 THEN duration_sec END), 1)
                    AS avg_talk_sec,
                ROUND(AVG(CASE WHEN outcome = 'ANSWERED' THEN wait_sec END), 1) AS avg_wait_sec,
                MAX(CASE WHEN outcome = 'ANSWERED' THEN wait_sec END) AS max_wait_sec {calls}"""
        )[0]
        decided = summary["answered"] + summary["missed"]
        summary["answer_rate"] = round(100 * summary["answered"] / decided, 1) if decided else None

        # A call and the triage note taken during it are one contact. With a single
        # MAX(), SQLite takes dialed_number from the row that has the maximum.
        callers = rows(
            f"""
            SELECT *, COUNT(*) OVER () AS uniq, SUM(total_calls > 1) OVER () AS rep FROM (
                SELECT caller, COUNT(*) AS total_calls, dialed_number AS last_dialed, MAX(ts) AS last_call_at
                FROM (
                    SELECT caller, dialed_number, started_at AS ts {calls}
                    UNION ALL
                    SELECT caller, dialed_number, created_at FROM triage_notes t
                    WHERE simulated = 0 AND created_at >= ? AND created_at < ?
                      AND NOT EXISTS (SELECT 1 FROM call_logs c WHERE c.call_id = t.call_id)
                )
                WHERE NOT {_ANON_SQL}
                GROUP BY caller
            )
            ORDER BY total_calls DESC, last_call_at DESC LIMIT 50
            """,
            *span, *span,
        )
        unique = callers[0]["uniq"] if callers else 0
        repeat = callers[0]["rep"] if callers else 0
        for c in callers:
            del c["uniq"], c["rep"]

        daily = rows(
            f"SELECT (started_at + {_NPT_OFFSET}) / {_DAY} AS day, COUNT(*) AS count, {split} {calls} "
            "GROUP BY day ORDER BY day DESC LIMIT 366"
        )[::-1]
        for d in daily:
            d["date"] = (_dt.date(1970, 1, 1) + _dt.timedelta(days=d.pop("day"))).isoformat()
        by_hour = {
            r["hour"]: r
            for r in rows(
                f"SELECT (started_at + {_NPT_OFFSET}) % {_DAY} / 3600 AS hour, COUNT(*) AS count, {split} {calls} "
                "GROUP BY hour"
            )
        }
        return {
            "summary": summary,
            "unique_callers": unique,
            "repeat_caller_count": repeat,
            "top_callers": callers,
            "repeated_callers": [c for c in callers if c["total_calls"] > 1],
            "by_service": rows(
                f"SELECT dialed_number, COUNT(*) AS count, {split} {calls} GROUP BY dialed_number ORDER BY count DESC"
            ),
            "by_category": rows(
                "SELECT category, COUNT(*) AS count, MAX(urgency_score) AS max_urgency FROM triage_notes "
                "WHERE simulated = 0 AND created_at >= ? AND created_at < ? GROUP BY category ORDER BY count DESC"
            ),
            "by_desk": rows(
                f"SELECT answered_by AS ext, COUNT(*) AS answered, SUM(duration_sec) AS talk_sec {calls} "
                "AND outcome = 'ANSWERED' AND answered_by <> '' GROUP BY answered_by ORDER BY answered DESC"
            ),
            "daily": daily,
            "hourly": [by_hour.get(h, {"hour": h, "count": 0, "answered": 0, "missed": 0}) for h in range(24)],
        }

    # ── Call Forward Presets ────────────────────────────────────────────────

    def list_forward_presets(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute("SELECT id, label, target_number, short_code FROM forward_presets ORDER BY id ASC")
            ]

    def add_forward_preset(self, label: str, target_number: str, short_code: str = "") -> dict[str, Any]:
        label, target_number = _clean(label, "Label"), _clean(target_number, "Number", limit=32)
        code = _clean(short_code, "Short code", limit=16, required=False)
        with self.transaction() as conn:
            if conn.execute("SELECT 1 FROM forward_presets WHERE target_number = ?", (target_number,)).fetchone():
                raise ConflictError(f"There is already a preset for {target_number}.")
            preset_id = conn.execute(
                "INSERT INTO forward_presets (label, target_number, short_code) VALUES (?, ?, ?)",
                (label, target_number, code),
            ).lastrowid
            return {"id": preset_id, "label": label, "target_number": target_number, "short_code": code}

    def delete_forward_preset(self, preset_id: int) -> bool:
        with self.transaction() as conn:
            return conn.execute("DELETE FROM forward_presets WHERE id = ?", (_row_id(preset_id),)).rowcount > 0

    # ── Caller Flags (VIP / Nuisance / Known) ───────────────────────────────

    def list_caller_flags(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                dict(r)
                for r in self._conn.execute(
                    "SELECT number, tag, note, updated_by, updated_at FROM caller_flags ORDER BY updated_at DESC"
                )
            ]

    def set_caller_flag(self, number: str, tag: str, note: str = "", updated_by: str = "") -> dict[str, Any]:
        num = _clean(number, "Number", limit=40)
        t = str(tag or "KNOWN").strip().upper()
        if t not in ("VIP", "NUISANCE", "KNOWN"):
            raise ValueError("Tag must be VIP, NUISANCE, or KNOWN")
        n = _clean(note, "Note", limit=200) if str(note or "").strip() else ""
        now = int(time.time())
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO caller_flags (number, tag, note, updated_by, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(number) DO UPDATE SET
                     tag = excluded.tag, note = excluded.note,
                     updated_by = excluded.updated_by, updated_at = excluded.updated_at""",
                (num, t, n, str(updated_by or ""), now),
            )
            return {"number": num, "tag": t, "note": n, "updated_by": str(updated_by or ""), "updated_at": now}

    def clear_caller_flag(self, number: str) -> bool:
        num = str(number or "").strip()
        if not num:
            return False
        with self.transaction() as conn:
            return conn.execute("DELETE FROM caller_flags WHERE number = ?", (num,)).rowcount > 0
