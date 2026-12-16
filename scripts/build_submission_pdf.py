#!/usr/bin/env python3
"""Build the one-page DZ3 summary PDF from verified evidence (no participant fabrication)."""

from pathlib import Path
import json

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "DZ3-SUBMISSION.pdf"
summary = json.loads((ROOT / "evidence" / "hypothesis-summary.json").read_text(encoding="utf-8"))
live = json.loads((ROOT / "evidence" / "live-integration.json").read_text(encoding="utf-8"))
assert all(live["checks"].values()), "Live integration evidence is incomplete"

pdfmetrics.registerFont(TTFont("Arial", "/System/Library/Fonts/Supplemental/Arial.ttf"))
pdfmetrics.registerFont(TTFont("Arial-Bold", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"))
pdfmetrics.registerFontFamily("Arial", normal="Arial", bold="Arial-Bold")

ink = colors.HexColor("#17213B")
muted = colors.HexColor("#5F677B")
primary = colors.HexColor("#5145B8")
line = colors.HexColor("#DDE1EC")
warning = colors.HexColor("#FFF4DB")

styles = {
    "title": ParagraphStyle("title", fontName="Arial-Bold", fontSize=19, leading=22, textColor=ink, spaceAfter=3),
    "meta": ParagraphStyle("meta", fontName="Arial", fontSize=8.7, leading=11, textColor=muted, spaceAfter=5),
    "h": ParagraphStyle("h", fontName="Arial-Bold", fontSize=11.4, leading=14, textColor=primary, spaceBefore=5, spaceAfter=3),
    "body": ParagraphStyle("body", fontName="Arial", fontSize=9.2, leading=12.2, textColor=ink, alignment=TA_LEFT, spaceAfter=3),
    "small": ParagraphStyle("small", fontName="Arial", fontSize=8.3, leading=10.8, textColor=muted, spaceAfter=2),
    "warn": ParagraphStyle("warn", fontName="Arial-Bold", fontSize=9.1, leading=12, textColor=colors.HexColor("#725D24")),
    "cell": ParagraphStyle("cell", fontName="Arial", fontSize=8.5, leading=10.5, textColor=ink),
}


def p(text, style="body"):
    return Paragraph(text, styles[style])


def link(label, url):
    return f'<link href="{url}" color="#5145B8"><u>{label}</u></link>'


doc = SimpleDocTemplate(
    str(OUT), pagesize=A4, rightMargin=13 * mm, leftMargin=13 * mm,
    topMargin=11 * mm, bottomMargin=10 * mm, title="ДЗ №3 — Пересказ", author="Команда 01, группа 2",
)
story = [
    p("ДЗ №3 · «Пересказ»: интеграция и проверка гипотезы", "title"),
    p("Команда 01, группа 2 · Константин Юрахно · 16.12.2026 · " + link("GitHub / MVP", "https://github.com/OSTYWISE/no-code-self-check-mvp") + " · запуск: python3 server.py", "meta"),
]
warning_table = Table([[p("ФАКТИЧЕСКИЙ ПИЛОТ: 1 участник, 0 валидных пар A/B. Отклонение от протокола сохранено; гипотеза не оценена. Синтетический запуск интеграции участником не считается.", "warn")]], colWidths=[184 * mm])
warning_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, -1), warning), ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#E5C56D")), ("LEFTPADDING", (0, 0), (-1, -1), 6), ("RIGHTPADDING", (0, 0), (-1, -1), 6), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
story += [warning_table]

story += [p("1 · Внешняя интеграция ntfy — работает", "h")]
story += [p("После самопроверки: <b>рубрика → сохранение результата и outbox → POST в ntfy с X-Sequence-ID → HTTP 200 и внешний ID → статус и журнал в MVP</b>. Push содержит билет, балл «до → после», пункт повторения и ID; ответы, email и аудио не отправляются.")]
story += [p(f"Реальный синтетический вход: 4,0 → 8,0; попытка <font face='Courier'>{live['attempt_id']}</font>; ntfy HTTP 200, ID <b>{live['first_result']['notification']['external_message_id']}</b>. Независимое чтение кеша: ровно 1 соответствующее сообщение. " + link("Сообщение", live["public_url"]) + " · " + link("JSON-проверка", live["public_url"] + "/json?poll=1&since=all") + " · файл evidence/live-integration.json.", "small")]

