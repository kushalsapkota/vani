"""AsteriskMonitor against a scripted fake AMI server (no real Asterisk involved)."""

from __future__ import annotations

import logging
import os
import socket
import tempfile
import threading
import time
import unittest

from vani.ami_client import (
    AmiError,
    AsteriskMonitor,
    map_asterisk_state,
    merge_device_states,
    parse_channels_concise,
    parse_pjsip_endpoints_cli,
)
from vani.db import Database

TRUNK = "PJSIP/trunk-1-0000000a"
DESK = "PJSIP/1001-0000000b"
SOFT = "PJSIP/1001-web-0000000c"
T_UID, D_UID, S_UID = "1700000000.10", "1700000000.11", "1700000000.12"


def frame(**fields: str) -> bytes:
    return ("".join(f"{k}: {v}\r\n" for k, v in fields.items()) + "\r\n").encode()


def chan(name: str, uid: str, linked: str = T_UID, prefix: str = "", **extra: str) -> dict[str, str]:
    base = {
        "Channel": name, "ChannelStateDesc": "Ring", "CallerIDNum": "9841000001",
        "CallerIDName": "<unknown>", "Context": "from-trunk", "Exten": "100",
        "Uniqueid": uid, "Linkedid": linked,
    }
    base.update(extra)
    return {prefix + k: v for k, v in base.items()}


class FakeAmi:
    """Speaks enough AMI for the monitor; state and faults are set by the test."""

    def __init__(self) -> None:
        self.endpoints = {"1001": "Not in use", "1001-web": "Unavailable", "1002": "In use"}
        self.channels: list[dict[str, str]] = []
        self.auth_ok = True
        self.mute = False           # accept bytes, never answer
        self.item_offset = 0        # lie about the number of listed items
        self.during_listing = b""   # events injected in the middle of a listing
        self.logins = 0
        self.listings = 0
        self.conns: list[socket.socket] = []
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.conns.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        buf = b""
        try:
            conn.sendall(b"Asterisk Call Manager/9.0.0\r\n")
            while data := conn.recv(4096):
                buf += data
                *blocks, buf = buf.split(b"\r\n\r\n")
                for block in blocks:
                    if not self.mute:
                        msg = dict(l.split(": ", 1) for l in block.decode().split("\r\n"))
                        conn.sendall(self._reply(msg))
        except OSError:
            pass

    def _reply(self, msg: dict[str, str]) -> bytes:
        aid = msg.get("ActionID", "")
        if msg["Action"] == "Login":
            self.logins += 1
            if not self.auth_ok:
                return frame(Response="Error", ActionID=aid, Message="Authentication failed")
            # The first event shares a packet with the login reply, as Asterisk does
            return frame(Response="Success", ActionID=aid) + frame(Event="SuccessfulAuth")
        if msg["Action"] == "PJSIPShowEndpoints":
            self.listings += 1
            out = frame(Response="Success", ActionID=aid, EventList="start")
            for name, state in self.endpoints.items():
                out += frame(Event="EndpointList", ActionID=aid, ObjectName=name, DeviceState=state)
            out += self.during_listing
            return out + frame(Event="EndpointListComplete", ActionID=aid, EventList="Complete",
                               ListItems=str(len(self.endpoints) + self.item_offset))
        if msg["Action"] == "CoreShowChannels":
            out = frame(Response="Success", ActionID=aid, EventList="start")
            for row in self.channels:
                out += frame(Event="CoreShowChannel", ActionID=aid, **row)
            return out + frame(Event="CoreShowChannelsComplete", ActionID=aid,
                               EventList="Complete", ListItems=str(len(self.channels)))
        return frame(Response="Success", ActionID=aid)

    def send(self, data: bytes) -> None:
        self.conns[-1].sendall(data)

    def event(self, name: str, **fields: str) -> None:
        self.send(frame(Event=name, **fields))

    def drop(self) -> None:
        for conn in self.conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.conns.clear()

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        self.drop()


