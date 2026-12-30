"""Tests for Recordings desk/duration enrichment and Call Log summary + full downloads."""

from __future__ import annotations

import csv
import http.cookiejar
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
import zipfile
from http.server import ThreadingHTTPServer
from unittest import mock

from vani.db import Database
from vani.server import VaniContext, browse_recordings_dir, make_handler
from vani.sip_engine import HuntGroupRouter


def _write_wav(path: str, duration_sec: float = 2.0, rate: int = 8000) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    frames = int(rate * duration_sec)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)


class RecordingsAndCallLogApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "vani.db")
        self.rec_dir = os.path.join(self.tmp.name, "recordings")
        self.ast_dir = os.path.join(self.tmp.name, "asterisk")
        os.makedirs(self.rec_dir, exist_ok=True)
        os.makedirs(self.ast_dir, exist_ok=True)
        self.db = Database(self.db_path)
        self.router = HuntGroupRouter(self.db)
        self.ctx = VaniContext(self.db, self.router, self.ast_dir, admin_user="admin", admin_pass="StrongPass123!")
        self.env_patch = mock.patch.dict(os.environ, {"VANI_RECORDINGS_DIR": self.rec_dir})
        self.env_patch.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.ctx))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/login",
            data=json.dumps({"username": "admin", "password": "StrongPass123!"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with self.opener.open(req, timeout=5) as resp:
            assert resp.status == 200

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.env_patch.stop()
        self.db.close()
        self.tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        url = f"http://127.0.0.1:{self.port}{path}"
        try:
            with self.opener.open(url, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            try:
                return err.code, dict(err.headers), err.read()
            finally:
                err.close()

    def test_browse_recordings_enriches_desk_and_duration(self) -> None:
        wav_path = os.path.join(self.rec_dir, "2026-W52", "2026-12-28", "9841000100-100_20261228-100000_1735360000.1.wav")
        _write_wav(wav_path, duration_sec=3.0)
        self.db.record_completed_call(
            call_id="1735360000.1",
            caller="9841000100",
            dialed_number="100",
            answered_by="1001",
            status="ANSWERED",
            duration_sec=125,
            recording_path=wav_path,
        )
        res = browse_recordings_dir(self.rec_dir, rel_path="2026-W52/2026-12-28", db=self.db)
        self.assertEqual(len(res["files"]), 1)
        f = res["files"][0]
        self.assertEqual(f["answered_by"], "1001")
        self.assertTrue(f["desk_name"].startswith("1001"))
        self.assertEqual(f["duration_sec"], 3.0)

    def test_logs_summary_full_csv_and_recordings_zip(self) -> None:
        # Insert 65 calls (> default UI limit of 50) on 2026-12-28
        base_ts = 1798430000  # inside 2026-12-28 in Asia/Kathmandu (+05:45)
        wav1 = os.path.join(self.rec_dir, "2026-W53", "2026-12-28", "call1.wav")
        _write_wav(wav1, duration_sec=1.5)

        for i in range(65):
            answered = i < 40
            self.db.record_completed_call(
                call_id=f"c-{i}",
                caller=f"9841000{i:03d}",
                dialed_number="100",
                answered_by="1001" if answered else "",
                status="ANSWERED" if answered else "MISSED",
                duration_sec=45 if answered else 0,
                recording_path=wav1 if i == 0 else "",
                started_at=base_ts + i,
            )

        status, _, raw = self._get("/api/logs?limit=50")
        self.assertEqual(status, 200)
        data = json.loads(raw)
        self.assertEqual(len(data["logs"]), 50)
        self.assertEqual(data["summary"]["total"], 65)
        self.assertEqual(data["summary"]["answered"], 40)
        self.assertEqual(data["summary"]["missed"], 25)
        self.assertEqual(data["summary"]["total_duration_sec"], 40 * 45)

        # CSV without limit exports all 65 rows
        status, _, csv_raw = self._get("/api/logs.csv")
        self.assertEqual(status, 200)
        rows = list(csv.reader(io.StringIO(csv_raw.decode("utf-8"))))
        self.assertEqual(len(rows), 66)  # header + 65 rows

        # ZIP downloads recordings for matching filter
        status, _, zip_raw = self._get("/api/logs/recordings.zip")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(zip_raw), "r") as zf:
            self.assertEqual(zf.namelist(), ["call1.wav"])

        # ZIP returns 404 when no recordings match
        status, _, _ = self._get("/api/logs/recordings.zip?status=MISSED")
        self.assertEqual(status, 404)

        # Filter by line and desk
        status, _, raw = self._get("/api/logs?line=100&desk=1001")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["total"], 40)

        status, _, raw = self._get("/api/logs?line=100&desk=1002")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)["summary"]["total"], 0)

    def test_recordings_filters_zip_transcribe_and_status_disk_warning(self) -> None:
        wav1 = os.path.join(self.rec_dir, "2026-W53", "2026-12-28", "9841-100_20261228-100000_1735360001.1.wav")
        wav2 = os.path.join(self.rec_dir, "2026-W53", "2026-12-28", "9842-101_20261228-100100_1735360002.1.wav")
        _write_wav(wav1, duration_sec=2.0)
        _write_wav(wav2, duration_sec=4.0)
        self.db.record_completed_call(
            call_id="1735360001.1", caller="9841", dialed_number="100",
            answered_by="1001", status="ANSWERED", duration_sec=2, recording_path=wav1,
        )
        self.db.record_completed_call(
            call_id="1735360002.1", caller="9842", dialed_number="101",
            answered_by="1002", status="ANSWERED", duration_sec=4, recording_path=wav2,
        )

        # Browse filtered by desk & line
        status, _, raw = self._get("/api/recordings/browse?desk=1001&line=100")
        self.assertEqual(status, 200)
        files = json.loads(raw)["files"]
        self.assertEqual([f["answered_by"] for f in files], ["1001"])

        # Recordings folder ZIP
        status, _, zip_raw = self._get("/api/recordings/zip?path=2026-W53/2026-12-28&desk=1002")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(zip_raw), "r") as zf:
            self.assertEqual(zf.namelist(), ["9842-101_20261228-100100_1735360002.1.wav"])

        # On-demand transcribe endpoint
        rel = "2026-W53/2026-12-28/9841-100_20261228-100000_1735360001.1.wav"
        fake_res = {"transcript_ne": "नमस्ते", "transcript_en": "Hello", "summary": "Test", "category": "GENERAL", "urgency_level": "LOW"}
        with mock.patch("vani.server.transcribe_and_triage", return_value=fake_res):
            req = urllib.request.Request(
                f"http://127.0.0.1:{self.port}/api/recordings/transcribe",
                data=json.dumps({"path": rel}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["transcript_ne"], "नमस्ते")

        # /api/status includes today_report and disk_warning when threshold is met
        with mock.patch.dict(os.environ, {"VANI_DISK_WARN_PCT": "0"}):
            status, _, raw = self._get("/api/status")
            self.assertEqual(status, 200)
            st = json.loads(raw)
            self.assertIn("today_report", st)
            self.assertIsNotNone(st["disk_warning"])


if __name__ == "__main__":
    unittest.main()
