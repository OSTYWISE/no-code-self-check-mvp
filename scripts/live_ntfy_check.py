#!/usr/bin/env python3
"""One live ntfy publication plus independent cache read; requires explicit user approval."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def request(port, method, path, body=None, cookie=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    headers = {}
    payload = None
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if cookie:
        headers["Cookie"] = cookie
    conn.request(method, path, body=payload, headers=headers)
    response = conn.getresponse()
    raw = response.read()
    response_headers = dict(response.getheaders())
    data = json.loads(raw.decode("utf-8")) if raw else {}
    conn.close()
    if response.status >= 400:
        raise RuntimeError(f"{method} {path}: HTTP {response.status}: {data}")
    return data, response_headers


def main():
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic.startswith("pereskaz-hw3-"):
        raise SystemExit("Use a dedicated public homework topic: pereskaz-hw3-<random>")
    base_url = os.environ.get("NTFY_BASE_URL", "https://ntfy.sh").rstrip("/")
    with tempfile.TemporaryDirectory(prefix="pereskaz-live-") as temp:
        db_path = str(Path(temp) / "live.db")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        env = os.environ.copy()
        env["APP_ENV"] = "production"
        process = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1", "--port", str(port), "--db", db_path, "--no-seed"],
            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.time() + 10
            while True:
                try:
                    request(port, "GET", "/api/health")
                    break
                except (OSError, RuntimeError):
                    if time.time() > deadline:
                        raise
                    time.sleep(0.1)
            registered, headers = request(port, "POST", "/api/auth/register", {
                "email": f"synthetic-{time.time_ns()}@example.com", "password": "not-a-real-password-123",
            })
            cookie = headers["Set-Cookie"].split(";", 1)[0]
            started, _ = request(port, "POST", "/api/attempts", {
                "ticket_id": "chat-agent-automation", "request_id": "live-start-1", "is_demo": True,
            }, cookie)
            attempt_id = started["attempt"]["id"]
            answers = {
                "initial": "СИНТЕТИЧЕСКИЙ ОТВЕТ: чат отвечает, агент выбирает инструменты, автоматизация работает по событию.",
                "followup": "СИНТЕТИЧЕСКОЕ ДОПОЛНЕНИЕ: для фонового процесса нужны исполнитель и настроенный триггер.",
            }
            saved = None
            for stage, answer in answers.items():
                saved, _ = request(port, "PUT", f"/api/attempts/{attempt_id}/{stage}", {"answer": answer}, cookie)
            points = saved["attempt"]["ticket"]["key_points"]
            coverage = [
                {"id": point["id"], "covered_initial": index < 2, "covered_final": index < 4}
                for index, point in enumerate(points)
            ]
            completed, _ = request(port, "POST", f"/api/attempts/{attempt_id}/complete", {
                "request_id": "live-complete-1", "key_points": coverage,
            }, cookie)
            notification = completed["attempt"]["notification"]
            if notification["status"] != "delivered":
                raise RuntimeError(f"Live publication was not delivered; no automatic retry: {notification}")
            repeated, _ = request(port, "POST", f"/api/attempts/{attempt_id}/complete", {
                "request_id": "live-complete-1", "key_points": coverage,
            }, cookie)
            explicit_repeat, _ = request(port, "POST", f"/api/attempts/{attempt_id}/notify", {}, cookie)

            # Read-only external verification: ntfy cache should contain one matching message.
            with urlopen(f"{base_url}/{topic}/json?poll=1&since=all", timeout=15) as response:
                cache_raw = response.read().decode("utf-8")
            cache_messages = [json.loads(line) for line in cache_raw.splitlines() if line.strip()]
            matching = [item for item in cache_messages if item.get("event") == "message" and attempt_id in item.get("message", "")]
            evidence = {
                "tested_at": datetime.now(timezone.utc).isoformat(),
                "data_classification": "synthetic integration check; not a hypothesis participant",
                "public_topic": topic,
                "public_url": f"{base_url}/{topic}",
                "attempt_id": attempt_id,
                "ticket": "chat-agent-automation",
                "input_scores": {"initial": 4.0, "final": 8.0},
                "first_result": {
                    "status": completed["attempt"]["status"],
                    "notification": notification,
                },
                "repeat_completion_same_id": repeated["attempt"]["id"] == attempt_id,
                "explicit_repeat": explicit_repeat["notification"],
                "external_cache": {
                    "matching_message_count": len(matching),
                    "matching_message_ids": [item.get("id") for item in matching],
                    "messages": matching,
                },
                "checks": {
                    "result_completed": completed["attempt"]["status"] == "completed",
                    "external_id_returned": bool(notification.get("external_message_id")),
                    "repeat_suppressed_by_app": bool(explicit_repeat["notification"].get("repeat_suppressed")),
                    "one_matching_external_message": len(matching) == 1,
                    "no_answers_or_email_in_notification": all(
                        value not in json.dumps(matching, ensure_ascii=False)
                        for value in [*answers.values(), registered["user"]["email"]]
                    ),
                },
            }
            output = ROOT / "evidence" / "live-integration.json"
            output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
            if not all(evidence["checks"].values()):
                raise SystemExit(f"Evidence check failed: {evidence['checks']}")
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    main()
