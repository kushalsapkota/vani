"""Tests for vani/db.py: durability, migration, hunt group safety, calls, triage."""

from __future__ import annotations

import datetime as dt
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from vani import db as dbm
from vani.db import ConflictError, Database, DatabaseCorruptError, NotFoundError
from vani.transcriber import pending_triage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Exact schema of the first release (no user_version, no indexes). Do not update.
FIRST_RELEASE_SCHEMA = """
CREATE TABLE extensions (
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
CREATE TABLE hunt_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    number TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    ring_timeout INTEGER NOT NULL DEFAULT 15,
    fallback_action TEXT NOT NULL DEFAULT 'busy_tone',
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE hunt_group_members (
    hunt_group_id INTEGER NOT NULL,
    extension_id INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    PRIMARY KEY (hunt_group_id, extension_id),
    FOREIGN KEY (hunt_group_id) REFERENCES hunt_groups(id) ON DELETE CASCADE,
    FOREIGN KEY (extension_id) REFERENCES extensions(id) ON DELETE CASCADE
);
CREATE TABLE sip_trunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    host TEXT NOT NULL,
    port INTEGER NOT NULL DEFAULT 5060,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE call_logs (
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
CREATE TABLE triage_notes (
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
CREATE TABLE settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE forward_presets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    label TEXT NOT NULL,
    target_number TEXT NOT NULL UNIQUE
);
"""


class DbCase(unittest.TestCase):
    def setUp(self) -> None:
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.path = os.path.join(self.dir, "vani.db")
        self.db = self.open()

    def open(self) -> Database:
        db = Database(self.path)
        self.addCleanup(db.close)
        return db

    def reopen(self) -> Database:
        self.db.close()
        self.db = self.open()
        return self.db

    def members(self, number: str) -> list[str]:
        """What another process sees on disk."""
        conn = sqlite3.connect(self.path)
        try:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT e.ext FROM hunt_group_members m JOIN extensions e ON e.id = m.extension_id "
                    "JOIN hunt_groups g ON g.id = m.hunt_group_id WHERE g.number = ? ORDER BY m.priority",
                    (number,),
                )
            ]
        finally:
            conn.close()


class FilesAndDurability(DbCase):
    def test_wal_full_sync_and_private_files(self) -> None:
        self.assertEqual(self.db._conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.db._conn.execute("PRAGMA synchronous").fetchone()[0], 2)
        self.db.set_setting("a", "b")
        self.db.save_snapshot()
        for suffix in ("", "-wal", "-shm", ".snapshot"):
            self.assertEqual(stat.S_IMODE(os.stat(self.path + suffix).st_mode), 0o600, suffix)

    def test_existing_loose_mode_is_tightened(self) -> None:
        self.db.close()
        os.chmod(self.path, 0o644)
        self.reopen()
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_commit_survives_a_killed_process(self) -> None:
        self.db.close()
        code = (
            "import os,sys; from vani.db import Database; d=Database(sys.argv[1]); "
            "d.log_call_start('k','9841','100'); os._exit(9)"
        )
        subprocess.run([sys.executable, "-c", code, self.path], cwd=ROOT, check=False)
        self.db = self.open()
        self.assertEqual(self.db.get_call_log("k")["caller"], "9841")

    def test_failed_change_is_never_committed_by_the_next_writer(self) -> None:
        with self.assertRaises(RuntimeError), self.db.transaction() as conn:
            conn.execute("DELETE FROM hunt_group_members")
            raise RuntimeError
        # Also for code that forgot to roll back.
        with self.db._lock:
            self.db._conn.execute("DELETE FROM hunt_group_members")
        self.db.set_setting("x", "1")
        self.assertEqual(self.members("100"), ["1001", "1002", "1003", "1004"])

    def test_nested_failure_undoes_only_the_inner_part(self) -> None:
        with self.db.transaction():
            self.db.set_setting("outer", "1")
            with self.assertRaises(RuntimeError), self.db.transaction():
                self.db.set_setting("inner", "1")
                raise RuntimeError
        self.assertEqual((self.db.get_setting("outer"), self.db.get_setting("inner")), ("1", ""))
        with self.assertRaises(RuntimeError), self.db.transaction():
            self.db.set_setting("outer", "2")
            raise RuntimeError
        self.assertEqual(self.db.get_setting("outer"), "1")

    def test_slow_reader_does_not_block_writes(self) -> None:
        with self.db.reader() as conn:
            conn.execute("BEGIN")
            conn.execute("SELECT COUNT(*) FROM call_logs").fetchone()
            done = threading.Event()
            threading.Thread(target=lambda: (self.db.log_call_start("w", "1", "100"), done.set())).start()
            self.assertTrue(done.wait(3))
            conn.execute("ROLLBACK")

    def test_reader_cannot_write(self) -> None:
        with self.db.reader() as conn, self.assertRaises(sqlite3.OperationalError):
            conn.execute("DELETE FROM call_logs")

    def test_damaged_file_is_restored_from_snapshot(self) -> None:
        password = self.db.get_extension("1001")["password"]
        self.db.save_snapshot()
        self.db.close()
        for content in (b"garbage" * 1000, b""):
            with open(self.path, "wb") as f:
                f.write(content)
            db = self.open()
            self.assertEqual(db.get_extension("1001")["password"], password)
            self.assertIn("recovered", [w["code"] for w in db.config_warnings()])
            db.close()
        self.assertTrue([n for n in os.listdir(self.dir) if ".corrupt-" in n])

    def test_damaged_file_without_snapshot_is_kept_and_reported(self) -> None:
        self.db.close()
        with open(self.path, "wb") as f:
            f.write(b"garbage" * 1000)
        with self.assertRaises(DatabaseCorruptError):
            Database(self.path)
        with open(self.path, "rb") as f:
            self.assertTrue(f.read().startswith(b"garbage"))

    def test_memory_database(self) -> None:
        db = Database(":memory:")
        db.record_completed_call(call_id="m", caller="1", dialed_number="100")
        self.assertEqual(db.get_reports()["summary"]["total"], 1)
        self.assertEqual(db.get_call_stats()["total_calls"], 1)
        db.close()


