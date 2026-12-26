"""tsk-1665: методистский фильтр ЕГЭ-контента для 8–9 классов.

Правило оператора 26.12.2026: школьникам 8–9 классов ЕГЭ-контент допустим
только заданиями ЕГЭ №1/№4/№7 и только без Python/Excel. Держится тестами:

- запрещённый номер целиком скрывается у 8–9 классника на ЕГЭ-программе;
- Python-курсы (без номера в названии) скрываются у ЕГЭшника;
- курс, общий с ОГЭ-программой, у ОГЭшника не трогается;
- 10–11 классы и взрослые фильтром не затрагиваются;
- разрешённый номер всё равно режет задания с io_tests / Excel-стемами;
- движок не отдаёт запрещённые задания в эффективных строках.
"""
from __future__ import annotations

import json
import random

import pytest
from sqlalchemy import text

from app.services import junior_ege_content_service as junior
from tests.test_tsk741_homework import _enroll, _new_user

_TAG = "tsk1665"


async def _new_course(db, title: str) -> int:
    return int(
        (
            await db.execute(
                text(
                    "INSERT INTO courses (title, access_level) "
                    "VALUES (:t, 'self_guided') RETURNING id"
                ),
                {"t": f"{_TAG}-{title}"},
            )
        ).scalar()
    )


async def _link(db, *, child_id: int, parent_id: int) -> None:
    await db.execute(
        text(
            "INSERT INTO course_parents (course_id, parent_course_id, order_number) "
            "VALUES (:c, :p, 1)"
        ),
        {"c": child_id, "p": parent_id},
    )
    await db.commit()


async def _new_task(
    db, *, course_id: int, order_position: int, stem: str = "задача",
    solution_rules: dict | None = None,
) -> int:
    difficulty_id = (
        await db.execute(text("SELECT id FROM difficulties ORDER BY id LIMIT 1"))
    ).scalar()
    return int(
        (
            await db.execute(
                text(
                    "INSERT INTO tasks (task_content, solution_rules, course_id, "
                    "  difficulty_id, external_uid, max_score, order_position, created_at) "
                    "VALUES (CAST(:tc AS jsonb), CAST(:sr AS jsonb), :cid, :did, :uid, "
                    "  10, :pos, now() - interval '400 days') RETURNING id"
                ),
                {
                    "tc": json.dumps({"type": "SA", "stem": stem}),
                    "sr": json.dumps(
                        solution_rules
                        or {"max_score": 10, "accepted_answers": ["42"]}
                    ),
                    "cid": course_id,
                    "did": difficulty_id,
                    "uid": f"{_TAG}-{random.randint(10**8, 10**10)}",
                    "pos": order_position,
                },
            )
        ).scalar()
    )


def _patch_program_settings(monkeypatch, *, ege_root: int, oge_root: int) -> None:
    """Эти корни — программы подготовки ЕГЭ/ОГЭ."""
    from app.core import settings_store

    values = {
        "homework_program_ege_courses": str(ege_root),
        "homework_program_oge_courses": str(oge_root),
    }
    monkeypatch.setattr(
        settings_store, "get_str", lambda key, *a, **k: values.get(key, "")
    )
    junior.clear_cache()


async def _junior_on_ege_program(db, monkeypatch, *, grade: int, ege_root: int, oge_root: int):
    """Ученик класса `grade`, записанный на ЕГЭ-программу."""
    from tests.test_tsk741_homework import _set_grade

    student_id, _ = await _new_user(db)
    await _enroll(db, student_id=student_id, course_id=ege_root)
    await _set_grade(db, student_id=student_id, grade=grade)
    _patch_program_settings(monkeypatch, ege_root=ege_root, oge_root=oge_root)
    return student_id


@pytest.mark.asyncio
async def test_ege_junior_hides_forbidden_numbers_and_python(db, monkeypatch):
    """8-класснику на ЕГЭ-программе: №16 целиком, Python-курс целиком,
    №1 — только задания с Python/Excel-признаками."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id = await _junior_on_ege_program(
        db, monkeypatch, grade=8, ege_root=ege_root, oge_root=oge_root
    )

    c16 = await _new_course(db, "Задание 16 ЕГЭ по информатике. Рекурсивные функции")
    t16 = await _new_task(db, course_id=c16, order_position=1)
    await _link(db, child_id=c16, parent_id=ege_root)

    c1 = await _new_course(db, "Задание 1 ЕГЭ по информатике. Информационные модели")
    t1_clean = await _new_task(db, course_id=c1, order_position=1, stem="графы и модели")
    t1_io = await _new_task(
        db, course_id=c1, order_position=2,
        solution_rules={"max_score": 10, "io_tests": {"cases": []}},
    )
    t1_excel = await _new_task(
        db, course_id=c1, order_position=3, stem="таблица Excel и диаграмма",
    )
    await _link(db, child_id=c1, parent_id=ege_root)

    cpy = await _new_course(db, "Рекурсия в Python")
    tpy = await _new_task(db, course_id=cpy, order_position=1)
    await _link(db, child_id=cpy, parent_id=ege_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c16) == frozenset({t16})
    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=cpy) == frozenset({tpy})
    hidden1 = await junior.hidden_task_ids(db, student_id=student_id, course_id=c1)
    assert t1_clean not in hidden1
    assert t1_io in hidden1
    assert t1_excel in hidden1


@pytest.mark.asyncio
async def test_allowed_numbers_four_and_seven_pass(db, monkeypatch):
    """№4 и №7 — разрешённые номера: чистые задания видны."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id = await _junior_on_ege_program(
        db, monkeypatch, grade=9, ege_root=ege_root, oge_root=oge_root
    )

    c4 = await _new_course(db, "Задание 4 ЕГЭ по информатике. Условие Фано")
    t4 = await _new_task(db, course_id=c4, order_position=1)
    await _link(db, child_id=c4, parent_id=ege_root)
    c7 = await _new_course(db, "Задание 7 ЕГЭ. Кодирование информации")
    t7 = await _new_task(db, course_id=c7, order_position=1)
    await _link(db, child_id=c7, parent_id=ege_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c4) == frozenset()
    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c7) == frozenset()


