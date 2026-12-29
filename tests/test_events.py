"""Tests for vani.events: python3 -m unittest tests.test_events"""

import http.client
import io
import json
import logging
import os
import socket
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from vani.events import (  # noqa: E402
    Event,
    EventHub,
    HubUnavailable,
    parse_last_event_id,
    serve_sse,
    sse_format,
    stream,
)


def setUpModule():
    logging.getLogger("vani.events").setLevel(logging.CRITICAL)


def tearDownModule():
    logging.getLogger("vani.events").setLevel(logging.NOTSET)


def wait_until(check, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.005)
    return bool(check())


def drain(sub):
    out = []
    while (event := sub.get(0)) is not None:
        out.append(event)
    return out


def parse_frames(raw):
    """Parse SSE bytes into dicts, skipping frames with no event."""
    frames = []
    for block in raw.decode("utf-8").split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
        if "event" in fields:
            fields["data"] = json.loads(fields["data"])
            frames.append(fields)
    return frames


class FormatTests(unittest.TestCase):
    def test_frame_layout(self):
        self.assertEqual(
            sse_format(Event(7, "call", b'{"a":1}')), b'id: 7\nevent: call\ndata: {"a":1}\n\n'
        )

    def test_nepali_and_newlines_stay_in_one_frame(self):
        hub = EventHub()
        data = {"name": "काठमाडौं", "note": "a\n\nevent: fake\r\ndata: x\u2028"}
        with hub.subscribe() as sub:
            hub.publish("incident", data)
            raw = sse_format(sub.get(0))
        self.assertIn("काठमाडौं".encode(), raw)
        self.assertNotIn(b"\r", raw)
        self.assertEqual(raw.count(b"\n"), 4)
        self.assertEqual(parse_frames(raw)[0]["data"], data)

    def test_lone_surrogate_is_encodable(self):
        hub = EventHub()
        with hub.subscribe() as sub:
            self.assertIsNotNone(hub.publish("call", {"n": "\udcff"}))
            sse_format(sub.get(0)).decode("utf-8")

    def test_parse_last_event_id(self):
        for value, want in (("12", 12), (" 12 ", 12), ("", None), ("-1", None),
                            ("x", None), ("१२", None), ("9" * 40, None)):
            self.assertEqual(parse_last_event_id({"Last-Event-ID": value}), want, value)
        url = "/api/events?last_event_id=9"
        self.assertEqual(parse_last_event_id({}, url), 9)
        self.assertEqual(parse_last_event_id({"Last-Event-ID": "12"}, url), 12)
        self.assertIsNone(parse_last_event_id({}, "/api/events"))


class HubTests(unittest.TestCase):
    def test_order_and_ids(self):
        hub = EventHub()
        with hub.subscribe() as sub:
            ids = [hub.publish("status", {"n": n}) for n in range(20)]
            got = drain(sub)
        self.assertEqual(ids, list(range(ids[0], ids[0] + 20)))
        self.assertEqual([e.id for e in got], ids)
        self.assertEqual([e.data["n"] for e in got], list(range(20)))

    def test_payload_is_a_snapshot(self):
        hub = EventHub()
        data = {"status": "NEW"}
        with hub.subscribe() as sub:
            hub.publish("incident", data)
            data["status"] = "CLOSED"
            self.assertEqual(sub.get(0).data, {"status": "NEW"})

    def test_bad_events_never_raise(self):
        hub = EventHub()
        loop = {}
        loop["self"] = loop
        with hub.subscribe() as sub:
            for kind, data in (("call", loop), ("call", {"x": float("nan")}),
                               ("call", {(1, 2): 3}), ("a\nb", {}), ("call\n", {}),
                               ("reset", {}), (None, {}), ("", {})):
                self.assertIsNone(hub.publish(kind, data))
            self.assertIsNone(sub.get(0))
        self.assertEqual(hub.stats()["rejected"], 8)

    def test_replay_then_live_without_gap(self):
        hub = EventHub()
        ids = [hub.publish("call", n) for n in range(10)]
        with hub.subscribe(ids[3]) as sub:
            ids.append(hub.publish("call", 10))
            self.assertEqual([e.id for e in drain(sub)], ids[4:])

    def test_no_replay_for_new_or_current_client(self):
        hub = EventHub()
        last = hub.publish("call", 1)
        for position in (None, last):
            with hub.subscribe(position) as sub:
                self.assertEqual(drain(sub), [])

    def test_replay_boundary_of_last_200(self):
        hub = EventHub()
        ids = [hub.publish("call", n) for n in range(250)]
        with hub.subscribe(ids[49]) as sub:  # exactly the last 200 are missing
            self.assertEqual([e.id for e in drain(sub)], ids[50:])
        with hub.subscribe(ids[48]) as sub:  # one event is gone
            got = drain(sub)
        self.assertEqual(got[0].type, "reset")
        self.assertEqual([e.id for e in got[1:]], ids[50:])
        with hub.subscribe(got[0].id) as sub:  # reconnected right after the reset
            self.assertEqual([e.id for e in drain(sub)], ids[50:])

    def test_id_from_another_run_resets(self):
        hub = EventHub(first_id=1000)
        for position in (5, 99999):
            with hub.subscribe(position) as sub:
                self.assertEqual([e.type for e in drain(sub)], ["reset"])
        hub.publish("call", 1)
        for position in (5, 99999):
            with hub.subscribe(position) as sub:
                self.assertEqual([e.type for e in drain(sub)], ["reset", "call"])

    def test_full_replay_leaves_room_for_live_events(self):
        hub = EventHub(history=200, queue_size=5)
        first = hub.publish("call", 0)
        for n in range(200):
            hub.publish("call", n)
        with hub.subscribe(first) as sub:
            for n in range(5):
                hub.publish("call", n)
            self.assertIsNone(sub.ended)
            self.assertEqual(len(drain(sub)), 205)

    def test_slow_client_dropped_others_unaffected_then_recovers(self):
        hub = EventHub(queue_size=10)
        slow, good = hub.subscribe(), hub.subscribe()
        ids, got = [], []
        for n in range(30):
            ids.append(hub.publish("call", n))
            got += drain(good)
        self.assertEqual([e.id for e in got], ids)
        self.assertEqual(slow.ended, "slow")
        self.assertTrue(slow.finished)
        self.assertEqual(hub.stats()["dropped_slow"], 1)
        self.assertEqual(hub.stats()["subscribers"], 1)
        with hub.subscribe(ids[2]) as again:
            self.assertEqual([e.id for e in drain(again)], ids[3:])

    def test_subscriber_limit(self):
        hub = EventHub(max_subscribers=1)
        sub = hub.subscribe()
        with self.assertRaises(HubUnavailable):
            hub.subscribe()
        sub.close()
        sub.close()
        hub.subscribe().close()

    def test_close_delivers_queued_events_and_wakes_waiters(self):
        hub = EventHub()
        queued = hub.subscribe()
        waiting = hub.subscribe()
        hub.publish("call", 1)
        waiting.get(0)
        result = []
        thread = threading.Thread(target=lambda: result.append(waiting.get(30)), daemon=True)
        thread.start()
        hub.close()
        hub.close()
        thread.join(5)
        self.assertEqual(result, [None])
        self.assertFalse(queued.finished)
        self.assertEqual(queued.get(0).data, 1)
        self.assertTrue(queued.finished)
        self.assertIsNone(hub.publish("call", 2))
        with self.assertRaises(HubUnavailable):
            hub.subscribe()


