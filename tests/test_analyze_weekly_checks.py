# -*- coding: utf-8 -*-
"""Тесты разбора еженедельных чеков (tsk-1565) — чистые функции, без БД."""
from __future__ import annotations

from scripts.analyze_weekly_checks import (
    CbStats,
    LogBlock,
    SlowStats,
    StaleFindings,
    StaleResult,
    TaskTriage,
    TutorStats,
    block_for_day,
    build_report,
    parse_cb_block,
    parse_slow_block,
    parse_stale_block,
    parse_tutor_block,
    split_blocks,
    tg_summary,
    weeks_with_task,
)

STALE_BODY = """Проверено работ: 3
Расходятся с нынешними правилами: 2

result 67676 — задание 8309 (курс 1314, wp:qa-manual-g5-l7#q7)
   ученик 4652, сдано 2026-12-03T06:31:11.028732+00:00
   ответ ученика: 'Часовые пояса'
   нынешний эталон: часовые пояса — сейчас это зачёт

result 67677 — задание 8309 (курс 1314, wp:qa-manual-g5-l7#q7)
   ученик 4652, сдано 2026-12-03T06:36:13.503991+00:00
   ответ ученика: 'Ошибки часовых поясов'
   нынешний эталон: часовые пояса — сейчас это зачёт

result 67917 — задание 2101 (курс 1941, ext:d4:kompege:20260602:984)
   ученик 4565, сдано 2026-12-03T12:56:26.298244+00:00
   ответ ученика: 'A280'
   нынешний эталон: А280 — сейчас это зачёт

--- Тип задания сменили после сдачи (нынешними правилами не проверить) ---
   result 1838 (задание 5402): Тип ответа (MC) не совпадает с типом задачи (SC).
"""

SLOW_BODY = """МЕДЛЕННЫЕ ЗАПРОСЫ за 7 дн.: 278 шт. в 171 разных минутах, худший 16.8 с

  Обработчики (худшая задержка сверху):
      16.8 с  ×22   POST /api/v1/tasks/{task_id}/hint-drafts/generate
      14.2 с  ×27   GET /api/v1/me/courses/{course_id}/progress-detail

  Худшие запросы:
    16.12 08:10:12    16.8 с  POST /api/v1/tasks/{task_id}/hint-drafts/generate  код=200  request_id=bfb10fec

  ЗАТОР БЫЛ, НО ПРОШЁЛ: за последние 2 сут. худший 6.7 с и ни одной пачки.
"""

CB_BODY = """База: 5.42.107.253:5432/learn
Сверка CB: D:\\Work\\ContentBackbone
Сверено заданий: 6010; совпало 4575, разошлось 728 (из них уже помечено 727), в LMS нет 0, отбраковано нами 273

НАЙДЕНЫ правки без пометки: 1 (активных заданий среди них: 1)
  ext:d4:kompege:20260602:984 -> задание 2101 (активное)
"""

TUTOR_BODY = """ПОВОДЫ (пары «ученик + задание» с неверной сдачей): 392
  из них ученик застрял (2+ неверных попытки): 121; промахнулся один раз: 271
ЗАСТРЯЛ И ПОЗВАЛ НАСТАВНИКА: 3 из 121  →  охват 2%
СОСТОЯЛОСЬ РАЗГОВОРОВ (наставник сказал хоть слово): 7
  после них ученик сдал верно: 6  →  исход 86%
МОЛЧАНИЕ МОДЕЛИ (не «не помогло», а не ответил): без ответа осталось ходов: 1 из 11 (9%); разговоров без единой реплики наставника: 0
"""


def test_split_blocks_picks_headers() -> None:
    text = (
        "2026-12-14 09:20  НАЙДЕНЫ устаревшие незачёты:\nстарый блок\n"
        "2026-12-21 09:20  НАЙДЕНЫ устаревшие незачёты:\nновый блок\n"
    )
    blocks = split_blocks(text)
    assert [b.day for b in blocks] == ["2026-12-14", "2026-12-21"]
    assert blocks[0].header.startswith("НАЙДЕНЫ")


def test_block_for_day_takes_last() -> None:
    text = (
        "2026-12-21 09:20  НАЙДЕНЫ устаревшие незачёты:\nпервый\n"
        "2026-12-21 12:00  НАЙДЕНЫ устаревшие незачёты:\nвторой\n"
    )
    block = block_for_day(text, "2026-12-21")
    assert block is not None
    assert "второй" in block.body


