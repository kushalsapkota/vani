"""Tests for vani.recordings: listing, streaming, organizing, look-up and trash."""

from __future__ import annotations

import io
import os
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import wave
from unittest import mock
from urllib.parse import urlparse

from vani import recordings
from vani.db import Database
from vani.recordings import (
    RecordingArchive, RecordingError, content_disposition, normalize_number, parse_query, parse_range,
)

OLD = 2 * 86400


def wav_bytes(seconds: float = 1.0, rate: int = 8000) -> bytes:
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(range(256)) * int(rate * seconds * 2 // 256))
    return out.getvalue()


class ArchiveCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = os.path.realpath(self.tmp.name)
        self.root = os.path.join(self.base, "rec")
        os.mkdir(self.root)
        self.db = Database(os.path.join(self.base, "vani.db"))
        self.addCleanup(self.db.close)
        self.audits: list[tuple] = []
        self.archive = self.new_archive()

    def new_archive(self) -> RecordingArchive:
        return RecordingArchive(self.root, self.db, lambda *a: self.audits.append(a))

    def put(self, rel: str, data: bytes | None = None, age: float = OLD) -> str:
        full = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(wav_bytes() if data is None else data)
        os.utime(full, (time.time() - age,) * 2)
        self.archive._forget()
        return full

    def note(self, audio_path: str, caller: str = "9841000100", call_id: str = "c1", status: str = "RESOLVED") -> None:
        with self.db._lock:
            self.db._conn.execute(
                "INSERT INTO triage_notes (call_id, caller, audio_path, status, created_at) VALUES (?,?,?,?,1)",
                (call_id, caller, audio_path, status),
            )
            self.db._conn.commit()

    def note_paths(self) -> list[str]:
        return [r[0] for r in self.db._conn.execute("SELECT audio_path FROM triage_notes ORDER BY id")]

    def names(self, result: dict) -> list[str]:
        return [f["path"] for f in result.get("files", result.get("recordings"))]

    def body(self, path: str, *args, **kw) -> tuple[int, dict, bytes]:
        with self.archive.open_stream(path, *args, **kw) as s:
            out = io.BytesIO()
            self.assertTrue(s.write_to(out))
            self.assertEqual(int(dict(s.headers)["Content-Length"]), len(out.getvalue()))
            return s.status, dict(s.headers), out.getvalue()

    def assertStatus(self, status: int, fn, *args, **kw) -> None:
        with self.assertRaises(RecordingError) as cm:
            fn(*args, **kw)
        self.assertEqual(cm.exception.status, status, cm.exception)


class PathTests(ArchiveCase):
    def test_nothing_outside_the_archive_is_reachable(self) -> None:
        secret = os.path.join(self.base, "secret.wav")
        with open(secret, "wb") as f:
            f.write(wav_bytes())
        os.utime(secret, (1, 1))
        os.mkdir(os.path.join(self.base, "rec-private"))
        with open(os.path.join(self.base, "rec-private", "x.wav"), "wb") as f:
            f.write(wav_bytes())
        os.symlink(secret, os.path.join(self.root, "link.wav"))
        os.symlink(self.base, os.path.join(self.root, "up"))
        os.mkfifo(os.path.join(self.root, "pipe.wav"))
        self.put("notes.txt", b"x")
        for path in ("", "/", ".", "..", "../secret.wav", "a/../../secret.wav", secret, "link.wav",
                     "up/secret.wav", "pipe.wav", "notes.txt", "a\0.wav", "../rec-private/x.wav", ".trash/x.wav"):
            with self.subTest(path=path):
                self.assertStatus(404, self.archive.open_stream, path)
                self.assertStatus(404, self.archive.delete, path)
        for path in ("..", "../rec-private", "up", self.base):
            listing = self.archive.browse(path)
            self.assertEqual((listing["files"], listing["folders"]), ([], []), path)
        self.assertEqual(self.archive.browse()["files"], [])
        self.archive.organize()
        self.assertTrue(os.path.exists(secret))

    def test_symlinked_root_works(self) -> None:
        self.put("a.wav")
        os.symlink(self.root, os.path.join(self.base, "alias"))
        archive = RecordingArchive(os.path.join(self.base, "alias"), self.db)
        self.assertEqual(self.names(archive.browse()), ["a.wav"])
        self.assertEqual(archive.to_rel(os.path.join(self.root, "a.wav")), "a.wav")

    def test_to_rel(self) -> None:
        self.assertEqual(self.archive.to_rel(os.path.join(self.root, "d/a.wav")), "d/a.wav")
        for bad in ("", "/etc/passwd", self.root, self.root + "-private/x.wav", self.root + "/../x.wav", "../x"):
            self.assertIsNone(self.archive.to_rel(bad), bad)

    def test_undecodable_and_hostile_names(self) -> None:
        odd = os.fsdecode(b"98\xff_100.wav")
        for name in (odd, "९८४१_100.wav", "zz');x=1;('.wav", 'a"; filename=x.exe\r\nX-Evil: 1.wav'):
            self.put(name)
        items = self.archive.browse()["files"]
        self.assertEqual(len(items), 4)
        for item in items:
            item["path"].encode("utf-8")
            path = parse_query(urlparse(item["url"]).query)["path"]
            status, headers, _ = self.body(path, download=True)
            self.assertEqual(status, 200)
            headers["Content-Disposition"].encode("latin-1")
            self.assertNotRegex(headers["Content-Disposition"], r"[\r\n]")
            self.assertEqual(headers["Content-Disposition"].count('"'), 2)
        # The dashboard sends the display form back when deleting.
        self.archive.delete(recordings.display(odd))
        self.assertFalse(os.path.exists(os.path.join(self.root, odd)))


class ListingTests(ArchiveCase):
    def test_metadata_and_shapes(self) -> None:
        self.put("2026-W52/2026-12-24/+9779841000100-100_20261224-101112_1766500000.12.wav", wav_bytes(2))
        listing = self.archive.browse("2026-W52/2026-12-24")
        self.assertEqual([c["path"] for c in listing["breadcrumbs"]], ["2026-W52", "2026-W52/2026-12-24"])
        item = listing["files"][0]
        self.assertEqual(
            (item["caller"], item["dialed_number"], item["call_id"], item["kind"], item["date"]),
            ("+9779841000100", "100", "1766500000.12", "call", "2026-12-24"),
        )
        self.assertAlmostEqual(item["duration_sec"], 2.0, places=1)
        self.assertTrue(item["playable"])
        self.assertEqual(time.strftime("%H:%M:%S", time.localtime(item["started_at"])), "10:11:12")
        top = self.archive.browse()
        self.assertEqual([(f["name"], f["item_count"]) for f in top["folders"]], [("2026-W52", 1)])
        self.assertEqual(self.archive.list(date="2026-W52")["total"], 1)

    def test_day_view_joins_every_folder_of_that_day(self) -> None:
        self.put("2026-12-19/a.wav")
        self.put("2026-W51/2026-12-19/b.wav")
        self.put("plain.wav")
        top = self.archive.browse(mode="daily")
        self.assertEqual([(f["path"], f["item_count"]) for f in top["folders"]], [("2026-12-19", 2)])
        self.assertEqual(self.names(top), ["plain.wav"])
        self.assertEqual(self.archive.browse("2026-12-19", mode="daily")["total"], 2)

    def test_pages_cover_everything_once_while_calls_arrive(self) -> None:
        for i in range(25):
            self.put(f"f{i:02d}.wav", age=OLD + i // 3)
        seen, cursor = [], ""
        while cursor is not None:
            page = self.archive.browse(limit=10, cursor=cursor)
            seen += self.names(page)
            cursor = page["next_cursor"]
            self.put(f"new{len(seen)}.wav", age=100)
        self.assertEqual(sorted(seen), [f"f{i:02d}.wav" for i in range(25)])
        self.assertStatus(400, self.archive.browse, cursor="%%%")
        self.assertStatus(400, self.archive.browse, limit="many")
        self.assertStatus(400, self.archive.browse, date_from="yesterday")

    def test_search_terms_dates_and_database_callers(self) -> None:
        self.put("2026-W51/2026-12-19/9841000100-100_20261219-194613.wav")
        self.put("2026-W51/2026-12-20/9841000100-102_20261220-194613.wav")
        linked = self.put("triage-0123456789.wav")
        self.note(linked, caller="+977-9841000100", call_id="triage-0123456789")
        self.assertEqual(self.archive.browse(q="9841000100")["total"], 3)
        self.assertEqual(self.archive.browse(q="9841 -102_")["total"], 1)
        self.assertEqual(self.archive.browse(q="98410", date_to="2026-12-19")["total"], 1)
        self.assertEqual(self.archive.browse(q="%")["total"], 0)
        item = self.archive.browse()["files"][0]
        self.assertEqual((item["caller"], item["call_id"]), ("+977-9841000100", "triage-0123456789"))

    def test_index_notices_every_change(self) -> None:
        path = self.put("d/a.wav", wav_bytes(1))
        self.assertEqual(self.archive.browse("d")["total"], 1)
        with open(path, "ab") as f:
            f.write(b"\0" * 1000)
        self.assertEqual(self.archive.browse("d")["files"][0]["size_bytes"], os.path.getsize(path))
        self.put("d/b.wav")
        self.assertEqual(self.archive.browse("d")["total"], 2)
        os.remove(path)
        # Even inside the refresh interval a vanished file is not offered.
        self.assertEqual(self.names(self.archive.browse("d")), ["d/b.wav"])
        self.archive._forget()
        self.assertEqual(self.archive.browse("d")["total"], 1)

    def test_listing_survives_files_appearing_and_vanishing(self) -> None:
        stop, errors = threading.Event(), []

        def churn() -> None:
            n = 0
            while not stop.is_set():
                path = os.path.join(self.root, f"t{n % 20}.wav")
                with open(path, "wb") as f:
                    f.write(b"RIFF")
                os.remove(path)
                n += 1

        def read() -> None:
            try:
                for _ in range(150):
                    self.archive._forget()
                    self.archive.browse()
                    self.archive.list(q="t")
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        churner = threading.Thread(target=churn)
        readers = [threading.Thread(target=read) for _ in range(4)]
        churner.start()
        [t.start() for t in readers]
        [t.join() for t in readers]
        stop.set()
        churner.join()
        self.assertEqual(errors, [])

    def test_missing_directory_is_an_empty_archive(self) -> None:
        archive = RecordingArchive(os.path.join(self.base, "nope"), self.db)
        self.assertEqual(archive.browse()["files"], [])
        self.assertEqual(archive.organize()["moved"], 0)


class StreamTests(ArchiveCase):
    def test_parse_range(self) -> None:
        for header, want in {
            None: None, "": None, "bytes=0-": (0, 99), "bytes=0-0": (0, 0), "bytes=90-500": (90, 99),
            "bytes=-10": (90, 99), "bytes=-500": (0, 99), "bytes=5-2": None, "bytes=-": None,
            "bytes=0-1,5-6": None, "items=0-1": None, "bytes=a-b": None, "bytes=" + "9" * 5000 + "-": None,
        }.items():
            self.assertEqual(parse_range(header, 100), want, header)
        for header in ("bytes=100-", "bytes=-0"):
            self.assertStatus(416, parse_range, header, 100)
        self.assertStatus(416, parse_range, "bytes=0-", 0)

    def test_ranges_return_exact_bytes(self) -> None:
        data = wav_bytes(20)
        self.assertGreater(len(data), 3 * recordings.CHUNK_SIZE)
        self.put("a.wav", data)
        status, headers, body = self.body("a.wav")
        self.assertEqual((status, body), (200, data))
        for start, end in ((0, 0), (10, 70000), (len(data) - 5, len(data) - 1)):
            status, headers, body = self.body("a.wav", f"bytes={start}-{end}")
            self.assertEqual((status, body), (206, data[start : end + 1]))
            self.assertEqual(headers["Content-Range"], f"bytes {start}-{end}/{len(data)}")
        status, headers, body = self.body("a.wav", "bytes=99999999-")
        self.assertEqual((status, body, headers["Content-Range"]), (416, b"", f"bytes */{len(data)}"))
        self.assertEqual(self.body("a.wav", "bytes=0-1", headers["ETag"])[0], 206)
        self.assertEqual(self.body("a.wav", "bytes=0-1", '"other"')[0], 200)

    def test_wav16_is_served_as_wav(self) -> None:
        self.put("triage-1766500000.5.wav16", wav_bytes(1, 16000))
        _, headers, body = self.body("triage-1766500000.5.wav16", download=True)
        self.assertEqual(headers["Content-Type"], "audio/wav")
        self.assertIn('filename="triage-1766500000.5.wav"', headers["Content-Disposition"])
        with wave.open(io.BytesIO(body)) as w:
            self.assertEqual(w.getframerate(), 16000)

    def test_unfinished_header_is_corrected(self) -> None:
        good = wav_bytes(3, 16000)
        broken = good[:4] + struct.pack("<I", 0) + good[8:40] + struct.pack("<I", 0) + good[44:]
        self.put("cut.wav16", broken + b"\x01")  # half a sample at the end
        item = self.archive.browse()["files"][0]
        self.assertAlmostEqual(item["duration_sec"], 3.0, places=1)
        _, _, body = self.body("cut.wav16")
        self.assertEqual(body, good)
        for start, end in ((0, 20), (30, 60), (44, 50), (100, 5000)):
            self.assertEqual(self.body("cut.wav16", f"bytes={start}-{end}")[2], good[start : end + 1])

    def test_unplayable_files_are_labelled(self) -> None:
        self.put("empty.wav", b"")
        self.put("junk.wav", b"not audio at all")
        self.put("header.wav", wav_bytes(0))
        gsm = b"RIFF\0\0\0\0WAVEfmt " + struct.pack("<IHHIIHHHH", 20, 49, 1, 8000, 1625, 65, 0, 2, 320)
        self.put("gsm.wav", gsm + b"data" + struct.pack("<I", 65) + b"\0" * 65)
        for item in self.archive.browse()["files"]:
            self.assertFalse(item["playable"], item["name"])
            self.body(item["path"])

    def test_client_leaving_and_file_shrinking(self) -> None:
        path = self.put("a.wav", wav_bytes(30))
        gone = mock.Mock()
        gone.write.side_effect = BrokenPipeError
        with self.archive.open_stream("a.wav") as s:
            self.assertFalse(s.write_to(gone))
        with self.archive.open_stream("a.wav") as s:
            os.truncate(path, 100)
            self.assertFalse(s.write_to(io.BytesIO()))

    def test_content_disposition(self) -> None:
        self.assertEqual(content_disposition("a.wav"), "attachment; filename=\"a.wav\"; filename*=UTF-8''a.wav")


class OrganizeTests(ArchiveCase):
    def test_files_go_to_the_day_of_the_call_and_links_follow(self) -> None:
        a = self.put("9841-100_20261219-235959.wav")
        self.put("9841-101_20261219-120000.wav")
        self.note(a)
        self.note("9841-101_20261219-120000.wav")
        with self.db._lock:
            columns = [r[1] for r in self.db._conn.execute("PRAGMA table_info(call_logs)")]
            if "recording_path" not in columns:
                self.db._conn.execute("ALTER TABLE call_logs ADD COLUMN recording_path TEXT DEFAULT ''")
            self.db._conn.execute(
                "INSERT INTO call_logs (call_id, caller, dialed_number, status, started_at, recording_path) "
                "VALUES ('c1','9841','100','ANSWERED',1,?)", (a,))
            self.db._conn.commit()
        result = self.archive.organize("op", "1.2.3.4")
        self.assertEqual((result["moved"], result["links_updated"], result["failed"]), (2, 3, 0))
        want = "2026-W51/2026-12-19/9841-100_20261219-235959.wav"
        self.assertEqual(
            self.note_paths(),
            [os.path.join(self.root, want), "2026-W51/2026-12-19/9841-101_20261219-120000.wav"],
        )
        self.assertTrue(os.path.exists(os.path.join(self.root, want)))
        self.assertEqual(self.audits[0][:2], ("op", "recording.organize"))
        self.assertEqual(self.archive.organize()["moved"], 0)

    def test_new_year_week_folder_is_corrected(self) -> None:
        self.put("2027-W53/2027-01-01/9841-100_20270101-000500.wav")
        self.archive.organize()
        self.assertTrue(os.path.exists(os.path.join(self.root, "2026-W53/2027-01-01/9841-100_20270101-000500.wav")))

    def test_active_recordings_stay(self) -> None:
        self.put("fresh.wav", age=30)
        self.put("triage-1766500000.5.wav16", age=1800)
        held = self.put("held.wav")
        with open(held, "ab"):  # a call on hold: open for writing but not changed for days
            result = self.archive.organize()
            self.assertEqual((result["moved"], result["skipped_active"]), (0, 3))
            self.assertStatus(409, self.archive.delete, "held.wav")
        self.assertEqual(self.archive.organize()["moved"], 1)

    def test_writer_in_another_process_is_seen_and_not_disturbed(self) -> None:
        path = self.put("other.wav")
        code = "import sys;f=open(sys.argv[1],'ab');print('ok',flush=True);sys.stdin.read()"
        child = subprocess.Popen([sys.executable, "-c", code, path], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            child.stdout.readline()
            self.assertEqual(self.archive.organize()["skipped_active"], 1)
            self.assertIsNone(child.poll())
        finally:
            child.communicate()

    def test_same_names_never_overwrite(self) -> None:
        name = "9841-100_20261219-120000.wav"
        for i, folder in enumerate(("", "a/", "b/", "c/")):
            self.put(folder + name, bytes([i]) * 10)
        for hard_links in (True, False):
            with self.subTest(hard_links=hard_links):
                link = os.link if hard_links else mock.Mock(side_effect=PermissionError(1, "no links"))
                with mock.patch("os.link", link):
                    self.archive.organize()
                contents = set()
                day = os.path.join(self.root, "2026-W51/2026-12-19")
                for file_name in os.listdir(day):
                    with open(os.path.join(day, file_name), "rb") as f:
                        contents.add(f.read(1))
                self.assertEqual(len(contents), 4 if hard_links else 7)
                for i, folder in enumerate(("a/", "b/", "c/")):
                    self.put(folder + name, bytes([10 + i]) * 10)

    def test_database_failure_puts_the_file_back(self) -> None:
        import sqlite3
        path = self.put("9841-100_20261219-120000.wav")
        self.note(path)
        with mock.patch.object(self.archive, "_update_links", side_effect=sqlite3.OperationalError("locked")):
            result = self.archive.organize()
        self.assertEqual((result["moved"], result["failed"]), (0, 1))
        self.assertTrue(os.path.exists(path))

    def test_folder_prepared_for_a_starting_call_is_kept(self) -> None:
        today = time.strftime("%Y-%m-%d")
        os.makedirs(os.path.join(self.root, "x", "y"))
        self.put(f"{today}/note.wav")
        self.put("x/y/9841-100_20261219-120000.wav")
        os.makedirs(os.path.join(self.root, "2026-W01"))
        self.archive.organize()
        self.assertTrue(os.path.isdir(os.path.join(self.root, today)))
        self.assertFalse(os.path.exists(os.path.join(self.root, "x")))

    def test_concurrent_organize(self) -> None:
        for i in range(200):
            self.put(f"9841-100_20261219-12{i // 60:02d}{i % 60:02d}.wav", b"x")
        results, refused = [], []

        def run() -> None:
            try:
                results.append(self.new_archive().organize())
            except RecordingError as exc:
                refused.append(exc.status)

        threads = [threading.Thread(target=run) for _ in range(3)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sum(r["moved"] for r in results), 200)
        self.assertEqual(len(os.listdir(os.path.join(self.root, "2026-W51/2026-12-19"))), 200)
        with self.archive._organizing:
            self.assertStatus(409, self.archive.organize)


class LookupTests(ArchiveCase):
    def test_normalize_number(self) -> None:
        for text in ("9841000100", "+977 984-1000100", "009779841000100", "09841000100"):
            self.assertEqual(normalize_number(text), "9841000100")
        self.assertEqual(normalize_number("+97714412345"), normalize_number("014412345"))
        self.assertEqual((normalize_number("1001"), normalize_number("anonymous")), ("1001", ""))

    def test_for_caller(self) -> None:
        self.put("9841000100-100_20261219-120000.wav")
        self.put("+9779841000100-102_20261220-120000.wav")
        self.put("19841000100-100_20261219-120000.wav")
        self.put("anonymous-100_20261219-120000.wav")
        self.note(self.put("triage-0123456789.wav"), caller="+977 9841000100")
        self.assertEqual(len(self.archive.for_caller("09841000100")), 3)
        self.assertEqual(self.archive.for_caller("anonymous"), [])
        self.assertEqual(self.archive.for_caller("%"), [])

    def test_for_call(self) -> None:
        self.put("9841-100_20261219-120000_1766500000.7.wav")
        found = self.archive.for_call("1766500000.7")["recordings"]
        self.assertEqual([f["match"] for f in found], ["call_id"])
        started = int(time.mktime(time.strptime("20261219-130000", "%Y%m%d-%H%M%S")))
        self.put("9841-100_20261219-130000.wav")
        self.put("9841-101_20261219-130000.wav")
        with self.db._lock:
            self.db._conn.execute(
                "INSERT INTO call_logs (call_id, caller, dialed_number, status, started_at, ended_at, duration_sec) "
                "VALUES ('old','9841','100','ANSWERED',?,?,600)", (started + 600, started + 600))
            self.db._conn.commit()
        found = self.archive.for_call("old")["recordings"]
        self.assertEqual([(f["name"], f["match"]) for f in found], [("9841-100_20261219-130000.wav", "probable")])
        self.assertEqual(self.archive.for_call("nothing"), {"recordings": [], "missing": []})

    def test_stale_link_and_deleted_link(self) -> None:
        self.put("2026-W51/2026-12-19/triage-0123456789.wav")
        self.note(os.path.join(self.root, "triage-0123456789.wav"), call_id="moved")
        self.assertEqual(self.archive.for_call("moved")["recordings"][0]["match"], "linked")
        gone = self.put("9841-100_20261219-120000.wav")
        self.note(gone, call_id="gone")
        trash_id = self.archive.delete("9841-100_20261219-120000.wav")["trash_id"]
        self.assertEqual(
            self.archive.for_call("gone")["missing"],
            [{"path": "9841-100_20261219-120000.wav", "trash_id": trash_id}],
        )


class TrashTests(ArchiveCase):
    def test_delete_restore_round_trip(self) -> None:
        data = wav_bytes(2)
        path = self.put("2026-W51/2026-12-19/a.wav", data)
        result = self.archive.delete("2026-W51/2026-12-19/a.wav", "admin", "1.2.3.4", "duplicate")
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.archive.browse()["folders"], [])
        self.assertEqual(self.archive.browse(q="a.wav")["total"], 0)
        self.assertStatus(404, self.archive.delete, "2026-W51/2026-12-19/a.wav")
        listing = self.archive.list_trash()
        self.assertEqual((listing["items"][0]["deleted_by"], listing["items"][0]["reason"]), ("admin", "duplicate"))
        self.assertEqual(listing["total_bytes"], len(data))
        self.put("2026-W51/2026-12-19/a.wav", b"newer")
        restored = self.archive.restore(result["trash_id"], "admin", "1.2.3.4")
        self.assertEqual(restored["path"], "2026-W51/2026-12-19/a_1.wav")
        with open(path, "rb") as f:
            self.assertEqual(f.read(), b"newer")
        self.assertEqual(self.body(restored["path"])[2], data)
        self.assertStatus(404, self.archive.restore, result["trash_id"])
        self.assertEqual([a[1] for a in self.audits], ["recording.delete", "recording.restore"])

    def test_refusals(self) -> None:
        self.put("fresh.wav", age=5)
        self.assertStatus(409, self.archive.delete, "fresh.wav")
        path = self.put("triage-0123456789.wav")
        self.note(path, status="WAITING")
        self.assertStatus(409, self.archive.delete, "triage-0123456789.wav")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(self.audits, [])

    def test_no_audit_no_delete(self) -> None:
        path = self.put("a.wav")
        # Auth.audit returns False instead of raising when the entry cannot be stored.
        for audit in (mock.Mock(side_effect=RuntimeError), mock.Mock(return_value=False)):
            archive = RecordingArchive(self.root, self.db, audit)
            self.assertStatus(503, archive.delete, "a.wav")
            self.assertTrue(os.path.exists(path))
            self.assertEqual(archive.list_trash()["items"], [])

    def test_failed_move_is_recorded(self) -> None:
        path = self.put("a.wav")
        with mock.patch.object(self.archive, "_move", side_effect=OSError(28, "disk full")):
            self.assertStatus(503, self.archive.delete, "a.wav")
        self.assertTrue(os.path.exists(path))
        self.assertEqual([a[1] for a in self.audits], ["recording.delete", "recording.delete_failed"])

    def test_database_failure_is_a_503(self) -> None:
        self.put("a.wav")
        other = Database(os.path.join(self.base, "other.db"))
        archive = RecordingArchive(self.root, other)
        other.close()
        for call in (lambda: archive.delete("a.wav"), lambda: archive.for_call("x"), archive.organize,
                     archive.list_trash, lambda: archive.restore(1), lambda: archive.purge_trash(1)):
            self.assertStatus(503, call)
        self.assertEqual(archive.browse(q="a.wav")["total"], 1)  # listening still works
        self.assertEqual(self.names(archive.browse()), ["a.wav"])

    def test_interrupted_delete_is_settled_at_start(self) -> None:
        self.put("a.wav")
        with mock.patch.object(self.archive, "_set_trash_state"):  # crash after the move
            trash_id = self.archive.delete("a.wav")["trash_id"]
        self.assertEqual(self.archive.list_trash()["items"], [])
        archive = self.new_archive()
        self.assertEqual(archive.list_trash()["items"][0]["id"], trash_id)
        archive.restore(trash_id)
        self.assertTrue(os.path.exists(os.path.join(self.root, "a.wav")))

    def test_trash_swapped_for_a_symlink_is_refused(self) -> None:
        path = self.put("a.wav")
        outside = os.path.join(self.base, "outside")
        os.mkdir(outside)
        os.symlink(outside, os.path.join(self.root, ".trash"))
        self.assertStatus(503, self.archive.delete, "a.wav")
        self.assertTrue(os.path.exists(path))
        self.assertEqual(os.listdir(outside), [])

    def test_purge(self) -> None:
        self.put("a.wav", b"12345")
        self.put("b.wav")
        first = self.archive.delete("a.wav")["trash_id"]
        self.archive.delete("b.wav")
        with self.db.transaction() as conn:
            conn.execute("UPDATE recording_trash SET deleted_at = 1 WHERE id = ?", (first,))
        self.assertStatus(400, self.archive.purge_trash, 0)
        self.assertEqual(self.archive.purge_trash(30)["count"], 1)
        self.assertEqual(len(self.archive.list_trash()["items"]), 2)
        done = self.archive.purge_trash(30, "admin", dry_run=False)
        self.assertEqual((done["count"], done["bytes"], done["failed"]), (1, 5, 0))
        self.assertEqual([i["path"] for i in self.archive.list_trash()["items"]], ["b.wav"])
        self.assertStatus(404, self.archive.restore, first)

    def test_restore_of_a_file_removed_from_the_trash(self) -> None:
        self.put("a.wav")
        trash_id = self.archive.delete("a.wav")["trash_id"]
        os.remove(os.path.join(self.root, ".trash", f"{trash_id:06d}", "a.wav"))
        self.assertStatus(404, self.archive.restore, trash_id)
        self.assertEqual(self.archive.list_trash()["items"], [])
        self.assertEqual([a[1] for a in self.audits], ["recording.delete"])

    def test_organize_ignores_trash(self) -> None:
        self.put("a.wav")
        self.archive.delete("a.wav")
        self.assertEqual(self.archive.organize()["moved"], 0)
        self.assertEqual(len(self.archive.list_trash()["items"]), 1)


if __name__ == "__main__":
    unittest.main()
