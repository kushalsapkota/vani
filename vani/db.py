"""SQLite persistence layer for Vani SIP PBX."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any

DEFAULT_DB_PATH = os.environ.get("VANI_DB_PATH", "/tmp/vani_data/vani.db")


class Database:
    """Thread-safe SQLite database wrapper for Vani configuration and call logs."""

    def __init__(self, db_path: str = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()
        self._seed_defaults()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS extensions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ext TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    password TEXT NOT NULL,
                    device_type TEXT NOT NULL DEFAULT 'IP Phone (SIP)',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'IDLE',
                    ip_addr TEXT DEFAULT '',
                    last_seen INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS hunt_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    number TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    ring_timeout INTEGER NOT NULL DEFAULT 15,
                    fallback_action TEXT NOT NULL DEFAULT 'busy_tone',
                    enabled INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS hunt_group_members (
                    hunt_group_id INTEGER NOT NULL,
                    extension_id INTEGER NOT NULL,
                    priority INTEGER NOT NULL,
                    PRIMARY KEY (hunt_group_id, extension_id),
                    FOREIGN KEY (hunt_group_id) REFERENCES hunt_groups(id) ON DELETE CASCADE,
                    FOREIGN KEY (extension_id) REFERENCES extensions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS sip_trunks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL DEFAULT 5060,
                    username TEXT NOT NULL DEFAULT '',
                    password TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1
                );

                CREATE TABLE IF NOT EXISTS call_logs (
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
                );

                CREATE TABLE IF NOT EXISTS triage_notes (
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
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS forward_presets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    label TEXT NOT NULL,
                    target_number TEXT NOT NULL UNIQUE
                );
                """
            )
            self._conn.commit()

    def _seed_defaults(self) -> None:
        """Seed default Nepal Police & Emergency Services extensions and hunt groups if empty."""
        with self._lock:
            count = self._conn.execute("SELECT COUNT(*) FROM extensions").fetchone()[0]
            if count > 0:
                return

            default_exts = [
                ("1001", "Phone 1 - Dispatch Desk 1", "vani1001", "IP Phone (SIP)", "IDLE"),
                ("1002", "Phone 2 - Dispatch Desk 2", "vani1002", "IP Phone (SIP)", "IDLE"),
                ("1003", "Phone 3 - Dispatch Desk 3", "vani1003", "IP Phone (SIP)", "IDLE"),
                ("1004", "Phone 4 - Supervisor Desk", "vani1004", "IP Phone (SIP)", "IDLE"),
            ]
            self._conn.executemany(
                "INSERT INTO extensions (ext, name, password, device_type, status) VALUES (?, ?, ?, ?, ?)",
                default_exts,
            )

            default_groups = [
                ("100", "Nepal Police Control", 12, "busy_tone"),
                ("101", "Fire Brigade", 12, "busy_tone"),
                ("102", "Ambulance Service", 12, "busy_tone"),
                ("103", "Traffic Police", 12, "busy_tone"),
            ]
            self._conn.executemany(
                "INSERT INTO hunt_groups (number, name, ring_timeout, fallback_action) VALUES (?, ?, ?, ?)",
                default_groups,
            )

            exts = self._conn.execute("SELECT id, ext FROM extensions ORDER BY ext").fetchall()
            groups = self._conn.execute("SELECT id, number FROM hunt_groups").fetchall()
            for grp in groups:
                for idx, ext_row in enumerate(exts, start=1):
                    self._conn.execute(
                        "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
                        (grp["id"], ext_row["id"], idx),
                    )

            preset_count = self._conn.execute("SELECT COUNT(*) FROM forward_presets").fetchone()[0]
            if preset_count == 0:
                self._conn.executemany(
                    "INSERT INTO forward_presets (label, target_number) VALUES (?, ?)",
                    [
                        ("Fire Brigade", "101"),
                        ("Ambulance Service", "102"),
                        ("Traffic Police", "103"),
                        ("Supervisor Desk", "1004"),
                        ("Dispatch Desk 2", "1002"),
                        ("Dispatch Desk 3", "1003"),
                    ],
                )
            self._conn.commit()

    # ── Extensions ──────────────────────────────────────────────────────────

    def list_extensions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ext, name, password, device_type, enabled, status, ip_addr, last_seen "
                "FROM extensions ORDER BY ext ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_extension(self, ext: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, ext, name, password, device_type, enabled, status, ip_addr, last_seen "
                "FROM extensions WHERE ext = ?",
                (ext,),
            ).fetchone()
            return dict(row) if row else None

    def add_extension(
        self, ext: str, name: str, password: str, device_type: str = "IP Phone (SIP)"
    ) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO extensions (ext, name, password, device_type, status) VALUES (?, ?, ?, ?, 'IDLE')",
                (ext.strip(), name.strip(), password, device_type),
            )
            ext_id = cur.lastrowid
            # Automatically append new extension to all hunt groups at the end
            groups = self._conn.execute("SELECT id FROM hunt_groups").fetchall()
            for grp in groups:
                max_p = self._conn.execute(
                    "SELECT COALESCE(MAX(priority), 0) FROM hunt_group_members WHERE hunt_group_id = ?",
                    (grp["id"],),
                ).fetchone()[0]
                self._conn.execute(
                    "INSERT OR IGNORE INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
                    (grp["id"], ext_id, max_p + 1),
                )
            self._conn.commit()
            return self.get_extension(ext.strip())  # type: ignore[return-value]

    def delete_extension(self, ext: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM extensions WHERE ext = ?", (ext,))
            self._conn.commit()
            return cur.rowcount > 0

    def set_extension_status(self, ext: str, status: str, ip_addr: str | None = None) -> bool:
        valid = {"IDLE", "RINGING", "BUSY", "OFFLINE"}
        if status not in valid:
            raise ValueError(f"Invalid status {status!r}; expected one of {valid}")
        with self._lock:
            now = int(time.time())
            if ip_addr is not None:
                cur = self._conn.execute(
                    "UPDATE extensions SET status = ?, ip_addr = ?, last_seen = ? WHERE ext = ?",
                    (status, ip_addr, now, ext),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE extensions SET status = ?, last_seen = ? WHERE ext = ?",
                    (status, now, ext),
                )
            self._conn.commit()
            return cur.rowcount > 0

    def set_extension_enabled(self, ext: str, enabled: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE extensions SET enabled = ? WHERE ext = ?",
                (1 if enabled else 0, ext),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ── Hunt Groups ─────────────────────────────────────────────────────────

    def list_hunt_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            groups = self._conn.execute(
                "SELECT id, number, name, ring_timeout, fallback_action, enabled "
                "FROM hunt_groups ORDER BY number ASC"
            ).fetchall()
            result = []
            for grp in groups:
                g = dict(grp)
                members = self._conn.execute(
                    """
                    SELECT e.id, e.ext, e.name, e.status, e.enabled, m.priority
                    FROM hunt_group_members m
                    JOIN extensions e ON e.id = m.extension_id
                    WHERE m.hunt_group_id = ?
                    ORDER BY m.priority ASC
                    """,
                    (g["id"],),
                ).fetchall()
                g["members"] = [dict(m) for m in members]
                result.append(g)
            return result

    def get_hunt_group_by_number(self, number: str) -> dict[str, Any] | None:
        for grp in self.list_hunt_groups():
            if grp["number"] == number:
                return grp
        return None

    def update_hunt_group(
        self,
        number: str,
        *,
        name: str | None = None,
        ring_timeout: int | None = None,
        member_exts: list[str] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            grp = self._conn.execute(
                "SELECT id FROM hunt_groups WHERE number = ?", (number,)
            ).fetchone()
            if not grp:
                return None
            gid = grp["id"]
            if name is not None:
                self._conn.execute("UPDATE hunt_groups SET name = ? WHERE id = ?", (name, gid))
            if ring_timeout is not None:
                self._conn.execute(
                    "UPDATE hunt_groups SET ring_timeout = ? WHERE id = ?",
                    (max(3, min(60, int(ring_timeout))), gid),
                )
            if member_exts is not None:
                self._conn.execute("DELETE FROM hunt_group_members WHERE hunt_group_id = ?", (gid,))
                for idx, ext in enumerate(member_exts, start=1):
                    ext_row = self._conn.execute(
                        "SELECT id FROM extensions WHERE ext = ?", (ext,)
                    ).fetchone()
                    if ext_row:
                        self._conn.execute(
                            "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
                            (gid, ext_row["id"], idx),
                        )
            self._conn.commit()
            return self.get_hunt_group_by_number(number)

    def create_hunt_group(
        self, number: str, name: str, ring_timeout: int = 12, member_exts: list[str] | None = None
    ) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO hunt_groups (number, name, ring_timeout) VALUES (?, ?, ?)",
                (number.strip(), name.strip(), max(3, min(60, int(ring_timeout)))),
            )
            gid = cur.lastrowid
            if member_exts is None:
                exts = self._conn.execute("SELECT id FROM extensions ORDER BY ext ASC").fetchall()
                for idx, r in enumerate(exts, start=1):
                    self._conn.execute(
                        "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
                        (gid, r["id"], idx),
                    )
            else:
                for idx, ext in enumerate(member_exts, start=1):
                    r = self._conn.execute("SELECT id FROM extensions WHERE ext = ?", (ext,)).fetchone()
                    if r:
                        self._conn.execute(
                            "INSERT INTO hunt_group_members (hunt_group_id, extension_id, priority) VALUES (?, ?, ?)",
                            (gid, r["id"], idx),
                        )
            self._conn.commit()
            return self.get_hunt_group_by_number(number.strip())  # type: ignore[return-value]

    # ── SIP Trunks ──────────────────────────────────────────────────────────

    def list_trunks(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name, host, port, username, password, enabled FROM sip_trunks ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_trunk(
        self, name: str, host: str, port: int = 5060, username: str = "", password: str = ""
    ) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sip_trunks (name, host, port, username, password) VALUES (?, ?, ?, ?, ?)",
                (name.strip(), host.strip(), int(port), username.strip(), password),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id, name, host, port, username, password, enabled FROM sip_trunks WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def delete_trunk(self, trunk_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM sip_trunks WHERE id = ?", (trunk_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ── Call Logs ───────────────────────────────────────────────────────────

    def log_call_start(self, call_id: str, caller: str, dialed_number: str) -> int:
        with self._lock:
            now = int(time.time())
            cur = self._conn.execute(
                "INSERT INTO call_logs (call_id, caller, dialed_number, status, started_at) VALUES (?, ?, ?, 'RINGING', ?)",
                (call_id, caller, dialed_number, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def update_call_log(
        self,
        call_id: str,
        *,
        status: str,
        answered_by: str = "",
        hops: list[dict[str, Any]] | None = None,
        ended: bool = False,
    ) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT started_at, hops_json FROM call_logs WHERE call_id = ? ORDER BY id DESC LIMIT 1",
                (call_id,),
            ).fetchone()
            if not row:
                return
            now = int(time.time())
            ended_at = now if ended else 0
            duration = max(0, now - row["started_at"]) if ended else 0
            hops_str = json.dumps(hops) if hops is not None else row["hops_json"]
            self._conn.execute(
                """
                UPDATE call_logs
                SET status = ?, answered_by = ?, hops_json = ?, ended_at = ?, duration_sec = ?
                WHERE call_id = ?
                """,
                (status, answered_by, hops_str, ended_at, duration, call_id),
            )
            self._conn.commit()

    def list_call_logs(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, call_id, caller, dialed_number, answered_by, hops_json, status, started_at, ended_at, duration_sec "
                "FROM call_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                try:
                    d["hops"] = json.loads(d.pop("hops_json"))
                except json.JSONDecodeError:
                    d["hops"] = []
                out.append(d)
            return out

    # ── AI Triage Notes (Priority Queue for Operators & Clean Phone) ────────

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
    ) -> dict[str, Any]:
        with self._lock:
            now = int(time.time())
            cur = self._conn.execute(
                """
                INSERT INTO triage_notes (
                    call_id, caller, dialed_number, transcript_ne, transcript_en,
                    summary, category, urgency_score, urgency_level,
                    audio_path, stt_backend, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'WAITING', ?)
                """,
                (
                    call_id,
                    caller,
                    dialed_number,
                    transcript_ne,
                    transcript_en,
                    summary,
                    category,
                    int(urgency_score),
                    urgency_level,
                    audio_path,
                    stt_backend,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM triage_notes WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def list_triage_notes(
        self, *, include_resolved: bool = False, limit: int = 100
    ) -> list[dict[str, Any]]:
        """List triage notes sorted by status (WAITING first), then urgency_score DESC."""
        with self._lock:
            where = "" if include_resolved else "WHERE status != 'RESOLVED'"
            rows = self._conn.execute(
                f"""
                SELECT * FROM triage_notes
                {where}
                ORDER BY
                    CASE status
                        WHEN 'WAITING' THEN 0
                        WHEN 'ASSIGNED' THEN 1
                        ELSE 2
                    END ASC,
                    urgency_score DESC,
                    created_at ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_triage_status(
        self, note_id: int, status: str, assigned_ext: str = ""
    ) -> dict[str, Any] | None:
        valid = {"WAITING", "ASSIGNED", "RESOLVED"}
        if status not in valid:
            raise ValueError(f"Invalid triage status {status!r}")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE triage_notes SET status = ?, assigned_ext = ? WHERE id = ?",
                (status, assigned_ext, int(note_id)),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM triage_notes WHERE id = ?", (int(note_id),)
            ).fetchone()
            return dict(row) if row else None

    # ── Settings & Call Statistics ──────────────────────────────────────────

    def get_setting(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )
            self._conn.commit()

    def is_ai_triage_enabled(self) -> bool:
        default = "1" if os.environ.get("VANI_AI_TRIAGE", "0") == "1" else "0"
        return self.get_setting("ai_triage_enabled", default) == "1"

    def set_ai_triage_enabled(self, enabled: bool) -> bool:
        self.set_setting("ai_triage_enabled", "1" if enabled else "0")
        return enabled

    def record_completed_call(
        self,
        *,
        call_id: str,
        caller: str,
        dialed_number: str,
        answered_by: str = "",
        status: str = "ANSWERED",
        duration_sec: int = 0,
    ) -> None:
        with self._lock:
            now = int(time.time())
            self._conn.execute(
                """
                INSERT INTO call_logs (call_id, caller, dialed_number, answered_by, hops_json, status, started_at, ended_at, duration_sec)
                VALUES (?, ?, ?, ?, '[]', ?, ?, ?, ?)
                """,
                (call_id, caller, dialed_number, answered_by, status, now, now, int(duration_sec)),
            )
            self._conn.commit()

    def get_call_stats(self) -> dict[str, int]:
        with self._lock:
            total_calls = self._conn.execute("SELECT COUNT(*) FROM call_logs").fetchone()[0]
            answered_calls = self._conn.execute(
                "SELECT COUNT(*) FROM call_logs WHERE status IN ('ANSWERED', 'COMPLETED')"
            ).fetchone()[0]
            missed_calls = self._conn.execute(
                "SELECT COUNT(*) FROM call_logs WHERE status IN ('BUSY_ALL', 'MISSED', 'NOANSWER', 'BUSY', 'CANCEL')"
            ).fetchone()[0]
            triage_total = self._conn.execute("SELECT COUNT(*) FROM triage_notes").fetchone()[0]
            triage_waiting = self._conn.execute(
                "SELECT COUNT(*) FROM triage_notes WHERE status = 'WAITING'"
            ).fetchone()[0]
            triage_resolved = self._conn.execute(
                "SELECT COUNT(*) FROM triage_notes WHERE status = 'RESOLVED'"
            ).fetchone()[0]
            return {
                "total_calls": int(total_calls),
                "answered_calls": int(answered_calls),
                "missed_calls": int(missed_calls),
                "triage_total": int(triage_total),
                "triage_waiting": int(triage_waiting),
                "triage_resolved": int(triage_resolved),
            }

    def get_reports(self) -> dict[str, Any]:
        """Generate call volume, repeated-caller, service, and category reports."""
        with self._lock:
            # Combine call_logs and triage_notes callers for accurate repeat-caller detection
            repeat_rows = self._conn.execute(
                """
                SELECT caller,
                       COUNT(*) AS total_calls,
                       MAX(dialed_number) AS last_dialed,
                       MAX(ts) AS last_call_at
                FROM (
                    SELECT caller, dialed_number, started_at AS ts FROM call_logs
                    UNION ALL
                    SELECT caller, dialed_number, created_at AS ts FROM triage_notes
                )
                GROUP BY caller
                ORDER BY total_calls DESC, last_call_at DESC
                LIMIT 50
                """
            ).fetchall()
            callers = [dict(r) for r in repeat_rows]
            repeated_only = [c for c in callers if c["total_calls"] > 1]

            by_service = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT dialed_number, COUNT(*) AS count
                    FROM call_logs
                    GROUP BY dialed_number
                    ORDER BY count DESC
                    """
                ).fetchall()
            ]
            by_category = [
                dict(r)
                for r in self._conn.execute(
                    """
                    SELECT category, COUNT(*) AS count, MAX(urgency_score) AS max_urgency
                    FROM triage_notes
                    GROUP BY category
                    ORDER BY count DESC
                    """
                ).fetchall()
            ]
            return {
                "stats": self.get_call_stats(),
                "unique_callers": len(callers),
                "repeat_caller_count": len(repeated_only),
                "top_callers": callers,
                "repeated_callers": repeated_only,
                "by_service": by_service,
                "by_category": by_category,
            }

    # ── Call Forward Presets ────────────────────────────────────────────────

    def list_forward_presets(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, label, target_number FROM forward_presets ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def add_forward_preset(self, label: str, target_number: str) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO forward_presets (label, target_number) VALUES (?, ?)",
                (label.strip(), target_number.strip()),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id, label, target_number FROM forward_presets WHERE id = ?",
                (cur.lastrowid,),
            ).fetchone()
            return dict(row)

    def delete_forward_preset(self, preset_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM forward_presets WHERE id = ?", (int(preset_id),))
            self._conn.commit()
            return cur.rowcount > 0
