import http.server
import json
import sys
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from typing import cast
from unittest.mock import patch

from scripts.load_query import (
    API_PREFIX,
    LOGIN_PATH,
    login,
    main,
    require_direct_sse_target,
    submit,
)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        server = cast(FakeServer, self.server)
        if self.path == LOGIN_PATH:
            server.login_body = body
            server.login_origin = self.headers.get("Origin")
            if server.redirect_login_to:
                self.send_response(307)
                self.send_header("Location", server.redirect_login_to)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if server.fail_login:
                encoded = b'{"detail":"secret-bearing server response"}'
                self.send_response(401)
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)
                return
            self.send_response(200)
            self.send_header(
                "Set-Cookie", "evidentrag_session=fake-session; HttpOnly; Path=/"
            )
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        server.post_path = self.path
        server.post_body = body
        server.post_origin = self.headers.get("Origin")
        server.post_cookie = self.headers.get("Cookie")
        response = {
            "thread": {
                "id": "11111111-1111-4111-8111-111111111111",
                "title": "test",
                "summary": "",
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
            },
            "user_message": {
                "id": "22222222-2222-4222-8222-222222222222",
                "thread_id": "11111111-1111-4111-8111-111111111111",
                "reply_to_message_id": None,
                "position": 0,
                "role": "user",
                "content_text": body["content"],
                "status": "completed",
                "selected_route": None,
                "sub_queries": [],
                "error_message": None,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "completed_at": "2026-01-01T00:00:00Z",
                "answer": None,
            },
            "assistant_message": {
                "id": "33333333-3333-4333-8333-333333333333",
                "thread_id": "11111111-1111-4111-8111-111111111111",
                "reply_to_message_id": "22222222-2222-4222-8222-222222222222",
                "position": 1,
                "role": "assistant",
                "content_text": "",
                "status": "queued",
                "selected_route": None,
                "sub_queries": [],
                "error_message": None,
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:00:00Z",
                "completed_at": None,
                "answer": None,
            },
        }
        encoded = json.dumps(response).encode()
        self.send_response(201 if self.path == API_PREFIX else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self):
        server = cast(FakeServer, self.server)
        server.events_path = self.path
        server.events_origin = self.headers.get("Origin")
        server.events_cookie = self.headers.get("Cookie")
        if server.heartbeat_duration:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            deadline = time.monotonic() + server.heartbeat_duration
            try:
                while time.monotonic() < deadline:
                    self.wfile.write(b": heartbeat\n\n")
                    self.wfile.flush()
                    time.sleep(server.heartbeat_interval)
                self.wfile.write(b"event: done\ndata: " + server.done_data + b"\n\n")
                self.wfile.flush()
            except OSError:
                pass
            return
        if server.silent_duration:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            time.sleep(server.silent_duration)
            return
        if server.sse_delay:
            time.sleep(server.sse_delay)
        payload = b"event: done\ndata: " + server.done_data + b"\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        if server.keep_open_duration:
            self.wfile.flush()
            time.sleep(server.keep_open_duration)

    def log_message(self, format, *args):
        pass


class FakeServer(http.server.HTTPServer):
    login_body: dict | None = None
    post_path: str
    post_body: dict
    events_path: str
    done_data: bytes
    sse_delay: float
    fail_login: bool = False
    heartbeat_duration: float = 0
    heartbeat_interval: float = 0.02
    silent_duration: float = 0
    keep_open_duration: float = 0
    redirect_login_to: str | None = None


def authenticate(server):
    return login(
        f"http://127.0.0.1:{server.server_port}",
        "test-user",
        "test-password",
        "http://frontend.test",
        2,
    )