class Migration(DbCase):
    CONFIG = (
        "INSERT INTO extensions (ext,name,password,status) VALUES ('1001','A','vani1001','BUSY'),('1002','B','x7Kq9mPw2z','IDLE')",
        "INSERT INTO hunt_groups (number,name) VALUES ('100','Police')",
        "INSERT INTO hunt_group_members VALUES (1,2,1),(1,1,2)",
    )

    def setUp(self) -> None:
        super().setUp()
        self.db.close()
        os.unlink(self.path)

    def old(self, *statements: str) -> None:
        conn = sqlite3.connect(self.path)
        conn.executescript(FIRST_RELEASE_SCHEMA + ";".join(statements))
        conn.close()

    def test_upgrade_keeps_everything(self) -> None:
        self.old(
            *self.CONFIG,
            "INSERT INTO call_logs (call_id,caller,dialed_number,answered_by,status,started_at,ended_at,duration_sec) VALUES "
            "('d','1','100','','CONGESTION',10,11,0),('d','2','100','','ANSWER',20,21,9),('','3','100','','NOANSWER',30,31,0),"
            "('r','4','100','','RINGING',40,0,0),('e','5','100','1001','COMPLETED',50,51,0),('f','6','100','','COMPLETED',60,61,0)",
            "INSERT INTO triage_notes (call_id,caller,created_at) VALUES ('t','1',5)",
        )
        db = self.db = self.open()
        self.assertEqual(db._conn.execute("PRAGMA user_version").fetchone()[0], dbm.SCHEMA_VERSION)
        self.assertEqual(self.members("100"), ["1002", "1001"])
        self.assertEqual(db.get_extension("1001")["password"], "vani1001")
        self.assertEqual(
            {r["caller"]: r["outcome"] for r in db.list_call_logs()},
            {"1": "MISSED", "2": "ANSWERED", "3": "MISSED", "4": "OPEN", "5": "ANSWERED", "6": "MISSED"},
        )
        self.assertEqual(db.get_call_log("d")["caller"], "2")
        weak = [w["target"] for w in db.config_warnings() if w["code"] == "weak_password"]
        self.assertEqual(weak, ["1001"])
        self.assertEqual(db.get_triage_counts()["waiting"], 1)
        # The copy from before the upgrade still has the old layout.
        copy = sqlite3.connect(f"{self.path}.before-v{dbm.SCHEMA_VERSION}")
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM call_logs WHERE call_id='d'").fetchone()[0], 2)
        copy.close()
        self.reopen()
        self.assertEqual(self.db.count_call_logs(), 6)

    def test_failed_upgrade_changes_nothing(self) -> None:
        self.old(*self.CONFIG)

        def broken(conn: sqlite3.Connection) -> None:
            dbm._migrate_2(conn)
            raise sqlite3.OperationalError("disk full")

        with mock.patch.object(dbm, "_MIGRATIONS", (dbm._migrate_1, broken, dbm._migrate_3)):
            with self.assertRaises(sqlite3.OperationalError):
                Database(self.path)
        conn = sqlite3.connect(self.path)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 0)
        self.assertNotIn("outcome", [r[1] for r in conn.execute("PRAGMA table_info(call_logs)")])
        conn.close()
        self.open()

    def test_groups_without_desks_start_and_are_not_reseeded(self) -> None:
        self.old("INSERT INTO hunt_groups (number,name) VALUES ('100','Police')")
        db = self.open()
        self.assertEqual(db.list_extensions(), [])
        self.assertIn(("group_empty", "100"), [(w["code"], w["target"]) for w in db.config_warnings()])

    def test_simultaneous_first_start(self) -> None:
        errors: list[BaseException] = []

        def start() -> None:
            try:
                Database(self.path).close()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=start) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(self.open().list_extensions()), 4)


class Seeding(DbCase):
    def test_random_strong_passwords(self) -> None:
        passwords = [e["password"] for e in self.db.list_extensions()]
        self.assertEqual(len(set(passwords)), 4)
        for ext in self.db.list_extensions():
            self.assertFalse(dbm.is_weak_password(ext["ext"], ext["password"]))
        self.assertEqual(self.db.config_warnings(), [])

    def test_seeded_only_once(self) -> None:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM extensions")
            conn.execute("DELETE FROM hunt_groups")
        self.reopen()
        self.assertEqual((self.db.list_extensions(), self.db.list_hunt_groups()), ([], []))
        self.assertEqual(len(self.db.config_warnings()), 4)

    def test_weak_password_rule(self) -> None:
        for weak in ("", "1001", "vani1001", "VANI1001", "12345678", "short", "password", "aaaaaaaaaa"):
            self.assertTrue(dbm.is_weak_password("1001", weak), weak)
        self.assertFalse(dbm.is_weak_password("1001", "tK9mPw2zQx"))


