import http.server
import json
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from typing import cast
from unittest.mock import patch

from scripts.load_query import API_PREFIX, main, submit


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        server = cast(FakeServer, self.server)
        server.post_path = self.path
        server.post_body = body
        response = {
            "thread": {"id": "11111111-1111-4111-8111-111111111111", "title": "test", "summary": "", "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z"},
            "user_message": {"id": "22222222-2222-4222-8222-222222222222", "thread_id": "11111111-1111-4111-8111-111111111111", "reply_to_message_id": None, "position": 0, "role": "user", "content_text": body["content"], "status": "completed", "selected_route": None, "sub_queries": [], "error_message": None, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z", "completed_at": "2026-01-01T00:00:00Z", "answer": None},
            "assistant_message": {"id": "33333333-3333-4333-8333-333333333333", "thread_id": "11111111-1111-4111-8111-111111111111", "reply_to_message_id": "22222222-2222-4222-8222-222222222222", "position": 1, "role": "assistant", "content_text": "", "status": "queued", "selected_route": None, "sub_queries": [], "error_message": None, "created_at": "2026-01-01T00:00:00Z", "updated_at": "2026-01-01T00:00:00Z", "completed_at": None, "answer": None},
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
        if server.sse_delay:
            time.sleep(server.sse_delay)
        payload = b"event: done\ndata: " + server.done_data + b"\n\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


class FakeServer(http.server.HTTPServer):
    post_path: str
    post_body: dict
    events_path: str
    done_data: bytes
    sse_delay: float


class LoadHarnessTests(unittest.TestCase):
    def test_submit_reports_fake_api_acceptance(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            status, elapsed, error, completion = submit(f"http://127.0.0.1:{server.server_port}", "test", None, 2, 2)
            self.assertEqual(status, 201)
            self.assertGreaterEqual(elapsed, 0)
            self.assertIsNone(error)
            if completion is None:
                self.fail("expected a terminal completion event")
            self.assertGreaterEqual(completion, elapsed)
            self.assertEqual(server.post_path, "/api/v1/threads")
            self.assertEqual(server.post_body, {"content": "test"})
            self.assertEqual(server.events_path, "/api/v1/threads/11111111-1111-4111-8111-111111111111/messages/33333333-3333-4333-8333-333333333333/events")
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
                thread = threading.Thread(target=server.serve_forever)
                thread.start()
                try:
                    status, _, error, completion = submit(f"http://127.0.0.1:{server.server_port}", "test", None, 2, 2)
                    self.assertEqual(status, 201)
                    self.assertIsNotNone(error)
                    self.assertIsNotNone(completion)
                finally:
                    server.shutdown()
                    thread.join()
                    server.server_close()

    def test_saturated_rate_skips_ticks_instead_of_catching_up(self):
        server = FakeServer(("127.0.0.1", 0), Handler)
        server.done_data = b'{"thread_id":"11111111-1111-4111-8111-111111111111","message_id":"33333333-3333-4333-8333-333333333333","error":false}'
        server.sse_delay = 0.12
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        output = StringIO()
        try:
            args = ["load_query.py", "--target", f"http://127.0.0.1:{server.server_port}",
                    "--rate", "20", "--duration", "0.3", "--max-in-flight", "1",
                    "--timeout", "2", "--completion-timeout", "2", "--confirm-live-load"]
            with patch.object(sys, "argv", args), redirect_stdout(output):
                self.assertEqual(main(), 0)
            result = json.loads(output.getvalue().split("\n", 1)[1])
            self.assertEqual(result["scheduled_ticks"], 6)
            self.assertGreater(result["cap_saturated_ticks"], 0)
            self.assertLess(result["attempted_requests"], result["scheduled_ticks"])
            self.assertEqual(result["attempted_requests"] + result["cap_saturated_ticks"] + result["missed_schedule_ticks"], result["scheduled_ticks"])
            self.assertLessEqual(result["actual_submission_rate_per_second"], 20)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_cli_requires_confirmation_before_live_requests(self):
        stderr = StringIO()
        with (
            patch.object(sys, "argv", ["load_query.py", "--target", "http://127.0.0.1"]),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as error,
        ):
            main()
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--confirm-live-load", stderr.getvalue())

    def test_cli_dry_run_does_not_require_live_confirmation(self):
        stdout = StringIO()
        with patch.object(sys, "argv", ["load_query.py", "--target", "http://127.0.0.1", "--dry-run"]), redirect_stdout(stdout):
            self.assertEqual(main(), 0)
        self.assertIn('"endpoint": "/api/v1/threads"', stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