def test_parse_stale_block_groups_results() -> None:
    findings = parse_stale_block(STALE_BODY)
    assert len(findings.results) == 3
    by_task: dict[str, int] = {}
    for r in findings.results:
        by_task[r.task_id] = by_task.get(r.task_id, 0) + 1
    assert by_task == {"8309": 2, "2101": 1}
    assert findings.results[0].student_id == "4652"
    assert findings.type_changed == [("1838", "5402", "Тип ответа (MC) не совпадает с типом задачи (SC).")]


def test_weeks_with_task_counts_blocks() -> None:
    text = (
        "2026-12-07 09:20  НАЙДЕНЫ устаревшие незачёты:\nresult 1 — задание 8309 (курс 1, x)\n"
        "2026-12-14 09:20  НАЙДЕНЫ устаревшие незачёты:\nresult 2 — задание 8309 (курс 1, x)\n"
        "2026-12-21 09:20  OK: устаревших незачётов нет\n"
    )
    assert weeks_with_task(text, "8309") == 2
    assert weeks_with_task(text, "8309", "2026-12-14") == 2  # блоки ПОЗЖЕ дня не считаются
    assert weeks_with_task(text, "8309", "2026-12-07") == 1
    assert weeks_with_task(text, "9999") == 0


def test_weeks_with_task_ignores_later_blocks() -> None:
    """Упоминание только в последнем блоке не должно выглядеть как упоминание во всех."""
    text = (
        "2026-12-14 09:20  НАЙДЕНЫ устаревшие незачёты:\nresult 1 — задание 100 (курс 1, x)\n"
        "2026-12-21 09:20  НАЙДЕНЫ устаревшие незачёты:\nresult 2 — задание 200 (курс 1, x)\n"
    )
    assert weeks_with_task(text, "200", "2026-12-21") == 1


def test_parse_slow_block() -> None:
    stats = parse_slow_block(SLOW_BODY)
    assert stats.total == 278
    assert stats.worst_sec == 16.8
    assert stats.handlers[0] == ("16.8", 22, "POST /api/v1/tasks/{task_id}/hint-drafts/generate")
    assert stats.jam_gone is True
    assert stats.jam_active is False
    assert stats.worst_requests[0][2] == "POST /api/v1/tasks/{task_id}/hint-drafts/generate"


def test_parse_cb_block() -> None:
    stats = parse_cb_block(CB_BODY)
    assert stats.checked == 6010
    assert stats.drifted == 728
    assert stats.marked == 727
    assert stats.unmarked == [("ext:d4:kompege:20260602:984", "2101")]


def test_parse_tutor_block() -> None:
    stats = parse_tutor_block(TUTOR_BODY)
    assert stats.signals == 392
    assert stats.stuck == 121
    assert stats.coverage_pct == 2
    assert stats.talks == 7
    assert stats.outcome_pct == 86
    assert stats.silence_pct == 9


def test_build_report_prioritizes_unmarked_cb_drift() -> None:
    summary = {
        "cb-drift": "ЕСТЬ НАХОДКИ — logs/cb_drift_check.log",
        "section-order": "чисто",
        "ungradable": "чисто",
        "slow-requests": "находок нет, но есть что посмотреть — logs/slow_requests_check.log",
    }
    findings = StaleFindings(results=[StaleResult("1", "8309", "1314", "wp:x#q1", "4652", "2026-12-03T06:31:11+00:00")])
    # задание проверено: эталон правили после сдачи этой работы
    triage = {"8309": TaskTriage(task_id="8309", checked=True,
                                 changes=[("2026-12-05 00:00:00+00:00", "meth", "4", "1")],
                                 before_change=["1"])}
    report = build_report(
        "2026-12-21", summary,
        stale=(findings, triage, 3),
        slow=SlowStats(total=10, worst_sec=6.7, jam_gone=True),
        cb=CbStats(checked=6010, matched=4575, drifted=728, marked=727,
                   unmarked=[("ext:key", "2101")]),
        tutor=TutorStats(signals=392, stuck=121, coverage_pct=2, talks=7, outcome_pct=86, silence_pct=9),
        expected=("cb-drift", "section-order", "ungradable", "stale-verdicts", "slow-requests", "tutor-outcomes"),
    )
    assert "cb-drift: 1 правок без пометки" in report
    assert "stale-verdicts: 1 работ" in report
    assert "эталон правили ПОСЛЕ всех сдач" in report
    # молчащие чеки должны попасть в список приоритетов
    assert "stale-verdicts: чек молчит" in report
    assert "tutor-outcomes: чек молчит" in report
    # затор прошёл — в список приоритетов не попадает
    head = report.split("## Статус чеков")[0]
    assert "затор активен" not in head


