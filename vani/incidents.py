"""Incident records and the missed-call callback queue.

Every state change happens in one BEGIN IMMEDIATE transaction while holding the shared
database lock, so two operators (threads, or two processes on the same file) can never
both win the same claim or silently overwrite each other's incident edits.

Errors are IncidentError subclasses carrying an HTTP ``status``, a machine-readable
``code`` and, for conflicts, the ``current`` record so a client can show what changed.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator
from urllib.parse import quote

PRIORITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
STATUSES = ("NEW", "ASSIGNED", "DISPATCHED", "ON_SCENE", "CLOSED")
CALLBACK_STATUSES = ("PENDING", "IN_PROGRESS", "DONE")

# Backward steps exist to recall a unit or correct a mis-click. CLOSED -> * is a reopen.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "NEW": ("ASSIGNED", "DISPATCHED", "CLOSED"),
    "ASSIGNED": ("NEW", "DISPATCHED", "CLOSED"),
    "DISPATCHED": ("ASSIGNED", "ON_SCENE", "CLOSED"),
    "ON_SCENE": ("DISPATCHED", "CLOSED"),
    "CLOSED": ("NEW", "ASSIGNED"),
}

# A claimed callback returns to the queue after this long without activity, so a caller is
# not forgotten because an operator went off shift.
CLAIM_TTL_SEC = 15 * 60

MAX_LIMIT = 500
NEPAL_TZ = timezone(timedelta(hours=5, minutes=45))

_TEXT_LIMITS = {
    "category": 60,
    "location": 300,
    "summary": 4000,
    "assigned_to": 80,
    "unit": 80,
}
_EDITABLE = ("service", "category", "priority", "status", "location", "summary", "assigned_to", "unit", "caller")
_NO_NUMBER = {"", "unknown", "anonymous", "private", "restricted", "unavailable", "withheld", "asterisk", "s"}


class IncidentError(ValueError):
    """Invalid input. The message is safe to show to the operator."""

    status = 400

    def __init__(self, message: str, code: str = "invalid", current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.current = current

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {"error": str(self), "code": self.code}
        if self.current is not None:
            out["current"] = self.current
        return out


class NotFoundError(IncidentError):
    status = 404

    def __init__(self, message: str) -> None:
        super().__init__(message, "not_found")


class ConflictError(IncidentError):
    status = 409


# ── Pure helpers ────────────────────────────────────────────────────────


def number_key(value: Any) -> str:
    """Comparable form of a caller number; '' when the number is hidden or unknown.

    +977-9841234567, 009779841234567, 09841234567 and 9841234567 all give 9841234567.
    """
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    in_brackets = re.search(r"<([^>]*)>", text)
    if in_brackets:
        text = in_brackets.group(1)
    text = re.sub(r"^(?:sips?|tel):", "", text.strip(), flags=re.I)
    text = re.split(r"[@;]", text, maxsplit=1)[0].strip().casefold()
    if text in _NO_NUMBER:
        return ""
    text = text.removesuffix("-web")
    if any(c.isalpha() for c in text):
        return text
    digits = "".join(str(unicodedata.decimal(c)) for c in text if c.isdecimal())
    if len(digits) >= 8:
        if digits.startswith("00"):
            digits = digits[2:]
        if digits.startswith("977") and len(digits) >= 11:
            digits = digits[3:]
        if digits.startswith("0"):
            digits = digits[1:]
    return digits


def _is_control(char: str, multiline: bool) -> bool:
    return unicodedata.category(char) == "Cc" and not (multiline and char in "\n\t")


def _text(value: Any, label: str, limit: int, *, multiline: bool = False, required: bool = False) -> str:
    if value is None:
        value = ""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise IncidentError(f"{label} must be text.")
    text = unicodedata.normalize("NFC", str(value)).replace("\r\n", "\n").strip()
    if any(_is_control(c, multiline) or 0xD800 <= ord(c) <= 0xDFFF for c in text):
        raise IncidentError(f"{label} contains characters that are not allowed.")
    if len(text) > limit:
        raise IncidentError(f"{label} is too long (maximum {limit} characters).")
    if required and not text:
        raise IncidentError(f"{label} is required.")
    return text


def _lenient(value: Any, limit: int) -> str:
    """Clean without ever refusing: a missed emergency call must always be stored."""
    text = str(value if value is not None else "")
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cs") else c for c in text)
    return text.strip()[:limit]


def _choice(value: Any, label: str, allowed: tuple[str, ...]) -> str:
    text = str(value or "").strip().upper()
    if text not in allowed:
        raise IncidentError(f"{label} must be one of: {', '.join(allowed)}.")
    return text


def _service(value: Any) -> str:
    text = _text(value, "Service", 6)
    if text and not re.fullmatch(r"[0-9]{2,6}", text):
        raise IncidentError("Service must be an emergency number such as 100.")
    return text


def _field(name: str, value: Any) -> str:
    if name == "priority":
        return _choice(value, "Priority", PRIORITIES)
    if name == "status":
        return _choice(value, "Status", STATUSES)
    if name == "service":
        return _service(value)
    if name == "caller":
        return _text(value, "Caller", 80)
    label = name.replace("_", " ").capitalize()
    text = _text(value, label, _TEXT_LIMITS[name], multiline=name in ("summary", "location"))
    if name == "category":
        return text.upper() or "GENERAL"
    return text


def _who(user: Any) -> str:
    """Accept a username or the user dict from Auth."""
    if isinstance(user, dict):
        user = user.get("username")
    return _lenient(user, 80) or "system"


def _record_id(value: Any, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    if isinstance(value, bool) or not 0 < number < 2**63:
        raise NotFoundError(f"{label} not found.")
    return number


def _limit(value: Any) -> int:
    try:
        return max(1, min(MAX_LIMIT, int(value)))
    except (TypeError, ValueError):
        raise IncidentError("Limit must be a number.") from None


def _before(value: Any) -> int | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = 0
    if not 0 < number < 2**63:
        raise IncidentError("before_id must be a positive number.")
    return number


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _statuses(value: Any, allowed: tuple[str, ...], open_ones: tuple[str, ...]) -> tuple[str, ...]:
    """Parse a filter: one status, a comma-separated list, OPEN, or nothing/ALL."""
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple, set)) else str(value).split(",")
    out: list[str] = []
    for item in items:
        name = str(item).strip().upper()
        if name in ("", "ALL"):
            continue
        out.extend(open_ones if name == "OPEN" else (_choice(name, "Status", allowed),))
    return tuple(dict.fromkeys(out))


# ── Store ───────────────────────────────────────────────────────────────


class Incidents:
    def __init__(
        self,
        db: Any,
        *,
        claim_ttl_sec: int = CLAIM_TTL_SEC,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.db = db
        self.claim_ttl_sec = int(claim_ttl_sec)
        self._clock = clock
        self._init_schema()

    def _now(self) -> int:
        return int(self._clock())

    def _init_schema(self) -> None:
        statements = (
            """CREATE TABLE IF NOT EXISTS incidents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ref TEXT NOT NULL UNIQUE,
                call_id TEXT NOT NULL DEFAULT '',
                caller TEXT NOT NULL DEFAULT '',
                caller_key TEXT NOT NULL DEFAULT '',
                service TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT 'GENERAL',
                priority TEXT NOT NULL DEFAULT 'MEDIUM',
                status TEXT NOT NULL DEFAULT 'NEW',
                location TEXT NOT NULL DEFAULT '',
                summary TEXT NOT NULL DEFAULT '',
                assigned_to TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '',
                version INTEGER NOT NULL DEFAULT 1,
                created_by TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                closed_at INTEGER
            )""",
            "CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status, id)",
            "CREATE INDEX IF NOT EXISTS idx_incidents_caller ON incidents(caller_key, id)",
            "CREATE INDEX IF NOT EXISTS idx_incidents_call ON incidents(call_id)",
            """CREATE TABLE IF NOT EXISTS incident_counters (
                year INTEGER PRIMARY KEY,
                last INTEGER NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS incident_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                incident_id INTEGER NOT NULL REFERENCES incidents(id),
                at INTEGER NOT NULL,
                user TEXT NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                changes_json TEXT NOT NULL DEFAULT '{}'
            )""",
            "CREATE INDEX IF NOT EXISTS idx_incident_events ON incident_events(incident_id, id)",
            """CREATE TABLE IF NOT EXISTS callbacks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                call_id TEXT NOT NULL DEFAULT '',
                caller TEXT NOT NULL,
                caller_key TEXT NOT NULL DEFAULT '',
                dialed_number TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT 'MISSED',
                status TEXT NOT NULL DEFAULT 'PENDING',
                missed_count INTEGER NOT NULL DEFAULT 1,
                attempts INTEGER NOT NULL DEFAULT 0,
                claimed_by TEXT NOT NULL DEFAULT '',
                claimed_at INTEGER,
                last_claimed_by TEXT NOT NULL DEFAULT '',
                last_attempt_at INTEGER,
                outcome TEXT NOT NULL DEFAULT '',
                done_by TEXT NOT NULL DEFAULT '',
                done_at INTEGER,
                created_at INTEGER NOT NULL,
                last_missed_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )""",
            "CREATE INDEX IF NOT EXISTS idx_callbacks_status ON callbacks(status, id)",
            # The database itself guarantees one open callback per known number.
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_callbacks_open_caller
                ON callbacks(caller_key) WHERE caller_key <> '' AND status <> 'DONE'""",
            """CREATE TABLE IF NOT EXISTS callback_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                callback_id INTEGER NOT NULL REFERENCES callbacks(id),
                at INTEGER NOT NULL,
                user TEXT NOT NULL,
                kind TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                call_id TEXT NOT NULL DEFAULT '',
                dialed_number TEXT NOT NULL DEFAULT ''
            )""",
            "CREATE INDEX IF NOT EXISTS idx_callback_events ON callback_events(callback_id, id)",
            """CREATE INDEX IF NOT EXISTS idx_callback_events_call
                ON callback_events(call_id) WHERE kind = 'MISSED' AND call_id <> ''""",
            """CREATE TABLE IF NOT EXISTS shift_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                author TEXT NOT NULL,
                level TEXT NOT NULL DEFAULT 'INFO',
                message TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                cleared_at INTEGER,
                cleared_by TEXT NOT NULL DEFAULT ''
            )""",
        )
        with self._tx() as conn:
            for statement in statements:
                conn.execute(statement)

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """Exclusive write transaction; commits on success and rolls back on any exception."""
        with self.db._lock:
            conn = self.db._conn
            if conn.in_transaction:
                # Only possible if other code on this connection left work uncommitted.
                # Keep that work, but undo ours alone on failure.
                conn.execute("SAVEPOINT vani_incidents")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK TO vani_incidents")
                    conn.execute("RELEASE vani_incidents")
                    raise
                conn.execute("RELEASE vani_incidents")
                conn.commit()
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    # ── Incidents ───────────────────────────────────────────────────────

    @staticmethod
    def _incident(row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        out.pop("caller_key")
        out["allowed_statuses"] = list(TRANSITIONS[out["status"]])
        return out

    def _load(self, conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone()
        if row is None:
            raise NotFoundError("Incident not found.")
        out = self._incident(row)
        out["timeline"] = [
            {
                "id": e["id"],
                "at": e["at"],
                "user": e["user"],
                "kind": e["kind"],
                "text": e["text"],
                "changes": json.loads(e["changes_json"]),
            }
            for e in conn.execute("SELECT * FROM incident_events WHERE incident_id = ? ORDER BY id", (incident_id,))
        ]
        return out

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        incident_id: int,
        at: int,
        user: str,
        kind: str,
        text: str = "",
        changes: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            "INSERT INTO incident_events (incident_id, at, user, kind, text, changes_json) VALUES (?, ?, ?, ?, ?, ?)",
            (incident_id, at, user, kind, text, json.dumps(changes or {}, ensure_ascii=False)),
        )

    def create(self, data: dict[str, Any], user: Any = "", *, allow_duplicate: bool = False) -> dict[str, Any]:
        """Open an incident. A second incident for the same call_id is a conflict carrying
        the existing one, so two desks do not each send a unit."""
        if not isinstance(data, dict):
            raise IncidentError("Incident details are required.")
        who = _who(user)
        fields = {name: _field(name, data.get(name)) for name in _EDITABLE if name not in ("priority", "status")}
        fields["priority"] = _field("priority", data.get("priority") or "MEDIUM")
        fields["call_id"] = _text(data.get("call_id"), "Call ID", 200)
        note = _text(data.get("note"), "Note", 4000, multiline=True)
        fields["status"] = "ASSIGNED" if fields["assigned_to"] else "NEW"
        if str(data.get("status") or fields["status"]).strip().upper() not in ("NEW", fields["status"]):
            raise IncidentError("A new incident starts as NEW, or ASSIGNED when assigned_to is given.")

        with self._tx() as conn:
            if fields["call_id"] and not allow_duplicate:
                row = conn.execute(
                    "SELECT id FROM incidents WHERE call_id = ? ORDER BY id DESC LIMIT 1", (fields["call_id"],)
                ).fetchone()
                if row:
                    existing = self._load(conn, row["id"])
                    message = f"This call already has incident {existing['ref']}."
                    if existing["status"] == "CLOSED":
                        message += " It is closed; reopen it instead."
                    raise ConflictError(message, "duplicate_call", existing)
            now = self._now()
            year = datetime.fromtimestamp(now, NEPAL_TZ).year
            conn.execute(
                "INSERT INTO incident_counters (year, last) VALUES (?, 1) "
                "ON CONFLICT(year) DO UPDATE SET last = last + 1",
                (year,),
            )
            seq = conn.execute("SELECT last FROM incident_counters WHERE year = ?", (year,)).fetchone()[0]
            record = {
                **fields,
                "ref": f"{year}-{seq:06d}",
                "caller_key": number_key(fields["caller"]),
                "created_by": who,
                "created_at": now,
                "updated_at": now,
            }
            cur = conn.execute(
                f"INSERT INTO incidents ({', '.join(record)}) VALUES ({', '.join('?' * len(record))})",
                tuple(record.values()),
            )
            incident_id = int(cur.lastrowid)
            self._event(conn, incident_id, now, who, "CREATED", "", {"status": [None, fields["status"]]})
            if note:
                self._event(conn, incident_id, now, who, "NOTE", note)
            return self._load(conn, incident_id)

    def get(self, incident_id: Any) -> dict[str, Any]:
        """Full record including timeline. Raises NotFoundError."""
        incident_id = _record_id(incident_id, "Incident")
        with self.db._lock:
            return self._load(self.db._conn, incident_id)

    def update(self, incident_id: Any, changes: dict[str, Any], version: Any, user: Any = "") -> dict[str, Any]:
        """Apply field and/or status changes if ``version`` is still current.

        ``changes`` may include ``note``, stored with the change (e.g. why it was reopened).
        """
        incident_id = _record_id(incident_id, "Incident")
        if not isinstance(changes, dict):
            raise IncidentError("Changes are required.")
        if isinstance(version, bool) or not re.fullmatch(r"[0-9]{1,18}", str(version if version is not None else "")):
            raise IncidentError("The incident version is required.", "version_required")
        wanted = {k: v for k, v in changes.items() if k not in ("version", "note")}
        unknown = sorted(str(k) for k in wanted if k not in _EDITABLE)
        if unknown:
            raise IncidentError(f"These fields cannot be changed: {', '.join(unknown)}.")
        clean = {name: _field(name, value) for name, value in wanted.items()}
        note = _text(changes.get("note"), "Note", 4000, multiline=True)
        if not clean and not note:
            raise IncidentError("There is nothing to change.")
        who = _who(user)

        with self._tx() as conn:
            old = self._load(conn, incident_id)
            if int(version) != old["version"]:
                raise ConflictError(
                    "Someone else changed this incident. Check the latest details and try again.",
                    "version_conflict",
                    old,
                )
            self._apply_status_rules(old, clean, who)
            diff = {k: [old[k], v] for k, v in clean.items() if v != old[k]}
            if not diff and not note:
                return old
            now = self._now()
            if diff:
                values: dict[str, Any] = {k: pair[1] for k, pair in diff.items()}
                if "caller" in values:
                    values["caller_key"] = number_key(values["caller"])
                if "status" in values:
                    values["closed_at"] = now if values["status"] == "CLOSED" else None
                values["updated_at"] = now
                cur = conn.execute(
                    f"UPDATE incidents SET {', '.join(f'{k} = ?' for k in values)}, version = version + 1 "
                    "WHERE id = ? AND version = ?",
                    (*values.values(), incident_id, old["version"]),
                )
                if cur.rowcount != 1:  # unreachable while writes hold the lock; never overwrite regardless
                    raise ConflictError("Someone else changed this incident.", "version_conflict", old)
                kind = "UPDATED"
                if "status" in diff:
                    kind = "REOPENED" if old["status"] == "CLOSED" else "STATUS"
                self._event(conn, incident_id, now, who, kind, note, diff)
            else:
                conn.execute("UPDATE incidents SET updated_at = ? WHERE id = ?", (now, incident_id))
                self._event(conn, incident_id, now, who, "NOTE", note)
            return self._load(conn, incident_id)

    @staticmethod
    def _apply_status_rules(old: dict[str, Any], clean: dict[str, str], who: str) -> None:
        """Check the transition and keep status and assigned_to consistent (edits clean)."""
        before = old["status"]
        if clean.get("status") == before:  # forms send every field; an unchanged status is no request
            del clean["status"]
        assignee = clean.get("assigned_to", old["assigned_to"])
        if "status" not in clean and "assigned_to" in clean:
            if before == "NEW" and assignee:
                clean["status"] = "ASSIGNED"
            elif before == "ASSIGNED" and not assignee:
                clean["status"] = "NEW"
        after = clean.get("status", before)

        if after != before and after not in TRANSITIONS[before]:
            raise ConflictError(
                f"An incident that is {before} cannot be changed to {after}. "
                f"Allowed: {', '.join(TRANSITIONS[before])}.",
                "illegal_transition",
                old,
            )
        if before == "CLOSED" and after == "CLOSED" and any(old[k] != v for k, v in clean.items()):
            raise ConflictError("This incident is closed. Reopen it to make changes.", "closed", old)
        if after == "NEW":
            if clean.get("assigned_to"):
                raise IncidentError("An incident with an assigned operator cannot be NEW.")
            clean["assigned_to"] = ""
        elif after in ("ASSIGNED", "DISPATCHED", "ON_SCENE") and not assignee:
            if "assigned_to" in clean and old["assigned_to"]:
                raise IncidentError("An active incident needs an operator. Assign it to someone else instead.")
            # Whoever acts on an unowned incident becomes its owner.
            clean["assigned_to"] = who

    def add_note(self, incident_id: Any, text: Any, user: Any = "") -> dict[str, Any]:
        """Append to the timeline. Allowed on closed incidents. Does not change ``version``,
        so a note never makes another operator's edit fail."""
        incident_id = _record_id(incident_id, "Incident")
        note = _text(text, "Note", 4000, multiline=True, required=True)
        with self._tx() as conn:
            now = self._now()
            cur = conn.execute("UPDATE incidents SET updated_at = ? WHERE id = ?", (now, incident_id))
            if cur.rowcount != 1:
                raise NotFoundError("Incident not found.")
            self._event(conn, incident_id, now, _who(user), "NOTE", note)
            return self._load(conn, incident_id)

    def list(self, status: Any = None, q: Any = "", limit: Any = 50, before_id: Any = None) -> list[dict[str, Any]]:
        """Newest first, without timelines. status: one, comma-separated, OPEN or ALL.
        For the next page pass the last id as before_id."""
        where: list[str] = []
        args: list[Any] = []
        states = _statuses(status, STATUSES, STATUSES[:-1])
        if states:
            where.append(f"status IN ({', '.join('?' * len(states))})")
            args.extend(states)
        before = _before(before_id)
        if before is not None:
            where.append("id < ?")
            args.append(before)
        text = _text(q, "Search", 200)
        if text:
            columns = ("ref", "caller", "location", "summary", "category", "assigned_to", "unit", "call_id")
            parts = [f"{c} LIKE ? ESCAPE '\\'" for c in columns]
            args.extend([_like(text)] * len(columns))
            key = number_key(text)
            if key.isdigit() and len(key) >= 4:
                parts.append("caller_key LIKE ?")
                args.append(f"%{key}%")
            where.append(f"({' OR '.join(parts)})")
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        args.append(_limit(limit))
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM incidents {clause} ORDER BY id DESC LIMIT ?", args
            ).fetchall()
        return [self._incident(r) for r in rows]

    def incident_totals(self) -> dict[str, int]:
        """Totals over all incidents, independent of any list limit: open (every status except
        CLOSED) and critical (open with CRITICAL priority)."""
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(priority = 'CRITICAL'), 0) FROM incidents WHERE status <> 'CLOSED'"
            ).fetchone()
        return {"open": int(row[0]), "critical": int(row[1])}

    def count_open(self) -> int:
        return self.incident_totals()["open"]

    # ── Caller history ──────────────────────────────────────────────────

    def caller_history(self, number: Any, limit: Any = 50) -> dict[str, Any]:
        """Everything known about a number, however it was formatted. Hidden numbers have no
        history: unrelated anonymous callers must never be shown as one person."""
        key = number_key(number)
        size = _limit(limit)
        out: dict[str, Any] = {"number": key, "calls": [], "incidents": [], "recordings": []}
        if not key:
            return out
        with self.db._lock:
            conn = self.db._conn
            incidents = conn.execute(
                "SELECT * FROM incidents WHERE caller_key = ? ORDER BY id DESC LIMIT ?", (key, size)
            ).fetchall()
            calls = self._rows_for(conn, "call_logs", key, size)
            notes = self._rows_for(conn, "triage_notes", key, size)
        out["incidents"] = [self._incident(r) for r in incidents]
        for call in calls:
            try:
                call["hops"] = json.loads(call.pop("hops_json", "[]") or "[]")
            except ValueError:
                call["hops"] = []
            if "simulated" in call:
                call["simulated"] = bool(call["simulated"])
            recording = self._recording(call.pop("recording_path", ""), call, call["started_at"], "call")
            call["recording_url"] = recording["url"] if recording else ""
            out["calls"].append(call)
            if recording:
                out["recordings"].append(recording)
        for note in notes:
            recording = self._recording(note.get("audio_path"), note, note["created_at"], "triage")
            if recording:
                out["recordings"].append(recording)
        out["recordings"].sort(key=lambda r: r["at"], reverse=True)
        del out["recordings"][size:]
        return out

    @staticmethod
    def _rows_for(conn: sqlite3.Connection, table: str, key: str, limit: int) -> list[dict[str, Any]]:
        # SQL narrows to the same ending or to unusual formatting; number_key decides.
        found = []
        cursor = conn.execute(
            f"SELECT * FROM {table} WHERE caller LIKE ? ESCAPE '\\' OR caller GLOB '*[^0-9+]*' ORDER BY id DESC",
            (_like(key[-4:])[:-1],),
        )
        for row in cursor:
            if number_key(row["caller"]) == key:
                found.append(dict(row))
                if len(found) >= limit:
                    break
        cursor.close()
        return found

    @staticmethod
    def _recording(path: Any, source: dict[str, Any], at: int, kind: str) -> dict[str, Any] | None:
        """Describe a recording by its path inside the recordings folder, never the server path."""
        text = str(path or "").strip()
        if not text:
            return None
        root = os.path.abspath(os.environ.get("VANI_RECORDINGS_DIR", "/data/recordings"))
        full = os.path.abspath(os.path.join(root, text))
        inside = full.startswith(root.rstrip(os.sep) + os.sep)
        rel = os.path.relpath(full, root).replace(os.sep, "/") if inside else ""
        return {
            "name": os.path.basename(full),
            "path": rel,
            "url": f"/api/recordings/file?path={quote(rel)}" if rel else "",
            "call_id": source.get("call_id", ""),
            "dialed_number": source.get("dialed_number", ""),
            "at": at,
            "kind": kind,
        }

    # ── Callback queue ──────────────────────────────────────────────────

    def _callback(self, row: sqlite3.Row) -> dict[str, Any]:
        out = dict(row)
        key = out.pop("caller_key")
        out.pop("last_claimed_by")
        out["callable"] = key.isdigit()  # False: number hidden, nobody can ring back
        out["claim_expires_at"] = (
            out["claimed_at"] + self.claim_ttl_sec if out["status"] == "IN_PROGRESS" else None
        )
        return out

    def _load_callback(self, conn: sqlite3.Connection, callback_id: int) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM callbacks WHERE id = ?", (callback_id,)).fetchone()
        if row is None:
            raise NotFoundError("Callback not found.")
        out = self._callback(row)
        out["history"] = [
            {k: e[k] for k in ("id", "at", "user", "kind", "text", "call_id", "dialed_number")}
            for e in conn.execute("SELECT * FROM callback_events WHERE callback_id = ? ORDER BY id", (callback_id,))
        ]
        return out

    @staticmethod
    def _callback_event(
        conn: sqlite3.Connection,
        callback_id: int,
        at: int,
        user: str,
        kind: str,
        text: str = "",
        call_id: str = "",
        dialed_number: str = "",
    ) -> None:
        conn.execute(
            "INSERT INTO callback_events (callback_id, at, user, kind, text, call_id, dialed_number) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (callback_id, at, user, kind, text, call_id, dialed_number),
        )

    def expire_claims(self) -> int:
        """Return abandoned claims to the queue. Runs by itself before every queue read and
        change; returns how many were released."""
        cutoff = self._now() - self.claim_ttl_sec
        query = "SELECT id, claimed_by FROM callbacks WHERE status = 'IN_PROGRESS' AND claimed_at <= ?"
        with self.db._lock:
            if self.db._conn.execute(query, (cutoff,)).fetchone() is None:
                return 0
            with self._tx() as conn:
                now = self._now()
                rows = conn.execute(query, (cutoff,)).fetchall()
                for row in rows:
                    self._to_pending(conn, row["id"], now)
                    self._callback_event(
                        conn, row["id"], now, "system", "EXPIRED", f"No activity from {row['claimed_by']}"
                    )
                return len(rows)

    @staticmethod
    def _to_pending(conn: sqlite3.Connection, callback_id: int, now: int, released: bool = False) -> None:
        conn.execute(
            "UPDATE callbacks SET status = 'PENDING', claimed_by = '', claimed_at = NULL, updated_at = ? WHERE id = ?",
            (now, callback_id),
        )
        if released:
            conn.execute("UPDATE callbacks SET last_claimed_by = '' WHERE id = ?", (callback_id,))

    def add_missed_call(
        self, call_id: Any, caller: Any, dialed_number: Any = "", reason: Any = "MISSED"
    ) -> dict[str, Any]:
        """Queue a callback. Repeated misses from one number join its open callback, keeping
        its place in the queue; reporting the same call_id twice counts once. Hidden numbers
        are stored separately. Never rejects input: a missed emergency call must not be lost.

        The result has ``merged`` (joined an open callback) and ``duplicate`` (already counted).
        """
        call = _lenient(call_id, 200)
        number = _lenient(caller, 80) or "Unknown"
        dialed = _lenient(dialed_number, 40)
        why = _lenient(reason, 200) or "MISSED"
        key = number_key(number)
        with self._tx() as conn:
            now = self._now()
            if call:
                seen = conn.execute(
                    "SELECT e.callback_id FROM callback_events e JOIN callbacks c ON c.id = e.callback_id "
                    "WHERE e.call_id = ? AND e.kind = 'MISSED' AND c.caller_key = ? LIMIT 1",
                    (call, key),
                ).fetchone()
                if seen:
                    return {**self._load_callback(conn, seen[0]), "merged": False, "duplicate": True}
            existing = None
            if key:
                existing = conn.execute(
                    "SELECT id FROM callbacks WHERE caller_key = ? AND status <> 'DONE'", (key,)
                ).fetchone()
            if existing:
                callback_id = int(existing["id"])
                conn.execute(
                    "UPDATE callbacks SET missed_count = missed_count + 1, last_missed_at = ?, updated_at = ?, "
                    "call_id = ?, dialed_number = ?, reason = ? WHERE id = ?",
                    (now, now, call, dialed, why, callback_id),
                )
            else:
                cur = conn.execute(
                    "INSERT INTO callbacks (call_id, caller, caller_key, dialed_number, reason, "
                    "created_at, last_missed_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (call, number, key, dialed, why, now, now, now),
                )
                callback_id = int(cur.lastrowid)
            self._callback_event(conn, callback_id, now, "system", "MISSED", why, call, dialed)
            return {**self._load_callback(conn, callback_id), "merged": bool(existing), "duplicate": False}

    def get_callback(self, callback_id: Any) -> dict[str, Any]:
        callback_id = _record_id(callback_id, "Callback")
        self.expire_claims()
        with self.db._lock:
            return self._load_callback(self.db._conn, callback_id)

    def list_callbacks(self, status: Any = None, limit: Any = 100) -> list[dict[str, Any]]:
        """Open callbacks first, longest waiting at the top; then finished, newest first.
        status: one, comma-separated, OPEN or ALL. Without history."""
        states = _statuses(status, CALLBACK_STATUSES, CALLBACK_STATUSES[:-1]) or CALLBACK_STATUSES
        size = _limit(limit)
        self.expire_claims()
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM callbacks WHERE status IN ({', '.join('?' * len(states))}) "
                "ORDER BY status = 'DONE', CASE WHEN status = 'DONE' THEN -done_at ELSE id END, id DESC LIMIT ?",
                (*states, size),
            ).fetchall()
        return [self._callback(r) for r in rows]

    def callback_totals(self) -> dict[str, int]:
        """Totals over all callbacks, independent of any list limit: pending (nobody is handling
        it), in_progress, and open (both)."""
        self.expire_claims()
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT COALESCE(SUM(status = 'PENDING'), 0), COUNT(*) FROM callbacks WHERE status <> 'DONE'"
            ).fetchone()
        return {"pending": int(row[0]), "in_progress": int(row[1] - row[0]), "open": int(row[1])}

    def count_pending(self) -> int:
        return self.callback_totals()["pending"]

    def claim(self, callback_id: Any, user: Any, *, force: bool = False) -> dict[str, Any]:
        """Take a callback. Exactly one of several simultaneous claimants succeeds; the rest get
        ConflictError. Claiming your own again renews it. force: supervisor takeover."""
        callback_id = _record_id(callback_id, "Callback")
        who = _who(user)
        self.expire_claims()
        with self._tx() as conn:
            current = self._load_callback(conn, callback_id)
            now = self._now()
            cur = conn.execute(
                "UPDATE callbacks SET status = 'IN_PROGRESS', claimed_by = ?, last_claimed_by = ?, claimed_at = ?, "
                "updated_at = ? WHERE id = ? AND (status = 'PENDING' OR (status = 'IN_PROGRESS' AND (claimed_by = ? OR ?)))",
                (who, who, now, now, callback_id, who, bool(force)),
            )
            if cur.rowcount != 1:
                if current["status"] == "DONE":
                    raise ConflictError(
                        f"{current['done_by']} already finished this callback.", "already_done", current
                    )
                raise ConflictError(
                    f"{current['claimed_by']} is already handling this callback.", "already_claimed", current
                )
            if current["claimed_by"] != who:
                taken = f"Taken over from {current['claimed_by']}" if current["claimed_by"] else ""
                self._callback_event(conn, callback_id, now, who, "CLAIMED", taken)
            return self._load_callback(conn, callback_id)

    def _require_holder(
        self, conn: sqlite3.Connection, callback_id: int, who: str, force: bool = False
    ) -> dict[str, Any]:
        current = self._load_callback(conn, callback_id)
        if current["status"] == "DONE":
            raise ConflictError(f"{current['done_by']} already finished this callback.", "already_done", current)
        if force or current["claimed_by"] == who:
            return current
        if current["status"] == "IN_PROGRESS":
            raise ConflictError(
                f"{current['claimed_by']} is already handling this callback.", "already_claimed", current
            )
        # The claim ran out during a long call, but nobody else took it: still theirs to finish.
        # (A deliberate release clears last_claimed_by.)
        expired = conn.execute(
            "SELECT last_claimed_by FROM callbacks WHERE id = ?", (callback_id,)
        ).fetchone()["last_claimed_by"]
        if expired != who:
            raise ConflictError("Claim this callback first.", "not_claimed", current)
        return current

    def record_attempt(
        self, callback_id: Any, user: Any, note: Any = "", *, release: bool = False
    ) -> dict[str, Any]:
        """Count one unanswered call to the caller. The operator keeps the claim, renewed,
        unless release=True puts the callback back in the queue for anyone."""
        callback_id = _record_id(callback_id, "Callback")
        text = _text(note, "Note", 500, multiline=True)
        who = _who(user)
        self.expire_claims()
        with self._tx() as conn:
            self._require_holder(conn, callback_id, who)
            now = self._now()
            conn.execute(
                "UPDATE callbacks SET attempts = attempts + 1, last_attempt_at = ?, status = 'IN_PROGRESS', "
                "claimed_by = ?, claimed_at = ?, updated_at = ? WHERE id = ?",
                (now, who, now, now, callback_id),
            )
            self._callback_event(conn, callback_id, now, who, "ATTEMPT", text)
            if release:
                self._to_pending(conn, callback_id, now, released=True)
                self._callback_event(conn, callback_id, now, who, "RELEASED")
            return self._load_callback(conn, callback_id)

    def release(self, callback_id: Any, user: Any, *, force: bool = False) -> dict[str, Any]:
        """Give a claimed callback back to the queue. force: supervisor releases another's claim."""
        callback_id = _record_id(callback_id, "Callback")
        who = _who(user)
        self.expire_claims()
        with self._tx() as conn:
            current = self._require_holder(conn, callback_id, who, force)
            if current["status"] == "PENDING":
                return current
            now = self._now()
            self._to_pending(conn, callback_id, now, released=True)
            self._callback_event(conn, callback_id, now, who, "RELEASED")
            return self._load_callback(conn, callback_id)

    def done(
        self, callback_id: Any, user: Any, outcome: Any, *, missed_count: Any = None, force: bool = False
    ) -> dict[str, Any]:
        """Finish a callback with a written outcome.

        Pass the ``missed_count`` the operator was looking at to refuse closing when the caller
        has rung and been missed again since. Later misses open a new callback.
        """
        callback_id = _record_id(callback_id, "Callback")
        text = _text(outcome, "Outcome", 1000, multiline=True, required=True)
        if missed_count is not None:
            try:
                missed_count = int(missed_count)
            except (TypeError, ValueError):
                raise IncidentError("missed_count must be a number.") from None
        who = _who(user)
        self.expire_claims()
        with self._tx() as conn:
            current = self._require_holder(conn, callback_id, who, force)
            if missed_count is not None and missed_count < current["missed_count"]:
                raise ConflictError(
                    "This caller rang again and was missed. Check before finishing.", "missed_again", current
                )
            now = self._now()
            conn.execute(
                "UPDATE callbacks SET status = 'DONE', outcome = ?, done_by = ?, done_at = ?, claimed_by = ?, "
                "updated_at = ? WHERE id = ?",
                (text, who, now, current["claimed_by"] or who, now, callback_id),
            )
            self._callback_event(conn, callback_id, now, who, "DONE", text)
            return self._load_callback(conn, callback_id)

    # ── Dispatch SLA analytics & shift handover notes ─────────────────────

    def sla_summary(self, from_: Any = None, to: Any = None) -> dict[str, Any]:
        """Compute average dispatch, on-scene, and resolution times (in seconds)."""
        where: list[str] = []
        args: list[Any] = []
        if from_ is not None:
            where.append("i.created_at >= ?")
            args.append(int(from_))
        if to is not None:
            where.append("i.created_at <= ?")
            args.append(int(to_))
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        with self._tx() as conn:
            rows = conn.execute(
                f"""SELECT i.id, i.service, i.status, i.created_at, i.closed_at,
                           MIN(CASE WHEN e.changes_json LIKE '%"DISPATCHED"%' THEN e.at END) AS dispatched_at,
                           MIN(CASE WHEN e.changes_json LIKE '%"ON_SCENE"%' THEN e.at END) AS on_scene_at
                    FROM incidents i
                    LEFT JOIN incident_events e ON e.incident_id = i.id
                    {clause}
                    GROUP BY i.id""",
                args,
            ).fetchall()

        disp_times: list[int] = []
        scene_times: list[int] = []
        close_times: list[int] = []
        by_svc: dict[str, dict[str, Any]] = {}
        open_count = 0
        closed_count = 0

        for r in rows:
            svc = r["service"] or "100"
            bucket = by_svc.setdefault(svc, {"service": svc, "total": 0, "open": 0, "_disp": []})
            bucket["total"] += 1
            if r["status"] == "CLOSED":
                closed_count += 1
            else:
                open_count += 1
                bucket["open"] += 1
            c_at = int(r["created_at"])
            if r["dispatched_at"]:
                d_sec = max(0, int(r["dispatched_at"]) - c_at)
                disp_times.append(d_sec)
                bucket["_disp"].append(d_sec)
            if r["on_scene_at"]:
                scene_times.append(max(0, int(r["on_scene_at"]) - c_at))
            if r["closed_at"]:
                close_times.append(max(0, int(r["closed_at"]) - c_at))

        def _avg(vals: list[int]) -> int | None:
            return round(sum(vals) / len(vals)) if vals else None

        svc_out = []
        for s in sorted(by_svc.values(), key=lambda x: x["service"]):
            svc_out.append({
                "service": s["service"],
                "total": s["total"],
                "open": s["open"],
                "avg_dispatch_sec": _avg(s["_disp"]),
            })

        return {
            "total_incidents": len(rows),
            "open_incidents": open_count,
            "closed_incidents": closed_count,
            "avg_dispatch_sec": _avg(disp_times),
            "avg_on_scene_sec": _avg(scene_times),
            "avg_resolve_sec": _avg(close_times),
            "by_service": svc_out,
        }

    def list_shift_notes(self, *, active_only: bool = True, limit: int = 20) -> list[dict[str, Any]]:
        """List pinned shift handover notes, newest first."""
        where = "WHERE cleared_at IS NULL" if active_only else ""
        with self._tx() as conn:
            rows = conn.execute(
                f"SELECT id, author, level, message, created_at, cleared_at, cleared_by "
                f"FROM shift_notes {where} ORDER BY id DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_shift_note(self, message: Any, user: Any, level: Any = "INFO") -> dict[str, Any]:
        """Add a pinned shift handover note."""
        text = _text(message, "Note", 500, multiline=False, required=True)
        lvl = str(level or "INFO").strip().upper()
        if lvl not in ("INFO", "WARN", "URGENT"):
            lvl = "INFO"
        who = _who(user)
        now = self._now()
        with self._tx() as conn:
            cur = conn.execute(
                "INSERT INTO shift_notes (author, level, message, created_at) VALUES (?, ?, ?, ?)",
                (who, lvl, text, now),
            )
            row = conn.execute("SELECT * FROM shift_notes WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def clear_shift_note(self, note_id: Any, user: Any) -> dict[str, Any]:
        """Archive/clear a shift handover note."""
        nid = _record_id(note_id, "Shift note")
        who = _who(user)
        now = self._now()
        with self._tx() as conn:
            cur = conn.execute(
                "UPDATE shift_notes SET cleared_at = ?, cleared_by = ? WHERE id = ? AND cleared_at IS NULL",
                (now, who, nid),
            )
            if cur.rowcount == 0:
                raise NotFoundError("Shift note not found.")
            row = conn.execute("SELECT * FROM shift_notes WHERE id = ?", (nid,)).fetchone()
        return dict(row)
