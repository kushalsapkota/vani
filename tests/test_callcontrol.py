"""CallControl against a fake AMI server on a real TCP socket.

The fake keeps a table of channels and applies BlindTransfer/Redirect/Hangup to
it, so tests can assert that every channel not meant to be touched is unchanged.
It encodes our understanding of AMI; it does not prove real Asterisk agrees.
"""

import copy
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vani import callcontrol as cc
from vani.db import Database


def chan(name, bridge="", state="Up", context="from-internal", exten="100", uid=None, linked=None,
         connected=""):
    uid = uid or name
    return {
        "Channel": name, "ChannelStateDesc": state, "Context": context, "Exten": exten,
        "Uniqueid": uid, "Linkedid": linked or uid, "ConnectedLineNum": connected,
        "BridgeId": bridge,
    }


class FakeAmi:
    def __init__(self, channels=(), states=None):
        self.channels = {c["Channel"]: dict(c) for c in channels}
        self.states = states or {}
        self.secret = "s3cret"
        self.log = []  # every action received after login
        self.deny = set()  # actions this login lacks permission for
        self.silent = set()  # actions that never get an answer
        self.drop = set()  # actions answered by closing the connection
        self.stuck = False  # accept moves without carrying them out
        self.caller_leaves = False  # the moved peer hangs up during the move
        self.before_change = None  # hook run just before a change is applied
        self.noise = False
        self.truncate = False
        self.banner = b"Asterisk Call Manager/9.0.0\r\n"
        self.lock = threading.Lock()
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        # shutdown() wakes the accept() that would otherwise keep listening
        try:
            self.srv.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.srv.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            with conn:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.sendall(self.banner)
                buf = b""
                while True:
                    while b"\r\n\r\n" not in buf:
                        data = conn.recv(4096)
                        if not data:
                            return
                        buf += data
                    block, _, buf = buf.partition(b"\r\n\r\n")
                    act = dict(line.split(": ", 1) for line in block.decode().split("\r\n"))
                    if not self._handle(conn, act):
                        return
        except OSError:
            pass

    def _move(self, names, context, exten):
        for name in names:
            if not self.stuck:
                self.channels[name].update(Context=context, Exten=exten, BridgeId=f"new-{exten}")

    def _handle(self, conn, act):
        name, aid = act["Action"], act.get("ActionID")

        def send(*pairs, aid=aid):
            pairs = [pairs[0], ("ActionID", aid), *pairs[1:]]
            data = "".join(f"{k}: {v}\r\n" for k, v in pairs).encode() + b"\r\n"
            # Split mid-message so the client has to reassemble.
            conn.sendall(data[:7])
            conn.sendall(data[7:])

        def ok(message="ok"):
            send(("Response", "Success"), ("Message", message))

        def error(message):
            send(("Response", "Error"), ("Message", message))

        if name == "Logoff":
            return False
        if name == "Login":
            if act["Secret"] != self.secret:
                error("Authentication failed")
                return False
            ok("Authentication accepted")
            conn.sendall(b"Event: FullyBooted\r\nStatus: Fully Booted\r\n\r\n")
            return True
        with self.lock:
            self.log.append(act)
            if name in self.drop:
                return False
            if name in self.silent:
                return True
            if self.noise:
                send(("Response", "Error"), ("Message", "someone else's"), aid="other-1")
                send(("Event", "CoreShowChannel"), ("Channel", "PJSIP/9999-0000ffff"), aid="other-1")
            if self.before_change and name in ("BlindTransfer", "Redirect", "Hangup"):
                self.before_change()
            if name in self.deny:
                error("Permission denied")
            elif name == "ListCommands":
                names = {"Redirect", "Originate", "Hangup", "BlindTransfer"} - self.deny
                send(("Response", "Success"), *[(n, "help (Priv: x)") for n in sorted(names)])
            elif name == "CoreShowChannels":
                send(("Response", "Success"), ("EventList", "start"))
                rows = list(self.channels.values())
                for row in rows[:-1] if self.truncate else rows:
                    send(("Event", "CoreShowChannel"), *row.items())
                send(("Event", "CoreShowChannelsComplete"), ("EventList", "Complete"),
                     ("ListItems", len(rows)))
            elif name == "PJSIPShowEndpoints":
                send(("Response", "Success"), ("EventList", "start"))
                for ep, state in self.states.items():
                    send(("Event", "EndpointList"), ("ObjectName", ep), ("DeviceState", state))
                send(("Event", "EndpointListComplete"), ("EventList", "Complete"),
                     ("ListItems", len(self.states)))
            elif name == "BlindTransfer":
                own = self.channels.get(act["Channel"])
                if own is None:
                    error("Channel specified does not exist")
                elif not own["BridgeId"]:
                    error("Transfer invalid")
                else:
                    peers = [n for n, c in self.channels.items()
                             if c["BridgeId"] == own["BridgeId"] and c is not own]
                    self._move(peers, act["Context"], act["Exten"])
                    if not self.stuck:
                        del self.channels[act["Channel"]]
                    if self.caller_leaves:
                        for peer in peers:
                            del self.channels[peer]
                    ok("Transfer succeeded")
            elif name == "Redirect":
                wanted = [act["Channel"], act["ExtraChannel"]]
                if any(c not in self.channels for c in wanted):
                    error("Channel does not exist")
                else:
                    self._move(wanted, act["Context"], act["Exten"])
                    if self.caller_leaves:
                        del self.channels[act["ExtraChannel"]]
                    ok("Redirect successful")
            elif name == "Hangup":
                if self.channels.pop(act["Channel"], None):
                    ok("Channel Hungup")
                else:
                    error("No such channel")
            elif name == "Originate":
                ok("Originate successfully queued")
            else:
                error("Invalid/unknown command")
        return True

    def sent(self, *names):
        return [a for a in self.log if a["Action"] in names]