def test_build_report_unchecked_not_presented_as_unchanged() -> None:
    """При недоступном task_audit (--no-db) работы НЕ должны выглядеть как «эталон не менялся»."""
    summary = {"stale-verdicts": "ЕСТЬ НАХОДКИ — logs/stale_verdicts_check.log"}
    findings = StaleFindings(results=[StaleResult("1", "8309", "1314", "wp:x#q1", "4652", "2026-12-03T06:31:11+00:00")])
    report = build_report(
        "2026-12-21", summary,
        stale=(findings, {}, 1),  # триаж пуст
        slow=None, cb=None, tutor=None,
        expected=("stale-verdicts",),
    )
    assert "НЕ ПРОВЕРЕНО" in report
    assert "эталон НЕ менялся" not in report
    assert "эталон не менялся" not in report


def test_build_report_splits_results_before_and_after_edit() -> None:
    """Работы после правки эталона — отдельная группа, не «пересчёт не нужен»."""
    findings = StaleFindings(results=[
        StaleResult("1", "8309", "1314", "wp:x#q1", "1", "2026-10-01T06:00:00+00:00"),
        StaleResult("2", "8309", "1314", "wp:x#q1", "1", "2026-12-01T06:00:00+00:00"),
    ])
    triage = {"8309": TaskTriage(
        task_id="8309", checked=True,
        changes=[("2026-11-01 00:00:00+00:00", "meth", "a", "b")],
        before_change=["1"], after_change=["2"],
    )}
    report = build_report(
        "2026-12-21", {"stale-verdicts": "ЕСТЬ НАХОДКИ"},
        stale=(findings, triage, 1),
        slow=None, cb=None, tutor=None,
        expected=("stale-verdicts",),
    )
    assert "есть работы, сданные ПОСЛЕ правки эталона" in report
    assert "8309" in report


def test_build_report_clean_week() -> None:
    summary = {name: "чисто" for name in
               ("cb-drift", "section-order", "ungradable", "stale-verdicts", "slow-requests", "tutor-outcomes")}
    report = build_report("2026-12-21", summary, stale=None, slow=None, cb=None, tutor=None,
                          expected=tuple(summary))
    assert "чинить нечего" in report
    assert "P1" not in report.split("## Статус чеков")[0]


def test_tg_summary_is_short_and_has_digits() -> None:
    summary = {"cb-drift": "ЕСТЬ НАХОДКИ — logs/cb_drift_check.log"}
    report = build_report(
        "2026-12-21", summary,
        stale=None, slow=None,
        cb=CbStats(unmarked=[("k", "1")]),
        tutor=None,
        expected=("cb-drift",),
    )
    text = tg_summary("2026-12-21", report, SlowStats(total=5, worst_sec=6.7, jam_gone=True),
                      TutorStats(coverage_pct=3, silence_pct=9))
    assert text.startswith("LMS, разбор чеков за 2026-12-21")
    assert "cb-drift" in text
    assert "slow: 5 шт." in text
    assert "охват 3%" in text
    assert len(text.splitlines()) <= 10


def test_tg_summary_skips_detail_subitems() -> None:
    """Подпункты детализации (строки «- …») в сводку не попадают."""
    summary = {"stale-verdicts": "ЕСТЬ НАХОДКИ — logs/stale_verdicts_check.log"}
    findings = StaleFindings(results=[StaleResult("1", "8309", "1314", "wp:x#q1", "1", "2026-12-03T06:31:11+00:00")])
    report = build_report(
        "2026-12-21", summary,
        stale=(findings, {"8309": TaskTriage(task_id="8309")}, 1),  # не проверено
        slow=None, cb=None, tutor=None,
        expected=("stale-verdicts",),
    )
    text = tg_summary("2026-12-21", report, None, None)
    assert "НЕ ПРОВЕРЕНО" not in text  # подпункт остался в отчёте, не в сводке
    assert "stale-verdicts: 1 работ" in text


def test_logblock_dataclass_frozen() -> None:
    block = LogBlock("2026-12-21", "09:20", "заголовок", "тело")
    assert block.day == "2026-12-21"


def test_compact_answer_key_extracts_values() -> None:
    from scripts.analyze_weekly_checks import compact_answer_key

    raw = '{"max_score": 1, "short_answer": {"accepted_answers": [{"score": 1, "value": "А280"}, {"score": 1, "value": "a280"}]}}'
    assert compact_answer_key(raw) == "А280 | a280"
    assert compact_answer_key("plain") == "plain"
    long_raw = '{"x": "' + "y" * 200 + '"}'
    assert compact_answer_key(long_raw).endswith("…")
