"""Integration E2E: real app HTTP + real local HTTP double for ntfy, temporary DB."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LONG_ANSWER = "Чат отвечает на запрос, агент выбирает действия и использует доступные инструменты."
FOLLOWUP_ANSWER = "Автоматизация запускается по событию или расписанию, а для фоновой работы нужен исполнитель."


class NtfyDoubleHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        number = len(self.server.requests) + 1
        self.server.requests.append({
            "path": self.path,
            "headers": {key.lower(): value for key, value in self.headers.items()},
            "body": body,
        })
        status = self.server.responses.pop(0) if self.server.responses else 200
        payload = {"error": "controlled failure"} if status != 200 else {
            "id": f"external-msg-{number}", "time": 1781600000 + number,
            "event": "message", "topic": "pereskaz_test", "message": body,
        }
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


class NotificationIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="self-check-ntfy-test-")
        self.db_path = str(Path(self.temp.name) / "test.db")
        self.process = None
        self.counter = 0
        self.sink = ThreadingHTTPServer(("127.0.0.1", 0), NtfyDoubleHandler)
        self.sink.requests = []
        self.sink.responses = []
        self.sink_thread = threading.Thread(target=self.sink.serve_forever, daemon=True)
        self.sink_thread.start()
        self.start_app()

    def start_app(self, topic="pereskaz_test"):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = os.environ.copy()
        env.update({
            "APP_ENV": "test",
            "NTFY_BASE_URL": f"http://127.0.0.1:{self.sink.server_port}",
            "NTFY_TOPIC": topic,
            "NTFY_TIMEOUT": "2",
        })
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1", "--port", str(self.port), "--db", self.db_path, "--env", "test"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                status, _, _ = self.request("GET", "/api/health")
                if status == 200:
                    return
            except OSError:
                pass
            time.sleep(0.08)
        self.fail("Server did not start")

    def tearDown(self):
        if self.process:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
        self.sink.shutdown()
        self.sink.server_close()
        self.sink_thread.join(timeout=5)
        self.temp.cleanup()

    def request(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path, body=payload, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        response_headers = dict(response.getheaders())
        data = json.loads(raw.decode()) if raw and "application/json" in response_headers.get("Content-Type", "") else raw
        conn.close()
        return response.status, data, response_headers

    def register(self, prefix="integration"):
        self.counter += 1
        email = f"{prefix}-{self.counter}-{time.time_ns()}@example.com"
        status, data, headers = self.request("POST", "/api/auth/register", {"email": email, "password": "test-password-123"})
        self.assertEqual(status, 201, data)
        return headers["Set-Cookie"].split(";", 1)[0], data["user"]

    def completed_attempt(self, cookie):
        status, started, _ = self.request("POST", "/api/attempts", {
            "ticket_id": "chat-agent-automation", "request_id": "integration-start-1", "is_demo": False,
        }, cookie=cookie)
        self.assertEqual(status, 201, started)
        attempt_id = started["attempt"]["id"]
        for stage, answer in (("initial", LONG_ANSWER), ("followup", FOLLOWUP_ANSWER)):
            status, saved, _ = self.request("PUT", f"/api/attempts/{attempt_id}/{stage}", {"answer": answer}, cookie=cookie)
            self.assertEqual(status, 200, saved)
        points = saved["attempt"]["ticket"]["key_points"]
        coverage = [
            {"id": point["id"], "covered_initial": index < 2, "covered_final": index < 4}
            for index, point in enumerate(points)
        ]
        status, completed, _ = self.request("POST", f"/api/attempts/{attempt_id}/complete", {
            "request_id": "integration-complete-1", "key_points": coverage,
        }, cookie=cookie)
        self.assertEqual(status, 200, completed)
        return completed["attempt"], coverage

    def test_success_repeat_and_owner_access_leave_exactly_one_external_request(self):
        cookie, user = self.register()
        attempt, coverage = self.completed_attempt(cookie)
        notification = attempt["notification"]
        self.assertEqual(notification["status"], "delivered")
        self.assertEqual(notification["external_message_id"], "external-msg-1")
        self.assertEqual(notification["http_status"], 200)
        self.assertEqual(notification["attempt_count"], 1)
        self.assertEqual(len(self.sink.requests), 1)

        external = self.sink.requests[0]
        self.assertEqual(external["path"], "/pereskaz_test")
        self.assertEqual(external["headers"].get("x-title"), "Pereskaz: self-check saved")
        self.assertTrue(external["headers"].get("x-sequence-id", "").startswith("ntfy-"))
        self.assertIn("Результат: 4.0 → 8.0 из 10", external["body"])
        self.assertNotIn(LONG_ANSWER, external["body"])
        self.assertNotIn(FOLLOWUP_ANSWER, external["body"])
        self.assertNotIn(user["email"], external["body"])

        # Repeating completion and explicitly repeating notification cannot duplicate delivery.
        status, repeated, _ = self.request("POST", f"/api/attempts/{attempt['id']}/complete", {
            "request_id": "integration-complete-1", "key_points": coverage,
        }, cookie=cookie)
        self.assertEqual(status, 200, repeated)
        status, repeat_notice, _ = self.request("POST", f"/api/attempts/{attempt['id']}/notify", {}, cookie=cookie)
        self.assertEqual(status, 200, repeat_notice)
        self.assertTrue(repeat_notice["notification"]["repeat_suppressed"])
        self.assertEqual(len(self.sink.requests), 1)
        self.assertEqual(repeat_notice["notification"]["attempt_count"], 1)
        self.assertIn("repeat_suppressed", [event["event_name"] for event in repeat_notice["notification"]["events"]])

        other_cookie, _ = self.register("other")
        status, error, _ = self.request("POST", f"/api/attempts/{attempt['id']}/notify", {}, cookie=other_cookie)
        self.assertEqual(status, 404)
        self.assertEqual(error["error"]["code"], "not_found")
        self.assertEqual(len(self.sink.requests), 1)

    def test_confirmed_external_error_preserves_result_and_recovers_on_retry(self):
        self.sink.responses = [503]
        cookie, _ = self.register("failure")
        attempt, _ = self.completed_attempt(cookie)
        notification = attempt["notification"]
        self.assertEqual(attempt["status"], "completed")
        self.assertEqual(attempt["score_final"], 8)
        self.assertEqual(notification["status"], "failed")
        self.assertEqual(notification["error_code"], "http_503")
        self.assertEqual(notification["http_status"], 503)
        self.assertEqual(len(self.sink.requests), 1)

        status, recovered, _ = self.request("POST", f"/api/attempts/{attempt['id']}/notify", {}, cookie=cookie)
        self.assertEqual(status, 200, recovered)
        self.assertEqual(recovered["notification"]["status"], "delivered")
        self.assertEqual(recovered["notification"]["external_message_id"], "external-msg-2")
        self.assertEqual(recovered["notification"]["attempt_count"], 2)
        self.assertEqual(len(self.sink.requests), 2)
        self.assertEqual(
            self.sink.requests[0]["headers"].get("x-sequence-id"),
            self.sink.requests[1]["headers"].get("x-sequence-id"),
        )

        status, again, _ = self.request("POST", f"/api/attempts/{attempt['id']}/notify", {}, cookie=cookie)
        self.assertEqual(status, 200)
        self.assertTrue(again["notification"]["repeat_suppressed"])
        self.assertEqual(len(self.sink.requests), 2)

        db = sqlite3.connect(self.db_path)
        row = db.execute(
            "SELECT status, external_message_id, attempt_count FROM notification_deliveries WHERE attempt_id = ?",
            (attempt["id"],),
        ).fetchone()
        db.close()
        self.assertEqual(row, ("delivered", "external-msg-2", 2))

    def test_unconfigured_integration_is_explicit_and_does_not_block_completion(self):
        self.process.terminate()
        self.process.wait(timeout=5)
        self.start_app(topic="")
        cookie, _ = self.register("unconfigured")
        attempt, _ = self.completed_attempt(cookie)
        self.assertEqual(attempt["status"], "completed")
        self.assertEqual(attempt["notification"]["status"], "not_configured")
        self.assertEqual(attempt["notification"]["attempt_count"], 0)
        self.assertEqual(self.sink.requests, [])

        # Existing completed attempts can be configured later; the placeholder must not send an empty body.
        self.process.terminate()
        self.process.wait(timeout=5)
        self.start_app(topic="pereskaz_test")
        status, enabled, _ = self.request("POST", f"/api/attempts/{attempt['id']}/notify", {}, cookie=cookie)
        self.assertEqual(status, 200, enabled)
        self.assertEqual(enabled["notification"]["status"], "delivered")
        self.assertEqual(len(self.sink.requests), 1)
        self.assertIn("Результат: 4.0 → 8.0 из 10", self.sink.requests[0]["body"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