class FakeDb:
    def __init__(self):
        self.trunks = [{"id": 1, "enabled": 1}]

    def list_extensions(self):
        return [{"ext": e, "enabled": e != "1009"}
                for e in ("1001", "1002", "1003", "1004", "1005", "1009")]

    def list_hunt_groups(self):
        return [
            {"number": "100", "enabled": 1, "members": [{"ext": "1001", "enabled": 1}]},
            {"number": "101", "enabled": 1, "members": [{"ext": "1002", "enabled": 1},
                                                        {"ext": "1005", "enabled": 1}]},
            {"number": "103", "enabled": 0, "members": []},
        ]

    def list_trunks(self):
        return self.trunks


# Several simultaneous calls. 1001's is listed neither first nor last.
OWN, CITIZEN = "PJSIP/1001-0000000b", "PJSIP/trunk-1-0000000a"
BUSY_FLOOR = [
    chan("PJSIP/trunk-1-00000001", "b-other", linked="L1"),
    chan("PJSIP/1002-00000002", "b-other", linked="L1"),
    chan(CITIZEN, "b-1001", uid="cit.1", linked="L2"),
    chan(OWN, "b-1001", uid="own.1", linked="L2"),
    chan("PJSIP/trunk-1-00000010", "b-web", linked="L3"),
    chan("PJSIP/1003-web-00000011", "b-web", linked="L3"),
    chan("PJSIP/trunk-1-00000020"),  # caller still waiting in the hunt
    chan("PJSIP/10010-00000030", "b-long", linked="L5"),  # prefix of 1001, not 1001
    chan("PJSIP/trunk-1-00000031", "b-long", linked="L5"),
]
STATES = {
    "1001": "In use", "1001-web": "Unavailable", "1002": "In use", "1002-web": "Unavailable",
    "1003": "Unavailable", "1003-web": "In use", "1004": "Not in use", "1004-web": "Unavailable",
    "1005": "Unavailable", "1005-web": "Unavailable",
}
CHANGES = ("BlindTransfer", "Redirect", "Originate", "Hangup")


class Base(unittest.TestCase):
    def setUp(self):
        self.use(BUSY_FLOOR)

    def use(self, channels):
        self.ami = FakeAmi(channels, dict(STATES))
        self.addCleanup(self.ami.close)
        self.before = copy.deepcopy(self.ami.channels)
        self.secret = "s3cret"
        self.ctl = cc.CallControl(FakeDb(), self.client, verify_timeout=0.3)

    def client(self, timeout=0.6):
        return cc.AmiClient(port=self.ami.port, secret=self.secret, timeout=timeout)

    def changed(self):
        return {n for n in self.before if self.ami.channels.get(n) != self.before[n]}

    def assertUntouched(self):
        self.assertEqual(self.ami.sent(*CHANGES), [])
        self.assertEqual(self.changed(), set())

    def refused(self, error, fn, *args, **kw):
        with self.assertRaises(error) as ctx:
            fn(*args, **kw)
        self.assertUntouched()
        return ctx.exception