@pytest.mark.asyncio
async def test_shared_python_course_not_hidden_for_oge_junior(db, monkeypatch):
    """Курс-общак ЕГЭ/ОГЭ у девятиклассника на ОГЭ-программе не скрывается."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id, _ = await _new_user(db)
    await _enroll(db, student_id=student_id, course_id=oge_root)
    from tests.test_tsk741_homework import _set_grade

    await _set_grade(db, student_id=student_id, grade=9)
    _patch_program_settings(monkeypatch, ege_root=ege_root, oge_root=oge_root)

    shared = await _new_course(db, "Циклы в Python")
    t = await _new_task(db, course_id=shared, order_position=1)
    await _link(db, child_id=shared, parent_id=ege_root)
    await _link(db, child_id=shared, parent_id=oge_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=shared) == frozenset()


@pytest.mark.asyncio
async def test_ege_program_junior_hides_shared_python_course(db, monkeypatch):
    """Тот же общий курс у ЕГЭшника скрывается: его Python — не ради ОГЭ."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id = await _junior_on_ege_program(
        db, monkeypatch, grade=8, ege_root=ege_root, oge_root=oge_root
    )

    shared = await _new_course(db, "Циклы в Python")
    t = await _new_task(db, course_id=shared, order_position=1)
    await _link(db, child_id=shared, parent_id=ege_root)
    await _link(db, child_id=shared, parent_id=oge_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=shared) == frozenset({t})


@pytest.mark.asyncio
async def test_senior_student_not_affected(db, monkeypatch):
    """11-классник на той же ЕГЭ-программе фильтром не затрагивается."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id = await _junior_on_ege_program(
        db, monkeypatch, grade=11, ege_root=ege_root, oge_root=oge_root
    )

    c16 = await _new_course(db, "Задание 16 ЕГЭ по информатике. Рекурсивные функции")
    await _new_task(db, course_id=c16, order_position=1)
    await _link(db, child_id=c16, parent_id=ege_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c16) == frozenset()


@pytest.mark.asyncio
async def test_engine_effective_rows_exclude_forbidden_course(db, monkeypatch):
    """Движок не отдаёт задания запрещённого курса в эффективных строках."""
    from app.services.learning_engine_service import LearningEngineService

    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id = await _junior_on_ege_program(
        db, monkeypatch, grade=8, ege_root=ege_root, oge_root=oge_root
    )

    c16 = await _new_course(db, "Задание 16 ЕГЭ по информатике. Рекурсивные функции")
    await _new_task(db, course_id=c16, order_position=1)
    await _new_task(db, course_id=c16, order_position=2)
    await _link(db, child_id=c16, parent_id=ege_root)

    engine = LearningEngineService()
    rows = await engine._effective_task_rows(db, c16, student_id)  # noqa: SLF001
    assert rows == []

    senior_id = await _junior_on_ege_program(
        db, monkeypatch, grade=11, ege_root=ege_root, oge_root=oge_root
    )
    rows = await engine._effective_task_rows(db, c16, senior_id)  # noqa: SLF001
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_junior_without_program_hides_ege_only_courses(db, monkeypatch):
    """8–9 классник вне программ: ЕГЭ-only курсы скрыты, общие с ОГЭ — нет.

    Правило оператора про возраст, не про программу: «школьникам 8–9 классов
    ЕГЭ-контент только №1/4/7». Общий курс не скрываем — он может быть частью
    его учебного плана (например, «Основы Python для новичков»).
    """
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id, _ = await _new_user(db)
    from tests.test_tsk741_homework import _set_grade

    await _set_grade(db, student_id=student_id, grade=8)
    _patch_program_settings(monkeypatch, ege_root=ege_root, oge_root=oge_root)

    c16 = await _new_course(db, "Задание 16 ЕГЭ по информатике. Рекурсивные функции")
    t16 = await _new_task(db, course_id=c16, order_position=1)
    await _link(db, child_id=c16, parent_id=ege_root)

    shared = await _new_course(db, "Циклы в Python")
    await _new_task(db, course_id=shared, order_position=1)
    await _link(db, child_id=shared, parent_id=ege_root)
    await _link(db, child_id=shared, parent_id=oge_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c16) == frozenset({t16})
    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=shared) == frozenset()


@pytest.mark.asyncio
async def test_oge_junior_hides_ege_only_course(db, monkeypatch):
    """ОГЭшнику 9 класса, открытому на отдельный курс ЕГЭ, запрещённый
    ЕГЭ-номер тоже не показывается: правило про возраст, а не про программу."""
    ege_root = await _new_course(db, "ege-root")
    oge_root = await _new_course(db, "oge-root")
    student_id, _ = await _new_user(db)
    await _enroll(db, student_id=student_id, course_id=oge_root)
    from tests.test_tsk741_homework import _set_grade

    await _set_grade(db, student_id=student_id, grade=9)
    _patch_program_settings(monkeypatch, ege_root=ege_root, oge_root=oge_root)

    c16 = await _new_course(db, "Задание 16 ЕГЭ по информатике. Рекурсивные функции")
    t16 = await _new_task(db, course_id=c16, order_position=1)
    await _link(db, child_id=c16, parent_id=ege_root)

    assert await junior.hidden_task_ids(db, student_id=student_id, course_id=c16) == frozenset({t16})