class Extensions(DbCase):
    def test_public_lists_have_no_secret(self) -> None:
        self.db.set_extension_password("1001", "vani1001")
        self.db.add_trunk("ntc", "sip.example.com", 5060, "user", "trunk-secret")
        text = repr((self.db.list_extensions_public(), self.db.list_trunks_public(), self.db.config_warnings()))
        self.assertNotIn("trunk-secret", text)
        for ext in self.db.list_extensions():
            self.assertNotIn(ext["password"], text)
        self.assertTrue(self.db.get_extension_public("1001")["password_weak"])
        self.assertFalse(self.db.get_extension_public("1002")["password_weak"])

    def test_add_validates_and_joins_groups(self) -> None:
        created = self.db.add_extension("1005", "प्रहरी डेस्क")
        self.assertFalse(dbm.is_weak_password("1005", created["password"]))
        self.assertEqual(self.members("103")[-1], "1005")
        for args in (("a b", "x"), ("1006", ""), ("1006", "a\nb"), ("1006", "x", ""), ("1006", None)):
            with self.assertRaises(ValueError):
                self.db.add_extension(*args)
        with self.assertRaises(ConflictError):
            self.db.add_extension("1005", "again")

    def test_number_clashes_both_ways(self) -> None:
        self.db.create_hunt_group("2000", "Front desk")
        for ext in ("2000", "100", "700", "812345"):
            with self.assertRaises(ConflictError):
                self.db.add_extension(ext, "x")
        for number in ("1001", "700", "812345", "100"):
            with self.assertRaises(ConflictError):
                self.db.create_hunt_group(number, "x")

    def test_last_enabled_desk_is_protected(self) -> None:
        self.db.update_hunt_group("100", member_exts=["1001", "1002"])
        self.assertTrue(self.db.set_extension_enabled("1002", False))
        for change in (
            lambda: self.db.set_extension_enabled("1001", False),
            lambda: self.db.update_extension("1001", name="New", enabled=False),
            lambda: self.db.delete_extension("1001"),
        ):
            with self.assertRaises(ConflictError):
                change()
        self.assertEqual(self.db.get_extension("1001")["name"], "Phone 1 - Dispatch Desk 1")
        self.assertTrue(self.db.delete_extension("1002"))
        self.assertFalse(self.db.delete_extension("9999"))
        self.assertIsNone(self.db.update_extension("9999", name="x"))
        with self.assertRaises(NotFoundError):
            self.db.set_extension_password("9999")

    def test_unchanged_status_is_not_written_every_time(self) -> None:
        self.assertTrue(self.db.set_extension_status("1001", "BUSY"))
        before = self.db._conn.total_changes
        self.assertTrue(self.db.set_extension_status("1001", "BUSY"))
        self.assertEqual(self.db._conn.total_changes, before)
        self.assertTrue(self.db.set_extension_status("1001", "IDLE", "10.0.0.1:5060"))
        self.assertEqual(self.db.get_extension("1001")["ip_addr"], "10.0.0.1:5060")
        self.assertFalse(self.db.set_extension_status("9999", "IDLE"))
        with self.assertRaises(ValueError):
            self.db.set_extension_status("1001", "NOPE")


