# -*- coding: utf-8 -*-
"""Авторазбор еженедельных чеков LMS (tsk-1565).

Планировщик по понедельникам гоняет scripts/weekly_checks.py, и журналы
logs/*_check.log накапливают находки; читать их руками каждую неделю — работа
координатора. Этот скрипт делает разбор сам: берёт сводный журнал
logs/weekly_checks.log за день прогона, вытаскивает из журналов чеков
последние блоки, группирует находки, отличает новые от повторяющихся, для
устаревших незачётов (read-only!) смотрит журнал правок эталона task_audit и
раскладывает всё по приоритетам. Чинит он ничего не чинит — итог отчёт и
читаемый список «что чинить в первую очередь».

Запуск:
    python scripts/analyze_weekly_checks.py                 # разбор последнего дня прогона
    python scripts/analyze_weekly_checks.py --day 2026-12-21
    python scripts/analyze_weekly_checks.py --send          # + сводка оператору в Telegram
    python scripts/analyze_weekly_checks.py --no-db         # без триажа task_audit (offline)

Коды выхода: 0 — разбор выполнен, отчёт записан; 2 — разбор не выполнен.
Все обращения к боевой БД строго read-only (SELECT task_audit).
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

LOG_DIR = PROJECT_ROOT / "logs"
REPORT_DIR = PROJECT_ROOT / "docs" / "qa"

BLOCK_HEADER = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})  (.*)$", re.M)

STALE_RESULT = re.compile(
    r"^result (\d+) — задание (\d+) \(курс (\d+), ([^)]+)\)\s*$", re.M
)
STALE_STUDENT = re.compile(r"^\s+ученик (\d+), сдано (\S+)", re.M)
STALE_TYPE_CHANGED = re.compile(r"^\s+result (\d+) \(задание (\d+)\): (.+)$", re.M)

SLOW_TOTAL = re.compile(r"МЕДЛЕННЫЕ ЗАПРОСЫ за 7 дн\.: (\d+) шт\. в (\d+) разных минутах, худший ([\d.]+) с")
SLOW_HANDLER = re.compile(r"^\s+([\d.]+) с  ×(\d+)\s+((?:GET|POST|PUT|DELETE) .+)$", re.M)
SLOW_WORST = re.compile(
    r"^\s+(\d{2}\.\d{2} \d{2}:\d{2}:\d{2})\s+([\d.]+) с\s+((?:GET|POST|PUT|DELETE) \S+)\s+ код=(\d+)\s+ request_id=(\S+)",
    re.M,
)
SLOW_JAM_GONE = "ЗАТОР БЫЛ, НО ПРОШЁЛ"

CB_COUNTERS = re.compile(
    r"Сверено заданий: (\d+); совпало (\d+), разошлось (\d+) \(из них уже помечено (\d+)\), в LMS нет (\d+), отбраковано нами (\d+)"
)
CB_UNMARKED = re.compile(r"^\s{2}(\S+) -> задание (\d+)( \(активное\))?", re.M)

TUTOR_SIGNALS = re.compile(r"ПОВОДЫ \(пары .+\): (\d+)")
TUTOR_COVERAGE = re.compile(r"ЗАСТРЯЛ И ПОЗВАЛ НАСТАВНИКА: (\d+) из (\d+)  →  охват (\d+)%")
TUTOR_TALKS = re.compile(r"СОСТОЯЛОСЬ РАЗГОВОРОВ .+: (\d+)")
TUTOR_OUTCOME = re.compile(r"после них ученик сдал верно: (\d+)  →  исход (\d+)%")
TUTOR_SILENCE = re.compile(r"без ответа осталось ходов: (\d+) из (\d+) \((\d+)%\)")


# --- Разбор журналов (чистые функции, без БД) ------------------------------------


@dataclass(frozen=True)
class LogBlock:
    """Один датированный блок журнала чека."""

    day: str
    time: str
    header: str
    body: str


def split_blocks(text: str) -> list[LogBlock]:
    """Разрезать журнал чека на датированные блоки.

    Каждый прогон чека начинается строкой «ГГГГ-ММ-ДД ЧЧ:ММ  заголовок»; всё
    между двумя такими строками — тело блока.
    """
    matches = list(BLOCK_HEADER.finditer(text))
    blocks: list[LogBlock] = []
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[m.end():end]
        blocks.append(LogBlock(m.group(1), m.group(2), m.group(3).strip(), body))
    return blocks


def block_for_day(text: str, day: str) -> Optional[LogBlock]:
    """Последний блок журнала за день — при повторном ручном прогоне важнее
    последнее известное состояние, а не первое."""
    blocks = [b for b in split_blocks(text) if b.day == day]
    return blocks[-1] if blocks else None


@dataclass
class StaleResult:
    """Одна работа с устаревшим незачётом."""

    result_id: str
    task_id: str
    course_id: str
    source: str
    student_id: str
    submitted_at: str


@dataclass
class StaleFindings:
    """Находки чека stale-verdicts за прогон."""

    results: list[StaleResult] = field(default_factory=list)
    type_changed: list[tuple[str, str, str]] = field(default_factory=list)  # (result, task, причина)


def parse_stale_block(body: str) -> StaleFindings:
    """Вытащить из блока stale-verdicts список работ и список смен типа задания.

    Строка ученика ищется внутри фрагмента конкретного result — сопоставление
    по индексу по всему блоку сдвинулось бы при одной пропущенной строке.
    """
    findings = StaleFindings()
    matches = list(STALE_RESULT.finditer(body))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        fragment = body[m.end():end]
        student = STALE_STUDENT.search(fragment)
        findings.results.append(
            StaleResult(
                m.group(1), m.group(2), m.group(3), m.group(4),
                student.group(1) if student else "?",
                student.group(2) if student else "",
            )
        )
    findings.type_changed = STALE_TYPE_CHANGED.findall(body)
    return findings


def weeks_with_task(log_text: str, task_id: str, day: Optional[str] = None) -> int:
    """В скольких датированных прогонах журнала фигурирует задание.

    Мера повторяемости: «задание висит 5 недель» — это не пять находок, а одна
    нерешённая. Ищется в ТЕЛЕ каждого блока (не до конца файла — иначе одно
    упоминание в последнем блоке выглядело бы как упоминание во всех).
    Блоки позже ``day`` (если задан) не считаются: повторяемость на дату разбора.
    Повторные прогоны одного дня считаются одним днём.
    """
    pattern = re.compile(rf"задание {re.escape(task_id)} ")
    days = {
        b.day
        for b in split_blocks(log_text)
        if (day is None or b.day <= day) and pattern.search(b.body)
    }
    return len(days)


@dataclass
class SlowStats:
    """Сводка чека slow-requests."""

    total: int = 0
    worst_sec: float = 0.0
    handlers: list[tuple[str, int, str]] = field(default_factory=list)  # (худший с, штук, обработчик)
    worst_requests: list[tuple[str, float, str, str]] = field(default_factory=list)  # (время, с, путь, код)
    jam_gone: bool = False
    jam_active: bool = False


def parse_slow_block(body: str) -> SlowStats:
    """Вытащить из блока slow-requests числа, топ обработчиков и статус затора."""
    stats = SlowStats()
    m = SLOW_TOTAL.search(body)
    if m:
        stats.total, stats.worst_sec = int(m.group(1)), float(m.group(3))
    for worst, count, handler in SLOW_HANDLER.findall(body):
        stats.handlers.append((worst, int(count), handler))
    for ts, sec, path, code, _request_id in SLOW_WORST.findall(body):
        stats.worst_requests.append((ts, float(sec), path, code))
    stats.jam_gone = SLOW_JAM_GONE in body
    stats.jam_active = ("ЗАТОР" in body) and not stats.jam_gone
    return stats


@dataclass
class CbStats:
    """Сводка чека cb-drift."""

    checked: int = 0
    matched: int = 0
    drifted: int = 0
    marked: int = 0
    unmarked: list[tuple[str, str]] = field(default_factory=list)  # (ключ источника, task_id)


def parse_cb_block(body: str) -> CbStats:
    """Вытащить счётчики сверки и список правок без пометки."""
    stats = CbStats()
    m = CB_COUNTERS.search(body)
    if m:
        stats.checked, stats.matched = int(m.group(1)), int(m.group(2))
        stats.drifted, stats.marked = int(m.group(3)), int(m.group(4))
    stats.unmarked = [(key, task) for key, task, _ in CB_UNMARKED.findall(body)]
    return stats


@dataclass
class TutorStats:
    """Ключевые числа чека tutor-outcomes."""

    signals: int = 0
    stuck: int = 0
    coverage_pct: Optional[int] = None
    talks: int = 0
    outcome_pct: Optional[int] = None
    silence_pct: Optional[int] = None


def parse_tutor_block(body: str) -> TutorStats:
    """Вытащить из блока наставника поводы, охват, исход и молчание модели."""
    stats = TutorStats()
    m = TUTOR_SIGNALS.search(body)
    if m:
        stats.signals = int(m.group(1))
    m = TUTOR_COVERAGE.search(body)
    if m:
        stats.stuck, stats.coverage_pct = int(m.group(2)), int(m.group(3))
    m = TUTOR_TALKS.search(body)
    if m:
        stats.talks = int(m.group(1))
    m = TUTOR_OUTCOME.search(body)
    if m:
        stats.outcome_pct = int(m.group(2))
    m = TUTOR_SILENCE.search(body)
    if m:
        stats.silence_pct = int(m.group(3))
    return stats


# --- Триаж устаревших незачётов по task_audit (read-only) ------------------------


def compact_answer_key(raw: str, limit: int = 90) -> str:
    """Сжать old/new_answer_key до читаемого вида.

    В журнале ключи — это JSON-схемы ответа целиком; в отчёт нужны только
    принятые ответы. Не JSON или нет accepted_answers — обрезка сырым текстом.
    """
    import json

    try:
        data = json.loads(raw)
        answers = data.get("short_answer", {}).get("accepted_answers", [])
        values = [str(a.get("value", "?")) for a in answers if isinstance(a, dict)]
        if values:
            text = " | ".join(values)
            return text if len(text) <= limit else text[: limit - 1] + "…"
    except (ValueError, AttributeError):
        pass
    return raw[: limit - 1] + "…" if len(raw) > limit else raw


@dataclass
class TaskTriage:
    """Результат триажа одного задания.

    Вердикт — по КАЖДОЙ работе отдельно: эталон могли править между сдачами,
    и работа, сданная до правки, — не повод для пересчёта, а сданная после —
    повод. ``checked=False`` — запрос к task_audit не выполнен (offline или
    ошибка): такие работы НЕ должны выглядеть как «эталон не менялся».
    """

    task_id: str
    checked: bool = False
    changes: list[tuple[str, str, str, str]] = field(default_factory=list)  # (changed_at, by, old, new)
    error: str = ""
    before_change: list[str] = field(default_factory=list)  # result_id работ до правки
    after_change: list[str] = field(default_factory=list)  # result_id работ после правки


def _parse_ts(raw: str) -> datetime:
    """Разобрать метку времени из журнала/БД; naive считаем UTC."""
    ts = datetime.fromisoformat(raw.strip())
    if ts.tzinfo is None:
        return ts.replace(tzinfo=__import__("datetime").timezone.utc)
    return ts


async def triage_tasks(dsn: str, findings: StaleFindings) -> dict[str, TaskTriage]:
    """Сверить каждую сдачу с журналом правок эталона (только SELECT).

    Вывод триажа, зафиксированный методистом (tsk-636): если эталон меняли
    после сдачи конкретной работы — вердикт был верным на момент сдачи,
    пересчёт не нужен, но сама правка эталона под вопросом; если после сдачи
    эталон не трогали — вердикт, скорее всего, ошибочный. Решение о пересчёте
    принимает только методист.

    :param dsn: боевое подключение из .mcp.json (weekly_checks.prod_dsn).
    :returns: ``{task_id: TaskTriage}``; при недоступной БД — пустой словарь,
        вызывающий обязан показать «не проверено», а не «не менялся».
    :raises RuntimeError: БД недоступна — разбор должен деградировать явно.
    """
    import asyncpg  # локально: offline-прогон с --no-db не тянет зависимость

    by_task: dict[str, list[StaleResult]] = {}
    for r in findings.results:
        by_task.setdefault(r.task_id, []).append(r)

    conn = await asyncpg.connect(dsn)
    try:
        triage: dict[str, TaskTriage] = {}
        for task_id in sorted(by_task):
            item = TaskTriage(task_id)
            try:
                rows = await conn.fetch(
                    "SELECT changed_at::text, changed_by::text, old_answer_key::text, "
                    "new_answer_key::text FROM task_audit WHERE task_id = $1 "
                    "AND new_answer_key IS NOT NULL ORDER BY changed_at",
                    int(task_id),
                )
                item.changes = [(r[0], r[1] or "?", r[2] or "?", r[3] or "?") for r in rows]
                item.checked = True
                if not item.changes:
                    # Эталон никогда не правили: все работы сданы при
                    # неизменном эталоне — вердикты, скорее всего, ошибочны.
                    item.before_change = [r.result_id for r in by_task[task_id]]
                    continue
                last_change = _parse_ts(item.changes[-1][0])
                for r in by_task[task_id]:
                    try:
                        target = item.after_change if _parse_ts(r.submitted_at) > last_change \
                            else item.before_change
                    except (ValueError, TypeError):
                        item.error = f"не разобрана дата сдачи работы {r.result_id}"
                        continue
                    target.append(r.result_id)
            except Exception as err:  # noqa: BLE001 — одно задание не должно ронять разбор
                item.error = str(err)[:120]
            triage[task_id] = item
        return triage
    finally:
        await conn.close()


# --- Отчёт -----------------------------------------------------------------------


def build_report(
    day: str,
    summary: dict[str, str],
    stale: Optional[tuple[StaleFindings, dict[str, TaskTriage], int]],
    slow: Optional[SlowStats],
    cb: Optional[CbStats],
    tutor: Optional[TutorStats],
    expected: tuple[str, ...],
    notes: Optional[list[str]] = None,
) -> str:
    """Собрать markdown-отчёт разбора: сначала «что чинить в первую очередь»."""
    lines: list[str] = [f"# Разбор еженедельных чеков LMS за {day} (tsk-1565)", ""]
    if notes:
        lines += [f"> {n}" for n in notes]
        lines.append("")

    todo: list[str] = []
    next_idx = 1

    def add(priority: int, text: str) -> None:
        nonlocal next_idx
        todo.append(f"{next_idx}. [{priority}] {text}")
        next_idx += 1

    if cb and cb.unmarked:
        add("P1", f"**cb-drift: {len(cb.unmarked)} правок без пометки** — затрёт ближайшее "
            f"переиздание курса (tsk-760). Пометка: scripts/tsk760_mark_manual_edits.py "
            f"(сухой прогон, затем DBCHECK_OK=1 ... --apply — ждёт ОК оператора). "
            + ", ".join(f"{k} → задание {t}" for k, t in cb.unmarked))
    for name, text in summary.items():
        if "СБОЙ" in text:
            add("P1", f"**{name}: чек сбойнул** — {text}")
    missing = [n for n in expected if n not in summary]
    for n in missing:
        add("P1", f"**{n}: чек молчит** — не отчитался вовсе; отказ, похожий на «всё хорошо»")
    if stale and stale[0].results:
        findings, triage, seen_weeks = stale
        recalc_no_need = sorted(t for t, tr in triage.items() if tr.checked and tr.changes and not tr.after_change)
        after_edit = sorted(t for t, tr in triage.items() if tr.checked and tr.after_change)
        suspicious = sorted(t for t, tr in triage.items() if tr.checked and not tr.changes)
        unchecked = sorted(t for t, tr in triage.items() if not tr.checked)
        task_count = len({r.task_id for r in findings.results})
        detail: list[str] = []
        if unchecked:
            detail.append(
                f"   - НЕ ПРОВЕРЕНО (task_audit недоступен или ошибка): {', '.join(unchecked)}"
            )
        if recalc_no_need:
            detail.append(
                f"   - эталон правили ПОСЛЕ всех сдач (вердикты были верны, пересчёт не нужен; "
                f"методисту — проверить саму правку эталона): {', '.join(recalc_no_need)}"
            )
        if after_edit:
            detail.append(
                f"   - есть работы, сданные ПОСЛЕ правки эталона (вердикты под вопросом; "
                f"решение — методист): {', '.join(after_edit)}"
            )
        if suspicious:
            detail.append(
                f"   - эталон НЕ менялся (вердикты, скорее всего, ошибочны; решение — методист): "
                f"{', '.join(suspicious)}"
            )
        add("P2", f"**stale-verdicts: {len(findings.results)} работ по {task_count} заданиям** "
            f"(макс. повторяемость по журналу: {seen_weeks} нед. прогонов):\n" + "\n".join(detail))
    if slow and slow.jam_active:
        top = slow.handlers[0][2] if slow.handlers else "?"
        add("P2", f"**slow-requests: затор активен** — {slow.total} шт. за 7 дн., худший "
            f"{slow.worst_sec} с, лидер: {top}. См. tsk-644")
    if not todo:
        todo.append("Критичного нет — чинить нечего, ниже фон недели.")
    lines.append("## Что чинить в первую очередь")
    lines += todo
    lines.append("")

    lines.append("## Статус чеков (сводный журнал)")
    for name in expected:
        lines.append(f"- {name}: {summary.get(name, '— молчит —')}")
    for name in summary:
        if name not in expected:
            lines.append(f"- {name} (вне плана пн): {summary[name]}")
    lines.append("")

    if stale:
        findings, triage, seen_weeks = stale
        lines.append("## stale-verdicts — детализация")
        unchecked = [t for t, tr in triage.items() if not tr.checked]
        lines.append(f"Всего работ: {len(findings.results)}; заданий: "
                     f"{len({r.task_id for r in findings.results})}; "
                     f"макс. повторяемость: {seen_weeks} нед. прогонов; "
                     f"не проверено по task_audit: {len(unchecked)} заданий.")
        by_task: dict[str, list[StaleResult]] = {}
        for r in findings.results:
            by_task.setdefault(r.task_id, []).append(r)
        for task_id, rs in sorted(by_task.items(), key=lambda kv: -len(kv[1])):
            tr = triage.get(task_id)
            if tr is None or not tr.checked:
                verdict = "НЕ ПРОВЕРЕНО (task_audit недоступен)"
            elif tr.after_change:
                verdict = f"работ после правки эталона: {len(tr.after_change)} из {len(rs)}"
            elif tr.changes:
                verdict = "все сдачи до правки эталона"
            else:
                verdict = "эталон не менялся"
            first = rs[0]
            changes = ("; ".join(
                f"{c[0]} ({c[1]}): {compact_answer_key(c[2])} → {compact_answer_key(c[3])}"
                for c in tr.changes[-3:]
            ) if tr and tr.changes else "нет записей в task_audit")
            lines.append(
                f"- задание {task_id} (курс {first.course_id}, {first.source}): {len(rs)} работ, "
                f"{verdict}; правки эталона: {changes}"
            )
            if tr and tr.error:
                lines.append(f"  - ошибка триажа: {tr.error}")
        if findings.type_changed:
            lines.append("")
            lines.append(f"Тип задания сменили после сдачи (нынешними правилами не проверить): "
                         f"{len(findings.type_changed)}")
            for result_id, task_id, reason in findings.type_changed:
                lines.append(f"- result {result_id} (задание {task_id}): {reason}")
        lines.append("")
        lines.append("Пересчёт вердиктов — только методист; скрипт ничего не меняет (tsk-602/636).")
        lines.append("")

    if slow:
        lines.append("## slow-requests")
        lines.append(f"Медленных запросов за 7 дн.: {slow.total}, худший {slow.worst_sec} с.")
        if slow.jam_gone:
            lines.append("Затор был, но прошёл — перед действиями проверить закрытые задачи "
                         "трекера (grep 'затор', 'next-item', 'медленн'), чтобы не чинить починенное.")
        elif slow.jam_active:
            lines.append("Затор активен.")
        if slow.handlers:
            lines.append("")
            lines.append("Обработчики (худшая задержка сверху):")
            for worst, count, handler in slow.handlers[:5]:
                lines.append(f"- {worst} с ×{count}  {handler}")
        lines.append("")

    if cb:
        lines.append("## cb-drift")
        lines.append(f"Сверено {cb.checked}; совпало {cb.matched}; разошлось {cb.drifted} "
                     f"(помечено {cb.marked}); без пометки: {len(cb.unmarked)}.")
        lines.append("")

    if tutor:
        lines.append("## tutor-outcomes")
        cov = tutor.coverage_pct if tutor.coverage_pct is not None else "—"
        out = tutor.outcome_pct if tutor.outcome_pct is not None else "—"
        sil = tutor.silence_pct if tutor.silence_pct is not None else "—"
        lines.append(f"Поводов: {tutor.signals}; застрявших: {tutor.stuck}; "
                     f"охват: {cov}% (порог 20%); разговоров: {tutor.talks}; "
                     f"исход: {out}%; молчание модели: {sil}% (цель < 5%). "
                     f"Детали и разговоры — четверговая рутина tsk-1376.")
        lines.append("")

    lines.append(f"Подробности: {LOG_DIR}")
    return "\n".join(lines) + "\n"


def tg_summary(
    day: str,
    report: str,
    slow: Optional[SlowStats],
    tutor: Optional[TutorStats],
) -> str:
    """Короткая сводка для Telegram: пункты приоритетов + цифры недели.

    Берутся только верхнеуровневые пункты списка (строки «N. [P?] …»),
    подпункты детализации не вытягиваются; лишние пункты сворачиваются в
    «ещё N».
    """
    head = [f"LMS, разбор чеков за {day} (tsk-1565)"]
    body = report.split("## Что чинить в первую очередь", 1)[-1].split("## ", 1)[0]
    items = [ln.strip() for ln in body.splitlines() if re.match(r"^\d+\. \[", ln.strip())]
    if not items:
        head.append("Критичного нет — чинить нечего.")
    for item in items[:5]:
        head.append("- " + re.sub(r"\*\*", "", item)[:220])
    if len(items) > 5:
        head.append(f"- …ещё {len(items) - 5} пунктов, см. отчёт")
    digits: list[str] = []
    if slow:
        digits.append(f"slow: {slow.total} шт., худший {slow.worst_sec} с"
                      + (" (затор прошёл)" if slow.jam_gone else ""))
    if tutor and tutor.coverage_pct is not None:
        digits.append(f"tutor: охват {tutor.coverage_pct}% (порог 20), молчание "
                      f"{tutor.silence_pct if tutor.silence_pct is not None else '—'}%")
    if digits:
        head.append("Цифры: " + "; ".join(digits))
    head.append(f"Отчёт: docs/qa/{day}-weekly-checks-review.md")
    return "\n".join(head)


# --- Точка входа -----------------------------------------------------------------


def last_run_day() -> str:
    """День последнего полного прогона чеков — последняя дата в сводном журнале."""
    path = LOG_DIR / "weekly_checks.log"
    days = [m.group(1) for m in BLOCK_HEADER.finditer(path.read_text(encoding="utf-8"))]
    if not days:
        raise RuntimeError(f"в {path} нет ни одной датированной записи")
    return days[-1]


def last_monday(today: Optional[datetime] = None) -> str:
    """Дата последнего понедельника (ГГГГ-ММ-ДД) — день планового прогона."""
    today = today or datetime.now()
    return datetime.fromordinal(today.toordinal() - today.weekday()).strftime("%Y-%m-%d")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Авторазбор еженедельных чеков LMS (tsk-1565)")
    parser.add_argument("--day", help="день прогона ГГГГ-ММ-ДД (по умолчанию последний в журнале)")
    parser.add_argument("--send", action="store_true", help="отправить сводку оператору в Telegram")
    parser.add_argument("--no-db", action="store_true", help="не ходить в task_audit (offline)")
    parser.add_argument("--out", help="путь отчёта (по умолчанию docs/qa/<день>-weekly-checks-review.md)")
    args = parser.parse_args(argv)

    try:
        return _run(args)
    except Exception as err:  # noqa: BLE001 — невыполненный разбор обязан быть заметен
        print(f"разбор не выполнен: {err}", file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    day = args.day or last_run_day()
    notes: list[str] = []

    if day < last_monday():
        notes.append(f"ВНИМАНИЕ: разбирается прогон {day}, а ожидался понедельник "
                     f"{last_monday()} — проверь, что планировщик отработал.")

    import weekly_checks as wc

    summary = wc.parse_summary(wc.summary_lines_for(day))
    expected = wc.DIGEST_EXPECTED

    def read_log(name: str) -> str:
        path = LOG_DIR / name
        return path.read_text(encoding="utf-8") if path.exists() else ""

    stale_text = read_log("stale_verdicts_check.log")
    stale_block = block_for_day(stale_text, day)
    stale_data: Optional[tuple[StaleFindings, dict[str, TaskTriage], int]] = None
    if stale_block and "НАЙДЕНЫ" in stale_block.header:
        findings = parse_stale_block(stale_block.body)
        if not findings.results:
            notes.append("stale-verdicts: заголовок «НАЙДЕНЫ» есть, а работы не разобрались — "
                         "формат журнала изменился, проверь вручную.")
        triage: dict[str, TaskTriage] = {}
        if findings.results and not args.no_db:
            try:
                dsn = wc.prod_dsn().replace("postgresql+asyncpg://", "postgresql://", 1)
                triage = asyncio.run(triage_tasks(dsn, findings))
            except Exception as err:  # noqa: BLE001 — деградация, а не отказ разбора
                notes.append(f"триаж task_audit не выполнен ({err}) — работы помечены НЕ ПРОВЕРЕНО.")
        seen = max((weeks_with_task(stale_text, r.task_id, day) for r in findings.results), default=0)
        stale_data = (findings, triage, seen)

    slow_block = block_for_day(read_log("slow_requests_check.log"), day)
    slow = parse_slow_block(slow_block.body) if slow_block else None
    if slow_block and slow and slow.total == 0 and "МЕДЛЕННЫЕ ЗАПРОСЫ" in slow_block.body:
        notes.append("slow-requests: формат журнала не разобран (0 запросов при непустом блоке).")

    cb_block = block_for_day(read_log("cb_drift_check.log"), day)
    cb = parse_cb_block(cb_block.body) if cb_block else None
    if cb_block and cb and cb.checked == 0 and "Сверено заданий" in cb_block.body:
        notes.append("cb-drift: счётчики сверки не разобраны (0 при непустом блоке).")

    tutor_block = block_for_day(read_log("tutor_outcomes_check.log"), day)
    tutor = parse_tutor_block(tutor_block.body) if tutor_block else None

    report = build_report(day, summary, stale_data, slow, cb, tutor, expected, notes)

    out = Path(args.out) if args.out else REPORT_DIR / f"{day}-weekly-checks-review.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report, encoding="utf-8")

    print(f"отчёт: {out}")

    if args.send:
        try:
            wc.send_telegram(tg_summary(day, report, slow, tutor))
            print("сводка отправлена оператору в Telegram")
        except Exception as err:  # noqa: BLE001 — отчёт есть, сводку шлёт регламент
            print(f"сводка НЕ отправлена ({err}) — отправь вручную по регламенту", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