class MonitorCase(unittest.TestCase):
    def setUp(self) -> None:
        logging.getLogger("vani.ami").setLevel(logging.CRITICAL)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(os.path.join(tmp.name, "t.db"))
        self.addCleanup(self.db.close)
        self.writes: list[tuple[str, str]] = []
        original = self.db.set_extension_status

        def recording(ext, status, *args, **kwargs):
            self.writes.append((ext, status))
            return original(ext, status, *args, **kwargs)

        self.db.set_extension_status = recording
        self.ami = FakeAmi()
        self.addCleanup(self.ami.close)
        self.events: list[tuple[str, dict]] = []

    def monitor(self, **kw) -> AsteriskMonitor:
        opts = dict(host="127.0.0.1", port=self.ami.port, secret="x", poll_interval=0.1,
                    ping_interval=0.3, reply_timeout=0.5, stale_after=0.6, max_backoff=0.4,
                    on_change=lambda t, d: self.events.append((t, d)))
        opts.update(kw)
        mon = AsteriskMonitor(self.db, **opts)
        self.addCleanup(mon.stop)
        mon.start()
        return mon

    def wait(self, cond, message: str = "condition", timeout: float = 5.0) -> None:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return
            time.sleep(0.01)
        self.fail(f"timed out waiting for {message}")

    def status(self, ext: str) -> str:
        return self.db.get_extension(ext)["status"]

    def synced(self, **kw) -> AsteriskMonitor:
        mon = self.monitor(**kw)
        self.wait(lambda: mon.last_sync_ok, "first sync")
        return mon

    def call(self, mon: AsteriskMonitor) -> dict:
        calls = mon.get_live_calls()
        self.assertEqual(len(calls), 1, calls)
        return calls[0]


class TestDesks(MonitorCase):
    def test_initial_sync_and_absent_desks_offline(self) -> None:
        self.synced()
        self.wait(lambda: self.status("1002") == "BUSY", "1002 busy")
        self.assertEqual(self.status("1001"), "IDLE")
        self.assertEqual(self.status("1003"), "OFFLINE")  # not known to Asterisk

    def test_softphone_and_phone_merge(self) -> None:
        self.ami.endpoints["1001"] = "Unavailable"
        mon = self.synced()
        self.wait(lambda: self.status("1001") == "OFFLINE", "offline")
        self.ami.event("DeviceStateChange", Device="PJSIP/1001-web", State="INUSE")
        self.wait(lambda: self.status("1001") == "BUSY", "softphone busy")
        self.ami.event("DeviceStateChange", Device="PJSIP/1001", State="NOT_INUSE")
        self.ami.event("DeviceStateChange", Device="PJSIP/1002", State="NOT_INUSE")
        self.wait(lambda: self.status("1002") == "IDLE", "1002 idle")
        self.assertEqual(self.status("1001"), "BUSY")
        desk = mon.snapshot()["desks"]["1001"]
        self.assertEqual((desk["phone"], desk["softphone"]), ("IDLE", "BUSY"))

    def test_writes_only_on_change(self) -> None:
        self.synced(resync_interval=0.2)
        self.wait(lambda: self.status("1002") == "BUSY", "sync")
        self.wait(lambda: self.status("1003") == "OFFLINE", "sync")
        before = len(self.writes)
        listings = self.ami.listings
        self.wait(lambda: self.ami.listings >= listings + 3, "more resyncs")
        self.assertEqual(len(self.writes), before)
        self.assertEqual(len(self.writes), len(set(self.writes)))

    def test_event_during_listing_wins_over_listing(self) -> None:
        self.ami.during_listing = frame(
            Event="DeviceStateChange", Device="PJSIP/1001", State="RINGING")
        self.synced()
        self.wait(lambda: self.status("1002") == "BUSY", "sync")
        self.assertEqual(self.status("1001"), "RINGING")

    def test_db_failure_is_reported_and_recovers(self) -> None:
        mon = self.synced()
        original = self.db.list_extensions

        def broken():
            raise RuntimeError("database is locked")

        self.db.list_extensions = broken
        self.wait(lambda: not mon.last_sync_ok, "db failure visible")
        self.db.list_extensions = original
        self.wait(lambda: mon.last_sync_ok, "db recovery")