class AmiClientTest(Base):
    def test_ignores_foreign_messages(self):
        self.ami.noise = True
        with self.client() as ami:
            rows = ami.list("CoreShowChannels", "CoreShowChannel", "CoreShowChannelsComplete")
            self.assertEqual(len(rows), len(BUSY_FLOOR))
            self.assertEqual(ami.action("Hangup", Channel=OWN)["response"], "Success")

    def test_login_failure(self):
        self.secret = "wrong"
        with self.assertRaises(cc.AmiLoginError) as ctx:
            self.client().connect()
        self.assertNotIn("wrong", str(ctx.exception))
        self.refused(cc.PhoneSystemUnavailable, self.ctl.transfer, "1001", "1004")

    def test_wrong_service_on_port(self):
        self.ami.banner = b"SSH-2.0-OpenSSH\r\n"
        with self.assertRaises(cc.AmiProtocolError):
            self.client().connect()

    def test_connection_refused(self):
        self.ami.close()
        with self.assertRaises(cc.AmiConnectionError):
            self.client().connect()
        with self.assertRaises(cc.PhoneSystemUnavailable) as ctx:
            self.ctl.hangup("1001")
        self.assertEqual(ctx.exception.status, 503)

    def test_timeout_closes_the_connection(self):
        self.ami.silent = {"Ping"}
        with self.client(0.3) as ami:
            start = time.monotonic()
            with self.assertRaises(cc.AmiTimeout):
                ami.action("Ping")
            self.assertLess(time.monotonic() - start, 1)
            with self.assertRaises(cc.AmiConnectionError):
                ami.action("Ping")

    def test_timeout_is_overall_even_while_data_keeps_arriving(self):
        ours, theirs = socket.socketpair()
        self.addCleanup(theirs.close)
        stop = threading.Event()
        self.addCleanup(stop.set)

        def dribble():
            while not stop.wait(0.05):
                try:
                    theirs.sendall(b"Event: Noise\r\n\r\n")
                except OSError:
                    return

        threading.Thread(target=dribble, daemon=True).start()
        client = cc.AmiClient(timeout=0.4)
        client._sock = ours
        start = time.monotonic()
        with self.assertRaises(cc.AmiTimeout):
            client.action("Ping")
        self.assertLess(time.monotonic() - start, 1)

    def test_truncated_list_is_an_error(self):
        self.ami.truncate = True
        self.refused(cc.PhoneSystemUnavailable, self.ctl.transfer, "1001", "1004")

    def test_field_injection(self):
        with self.client() as ami:
            for bad in ("x\r\nAction: Hangup", "x\ny", "x\0"):
                with self.assertRaises(ValueError):
                    ami.action("Hangup", Channel=bad)
        self.assertEqual(self.ami.log, [])


