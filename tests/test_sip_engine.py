"""Tests for the hunt-group router and the local SIP engine (loopback only)."""

from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from collections import Counter
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sip_test_client import SDP, Caller, Phone, SipEndpoint  # noqa: E402

from vani.db import Database  # noqa: E402
from vani.sip_engine import (  # noqa: E402
    HuntGroupRouter, build_sip_response, extract_sip_user, extract_tag, parse_sip_message,
)

DESKS = ("1001", "1002", "1003", "1004")


def wait_until(check, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return bool(check())


class RouterCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(os.path.join(tmp.name, "t.db"))
        self.addCleanup(self.db.close)
        self.router = HuntGroupRouter(self.db)
        self.addCleanup(self.router.stop_sip_listener)
        with self.db._lock:  # shorter than the API allows, to keep the tests quick
            self.db._conn.execute("UPDATE hunt_groups SET ring_timeout = 1")
            self.db._conn.commit()

    def status(self, ext: str) -> str:
        return self.db.get_extension(ext)["status"]

    def log(self, call_id: str = "") -> dict:
        return next(r for r in self.db.list_call_logs() if not call_id or r["call_id"] == call_id)

    def assert_idle(self) -> None:
        """Nothing about any call may be left behind."""
        r = self.router
        self.assertEqual(r.get_active_calls(), [])
        self.assertEqual(r._active_calls, {})
        self.assertEqual(r._dialogs, {})


class TestRouter(RouterCase):
    def test_ring_timeout_moves_on_then_missed(self) -> None:
        self.db.update_hunt_group("100", member_exts=["1001", "1002"])
        res = self.router.route_incoming_call("9841", "100", auto_answer=False)
        self.assertEqual((res["status"], res["answered_by"], res["ringing_ext"]), ("RINGING", "", "1001"))
        self.assertTrue(res["simulated"])
        self.assertTrue(wait_until(lambda: self.status("1002") == "RINGING"))
        self.assertEqual(self.status("1001"), "IDLE")
        self.assertTrue(wait_until(lambda: not self.router.get_active_calls()))
        row = self.log(res["call_id"])
        self.assertEqual((row["status"], row["answered_by"]), ("MISSED", ""))
        self.assertTrue(row["simulated"])
        self.assertEqual([h["result"] for h in row["hops"]], ["NO_ANSWER", "NO_ANSWER"])
        self.assertEqual(self.status("1002"), "IDLE")
        self.assert_idle()
        self.assertTrue(wait_until(lambda: self.router._timer_thread is None))

    def test_desk_that_was_busy_is_tried_when_it_frees_up(self) -> None:
        self.db.update_hunt_group("100", member_exts=["1001", "1002"])
        first = self.router.route_incoming_call("1", "100")
        second = self.router.route_incoming_call("2", "100", auto_answer=False)
        self.assertEqual(second["ringing_ext"], "1002")
        self.router.hangup_call(first["call_id"])
        self.assertTrue(wait_until(lambda: self.status("1001") == "RINGING"))
        self.assertEqual(self.router.answer_ringing_extension("1001")["call_id"], second["call_id"])

    def test_answer_stops_timeout_and_completes(self) -> None:
        cid = self.router.route_incoming_call("9841", "100", auto_answer=False)["call_id"]
        self.assertEqual(self.router.answer_ringing_extension("1001")["status"], "BUSY")
        time.sleep(1.2)
        self.assertEqual(self.router.get_active_calls()[0]["answered_by"], "1001")
        res = self.router.hangup_extension("1001")
        self.assertEqual((res["status"], res["call_status"]), ("IDLE", "COMPLETED"))
        self.assertEqual((self.log(cid)["status"], self.log(cid)["answered_by"]), ("COMPLETED", "1001"))

    def test_answer_needs_a_ringing_call(self) -> None:
        self.assertEqual(self.router.answer_ringing_extension("9999")["code"], 404)
        self.assertEqual(self.router.answer_ringing_extension("1002")["code"], 409)
        self.assertEqual(self.status("1002"), "IDLE")
        self.router.route_incoming_call("9841", "100")
        self.assertEqual(self.router.answer_ringing_extension("1001")["code"], 409)

    def test_hangup_without_call(self) -> None:
        self.assertEqual(self.router.hangup_extension("9999")["code"], 404)
        self.db.set_extension_status("1001", "OFFLINE")
        self.assertEqual(self.router.hangup_extension("1001")["status"], "OFFLINE")
        self.assertEqual(self.status("1001"), "OFFLINE")

    def test_reject_rings_next_and_caller_giving_up_is_missed(self) -> None:
        cid = self.router.route_incoming_call("9841", "100", auto_answer=False)["call_id"]
        res = self.router.hangup_extension("1001")
        self.assertEqual((res["call_status"], res["ringing_ext"], res["status"]), ("RINGING", "1002", "IDLE"))
        self.assertTrue(self.router.hangup_call(cid))
        self.assertFalse(self.router.hangup_call(cid))
        self.assertEqual((self.log(cid)["status"], self.log(cid)["answered_by"]), ("MISSED", ""))
        self.assert_idle()

    def test_same_call_id_is_one_call(self) -> None:
        first = self.router.route_incoming_call("9841", "100", call_id="dup")
        self.assertEqual(self.router.route_incoming_call("9841", "100", call_id="dup"), first)
        self.router.hangup_call("dup")
        self.assertEqual(self.router.route_incoming_call("9841", "100", call_id="dup")["status"], "COMPLETED")
        self.assertEqual(len(self.db.list_call_logs()), 1)
        self.assert_idle()

    def test_unknown_number_and_no_desk_online(self) -> None:
        self.assertEqual(self.router.route_incoming_call("9841", "5555")["status"], "NOT_FOUND")
        for ext in DESKS:
            self.db.set_extension_status(ext, "OFFLINE")
        self.assertEqual(self.router.route_incoming_call("9841", "100")["status"], "MISSED")

    def test_status_change_and_delete_refused_during_call(self) -> None:
        cid = self.router.route_incoming_call("9841", "100")["call_id"]
        self.assertEqual(self.router.set_extension_status("1001", "IDLE")["code"], 409)
        self.assertEqual(self.router.delete_extension("1001")["code"], 409)
        # Even a write that bypasses the router cannot double-book the desk.
        self.db.set_extension_status("1001", "IDLE")
        self.assertEqual(self.router.route_incoming_call("9842", "100")["answered_by"], "1002")
        self.router.hangup_call(cid)
        self.assertEqual(self.router.set_extension_status("1001", "OFFLINE")["status"], "OFFLINE")
        self.assertEqual(self.router.delete_extension("1001"), {"deleted": "1001"})

    def test_failed_log_write_does_not_lose_the_call(self) -> None:
        def boom(*a, **k):
            raise sqlite3.OperationalError("disk full")

        with mock.patch.object(self.db, "update_call_log", boom), mock.patch.object(
                self.db, "log_call_start", boom), mock.patch.object(self.db, "set_extension_status", boom):
            self.assertEqual(self.router.route_incoming_call("1", "100")["answered_by"], "1001")
            self.assertEqual(self.router.route_incoming_call("2", "100")["answered_by"], "1002")

    def test_events(self) -> None:
        seen: list[tuple[str, str]] = []
        self.router.on_event = lambda c: seen.append((c["status"], c["ringing_ext"] or c["answered_by"]))
        self.router.route_incoming_call("9841", "100", auto_answer=False)
        self.router.answer_ringing_extension("1001")
        self.router.hangup_extension("1001")
        self.assertEqual(seen, [("RINGING", "1001"), ("ANSWERED", "1001"), ("COMPLETED", "1001")])

    def test_50_parallel_calls(self) -> None:
        for auto in (True, False):
            with self.subTest(auto_answer=auto):
                results: list[dict] = []
                barrier = threading.Barrier(50)

                def call(n: int) -> None:
                    barrier.wait()
                    results.append(self.router.route_incoming_call(f"98{n}", "100", auto_answer=auto))

                threads = [threading.Thread(target=call, args=(n,)) for n in range(50)]
                [t.start() for t in threads]
                [t.join() for t in threads]
                taken = [r for r in results if r["status"] != "BUSY_ALL"]
                self.assertEqual(sorted(r["answered_by"] or r["ringing_ext"] for r in taken), list(DESKS))
                self.assertEqual(len(results), 50)
                for r in taken:
                    self.router.hangup_call(r["call_id"])
                self.assert_idle()
                self.assertEqual({self.status(e) for e in DESKS}, {"IDLE"})


class TestParsing(unittest.TestCase):
    def test_compact_folded_repeated_headers(self) -> None:
        msg = parse_sip_message(
            "INVITE tel:100 SIP/2.0\r\nv: SIP/2.0/UDP proxy;branch=z9hG4bKp;rport\r\n"
            "Via: SIP/2.0/UDP ua;branch=z9hG4bKu\r\nRecord-Route: <sip:proxy;lr>\r\n"
            'f: "sip:evil@x" <sip:98\r\n 41@h>;tag=a\r\nt: <sip:100@h>\r\ni: abc\r\nCSeq: 1 INVITE\r\nl: 3\r\n\r\nabcdef')
        self.assertEqual((msg.call_id, msg.branch, msg.body), ("abc", "z9hG4bKp", "abc"))
        text = build_sip_response(200, "OK", msg, to_tag="tt", source=("192.0.2.9", 5555)).decode()
        self.assertLess(text.index("proxy;branch=z9hG4bKp;rport=5555;received=192.0.2.9"), text.index("UDP ua;"))
        self.assertIn("Record-Route: <sip:proxy;lr>", text)
        self.assertIn("To: <sip:100@h>;tag=tt", text)

    def test_uri_users(self) -> None:
        for value, user in (('"sip:9@x" <sip:1001@h>;tag=q', "1001"), ("sips:100@h", "100"), ("tel:100;phone-context=+977", "100"),
                            ("sip:100:pw@h;transport=udp", "100"), ("sip:host.only", ""), ("junk", "")):
            self.assertEqual(extract_sip_user(value), user)


class TestSip(RouterCase):
    def setUp(self) -> None:
        super().setUp()
        self.router.t1 = 0.05
        self.router.unreachable_after = 0.4
        self.server = ("127.0.0.1", self.router.start_sip_listener(port=0))

    def phone(self, ext: str, mode: str = "answer", password: str = "", register: bool = True) -> Phone:
        phone = Phone(self.server, ext, password or self.db.get_extension(ext)["password"], mode)
        self.addCleanup(phone.close)
        if register:
            self.assertIn(" 200 ", phone.register().start_line)
        return phone

    def caller(self, number: str = "9841000001") -> Caller:
        caller = Caller(self.server, number)
        self.addCleanup(caller.close)
        return caller

    def answered_call(self, ext: str = "1001") -> tuple[Phone, Caller, str]:
        phone, caller = self.phone(ext), self.caller()
        caller.invite()
        final = caller.final()
        self.assertIn(" 200 ", final.start_line)
        caller.ack(final)
        self.assertIsNotNone(phone.wait_for("ACK"))
        return phone, caller, extract_tag(final.get("to"))

    # Registration and authentication

    def test_loopback_default_and_port_conflict(self) -> None:
        self.assertEqual(self.router.sip_host, "127.0.0.1")
        other = HuntGroupRouter(self.db)
        with self.assertRaises(OSError):
            other.start_sip_listener(port=self.server[1])
        self.assertFalse(other.is_listening())

    def test_register_needs_the_right_password(self) -> None:
        self.db.set_extension_status("1001", "OFFLINE")
        bad = self.phone("1001", password="wrong", register=False)
        self.assertIn(" 403 ", bad.register().start_line)
        self.assertEqual(self.router._contacts, {})
        self.assertEqual(self.status("1001"), "OFFLINE")
        unknown = self.phone("7777", password="x", register=False)
        self.assertIn(" 403 ", unknown.register().start_line)
        # A valid login for 1002 cannot register as 1001.
        thief = self.phone("1002", register=False)
        challenge = thief._register_once(60, "", thief.contact)
        auth = thief.authorization(challenge, "REGISTER", "sip:vani")
        thief.ext = "1001"
        self.assertIn(" 403 ", thief._register_once(60, auth, thief.contact).start_line)
        self.phone("1001")
        self.assertEqual(self.status("1001"), "IDLE")

    def test_replayed_credentials_are_refused(self) -> None:
        phone = self.phone("1001", register=False)
        auth = phone.authorization(phone._register_once(60, "", phone.contact), "REGISTER", "sip:vani")
        self.assertIn(" 200 ", phone._register_once(60, auth, phone.contact).start_line)
        replay = phone._register_once(60, auth, phone.contact)
        self.assertIn(" 401 ", replay.start_line)
        self.assertIn("stale=true", replay.get("www-authenticate"))

    def test_unregister_and_expiry(self) -> None:
        phone = self.phone("1001")
        phone.register(expires=0, contact="<sip:1001@127.0.0.1:1>")  # an old address, not this one
        self.assertEqual(self.status("1001"), "IDLE")
        self.assertIn(" 200 ", phone.register(expires=0).start_line)
        self.assertEqual(self.status("1001"), "OFFLINE")
        self.assertIn(" 423 ", phone.register(expires=5).start_line)
        self.router.min_expires = 1
        self.assertIn("expires=1", phone.register(expires=1).get("contact"))
        self.assertEqual(self.status("1001"), "IDLE")
        self.assertTrue(wait_until(lambda: self.status("1001") == "OFFLINE"))
        self.assertEqual(self.router._contacts, {})

    def test_refresh_keeps_operator_offline(self) -> None:
        phone = self.phone("1001")
        self.router.set_extension_status("1001", "OFFLINE")
        phone.register()
        self.assertEqual(self.status("1001"), "OFFLINE")

    # Calls

    def test_no_registered_phone_is_never_answered(self) -> None:
        caller = self.caller()
        caller.invite()
        final = caller.final()
        self.assertIn(" 503 ", final.start_line)
        caller.ack(final)
        row = self.log()
        self.assertEqual((row["status"], row["answered_by"], row["simulated"]), ("MISSED", "", False))
        self.assertEqual({h["result"] for h in row["hops"]}, {"SKIPPED_NOT_REGISTERED"})
        self.assert_idle()

    def test_unknown_number_404(self) -> None:
        caller = self.caller()
        caller.invite("5555")
        self.assertIn(" 404 ", caller.final().start_line)

    def test_answered_by_real_phone_then_caller_hangs_up(self) -> None:
        phone, caller, tag = self.answered_call()
        final = caller.final()
        self.assertIn("s=phone1001", final.body)
        self.assertTrue(final.get("contact").startswith("<sip:100@127.0.0.1:"))
        self.assertIn("s=caller", phone.invite.body)
        self.assertEqual({extract_tag(m.get("to")) for m in caller.find("SIP/2.0 (180|200)", "1 INVITE")}, {tag})
        caller.bye("wrongtag")
        self.assertIn(" 481 ", caller.wait_for("SIP/2.0", "2 BYE").start_line)
        self.assertEqual(self.status("1001"), "BUSY")
        caller.bye(tag)
        self.assertIsNotNone(phone.wait_for("BYE"))
        self.assertTrue(wait_until(lambda: self.status("1001") == "IDLE"))
        self.assertEqual((self.log()["status"], self.log()["answered_by"]), ("COMPLETED", "1001"))
        self.assert_idle()

    def test_phone_hangs_up(self) -> None:
        phone, caller, _ = self.answered_call()
        phone.bye()
        self.assertIsNotNone(phone.wait_for("SIP/2.0 200", "7 BYE"))
        self.assertIsNotNone(caller.wait_for("BYE"))
        self.assertEqual(self.log()["status"], "COMPLETED")
        self.assert_idle()

    def test_operator_hangup_ends_both_sides(self) -> None:
        phone, caller, _ = self.answered_call()
        self.router.hangup_extension("1001")
        self.assertIsNotNone(phone.wait_for("BYE"))
        self.assertIsNotNone(caller.wait_for("BYE"))
        self.assert_idle()

    def test_next_phone_after_busy_dead_and_silent(self) -> None:
        busy, dead = self.phone("1001", "busy"), self.phone("1002", "dead")
        silent, good = self.phone("1003", "ring"), self.phone("1004")
        caller = self.caller()
        caller.invite()
        self.assertTrue(wait_until(lambda: self.status("1003") == "RINGING"))
        self.assertIn("Pick up", self.router.answer_ringing_extension("1003")["error"])
        final = caller.final(5)
        self.assertIn("s=phone1004", final.body)
        caller.ack(final)
        self.assertEqual([h["result"] for h in self.log()["hops"]], ["BUSY", "UNREACHABLE", "NO_ANSWER", "ANSWERED"])
        self.assertIsNotNone(busy.wait_for("ACK"))
        self.assertIsNotNone(silent.wait_for("CANCEL"))
        self.assertEqual(silent.wait_for("CANCEL").branch, silent.invite.branch)
        self.assertIsNotNone(silent.wait_for("ACK"))
        self.assertEqual(dead.find("CANCEL"), [])  # not allowed before the phone replied
        self.assertIsNotNone(good.wait_for("ACK"))
        self.assertEqual([self.status(e) for e in DESKS], ["IDLE", "IDLE", "IDLE", "BUSY"])

    def test_nobody_answers_480(self) -> None:
        self.phone("1001", "ring")
        caller = self.caller()
        caller.invite()
        self.assertIn(" 480 ", caller.final().start_line)
        self.assertEqual(self.log()["status"], "MISSED")
        self.assert_idle()

    def test_cancel_while_ringing(self) -> None:
        phone, caller = self.phone("1001", "ring"), self.caller()
        caller.invite()
        self.assertIsNotNone(caller.wait_for("SIP/2.0 180"))
        caller.cancel()
        self.assertIsNotNone(caller.wait_for("SIP/2.0 200", "1 CANCEL"))
        final = caller.final()
        self.assertIn(" 487 ", final.start_line)
        caller.ack(final)
        self.assertIsNotNone(phone.wait_for("CANCEL"))
        self.assertEqual((self.log()["status"], self.status("1001")), ("MISSED", "IDLE"))
        self.assert_idle()
        stranger = self.caller()
        stranger.cancel()
        self.assertIn(" 481 ", stranger.wait_for("SIP/2.0", "1 CANCEL").start_line)

    def test_phone_answers_too_late_is_hung_up(self) -> None:
        phone, caller = self.phone("1001", "ring"), self.caller()
        caller.invite()
        self.assertIsNotNone(caller.wait_for("SIP/2.0 180"))
        phone.mode = "dead"  # its 200 OK crosses our CANCEL
        caller.cancel()
        self.assertIsNotNone(phone.wait_for("CANCEL"))
        phone.answer()
        self.assertIsNotNone(phone.wait_for("ACK"))
        self.assertIsNotNone(phone.wait_for("BYE"))
        self.assertEqual(self.log()["status"], "MISSED")

    def test_retransmitted_invite_is_one_call(self) -> None:
        phones = [self.phone(e, "ring") for e in DESKS]
        caller = self.caller()
        for _ in range(5):
            caller.invite()
        self.assertIsNotNone(phones[0].wait_for("INVITE"))
        time.sleep(0.2)
        self.assertEqual([len(p.find("INVITE")) for p in phones], [1, 0, 0, 0])
        self.assertEqual(len(self.db.list_call_logs()), 1)

    def test_200_repeated_until_ack_and_dropped_without_ack(self) -> None:
        phone, caller = self.phone("1001"), self.caller()
        caller.invite()
        self.assertIsNotNone(caller.wait_for("SIP/2.0 200", "1 INVITE", count=3))
        self.assertIsNotNone(phone.wait_for("BYE", timeout=6))  # 64*T1 without ACK
        self.assertTrue(wait_until(lambda: self.status("1001") == "IDLE"))

    def test_invite_without_sdp_passes_answer_in_ack(self) -> None:
        phone, caller = self.phone("1001"), self.caller()
        caller.invite(body="")
        final = caller.final()
        self.assertEqual(phone.find("ACK"), [])
        caller.ack(final, SDP.format("late"))
        self.assertIn("s=late", phone.wait_for("ACK").body)

    def test_reinvite_does_not_disturb_call(self) -> None:
        phone, caller, tag = self.answered_call()
        caller.send("INVITE sip:100@vani SIP/2.0", caller.headers("INVITE", 5, to_tag=tag), SDP.format("hold"))
        self.assertIn(" 488 ", caller.wait_for("SIP/2.0", "5 INVITE").start_line)
        self.assertEqual(len(self.router.get_active_calls()), 1)
        self.assertEqual(phone.find("BYE"), [])

    def test_calling_desk_is_busy_and_not_rung(self) -> None:
        desk, other = self.phone("1001"), self.phone("1002")
        desk.send("INVITE sip:100@vani SIP/2.0", [
            ("Via", f"SIP/2.0/UDP {desk.host}:{desk.port};branch=z9hG4bKdesk"), ("From", "<sip:1001@vani>;tag=d"),
            ("To", "<sip:100@vani>"), ("Call-ID", "desk-call"), ("CSeq", "1 INVITE")], SDP.format("desk"))
        self.assertIsNotNone(other.wait_for("INVITE"))
        self.assertTrue(wait_until(lambda: self.status("1002") == "BUSY"))
        self.assertEqual((self.status("1001"), desk.find("INVITE")), ("BUSY", []))
        self.router.hangup_extension("1002")
        self.assertEqual((self.status("1001"), self.status("1002")), ("IDLE", "IDLE"))

    def test_real_call_takes_desk_from_simulation(self) -> None:
        self.db.update_hunt_group("100", member_exts=["1001"])
        self.phone("1001")
        sim = self.router.route_incoming_call("1", "100")
        caller = self.caller()
        caller.invite()
        self.assertIn(" 200 ", caller.final().start_line)
        self.assertEqual(self.log(sim["call_id"])["status"], "COMPLETED")
        self.assertEqual(self.status("1001"), "BUSY")

    def test_phone_unplugged_during_call_ends_offline(self) -> None:
        phone, caller, tag = self.answered_call()
        phone.register(expires=0)
        self.assertEqual(self.status("1001"), "BUSY")
        caller.bye(tag)
        self.assertTrue(wait_until(lambda: self.status("1001") == "OFFLINE"))

    def test_off_loopback_invite_is_challenged(self) -> None:
        phone = self.phone("1001", "ring")
        caller = self.caller("1002")
        with mock.patch("vani.sip_engine._is_loopback", return_value=False):
            caller.invite()
            self.assertIn(" 401 ", caller.final().start_line)
        self.assertEqual(phone.find("INVITE"), [])
        self.assertEqual(self.db.list_call_logs(), [])

    def test_malformed_and_other_requests(self) -> None:
        with SipEndpoint(self.server) as ep:
            for junk in (b"", b"\r\n\r\n", b"\xff\xfe\x00", b"INVITE\r\n\r\n", b"INVITE sip:100@x SIP/2.0\r\nVia: x\r\n\r\n"):
                ep.sock.sendto(junk, self.server)
            base = [("Via", "SIP/2.0/UDP a;branch=z9hG4bKz"), ("From", "<sip:a@b>;tag=1"), ("To", "<sip:b@b>"), ("Call-ID", "x")]
            ep.send("OPTIONS sip:x SIP/2.0", base + [("CSeq", "1 OPTIONS")])
            self.assertIn("CANCEL", ep.wait_for("SIP/2.0 200", "1 OPTIONS").get("allow"))
            ep.send("INFO sip:x SIP/2.0", base + [("CSeq", "2 INFO")])
            self.assertIsNotNone(ep.wait_for("SIP/2.0 405", "2 INFO"))
        self.assertEqual(self.db.list_call_logs(), [])

    def test_50_parallel_sip_calls(self) -> None:
        phones = [self.phone(e) for e in DESKS]
        callers = [self.caller(f"98410{n:05d}") for n in range(50)]
        threads = [threading.Thread(target=c.invite) for c in callers]
        [t.start() for t in threads]
        [t.join() for t in threads]
        finals = [c.final(10) for c in callers]
        for c, f in zip(callers, finals):
            c.ack(f)
        self.assertEqual(Counter(f.start_line.split()[1] for f in finals), {"200": 4, "486": 46})
        self.assertEqual([len({m.call_id for m in p.find("INVITE")}) for p in phones], [1, 1, 1, 1])
        self.assertEqual(len(self.db.list_call_logs(limit=200)), 50)
        for c, f in zip(callers, finals):
            if " 200 " in f.start_line:
                c.bye(extract_tag(f.get("to")))
        self.assertTrue(wait_until(lambda: not self.router.get_active_calls()))
        self.assert_idle()
        # Everything per-call is gone once the SIP retransmission window has passed.
        r = self.router
        self.assertTrue(wait_until(lambda: not r._phone_legs and not r._retransmits, 8))

    def test_stop_releases_everything(self) -> None:
        _, caller, _ = self.answered_call()
        threads = [self.router._thread, self.router._timer_thread]
        self.router.stop_sip_listener()
        self.assertIsNotNone(caller.wait_for("BYE"))
        self.assertFalse(any(t and t.is_alive() for t in threads))
        self.assertEqual(self.status("1001"), "IDLE")
        self.assert_idle()


if __name__ == "__main__":
    unittest.main()