class TestFreshness(MonitorCase):
    def test_drop_marks_unknown_then_offline_then_resyncs(self) -> None:
        mon = self.synced()
        self.wait(lambda: self.status("1002") == "BUSY", "sync")
        self.ami.close()
        self.wait(lambda: not mon.last_sync_ok, "unsynced")
        self.assertEqual(mon.snapshot()["desks"]["1002"]["status"], "UNKNOWN")
        self.assertEqual(mon.get_active_channels(), [])
        self.wait(lambda: self.status("1002") == "OFFLINE", "offline when stale")
        self.assertEqual(self.status("1001"), "OFFLINE")
        self.assertIn("unreachable", mon.snapshot()["error"])
        # Asterisk returns on another port with a different state
        self.ami = FakeAmi()
        self.addCleanup(self.ami.close)
        self.ami.endpoints["1002"] = "Not in use"
        mon.port = self.ami.port
        self.wait(lambda: mon.last_sync_ok and self.status("1002") == "IDLE", "recovered")
        self.assertEqual(mon.snapshot()["error"], "")
        flags = [d["synced"] for t, d in self.events if t == "status"]
        self.assertIn(False, flags[flags.index(True):])
        self.assertTrue(flags[-1])

    def test_short_drop_does_not_flap_desks(self) -> None:
        mon = self.synced(stale_after=5.0, max_backoff=0.1)
        self.wait(lambda: self.status("1003") == "OFFLINE", "sync")
        before = list(self.writes)
        self.ami.drop()
        self.wait(lambda: self.ami.logins == 2 and mon.last_sync_ok, "reconnected")
        time.sleep(0.2)
        self.assertEqual(self.writes, before)

    def test_silent_hang_is_detected(self) -> None:
        mon = self.synced()
        self.ami.mute = True  # socket stays open
        self.wait(lambda: self.status("1002") == "OFFLINE", "stale")
        self.assertFalse(mon.last_sync_ok)
        self.ami.mute = False
        self.wait(lambda: mon.last_sync_ok, "recovery")

    def test_freshness_does_not_depend_on_a_live_thread(self) -> None:
        mon = self.synced()
        with mon._lock:
            mon._last_ok -= 60
            self.assertFalse(mon.last_sync_ok)

    def test_idle_connection_stays_fresh(self) -> None:
        mon = self.synced()
        time.sleep(1.5)
        self.assertTrue(mon.last_sync_ok)
        self.assertEqual(self.ami.logins, 1)

    def test_refused_login(self) -> None:
        self.ami.auth_ok = False
        mon = self.monitor()
        self.wait(lambda: self.status("1001") == "OFFLINE", "offline")
        self.assertFalse(mon.last_sync_ok)
        self.assertIn("VANI_AMI_SECRET", mon.snapshot()["error"])

    def test_stop_is_quick(self) -> None:
        mon = self.synced()
        start = time.monotonic()
        mon.stop()
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertFalse(mon.last_sync_ok)

    def test_disabled_without_asterisk(self) -> None:
        old = os.environ.pop("VANI_AMI_HOST", None), os.environ.get("PATH")
        os.environ["PATH"] = ""
        try:
            mon = AsteriskMonitor(self.db)
            mon.start()
        finally:
            os.environ["PATH"] = old[1] or ""
            if old[0]:
                os.environ["VANI_AMI_HOST"] = old[0]
        self.assertFalse(mon.enabled)
        self.assertIsNone(mon._thread)
        self.assertEqual(self.writes, [])