class TransferTest(Base):
    def test_moves_only_the_bridged_peer(self):
        res = self.ctl.transfer("1001", "1004")
        self.assertEqual((res["ok"], res["redirected"], res["state"]), (True, True, "ringing"))
        self.assertEqual(self.changed(), {CITIZEN, OWN})
        self.assertEqual(self.ami.channels[CITIZEN]["Exten"], "1004")
        (act,) = self.ami.sent(*CHANGES)
        self.assertEqual((act["Action"], act["Channel"], act["Context"]),
                         ("BlindTransfer", OWN, "from-internal"))

    def test_web_endpoint(self):
        self.ctl.transfer("1003", "1004")
        self.assertEqual(self.changed(), {"PJSIP/trunk-1-00000010", "PJSIP/1003-web-00000011"})

    def test_hunt_target_skips_triage(self):
        self.ctl.transfer("1001", "101")
        (act,) = self.ami.sent("BlindTransfer")
        self.assertEqual((act["Context"], act["Exten"]), ("hunt-101", "s"))

    def test_configured_transfer_context(self):
        ctl = cc.CallControl(FakeDb(), self.client, transfer_context="vani-transfer")
        ctl.transfer("1001", "101")
        (act,) = self.ami.sent("BlindTransfer")
        self.assertEqual((act["Context"], act["Exten"]), ("vani-transfer", "101"))

    def test_external_target(self):
        self.ctl.transfer("1001", "9841000000")
        self.assertEqual(self.ami.sent("BlindTransfer")[0]["Exten"], "9841000000")

    def test_external_needs_trunk_and_dialable_length(self):
        self.refused(cc.InvalidRequest, self.ctl.transfer, "1001", "4412345")
        self.ctl.db.trunks = []
        self.refused(cc.InvalidRequest, self.ctl.transfer, "1001", "9841000000")

    def test_invalid_input_never_reaches_asterisk(self):
        for ext, target in [
            ("1001", ""), ("1001", None), ("1001", 1004), ("1001", "1001"), ("1001", "1009"),
            ("1001", "103"), ("1001", "999"), ("1001", "1004 1"), ("1001", "1004\n"),
            ("1001", "1004\r\nAction: Hangup"), ("1001", "१००४"),
            ("1009", "1004"), ("9999", "1004"), ("", "1004"), (".*", "1004"),
        ]:
            with self.subTest(ext=ext, target=target):
                exc = self.refused(cc.InvalidRequest, self.ctl.transfer, ext, target)
                self.assertEqual(exc.status, 400)
        self.assertEqual(self.ami.log, [])

    def test_no_call(self):
        self.assertEqual(self.refused(cc.CallNotFound, self.ctl.transfer, "1005", "1004").status, 409)

    def test_target_busy_offline_or_unknown(self):
        self.refused(cc.TargetUnavailable, self.ctl.transfer, "1001", "1002")
        self.refused(cc.TargetUnavailable, self.ctl.transfer, "1001", "1005")
        del self.ami.states["1004"], self.ami.states["1004-web"]
        self.refused(cc.TargetUnavailable, self.ctl.transfer, "1001", "1004")

    def test_hunt_with_no_phone_online(self):
        self.ami.states["1002"] = "Unavailable"
        self.refused(cc.TargetUnavailable, self.ctl.transfer, "1001", "101")

    def test_token_style_device_states(self):
        self.ami.states.update({"1004": "NOT_INUSE", "1002": "INUSE"})
        self.refused(cc.TargetUnavailable, self.ctl.transfer, "1001", "1002")
        self.assertTrue(self.ctl.transfer("1001", "1004")["ok"])

    def test_ringing_second_call_is_ignored(self):
        self.use(BUSY_FLOOR + [chan("PJSIP/1001-00000040", state="Ringing")])
        self.ctl.transfer("1001", "1004")
        self.assertEqual(self.changed(), {CITIZEN, OWN})

    def test_unanswered_call_is_refused(self):
        self.use([chan("PJSIP/1001-00000040", state="Ringing"), chan("PJSIP/trunk-1-00000041")])
        self.refused(cc.CallNotFound, self.ctl.transfer, "1001", "1004")

    def test_held_plus_active_call_needs_a_choice(self):
        # Hold leaves both calls Up and bridged; they look alike in the list.
        self.use(BUSY_FLOOR + [
            chan("PJSIP/1001-00000050", "b-held", uid="own.2", linked="L9", connected="9800000001"),
            chan("PJSIP/trunk-1-00000051", "b-held", uid="cit.2", linked="L9"),
        ])
        exc = self.refused(cc.AmbiguousCall, self.ctl.transfer, "1001", "1004")
        self.assertIn({"call_id": "own.2", "with": "9800000001"}, exc.details["calls"])
        self.refused(cc.CallNotFound, self.ctl.transfer, "1001", "1004", call_id="nope")
        self.ctl.transfer("1001", "1004", call_id="cit.2")
        self.assertEqual(self.changed(), {"PJSIP/trunk-1-00000051", "PJSIP/1001-00000050"})

    def test_conference_member_and_local_peer_are_refused(self):
        self.use([
            chan("PJSIP/1001-00000001", "c", context="vani-conf", exten="812345"),
            chan("PJSIP/trunk-1-00000002", "c", context="vani-conf", exten="812345"),
            chan("PJSIP/1003-00000005", "m"),
            chan("PJSIP/trunk-1-00000006", "m"),
            chan("PJSIP/trunk-1-00000007", "m"),
            chan("PJSIP/1002-00000003", "l"),
            chan("Local/1002@from-internal-00000001;2", "l"),
        ])
        self.refused(cc.AmbiguousCall, self.ctl.transfer, "1001", "1004")
        self.refused(cc.AmbiguousCall, self.ctl.transfer, "1003", "1004")
        self.refused(cc.CallNotFound, self.ctl.transfer, "1002", "1004")

    def test_call_ends_between_lookup_and_transfer(self):
        self.ami.before_change = lambda: self.ami.channels.pop(OWN, None)
        with self.assertRaises(cc.CallChanged):
            self.ctl.transfer("1001", "1004")
        self.assertEqual(self.changed(), {OWN})

    def test_caller_disconnects_during_transfer(self):
        self.ami.caller_leaves = True
        with self.assertRaises(cc.PartyLost) as ctx:
            self.ctl.transfer("1001", "1004")
        self.assertEqual(ctx.exception.status, 409)

    def test_accepted_but_not_moved_is_unknown(self):
        self.ami.stuck = True
        with self.assertRaises(cc.OutcomeUnknown) as ctx:
            self.ctl.transfer("1001", "1004")
        self.assertEqual(ctx.exception.details, {"outcome": "unknown"})
        self.assertEqual(len(self.ami.sent("BlindTransfer")), 1)

    def test_lost_answer_is_unknown_and_not_retried(self):
        for attr in ("silent", "drop"):
            with self.subTest(attr):
                self.use(BUSY_FLOOR)
                setattr(self.ami, attr, {"BlindTransfer"})
                with self.assertRaises(cc.OutcomeUnknown) as ctx:
                    self.ctl.transfer("1001", "1004")
                self.assertEqual(ctx.exception.status, 503)
                self.assertEqual(len(self.ami.sent("BlindTransfer")), 1)

    def test_lock_is_released_after_errors(self):
        self.refused(cc.CallNotFound, self.ctl.transfer, "1005", "1004")
        self.assertTrue(self.ctl.transfer("1001", "1004")["ok"])

    def test_simultaneous_requests_stay_separate(self):
        results = []
        threads = [
            threading.Thread(target=lambda e=e: results.append(self.ctl.transfer(e, "1004")["ok"]))
            for e in ("1001", "1002", "1003")
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, [True] * 3)
        self.assertEqual(self.changed(), {c["Channel"] for c in BUSY_FLOOR[:6]})


