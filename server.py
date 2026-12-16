#!/usr/bin/env python3
"""Self-check MVP server: JSON API + static frontend, standard library only."""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from db import connect, init_db, key_points_for, password_hash
from integrations import IntegrationError, publish_ntfy

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
SESSION_COOKIE = "self_check_session"
SESSION_DAYS = 7
MAX_BODY = 7_000_000
MAX_AUDIO_BYTES = 4_000_000
MAX_AUDIO_SECONDS = 180
AUDIO_MIMES = {"audio/webm", "audio/ogg", "audio/mp4", "audio/mpeg", "audio/wav", "audio/x-wav"}
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9-]{3,80}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(value: datetime | None = None) -> str:
    return (value or utcnow()).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, rounds, salt_hex, expected_hex = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), int(rounds))
        return hmac.compare_digest(digest.hex(), expected_hex)
    except (ValueError, TypeError):
        return False


def new_id(prefix: str = "") -> str:
    value = uuid.uuid4().hex
    return f"{prefix}{value}"


class AppHandler(BaseHTTPRequestHandler):
    server_version = "SelfCheckMVP/1.0"
    app_env = os.getenv("APP_ENV", "production")
    cookie_secure = os.getenv("COOKIE_SECURE", "0") == "1"
    db_path = os.getenv("APP_DB", str(ROOT / "data" / "app.db"))
    ntfy_base_url = os.getenv("NTFY_BASE_URL", "https://ntfy.sh")
    ntfy_topic = os.getenv("NTFY_TOPIC", "").strip()
    ntfy_timeout = float(os.getenv("NTFY_TIMEOUT", "5"))

    def db(self) -> sqlite3.Connection:
        return connect(self.db_path)

    def log_message(self, fmt: str, *args) -> None:
        print(f"[{iso()}] {self.client_address[0]} {fmt % args}")

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path.startswith("/api/"):
                self._api(method, path, parse_qs(parsed.query))
            elif method == "GET":
                self._static(path)
            else:
                self.error_json(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", "Метод не поддерживается")
        except PermissionError:
            # Authentication/ownership helpers have already sent the safe response.
            return
        except sqlite3.Error as exc:
            self.log_error("Database error: %s", exc)
            self.error_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "save_failed",
                "Не удалось сохранить данные. Повторите действие — введённый текст останется в форме.",
            )
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.log_error("Request error: %s", exc)
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_request", "Некорректные данные запроса")
        except Exception as exc:  # Safe fallback without leaking internals.
            self.log_error("Unhandled error: %s", exc)
            self.error_json(HTTPStatus.INTERNAL_SERVER_ERROR, "internal_error", "Внутренняя ошибка сервера")

    def _api(self, method: str, path: str, query: dict) -> None:
        if method == "GET" and path == "/api/health":
            self.json_response({"status": "ok", "time": iso()})
            return

        if method == "POST" and path == "/api/auth/register":
            self.register()
            return
        if method == "POST" and path == "/api/auth/login":
            self.login()
            return
        if method == "POST" and path == "/api/auth/guest":
            self.guest()
            return
        if method == "GET" and path == "/api/test-guest" and self.app_env == "test":
            # Headless QA helper: exists only in the explicit test environment.
            self.guest(redirect=True)
            return
        if method == "POST" and path == "/api/auth/logout":
            self.logout()
            return
        if method == "GET" and path == "/api/auth/me":
            user = self.current_user()
            self.json_response({"user": self.public_user(user)})
            return

        user = self.current_user()
        if method == "GET" and path == "/api/tickets":
            db = self.db()
            try:
                rows = db.execute("SELECT * FROM tickets ORDER BY position").fetchall()
                self.json_response({"tickets": [self.ticket_public(row) for row in rows]})
            finally:
                db.close()
            return
        if method == "POST" and path == "/api/attempts":
            self.start_attempt(user)
            return
        if method == "GET" and path == "/api/attempts":
            self.list_attempts(user)
            return
        if method == "GET" and path == "/api/metrics":
            self.metrics(query)
            return

        audio_match = re.fullmatch(r"/api/attempts/([^/]+)/audio/(initial|followup)", path)
        if method == "GET" and audio_match:
            attempt_id, stage = audio_match.groups()
            if ATTEMPT_ID_RE.fullmatch(attempt_id):
                self.audio_answer(user, attempt_id, stage)
                return

        match = re.fullmatch(r"/api/attempts/([^/]+)(?:/(initial|followup|complete|notify))?", path)
        if match:
            attempt_id, action = match.groups()
            if not ATTEMPT_ID_RE.fullmatch(attempt_id):
                self.error_json(HTTPStatus.NOT_FOUND, "not_found", "Попытка не найдена")
                return
            if method == "GET" and action is None:
                self.get_attempt(user, attempt_id)
                return
            if method == "PUT" and action in ("initial", "followup"):
                self.answer_stage(user, attempt_id, action)
                return
            if method == "POST" and action == "complete":
                self.complete_attempt(user, attempt_id)
                return
            if method == "POST" and action == "notify":
                db = self.db()
                try:
                    notification = self.deliver_notification(db, user, attempt_id, explicit=True)
                    if notification is not None:
                        self.json_response({"notification": notification})
                finally:
                    db.close()
                return

        self.error_json(HTTPStatus.NOT_FOUND, "not_found", "Адрес не найден")

    # ---------- Authentication ----------

    def public_user(self, row: sqlite3.Row) -> dict:
        return {"id": row["id"], "email": row["email"], "is_guest": bool(row["is_guest"])}

    def current_user(self) -> sqlite3.Row:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE)
        if not morsel:
            self.error_json(HTTPStatus.UNAUTHORIZED, "auth_required", "Войдите или откройте демо-доступ")
            raise PermissionError("auth_required")
        db = self.db()
        try:
            row = db.execute(
                """
                SELECT u.* FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ? AND s.expires_at > ?
                """,
                (token_hash(morsel.value), iso()),
            ).fetchone()
            if not row:
                self.error_json(HTTPStatus.UNAUTHORIZED, "invalid_session", "Сессия истекла, войдите заново")
                raise PermissionError("invalid_session")
            return row
        finally:
            db.close()

    def create_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        db = self.db()
        try:
            with db:
                db.execute(
                    "INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                    (token_hash(token), user_id, iso(), iso(utcnow() + timedelta(days=SESSION_DAYS))),
                )
        finally:
            db.close()
        return token

    def session_cookie(self, token: str) -> str:
        parts = [
            f"{SESSION_COOKIE}={token}", "Path=/", "HttpOnly", "SameSite=Lax",
            f"Max-Age={SESSION_DAYS * 86400}",
        ]
        if self.cookie_secure:
            parts.append("Secure")
        return "; ".join(parts)

    def register(self) -> None:
        data = self.body_json()
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        if not EMAIL_RE.fullmatch(email):
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_email", "Укажите корректный email")
            return
        if len(password) < 8 or len(password) > 200:
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_password", "Пароль должен содержать от 8 до 200 символов")
            return
        user_id = new_id("user-")
        db = self.db()
        try:
            with db:
                db.execute(
                    "INSERT INTO users (id, email, password_hash, is_guest, created_at) VALUES (?, ?, ?, 0, ?)",
                    (user_id, email, password_hash(password), iso()),
                )
        except sqlite3.IntegrityError:
            self.error_json(HTTPStatus.CONFLICT, "email_exists", "Такой email уже зарегистрирован")
            return
        finally:
            db.close()
        token = self.create_session(user_id)
        db = self.db()
        try:
            user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            self.json_response({"user": self.public_user(user)}, cookie=self.session_cookie(token), status=HTTPStatus.CREATED)
        finally:
            db.close()

    def login(self) -> None:
        data = self.body_json()
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        db = self.db()
        try:
            user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        finally:
            db.close()
        if not user or not verify_password(password, user["password_hash"]):
            self.error_json(HTTPStatus.UNAUTHORIZED, "invalid_credentials", "Неверный email или пароль")
            return
        token = self.create_session(user["id"])
        self.json_response({"user": self.public_user(user)}, cookie=self.session_cookie(token))

    def guest(self, redirect: bool = False) -> None:
        user_id = new_id("guest-")
        email = f"{user_id}@guest.local"
        db = self.db()
        try:
            with db:
                db.execute(
                    "INSERT INTO users (id, email, password_hash, is_guest, created_at) VALUES (?, ?, ?, 1, ?)",
                    (user_id, email, password_hash(secrets.token_hex(24)), iso()),
                )
        finally:
            db.close()
        token = self.create_session(user_id)
        if redirect:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", "/")
            self.send_header("Set-Cookie", self.session_cookie(token))
            self.security_headers()
            self.end_headers()
            return
        db = self.db()
        try:
            user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            self.json_response({"user": self.public_user(user)}, cookie=self.session_cookie(token), status=HTTPStatus.CREATED)
        finally:
            db.close()

    def logout(self) -> None:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get(SESSION_COOKIE)
        if morsel:
            db = self.db()
            try:
                with db:
                    db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(morsel.value),))
            finally:
                db.close()
        self.json_response({"ok": True}, cookie=f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")

    # ---------- Tickets and attempts ----------

    def ticket_public(self, row: sqlite3.Row) -> dict:
        return {
            "id": row["id"], "course": row["course"], "question": row["question"],
            "followup_question": row["followup_question"],
            "reference_answer": row["reference_answer"],
            "key_points": json.loads(row["key_points_json"]),
        }

    def start_attempt(self, user: sqlite3.Row) -> None:
        data = self.body_json()
        ticket_id = str(data.get("ticket_id", ""))
        request_id = str(data.get("request_id", "")).strip()
        if not request_id or len(request_id) > 100:
            self.error_json(HTTPStatus.BAD_REQUEST, "request_id_required", "Нужен request_id для защиты от повтора")
            return
        if self.should_fail_save():
            self.error_json(HTTPStatus.SERVICE_UNAVAILABLE, "save_failed", "Учебный сбой сохранения: попробуйте ещё раз")
            return
        db = self.db()
        try:
            if not db.execute("SELECT 1 FROM tickets WHERE id = ?", (ticket_id,)).fetchone():
                self.error_json(HTTPStatus.BAD_REQUEST, "unknown_ticket", "Выберите билет из списка")
                return
            existing = db.execute(
                "SELECT * FROM attempts WHERE user_id = ? AND start_request_id = ?",
                (user["id"], request_id),
            ).fetchone()
            if existing:
                if existing["ticket_id"] != ticket_id:
                    self.error_json(HTTPStatus.CONFLICT, "request_reused", "Этот request_id уже использован для другого билета")
                    return
                self.json_response({"attempt": self.attempt_public(db, existing)})
                return
            attempt_id = new_id("attempt-")
            is_demo = 1 if user["is_guest"] else int(bool(data.get("is_demo", False)))
            with db:
                db.execute(
                    """
                    INSERT INTO attempts (
                        id, user_id, ticket_id, status, started_at, is_demo, start_request_id
                    ) VALUES (?, ?, ?, 'started', ?, ?, ?)
                    """,
                    (attempt_id, user["id"], ticket_id, iso(), is_demo, request_id),
                )
                self.insert_event(db, attempt_id, "attempt_started", {"is_demo": bool(is_demo)})
            row = db.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
            self.json_response({"attempt": self.attempt_public(db, row)}, status=HTTPStatus.CREATED)
        finally:
            db.close()

    def list_attempts(self, user: sqlite3.Row) -> None:
        db = self.db()
        try:
            rows = db.execute(
                "SELECT * FROM attempts WHERE user_id = ? ORDER BY started_at DESC LIMIT 100",
                (user["id"],),
            ).fetchall()
            self.json_response({"attempts": [self.attempt_public(db, row) for row in rows]})
        finally:
            db.close()

    def get_attempt(self, user: sqlite3.Row, attempt_id: str) -> None:
        db = self.db()
        try:
            row = self.owned_attempt(db, user, attempt_id)
            self.json_response({"attempt": self.attempt_public(db, row)})
        finally:
            db.close()

    def owned_attempt(self, db: sqlite3.Connection, user: sqlite3.Row, attempt_id: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM attempts WHERE id = ? AND user_id = ?",
            (attempt_id, user["id"]),
        ).fetchone()
        if not row:
            self.error_json(HTTPStatus.NOT_FOUND, "not_found", "Попытка не найдена или недоступна")
            raise PermissionError("not_found")
        return row

    def answer_stage(self, user: sqlite3.Row, attempt_id: str, stage: str) -> None:
        data = self.body_json()
        answer = str(data.get("answer", "")).strip()
        audio = None
        if data.get("audio") is not None:
            try:
                audio = self.decode_audio(data["audio"])
            except ValueError as exc:
                self.error_json(HTTPStatus.BAD_REQUEST, "invalid_audio", str(exc))
                return
        if audio is None and len(answer) < 20:
            self.error_json(HTTPStatus.BAD_REQUEST, "answer_too_short", "Запишите голосовой ответ или введите не менее 20 символов")
            return
        if len(answer) > 5000:
            self.error_json(HTTPStatus.BAD_REQUEST, "answer_too_long", "Текстовая расшифровка должна содержать не более 5000 символов")
            return
        if self.should_fail_save():
            self.error_json(HTTPStatus.SERVICE_UNAVAILABLE, "save_failed", "Учебный сбой сохранения: ответ оставлен в форме, повторите отправку")
            return
        db = self.db()
        try:
            attempt = self.owned_attempt(db, user, attempt_id)
            expected = "started" if stage == "initial" else "initial_answered"
            next_status = "initial_answered" if stage == "initial" else "followup_answered"
            column = "answer_initial" if stage == "initial" else "answer_followup"
            answer_to_store = answer or None
            if attempt["status"] != expected:
                if attempt[column] == answer_to_store:
                    self.json_response({"attempt": self.attempt_public(db, attempt)})
                    return
                self.error_json(HTTPStatus.CONFLICT, "stage_already_passed", "Этот этап уже сохранён; обновите страницу")
                return
            with db:
                db.execute(
                    f"""
                    UPDATE attempts
                    SET {column} = ?, {column}_audio = ?, {column}_audio_mime = ?,
                        {column}_audio_duration = ?, status = ?
                    WHERE id = ?
                    """,
                    (
                        answer_to_store,
                        audio["blob"] if audio else None,
                        audio["mime"] if audio else None,
                        audio["duration"] if audio else None,
                        next_status,
                        attempt_id,
                    ),
                )
                self.insert_event(
                    db,
                    attempt_id,
                    "first_answer_submitted" if stage == "initial" else "followup_answer_submitted",
                    {"answer_kind": "audio" if audio else "text"},
                )
                if stage == "initial":
                    self.insert_event(db, attempt_id, "followup_shown")
            row = db.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
            self.json_response({"attempt": self.attempt_public(db, row)})
        finally:
            db.close()

    def decode_audio(self, data: dict) -> dict:
        if not isinstance(data, dict):
            raise ValueError("Аудио должно быть объектом с data_base64, mime и duration")
        encoded = str(data.get("data_base64", ""))
        if encoded.startswith("data:"):
            encoded = encoded.split(",", 1)[-1]
        try:
            blob = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("Аудио имеет некорректный base64-формат")
        if len(blob) < 100:
            raise ValueError("Аудиозапись пустая или слишком короткая")
        if len(blob) > MAX_AUDIO_BYTES:
            raise ValueError("Аудиозапись превышает 4 МБ; запишите более короткий ответ")
        mime = str(data.get("mime", "")).split(";", 1)[0].strip().lower()
        if mime not in AUDIO_MIMES:
            raise ValueError("Поддерживаются аудио webm, ogg, mp4, mpeg и wav")
        try:
            duration = float(data.get("duration", 0))
        except (TypeError, ValueError):
            raise ValueError("Длительность аудио указана некорректно")
        if not 0 < duration <= MAX_AUDIO_SECONDS:
            raise ValueError("Длительность аудио должна быть от 0 до 180 секунд")
        return {"blob": blob, "mime": mime, "duration": round(duration, 2)}

    def audio_answer(self, user: sqlite3.Row, attempt_id: str, stage: str) -> None:
        db = self.db()
        try:
            self.owned_attempt(db, user, attempt_id)
            row = db.execute(
                f"SELECT answer_{stage}_audio AS blob, answer_{stage}_audio_mime AS mime FROM attempts WHERE id = ?",
                (attempt_id,),
            ).fetchone()
            blob = row["blob"]
            if not blob:
                self.error_json(HTTPStatus.NOT_FOUND, "audio_not_found", "Аудиозапись не найдена")
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", row["mime"] or "application/octet-stream")
            self.send_header("Content-Length", str(len(blob)))
            self.send_header("Cache-Control", "private, no-store")
            self.security_headers()
            self.end_headers()
            self.wfile.write(blob)
        finally:
            db.close()

    def audio_public(self, row: sqlite3.Row, stage: str) -> dict:
        blob = row[f"answer_{stage}_audio"]
        return {
            "has_audio": bool(blob),
            "mime": row[f"answer_{stage}_audio_mime"],
            "duration": row[f"answer_{stage}_audio_duration"],
            "url": f"/api/attempts/{row['id']}/audio/{stage}" if blob else None,
        }

    def complete_attempt(self, user: sqlite3.Row, attempt_id: str) -> None:
        data = self.body_json()
        request_id = str(data.get("request_id", "")).strip()
        if not request_id or len(request_id) > 100:
            self.error_json(HTTPStatus.BAD_REQUEST, "request_id_required", "Нужен request_id для защиты от повтора")
            return
        if self.should_fail_save():
            self.error_json(HTTPStatus.SERVICE_UNAVAILABLE, "save_failed", "Учебный сбой сохранения: ответ и отметки не потеряны, повторите")
            return
        db = self.db()
        try:
            attempt = self.owned_attempt(db, user, attempt_id)
            points = key_points_for(attempt["ticket_id"])
            expected_ids = {point["id"] for point in points}
            supplied = data.get("key_points")
            if not isinstance(supplied, list) or len(supplied) != len(points):
                self.error_json(HTTPStatus.BAD_REQUEST, "rubric_incomplete", "Отметьте каждый пункт рубрики до и после уточнения")
                return
            coverage = {}
            for item in supplied:
                point_id = str(item.get("id", ""))
                if point_id in coverage or point_id not in expected_ids:
                    self.error_json(HTTPStatus.BAD_REQUEST, "rubric_invalid", "Рубрика содержит неизвестный или повторный пункт")
                    return
                if not isinstance(item.get("covered_initial"), bool) or not isinstance(item.get("covered_final"), bool):
                    self.error_json(HTTPStatus.BAD_REQUEST, "rubric_invalid", "Для каждого пункта нужны две отметки true/false")
                    return
                coverage[point_id] = {
                    "covered_initial": item["covered_initial"],
                    "covered_final": item["covered_final"],
                }
            completion_hash = hashlib.sha256(
                json.dumps(coverage, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            if attempt["status"] == "completed":
                if attempt["completion_hash"] == completion_hash:
                    self.json_response({"attempt": self.attempt_public(db, attempt)})
                    return
                self.error_json(HTTPStatus.CONFLICT, "already_completed", "Попытка уже завершена; изменения создайте как новую попытку")
                return
            if attempt["status"] != "followup_answered":
                self.error_json(HTTPStatus.CONFLICT, "wrong_stage", "Сначала сохраните оба ответа")
                return
            score_initial = round(10 * sum(v["covered_initial"] for v in coverage.values()) / len(points), 1)
            score_final = round(10 * sum(v["covered_final"] for v in coverage.values()) / len(points), 1)
            with db:
                db.execute("DELETE FROM attempt_key_points WHERE attempt_id = ?", (attempt_id,))
                for point_id, values in coverage.items():
                    db.execute(
                        "INSERT INTO attempt_key_points (attempt_id, key_point_id, covered_initial, covered_final) VALUES (?, ?, ?, ?)",
                        (attempt_id, point_id, int(values["covered_initial"]), int(values["covered_final"])),
                    )
                db.execute(
                    """
                    UPDATE attempts
                    SET status = 'completed', score_initial = ?, score_final = ?,
                        completed_at = ?, complete_request_id = ?, completion_hash = ?
                    WHERE id = ?
                    """,
                    (score_initial, score_final, iso(), request_id, completion_hash, attempt_id),
                )
                self.insert_event(db, attempt_id, "attempt_completed", {
                    "score_initial": score_initial, "score_final": score_final,
                })
            # Commit the result first; a notification outage cannot lose the answer.
            self.deliver_notification(db, user, attempt_id)
            row = db.execute("SELECT * FROM attempts WHERE id = ?", (attempt_id,)).fetchone()
            self.json_response({"attempt": self.attempt_public(db, row)})
        finally:
            db.close()

    def attempt_public(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict:
        ticket = db.execute("SELECT * FROM tickets WHERE id = ?", (row["ticket_id"],)).fetchone()
        coverage_rows = db.execute(
            "SELECT * FROM attempt_key_points WHERE attempt_id = ?",
            (row["id"],),
        ).fetchall()
        coverage = {
            item["key_point_id"]: {
                "covered_initial": bool(item["covered_initial"]),
                "covered_final": bool(item["covered_final"]),
            }
            for item in coverage_rows
        }
        return {
            "id": row["id"], "ticket_id": row["ticket_id"], "status": row["status"],
            "answer_initial": row["answer_initial"], "answer_followup": row["answer_followup"],
            "score_initial": row["score_initial"], "score_final": row["score_final"],
            "started_at": row["started_at"], "completed_at": row["completed_at"],
            "is_demo": bool(row["is_demo"]), "ticket": self.ticket_public(ticket),
            "key_point_coverage": coverage,
            "audio": {
                "initial": self.audio_public(row, "initial"),
                "followup": self.audio_public(row, "followup"),
            },
            "notification": self.notification_public(db, row["id"]),
        }

    def insert_event(self, db: sqlite3.Connection, attempt_id: str, name: str, payload: dict | None = None) -> None:
        db.execute(
            "INSERT INTO attempt_events (event_id, attempt_id, event_name, created_at, payload_json) VALUES (?, ?, ?, ?, ?)",
            (new_id("event-"), attempt_id, name, iso(), json.dumps(payload or {}, ensure_ascii=False)),
        )

    # ---------- External notification (ntfy) ----------

    def insert_notification_event(self, db: sqlite3.Connection, attempt_id: str, name: str, payload: dict | None = None) -> None:
        db.execute(
            "INSERT INTO notification_events (event_id, attempt_id, event_name, created_at, payload_json) VALUES (?, ?, ?, ?, ?)",
            (new_id("ntfy-event-"), attempt_id, name, iso(), json.dumps(payload or {}, ensure_ascii=False)),
        )

    def notification_public(self, db: sqlite3.Connection, attempt_id: str) -> dict:
        row = db.execute("SELECT * FROM notification_deliveries WHERE attempt_id = ?", (attempt_id,)).fetchone()
        if not row:
            return {"provider": "ntfy", "status": "not_created", "attempt_count": 0, "events": []}
        events = db.execute(
            "SELECT event_name, created_at, payload_json FROM notification_events WHERE attempt_id = ? ORDER BY created_at, rowid",
            (attempt_id,),
        ).fetchall()
        return {
            "provider": row["provider"], "status": row["status"],
            "external_message_id": row["external_message_id"],
            "http_status": row["http_status"], "error_code": row["error_code"],
            "error_message": row["error_message"], "attempt_count": row["attempt_count"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "delivered_at": row["delivered_at"],
            "events": [
                {
                    "event_name": event["event_name"], "created_at": event["created_at"],
                    "payload": json.loads(event["payload_json"]),
                }
                for event in events
            ],
        }

    def notification_snapshot(self, db: sqlite3.Connection, attempt: sqlite3.Row) -> str:
        ticket = db.execute("SELECT question, key_points_json FROM tickets WHERE id = ?", (attempt["ticket_id"],)).fetchone()
        coverage = {
            row["key_point_id"]: bool(row["covered_final"])
            for row in db.execute(
                "SELECT key_point_id, covered_final FROM attempt_key_points WHERE attempt_id = ?", (attempt["id"],),
            ).fetchall()
        }
        points = json.loads(ticket["key_points_json"])
        weak = [point["label"] for point in points if not coverage.get(point["id"], False)]
        next_step = "Повторить: " + "; ".join(weak) if weak else "Следующий шаг: выбрать другой билет"
        return (
            f"Самопроверка завершена\nБилет: {ticket['question']}\n"
            f"Результат: {attempt['score_initial']} → {attempt['score_final']} из 10\n"
            f"{next_step}\nID попытки: {attempt['id']}"
        )

    def deliver_notification(
        self, db: sqlite3.Connection, user: sqlite3.Row, attempt_id: str, explicit: bool = False,
    ) -> dict | None:
        attempt = self.owned_attempt(db, user, attempt_id)
        if attempt["status"] != "completed":
            self.error_json(HTTPStatus.CONFLICT, "wrong_stage", "Сначала завершите самопроверку")
            return None

        now = iso()
        lease_token = new_id("lease-")
        lease_expires = iso(utcnow() + timedelta(seconds=max(35, int(self.ntfy_timeout) + 30)))
        db.execute("BEGIN IMMEDIATE")
        try:
            row = db.execute("SELECT * FROM notification_deliveries WHERE attempt_id = ?", (attempt_id,)).fetchone()
            if row and row["status"] == "delivered":
                if explicit:
                    self.insert_notification_event(db, attempt_id, "repeat_suppressed", {"external_message_id": row["external_message_id"]})
                db.commit()
                result = self.notification_public(db, attempt_id)
                result["repeat_suppressed"] = True
                return result
            if row and row["status"] == "pending" and row["lease_expires_at"] and row["lease_expires_at"] > now:
                db.commit()
                return self.notification_public(db, attempt_id)
            if not self.ntfy_topic:
                if not row:
                    db.execute(
                        """INSERT INTO notification_deliveries (
                            attempt_id, sequence_id, status, message, created_at, updated_at
                        ) VALUES (?, ?, 'not_configured', '', ?, ?)""",
                        (attempt_id, "ntfy-" + hashlib.sha256(attempt_id.encode()).hexdigest()[:24], now, now),
                    )
                    self.insert_notification_event(db, attempt_id, "integration_not_configured")
                db.commit()
                return self.notification_public(db, attempt_id)

            message = row["message"] if row and row["message"] else self.notification_snapshot(db, attempt)
            sequence_id = row["sequence_id"] if row else "ntfy-" + hashlib.sha256(attempt_id.encode()).hexdigest()[:24]
            attempt_count = (row["attempt_count"] if row else 0) + 1
            if not row:
                db.execute(
                    """INSERT INTO notification_deliveries (
                        attempt_id, sequence_id, status, message, attempt_count,
                        lease_token, lease_expires_at, created_at, updated_at
                    ) VALUES (?, ?, 'pending', ?, ?, ?, ?, ?, ?)""",
                    (attempt_id, sequence_id, message, attempt_count, lease_token, lease_expires, now, now),
                )
            else:
                db.execute(
                    """UPDATE notification_deliveries SET
                        status = 'pending', message = ?, attempt_count = ?, lease_token = ?, lease_expires_at = ?,
                        error_code = NULL, error_message = NULL, updated_at = ?
                    WHERE attempt_id = ?""",
                    (message, attempt_count, lease_token, lease_expires, now, attempt_id),
                )
            self.insert_notification_event(db, attempt_id, "delivery_started", {"attempt": attempt_count})
            db.commit()
        except Exception:
            db.rollback()
            raise

        try:
            delivered = publish_ntfy(
                base_url=self.ntfy_base_url, topic=self.ntfy_topic, sequence_id=sequence_id,
                message=message, timeout=self.ntfy_timeout,
            )
        except IntegrationError as exc:
            status = "unknown" if exc.uncertain else "failed"
            with db:
                db.execute(
                    """UPDATE notification_deliveries SET
                        status = ?, http_status = ?, error_code = ?, error_message = ?,
                        lease_token = NULL, lease_expires_at = NULL, updated_at = ?
                    WHERE attempt_id = ? AND lease_token = ?""",
                    (status, exc.http_status, exc.code, exc.message, iso(), attempt_id, lease_token),
                )
                self.insert_notification_event(db, attempt_id, "delivery_unconfirmed" if exc.uncertain else "delivery_failed", {
                    "attempt": attempt_count, "http_status": exc.http_status, "error_code": exc.code,
                })
            return self.notification_public(db, attempt_id)

        with db:
            db.execute(
                """UPDATE notification_deliveries SET
                    status = 'delivered', external_message_id = ?, http_status = ?,
                    error_code = NULL, error_message = NULL, lease_token = NULL,
                    lease_expires_at = NULL, updated_at = ?, delivered_at = ?
                WHERE attempt_id = ? AND lease_token = ?""",
                (delivered.external_id, delivered.http_status, iso(), iso(), attempt_id, lease_token),
            )
            self.insert_notification_event(db, attempt_id, "delivered", {
                "attempt": attempt_count, "external_message_id": delivered.external_id,
                "http_status": delivered.http_status,
            })
        return self.notification_public(db, attempt_id)

    # ---------- Metrics ----------

    def metrics(self, query: dict) -> None:
        scope = query.get("scope", ["demo"])[0]
        conditions = {"all": "1 = 1", "demo": "a.is_demo = 1", "actual": "a.is_demo = 0"}
        if scope not in conditions:
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_scope", "scope должен быть all, demo или actual")
            return
        condition = conditions[scope]
        db = self.db()
        try:
            started = db.execute(f"SELECT COUNT(*) AS n FROM attempts a WHERE {condition}").fetchone()["n"]
            completed = db.execute(f"SELECT COUNT(*) AS n FROM attempts a WHERE {condition} AND a.status = 'completed'").fetchone()["n"]
            averages = db.execute(
                f"""
                SELECT AVG(a.score_final) AS average_final,
                       AVG(a.score_final - a.score_initial) AS average_gain
                FROM attempts a
                WHERE {condition} AND a.status = 'completed'
                """
            ).fetchone()
            durations = sorted(
                int((parse_iso(row["completed_at"]) - parse_iso(row["started_at"])).total_seconds())
                for row in db.execute(
                    f"SELECT started_at, completed_at FROM attempts a WHERE {condition} AND a.status = 'completed'"
                ).fetchall()
            )
            median_seconds = None
            if durations:
                middle = len(durations) // 2
                median_seconds = durations[middle] if len(durations) % 2 else round((durations[middle - 1] + durations[middle]) / 2)

            ticket_labels = {
                row["id"]: {p["id"]: p["label"] for p in json.loads(row["key_points_json"])}
                for row in db.execute("SELECT id, key_points_json FROM tickets").fetchall()
            }
            grouped = {}
            rows = db.execute(
                f"""
                SELECT a.id AS attempt_id, a.ticket_id, k.key_point_id, k.covered_final
                FROM attempts a
                JOIN attempt_key_points k ON k.attempt_id = a.id
                WHERE {condition} AND a.status = 'completed'
                """
            ).fetchall()
            for row in rows:
                key = (row["ticket_id"], row["key_point_id"])
                bucket = grouped.setdefault(key, {"attempts": set(), "missed": 0})
                bucket["attempts"].add(row["attempt_id"])
                if not row["covered_final"]:
                    bucket["missed"] += 1
            weak_points = []
            for (ticket_id, point_id), bucket in grouped.items():
                total = len(bucket["attempts"])
                weak_points.append({
                    "ticket_id": ticket_id,
                    "key_point_id": point_id,
                    "label": ticket_labels.get(ticket_id, {}).get(point_id, point_id),
                    "missed": bucket["missed"], "total": total,
                    "share": round(100 * bucket["missed"] / total, 1) if total else None,
                })
            weak_points.sort(key=lambda item: (item["share"], item["missed"]), reverse=True)
            self.json_response({
                "scope": scope,
                "started": started,
                "completed": completed,
                "completion_rate": round(100 * completed / started, 1) if started else None,
                "average_final": round(averages["average_final"], 1) if averages["average_final"] is not None else None,
                "average_gain": round(averages["average_gain"], 1) if averages["average_gain"] is not None else None,
                "median_seconds": median_seconds,
                "weak_points": weak_points,
                "note": "Оценки — самопроверка по рубрике, а не объективное доказательство обучения.",
            })
        finally:
            db.close()

    # ---------- Request/response helpers ----------

    def should_fail_save(self) -> bool:
        return self.app_env == "test" and self.headers.get("X-Test-Fail-Save") == "1"

    def body_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_body", "Тело запроса пустое или слишком большое")
            raise ValueError("invalid body")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            self.error_json(HTTPStatus.BAD_REQUEST, "invalid_body", "Ожидается JSON-объект")
            raise ValueError("not an object")
        return data

    def json_response(self, payload: dict, status: HTTPStatus = HTTPStatus.OK, cookie: str | None = None) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.security_headers()
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def error_json(self, status: HTTPStatus, code: str, message: str) -> None:
        self.json_response({"error": {"code": code, "message": message}}, status=status)

    def security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'")

    def _static(self, path: str) -> None:
        requested = "index.html" if path in ("/", "") else unquote(path.lstrip("/"))
        candidate = (STATIC / requested).resolve()
        if STATIC.resolve() not in candidate.parents or not candidate.is_file():
            self.error_json(HTTPStatus.NOT_FOUND, "not_found", "Страница не найдена")
            return
        data = candidate.read_bytes()
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Self-check MVP")
    parser.add_argument("--host", default=os.getenv("APP_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "8765")))
    parser.add_argument("--db", default=os.getenv("APP_DB", str(ROOT / "data" / "app.db")))
    parser.add_argument("--env", default=os.getenv("APP_ENV", "production"), choices=["production", "test"])
    parser.add_argument("--no-seed", action="store_true", help="Do not create labelled demo attempts")
    args = parser.parse_args()

    init_db(args.db, seed_demo=not args.no_seed)
    AppHandler.db_path = args.db
    AppHandler.app_env = args.env
    AppHandler.cookie_secure = os.getenv("COOKIE_SECURE", "0") == "1"
    server = ThreadingHTTPServer((args.host, args.port), AppHandler)
    print(f"Self-check MVP: http://{args.host}:{args.port} (db={args.db}, env={args.env})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