class StreamTests(unittest.TestCase):
    def test_heartbeats_when_quiet(self):
        hub = EventHub()
        out = io.BytesIO()
        sub = hub.subscribe()
        thread = threading.Thread(target=stream, args=(sub, out), kwargs={"heartbeat": 0.02},
                                  daemon=True)
        thread.start()
        self.assertTrue(wait_until(lambda: out.getvalue().count(b"event: heartbeat") >= 4))
        hub.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        raw = out.getvalue()
        self.assertTrue(raw.startswith(b"retry: 3000\n\n"))
        self.assertNotIn(b"id:", raw)
        self.assertEqual(parse_frames(raw)[0]["data"]["interval"], 0.02)

    def test_session_loss_ends_a_busy_stream(self):
        hub = EventHub()
        allowed = [True]
        result = []
        sub = hub.subscribe()
        thread = threading.Thread(
            target=lambda: result.append(
                stream(sub, io.BytesIO(), heartbeat=0.05, authorized=lambda: allowed[0])),
            daemon=True)
        thread.start()
        allowed[0] = False
        end = time.monotonic() + 5
        while thread.is_alive() and time.monotonic() < end:
            hub.publish("status", 1)
            time.sleep(0.002)
        self.assertEqual(result, ["unauthorized"])
        self.assertEqual(hub.stats()["subscribers"], 0)

    def test_session_check_errors_are_tolerated_then_fail_closed(self):
        calls = []

        def broken():
            calls.append(1)
            raise RuntimeError("database is locked")

        result = stream(EventHub().subscribe(), io.BytesIO(), heartbeat=0.01, authorized=broken)
        self.assertEqual((result, len(calls)), ("unauthorized", 3))

    def test_write_failure_unsubscribes(self):
        class Gone(io.BytesIO):
            def write(self, data):
                raise BrokenPipeError

        hub = EventHub()
        self.assertEqual(stream(hub.subscribe(), Gone()), "disconnected")
        self.assertEqual(hub.stats()["subscribers"], 0)


class Client:
    """Reads one SSE response on a thread."""

    def __init__(self, port, headers=None, path="/api/events"):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        self.conn.request("GET", path, headers=headers or {})
        self.sock = self.conn.sock  # getresponse() clears conn.sock
        self.response = self.conn.getresponse()
        self.raw = b""
        self.thread = threading.Thread(target=self._read, daemon=True)
        self.thread.start()

    def _read(self):
        try:
            while chunk := self.response.read1(65536):
                self.raw += chunk
        except (OSError, ValueError):
            pass

    def events(self):
        complete = self.raw[: self.raw.rfind(b"\n\n") + 2]
        return [f for f in parse_frames(complete) if f["event"] != "heartbeat"]

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)  # wakes the reader thread
        except OSError:
            pass
        self.thread.join(5)
        self.response.close()
        self.conn.close()