class TestMalformed(MonitorCase):
    def test_garbage_does_not_break_the_stream(self) -> None:
        mon = self.synced()
        listings = self.ami.listings
        self.ami.send(b"\xff\xfe no colon here\r\n\r\n"
                      b"Event: Hangup\r\n\r\n"
                      b"Event: BridgeEnter\r\nChannel: x\r\n\r\n"
                      b"Event: DeviceStateChange\r\n\r\n: :\r\n\r\n")
        self.ami.event("DeviceStateChange", Device="PJSIP/1001", State="RINGING")
        self.wait(lambda: self.status("1001") == "RINGING", "event after garbage")
        self.ami.endpoints["1001"] = "In use"
        self.wait(lambda: self.ami.listings > listings, "corrective resync")
        self.wait(lambda: self.status("1001") == "BUSY", "corrected state")
        self.assertTrue(mon.last_sync_ok)
        self.assertEqual(self.ami.logins, 1)

    def test_split_and_joined_packets(self) -> None:
        self.synced()
        data = (frame(Event="DeviceStateChange", Device="PJSIP/1001", State="INUSE")
                + frame(Event="DeviceStateChange", Device="PJSIP/1002", State="RINGING"))
        for i in range(0, len(data), 7):
            self.ami.send(data[i:i + 7])
            time.sleep(0.002)
        self.wait(lambda: (self.status("1001"), self.status("1002")) == ("BUSY", "RINGING"),
                  "split events")

    def test_incomplete_listing_is_never_trusted(self) -> None:
        self.ami.item_offset = 1
        mon = self.monitor()
        self.wait(lambda: self.ami.listings >= 2, "retry")
        self.assertFalse(mon.last_sync_ok)
        self.assertIn("incomplete", mon.snapshot()["error"])
        self.ami.item_offset = 0
        self.wait(lambda: mon.last_sync_ok, "recovery")

    def test_oversized_message_reconnects(self) -> None:
        mon = self.synced()
        try:
            self.ami.send(b"A" * (1024 * 1024 + 70000))
        except OSError:
            pass
        self.wait(lambda: self.ami.logins >= 2 and mon.last_sync_ok, "reconnected")

    def test_wrong_service_on_port(self) -> None:
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)

        def serve() -> None:
            try:
                while True:
                    c, _ = srv.accept()
                    c.sendall(b"SSH-2.0-OpenSSH\r\n")
            except OSError:
                pass

        threading.Thread(target=serve, daemon=True).start()
        mon = self.monitor(port=srv.getsockname()[1])
        self.wait(lambda: "not an Asterisk manager" in mon.snapshot()["error"], "clear error")
        self.assertFalse(mon.last_sync_ok)