story += [p("2 · Ошибка и повтор — проверены", "h")]
story += [p("Контролируемый HTTP 503: самопроверка остаётся завершённой, статус <b>failed / http_503</b>; повтор с тем же sequence ID после HTTP 200 даёт <b>delivered</b>. Повтор после успеха возвращает прежний ID <b>без нового внешнего запроса</b>. Отдельный тест запрещает чужому аккаунту повторную отправку. Доказательство: tests/test_integration.py; evidence/e2e.txt — <b>14/14 OK</b>.")]

story += [p("3 · Гипотеза, метрика, план и фактические результаты", "h")]
story += [p("<b>Гипотеза:</b> уведомление с баллом и пунктом повторения позволяет студенту найти результат и следующий шаг быстрее, чем раздел «История». <b>Метрика:</b> секунды до ответа; отдельно корректность балла и пункта. <b>Критерий до теста:</b> на 3 студентах медиана ntfy ≥10 с ниже истории, полностью правильных ответов ntfy ≥80%. Порядок A→B / B→A / A→B; протокол — HYPOTHESIS.md.")]
result_table = Table([
    [p("Фактический прогон", "cell"), p("Время", "cell"), p("Балл", "cell"), p("Протокол", "cell")],
    [p("P01 · новый билет RAG", "cell"), p("162 с", "cell"), p("5,0 → 7,5", "cell"), p("Отклонение; из A/B исключён", "cell")],
    [p("Валидные history / ntfy", "cell"), p("0 / 0", "cell"), p("—", "cell"), p("Критерий не оценён", "cell")],
], colWidths=[55 * mm, 25 * mm, 30 * mm, 74 * mm])
result_table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F0EEFA")), ("GRID", (0, 0), (-1, -1), 0.4, line), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 5), ("RIGHTPADDING", (0, 0), (-1, -1), 5), ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]))
story += [result_table, p("P01 верно назвал финал 7,5 и первый пробел «Фрагменты переданы модели вместе с вопросом». <b>Вывод:</b> реальный прогон есть, но A/B не состоялось; гипотеза непроверенная. Источники: evidence/p01-observation.json, CSV; статус = descriptive_only_incomplete_pilot.", "small")]

story += [p("4 · Итог, ограничения, затраты, следующий шаг", "h")]
story += [p("Техническая ценность доказана. P01 завершил RAG-билет и верно назвал результат/пробел, но это не доказывает пользу уведомления. Метрика плана измеряет доступность информации, не обучение; один участник, отклонение и эффект знакомства исключают причинный вывод. Публичный topic только для синтетической демонстрации. При сетевом таймауте — <b>unknown</b>, exactly-once не утверждается. <b>Затраты:</b> 0 руб. за ntfy.sh/GitHub, новых зависимостей и платной инфраструктуры нет. <b>Дальше:</b> повторить тот же протокол минимум с 3 студентами без смены задачи; при полезности — приватные персональные topic и тест повторения через интервал.")]
story += [p("<b>Вклад:</b> Константин — исходный сценарий, постановка задачи и реальный прогон P01; финальное ревью и сдача — за ним. Других участников нет. <b>ИИ:</b> OpenCode / Kimi K3.1 Pro — код интеграции, outbox, журнал, UI, тесты, черновик отчёта; ChatGPT / GPT-6.2 Sol — обсуждение исходного MVP. Проверка: 14 E2E, node --check, реальный HTTP 200 и независимое чтение ntfy. Курс разрешает ИИ с указанием инструмента, задачи, созданных частей и проверки (лекция 1, слайд 16).", "small")]

def footer(canvas, document):
    canvas.saveState()
    canvas.setFont("Arial", 6.8)
    canvas.setFillColor(muted)
    canvas.drawString(13 * mm, 5.5 * mm, "Пересказ · ДЗ №3 · факты отделены от синтетических проверок")
    canvas.drawRightString(197 * mm, 5.5 * mm, f"{document.page}")
    canvas.restoreState()


doc.build(story, onFirstPage=footer, onLaterPages=footer)
from pypdf import PdfReader
reader = PdfReader(str(OUT))
if len(reader.pages) != 1:
    raise SystemExit(f"Expected one page, got {len(reader.pages)}")
text = reader.pages[0].extract_text()
for required in ("1 участник", "14/14 OK", "kmsGaxF8K28Y", "Kimi K3.1 Pro"):
    assert required in text, required
print(f"{OUT}: 1 page, {OUT.stat().st_size} bytes; required statements verified")