class HttpTests(unittest.TestCase):
    def start(self, hub, **options):
        self.results = results = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                results.append(serve_sse(self, hub, **options))

        class Server(ThreadingHTTPServer):
            request_queue_size = 128

        server = Server(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def stop():
            hub.close()
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return server.server_address[1]

    def test_http_stream_replay_and_shutdown(self):
        hub = EventHub()
        port = self.start(hub)
        ids = [hub.publish("call", n) for n in range(5)]
        by_header = Client(port, {"Last-Event-ID": str(ids[1])})
        by_query = Client(port, path=f"/api/events?last_event_id={ids[3]}")
        for client in (by_header, by_query):
            self.addCleanup(client.close)
            self.assertEqual(client.response.status, 200)
            self.assertEqual(client.response.getheader("Content-Type"),
                             "text/event-stream; charset=utf-8")
        ids.append(hub.publish("incident", {"ref": "2026-000001"}))
        hub.close()
        for client, start in ((by_header, 2), (by_query, 4)):
            client.thread.join(5)
            self.assertFalse(client.thread.is_alive())
            self.assertEqual([int(e["id"]) for e in client.events()], ids[start:])
        self.assertTrue(wait_until(lambda: self.results == ["shutdown"] * 2))

    def test_503_when_full(self):
        hub = EventHub(max_subscribers=1)
        port = self.start(hub)
        first = Client(port)
        self.addCleanup(first.close)
        second = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(second.close)
        second.request("GET", "/api/events")
        response = second.getresponse()
        self.assertEqual(response.status, 503)
        self.assertIn("error", json.loads(response.read()))

    def test_vanished_client_is_cleaned_up(self):
        hub = EventHub()
        port = self.start(hub, heartbeat=0.05)
        client = Client(port)
        client.close()
        self.assertTrue(wait_until(lambda: self.results == ["disconnected"]))
        self.assertEqual(hub.stats()["subscribers"], 0)

    def test_stalled_client_cannot_block_publisher_or_keep_thread(self):
        hub = EventHub(queue_size=20)
        port = self.start(hub, write_timeout=0.5)
        sock = socket.socket()
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.connect(("127.0.0.1", port))
        sock.sendall(b"GET /api/events HTTP/1.1\r\nHost: x\r\n\r\n")  # never reads
        self.assertTrue(wait_until(lambda: hub.stats()["subscribers"] == 1))
        payload = {"x": "y" * 200_000}
        worst = 0.0
        for _ in range(100):
            begin = time.monotonic()
            hub.publish("status", payload)
            worst = max(worst, time.monotonic() - begin)
        self.assertLess(worst, 0.4)  # below the write timeout: it did not wait
        self.assertTrue(wait_until(lambda: self.results == ["disconnected"]))
        self.assertEqual(hub.stats()["subscribers"], 0)

    def test_stress_50_http_subscribers(self):
        publishers, each = 4, 250
        hub = EventHub(queue_size=publishers * each)
        port = self.start(hub)
        clients = [Client(port) for _ in range(50)]
        for client in clients:
            self.addCleanup(client.close)
        self.assertEqual(hub.stats()["subscribers"], 50)

        def run(worker):
            for n in range(each):
                hub.publish("call", {"worker": worker, "n": n})

        threads = [threading.Thread(target=run, args=(w,)) for w in range(publishers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        hub.close()
        last = hub.last_id
        want = list(range(last - publishers * each + 1, last + 1))
        for client in clients:
            client.thread.join(30)
            self.assertFalse(client.thread.is_alive())
            events = client.events()
            self.assertEqual([int(e["id"]) for e in events], want)
            for worker in range(publishers):
                self.assertEqual(
                    [e["data"]["n"] for e in events if e["data"]["worker"] == worker],
                    list(range(each)))
        self.assertTrue(wait_until(lambda: self.results == ["shutdown"] * 50))

    def test_stress_50_subscribers_reconnecting(self):
        """Clients that keep dropping and resuming see each event exactly once."""
        hub = EventHub(history=5000, queue_size=50)
        total, start = 2000, hub.last_id
        failures = []

        def consume(seed):
            position, seen, rounds = start, [], 0
            deadline = time.monotonic() + 30
            while len(seen) < total and time.monotonic() < deadline:
                rounds += 1
                with hub.subscribe(position) as sub:
                    for _ in range(1 + (seed * 7 + rounds) % 40):
                        for event in sub.get_many(0.05):
                            seen.append(event.id)
                            position = event.id
            if seen != list(range(start + 1, start + total + 1)):
                failures.append((seed, len(seen)))

        threads = [threading.Thread(target=consume, args=(n,)) for n in range(50)]
        for thread in threads:
            thread.start()
        for n in range(total):
            hub.publish("call", n)
        for thread in threads:
            thread.join(40)
        self.assertEqual(failures, [])
        self.assertEqual(hub.stats()["subscribers"], 0)


if __name__ == "__main__":
    unittest.main()