class ConferenceTest(Base):
    def test_moves_both_legs_in_one_action_then_invites(self):
        res = self.ctl.conference("1001", "1004")
        self.assertEqual(self.changed(), {CITIZEN, OWN})
        red, orig = self.ami.sent(*CHANGES)
        self.assertEqual({red["Channel"], red["ExtraChannel"]}, {CITIZEN, OWN})
        self.assertRegex(res["room"], r"^8\d{5}$")
        self.assertEqual({red["Exten"], red["ExtraExten"], orig["Exten"]}, {res["room"]})
        self.assertEqual({red["Context"], red["ExtraContext"], orig["Context"]}, {"vani-conf"})
        self.assertEqual(orig["Channel"], "Local/1004@from-internal/n")
        self.assertEqual(orig["Async"], "true")

    def test_hunt_invite_skips_triage(self):
        self.ctl.conference("1001", "101")
        self.assertEqual(self.ami.sent("Originate")[0]["Channel"], "Local/s@hunt-101/n")

    def test_adding_a_fourth_party_moves_nobody(self):
        self.ctl.conference("1001", "1004")
        after_first = copy.deepcopy(self.ami.channels)
        room = self.ctl.conference("1001", "9841000000")["room"]
        self.assertEqual(self.ami.channels, after_first)
        self.assertEqual(len(self.ami.sent("Redirect")), 1)
        self.assertEqual({a["Exten"] for a in self.ami.sent("Originate")}, {room})

    def test_two_conferences_use_different_rooms(self):
        first = self.ctl.conference("1001", "1004")["room"]
        taken, free = int(first[1:]), (int(first[1:]) + 1) % 100000
        with mock.patch.object(cc.secrets, "randbelow", side_effect=[taken, free]):
            second = self.ctl.conference("1002", "1004")["room"]
        self.assertEqual(second, f"8{free:05d}")

    def test_missing_permission_found_before_moving_anyone(self):
        self.ami.deny = {"Originate"}
        self.refused(cc.PhoneSystemUnavailable, self.ctl.conference, "1001", "1004")

    def test_unavailable_target_moves_nobody(self):
        self.refused(cc.TargetUnavailable, self.ctl.conference, "1001", "1002")

    def test_unconfirmed_invite_reports_partial_state(self):
        self.ami.drop = {"Originate"}
        with self.assertRaises(cc.ConferenceIncomplete) as ctx:
            self.ctl.conference("1001", "1004")
        details = ctx.exception.details
        self.assertEqual((details["merged"], details["invited"], details["outcome"]),
                         (True, False, "unknown"))

    def test_no_invite_unless_both_parties_arrived(self):
        for setup, error in (
            (lambda: self.ami.silent.add("Redirect"), cc.OutcomeUnknown),
            (lambda: setattr(self.ami, "stuck", True), cc.OutcomeUnknown),
            (lambda: setattr(self.ami, "caller_leaves", True), cc.PartyLost),
        ):
            with self.subTest(error=error):
                self.use(BUSY_FLOOR)
                setup()
                with self.assertRaises(error):
                    self.ctl.conference("1001", "1004")
                self.assertEqual(self.ami.sent("Originate"), [])


