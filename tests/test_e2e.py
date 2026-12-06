"""End-to-end tests against a real HTTP server and a temporary SQLite DB."""

from __future__ import annotations

import base64
import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LONG_ANSWER = "Чат отвечает на запрос, агент выбирает действия и использует доступные инструменты."
FOLLOWUP_ANSWER = "Автоматизация запускается по событию или расписанию, а для фоновой работы нужен исполнитель."


class MVPServerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="self-check-test-")
        self.db_path = str(Path(self.temp.name) / "test.db")
        self.process = None
        self.start_server()
        self.counter = 0

    def start_server(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = os.environ.copy()
        env["APP_ENV"] = "test"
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
        self.temp.cleanup()

    def request(self, method, path, body=None, cookie=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        request_headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body, ensure_ascii=False).encode()
            request_headers["Content-Type"] = "application/json"
        if cookie:
            request_headers["Cookie"] = cookie
        conn.request(method, path, body=payload, headers=request_headers)
        response = conn.getresponse()
        raw = response.read()
        response_headers = dict(response.getheaders())
        content_type = response_headers.get("Content-Type", "")
        if raw and "application/json" in content_type:
            data = json.loads(raw.decode())
        elif raw and (content_type.startswith("text/") or "javascript" in content_type):
            data = raw.decode(errors="replace")
        elif raw:
            data = raw
        else:
            data = {}
        conn.close()
        return response.status, data, response_headers

    def register(self, prefix="user"):
        self.counter += 1
        email = f"{prefix}-{self.counter}-{time.time_ns()}@example.com"
        status, data, headers = self.request("POST", "/api/auth/register", {"email": email, "password": "test-password-123"})
        self.assertEqual(status, 201, data)
        return headers["Set-Cookie"].split(";", 1)[0], data["user"]

    def guest(self):
        status, data, headers = self.request("POST", "/api/auth/guest", {})
        self.assertEqual(status, 201, data)
        return headers["Set-Cookie"].split(";", 1)[0], data["user"]

    def ticket(self, cookie, ticket_id="chat-agent-automation"):
        status, data, _ = self.request("GET", "/api/tickets", cookie=cookie)
        self.assertEqual(status, 200, data)
        return next(t for t in data["tickets"] if t["id"] == ticket_id)

    def start_attempt(self, cookie, ticket_id="chat-agent-automation", request_id="start-1", is_demo=False, headers=None):
        return self.request("POST", "/api/attempts", {"ticket_id": ticket_id, "request_id": request_id, "is_demo": is_demo}, cookie=cookie, headers=headers)

    def answer(self, cookie, attempt_id, stage, answer=LONG_ANSWER):
        return self.request("PUT", f"/api/attempts/{attempt_id}/{stage}", {"answer": answer}, cookie=cookie)

    def complete(self, cookie, attempt, initial_count=2, final_count=4, request_id="complete-1"):
        points = attempt["ticket"]["key_points"]
        coverage = [
            {"id": point["id"], "covered_initial": index < initial_count, "covered_final": index < final_count}
            for index, point in enumerate(points)
        ]
        return self.request("POST", f"/api/attempts/{attempt['id']}/complete", {"request_id": request_id, "key_points": coverage}, cookie=cookie), coverage

    def test_full_scenario_validation_idempotency_and_persistence(self):
        cookie, _ = self.register("main")
        ticket = self.ticket(cookie)
        status, error, _ = self.start_attempt(cookie, request_id="")
        self.assertEqual(status, 400)
        self.assertEqual(error["error"]["code"], "request_id_required")

        status, started, _ = self.start_attempt(cookie)
        self.assertEqual(status, 201, started)
        attempt = started["attempt"]
        status, repeated, _ = self.start_attempt(cookie)
        self.assertEqual(status, 200)
        self.assertEqual(repeated["attempt"]["id"], attempt["id"])

        status, error, _ = self.answer(cookie, attempt["id"], "initial", "коротко")
        self.assertEqual(status, 400)
        self.assertEqual(error["error"]["code"], "answer_too_short")
        status, initial, _ = self.answer(cookie, attempt["id"], "initial")
        self.assertEqual(status, 200, initial)
        self.assertEqual(initial["attempt"]["status"], "initial_answered")
        status, same_initial, _ = self.answer(cookie, attempt["id"], "initial")
        self.assertEqual(status, 200)
        self.assertEqual(same_initial["attempt"]["answer_initial"], LONG_ANSWER)

        status, followup, _ = self.answer(cookie, attempt["id"], "followup", FOLLOWUP_ANSWER)
        self.assertEqual(status, 200, followup)
        attempt = followup["attempt"]
        (status, completed, _), coverage = self.complete(cookie, attempt)
        self.assertEqual(status, 200, completed)
        self.assertEqual(completed["attempt"]["status"], "completed")
        self.assertEqual(completed["attempt"]["score_initial"], 4)
        self.assertEqual(completed["attempt"]["score_final"], 8)

        # Repeat of the same completion is idempotent and creates no second attempt.
        status, again, _ = self.request("POST", f"/api/attempts/{attempt['id']}/complete", {"request_id": "complete-1", "key_points": coverage}, cookie=cookie)
        self.assertEqual(status, 200, again)
        self.assertEqual(again["attempt"]["id"], attempt["id"])
        status, history, _ = self.request("GET", "/api/attempts", cookie=cookie)
        self.assertEqual(len(history["attempts"]), 1)

        # Reopening returns the saved answers and rubric.
        status, reopened, _ = self.request("GET", f"/api/attempts/{attempt['id']}", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertEqual(reopened["attempt"]["answer_initial"], LONG_ANSWER)
        self.assertEqual(reopened["attempt"]["answer_followup"], FOLLOWUP_ANSWER)
        self.assertEqual(sum(item["covered_final"] for item in reopened["attempt"]["key_point_coverage"].values()), 4)

        db = sqlite3.connect(self.db_path)
        events = db.execute("SELECT COUNT(*) FROM attempt_events WHERE attempt_id = ?", (attempt["id"],)).fetchone()[0]
        db.close()
        self.assertEqual(events, 5)

    def test_owner_access_control_between_two_accounts(self):
        cookie_a, _ = self.register("owner-a")
        cookie_b, _ = self.register("owner-b")
        _, started, _ = self.start_attempt(cookie_a)
        attempt_id = started["attempt"]["id"]
        status, error, _ = self.request("GET", f"/api/attempts/{attempt_id}", cookie=cookie_b)
        self.assertEqual(status, 404)
        self.assertEqual(error["error"]["code"], "not_found")
        status, history, _ = self.request("GET", "/api/attempts", cookie=cookie_b)
        self.assertEqual(status, 200)
        self.assertEqual(history["attempts"], [])
        status, error, _ = self.answer(cookie_b, attempt_id, "initial")
        self.assertEqual(status, 404)

    def test_save_failure_does_not_write_or_replace_answer(self):
        cookie, _ = self.register("failure")
        status, error, _ = self.start_attempt(cookie, request_id="failure-start", headers={"X-Test-Fail-Save": "1"})
        self.assertEqual(status, 503)
        self.assertEqual(error["error"]["code"], "save_failed")
        status, started, _ = self.start_attempt(cookie, request_id="failure-start")
        self.assertEqual(status, 201)
        attempt_id = started["attempt"]["id"]
        status, error, _ = self.request("PUT", f"/api/attempts/{attempt_id}/initial", {"answer": LONG_ANSWER}, cookie=cookie, headers={"X-Test-Fail-Save": "1"})
        self.assertEqual(status, 503)
        status, reopened, _ = self.request("GET", f"/api/attempts/{attempt_id}", cookie=cookie)
        self.assertEqual(reopened["attempt"]["status"], "started")
        self.assertIsNone(reopened["attempt"]["answer_initial"])

    def test_seeded_metrics_match_manual_reconciliation(self):
        cookie, _ = self.register("metrics")
        status, data, _ = self.request("GET", "/api/metrics?scope=demo", cookie=cookie)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["started"], 3)
        self.assertEqual(data["completed"], 2)
        self.assertEqual(data["completion_rate"], 66.7)
        self.assertEqual(data["average_final"], 9)
        self.assertEqual(data["average_gain"], 4)
        self.assertEqual(data["median_seconds"], 300)
        background = next(point for point in data["weak_points"] if point["key_point_id"] == "background")
        self.assertEqual(background["missed"], 1)
        self.assertEqual(background["total"], 2)
        self.assertEqual(background["share"], 50)

    def test_demo_and_actual_are_separate_and_guest_is_always_demo(self):
        cookie, _ = self.register("actual")
        _, started, _ = self.start_attempt(cookie, is_demo=False)
        attempt = started["attempt"]
        self.answer(cookie, attempt["id"], "initial")
        _, followup, _ = self.answer(cookie, attempt["id"], "followup", FOLLOWUP_ANSWER)
        (status, _, _), _ = self.complete(cookie, followup["attempt"], initial_count=1, final_count=5)
        self.assertEqual(status, 200)
        _, actual, _ = self.request("GET", "/api/metrics?scope=actual", cookie=cookie)
        _, demo, _ = self.request("GET", "/api/metrics?scope=demo", cookie=cookie)
        self.assertEqual(actual["started"], 1)
        self.assertEqual(actual["completed"], 1)
        self.assertEqual(demo["started"], 3)

        guest_cookie, _ = self.guest()
        _, guest_attempt, _ = self.start_attempt(guest_cookie, request_id="guest-actual", is_demo=False)
        self.assertTrue(guest_attempt["attempt"]["is_demo"])
        _, demo_after, _ = self.request("GET", "/api/metrics?scope=demo", cookie=cookie)
        self.assertEqual(demo_after["started"], 4)

    def test_metrics_do_not_leak_raw_answers_or_user_ids(self):
        cookie, _ = self.register("privacy")
        status, data, _ = self.request("GET", "/api/metrics?scope=all", cookie=cookie)
        self.assertEqual(status, 200)
        serialized = json.dumps(data, ensure_ascii=False)
        self.assertNotIn("answer_initial", serialized)
        self.assertNotIn("answer_followup", serialized)
        self.assertNotIn("user_id", serialized)
        self.assertNotIn("demo-seed-user", serialized)

    def test_session_and_data_survive_server_restart(self):
        cookie, _ = self.register("restart")
        _, started, _ = self.start_attempt(cookie)
        attempt_id = started["attempt"]["id"]
        self.answer(cookie, attempt_id, "initial")
        self.process.terminate()
        self.process.wait(timeout=5)
        self.start_server()
        status, reopened, _ = self.request("GET", f"/api/attempts/{attempt_id}", cookie=cookie)
        self.assertEqual(status, 200, reopened)
        self.assertEqual(reopened["attempt"]["answer_initial"], LONG_ANSWER)

    def test_authentication_validation(self):
        status, error, _ = self.request("POST", "/api/auth/register", {"email": "not-an-email", "password": "test-password-123"})
        self.assertEqual(status, 400)
        status, error, _ = self.request("POST", "/api/auth/register", {"email": "valid@example.com", "password": "short"})
        self.assertEqual(status, 400)
        status, error, _ = self.request("GET", "/api/tickets")
        self.assertEqual(status, 401)
        self.assertEqual(error["error"]["code"], "auth_required")
        status, error, _ = self.request("POST", "/api/auth/login", {"email": "missing@example.com", "password": "wrong-password"})
        self.assertEqual(status, 401)

    def test_audio_answer_is_stored_in_sqlite_and_protected_by_owner(self):
        cookie_a, _ = self.register("audio-owner")
        cookie_b, _ = self.register("audio-other")
        _, started, _ = self.start_attempt(cookie_a)
        attempt_id = started["attempt"]["id"]
        raw_audio = b"\x1aE\xdf\xa3" + bytes(range(256)) * 2
        payload = {
            "answer": "",
            "audio": {
                "data_base64": base64.b64encode(raw_audio).decode(),
                "mime": "audio/webm",
                "duration": 2.5,
            },
        }
        status, saved, _ = self.request("PUT", f"/api/attempts/{attempt_id}/initial", payload, cookie=cookie_a)
        self.assertEqual(status, 200, saved)
        self.assertIsNone(saved["attempt"]["answer_initial"])
        self.assertTrue(saved["attempt"]["audio"]["initial"]["has_audio"])
        self.assertEqual(saved["attempt"]["audio"]["initial"]["duration"], 2.5)

        db = sqlite3.connect(self.db_path)
        stored, status_text = db.execute(
            "SELECT answer_initial_audio, status FROM attempts WHERE id = ?", (attempt_id,)
        ).fetchone()
        db.close()
        self.assertEqual(stored, raw_audio)
        self.assertEqual(status_text, "initial_answered")

        status, audio, headers = self.request("GET", f"/api/attempts/{attempt_id}/audio/initial", cookie=cookie_a)
        self.assertEqual(status, 200)
        self.assertEqual(audio, raw_audio)
        self.assertEqual(headers["Content-Type"], "audio/webm")
        status, error, _ = self.request("GET", f"/api/attempts/{attempt_id}/audio/initial", cookie=cookie_b)
        self.assertEqual(status, 404)
        self.assertEqual(error["error"]["code"], "not_found")

        status, error, _ = self.request(
            "PUT", f"/api/attempts/{attempt_id}/followup",
            {"answer": "", "audio": {"data_base64": "eA==", "mime": "audio/webm", "duration": 2}},
            cookie=cookie_a,
        )
        self.assertEqual(status, 400)
        self.assertEqual(error["error"]["code"], "invalid_audio")

    def test_static_frontend_has_mobile_layout_and_no_external_dependencies(self):
        status, _, headers = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
        css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
        self.assertIn('name="viewport"', html)
        self.assertIn("@media (max-width: 640px)", css)
        self.assertNotIn("https://", html)
        self.assertIn("Content-Security-Policy", headers)

    def test_unknown_routes_and_wrong_stages_fail_safely(self):
        cookie, _ = self.register("stages")
        _, started, _ = self.start_attempt(cookie)
        attempt = started["attempt"]
        (status, error, _), _ = self.complete(cookie, attempt)
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "wrong_stage")
        status, error, _ = self.request("GET", "/api/does-not-exist", cookie=cookie)
        self.assertEqual(status, 404)
        status, error, _ = self.request("GET", "/api/metrics?scope=invalid", cookie=cookie)
        self.assertEqual(status, 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
