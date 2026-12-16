"""SQLite persistence and seed data for the self-check MVP.

Only Python's standard library is used. Demo records are explicitly separated
from factual user records by attempts.is_demo.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_guest INTEGER NOT NULL DEFAULT 0 CHECK (is_guest IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    course TEXT NOT NULL,
    question TEXT NOT NULL,
    followup_question TEXT NOT NULL,
    reference_answer TEXT NOT NULL,
    key_points_json TEXT NOT NULL,
    position INTEGER NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS attempts (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ticket_id TEXT NOT NULL REFERENCES tickets(id),
    status TEXT NOT NULL CHECK (status IN ('started', 'initial_answered', 'followup_answered', 'completed')),
    answer_initial TEXT,
    answer_followup TEXT,
    answer_initial_audio BLOB,
    answer_followup_audio BLOB,
    answer_initial_audio_mime TEXT,
    answer_followup_audio_mime TEXT,
    answer_initial_audio_duration REAL,
    answer_followup_audio_duration REAL,
    score_initial REAL,
    score_final REAL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1)),
    start_request_id TEXT NOT NULL,
    complete_request_id TEXT,
    completion_hash TEXT,
    UNIQUE (user_id, start_request_id),
    UNIQUE (user_id, complete_request_id)
);

CREATE INDEX IF NOT EXISTS idx_attempts_user ON attempts(user_id, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_attempts_metrics ON attempts(is_demo, status);

CREATE TABLE IF NOT EXISTS attempt_key_points (
    attempt_id TEXT NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    key_point_id TEXT NOT NULL,
    covered_initial INTEGER NOT NULL DEFAULT 0 CHECK (covered_initial IN (0, 1)),
    covered_final INTEGER NOT NULL DEFAULT 0 CHECK (covered_final IN (0, 1)),
    PRIMARY KEY (attempt_id, key_point_id)
);

CREATE TABLE IF NOT EXISTS attempt_events (
    event_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    event_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_events_attempt ON attempt_events(attempt_id, created_at);

CREATE TABLE IF NOT EXISTS notification_deliveries (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id) ON DELETE CASCADE,
    provider TEXT NOT NULL DEFAULT 'ntfy',
    sequence_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'delivered', 'failed', 'unknown', 'not_configured')),
    message TEXT NOT NULL,
    external_message_id TEXT,
    http_status INTEGER,
    error_code TEXT,
    error_message TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_expires_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS notification_events (
    event_id TEXT PRIMARY KEY,
    attempt_id TEXT NOT NULL REFERENCES attempts(id) ON DELETE CASCADE,
    event_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_notifications_attempt ON notification_events(attempt_id, created_at);
"""

TICKETS = [
    {
        "id": "chat-agent-automation",
        "course": "Нейросети и no-code",
        "question": "Чем чат-бот, ИИ-агент и автоматизация отличаются друг от друга?",
        "followup_question": (
            "Приведи по одному продуктовому примеру для чата, агента и автоматизации. "
            "Почему одна инструкция агенту ещё не создаёт фоновую задачу?"
        ),
        "reference_answer": (
            "Чат формулирует ответ на запрос. Агент выбирает следующие действия и использует "
            "доступные инструменты. Автоматизация запускает заранее заданный процесс по событию "
            "или расписанию. Пример: сгруппировать отзывы — чат; изменить форму и запустить "
            "проверку — агент; после нового отзыва создать запись и отправить уведомление — "
            "автоматизация. Для фонового запуска нужен исполнитель и триггер, а не только текст "
            "инструкции. Источник: лекция 1, слайд 20."
        ),
        "key_points": [
            {"id": "definitions", "label": "Даны различия чата, агента и автоматизации"},
            {"id": "agent_tools", "label": "Агент выбирает действия и инструменты"},
            {"id": "automation_trigger", "label": "Автоматизация запускается по событию или расписанию"},
            {"id": "examples", "label": "Приведены продуктовые примеры"},
            {"id": "background", "label": "Объяснена необходимость исполнителя и триггера"},
        ],
        "position": 1,
    },
    {
        "id": "rag",
        "course": "Нейросети и no-code",
        "question": "Что такое RAG и зачем он нужен в продукте?",
        "followup_question": (
            "Откуда модель получит факты в твоём примере, как пользователь проверит ответ "
            "и какое ограничение RAG останется?"
        ),
        "reference_answer": (
            "RAG находит релевантные фрагменты документов или базы знаний и передаёт их модели "
            "вместе с вопросом. Затем модель генерирует ответ с опорой на выбранный контекст. "
            "Пользователю полезно показать источники фрагментов. RAG снижает риск выдуманных "
            "ответов, но не устраняет его: поиск может выбрать неверный фрагмент, а генерация — "
            "исказить его. Источник: лекция 2, слайды 12–13."
        ),
        "key_points": [
            {"id": "retrieval", "label": "Найдены релевантные фрагменты источников"},
            {"id": "context", "label": "Фрагменты переданы модели вместе с вопросом"},
            {"id": "generation", "label": "Ответ генерируется с опорой на контекст"},
            {"id": "limitations", "label": "Названы источники и ограничения подхода"},
        ],
        "position": 2,
    },
    {
        "id": "working-mvp",
        "course": "Нейросети и no-code",
        "question": "Что отличает работающий MVP от визуального прототипа?",
        "followup_question": (
            "Какое действие пользователя даст проверяемый результат и как ты проверишь "
            "сохранение, повтор, ошибку и доступ?"
        ),
        "reference_answer": (
            "В MVP пользователь выполняет действие и получает проверяемый результат, а не только "
            "видит экран. Данные сохраняются, результат можно найти после повторного открытия, "
            "права проверяются на сервере. Нужно отдельно проверить пустой ввод, повтор действия, "
            "сбой сохранения и ограничения доступа. Источник: лекция 3 и PDF ДЗ №2."
        ),
        "key_points": [
            {"id": "user_action", "label": "Есть действие пользователя"},
            {"id": "verifiable_result", "label": "Результат можно проверить"},
            {"id": "persistence", "label": "Состояние сохраняется"},
            {"id": "edge_cases", "label": "Проверены ошибка, повтор и доступ"},
        ],
        "position": 3,
    },
]


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 210_000)
    return f"pbkdf2_sha256$210000${salt.hex()}${digest.hex()}"