class LoadHarnessTests(unittest.TestCase):
    def test_submit_reports_fake_api_acceptance(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0
        server.fail_login = False
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            opener = authenticate(server)
            status, elapsed, error, completion = submit(
                f"http://127.0.0.1:{server.server_port}",
                "test",
                opener,
                "http://frontend.test",
                2,
                2,
            )
            self.assertEqual(status, 201)
            self.assertGreaterEqual(elapsed, 0)
            self.assertIsNone(error)
            if completion is None:
                self.fail("expected a terminal completion event")
            self.assertGreaterEqual(completion, elapsed)
            self.assertEqual(server.post_path, "/api/v1/threads")
            self.assertEqual(server.post_body, {"content": "test"})
            self.assertEqual(
                server.login_body,
                {"username": "test-user", "password": "test-password"},
            )
            self.assertEqual(server.login_origin, "http://frontend.test")
            self.assertEqual(server.post_origin, "http://frontend.test")
            self.assertEqual(server.events_origin, "http://frontend.test")
            self.assertEqual(server.post_cookie, "evidentrag_session=fake-session")
            self.assertEqual(server.events_cookie, server.post_cookie)
            self.assertEqual(
                server.events_path,
                "/api/v1/threads/11111111-1111-4111-8111-111111111111/messages/33333333-3333-4333-8333-333333333333/events",
            )
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_malformed_or_unsuccessful_done_payload_is_not_success(self):
        for data in (
            b"not json",
            b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333"}',
            b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":true}',
            b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false,"cancelled":true}',
            b'{"thread_id":"wrong","message_id":"33333333-3333-4333-8333-333333333333","error":false}',
            b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"wrong","error":false}',
        ):
            with self.subTest(data=data):
                server = FakeServer(("127.0.0.1", 0), Handler)
                server.done_data = data
                server.sse_delay = 0
                server.fail_login = False
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    status, _, error, completion = submit(
                        f"http://127.0.0.1:{server.server_port}",
                        "test",
                        authenticate(server),
                        "http://frontend.test",
                        2,
                        2,
                    )
                    self.assertEqual(status, 201)
                    self.assertIsNotNone(error)
                    self.assertIsNotNone(completion)
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()

    def test_sse_heartbeats_do_not_extend_total_completion_deadline(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0
        server.fail_login = False
        server.heartbeat_duration = 0.5
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            started = time.monotonic()
            status, _, error, completion = submit(
                f"http://127.0.0.1:{server.server_port}",
                "test",
                authenticate(server),
                "http://frontend.test",
                2,
                0.15,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(status, 201)
            self.assertEqual(error, "SSE completion deadline exceeded")
            self.assertIsNone(completion)
            self.assertLess(elapsed, 0.4)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_silent_open_sse_stream_expires_at_total_deadline(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b"{}"
        server.sse_delay = 0
        server.silent_duration = 0.5
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            started = time.monotonic()
            status, _, error, completion = submit(
                f"http://127.0.0.1:{server.server_port}",
                "test",
                authenticate(server),
                "http://frontend.test",
                2,
                0.15,
            )
            self.assertEqual(status, 201)
            self.assertEqual(error, "SSE completion deadline exceeded")
            self.assertIsNone(completion)
            self.assertLess(time.monotonic() - started, 0.4)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_terminal_sse_event_returns_while_connection_remains_open(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0
        server.keep_open_duration = 0.5
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            started = time.monotonic()
            status, _, error, completion = submit(
                f"http://127.0.0.1:{server.server_port}",
                "test",
                authenticate(server),
                "http://frontend.test",
                2,
                1,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(status, 201)
            self.assertIsNone(error)
            self.assertIsNotNone(completion)
            self.assertLess(elapsed, 0.4)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_saturated_rate_skips_ticks_instead_of_catching_up(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0.12
        server.fail_login = False
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        output = StringIO()
        try:
            args = [
                "load_query.py",
                "--target",
                f"http://127.0.0.1:{server.server_port}",
                "--rate",
                "20",
                "--duration",
                "0.3",
                "--max-in-flight",
                "1",
                "--timeout",
                "2",
                "--completion-timeout",
                "2",
                "--confirm-live-load",
            ]
            with (
                patch.object(sys, "argv", args),
                patch.dict(
                    "os.environ",
                    {
                        "EVIDENTRAG_USERNAME": "test-user",
                        "EVIDENTRAG_PASSWORD": "test-password",
                    },
                ),
                redirect_stdout(output),
            ):
                self.assertEqual(main(), 0)
            result = json.loads(output.getvalue().split("\n", 1)[1])
            self.assertEqual(result["scheduled_ticks"], 6)
            self.assertGreater(result["cap_saturated_ticks"], 0)
            self.assertLess(result["attempted_requests"], result["scheduled_ticks"])
            self.assertEqual(
                result["attempted_requests"]
                + result["cap_saturated_ticks"]
                + result["missed_schedule_ticks"],
                result["scheduled_ticks"],
            )
            self.assertLessEqual(result["actual_submission_rate_per_second"], 20)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_cli_requires_confirmation_before_live_requests(self):
        stderr = StringIO()
        with (
            patch.object(
                sys, "argv", ["load_query.py", "--target", "http://127.0.0.1"]
            ),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--confirm-live-load", stderr.getvalue())

    def test_cli_dry_run_does_not_require_live_confirmation(self):
        stdout = StringIO()
        with (
            patch.object(
                sys,
                "argv",
                ["load_query.py", "--target", "http://127.0.0.1", "--dry-run"],
            ),
            redirect_stdout(stdout),
        ):
            self.assertEqual(main(), 0)
        self.assertIn('"endpoint": "/api/v1/threads"', stdout.getvalue())

    def test_login_failure_does_not_print_credentials_or_server_body(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.fail_login = True
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        output = StringIO()
        try:
            with (
                patch.object(
                    sys,
                    "argv",
                    [
                        "load_query.py",
                        "--target",
                        f"http://127.0.0.1:{server.server_port}",
                        "--confirm-live-load",
                    ],
                ),
                patch.dict(
                    "os.environ",
                    {
                        "EVIDENTRAG_USERNAME": "secret-user",
                        "EVIDENTRAG_PASSWORD": "secret-password",
                    },
                ),
                redirect_stdout(output),
                redirect_stderr(output),
            ):
                self.assertEqual(main(), 1)
            self.assertNotIn("secret-user", output.getvalue())
            self.assertNotIn("secret-password", output.getvalue())
            self.assertNotIn("secret-bearing", output.getvalue())
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_login_redirect_is_rejected_without_forwarding_credentials(self):
        destination = FakeServer(("127.0.0.1", 0), Handler)
        destination_thread = threading.Thread(target=destination.serve_forever)
        destination_thread.start()
        source = FakeServer(("127.0.0.1", 0), Handler)
        source.redirect_login_to = (
            f"http://127.0.0.1:{destination.server_port}{LOGIN_PATH}"
        )
        source_thread = threading.Thread(target=source.serve_forever)
        source_thread.start()
        try:
            with self.assertRaisesRegex(RuntimeError, "login failed"):
                login(
                    f"http://127.0.0.1:{source.server_port}",
                    "secret-user",
                    "secret-password",
                    "http://frontend.test",
                    2,
                )
            self.assertEqual(source.login_body["username"], "secret-user")
            self.assertIsNone(destination.login_body)
        finally:
            source.shutdown()
            source_thread.join()
            source.server_close()
            destination.shutdown()
            destination_thread.join()
            destination.server_close()

    def test_sse_rejects_target_that_would_use_configured_proxy(self):
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": "http://127.0.0.1:8080"})
        )
        with (
            patch("urllib.request.proxy_bypass", return_value=False),
            self.assertRaisesRegex(RuntimeError, "requires a direct connection"),
        ):
            require_direct_sse_target("http://api.example.test", opener)


if __name__ == "__main__":
    unittest.main()
