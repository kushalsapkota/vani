"""Tests for vani.incidents: python3 -m unittest tests.test_incidents"""

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vani.db import Database  # noqa: E402
from vani.incidents import (  # noqa: E402
    STATUSES,
    TRANSITIONS,
    ConflictError,
    IncidentError,
    Incidents,
    NotFoundError,
    number_key,
)


class Clock:
    def __init__(self, now=1_790_000_000):
        self.now = now

    def __call__(self):
        return self.now


def race(workers):
    """Start all callables together; return [(result, error)] in the given order."""
    barrier = threading.Barrier(len(workers))
    out = [None] * len(workers)

    def run(index, work):
        barrier.wait(10)
        try:
            out[index] = (work(), None)
        except Exception as exc:  # noqa: BLE001 - the test inspects it
            out[index] = (None, exc)

    threads = [threading.Thread(target=run, args=(i, w)) for i, w in enumerate(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    if any(t.is_alive() for t in threads):
        raise AssertionError("deadlock")
    return out


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="vani-incidents-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "t.db")
        self.db = Database(self.path)
        self.addCleanup(self.db.close)
        self.clock = Clock()
        self.inc = Incidents(self.db, clock=self.clock)

    def second_process(self):
        """A separate connection with its own lock, like another server process."""
        db = Database(self.path)
        self.addCleanup(db.close)
        return Incidents(db, clock=self.clock)

    def conflict(self, code, func, *args, **kwargs):
        with self.assertRaises(ConflictError) as ctx:
            func(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code)
        self.assertEqual(ctx.exception.status, 409)
        self.assertIsNotNone(ctx.exception.current)
        return ctx.exception


class NumberKeyTests(unittest.TestCase):
    def test_same_person(self):
        for text in (
            "9841234567", "09841234567", "+9779841234567", "009779841234567", "+977-984 123-4567",
            "sip:9841234567@10.0.0.1", '"Ram" <sip:+9779841234567@x;user=phone>', "tel:+9779841234567",
            "९८४१२३४५६७",
        ):
            self.assertEqual(number_key(text), "9841234567", text)
        self.assertEqual(number_key("01-4412345"), number_key("+977 1 4412345"))

    def test_short_and_hidden(self):
        self.assertEqual(number_key("1001"), "1001")
        self.assertEqual(number_key("1001-web"), "1001")
        for text in (None, "", "Unknown", "anonymous", "sip:anonymous@anonymous.invalid"):
            self.assertEqual(number_key(text), "", text)
        self.assertNotEqual(number_key("9841234567"), number_key("9841234568"))


class IncidentTests(Base):
    def make(self, **data):
        return self.inc.create({"caller": "9841234567", "service": "100", **data}, "asha")

    def test_create_and_get(self):
        i = self.make(call_id="c1", category="fire", priority="high", location="भक्तपुर", summary="घर\nआगो", note="hi")
        self.assertRegex(i["ref"], r"^\d{4}-000001$")
        self.assertEqual(
            (i["status"], i["version"], i["category"], i["priority"], i["closed_at"], i["created_by"]),
            ("NEW", 1, "FIRE", "HIGH", None, "asha"),
        )
        self.assertEqual([e["kind"] for e in i["timeline"]], ["CREATED", "NOTE"])
        self.assertEqual(self.inc.get(str(i["id"])), i)
        self.assertNotIn("caller_key", i)
        self.assertEqual(self.make(assigned_to="bina")["status"], "ASSIGNED")

    def test_ref_restarts_with_nepal_year(self):
        self.clock.now = 1798740899  # 2026-12-31 23:59:59 in Kathmandu
        self.assertEqual(self.make()["ref"], "2026-000001")
        self.clock.now += 1
        self.assertEqual(self.make()["ref"], "2027-000001")
        self.assertEqual(self.make()["ref"], "2027-000002")

    def test_invalid_input(self):
        for bad in (
            {"priority": "URGENT"}, {"service": "1;0"}, {"location": "x\x00y"}, {"unit": "a\nb"},
            {"summary": "x" * 4001}, {"location": ["x"]}, {"status": "CLOSED"}, {"location": "\ud800"},
        ):
            with self.assertRaises(IncidentError, msg=str(bad)) as ctx:
                self.make(**bad)
            self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(self.inc.list(), [])
        for bad_id in (99, "abc", None, True, 0, -1, 2**70):
            with self.assertRaises(NotFoundError):
                self.inc.get(bad_id)

    def test_one_incident_per_call(self):
        first = self.make(call_id="c1")
        err = self.conflict("duplicate_call", self.make, call_id="c1")
        self.assertEqual(err.current["id"], first["id"])
        self.assertEqual(err.payload()["current"]["ref"], first["ref"])
        second = self.inc.create({"call_id": "c1"}, "asha", allow_duplicate=True)
        self.assertNotEqual(second["id"], first["id"])

    def test_update_and_stale_version(self):
        i = self.make()
        self.clock.now += 5
        u = self.inc.update(i["id"], {"location": "Thamel", "version": 1}, 1, {"username": "bina"})
        self.assertEqual((u["version"], u["location"], u["updated_at"]), (2, "Thamel", self.clock.now))
        self.assertEqual(u["timeline"][-1]["changes"], {"location": ["", "Thamel"]})
        self.assertEqual(u["timeline"][-1]["user"], "bina")
        err = self.conflict("version_conflict", self.inc.update, i["id"], {"location": "Patan"}, 1, "asha")
        self.assertEqual(err.current["location"], "Thamel")
        self.assertEqual(self.inc.get(i["id"]), u)

    def test_update_rejects(self):
        i = self.make()
        for changes, version in (
            ({}, 1), ({"ref": "x"}, 1), ({"created_at": 1}, 1), ({"location": "x"}, None),
            ({"location": "x"}, True), ({"location": "x"}, "abc"), ([], 1),
        ):
            with self.assertRaises(IncidentError):
                self.inc.update(i["id"], changes, version, "a")
        self.assertEqual(self.inc.get(i["id"])["version"], 1)

    def test_no_change_keeps_version(self):
        i = self.make()
        same = self.inc.update(i["id"], {"service": "100", "status": "NEW"}, 1, "a")
        self.assertEqual((same["version"], len(same["timeline"])), (1, 1))

    def test_every_transition(self):
        for before in STATUSES:
            for after in STATUSES:
                if before == after:
                    continue
                i = self.make(assigned_to="asha")
                self.db._conn.execute("UPDATE incidents SET status = ? WHERE id = ?", (before, i["id"]))
                self.db._conn.commit()
                if after in TRANSITIONS[before]:
                    self.assertEqual(self.inc.update(i["id"], {"status": after}, 1, "a")["status"], after)
                else:
                    self.conflict("illegal_transition", self.inc.update, i["id"], {"status": after}, 1, "a")
                    self.assertEqual(self.inc.get(i["id"])["status"], before)

    def test_full_life_and_reopen(self):
        i = self.make()
        for n, status in enumerate(("ASSIGNED", "DISPATCHED", "ON_SCENE", "CLOSED"), 1):
            i = self.inc.update(i["id"], {"status": status}, n, "asha")
        self.assertEqual((i["assigned_to"], i["closed_at"]), ("asha", self.clock.now))
        self.conflict("closed", self.inc.update, i["id"], {"location": "x"}, 5, "a")
        noted = self.inc.add_note(i["id"], "late report", "bina")
        self.assertEqual((noted["version"], noted["status"]), (5, "CLOSED"))
        r = self.inc.update(i["id"], {"status": "ASSIGNED", "note": "second fire"}, 5, "bina")
        self.assertEqual((r["status"], r["closed_at"], r["assigned_to"]), ("ASSIGNED", None, "asha"))
        self.assertEqual((r["timeline"][-1]["kind"], r["timeline"][-1]["text"]), ("REOPENED", "second fire"))

    def test_assignment_and_status_stay_consistent(self):
        i = self.make()
        # A form that sends every field, status unchanged, still assigns.
        i = self.inc.update(i["id"], {"assigned_to": "bina", "status": "NEW"}, 1, "a")
        self.assertEqual(i["status"], "ASSIGNED")
        i = self.inc.update(i["id"], {"assigned_to": ""}, 2, "a")
        self.assertEqual((i["status"], i["assigned_to"]), ("NEW", ""))
        i = self.inc.update(i["id"], {"status": "DISPATCHED", "unit": "Van 2"}, 3, "asha")
        self.assertEqual((i["assigned_to"], i["unit"]), ("asha", "Van 2"))
        with self.assertRaises(IncidentError):
            self.inc.update(i["id"], {"assigned_to": ""}, 4, "a")

    def test_notes(self):
        i = self.make()
        self.inc.add_note(i["id"], "एक\ntwo", "bina")
        # A note must not make somebody's open edit fail.
        u = self.inc.update(i["id"], {"location": "x"}, 1, "asha")
        self.assertEqual([e["kind"] for e in u["timeline"]], ["CREATED", "NOTE", "UPDATED"])
        for bad in ("", "  ", None, "x" * 4001):
            with self.assertRaises(IncidentError):
                self.inc.add_note(i["id"], bad, "a")
        with self.assertRaises(NotFoundError):
            self.inc.add_note(999, "x", "a")

    def test_list(self):
        ids = [self.make(location=f"Ward {n}", caller=f"984000000{n}")["id"] for n in range(5)]
        self.inc.update(ids[0], {"status": "CLOSED"}, 1, "a")
        self.assertEqual([i["id"] for i in self.inc.list(limit=2)], [ids[4], ids[3]])
        self.assertEqual([i["id"] for i in self.inc.list(limit="2", before_id=str(ids[3]))], [ids[2], ids[1]])
        self.assertEqual([i["id"] for i in self.inc.list("CLOSED")], [ids[0]])
        self.assertEqual(len(self.inc.list("NEW,CLOSED")), 5)
        self.assertEqual([i["id"] for i in self.inc.list(q="ward 3")], [ids[3]])
        self.assertEqual([i["id"] for i in self.inc.list(q="+977 9840000002")], [ids[2]])
        self.assertEqual(self.inc.list(q="%"), [])
        self.assertEqual(self.inc.list(q="' OR 1=1 --"), [])
        for kwargs in ({"status": "BAD"}, {"limit": "x"}, {"before_id": "x"}):
            with self.assertRaises(IncidentError):
                self.inc.list(**kwargs)

    def test_open_filter_and_totals(self):
        self.assertEqual(self.inc.incident_totals(), {"open": 0, "critical": 0})
        ids = {}
        for status in STATUSES:
            i = self.make(priority="CRITICAL", assigned_to="asha")
            self.db._conn.execute("UPDATE incidents SET status = ? WHERE id = ?", (status, i["id"]))
            ids[status] = i["id"]
        self.db._conn.commit()
        self.make(priority="LOW")
        for name in ("OPEN", "open"):
            rows = self.inc.list(name)
            self.assertEqual({r["status"] for r in rows}, set(STATUSES) - {"CLOSED"})
            self.assertEqual(len(rows), 5)
        for empty in ("", None):
            rows = self.inc.list(empty)
            self.assertEqual(len(rows), 6)
            self.assertIn(ids["CLOSED"], [r["id"] for r in rows])
        self.assertEqual(len(self.inc.list("OPEN", limit=2)), 2)
        self.assertEqual(self.inc.incident_totals(), {"open": 5, "critical": 4})
        self.assertEqual(self.inc.count_open(), 5)

    def test_totals_exceed_list_limit(self):
        for _ in range(510):
            self.db._conn.execute(
                "INSERT INTO incidents (ref, priority, created_at, updated_at) "
                "VALUES (lower(hex(randomblob(8))), 'CRITICAL', 1, 1)"
            )
        self.db._conn.commit()
        self.assertEqual(len(self.inc.list("OPEN", limit=9999)), 500)
        self.assertEqual(self.inc.incident_totals(), {"open": 510, "critical": 510})

    def test_failure_rolls_back_everything(self):
        i = self.make()
        with mock.patch.object(Incidents, "_event", side_effect=sqlite3.OperationalError("disk full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.inc.update(i["id"], {"location": "lost"}, 1, "a")
            with self.assertRaises(sqlite3.OperationalError):
                self.make()
        self.assertFalse(self.db._conn.in_transaction)
        self.assertEqual(self.inc.get(i["id"]), i)
        self.assertRegex(self.make()["ref"], "-000002$")

    def test_uncommitted_work_by_others_survives_our_failure(self):
        with self.db._lock:
            self.db._conn.execute("INSERT INTO settings (key, value) VALUES ('k', 'v')")
            i = self.make()  # commits both
        self.assertFalse(self.db._conn.in_transaction)
        self.assertEqual(self.second_process().get(i["id"])["ref"], i["ref"])
        with self.db._lock:
            self.db._conn.execute("UPDATE settings SET value = 'w' WHERE key = 'k'")
            self.conflict("version_conflict", self.inc.update, i["id"], {"unit": "x"}, 9, "a")
            self.db._conn.commit()
        self.assertEqual(self.db.get_setting("k"), "w")

    def test_survives_restart(self):
        i = self.make()
        self.assertEqual(self.second_process().get(i["id"]), i)

    def check_update_race(self, other):
        for _ in range(25):
            i = self.make()
            out = race([
                lambda: self.inc.update(i["id"], {"assigned_to": "asha", "unit": "A"}, 1, "asha"),
                lambda: other.update(i["id"], {"assigned_to": "bina", "unit": "B"}, 1, "bina"),
            ])
            wins = [r for r, e in out if e is None]
            errors = [e for _, e in out if e is not None]
            self.assertEqual((len(wins), len(errors)), (1, 1), out)
            self.assertIsInstance(errors[0], ConflictError)
            self.assertEqual(errors[0].code, "version_conflict")
            final = self.inc.get(i["id"])
            self.assertEqual(final, wins[0])
            self.assertEqual(errors[0].current["assigned_to"], final["assigned_to"])
            self.assertIn((final["assigned_to"], final["unit"]), (("asha", "A"), ("bina", "B")))
            self.assertEqual((final["version"], len(final["timeline"])), (2, 2))

    def test_two_operators_race_for_incident(self):
        self.check_update_race(self.inc)

    def test_two_processes_race_for_incident(self):
        self.check_update_race(self.second_process())

    def test_two_operators_open_same_call(self):
        other = self.second_process()
        for n in range(25):
            data = {"call_id": f"call-{n}", "caller": "9841234567"}
            out = race([lambda: self.inc.create(data, "asha"), lambda: other.create(data, "bina")])
            wins = [r for r, e in out if e is None]
            errors = [e for _, e in out if e is not None]
            self.assertEqual((len(wins), len(errors)), (1, 1), out)
            self.assertEqual(errors[0].code, "duplicate_call")
            self.assertEqual(errors[0].current["id"], wins[0]["id"])

    def test_concurrent_creates_get_unique_refs(self):
        other = self.second_process()
        out = race([lambda s=s: s.create({}, "a") for s in (self.inc, other) * 10])
        self.assertEqual([e for _, e in out if e], [])
        self.assertEqual(len({r["ref"] for r, _ in out}), 20)


class HistoryTests(Base):
    def test_history_matches_all_formats(self):
        for n, caller in enumerate(("9841234567", "+977-9841234567", "९८४१२३४५६७", "9841234568", "Unknown")):
            self.db.record_completed_call(call_id=f"c{n}", caller=caller, dialed_number="100", status="ANSWERED")
        i = self.inc.create({"caller": "09841234567"}, "a")
        with mock.patch.dict(os.environ, {"VANI_RECORDINGS_DIR": self.dir}):
            self.db.add_triage_note(call_id="c0", caller="9841234567", audio_path=f"{self.dir}/w/triage 1.wav")
            self.db.add_triage_note(call_id="c1", caller="9841234567", audio_path="/etc/passwd")
            h = self.inc.caller_history("+9779841234567")
        self.assertEqual([c["call_id"] for c in h["calls"]], ["c2", "c1", "c0"])
        self.assertEqual(h["calls"][0]["hops"], [])
        self.assertEqual([x["id"] for x in h["incidents"]], [i["id"]])
        self.assertEqual(
            sorted(r["url"] for r in h["recordings"]), ["", "/api/recordings/file?path=w/triage%201.wav"]
        )
        self.assertNotIn("/etc/", str(h["recordings"]))
        self.assertEqual(len(self.inc.caller_history("9841234567", limit=1)["calls"]), 1)

    def test_recording_path_column_when_present(self):
        columns = [r["name"] for r in self.db._conn.execute("PRAGMA table_info(call_logs)")]
        if "recording_path" not in columns:
            self.db._conn.execute("ALTER TABLE call_logs ADD COLUMN recording_path TEXT DEFAULT ''")
        self.db.record_completed_call(call_id="c", caller="1001", dialed_number="100")
        self.db._conn.execute("UPDATE call_logs SET recording_path = 'd/a.wav'")
        self.db._conn.commit()
        h = self.inc.caller_history("1001")
        self.assertEqual(h["recordings"][0]["path"], "d/a.wav")
        self.assertEqual(h["calls"][0]["recording_url"], "/api/recordings/file?path=d/a.wav")
        self.assertNotIn("recording_path", h["calls"][0])

    def test_hidden_numbers_have_no_shared_history(self):
        self.db.record_completed_call(call_id="c", caller="Unknown", dialed_number="100")
        self.inc.create({"caller": "Unknown"}, "a")
        self.assertEqual(
            self.inc.caller_history("anonymous"), {"number": "", "calls": [], "incidents": [], "recordings": []}
        )


class CallbackTests(Base):
    def miss(self, call_id="c1", caller="9841234567", dialed="100", **kw):
        return self.inc.add_missed_call(call_id, caller, dialed, **kw)

    def test_repeated_misses_merge(self):
        a = self.miss()
        self.clock.now += 60
        b = self.miss("c2", "+9779841234567", "102", reason="BUSY")
        self.assertEqual((b["id"], b["missed_count"], b["merged"], b["duplicate"]), (a["id"], 2, True, False))
        self.assertEqual((b["created_at"], b["last_missed_at"]), (a["created_at"], self.clock.now))
        self.assertEqual((b["dialed_number"], b["reason"], b["call_id"]), ("102", "BUSY", "c2"))
        self.assertEqual([e["dialed_number"] for e in b["history"]], ["100", "102"])
        again = self.miss("c1")
        self.assertEqual((again["missed_count"], again["duplicate"]), (2, True))
        self.assertNotEqual(self.miss("c3", "9800000000")["id"], a["id"])
        self.assertEqual(self.inc.count_pending(), 2)

    def test_hidden_numbers_stay_separate(self):
        a, b = self.miss("c1", "Unknown"), self.miss("c2", None)
        self.assertNotEqual(a["id"], b["id"])
        self.assertFalse(a["callable"])
        self.assertTrue(self.miss("c3")["callable"])

    def test_bad_input_is_still_stored(self):
        c = self.inc.add_missed_call(None, "98\r\n41\ud800" + "9" * 500, "\x00" * 99, None)
        self.assertEqual((c["status"], c["reason"]), ("PENDING", "MISSED"))

    def test_claim_attempt_done(self):
        c = self.miss()
        c = self.inc.claim(c["id"], "asha")
        self.assertEqual((c["status"], c["claimed_by"]), ("IN_PROGRESS", "asha"))
        self.assertEqual(c["claim_expires_at"], self.clock.now + 900)
        self.assertEqual(self.inc.count_pending(), 0)
        err = self.conflict("already_claimed", self.inc.claim, c["id"], "bina")
        self.assertIn("asha", str(err))
        self.conflict("already_claimed", self.inc.done, c["id"], "bina", "x")
        self.conflict("already_claimed", self.inc.record_attempt, c["id"], "bina")
        self.conflict("already_claimed", self.inc.release, c["id"], "bina")
        c = self.inc.record_attempt(c["id"], "asha", "no answer")
        self.assertEqual((c["attempts"], c["status"], c["last_attempt_at"]), (1, "IN_PROGRESS", self.clock.now))
        with self.assertRaises(IncidentError):
            self.inc.done(c["id"], "asha", " ")
        c = self.inc.done(c["id"], "asha", "Safe, false alarm")
        self.assertEqual((c["status"], c["done_by"], c["outcome"]), ("DONE", "asha", "Safe, false alarm"))
        self.assertEqual([e["kind"] for e in c["history"]], ["MISSED", "CLAIMED", "ATTEMPT", "DONE"])
        for call in (self.inc.claim, self.inc.release, self.inc.record_attempt):
            self.conflict("already_done", call, c["id"], "bina")
        self.conflict("already_done", self.inc.done, c["id"], "asha", "x")
        self.assertNotEqual(self.miss("c9")["id"], c["id"])  # a later miss is new work

    def test_must_claim_first(self):
        c = self.miss()
        self.conflict("not_claimed", self.inc.done, c["id"], "asha", "x")
        self.conflict("not_claimed", self.inc.record_attempt, c["id"], "asha")
        with self.assertRaises(NotFoundError):
            self.inc.claim(999, "asha")

    def test_release(self):
        c = self.miss()
        self.inc.claim(c["id"], "asha")
        self.assertEqual(self.inc.release(c["id"], "asha")["status"], "PENDING")
        self.miss("c2")
        self.conflict("not_claimed", self.inc.done, c["id"], "asha", "x")
        self.inc.claim(c["id"], "bina")
        c = self.inc.record_attempt(c["id"], "bina", release=True)
        self.assertEqual((c["status"], c["claimed_by"], c["attempts"]), ("PENDING", "", 1))

    def test_supervisor_takeover(self):
        c = self.miss()
        self.inc.claim(c["id"], "asha")
        c = self.inc.claim(c["id"], "boss", force=True)
        self.assertEqual(c["claimed_by"], "boss")
        self.assertIn("asha", c["history"][-1]["text"])
        self.conflict("already_claimed", self.inc.done, c["id"], "asha", "x")
        self.assertEqual(self.inc.release(c["id"], "chief", force=True)["status"], "PENDING")

    def test_abandoned_claim_returns_to_queue(self):
        c = self.miss()
        self.inc.claim(c["id"], "asha")
        self.clock.now += 899
        self.assertEqual(self.inc.count_pending(), 0)
        self.clock.now += 1
        self.assertEqual(self.inc.count_pending(), 1)
        self.assertEqual(self.inc.get_callback(c["id"])["history"][-1]["kind"], "EXPIRED")
        self.assertEqual(self.inc.claim(c["id"], "bina")["claimed_by"], "bina")
        self.conflict("already_claimed", self.inc.done, c["id"], "asha", "x")

    def test_long_call_can_still_finish_after_expiry(self):
        c = self.miss()
        self.inc.claim(c["id"], "asha")
        self.clock.now += 5000
        self.conflict("not_claimed", self.inc.done, c["id"], "bina", "x")
        c = self.inc.done(c["id"], "asha", "ok")
        self.assertEqual((c["status"], c["claimed_by"]), ("DONE", "asha"))

    def test_missed_again_while_handling(self):
        c = self.miss()
        self.inc.claim(c["id"], "asha")
        again = self.miss("c2")
        self.assertEqual((again["status"], again["claimed_by"], again["missed_count"]), ("IN_PROGRESS", "asha", 2))
        self.conflict("missed_again", self.inc.done, c["id"], "asha", "ok", missed_count=1)
        self.assertEqual(self.inc.done(c["id"], "asha", "ok", missed_count=2)["status"], "DONE")

    def test_list_order_and_open_filter(self):
        ids = [self.miss(f"c{n}", f"984000000{n}")["id"] for n in range(4)]
        for cid in (ids[0], ids[1]):
            self.inc.claim(cid, "a")
            self.clock.now += 1
            self.inc.done(cid, "a", "ok")
        self.inc.claim(ids[3], "a")
        for empty in ("", None):
            self.assertEqual([c["id"] for c in self.inc.list_callbacks(empty)], [ids[2], ids[3], ids[1], ids[0]])
        self.assertEqual([c["id"] for c in self.inc.list_callbacks("PENDING")], [ids[2]])
        self.assertEqual([c["id"] for c in self.inc.list_callbacks("OPEN")], [ids[2], ids[3]])
        self.assertEqual([c["id"] for c in self.inc.list_callbacks("open", limit=1)], [ids[2]])
        self.assertEqual(self.inc.callback_totals(), {"pending": 1, "in_progress": 1, "open": 2})
        with self.assertRaises(IncidentError):
            self.inc.list_callbacks("LOST")

    def test_totals_exceed_list_limit(self):
        self.assertEqual(self.inc.callback_totals(), {"pending": 0, "in_progress": 0, "open": 0})
        for n in range(510):
            self.db._conn.execute(
                "INSERT INTO callbacks (caller, caller_key, created_at, last_missed_at, updated_at) "
                "VALUES (?, ?, 1, 1, 1)", (str(n), str(n)),
            )
        self.db._conn.commit()
        self.assertEqual(len(self.inc.list_callbacks("OPEN", limit=9999)), 500)
        self.assertEqual(self.inc.count_pending(), 510)

    def check_claim_race(self, stores):
        for n in range(25):
            c = self.miss(f"r{n}", f"98410{n:05d}")
            names = [f"op{k}" for k in range(len(stores))]
            out = race([lambda s=s, u=u: s.claim(c["id"], u) for s, u in zip(stores, names)])
            winners = [u for u, (r, _) in zip(names, out) if r]
            self.assertEqual(len(winners), 1, out)
            for _, error in out:
                if error is not None:
                    self.assertIsInstance(error, ConflictError)
                    self.assertEqual(error.code, "already_claimed")
                    self.assertEqual(error.current["claimed_by"], winners[0])
            final = self.inc.get_callback(c["id"])
            self.assertEqual(final["claimed_by"], winners[0])
            self.assertEqual([e["kind"] for e in final["history"]], ["MISSED", "CLAIMED"])

    def test_two_operators_race_for_callback(self):
        self.check_claim_race([self.inc, self.inc])

    def test_two_processes_race_for_callback(self):
        self.check_claim_race([self.inc, self.second_process()])

    def test_many_operators_race_for_callback(self):
        self.check_claim_race([self.inc, self.second_process()] * 4)

    def test_race_for_expired_claim(self):
        other = self.second_process()
        for n in range(15):
            c = self.miss(f"e{n}", f"98420{n:05d}")
            self.inc.claim(c["id"], "gone")
            self.clock.now += 1000
            out = race([lambda: self.inc.claim(c["id"], "asha"), lambda: other.claim(c["id"], "bina")])
            self.assertEqual(sum(1 for r, _ in out if r), 1, out)
            kinds = [e["kind"] for e in self.inc.get_callback(c["id"])["history"]]
            self.assertEqual(kinds, ["MISSED", "CLAIMED", "EXPIRED", "CLAIMED"])

    def test_simultaneous_misses_merge_once(self):
        stores = [self.inc, self.second_process()] * 5
        out = race([lambda s=s, n=n: s.add_missed_call(f"m{n}", "9841234567", "100") for n, s in enumerate(stores)])
        self.assertEqual([e for _, e in out if e], [])
        rows = self.inc.list_callbacks()
        self.assertEqual((len(rows), rows[0]["missed_count"]), (1, 10))

    def test_miss_racing_done_is_never_lost(self):
        other = self.second_process()
        for n in range(25):
            caller = f"98430{n:05d}"
            c = self.miss(f"a{n}", caller)
            self.inc.claim(c["id"], "asha")
            out = race([
                lambda: self.inc.done(c["id"], "asha", "ok", missed_count=1),
                lambda: other.add_missed_call(f"b{n}", caller, "100"),
            ])
            self.assertIsNone(out[1][1])
            still_open = [x for x in self.inc.list_callbacks("OPEN") if x["caller"] == caller]
            self.assertEqual(len(still_open), 1)


if __name__ == "__main__":
    unittest.main()
