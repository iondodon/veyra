from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import unittest
import urllib.request

import time

from test_provider_support import FakeResponse, Network

from cancellation import Cancellation, Cancelled, scope
from providers import http


def response(body, status=200, headers=None):
    return http.Response(FakeResponse(status, body, headers))


class EventStreamTests(unittest.TestCase):
    def test_events_are_parsed_from_data_lines(self):
        body = (b": keep-alive comment\n"
                b"event: one\r\ndata: {\"type\": \"a\",\r\ndata: \"n\": 1}\r\n\r\n"
                b"id: 7\nretry: 100\ndata:{\"type\": \"b\"}\n\n"
                b"data: [DONE]\n\n"
                b"data: {\"type\": \"last\"}")
        self.assertEqual(list(response(body).events()), [{"type": "a", "n": 1}, {"type": "b"}, {"type": "last"}])

    def test_malformed_event_data_is_unreadable(self):
        for body in (b"data: {broken\n\n", b"data: [1, 2]\n\n", b"data: \xff\n\n"):
            with self.subTest(body=body), self.assertRaises(http.Unreadable):
                list(response(body).events())

    def test_broken_stream_is_unreachable(self):
        class Broken(FakeResponse):
            def readline(self, *_args):
                raise TimeoutError()

        with self.assertRaises(http.Unreachable):
            list(http.Response(Broken(200, b"")).events())


class JsonTests(unittest.TestCase):
    def test_json_bodies_are_parsed_safely(self):
        self.assertEqual(response({"a": 1}).json(), {"a": 1})
        for body in (b"<html>gateway</html>", b"[1]", b"", b"\xff"):
            self.assertEqual(response(body, 502).json(), {})

    def test_status_headers_and_request_id(self):
        reply = response({}, 404, {"X-Request-Id": "req_1"})
        self.assertFalse(reply.ok)
        self.assertEqual(reply.request_id, "req_1")
        self.assertEqual(response({}, 200, {"request-id": "req_2"}).request_id, "req_2")


class RequestTests(unittest.TestCase):
    def test_json_and_form_bodies(self):
        network = Network((200, {}), (200, {})).install(self)
        http.request("POST", "https://example.test/json", json_body={"text": "é"}, headers={"X-Key": "k"})
        http.request("POST", "https://example.test/form", form={"a": "b c", "d": "&"})
        sent_json, sent_form = network.seen
        self.assertEqual(sent_json.headers["content-type"], "application/json")
        self.assertEqual(sent_json.headers["x-key"], "k")
        self.assertEqual(sent_json.headers["user-agent"], "Veyra")
        self.assertEqual(sent_json.json(), {"text": "é"})
        self.assertEqual(sent_form.headers["content-type"], "application/x-www-form-urlencoded")
        self.assertEqual(sent_form.form(), {"a": "b c", "d": "&"})
        self.assertEqual(sent_json.timeout, 30)

    def test_no_retries_unless_asked(self):
        network = Network((503, {})).install(self)
        self.assertEqual(http.request("GET", "https://example.test/").status, 503)
        self.assertEqual(len(network.seen), 1)
        Network(http.Unreachable()).install(self)
        with self.assertRaises(http.Unreachable):
            http.request("GET", "https://example.test/")

    def test_retries_follow_server_hints_and_back_off(self):
        network = Network((429, {}, {"retry-after": "2"}), (503, {}, {"retry-after-ms": "250"}),
                          (500, {}), (200, {"ok": True})).install(self)
        reply = http.request("GET", "https://example.test/", retries=3)
        self.assertEqual(reply.json(), {"ok": True})
        self.assertEqual(network.slept[:2], [2, 0.25])
        self.assertTrue(1.5 <= network.slept[2] <= 2)  # third attempt: 0.5 s × 2², minus jitter

    def test_only_transient_statuses_are_retried(self):
        network = Network((400, {}), (200, {})).install(self)
        self.assertEqual(http.request("GET", "https://example.test/", retries=2).status, 400)
        network = Network((500, {}, {"x-should-retry": "false"})).install(self)
        self.assertEqual(http.request("GET", "https://example.test/", retries=2).status, 500)
        network = Network((400, {}, {"x-should-retry": "true"}), (200, {})).install(self)
        self.assertEqual(http.request("GET", "https://example.test/", retries=2).status, 200)

    def test_last_failure_is_returned_when_retries_run_out(self):
        network = Network((503, {}), (503, {}), (503, {"error": "busy"})).install(self)
        self.assertEqual(http.request("GET", "https://example.test/", retries=2).json(), {"error": "busy"})
        self.assertEqual(len(network.seen), 3)


