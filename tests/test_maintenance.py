"""Tests for vani.maintenance: backups under load, restore, retention safety, health, CLI."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from vani import maintenance as m
from vani.db import Database
from vani.incidents import Incidents


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.db_path = os.path.join(self.tmp, "vani.db")
        self.rec = os.path.join(self.tmp, "recordings")
        self.dest = os.path.join(self.tmp, "backups")
        os.mkdir(self.rec)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("VANI_RECORDING_RETENTION_DAYS", "VANI_BACKUP_DIR", "VANI_RECORDINGS_DIR"):
            os.environ.pop(name, None)
        self.db = Database(self.db_path)
        self.addCleanup(lambda: self.db.close())

    def recording(self, name: str, when: float = 1_700_000_000, data: bytes = b"RIFFdata") -> str:
        path = os.path.join(self.rec, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        os.utime(path, (when, when))
        return path

    def unpack_db(self, archive: str) -> str:
        path = os.path.join(tempfile.mkdtemp(dir=self.tmp), "vani.db")
        with tarfile.open(archive) as tar, open(path, "wb") as f:
            f.write(tar.extractfile("vani.db").read())
        return path


class BackupTests(Base):
    def concurrent_writes(self, journal: str) -> None:
        """Each transaction moves value between two tables; any torn copy breaks the sum."""
        self.db._conn.execute(f"PRAGMA journal_mode = {journal}")
        self.db._conn.executescript(
            "CREATE TABLE a (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT);"
            "CREATE TABLE b (id INTEGER PRIMARY KEY, v INTEGER, pad TEXT);"
        )
        with self.db._conn as conn:
            for table in "ab":
                conn.executemany(
                    f"INSERT INTO {table} (id, v, pad) VALUES (?, 1000, ?)",
                    [(i, "x" * 1500) for i in range(2000)],
                )
        stop = threading.Event()
        commits = [0]
        during_copy: list[int] = []
        failures: list[Exception] = []

        def write() -> None:
            conn = sqlite3.connect(self.db_path, timeout=30)
            try:
                while not stop.is_set():
                    i = commits[0] % 2000
                    with conn:
                        conn.execute("UPDATE a SET v = v - 1 WHERE id = ?", (i,))
                        conn.execute("UPDATE b SET v = v + 1 WHERE id = ?", (1999 - i,))
                        conn.execute("INSERT INTO a (v, pad) VALUES (7, 'n')")
                        conn.execute("INSERT INTO b (v, pad) VALUES (-7, 'n')")
                    commits[0] += 1
            except Exception as exc:  # reported in the main thread
                failures.append(exc)
            finally:
                conn.close()

        real_copy = m._copy_online

        def counted_copy(*args: str) -> None:
            before = commits[0]
            real_copy(*args)
            during_copy.append(commits[0] - before)

        writer = threading.Thread(target=write)
        writer.start()
        try:
            with mock.patch.object(m, "ONLINE_COPY_SEC", 0.5), mock.patch.object(
                m, "_copy_online", counted_copy
            ):
                for _ in range(3):
                    result = m.backup(self.db, dest_dir=self.dest)
                    with contextlib.closing(sqlite3.connect(self.unpack_db(result["path"]))) as c:
                        total, rows = c.execute(
                            "SELECT (SELECT SUM(v) FROM a) + (SELECT SUM(v) FROM b),"
                            " (SELECT COUNT(*) FROM a) - (SELECT COUNT(*) FROM b)"
                        ).fetchone()
                    self.assertEqual((total, rows), (4_000_000, 0))
                    self.assertTrue(m.verify(result["path"])["ok"])
        finally:
            stop.set()
            writer.join(30)
        self.assertEqual(failures, [])
        self.assertTrue(all(during_copy), f"no commits during a copy: {during_copy}")

    def test_consistent_during_writes_rollback_journal(self) -> None:
        self.concurrent_writes("DELETE")

    def test_consistent_during_writes_wal(self) -> None:
        self.concurrent_writes("WAL")

    def test_uncommitted_work_is_not_copied(self) -> None:
        self.db._conn.execute("DELETE FROM extensions")
        result = m.backup(self.db, dest_dir=self.dest)
        self.db._conn.rollback()
        self.assertEqual(result["rows"]["extensions"], 4)

    def test_backup_is_private_and_leaves_nothing_else(self) -> None:
        result = m.backup(self.db_path, dest_dir=self.dest)
        self.assertEqual(stat.S_IMODE(os.stat(result["path"]).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dest).st_mode), 0o700)
        self.assertTrue(m.verify(result["path"])["ok"])
        self.assertEqual(os.listdir(self.dest), [os.path.basename(result["path"])])

    def test_recordings_growing_or_vanishing(self) -> None:
        self.recording("gone.wav")
        self.recording("live.wav", data=b"x" * 100_000)
        os.symlink("/etc/passwd", os.path.join(self.rec, "link.wav"))
        real_add = m._add_file

        def add(tar, path, name):
            if name.endswith("gone.wav"):
                os.unlink(path)
            if name.endswith("live.wav"):
                real_read = m._HashingReader.read

                def read(reader, n=-1):
                    with open(path, "ab") as f:
                        f.write(b"more")
                    return real_read(reader, n)

                with mock.patch.object(m._HashingReader, "read", read):
                    return real_add(tar, path, name)
            return real_add(tar, path, name)

        with mock.patch.object(m, "_add_file", add):
            result = m.backup(self.db, dest_dir=self.dest, recordings=self.rec)
        self.assertEqual((result["recordings"], len(result["warnings"])), (1, 3))
        self.assertTrue(m.verify(result["path"])["ok"])

    def test_locked_database_gives_up_without_leftovers(self) -> None:
        blocker = sqlite3.connect(self.db_path)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN EXCLUSIVE")
        with mock.patch.multiple(m, ONLINE_COPY_SEC=0.1, COPY_LIMIT_SEC=0.1):
            with self.assertRaises(m.MaintenanceError):
                m.backup(self.db_path, dest_dir=self.dest)
        self.assertEqual(os.listdir(self.dest), [])

    def test_damaged_source_never_replaces_good_backups(self) -> None:
        with self.db._conn as conn:
            conn.executemany(
                "INSERT INTO forward_presets (label, target_number) VALUES (?, ?)",
                [("x" * 500, f"9{i:04}") for i in range(500)],
            )
        good = m.backup(self.db, dest_dir=self.dest, keep=1)["path"]
        self.db.close()
        with open(self.db_path, "r+b") as f:
            f.seek(os.path.getsize(self.db_path) // 2)
            f.write(b"\xff" * 16384)
        with self.assertRaises(m.MaintenanceError):
            m.backup(self.db_path, dest_dir=self.dest, keep=1)
        self.assertEqual(os.listdir(self.dest), [os.path.basename(good)])

    def test_refusals(self) -> None:
        missing = os.path.join(self.tmp, "nope.db")
        with self.assertRaises(m.MaintenanceError):
            m.backup(missing, dest_dir=self.dest)
        self.assertFalse(os.path.exists(missing))
        with self.assertRaisesRegex(m.MaintenanceError, "inside"):
            m.backup(self.db, os.path.join(self.rec, "x.tar.gz"), recordings=self.rec)
        taken = os.path.join(self.tmp, "taken.tar.gz")
        open(taken, "w").close()
        with self.assertRaisesRegex(m.MaintenanceError, "already exists"):
            m.backup(self.db, taken)
        with mock.patch.object(m.shutil, "disk_usage", return_value=mock.Mock(free=1000)):
            with self.assertRaisesRegex(m.MaintenanceError, "disk space"):
                m.backup(self.db, dest_dir=self.dest)

    def test_keep_removes_only_old_backups(self) -> None:
        os.mkdir(self.dest)
        other = os.path.join(self.dest, "vani-important.tar.gz")
        open(other, "w").close()
        paths = []
        for i in range(3):
            paths.append(m.backup(self.db, dest_dir=self.dest)["path"])
            os.utime(paths[-1], (1000 + i, 1000 + i))
        last = m.backup(self.db, dest_dir=self.dest, keep=2)
        self.assertEqual(last["removed"], paths[:2])
        self.assertEqual(
            set(os.listdir(self.dest)),
            {os.path.basename(p) for p in (other, paths[2], last["path"])},
        )


class RestoreTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.out = os.path.join(self.tmp, "b.tar.gz")

    def snapshot(self) -> dict[str, tuple[bytes, int]]:
        out = {}
        root = os.fsencode(self.rec)
        for folder, _, names in os.walk(root):
            for name in names:
                path = os.path.join(folder, name)
                with open(path, "rb") as f:
                    out[os.path.relpath(path, root)] = (f.read(), int(os.stat(path).st_mtime))
        return out

    def test_backup_change_restore_round_trip(self) -> None:
        self.db._conn.execute("PRAGMA journal_mode = WAL")
        self.db.add_extension("1005", "नेपाल डेस्क", "secret")
        self.recording("2026-W01/2026-01-01/9841-100_a.wav", data=os.urandom(3 * m.MB))
        self.recording("राम_100.wav")
        self.recording(os.fsdecode(b"98\xff-100.wav"))
        self.recording("x" * 180 + ".wav")
        os.chmod(self.rec, 0o750)
        original = self.snapshot()
        made = m.backup(self.db, self.out, recordings=self.rec)
        self.assertEqual(made["recordings"], 4)

        self.db.delete_extension("1005")
        self.db.add_extension("1099", "Later", "pw")
        self.recording("later.wav")
        os.unlink(os.path.join(self.rec, "राम_100.wav"))
        self.recording("2026-W01/2026-01-01/9841-100_a.wav", data=b"overwritten")
        changed = self.snapshot()
        # Leave committed data in the -wal file, as after a crash.
        crash = os.path.join(self.tmp, "crash")
        os.mkdir(crash)
        for side in ("", "-wal"):
            shutil.copy(self.db_path + side, crash)
        self.db.close()
        for side in ("", "-wal"):
            shutil.copy(os.path.join(crash, "vani.db" + side), self.db_path + side)

        result = m.restore(self.out, self.db_path, self.rec)
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(stat.S_IMODE(os.stat(self.rec).st_mode), 0o750)
        with contextlib.closing(Database(self.db_path)) as db:
            self.assertEqual(db.get_extension("1005")["name"], "नेपाल डेस्क")
            self.assertEqual(db.get_extension("1005")["password"], "secret")
            self.assertIsNone(db.get_extension("1099"))

        # What was there before is complete too, including the -wal data.
        old_db = next(p for p in result["previous"] if ".db.before-restore-" in p)
        with contextlib.closing(Database(old_db)) as db:
            self.assertIsNotNone(db.get_extension("1099"))
        self.rec = next(p for p in result["previous"] if "recordings.before-restore-" in p)
        self.assertEqual(self.snapshot(), changed)
        self.assertEqual([n for n in os.listdir(self.tmp) if n.startswith(".vani")], [])

    def test_restore_to_empty_machine(self) -> None:
        self.recording("a.wav")
        m.backup(self.db, self.out, recordings=self.rec)
        new = os.path.join(self.tmp, "new")
        result = m.restore(self.out, os.path.join(new, "vani.db"), os.path.join(new, "rec"))
        self.assertEqual(result["previous"], [])
        self.assertEqual(sorted(os.listdir(new)), ["rec", "vani.db"])

    def test_refuses_while_database_is_in_use(self) -> None:
        m.backup(self.db, self.out)
        with self.assertRaisesRegex(m.MaintenanceError, "in use"):
            m.restore(self.out, self.db_path)

    def test_database_only_backup_leaves_recordings(self) -> None:
        path = self.recording("a.wav")
        m.backup(self.db, self.out)
        self.db.close()
        result = m.restore(self.out, self.db_path, self.rec)
        self.assertTrue(os.path.exists(path))
        self.assertTrue(result["warnings"])

    def test_failed_rename_puts_everything_back(self) -> None:
        self.recording("a.wav")
        m.backup(self.db, self.out, recordings=self.rec)
        self.recording("b.wav")
        self.db.close()
        before = self.snapshot(), sorted(os.listdir(self.tmp))
        real, calls = os.rename, []

        def rename(old, new):
            calls.append(old)
            if len(calls) == 4:
                raise OSError("disk trouble")
            real(old, new)

        with mock.patch.object(m.os, "rename", rename):
            with self.assertRaisesRegex(m.MaintenanceError, "not replaced"):
                m.restore(self.out, self.db_path, self.rec)
        self.assertEqual((self.snapshot(), sorted(os.listdir(self.tmp))), before)

    def rebuild(self, change) -> str:
        """Write a copy of the backup after change(members) edits [(TarInfo, bytes)]."""
        with tarfile.open(self.out) as tar:
            members = [(i, tar.extractfile(i).read()) for i in tar]
        change(members)
        path = os.path.join(self.tmp, "evil.tar.gz")
        with tarfile.open(path, "w:gz") as tar:
            for info, data in members:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return path

    def test_bad_archives_change_nothing(self) -> None:
        self.recording("a.wav")
        m.backup(self.db, self.out, recordings=self.rec)
        self.db.close()

        def add(name: str, kind: bytes = tarfile.REGTYPE, link: str = ""):
            def change(members):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = kind, link
                members.insert(1, (info, b""))
            return change

        def edit(members):
            members[1] = (members[1][0], b"tampered")

        def drop_manifest(members):
            members.pop()

        cases = {
            "parent": add("recordings/../../escaped.wav"),
            "absolute": add(os.path.join(self.tmp, "escaped.wav")),
            "dot": add("recordings/./escaped.wav"),
            "unknown": add("escaped.wav"),
            "symlink": add("recordings/l", tarfile.SYMTYPE, "/etc"),
            "hardlink": add("recordings/l", tarfile.LNKTYPE, "vani.db"),
            "fifo": add("recordings/l", tarfile.FIFOTYPE),
            "directory": add("recordings/l", tarfile.DIRTYPE),
            "duplicate": add("vani.db"),
            "extra": add("recordings/extra.wav"),
            "edited": edit,
            "no manifest": drop_manifest,
        }
        paths: dict[str, str] = {}
        with open(self.out, "rb") as f:
            good = f.read()
        before = self.snapshot()
        with open(self.db_path, "rb") as f:
            db_before = f.read()
        for name, change in cases.items():
            paths[name] = os.path.join(self.tmp, name + ".tar.gz")
            os.rename(self.rebuild(change), paths[name])
        for name, data in {"cut": good[: len(good) // 2], "text": b"hello", "empty": b""}.items():
            paths[name] = os.path.join(self.tmp, name + ".tar.gz")
            with open(paths[name], "wb") as f:
                f.write(data)
        listing = sorted(os.listdir(self.tmp))
        for name, path in paths.items():
            with self.subTest(name):
                self.assertFalse(m.verify(path)["ok"])
                with self.assertRaises(m.MaintenanceError):
                    m.restore(path, self.db_path, self.rec)
                self.assertEqual(self.snapshot(), before)
                with open(self.db_path, "rb") as f:
                    self.assertEqual(f.read(), db_before)
                self.assertEqual(sorted(os.listdir(self.tmp)), listing)
        self.assertTrue(m.verify(self.rebuild(lambda members: None))["ok"])


class RetentionTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.incidents = Incidents(self.db)
        self.old = time.time() - 100 * m.DAY

    def recording(self, name: str, when: float | None = None, data: bytes = b"RIFF") -> str:
        return super().recording(name, self.old if when is None else when, data)

    def incident(self, status: str = "NEW", caller: str = "", call_id: str = "",
                 created: float = 1000) -> None:
        with self.db._conn as conn:
            conn.execute(
                "INSERT INTO incidents (ref, status, caller, call_id, created_at, updated_at) "
                "VALUES (hex(randomblob(8)), ?, ?, ?, ?, ?)",
                (status, caller, call_id, int(created), int(created)),
            )

    def run_it(self, **kw):
        kw.setdefault("days", 30)
        kw.setdefault("dry_run", False)
        return m.retention(self.db, self.rec, **kw)

    def test_off_by_default(self) -> None:
        path = self.recording("a.wav")
        result = m.retention(self.db, self.rec, dry_run=False)
        self.assertFalse(result["enabled"])
        self.assertTrue(os.path.exists(path))

    def test_dry_run_is_default_and_matches_real_run(self) -> None:
        path = self.recording("2026-W01/2026-01-01/9841000001-100_x.wav")
        dry = m.retention(self.db, self.rec, 30)
        self.assertTrue(dry["dry_run"])
        self.assertTrue(os.path.exists(path))
        real = self.run_it()
        self.assertEqual(dry["files"], real["files"])
        self.assertEqual(real["files"], ["2026-W01/2026-01-01/9841000001-100_x.wav"])
        self.assertFalse(os.path.exists(path))

    def test_only_old_recordings_are_deleted(self) -> None:
        recent = self.recording("recent.wav", time.time() - 5 * m.DAY)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(time.time() - 5 * m.DAY))
        misdated = self.recording(f"1-100_{stamp}.wav")
        other = self.recording("notes.txt")
        outside = os.path.join(self.tmp, "outside.wav")
        os.rename(self.recording("tmp.wav"), outside)
        os.symlink(outside, os.path.join(self.rec, "link.wav"))
        self.assertEqual(self.run_it()["files"], [])
        for path in (recent, misdated, other, outside):
            self.assertTrue(os.path.exists(path), path)

    def test_bad_settings_delete_nothing(self) -> None:
        path = self.recording("a.wav")
        for days in (-1, 1.5, True):
            with self.assertRaises(m.MaintenanceError):
                self.run_it(days=days)
        os.environ["VANI_RECORDING_RETENTION_DAYS"] = "30d"
        with self.assertRaises(m.MaintenanceError):
            self.run_it(days=None)
        with self.assertRaises(m.MaintenanceError):
            m.retention(self.db, "/", 30)
        self.assertTrue(os.path.exists(path))

    def test_open_incident_recordings_are_kept(self) -> None:
        cases = {
            "+9779841234567-100_a.wav": {"caller": "9841234567"},
            "014412345-100_a.wav": {"caller": "+977-1-4412345"},
            "9811111111-100_a.wav": {"caller": "९८११११११११"},
            "1003_1004_a.wav": {"caller": "1003"},
            "triage-abc123.wav": {"call_id": "triage-abc123"},
        }
        for status in ("NEW", "ASSIGNED", "DISPATCHED", "ON_SCENE", "SOMETHING_NEW"):
            for name, link in cases.items():
                with self.subTest(status=status, name=name):
                    path = self.recording(name)
                    self.incident(status, **link)
                    result = self.run_it()
                    self.assertEqual((result["files"], result["kept"]["linked"]), ([], 1))
                    with self.db._conn as conn:
                        conn.execute("UPDATE incidents SET status = 'CLOSED'")
                    self.assertEqual(self.run_it()["files"], [name])
                    self.assertFalse(os.path.exists(path))

    def test_incident_without_number_keeps_recordings_near_it(self) -> None:
        self.recording("anonymous-100_a.wav")
        self.recording("anonymous-100_b.wav", self.old - 2 * m.DAY)
        self.incident(caller="anonymous", created=self.old + 600)
        self.assertEqual(self.run_it()["files"], ["anonymous-100_b.wav"])

    def test_caller_found_through_call_log(self) -> None:
        self.recording("9800000001-100_a.wav")
        with self.db._conn as conn:
            conn.execute(
                "INSERT INTO call_logs (call_id, caller, dialed_number, status, started_at) "
                "VALUES ('c-77', '9800000001', '100', 'COMPLETED', 5)"
            )
        self.incident(call_id="c-77")
        self.assertEqual(self.run_it()["files"], [])

    def test_open_triage_and_callbacks_are_kept(self) -> None:
        self.recording("voice.wav")
        self.recording("9822222222-100_a.wav")
        note = self.db.add_triage_note(
            call_id="n1", caller="x", audio_path="/moved/elsewhere/voice.wav"
        )
        with self.db._conn as conn:
            conn.execute(
                "INSERT INTO callbacks (caller, created_at, last_missed_at, updated_at) "
                "VALUES ('9822222222', 5, 5, 5)"
            )
        self.assertEqual(self.run_it()["files"], [])
        self.db.update_triage_status(note["id"], "RESOLVED", "")
        with self.db._conn as conn:
            conn.execute("UPDATE callbacks SET status = 'DONE'")
        self.assertEqual(self.run_it()["files"], ["9822222222-100_a.wav", "voice.wav"])

    def test_incident_opened_during_the_run_is_respected(self) -> None:
        self.recording("a.wav")
        self.recording("b-9833333333.wav")
        real_unlink = os.unlink

        def unlink(path, *args, **kw):
            real_unlink(path, *args, **kw)
            if str(path).endswith("a.wav"):
                self.incident(caller="9833333333")

        with mock.patch.object(m.os, "unlink", unlink):
            result = self.run_it()
        self.assertEqual(result["files"], ["a.wav"])
        self.assertTrue(os.path.exists(os.path.join(self.rec, "b-9833333333.wav")))

    def test_file_open_for_writing_is_kept(self) -> None:
        code = "import sys; f = open(sys.argv[1], 'ab'); print(1, flush=True); input()"
        for same_process in (True, False):
            with self.subTest(same_process=same_process):
                path = self.recording("live.wav")
                if same_process:
                    handle = open(path, "ab")
                    close = handle.close
                else:
                    child = subprocess.Popen(
                        [sys.executable, "-c", code, path],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    )
                    child.stdout.readline()
                    close = lambda: child.communicate(b"\n")
                try:
                    result = self.run_it()
                    self.assertEqual((result["files"], result["kept"]["in_use"]), ([], 1))
                    with mock.patch.object(m._InUse, "_lease", return_value=None):
                        self.assertEqual(self.run_it()["files"], [])
                finally:
                    close()
                self.assertEqual(self.run_it()["files"], ["live.wav"])

    def test_recently_changed_file_is_kept_even_if_name_is_old(self) -> None:
        self.recording("9841-100_20200101-000000.wav", time.time() - 60)
        self.assertEqual(self.run_it(days=1)["files"], [])

    def test_unknown_use_is_kept(self) -> None:
        self.recording("a.wav")
        with mock.patch.object(m._InUse, "check", return_value=None):
            result = self.run_it()
        self.assertEqual((result["files"], result["kept"]["unknown_use"]), ([], 1))

    def test_refuses_when_incidents_cannot_be_read(self) -> None:
        path = self.recording("a.wav")
        with self.assertRaises(m.MaintenanceError):
            m.retention(os.path.join(self.tmp, "wrong.db"), self.rec, 30, dry_run=False)
        self.db._conn.execute("PRAGMA foreign_keys = OFF")
        for sql in ("ALTER TABLE incidents RENAME COLUMN status TO state",
                    "DROP TABLE incidents"):
            with self.db._conn as conn:
                conn.execute(sql)
            with self.assertRaises(m.MaintenanceError):
                self.run_it()
        self.assertTrue(os.path.exists(path))


class HealthTests(Base):
    def setUp(self) -> None:
        super().setUp()
        self.usage = mock.Mock(free=100 * 1024 * m.MB, total=200 * 1024 * m.MB)
        usage = mock.patch.object(m.shutil, "disk_usage", side_effect=lambda _: self.usage)
        usage.start()
        self.addCleanup(usage.stop)

    def test_ok(self) -> None:
        for db in (self.db, self.db_path):
            result = m.health(db, {"recordings": self.rec})
            self.assertEqual(result["status"], "ok", result)
        self.assertNotIn(self.tmp, json.dumps(result))
        self.assertIn("recordings", m.health(self.db, [self.rec])["checks"])

    def test_degraded(self) -> None:
        missing = m.health(self.db, {"recordings": self.rec + "x"})
        self.assertEqual(missing["checks"]["recordings"]["status"], "degraded")
        self.assertEqual(missing["status"], "degraded")
        self.usage.free = 100 * m.MB
        self.assertTrue(m.health(self.db)["checks"]["disk"]["critical"])

    def test_down(self) -> None:
        self.assertEqual(m.health(os.path.join(self.tmp, "none.db"))["status"], "down")
        self.db.close()
        self.assertEqual(m.health(self.db)["status"], "down")

    def test_stuck_lock_does_not_hang(self) -> None:
        ready, done = threading.Event(), threading.Event()

        def hold() -> None:
            with self.db._lock:
                ready.set()
                done.wait(20)

        thread = threading.Thread(target=hold)
        thread.start()
        try:
            ready.wait(5)
            start = time.monotonic()
            self.assertEqual(m.health(self.db)["status"], "down")
            self.assertLess(time.monotonic() - start, 5)
        finally:
            done.set()
            thread.join()

    def test_backup_age(self) -> None:
        def state() -> str:
            return m.health(self.db, backup_dir=self.dest)["checks"]["backup"]["status"]

        self.assertEqual(state(), "degraded")
        path = m.backup(self.db, dest_dir=self.dest)["path"]
        self.assertEqual(state(), "ok")
        os.utime(path, (1000, 1000))
        self.assertEqual(state(), "degraded")


class CommandLineTests(Base):
    def cli(self, *args: str, **env: str) -> tuple[int, str]:
        done = subprocess.run(
            [sys.executable, "-m", "vani.maintenance", *args],
            cwd=ROOT, env={**os.environ, **env}, capture_output=True, text=True, timeout=60,
        )
        self.assertNotIn("Traceback", done.stderr)
        return done.returncode, done.stdout + done.stderr

    def test_deploy_script_commands(self) -> None:
        out = os.path.join(self.tmp, "deploy", "full.tar.gz")
        where = ("--db", self.db_path, "--recordings", self.rec)
        self.recording("a.wav")
        code, text = self.cli("backup", *where, "--out", out)
        self.assertEqual(code, 0, text)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)
        self.assertEqual(self.cli("verify", out)[0], 0)
        self.assertEqual(self.cli("backup", *where, "--out", out)[0], 1)
        self.assertEqual(self.cli("restore", out, *where)[0], 1)  # still in use
        self.db.delete_extension("1001")
        self.db.close()
        os.unlink(os.path.join(self.rec, "a.wav"))
        code, text = self.cli("restore", out, *where)
        self.assertEqual(code, 0, text)
        self.assertEqual(os.listdir(self.rec), ["a.wav"])
        with contextlib.closing(Database(self.db_path)) as db:
            self.assertIsNotNone(db.get_extension("1001"))
        with open(out, "r+b") as f:
            f.seek(os.path.getsize(out) // 2)
            f.write(b"\0" * 50)
        self.assertEqual(self.cli("verify", out)[0], 1)
        self.assertEqual(self.cli("restore", out, *where)[0], 1)
        self.assertEqual(self.cli("verify", out + "none")[0], 1)

    def test_defaults_and_health(self) -> None:
        env = {"VANI_DB_PATH": self.db_path, "VANI_RECORDINGS_DIR": self.rec}
        code, text = self.cli("backup", "--json", **env)
        self.assertEqual(code, 0, text)
        self.assertEqual(os.path.dirname(json.loads(text)["path"]), self.dest)
        code, text = self.cli("health", "--json", **env)
        health = json.loads(text)
        self.assertEqual(code, {"ok": 0, "degraded": 1}[health["status"]])
        self.assertEqual(health["checks"]["database"]["status"], "ok")
        self.assertEqual(health["checks"]["backup"]["status"], "ok")
        self.assertEqual(self.cli("health", "--db", self.db_path + "none", **env)[0], 2)

    def test_retention(self) -> None:
        Incidents(self.db)
        env = {"VANI_DB_PATH": self.db_path, "VANI_RECORDINGS_DIR": self.rec}
        path = self.recording(os.fsdecode(b"98\xff-100.wav"), 1000)
        code, text = self.cli("retention", "--apply", **env)
        self.assertEqual(code, 0)
        self.assertIn("off", text)
        self.assertIn("Would delete", self.cli("retention", "--days", "30", **env)[1])
        self.assertEqual(
            self.cli("retention", "--days", "30", "--apply", "--dry-run", **env)[0], 2
        )
        self.assertTrue(os.path.exists(path))
        self.assertIn("Deleted", self.cli("retention", "--days", "30", "--apply", **env)[1])
        self.assertFalse(os.path.exists(path))


class SystemAnalyticsTests(Base):
    def test_storage_summary_counts_categories(self) -> None:
        self.recording("a.wav", data=b"x" * 1200)
        self.recording("sub/b.wav", data=b"y" * 800)
        os.makedirs(self.dest, exist_ok=True)
        bkp_file = os.path.join(self.dest, "vani-backup-test.tar.gz")
        with open(bkp_file, "wb") as f:
            f.write(b"z" * 500)

        res = m.storage_summary(self.db_path, self.rec, self.dest)
        self.assertGreater(res["disk"]["total_bytes"], 0)
        self.assertEqual(res["categories"]["recordings"]["bytes"], 2000)
        self.assertEqual(res["categories"]["recordings"]["count"], 2)
        self.assertGreater(res["categories"]["database"]["bytes"], 0)
        self.assertEqual(res["categories"]["backups"]["bytes"], 500)
        self.assertEqual(res["categories"]["backups"]["count"], 1)

    def test_network_sampler_parses_proc_net_dev(self) -> None:
        proc = os.path.join(self.tmp, "net_dev")
        with open(proc, "w", encoding="utf-8") as f:
            f.write(
                "Inter-|   Receive                                                |  Transmit\n"
                " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
                "    lo:     100       2    0    0    0     0          0         0      100       2    0    0    0     0       0          0\n"
                "  eth0:    1000      10    0    0    0     0          0         0     2000      20    0    0    0     0       0          0\n"
            )
        sampler = m.NetworkSampler(maxlen=10, proc_path=proc)
        with mock.patch.object(m.time, "time", return_value=1000.0):
            s1 = sampler.sample()
        self.assertTrue(s1["supported"])
        self.assertEqual(s1["rx_total_bytes"], 1000)
        self.assertEqual(s1["tx_total_bytes"], 2000)
        self.assertEqual(len(s1["history"]), 1)

        with open(proc, "w", encoding="utf-8") as f:
            f.write(
                "Inter-|   Receive                                                |  Transmit\n"
                " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
                "    lo:     100       2    0    0    0     0          0         0      100       2    0    0    0     0       0          0\n"
                "  eth0:    3000      15    0    0    0     0          0         0     5000      30    0    0    0     0       0          0\n"
            )
        with mock.patch.object(m.time, "time", return_value=1002.0):
            s2 = sampler.sample()
        self.assertEqual(s2["rx_bps"], 1000.0)
        self.assertEqual(s2["tx_bps"], 1500.0)
        self.assertEqual(len(s2["history"]), 2)

    def test_network_sampler_missing_proc_is_safe(self) -> None:
        sampler = m.NetworkSampler(proc_path=os.path.join(self.tmp, "missing"))
        res = sampler.sample()
        self.assertFalse(res["supported"])
        self.assertEqual(res["history"], [])


if __name__ == "__main__":
    unittest.main()