class TestCalls(MonitorCase):
    def ring(self) -> None:
        self.ami.event("Newchannel", **chan(TRUNK, T_UID))
        self.ami.event("DialBegin", **chan(TRUNK, T_UID, Context="hunt-100", Exten="s"),
                       **chan(DESK, D_UID, prefix="Dest", ChannelStateDesc="Down",
                              Context="from-internal", Exten=""))
        self.ami.event("Newstate", **chan(DESK, D_UID, ChannelStateDesc="Ringing",
                                          CallerIDNum="1001", Context="from-internal", Exten=""))

    def answer(self) -> None:
        for name, uid, num in ((DESK, D_UID, "1001"), (TRUNK, T_UID, "9841000001")):
            self.ami.event("BridgeEnter", BridgeUniqueid="b1",
                           **chan(name, uid, ChannelStateDesc="Up", CallerIDNum=num,
                                  Context="hunt-100", Exten="s"))

    def test_lifecycle(self) -> None:
        mon = self.synced()
        self.ami.event("Newchannel", **chan(TRUNK, T_UID))
        self.wait(lambda: mon.get_live_calls(), "call")
        call = self.call(mon)
        self.assertEqual((call["state"], call["caller"], call["dialed"], call["kind"], call["desk"]),
                         ("WAITING", "9841000001", "100", "inbound", ""))
        self.assertEqual(mon.snapshot()["waiting"], 1)
        self.ring()
        self.wait(lambda: self.call(mon)["state"] == "RINGING", "ringing")
        self.assertEqual(self.call(mon)["ringing"], ["1001"])
        with mon._lock:  # the caller has been waiting for 7 seconds
            mon._call_meta[T_UID]["started_at"] -= 7
            mon._call_meta[T_UID]["waiting_since"] -= 7
        self.assertIn(self.call(mon)["waiting_sec"], (7, 8))
        self.answer()
        self.wait(lambda: self.call(mon)["state"] == "TALKING", "talking")
        call = self.call(mon)
        self.assertEqual((call["desk"], call["peer"], call["dialed"]), ("1001", "9841000001", "100"))
        self.assertIn(call["waiting_sec"], (7, 8))
        self.assertEqual(mon.snapshot()["desks"]["1001"]["peer"], "9841000001")
        self.assertEqual(mon.snapshot()["waiting"], 0)
        rows = {r["channel"]: r for r in mon.get_active_channels()}
        self.assertEqual(rows[DESK]["peer_channels"], [TRUNK])
        self.assertEqual(rows[TRUNK]["caller_id"], "9841000001")

        # The desk drops out while the caller is still there: waiting again, from now
        self.ami.event("BridgeLeave", BridgeUniqueid="b1", **chan(DESK, D_UID))
        self.ami.event("Hangup", **chan(DESK, D_UID))
        self.wait(lambda: self.call(mon)["state"] == "WAITING", "waiting again")
        self.assertLessEqual(self.call(mon)["waiting_sec"], 1)
        self.ami.event("Hangup", **chan(TRUNK, T_UID))
        self.ami.event("DialEnd", **chan(TRUNK, T_UID), **chan(DESK, D_UID, prefix="Dest"))
        self.wait(lambda: not mon.get_live_calls(), "ended")
        self.wait(lambda: [d for t, d in self.events if t == "call"][-1]["action"] == "ended", "event")
        actions = [d["action"] for t, d in self.events if t == "call"]
        self.assertEqual((actions[0], actions.count("started"), actions.count("ended")),
                         ("started", 1, 1))

    def test_unrelated_calls_are_kept_apart(self) -> None:
        mon = self.synced()
        self.ring()
        self.answer()
        other, uid = "PJSIP/trunk-1-0000000f", "1700000000.20"
        self.ami.event("Newchannel", **chan(other, uid, linked=uid, CallerIDNum="9800000000"))
        self.wait(lambda: len(mon.get_live_calls()) == 2, "two calls")
        self.wait(lambda: mon.get_live_calls()[1]["state"] == "TALKING", "talking")
        waiting, talking = mon.get_live_calls()
        self.assertEqual((waiting["caller"], waiting["desk"]), ("9800000000", ""))
        self.assertEqual((talking["peer"], talking["desk"]), ("9841000001", "1001"))

    def test_softphone_answer_is_the_same_desk(self) -> None:
        mon = self.synced()
        self.ami.event("Newchannel", **chan(TRUNK, T_UID))
        for name, uid in ((SOFT, S_UID), (TRUNK, T_UID)):
            self.ami.event("BridgeEnter", BridgeUniqueid="b", **chan(name, uid))
        self.wait(lambda: self.call(mon)["state"] == "TALKING" if mon.get_live_calls() else False, "talk")
        self.assertEqual(self.call(mon)["desk"], "1001")

    def test_peer_found_through_local_channel(self) -> None:
        mon = self.synced()
        one, two = "Local/1001@from-internal-00000001;1", "Local/1001@from-internal-00000001;2"
        for name, uid, bridge in ((TRUNK, T_UID, "x"), (one, "1700000000.31", "x"),
                                  (two, "1700000000.32", "y"), (DESK, D_UID, "y")):
            self.ami.event("BridgeEnter", BridgeUniqueid=bridge, **chan(name, uid))
        self.wait(lambda: len(mon.get_active_channels()) == 4, "channels")
        rows = {r["channel"]: r for r in mon.get_active_channels()}
        self.assertEqual(rows[DESK]["peer_channels"], [TRUNK])

    def test_calls_missed_during_a_drop_are_corrected(self) -> None:
        mon = self.synced(stale_after=5.0)
        self.ring()
        self.wait(lambda: mon.get_live_calls(), "call")
        # During the outage that call ended and another one was answered
        uid, leg = "1700000000.40", "1700000000.41"
        self.ami.channels = [
            chan("PJSIP/trunk-1-00000028", uid, linked=uid, CallerIDNum="9811111111",
                 Context="hunt-101", Exten="s", BridgeId="z", Duration="00:01:05"),
            chan("PJSIP/1002-00000029", leg, linked=uid, BridgeId="z", Duration="00:00:50"),
        ]
        self.ami.drop()
        self.wait(lambda: [c["caller"] for c in mon.get_live_calls()] == ["9811111111"], "resync")
        call = self.call(mon)
        self.assertEqual((call["dialed"], call["desk"], call["state"]), ("101", "1002", "TALKING"))
        self.assertIn(call["duration_sec"], range(65, 70))
        self.assertIsNone(call["waiting_sec"])  # answered before we could see it
        ended = lambda: [d["call"]["call_id"] for t, d in self.events
                         if t == "call" and d["action"] == "ended"]
        self.wait(lambda: ended() == [T_UID], "ended event")

    def test_waiting_time_survives_reconnect(self) -> None:
        mon = self.synced(stale_after=5.0)
        self.ring()
        self.wait(lambda: mon.get_live_calls(), "call")
        with mon._lock:
            mon._call_meta[T_UID]["waiting_since"] -= 30
        self.ami.channels = [chan(TRUNK, T_UID, Context="hunt-100", Exten="s", Duration="00:00:01")]
        self.ami.drop()
        self.wait(lambda: self.ami.logins == 2 and mon.last_sync_ok, "reconnected")
        self.assertGreaterEqual(self.call(mon)["waiting_sec"], 30)

    def test_failing_callback_does_not_stop_monitoring(self) -> None:
        def broken(kind, data):
            raise RuntimeError("hub down")

        self.synced(on_change=broken)
        self.ami.event("DeviceStateChange", Device="PJSIP/1001", State="INUSE")
        self.wait(lambda: self.status("1001") == "BUSY", "state applied")


