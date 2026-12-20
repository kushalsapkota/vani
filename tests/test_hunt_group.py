"""Automated tests for Vani sequential hunt-group, SIP UDP engine, Asterisk config, and HTTP API."""

from __future__ import annotations

import base64
import json
import os
import socket
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid

from vani.ami_client import parse_pjsip_endpoints_cli
from vani.asterisk_gen import render_extensions_conf, render_pjsip_conf
from vani.db import Database
from vani.server import create_server
from vani.sip_engine import HuntGroupRouter
from vani.transcriber import analyze_emergency_text


def send_sip_udp(host: str, port: int, payload: str) -> str:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2.0)
    try:
        sock.sendto(payload.encode("utf-8"), (host, port))
        resp, _ = sock.recvfrom(4096)
        text = resp.decode("utf-8", errors="replace")
        # If provisional 100 Trying arrives first, read the final response
        if text.startswith("SIP/2.0 100"):
            resp2, _ = sock.recvfrom(4096)
            text = resp2.decode("utf-8", errors="replace")
        return text
    finally:
        sock.close()


class TestVaniHuntGroup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "vani_test.db")
        self.ast_dir = os.path.join(self.tmpdir.name, "asterisk")
        self.db = Database(self.db_path)
        self.router = HuntGroupRouter(self.db)

    def tearDown(self) -> None:
        self.router.stop_sip_listener()
        self.db.close()
        self.tmpdir.cleanup()

    def test_sequential_failover_phone1_to_2_to_3(self) -> None:
        # Call 1 -> Phone 1 (1001)
        r1 = self.router.route_incoming_call("9841000001", "100")
        self.assertEqual(r1["status"], "ANSWERED")
        self.assertEqual(r1["answered_by"], "1001")

        # Call 2 while 1001 is talking -> Phone 2 (1002)
        r2 = self.router.route_incoming_call("9841000002", "100")
        self.assertEqual(r2["status"], "ANSWERED")
        self.assertEqual(r2["answered_by"], "1002")
        self.assertEqual(r2["hops"][0]["result"], "SKIPPED_BUSY")
        self.assertEqual(r2["hops"][1]["result"], "ANSWERED")

        # Call 3 while 1001 & 1002 talking -> Phone 3 (1003)
        r3 = self.router.route_incoming_call("9841000003", "100")
        self.assertEqual(r3["status"], "ANSWERED")
        self.assertEqual(r3["answered_by"], "1003")

        # Call 4 -> Phone 4 (1004)
        r4 = self.router.route_incoming_call("9841000004", "100")
        self.assertEqual(r4["status"], "ANSWERED")
        self.assertEqual(r4["answered_by"], "1004")

        # Call 5 -> all busy
        r5 = self.router.route_incoming_call("9841000005", "100")
        self.assertEqual(r5["status"], "BUSY_ALL")
        self.assertEqual(r5["answered_by"], "")

        # Hang up Phone 1 (1001) -> next call goes back to 1001
        self.router.hangup_extension("1001")
        r6 = self.router.route_incoming_call("9841000006", "100")
        self.assertEqual(r6["status"], "ANSWERED")
        self.assertEqual(r6["answered_by"], "1001")

    def test_reorder_hunt_group_priority(self) -> None:
        self.db.update_hunt_group("100", member_exts=["1003", "1002", "1001", "1004"])
        r1 = self.router.route_incoming_call("9841111111", "100")
        self.assertEqual(r1["answered_by"], "1003")
        r2 = self.router.route_incoming_call("9841111112", "100")
        self.assertEqual(r2["answered_by"], "1002")

    def test_asterisk_config_generation(self) -> None:
        pjsip = render_pjsip_conf(self.db)
        exts = render_extensions_conf(self.db)
        self.assertIn("[1001]", pjsip)
        self.assertIn("device_state_busy_at=1", pjsip)
        self.assertIn("[hunt-100]", exts)
        self.assertIn("Dial(PJSIP/1001&PJSIP/1001-web,12,tT)", exts)
        self.assertIn("Dial(PJSIP/1002&PJSIP/1002-web,12,tT)", exts)
        self.assertIn("Dial(PJSIP/1003&PJSIP/1003-web,12,tT)", exts)
        self.assertIn("MixMonitor(", exts)
        self.assertIn("HUNT_ROUND", exts)

    def test_asterisk_pjsip_cli_state_parsing(self) -> None:
        sample = (
            " Endpoint:  1001/1001    Not in use    0 of 1\n"
            " Endpoint:  1002/1002    In use        1 of 1\n"
            " Endpoint:  1003/1003    Ringing       0 of 1\n"
            " Endpoint:  1004/1004    Unavailable   0 of 1\n"
        )
        parsed = parse_pjsip_endpoints_cli(sample)
        self.assertEqual(parsed["1001"], "IDLE")
        self.assertEqual(parsed["1002"], "BUSY")
        self.assertEqual(parsed["1003"], "RINGING")
        self.assertEqual(parsed["1004"], "OFFLINE")

    def test_real_sip_udp_register_invite_and_bye(self) -> None:
        port = self.router.start_sip_listener("127.0.0.1", 0)

        # Register 1001 via real SIP UDP
        reg_pkt = (
            f"REGISTER sip:127.0.0.1:{port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9hG4bK-reg1\r\n"
            f"From: <sip:1001@127.0.0.1>;tag=t1\r\n"
            f"To: <sip:1001@127.0.0.1>\r\n"
            f"Call-ID: reg-1001\r\n"
            f"CSeq: 1 REGISTER\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        reg_resp = send_sip_udp("127.0.0.1", port, reg_pkt)
        self.assertTrue(reg_resp.startswith("SIP/2.0 200 OK"), reg_resp)

        # Send 4 simultaneous INVITEs to 100 (Nepal Police)
        call_ids = []
        for i in range(4):
            cid = f"sip-call-{uuid.uuid4().hex[:6]}"
            call_ids.append(cid)
            inv = (
                f"INVITE sip:100@127.0.0.1:{port} SIP/2.0\r\n"
                f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9hG4bK-inv{i}\r\n"
                f"From: <sip:98410000{i}@127.0.0.1>;tag=c{i}\r\n"
                f"To: <sip:100@127.0.0.1>\r\n"
                f"Call-ID: {cid}\r\n"
                f"CSeq: 1 INVITE\r\n"
                f"Content-Length: 0\r\n\r\n"
            )
            resp = send_sip_udp("127.0.0.1", port, inv)
            self.assertTrue(resp.startswith("SIP/2.0 200 OK"), f"Call {i} failed: {resp}")

        # 5th simultaneous INVITE -> 486 Busy Here
        inv5 = (
            f"INVITE sip:100@127.0.0.1:{port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9hG4bK-inv5\r\n"
            f"From: <sip:9841000099@127.0.0.1>;tag=c5\r\n"
            f"To: <sip:100@127.0.0.1>\r\n"
            f"Call-ID: sip-call-busy5\r\n"
            f"CSeq: 1 INVITE\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        resp5 = send_sip_udp("127.0.0.1", port, inv5)
        self.assertTrue(resp5.startswith("SIP/2.0 486 Busy Here"), resp5)

        # Hang up first call via BYE
        bye1 = (
            f"BYE sip:100@127.0.0.1:{port} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP 127.0.0.1:5099;branch=z9hG4bK-bye1\r\n"
            f"From: <sip:984100000@127.0.0.1>;tag=c0\r\n"
            f"To: <sip:100@127.0.0.1>\r\n"
            f"Call-ID: {call_ids[0]}\r\n"
            f"CSeq: 2 BYE\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        bye_resp = send_sip_udp("127.0.0.1", port, bye1)
        self.assertTrue(bye_resp.startswith("SIP/2.0 200 OK"), bye_resp)
        ext1001 = self.db.get_extension("1001")
        self.assertEqual(ext1001["status"], "IDLE")

    def test_http_api_end_to_end(self) -> None:
        os.environ["VANI_QUIET_LOGS"] = "1"
        httpd, ctx = create_server(
            host="127.0.0.1",
            http_port=0,
            sip_port=0,
            db_path=self.db_path,
            asterisk_dir=self.ast_dir,
            enable_sip_listener=False,
        )
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as r:
                status = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(status["extensions"]), 4)
            self.assertEqual(status["hunt_groups"][0]["number"], "100")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/simulate/call",
                data=json.dumps({"caller": "9851000100", "dialed_number": "100"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                sim = json.loads(r.read().decode("utf-8"))
            self.assertEqual(sim["answered_by"], "1001")
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.db.close()

    def test_production_auth_and_healthcheck(self) -> None:
        os.environ["VANI_QUIET_LOGS"] = "1"
        httpd, ctx = create_server(
            host="127.0.0.1",
            http_port=0,
            sip_port=0,
            db_path=self.db_path,
            asterisk_dir=self.ast_dir,
            enable_sip_listener=False,
            admin_user="admin",
            admin_pass="np-secret-100",
        )
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            # /health must work without auth for Docker HEALTHCHECK
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health") as r:
                health = json.loads(r.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")

            # /api/status without auth must return 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status")
            self.assertEqual(cm.exception.code, 401)

            # /api/status with valid Basic Auth succeeds
            token = base64.b64encode(b"admin:np-secret-100").decode("ascii")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status",
                headers={"Authorization": f"Basic {token}"},
            )
            with urllib.request.urlopen(req) as r:
                status = json.loads(r.read().decode("utf-8"))
            self.assertTrue(status["auth_enabled"])
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.db.close()

    def test_nepali_triage_urgency_and_queue_order(self) -> None:
        # Low/medium complaint vs critical fire in Nepali
        low = analyze_emergency_text("सडकमा हल्ला भइरहेको छ")
        crit = analyze_emergency_text("बानेश्वरमा ठूलो आगो लागेको छ, छिटो बचाउनुहोस्")
        self.assertGreater(crit["urgency_score"], low["urgency_score"])
        self.assertEqual(crit["urgency_level"], "CRITICAL")
        self.assertEqual(crit["category"], "FIRE")

        self.db.add_triage_note(
            call_id="c-low",
            caller="9841000010",
            transcript_ne="सडकमा हल्ला छ",
            summary="Noise complaint",
            category=low["category"],
            urgency_score=low["urgency_score"],
            urgency_level=low["urgency_level"],
        )
        self.db.add_triage_note(
            call_id="c-crit",
            caller="9841000020",
            transcript_ne="आगो लागेको छ",
            summary="Fire emergency",
            category=crit["category"],
            urgency_score=crit["urgency_score"],
            urgency_level=crit["urgency_level"],
        )
        queue = self.db.list_triage_notes()
        # Critical fire call must be ranked first even though it arrived second
        self.assertEqual(queue[0]["call_id"], "c-crit")
        self.assertEqual(queue[1]["call_id"], "c-low")

    def test_triage_api_ingest_claim_resolve(self) -> None:
        os.environ["VANI_QUIET_LOGS"] = "1"
        httpd, ctx = create_server(
            host="127.0.0.1",
            http_port=0,
            sip_port=0,
            db_path=self.db_path,
            asterisk_dir=self.ast_dir,
            enable_sip_listener=False,
        )
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/triage/ingest",
                data=json.dumps(
                    {
                        "caller": "9841555666",
                        "dialed_number": "100",
                        "nepali_text": "यहाँ दुर्घटना भयो, रगत बगिरहेको छ",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as r:
                res = json.loads(r.read().decode("utf-8"))
            note = res["triage_note"]
            self.assertEqual(note["urgency_level"], "CRITICAL")

            claim_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/triage/{note['id']}/claim",
                data=json.dumps({"assigned_ext": "1001"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(claim_req) as r:
                claimed = json.loads(r.read().decode("utf-8"))
            self.assertEqual(claimed["triage_note"]["status"], "ASSIGNED")

            # Toggle AI speech OFF -> regenerates extensions.conf without Playback/Record on 100
            tog_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/settings/ai-triage",
                data=json.dumps({"enabled": False}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(tog_req) as r:
                tog = json.loads(r.read().decode("utf-8"))
            self.assertFalse(tog["ai_triage_enabled"])
            conf_text = render_extensions_conf(ctx.db)
            sec_100 = conf_text.split("exten => 100,1,", 1)[1].split("exten => 101,1,", 1)[0]
            self.assertNotIn("vani-greeting", sec_100)

            # Check call_stats & reports in /api/status and /api/reports
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as r:
                st = json.loads(r.read().decode("utf-8"))
            self.assertEqual(st["call_stats"]["triage_total"], 1)

            # Ingest second call from same caller -> triggers repeated caller in /api/reports
            req2 = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/triage/ingest",
                data=json.dumps(
                    {
                        "caller": "9841555666",
                        "dialed_number": "100",
                        "nepali_text": "छिटो आउनुहोस्",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req2).close()
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/reports") as r:
                rep = json.loads(r.read().decode("utf-8"))
            self.assertEqual(rep["repeat_caller_count"], 1)
            self.assertEqual(rep["repeated_callers"][0]["caller"], "9841555666")
            self.assertEqual(rep["repeated_callers"][0]["total_calls"], 2)

            # Check Clean Phone (/phone) and forward presets API
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/phone") as r:
                phone_html = r.read().decode("utf-8")
            self.assertIn("Vani Clean Phone", phone_html)
            self.assertIn("3-Way Conference", phone_html)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/wallboard") as r:
                wb_html = r.read().decode("utf-8")
            self.assertIn("VANI CONTROL ROOM WALLBOARD", wb_html)

            conf_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/calls/conference",
                data=json.dumps({"ext": "1001", "target": "101"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(conf_req) as r:
                conf_res = json.loads(r.read().decode("utf-8"))
            self.assertTrue(conf_res["room"].startswith("8"))

            spy_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/calls/spy",
                data=json.dumps({"supervisor_ext": "1004", "target_ext": "1001", "mode": "whisper"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(spy_req) as r:
                spy_res = json.loads(r.read().decode("utf-8"))
            self.assertEqual(spy_res["feature_code"], "*821001")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/forward-presets") as r:
                presets = json.loads(r.read().decode("utf-8"))["forward_presets"]
            self.assertTrue(any(p["target_number"] == "101" for p in presets))

            # Recording management: date folder listing, streaming, path traversal guard, delete
            rec_dir = os.path.join(self.tmpdir.name, "recordings")
            os.environ["VANI_RECORDINGS_DIR"] = rec_dir
            day_dir = os.path.join(rec_dir, "2026-12-19")
            os.makedirs(day_dir, exist_ok=True)
            sample_wav = os.path.join(day_dir, "9841000100-100_20261219-194613.wav")
            with open(sample_wav, "wb") as f:
                f.write(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00\x40\x1f\x00\x00\x80\x3e\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recordings?date=2026-12-19") as r:
                recs = json.loads(r.read().decode("utf-8"))
            self.assertEqual(recs["dates"][0]["date"], "2026-12-19")
            self.assertEqual(len(recs["recordings"]), 1)

            # Test organize & file-manager browse
            org_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/recordings/organize",
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(org_req) as r:
                org = json.loads(r.read().decode("utf-8"))
            self.assertEqual(org["moved"], 1)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recordings/browse?mode=weekly") as r:
                br = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(br["folders"]), 1)
            week_path = br["folders"][0]["path"]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recordings/browse?path={week_path}") as r:
                br2 = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(br2["folders"]), 1)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recordings?date=") as r:
                recs2 = json.loads(r.read().decode("utf-8"))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{recs2['recordings'][0]['url']}") as r:
                self.assertEqual(r.status, 200)
                self.assertTrue(r.read().startswith(b"RIFF"))

            with self.assertRaises(urllib.error.HTTPError) as cm_trav:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recordings/file?path=../vani_test.db")
            self.assertEqual(cm_trav.exception.code, 404)

            del_req = urllib.request.Request(
                f"http://127.0.0.1:{port}{recs2['recordings'][0]['url']}",
                method="DELETE",
            )
            with urllib.request.urlopen(del_req) as r:
                self.assertEqual(r.status, 200)
        finally:
            httpd.shutdown()
            httpd.server_close()
            ctx.db.close()


if __name__ == "__main__":
    unittest.main()