class SpyTest(Base):
    def test_pins_exact_channel(self):
        for mode, options in (("listen", "qES"), ("whisper", "qwES"), ("barge", "qBES")):
            self.ctl.spy("1004", "1003", mode)
            act = self.ami.sent("Originate")[-1]
            self.assertEqual(act["Application"], "ChanSpy")
            self.assertEqual(act["Data"], f"PJSIP/1003-web-00000011,{options}")
            self.assertEqual(act["Channel"], "Local/1004@from-internal/n")
        self.assertEqual(self.changed(), set())

    def test_refusals(self):
        self.refused(cc.InvalidRequest, self.ctl.spy, "1004", "1001", "record")
        self.refused(cc.InvalidRequest, self.ctl.spy, "1004", "1001", None)
        self.refused(cc.InvalidRequest, self.ctl.spy, "1001", "1001")
        self.refused(cc.InvalidRequest, self.ctl.spy, "9999", "1001")
        self.refused(cc.CallNotFound, self.ctl.spy, "1004", "1005")
        self.refused(cc.TargetUnavailable, self.ctl.spy, "1002", "1001")

    def test_no_originate_permission(self):
        self.ami.deny = {"Originate"}
        with self.assertRaises(cc.PhoneSystemUnavailable):
            self.ctl.spy("1004", "1001")


class HangupTest(Base):
    def test_ends_only_own_leg(self):
        self.ctl.hangup("1001")
        self.assertEqual(self.changed(), {OWN})

    def test_rejects_ringing_desk_and_web_legs_together(self):
        self.use(BUSY_FLOOR + [
            chan("PJSIP/1005-00000060", state="Ringing", linked="R"),
            chan("PJSIP/1005-web-00000061", state="Ringing", linked="R"),
        ])
        self.assertEqual(self.ctl.hangup("1005")["ended"], 2)
        self.assertEqual(self.changed(), {"PJSIP/1005-00000060", "PJSIP/1005-web-00000061"})

    def test_answered_call_wins_over_ringing_one(self):
        self.use(BUSY_FLOOR + [chan("PJSIP/1001-00000040", state="Ringing", linked="R")])
        self.ctl.hangup("1001")
        self.assertEqual(self.changed(), {OWN})

    def test_two_calls_need_a_choice(self):
        self.use(BUSY_FLOOR + [chan("PJSIP/1001-web-00000050", "b2", uid="own.2", linked="L9")])
        self.refused(cc.AmbiguousCall, self.ctl.hangup, "1001")
        self.ctl.hangup("1001", call_id="own.2")
        self.assertEqual(self.changed(), {"PJSIP/1001-web-00000050"})

    def test_no_call(self):
        self.refused(cc.CallNotFound, self.ctl.hangup, "1005")


class RealDatabaseTest(Base):
    def test_works_with_seeded_database_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctl = cc.CallControl(Database(os.path.join(tmp, "t.db")), self.client)
            self.assertTrue(ctl.transfer("1001", "1004")["ok"])
            self.assertEqual(ctl._target("101", "1001").kind, "hunt")


if __name__ == "__main__":
    unittest.main()
