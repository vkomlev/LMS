"""Методистский фильтр ЕГЭ-контента для 8–9 классов (tsk-1665).

Правило оператора 26.12.2026: школьникам 8–9 классов ЕГЭ-контент в
информатике допустим только в виде заданий ЕГЭ №1 (информационные модели),
№4 (логика/кодирование) и №7 (графы/кодирование информации) и только без
Python и Excel. Реализация — на уровне формирования drill и выдачи: движок
обучения не отдаёт запрещённый контент в next-item, а домашняя работа не
берёт его в состав выдачи.

Как устроен фильтр:

- **Кого касается:** ученики с ``users.school_grade`` 8 или 9. Остальные
  (включая 10–11 классы на той же программе ЕГЭ) проходят мимо.
- **Что скрывается:** задания курсов из дерева программы ЕГЭ
  (``homework_program_ege_courses``), кроме курсов-«Задание N», где
  N входит в ``ALLOWED_EGE_NUMBERS``, и кроме заданий без признаков
  Python/Excel даже в разрешённых номерах.
- **Общие курсы ЕГЭ/ОГЭ.** Подкурсы «Python для ЕГЭ» частично разделяются
  с «Python для ОГЭ» (например, 103/106/108/110/111/90/2104 — дети и 88,
  и 1454). Скрывать их у ОГЭшника нельзя: это его учебная программа.
  Поэтому курс, входящий одновременно в дерево ОГЭ, скрывается только у
  ученика, чья программа подготовки — ЕГЭ (он учит Python не ради ОГЭ).
- **Признаки Python/Excel у задания:** исполняемые тесты ``io_tests`` или
  ``turtle_sim`` в ``solution_rules`` (задание проверяется запуском
  программы), либо stem-паттерны (excel, .xlsx, python, «напишите
  программу»). Паттерны применяются и к разрешённым номерам: №7 с
  электронными таблицами не становится разрешённым.

Кэш: деревья курсов и решение по ученику кэшируются на короткое окно
(``_CACHE_TTL_SECONDS``) — обход движка зовёт фильтр на каждый узел, а
настройки и класс ученика за секунды не меняются.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

#: Классы, на которые распространяется методистское правило.
JUNIOR_GRADES = (8, 9)
#: ЕГЭ-номера, допустимые для 8–9 классов (решение оператора 26.12.2026).
ALLOWED_EGE_NUMBERS = frozenset({1, 4, 7})

#: Stem-паттерны, запрещающие задание независимо от номера (Python/Excel).
_STEM_MARKERS = (
    "excel",
    ".xls",
    "электронная таблица",
    "google sheets",
    "python",
    "напишите программу",
)

#: «Задание 4 …», «Задание №3 …» — номер ЕГЭ/ОГЭ из названия подкурса.
_TASK_NUMBER_RE = re.compile(r"задание\s+№?\s*(\d+)", re.IGNORECASE)

_CACHE_TTL_SECONDS = 60.0
_cache: dict[str, tuple[float, Any]] = {}


def _cached(key: str) -> Any:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL_SECONDS:
        return hit[1]
    return None


def _store(key: str, value: Any) -> Any:
    _cache[key] = (time.monotonic(), value)
    return value


def clear_cache() -> None:
    """Сброс кэша (тесты, смена настроек в том же процессе)."""
    _cache.clear()


@dataclass(frozen=True)
class JuniorContentFilter:
    """Решение фильтра для одного ученика: что из ЕГЭ-дерева ему не показывать.

    ``None`` у ``hide_course_ids`` — ученик не подпадает под правило
    (класс вне 8–9); все методы вернут пустые множества.
    """

    #: Классы ученика, ради которых заведен фильтр (8/9).
    grade: int
    #: Программа подготовки: ege | oge | None (нет программы/не записан).
    program_kind: Optional[str]
    #: Курсы ЕГЭ-программы, которые этому ученику полностью скрыты.
    hide_course_ids: frozenset[int]
    #: Номер задания по названию курса (только курсы ЕГЭ-дерева).
    task_number_by_course: dict[int, int]


async def _program_roots(db: AsyncSession) -> tuple[frozenset[int], frozenset[int]]:
    """(ОГЭ-дерево, ЕГЭ-дерево) — id всех подкурсов программ подготовки."""
    cached = _cached("program_roots")
    if cached is not None:
        return cached
    from app.services.homework_volume_service import program_course_ids

    oge_ids, ege_ids = program_course_ids()

    async def _tree(root_ids: list[int]) -> frozenset[int]:
        if not root_ids:
            return frozenset()
        rows = (
            await db.execute(
                text(
                    "WITH RECURSIVE tree AS ("
                    " SELECT unnest(CAST(:roots AS int[])) AS cid"
                    " UNION"
                    " SELECT cp.course_id FROM tree t"
                    " JOIN course_parents cp ON cp.parent_course_id = t.cid"
                    ") SELECT cid FROM tree"
                ),
                {"roots": root_ids},
            )
        ).scalars().all()
        return frozenset(int(r) for r in rows)

    result = (await _tree(oge_ids), await _tree(ege_ids))
    return _store("program_roots", result)


async def _student_program_kind(
    db: AsyncSession, *, student_id: int
) -> Optional[str]:
    """Род программы ученика: из плана объёма, при его отсутствии — по записи.

    Порядок как в `homework_volume_service.program_for_student`: ОГЭ проверяем
    первым — девятикласснику могли открыть материалы ЕГЭ, но сдаёт он ОГЭ.
    """
    row = (
        await db.execute(
            text(
                "SELECT program_kind FROM student_program_scope "
                " WHERE student_id = :sid ORDER BY computed_at DESC LIMIT 1"
            ),
            {"sid": student_id},
        )
    ).first()
    if row is not None:
        return str(row[0])

    from app.services.homework_volume_service import program_course_ids

    oge_ids, ege_ids = program_course_ids()
    if not oge_ids and not ege_ids:
        return None
    enrolled = set(
        (
            await db.execute(
                text(
                    "SELECT course_id FROM user_courses "
                    " WHERE user_id = :sid AND is_active = true"
                ),
                {"sid": student_id},
            )
        ).scalars().all()
    )
    if enrolled & set(oge_ids):
        return "oge"
    if enrolled & set(ege_ids):
        return "ege"
    return None


def _task_number(title: Optional[str]) -> Optional[int]:
    """Номер задания ЕГЭ/ОГЭ из названия курса («Задание 4 …»); None — нет."""
    if not title:
        return None
    match = _TASK_NUMBER_RE.search(title)
    return int(match.group(1)) if match else None


async def junior_filter_for(
    db: AsyncSession, *, student_id: int
) -> Optional[JuniorContentFilter]:
    """Собрать фильтр для ученика; None — правило на него не распространяется."""
    ctx_key = f"ctx:{student_id}"
    cached = _cached(ctx_key)
    if cached is not None:
        return cached

    grade = (
        await db.execute(
            text("SELECT school_grade FROM users WHERE id = :sid"),
            {"sid": student_id},
        )
    ).scalar()
    if grade not in JUNIOR_GRADES:
        return _store(ctx_key, None)

    oge_tree, ege_tree = await _program_roots(db)
    program_kind = await _student_program_kind(db, student_id=student_id)

    titles = (
        await db.execute(
            text("SELECT id, title FROM courses WHERE id = ANY(:ids)"),
            {"ids": list(ege_tree)},
        )
    ).fetchall()
    number_by_course = {
        int(cid): num
        for cid, title in titles
        if (num := _task_number(title)) is not None
    }

    hide: set[int] = set()
    for cid in ege_tree:
        if cid in number_by_course and number_by_course[cid] in ALLOWED_EGE_NUMBERS:
            continue
        # Общий с ОГЭ курс у ОГЭшника — его программа, не трогаем.
        if program_kind != "ege" and cid in oge_tree:
            continue
        hide.add(cid)

    result = JuniorContentFilter(
        grade=int(grade),
        program_kind=program_kind,
        hide_course_ids=frozenset(hide),
        task_number_by_course=number_by_course,
    )
    return _store(ctx_key, result)


def _has_python_excel_markers(solution_rules: Any, stem: str) -> bool:
    """Признаки Python/Excel: исполняемые тесты или stem-паттерны."""
    if isinstance(solution_rules, dict) and (
        solution_rules.get("io_tests") is not None
        or solution_rules.get("turtle_sim") is not None
    ):
        return True
    low = (stem or "").lower()
    return any(marker in low for marker in _STEM_MARKERS)


async def hidden_task_ids(
    db: AsyncSession, *, student_id: int, course_id: int
) -> frozenset[int]:
    """ID заданий курса, которые этому ученику показывать нельзя.

    Пустое множество — курс не подпадает под фильтр либо все его задания
    допустимы. Для разрешённых по номеру курсов (№1/4/7) вырезаются только
    задания с признаками Python/Excel: исполняемые тесты (`io_tests`,
    `turtle_sim` в ``solution_rules``) или stem-паттерны.
    """
    ctx = await junior_filter_for(db, student_id=student_id)
    if ctx is None:
        return frozenset()
    allowed_course = (
        course_id in ctx.task_number_by_course
        and ctx.task_number_by_course[course_id] in ALLOWED_EGE_NUMBERS
    )
    if course_id not in ctx.hide_course_ids and not allowed_course:
        return frozenset()

    key = f"hidden:{student_id}:{course_id}"
    cached = _cached(key)
    if cached is not None:
        return cached

    rows = (
        await db.execute(
            text(
                "SELECT t.id, t.solution_rules, "
                "       COALESCE(t.task_content->>'stem', '') AS stem "
                "  FROM tasks t "
                " WHERE t.course_id = :cid AND COALESCE(t.is_active, true)"
            ),
            {"cid": course_id},
        )
    ).fetchall()
    if allowed_course:
        hidden = frozenset(
            int(tid)
            for tid, rules, stem in rows
            if _has_python_excel_markers(rules, stem)
        )
    else:
        hidden = frozenset(int(tid) for tid, _rules, _stem in rows)
    return _store(key, hidden)