def connect(path: str | os.PathLike) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.execute("PRAGMA journal_mode = WAL")
    return db


def init_db(path: str | os.PathLike, seed_demo: bool = True) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = connect(path)
    try:
        db.executescript(SCHEMA)
        # Keep existing MVP databases compatible with audio answers.
        audio_columns = {
            "answer_initial_audio": "BLOB",
            "answer_followup_audio": "BLOB",
            "answer_initial_audio_mime": "TEXT",
            "answer_followup_audio_mime": "TEXT",
            "answer_initial_audio_duration": "REAL",
            "answer_followup_audio_duration": "REAL",
        }
        existing_columns = {row[1] for row in db.execute("PRAGMA table_info(attempts)").fetchall()}
        for name, kind in audio_columns.items():
            if name not in existing_columns:
                db.execute(f"ALTER TABLE attempts ADD COLUMN {name} {kind}")
        for ticket in TICKETS:
            db.execute(
                """
                INSERT INTO tickets (
                    id, course, question, followup_question, reference_answer,
                    key_points_json, position
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    course = excluded.course,
                    question = excluded.question,
                    followup_question = excluded.followup_question,
                    reference_answer = excluded.reference_answer,
                    key_points_json = excluded.key_points_json,
                    position = excluded.position
                """,
                (
                    ticket["id"], ticket["course"], ticket["question"],
                    ticket["followup_question"], ticket["reference_answer"],
                    json.dumps(ticket["key_points"], ensure_ascii=False), ticket["position"],
                ),
            )
        if seed_demo:
            _seed_demo_attempts(db)
        db.commit()
    finally:
        db.close()


def _seed_demo_attempts(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM attempts WHERE id = 'DEMO-A'").fetchone():
        return

    demo_user_id = "demo-seed-user"
    db.execute(
        "INSERT INTO users (id, email, password_hash, is_guest, created_at) VALUES (?, ?, ?, 1, ?)",
        (demo_user_id, "demo-seed@internal.invalid", password_hash(secrets.token_hex(32)), "2026-12-06T09:00:00Z"),
    )
    points = TICKETS[0]["key_points"]
    point_ids = [p["id"] for p in points]
    seed_rows = [
        {
            "id": "DEMO-A", "status": "completed", "start": "2026-12-06T10:00:00Z",
            "end": "2026-12-06T10:05:00Z", "initial": 2, "final": 4,
        },
        {
            "id": "DEMO-B", "status": "completed", "start": "2026-12-06T10:10:00Z",
            "end": "2026-12-06T10:15:00Z", "initial": 3, "final": 5,
        },
        {
            "id": "DEMO-C", "status": "initial_answered", "start": "2026-12-06T10:20:00Z",
            "end": None, "initial": 2, "final": 0,
        },
    ]
    for row in seed_rows:
        score_initial = round(10 * row["initial"] / len(points), 1)
        score_final = round(10 * row["final"] / len(points), 1) if row["status"] == "completed" else None
        db.execute(
            """
            INSERT INTO attempts (
                id, user_id, ticket_id, status, answer_initial, answer_followup,
                score_initial, score_final, started_at, completed_at, is_demo,
                start_request_id, complete_request_id, completion_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                row["id"], demo_user_id, TICKETS[0]["id"], row["status"],
                "УЧЕБНЫЙ ТЕКСТ: первый ответ для проверки расчётов.",
                "УЧЕБНЫЙ ТЕКСТ: дополнение после уточняющего вопроса." if row["status"] == "completed" else None,
                score_initial, score_final, row["start"], row["end"],
                f"seed-start-{row['id']}", f"seed-complete-{row['id']}" if row["end"] else None,
                "seed" if row["end"] else None,
            ),
        )
        for index, point_id in enumerate(point_ids):
            db.execute(
                "INSERT INTO attempt_key_points (attempt_id, key_point_id, covered_initial, covered_final) VALUES (?, ?, ?, ?)",
                (row["id"], point_id, int(index < row["initial"]), int(index < row["final"])),
            )
        event_names = ["attempt_started", "first_answer_submitted", "followup_shown"]
        if row["status"] == "completed":
            event_names.append("attempt_completed")
        for index, name in enumerate(event_names):
            db.execute(
                "INSERT INTO attempt_events (event_id, attempt_id, event_name, created_at, payload_json) VALUES (?, ?, ?, ?, ?)",
                (f"{row['id']}-event-{index + 1}", row["id"], name, row["start"], json.dumps({"is_demo": True})),
            )


def key_points_for(ticket_id: str) -> list[dict]:
    for ticket in TICKETS:
        if ticket["id"] == ticket_id:
            return ticket["key_points"]
    raise KeyError(ticket_id)