class HuntGroups(DbCase):
    BAD_MEMBERS = {
        "string": "1001",
        "comma string": "1001,1002",
        "null items": [None, "1001"],
        "nested list": [["1001"]],
        "objects": [{}],
        "integers": [1001],
        "number": 5,
        "object": {"1001": 1},
        "duplicates": ["1001", "1001", "1002"],
        "unknown extension": ["1001", "l002"],
        "only unknown": ["9999"],
        "empty": [],
    }

    def test_bad_members_change_nothing(self) -> None:
        for label, bad in self.BAD_MEMBERS.items():
            with self.subTest(label):
                with self.assertRaises(ValueError):
                    self.db.update_hunt_group("100", name="Renamed", ring_timeout=20, member_exts=bad)
                with self.assertRaises(ValueError):
                    self.db.create_hunt_group("104", "New", member_exts=bad)
                self.db.set_setting("unrelated", label)  # the write that used to persist the damage
                self.assertEqual(self.members("100"), ["1001", "1002", "1003", "1004"])
                self.assertIsNone(self.db.get_hunt_group_by_number("104"))
                group = self.db.get_hunt_group_by_number("100")
                self.assertEqual((group["name"], group["ring_timeout"]), ("Nepal Police Control", 12))

    def test_all_disabled_members_are_refused(self) -> None:
        self.db.set_extension_enabled("1003", False)
        with self.assertRaises(ValueError):
            self.db.update_hunt_group("100", member_exts=["1003"])

    def test_other_bad_fields_change_nothing(self) -> None:
        for change in (
            {"ring_timeout": "abc"},
            {"ring_timeout": True},
            {"name": ""},
            {"name": {"a": 1}},
            {"name": "a\nexten => 100,1,Hangup()"},
        ):
            with self.assertRaises(ValueError):
                self.db.update_hunt_group("100", **{"name": "Other", "member_exts": ["1002"], **change})
        self.assertEqual(self.db.get_hunt_group_by_number("100")["name"], "Nepal Police Control")
        self.assertEqual(len(self.members("100")), 4)

    def test_good_update(self) -> None:
        group = self.db.update_hunt_group("100", name="Police", ring_timeout=20, member_exts=["1003", "1001"])
        self.assertEqual([m["ext"] for m in group["members"]], ["1003", "1001"])
        self.assertEqual(self.members("100"), ["1003", "1001"])
        self.assertEqual(self.members("101"), ["1001", "1002", "1003", "1004"])
        self.assertIsNone(self.db.update_hunt_group("999", name="x"))
        self.assertEqual(self.db.list_hunt_groups()[0]["members"], group["members"])

    def test_emergency_groups_stay(self) -> None:
        with self.assertRaises(ConflictError):
            self.db.delete_hunt_group("100")
        with self.assertRaises(ConflictError):
            self.db.update_hunt_group("100", enabled=False)
        self.db.create_hunt_group("104", "Extra")
        self.assertTrue(self.db.delete_hunt_group("104"))

    def test_group_without_desk_cannot_be_enabled(self) -> None:
        self.db.create_hunt_group("104", "Extra", member_exts=["1004"])
        self.db.update_hunt_group("104", enabled=False)
        self.db.delete_extension("1004")
        with self.assertRaises(ConflictError):
            self.db.update_hunt_group("104", enabled=True)
        self.assertFalse(self.db.get_hunt_group_by_number("104")["enabled"])


class TrunksAndPresets(DbCase):
    def test_trunk(self) -> None:
        trunk = self.db.add_trunk("ntc", "10.0.0.5", 5060, "u", "p")
        for bad in (("x", "h", 0), ("x", "h", "abc"), ("x", "a\nb", 5060), ("", "h", 5060)):
            with self.assertRaises(ValueError):
                self.db.add_trunk(*bad)
        with self.assertRaises(ConflictError):
            self.db.add_trunk("ntc", "10.0.0.6")
        changed = self.db.update_trunk(trunk["id"], host="10.0.0.7", enabled=False)
        self.assertEqual((changed["id"], changed["host"], changed["enabled"]), (trunk["id"], "10.0.0.7", 0))
        self.assertEqual(self.db.list_trunks()[0]["password"], "p")
        self.assertIsNone(self.db.update_trunk(10**30, name="x"))
        self.assertTrue(self.db.delete_trunk(trunk["id"]))

    def test_preset(self) -> None:
        preset = self.db.add_forward_preset("Hospital", "014412780")
        self.assertIn(preset, self.db.list_forward_presets())
        with self.assertRaises(ConflictError):
            self.db.add_forward_preset("Other", "014412780")
        self.assertTrue(self.db.delete_forward_preset(preset["id"]))