@unittest.skipIf(urllib.request.getproxies(), "a proxy is configured for this process")
class LoopbackTransportTests(unittest.TestCase):
    """The real urllib transport against a local server (loopback only)."""

    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/elsewhere")
                    self.end_headers()
                    return
                status = 418 if self.path == "/error" else 200
                body = b'{"error": {"code": "teapot"}}' if status == 418 else b"data: {\"type\": \"x\"}\n\n"
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Request-Id", "req_loop")
                self.end_headers()
                self.wfile.write(body)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_redirects_are_not_followed(self):
        with http.request("GET", self.base + "/redirect") as reply:
            self.assertEqual(reply.status, 302)

    def test_error_statuses_are_responses(self):
        reply = http.request("GET", self.base + "/error")
        self.assertEqual((reply.status, reply.request_id), (418, "req_loop"))
        self.assertEqual(reply.json(), {"error": {"code": "teapot"}})

    def test_events_stream_from_a_real_response(self):
        with http.request("GET", self.base + "/events") as reply:
            self.assertEqual(list(reply.events()), [{"type": "x"}])

    def test_closed_port_is_unreachable(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        with self.assertRaises(http.Unreachable):
            http.request("GET", f"http://127.0.0.1:{port}/", timeout=2)


if __name__ == "__main__":
    unittest.main()


class Unanswered(BaseHTTPRequestHandler):
    """A server that takes the request, then never finishes answering (until the test ends)."""

    def do_GET(self):
        if self.path == "/ok":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")
            return
        if self.path == "/stream":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b'data: {"type": "first"}\n\n')
            self.wfile.flush()
        self.server.arrived.set()
        self.server.finish.wait(30)

    def log_message(self, *_args):
        pass


class StopTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Unanswered)
        self.server.arrived, self.server.finish = threading.Event(), threading.Event()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.finish.set)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def stopped_after_arrival(self, work, ready=lambda: True):
        """Run ``work`` as a request, stop it once the server has it and ``ready()``; (outcome, seconds
        it took to end)."""
        job, outcome = Cancellation(), []

        def run():
            with scope(job):
                try:
                    outcome.append(work())
                except Exception as error:  # noqa: BLE001 - the test checks which one
                    outcome.append(error)
        worker = threading.Thread(target=run)
        worker.start()
        self.assertTrue(self.server.arrived.wait(5))
        deadline = time.monotonic() + 5
        while not ready() and time.monotonic() < deadline:
            time.sleep(0.01)
        stopped_at = time.monotonic()
        job.cancel()
        worker.join(5)
        return outcome[0], time.monotonic() - stopped_at

    def test_stop_ends_a_wait_for_the_reply(self):
        outcome, seconds = self.stopped_after_arrival(
            lambda: http.request("GET", self.url + "/wait", timeout=30).json())
        self.assertIsInstance(outcome, Cancelled)
        self.assertLess(seconds, 2)

    def test_stop_ends_a_stream(self):
        received = []

        def read():
            for event in http.request("GET", self.url + "/stream", timeout=30).events():
                received.append(event)
        outcome, seconds = self.stopped_after_arrival(read, ready=lambda: received)  # Stop mid-stream.
        self.assertIsInstance(outcome, Cancelled)
        self.assertLess(seconds, 2)
        self.assertEqual(received, [{"type": "first"}])

    def test_a_stopped_request_sends_nothing(self):
        network = Network((200, {})).install(self)
        job = Cancellation()
        job.cancel()
        with scope(job), self.assertRaises(Cancelled):
            http.request("GET", "https://api.example/x")
        self.assertEqual(network.seen, [])

    def test_stop_ends_the_wait_before_a_retry(self):
        job = Cancellation()
        threading.Timer(0.2, job.cancel).start()
        started = time.monotonic()
        with scope(job), self.assertRaises(Cancelled):
            http.sleep(30)
        self.assertLess(time.monotonic() - started, 2)

    def test_outside_a_request_nothing_is_stopped(self):
        self.assertEqual(http.request("GET", self.url + "/ok", timeout=5).json(), {})
