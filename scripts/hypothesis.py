#!/usr/bin/env python3
"""Record real paired hypothesis observations and calculate the preregistered criterion."""

from __future__ import annotations

import argparse
import csv
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CSV_PATH = ROOT / "evidence" / "hypothesis-results.csv"
SUMMARY_PATH = ROOT / "evidence" / "hypothesis-summary.json"
FIELDS = [
    "participant", "order", "condition", "task_id", "started_at", "finished_at",
    "seconds", "score_correct", "next_step_correct", "both_correct", "notes",
]


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_rows():
    if not CSV_PATH.exists():
        return []
    with CSV_PATH.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def yes_no(prompt):
    value = input(prompt).strip().lower()
    if value not in ("y", "n", "д", "н"):
        raise ValueError("Введите y/n")
    return value in ("y", "д")


def record(args):
    rows = read_rows()
    key = (args.participant, args.condition)
    if any((row["participant"], row["condition"]) == key for row in rows):
        raise SystemExit(f"Уже есть наблюдение {key}; дубль не записан")
    print("Задача участнику: для указанной завершённой попытки назови финальный балл и первый пункт «Повторить».")
    print(f"Условие: {args.condition}; учебный результат: {args.task_id}. Не подсказывайте расположение значений.")
    input("Нажмите Enter в момент показа задания…")
    started = now()
    timer = time_monotonic()
    input("Нажмите Enter сразу после ответа участника…")
    seconds = round(time_monotonic() - timer, 2)
    finished = now()
    score_correct = yes_no("Балл назван правильно? [y/n] ")
    next_correct = yes_no("Первый пункт «Повторить» назван правильно? [y/n] ")
    notes = input("Наблюдение без интерпретации (можно пусто): ").strip()
    row = {
        "participant": args.participant, "order": args.order.upper(), "condition": args.condition,
        "task_id": args.task_id, "started_at": started, "finished_at": finished,
        "seconds": seconds, "score_correct": int(score_correct), "next_step_correct": int(next_correct),
        "both_correct": int(score_correct and next_correct), "notes": notes,
    }
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)
    exists = CSV_PATH.exists()
    with CSV_PATH.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(row)
    print(f"Записано: {seconds} с; оба значения верны: {bool(row['both_correct'])}")


def time_monotonic():
    # Local import keeps the recording path explicit and portable.
    import time
    return time.monotonic()


def summarize(_args):
    rows = read_rows()
    participants = sorted({row["participant"] for row in rows})
    result = {
        "calculated_at": now(), "actual_participants": len(participants), "participant_ids": participants,
        "source": "evidence/hypothesis-results.csv", "conditions": {},
        "criterion": "n>=3; ntfy median at least 10 seconds lower; ntfy both-correct share >= 0.8",
    }
    for condition in ("history", "ntfy"):
        selected = [row for row in rows if row["condition"] == condition]
        times = [float(row["seconds"]) for row in selected]
        correct = [int(row["both_correct"]) for row in selected]
        result["conditions"][condition] = {
            "observations": len(selected), "times_seconds": times,
            "median_seconds": statistics.median(times) if times else None,
            "both_correct": sum(correct), "both_correct_share": sum(correct) / len(correct) if correct else None,
        }
    history = result["conditions"]["history"]
    ntfy = result["conditions"]["ntfy"]
    reduction = None
    if history["median_seconds"] is not None and ntfy["median_seconds"] is not None:
        reduction = history["median_seconds"] - ntfy["median_seconds"]
    result["median_reduction_seconds"] = reduction
    complete = all(result["conditions"][name]["observations"] == len(participants) for name in ("history", "ntfy"))
    if len(participants) < 3 or not complete:
        result["status"] = "descriptive_only_incomplete_pilot"
        result["hypothesis_supported"] = None
    else:
        supported = reduction >= 10 and ntfy["both_correct_share"] >= 0.8
        result["status"] = "criterion_evaluated"
        result["hypothesis_supported"] = supported
    SUMMARY_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--participant", required=True)
    rec.add_argument("--order", required=True, choices=["AB", "BA", "ab", "ba"])
    rec.add_argument("--condition", required=True, choices=["history", "ntfy"])
    rec.add_argument("--task-id", required=True)
    rec.set_defaults(func=record)
    summary = sub.add_parser("summarize")
    summary.set_defaults(func=summarize)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