class Calls(DbCase):
    def record(self, call_id: str, status: str = "ANSWERED", **kw: object) -> dict:
        kw = {"caller": "9841000001", "dialed_number": "100", **kw}
        return self.db.record_completed_call(call_id=call_id, status=status, **kw)

    def test_same_call_id_updates(self) -> None:
        self.record("a", "NOANSWER", caller="Unknown")
        self.record("a", "ANSWER", answered_by="1002", duration_sec=30, recording_path="/r/a.wav")
        self.record("a", "CANCEL", caller="")
        self.assertEqual(self.db.count_call_logs(), 1)
        row = self.db.get_call_log("a")
        self.assertEqual(
            (row["caller"], row["outcome"], row["answered_by"], row["duration_sec"], row["recording_path"]),
            ("9841000001", "ANSWERED", "1002", 30, "/r/a.wav"),
        )

    def test_simultaneous_records_make_one_row(self) -> None:
        threads = [threading.Thread(target=self.record, args=("same",)) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.db.count_call_logs(), 1)

    def test_every_dialstatus_is_answered_or_missed(self) -> None:
        for raw in ("ANSWER", "NOANSWER", "BUSY", "CANCEL", "CONGESTION", "CHANUNAVAIL", "", "nonsense"):
            self.record(f"s-{raw}", raw)
        self.record("done", "COMPLETED", duration_sec=5)
        self.record("not", "COMPLETED")
        stats = self.db.get_call_stats()
        self.assertEqual((stats["total_calls"], stats["answered_calls"], stats["missed_calls"]), (10, 2, 8))
        self.assertEqual({r["status"] for r in self.db.list_call_logs()}, {"ANSWERED", "MISSED", "BUSY", "FAILED"})

    def test_odd_input_is_still_recorded(self) -> None:
        row = self.record("bad", "ANSWER", caller="\ud800x\n1", duration_sec="abc", started_at=10**30)
        self.assertEqual(row["caller"], "?x1")
        self.assertTrue(self.record("", "ANSWER")["call_id"])

    def test_live_call_times(self) -> None:
        with mock.patch.object(dbm.time, "time", return_value=1_800_000_000) as now:
            first = self.db.log_call_start("c", "98", "100")
            self.assertEqual(self.db.log_call_start("c", "98", "100"), first)
            now.return_value += 7
            self.db.update_call_log("c", status="ANSWERED", answered_by="1001")
            now.return_value += 20
            self.db.update_call_log("c", status="COMPLETED", ended=True)
        row = self.db.get_call_log("c")
        self.assertEqual((row["wait_sec"], row["duration_sec"], row["answered_by"]), (7, 20, "1001"))

    def test_completed_without_answer_is_missed(self) -> None:
        self.db.log_call_start("r", "98", "100")
        self.db.update_call_log("r", status="RINGING", answered_by="1001", hops=[{"ext": "1001"}])
        self.assertEqual(self.db.get_call_stats()["open_calls"], 1)
        self.db.update_call_log("r", status="COMPLETED", answered_by="1001", ended=True)
        row = self.db.get_call_log("r")
        self.assertEqual((row["status"], row["outcome"], row["answered_by"]), ("MISSED", "MISSED", ""))
        self.assertEqual(row["hops"], [{"ext": "1001"}])

    def test_reused_id_does_not_overwrite_history(self) -> None:
        with mock.patch.object(dbm.time, "time", return_value=1_800_000_000) as now:
            self.db.log_call_start("x", "111", "100")
            self.db.update_call_log("x", status="ANSWERED", answered_by="1001")
            self.db.update_call_log("x", status="COMPLETED", ended=True)
            now.return_value += 3600
            self.db.log_call_start("x", "222", "100")
        rows = [(r["caller"], r["outcome"]) for r in self.db.list_call_logs()]
        self.assertEqual(rows, [("222", "OPEN"), ("111", "ANSWERED")])

    def test_restart(self) -> None:
        self.db.set_extension_status("1001", "BUSY")
        self.db.set_extension_status("1002", "RINGING")
        self.db.set_extension_status("1003", "OFFLINE")
        for cid, simulated in (("wait", False), ("sim", True), ("talk", False)):
            self.db.log_call_start(cid, "98", "100", simulated=simulated)
        self.db.update_call_log("talk", status="ANSWERED", answered_by="1001")
        self.reopen()
        self.assertEqual(self.db.get_extension("1001")["status"], "BUSY")  # opening alone changes nothing
        result = self.db.recover_after_restart()
        self.assertEqual((result["extensions_reset"], result["answered_closed"]), (2, 1))
        self.assertEqual([c["call_id"] for c in result["missed_calls"]], ["wait"])
        self.assertEqual([e["status"] for e in self.db.list_extensions()], ["IDLE", "IDLE", "OFFLINE", "IDLE"])
        self.assertEqual(self.db.get_call_log("talk")["end_reason"], "restart")
        self.assertEqual(self.db.get_call_stats()["open_calls"], 0)
        self.assertEqual(self.db.recover_after_restart()["missed_calls"], [])

    def test_nepal_day_boundary(self) -> None:
        midnight = int(dt.datetime(2026, 3, 9, 18, 15, tzinfo=dt.timezone.utc).timestamp())
        self.assertEqual(dbm.nepal_day_start(midnight), midnight)
        self.assertEqual(dbm.nepal_day_start(midnight - 1), midnight - 86400)
        self.assertEqual(dbm.parse_range("2026-03-10", "2026-03-10"), (midnight, midnight + 86400))
        with mock.patch.object(dbm.time, "time", return_value=midnight + 2 * 86400):
            self.record("before", started_at=midnight - 1)
            self.record("after", started_at=midnight)
            self.record("last", started_at=midnight + 86399)
            self.record("next", started_at=midnight + 86400)
        rows = self.db.list_call_logs(from_="2026-03-10", to="2026-03-10")
        self.assertEqual([r["call_id"] for r in rows], ["last", "after"])
        report = self.db.get_reports("2026-03-09", "2026-03-10")
        self.assertEqual([(d["date"], d["count"]) for d in report["daily"]], [("2026-03-09", 1), ("2026-03-10", 2)])
        self.assertEqual((report["hourly"][0]["count"], report["hourly"][23]["count"]), (1, 2))
        with mock.patch.object(dbm.time, "time", return_value=midnight + 60):
            self.assertEqual(self.db.get_call_stats()["today_total"], 3)

    def test_bad_ranges(self) -> None:
        for bad in (
            ("yesterday", None), ("2026-02-30", None), (None, "9" * 30), ("2026-03-10", "2026-03-09"), (True, None),
        ):
            with self.assertRaises(ValueError):
                dbm.parse_range(*bad)

    def test_filters_and_pages(self) -> None:
        for i in range(25):
            self.record(
                f"id-{i}", "ANSWER" if i % 5 else "BUSY",
                caller=f"98410000{i:02d}", dialed_number="101" if i == 3 else "100",
            )
        page = self.db.list_call_logs(10)
        self.assertEqual(self.db.list_call_logs(10, before_id=page[-1]["id"])[0]["call_id"], "id-14")
        self.assertEqual(len(self.db.list_call_logs(100, status="MISSED")), 5)
        self.assertEqual(self.db.count_call_logs(status="busy"), 5)
        self.assertEqual(self.db.list_call_logs(q="९८४१०००००७")[0]["call_id"], "id-7")
        self.assertEqual(self.db.list_call_logs(q="%"), [])
        self.assertEqual(self.db.list_call_logs(q="_"), [])
        self.assertEqual(self.db.count_call_logs(dialed_number="101"), 1)
        self.assertEqual(len(self.db.list_call_logs(-1)), 1)
        with mock.patch.object(dbm, "MAX_LIST_LIMIT", 4):
            self.assertEqual(len(list(self.db.iter_call_logs())), 25)
        with self.assertRaises(ValueError):
            self.db.iter_call_logs(from_="x")
        with self.assertRaises(ValueError):
            self.db.list_call_logs(before_id="x")

    def test_reports(self) -> None:
        now = int(time.time())
        self.record(
            "1", caller="A1", dialed_number="103", started_at=now - 50, wait_sec=4, duration_sec=10, answered_by="1001"
        )
        self.record("2", "NOANSWER", caller="A1", dialed_number="100", started_at=now - 10)
        self.record("3", caller="B1")
        self.record("4", "BUSY", caller="Unknown")
        self.record("5", "BUSY", caller="anonymous")
        self.record("sim", caller="A1", simulated=True)
        self.db.add_triage_note(call_id="3", caller="B1", category="FIRE")  # same contact as call 3
        self.db.add_triage_note(call_id="other", caller="C1")
        self.db.add_triage_note(call_id="s", caller="A1", simulated=True)
        report = self.db.get_reports()
        self.assertEqual((report["unique_callers"], report["repeat_caller_count"]), (3, 1))
        top = report["top_callers"][0]
        self.assertEqual((top["caller"], top["total_calls"], top["last_dialed"]), ("A1", 2, "100"))
        summary = report["summary"]
        self.assertEqual(
            (summary["total"], summary["answered"], summary["missed"], summary["answer_rate"]), (5, 2, 3, 40.0)
        )
        self.assertEqual((summary["avg_wait_sec"], summary["avg_talk_sec"]), (4.0, 10.0))
        self.assertEqual(self.db.get_call_stats()["simulated_calls"], 1)
        self.assertEqual(report["by_desk"], [{"ext": "1001", "answered": 1, "talk_sec": 10}])
        # The cache must show a new call at once, and callers must not be able to alter it.
        report["top_callers"].clear()
        self.assertEqual(len(self.db.get_reports()["top_callers"]), 3)
        self.record("6", caller="D1")
        self.assertEqual(self.db.get_reports()["unique_callers"], 4)

    def test_caller_counts_are_not_capped(self) -> None:
        for i in range(60):
            self.record(f"{i}a", caller=f"98{i:03d}")
            self.record(f"{i}b", caller=f"98{i:03d}")
        report = self.db.get_reports()
        self.assertEqual((report["unique_callers"], report["repeat_caller_count"]), (60, 60))

    def test_summarize_call_logs(self) -> None:
        self.record("c1", caller="9841000001", answered_by="1001", duration_sec=90, recording_path="/r/c1.wav")
        self.record("c2", caller="9841000002", answered_by="1002", duration_sec=30, recording_path="/r/c2.wav")
        self.record("c3", "MISSED", caller="9841000003")
        self.db.log_call_start("c4", "9841000004", "100")
        all_sum = self.db.summarize_call_logs()
        self.assertEqual(
            (all_sum["total"], all_sum["answered"], all_sum["missed"], all_sum["open"]),
            (4, 2, 1, 1),
        )
        self.assertEqual(all_sum["answer_rate"], 66.7)
        self.assertEqual((all_sum["total_duration_sec"], all_sum["avg_duration_sec"]), (120, 60.0))
        self.assertEqual(all_sum["with_recordings"], 2)
        missed_sum = self.db.summarize_call_logs(status="MISSED")
        self.assertEqual((missed_sum["total"], missed_sum["answered"], missed_sum["missed"]), (1, 0, 1))
        self.assertIsNone(missed_sum["avg_duration_sec"])

    def test_purge(self) -> None:
        with mock.patch.object(dbm.time, "time", return_value=1_700_000_000):
            self.record("old")
            self.db.log_call_start("old-live", "1", "100")
            note = self.db.add_triage_note(call_id="n", caller="1")
            self.db.add_triage_note(call_id="open", caller="1")
            self.db.resolve_triage_note(note["id"])
        self.record("new")
        self.assertEqual(self.db.purge_history(30), {"calls": 1, "triage_notes": 1})
        self.assertEqual(self.db.count_call_logs(), 3)
        self.db.purge_history(30, dry_run=False)
        self.assertEqual({r["call_id"] for r in self.db.list_call_logs()}, {"old-live", "new"})
        self.assertEqual([n["call_id"] for n in self.db.list_triage_notes(include_resolved=True)], ["open"])
        with self.assertRaises(ValueError):
            self.db.purge_history(0)