class TestCli(MonitorCase):
    ENDPOINTS = (" Endpoint:  <Endpoint/CID.....................................>  <State.....>  <Channels.>\n"
                 " Endpoint:  1001/1001        Unavailable   0 of inf\n"
                 " Endpoint:  1001-web/1001    In use        1 of inf\n")
    CHANNELS = (f"{TRUNK}!hunt-100!s!7!Up!Dial!PJSIP/1001&PJSIP/1001-web,12,tT!98!41!!!3!20!br!{T_UID}\n"
                f"{SOFT}!from-internal!!1!Up!AppDial!(Outgoing Line)!1001!!!3!9!br!{S_UID}\n")

    def test_fallback_when_manager_login_is_refused(self) -> None:
        self.ami.auth_ok = False
        alive = [True]

        def cli(command: str) -> str:
            if not alive[0]:
                raise AmiError("Asterisk is not running")
            return self.ENDPOINTS if "endpoints" in command else self.CHANNELS

        mon = self.monitor(cli_runner=cli)
        self.wait(lambda: mon.last_sync_ok and self.status("1001") == "BUSY", "cli sync")
        snap = mon.snapshot()
        self.assertEqual(snap["mode"], "cli")
        self.assertIn("VANI_AMI_SECRET", snap["error"])
        call = self.call(mon)
        self.assertEqual((call["caller"], call["desk"], call["dialed"], call["state"]),
                         ("98!41", "1001", "100", "TALKING"))
        alive[0] = False
        self.wait(lambda: not mon.last_sync_ok, "cli failure visible")
        self.wait(lambda: self.status("1001") == "OFFLINE", "offline")
        self.ami.auth_ok = alive[0] = True
        self.wait(lambda: mon.last_sync_ok and mon.snapshot()["mode"] == "ami", "back to AMI")

    def test_state_strings(self) -> None:
        text = "".join(f" Endpoint:  {n}/{n}   {s}    0 of inf\n" for n, s in (
            ("1", "Not in use"), ("2", "Ring+Inuse"), ("3", "On Hold"), ("4", "Unknown"),
            ("5", "Unavailable"), ("6", "Busy")))
        self.assertEqual(parse_pjsip_endpoints_cli(text), {
            "1": "IDLE", "2": "RINGING", "3": "BUSY", "4": "OFFLINE", "5": "OFFLINE", "6": "BUSY"})
        for raw, want in (("NOT_INUSE", "IDLE"), ("INUSE", "BUSY"), ("RINGINUSE", "RINGING"),
                          ("ONHOLD", "BUSY"), ("UNAVAILABLE", "OFFLINE"), ("UNKNOWN", "OFFLINE")):
            self.assertEqual(map_asterisk_state(raw), want)

    def test_merge(self) -> None:
        self.assertEqual(merge_device_states({"1": "OFFLINE", "1-web": "IDLE", "2-web": "RINGING",
                                              "2": "BUSY"}), {"1": "IDLE", "2": "RINGING"})

    def test_concise_short_lines_ignored(self) -> None:
        self.assertEqual(parse_channels_concise("a!b!c\n\nNo such command\n"), [])


if __name__ == "__main__":
    unittest.main()