class Triage(DbCase):
    def note(self, **kw: object) -> dict:
        return self.db.add_triage_note(**{"call_id": "t", "caller": "9841", **kw})

    def test_only_one_simultaneous_claim_wins(self) -> None:
        note = self.note()
        barrier = threading.Barrier(4)
        results: list[object] = []

        def claim(ext: str) -> None:
            barrier.wait()
            try:
                results.append(self.db.claim_triage_note(note["id"], ext)["assigned_ext"])
            except ConflictError as exc:
                results.append(exc)

        threads = [threading.Thread(target=claim, args=(e,)) for e in ("1001", "1002", "1003", "1004")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        winners = [r for r in results if isinstance(r, str)]
        losers = [r for r in results if isinstance(r, ConflictError)]
        self.assertEqual((len(winners), len(losers)), (1, 3))
        self.assertEqual(losers[0].current["assigned_ext"], winners[0])

    def test_life_of_a_note(self) -> None:
        nid = self.note()["id"]
        self.db.claim_triage_note(nid, "1001", "ram")
        self.assertEqual(self.db.claim_triage_note(nid, "1001")["assigned_ext"], "1001")
        with self.assertRaises(ConflictError):
            self.db.reopen_triage_note(nid)
        with self.assertRaises(ConflictError):
            self.db.resolve_triage_note(nid, "sita", ext="1002")
        self.db.claim_triage_note(nid, "1002", "boss", force=True)
        done = self.db.resolve_triage_note(nid, "sita", ext="1002")
        self.assertEqual((done["status"], done["assigned_ext"], done["resolved_by"]), ("RESOLVED", "1002", "sita"))
        for stale in (
            lambda: self.db.claim_triage_note(nid, "1003"),
            lambda: self.db.claim_triage_note(nid, "1003", force=True),
            lambda: self.db.resolve_triage_note(nid),
        ):
            with self.assertRaises(ConflictError) as caught:
                stale()
            self.assertEqual(caught.exception.current["status"], "RESOLVED")
        again = self.db.reopen_triage_note(nid, "sita")
        self.assertEqual((again["status"], again["assigned_ext"], again["resolved_at"]), ("WAITING", "", 0))
        self.assertEqual(
            [(e["action"], e["ext"], e["actor"]) for e in self.db.list_triage_events(nid)],
            [
                ("create", "", ""), ("claim", "1001", "ram"), ("takeover", "1002", "boss"),
                ("resolve", "1002", "sita"), ("reopen", "1002", "sita"),
            ],
        )

    def test_missing_note_and_bad_desk(self) -> None:
        for missing in (999, 10**30, "x"):
            for action in (
                lambda: self.db.claim_triage_note(missing, "1001"),
                lambda: self.db.resolve_triage_note(missing),
                lambda: self.db.reopen_triage_note(missing),
            ):
                with self.assertRaises(NotFoundError):
                    action()
            self.assertIsNone(self.db.update_triage_status(missing, "RESOLVED"))
        nid = self.note()["id"]
        for ext in ("", "9999", "nope<x>", None, ["1001"]):
            with self.assertRaises(ValueError) as caught:
                self.db.claim_triage_note(nid, ext)
            self.assertNotIsInstance(caught.exception, (ConflictError, NotFoundError))

    def test_no_open_note_is_hidden(self) -> None:
        for _ in range(120):
            self.note(urgency_level="LOW", urgency_score=10)
        critical = self.note(urgency_level="CRITICAL", urgency_score=99)
        self.db.claim_triage_note(critical["id"], "1001")
        for n in self.db.list_triage_notes()[:3]:
            self.db.resolve_triage_note(n["id"])
        self.assertEqual(len(self.db.list_triage_notes(limit=50)), 118)
        self.assertEqual(len(self.db.list_triage_notes(limit=2, include_resolved=True)), 120)
        few = self.db.list_triage_notes(open_limit=10)
        self.assertEqual(len(few), 10)
        self.assertIn(critical["id"], [n["id"] for n in few])
        self.assertEqual(
            self.db.get_triage_counts(),
            {
                "waiting": 117, "critical_waiting": 0, "assigned": 1, "critical": 1,
                "open": 118, "resolved": 3, "total": 121,
            },
        )

    def test_caller_call_count(self) -> None:
        for i in range(3):
            self.db.record_completed_call(call_id=str(i), caller="9841", dialed_number="100")
            self.db.record_completed_call(call_id=f"u{i}", caller="Unknown", dialed_number="100")
        self.note()
        self.note(caller="Unknown")
        counts = {n["caller"]: n["caller_call_count"] for n in self.db.list_triage_notes()}
        self.assertEqual(counts, {"9841": 3, "Unknown": 0})


class BackgroundTranscription(DbCase):
    FIRE = {
        "transcript_ne": "आगो लाग्यो", "transcript_en": "", "summary": "Fire", "category": "FIRE",
        "urgency_score": 95, "urgency_level": "CRITICAL", "matched_keywords": ["आगो"],
        "stt_backend": "faster-whisper", "needs_review": False, "review_reason": "",
    }
    MINOR = {**FIRE, "transcript_ne": "हल्ला", "summary": "Noise", "category": "GENERAL",
             "urgency_score": 50, "urgency_level": "MEDIUM"}
    FAILED = {**FIRE, "transcript_ne": "", "summary": "Not transcribed", "category": "UNKNOWN",
              "urgency_score": 86, "urgency_level": "HIGH", "stt_backend": "stt-failed", "needs_review": True}

    def pending(self) -> dict:
        return self.db.add_triage_note(call_id="t", caller="98", audio_path="/r/t.wav", **pending_triage())

    def edit(self, note_id: int, **changes: object) -> None:
        with self.db.transaction() as conn:
            for column, value in changes.items():
                conn.execute(f"UPDATE triage_notes SET {column} = ? WHERE id = ?", (value, note_id))

    def test_result_is_stored(self) -> None:
        note = self.pending()
        self.assertIs(note["needs_review"], True)
        self.assertNotIn("machine_json", note)
        done = self.db.update_triage_result(note["id"], self.FIRE)
        for key in ("transcript_ne", "summary", "category", "urgency_score", "urgency_level", "stt_backend", "needs_review"):
            self.assertEqual(done[key], self.FIRE[key], key)
        self.assertEqual(done["status"], "WAITING")
        self.assertIsNone(self.db.update_triage_result(999, self.FIRE))

    def test_priority_is_never_lowered(self) -> None:
        note = self.pending()
        done = self.db.update_triage_result(note["id"], self.MINOR)
        self.assertEqual((done["urgency_score"], done["urgency_level"], done["category"]), (86, "HIGH", "GENERAL"))
        # A dispatcher raised only the level; the score alone must not bring it down.
        other = self.pending()
        self.edit(other["id"], urgency_level="CRITICAL")
        self.assertEqual(self.db.update_triage_result(other["id"], self.MINOR)["urgency_level"], "CRITICAL")

    def test_claim_and_resolve_while_transcribing(self) -> None:
        note = self.pending()
        claimed = self.db.claim_triage_note(note["id"], "1002", "ram")
        done = self.db.update_triage_result(note["id"], self.FIRE)
        self.assertEqual(
            (done["status"], done["assigned_ext"], done["claimed_at"]), ("ASSIGNED", "1002", claimed["claimed_at"])
        )
        self.assertEqual(done["category"], "FIRE")

        second = self.pending()
        resolved = self.db.resolve_triage_note(second["id"], "sita")
        done = self.db.update_triage_result(second["id"], self.FIRE)
        self.assertEqual(
            (done["status"], done["resolved_by"], done["resolved_at"]), ("RESOLVED", "sita", resolved["resolved_at"])
        )
        self.assertEqual(done["transcript_ne"], "आगो लाग्यो")

    def test_truly_simultaneous_claims_and_results(self) -> None:
        notes = [self.pending()["id"] for _ in range(40)]
        barrier = threading.Barrier(3)
        errors: list[BaseException] = []

        def run(action) -> None:
            barrier.wait()
            try:
                for nid in notes:
                    action(nid)
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def claim_and_resolve(nid: int) -> None:
            self.db.claim_triage_note(nid, "1003", "ram")
            if nid % 2:
                self.db.resolve_triage_note(nid, "ram", ext="1003")

        actions = (
            claim_and_resolve,
            lambda nid: self.db.update_triage_result(nid, self.FIRE),
            lambda nid: self.db.list_triage_notes(include_resolved=True),
        )
        threads = [threading.Thread(target=run, args=(a,)) for a in actions]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        for n in self.db.list_triage_notes(include_resolved=True):
            self.assertEqual(n["status"], "RESOLVED" if n["id"] % 2 else "ASSIGNED")
            self.assertEqual((n["assigned_ext"], n["category"], n["urgency_score"]), ("1003", "FIRE", 95))

    def test_operator_corrections_stay(self) -> None:
        note = self.pending()
        self.edit(note["id"], category="MEDICAL", summary="Heart attack, ward 4", needs_review=0)
        for result in (self.FIRE, self.MINOR):  # also a second result
            done = self.db.update_triage_result(note["id"], result)
            self.assertEqual(
                (done["category"], done["summary"], done["needs_review"]), ("MEDICAL", "Heart attack, ward 4", False)
            )
        self.assertEqual(done["transcript_ne"], "हल्ला")

    def test_failed_retry_keeps_transcript(self) -> None:
        note = self.pending()
        self.db.update_triage_result(note["id"], self.FIRE)
        done = self.db.update_triage_result(note["id"], self.FAILED)
        self.assertEqual((done["transcript_ne"], done["stt_backend"]), ("आगो लाग्यो", "faster-whisper"))
        other = self.pending()
        done = self.db.update_triage_result(other["id"], self.FAILED)
        self.assertEqual((done["stt_backend"], done["needs_review"]), ("stt-failed", True))

    def test_pending_list_after_restart(self) -> None:
        waiting, claimed, resolved, finished = (self.pending()["id"] for _ in range(4))
        busy = self.pending()["id"]
        self.db.claim_triage_note(claimed, "1001")
        self.db.resolve_triage_note(resolved)
        self.db.update_triage_result(finished, self.FIRE)
        self.db.update_triage_result(busy, {**self.FAILED, "stt_backend": "stt-busy"})
        self.db.add_triage_note(call_id="noaudio", caller="1", **pending_triage())
        self.reopen()
        pending = self.db.list_pending_transcriptions()
        self.assertEqual([n["id"] for n in pending], [waiting, claimed, busy])
        self.assertEqual(self.db.update_triage_result(waiting, self.FIRE)["category"], "FIRE")
        self.assertEqual([n["id"] for n in self.db.list_pending_transcriptions()], [claimed, busy])


if __name__ == "__main__":
    unittest.main()
