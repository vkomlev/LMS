"""tsk-1578 — честность малых выборок и динамика периода родительского дашборда.

Находка чипа: «посетил 1, пропустил 0» показывал бейдж «Хуже сверстников» —
инверсия терциля при связке распределения на нуле. Решение оператора
2026-12-01:
- собственная выборка < 3 (прошедшие занятия для missed/activity, выданные
  пункты для homework.level) -> insufficient_data;
- доля пиров со значением, равным собственному, >= 2/3 -> insufficient_data;
- порог когорты >= 5 без изменений.

Проверяем:
- энд-ту-энд продуктовый кейс (1/1 посещение, когорта полная, у всех пиров
  0 пропусков) — missed_level = insufficient_data, а не worse (регрессия
  прод-бага);
- elapsed = 2 -> insufficient_data; elapsed = 3 с разнородной когортой ->
  классификация работает;
- динамика периода и вердикт темпа (dynamics.*, pace.*);
- ранги «место среди учеников» в ответе дашборда: агрегаты есть, чужие
  email наружу не уходят.

Helpers — по образцу test_tsk504_dashboard_cohort_levels.py (cross-file
импорт приватных helper'ов в этом репозитории не принят).
"""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services.auth import identity_link_service
from app.services.auth.session_service import create_session
from app.services.student_dashboard_service import _tercile_level
from app.models.users import Users

UTC = timezone.utc
_TAG = "tsk1578"


async def _new_user(db, *, role: str | None, name: str) -> tuple[int, str]:
    u = Users(
        email=f"{_TAG}-{name}-{random.randint(10**9, 10**10)}@example.com",
        password_hash=None,
        full_name=f"{_TAG}-{name}",
        tg_id=None,
    )
    db.add(u)
    await db.flush()
    await identity_link_service.upsert_identity(db, u.id, "email", u.email)
    token, _, _ = await create_session(db, user_id=u.id)
    if role is not None:
        await db.execute(
            text(
                "INSERT INTO user_roles (user_id, role_id) "
                "SELECT :u, r.id FROM roles r WHERE r.name = :role ON CONFLICT DO NOTHING"
            ),
            {"u": u.id, "role": role},
        )
    await db.commit()
    return u.id, token


async def _link_student_teacher(db, *, student_id: int, teacher_id: int) -> None:
    await db.execute(
        text(
            "INSERT INTO student_teacher_links (student_id, teacher_id) "
            "VALUES (:s, :t) ON CONFLICT DO NOTHING"
        ),
        {"s": student_id, "t": teacher_id},
    )
    await db.commit()


async def _new_course(db, title: str) -> int:
    return (
        await db.execute(
            text("INSERT INTO courses (title, access_level) VALUES (:t, 'self_guided') RETURNING id"),
            {"t": title},
        )
    ).scalar()


async def _enroll_student(db, *, student_id: int, course_id: int) -> None:
    await db.execute(
        text(
            "INSERT INTO user_courses (user_id, course_id, is_active) "
            "VALUES (:u, :c, true) ON CONFLICT DO NOTHING"
        ),
        {"u": student_id, "c": course_id},
    )
    await db.commit()


async def _add_occurrence(db, *, teacher_id: int, student_id: int, when: datetime, status: str) -> None:
    occ_id = (
        await db.execute(
            text(
                "INSERT INTO lesson_occurrence (teacher_id, scheduled_at, duration_minutes) "
                "VALUES (:t, :ts, 60) RETURNING id"
            ),
            {"t": teacher_id, "ts": when},
        )
    ).scalar()
    await db.execute(
        text(
            "INSERT INTO lesson_occurrence_participant (occurrence_id, student_id, status) "
            "VALUES (:o, :s, :st)"
        ),
        {"o": occ_id, "s": student_id, "st": status},
    )
    await db.commit()


async def _dashboard(client, token: str, student_id: int, period_from: datetime, period_to: datetime) -> dict:
    resp = await client.get(
        f"/api/v1/students/{student_id}/dashboard",
        params={"from": period_from.isoformat(), "to": period_to.isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


# ============================== unit: стражи _tercile_level ==============================


def test_tercile_own_sample_below_threshold():
    """Собственная выборка < 3 — insufficient_data даже при полной когорте
    и разнородных пирах."""
    peers = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5]
    assert _tercile_level(
        0.1, peers, higher_is_better=False,
        cohort_size=6, min_cohort=5, own_sample=2,
    ) == "insufficient_data"
    # На границе порога — классификация возвращается.
    assert _tercile_level(
        0.1, peers, higher_is_better=False,
        cohort_size=6, min_cohort=5, own_sample=3,
    ) != "insufficient_data"


def test_tercile_tie_guard():
    """Связка: >= 2/3 пиров со значением, равным собственному —
    insufficient_data. Лечит инверсию «ноль пропусков -> Хуже сверстников»."""
    peers = [0.0] * 6 + [0.5, 0.5]
    # Без стража ранг(0) = 6/8 = 0.75 -> сырой better -> инверсия -> worse.
    assert _tercile_level(
        0.0, peers, higher_is_better=False, cohort_size=8, min_cohort=5,
    ) == "insufficient_data"
    # Ровно на границе 2/3 — тоже insufficient (>= 2/3).
    peers_edge = [0.0] * 4 + [0.5, 0.5]
    assert _tercile_level(
        0.0, peers_edge, higher_is_better=False, cohort_size=6, min_cohort=5,
    ) == "insufficient_data"
    # Ниже границы — классификация работает.
    peers_mixed = [0.0] * 3 + [0.5, 0.5, 0.5, 0.5]
    assert _tercile_level(
        0.0, peers_mixed, higher_is_better=False, cohort_size=7, min_cohort=5,
    ) != "insufficient_data"


# ============================== e2e: продуктовый кейс 1/1 ==============================


@pytest.mark.asyncio
async def test_missed_level_one_lesson_full_attendance_is_insufficient(db, client):
    """Регрессия прод-бага: 1 посещение из 1, когорта >=5, у всех пиров
    0 пропусков -> 'insufficient_data', а НЕ 'worse'."""
    teacher_id, token = await _new_user(db, role="teacher", name="teach")
    student_id, _ = await _new_user(db, role="student", name="stud")
    await _link_student_teacher(db, student_id=student_id, teacher_id=teacher_id)
    course_id = await _new_course(db, f"{_TAG} course-11")
    await _enroll_student(db, student_id=student_id, course_id=course_id)

    now = datetime.now(UTC)
    await _add_occurrence(db, teacher_id=teacher_id, student_id=student_id,
                          when=now - timedelta(days=2), status="completed")
    for i in range(6):
        peer_id, _ = await _new_user(db, role="student", name=f"peer{i}")
        await _enroll_student(db, student_id=peer_id, course_id=course_id)
        # У каждого пира 4 занятия, все посещены (доля пропусков 0) — ровно
        # та связка на нуле, что давала 'worse' до стража.
        for j in range(4):
            await _add_occurrence(db, teacher_id=teacher_id, student_id=peer_id,
                                  when=now - timedelta(days=8 - j), status="completed")

    body = await _dashboard(client, token, student_id, now - timedelta(days=10), now)
    assert body["attendance"]["attended"] == 1
    assert body["attendance"]["missed"] == 0
    assert body["attendance"]["missed_level"] == "insufficient_data"


@pytest.mark.asyncio
async def test_missed_level_three_lessons_classifies(db, client):
    """elapsed = 3, когорта разнородна (половина с пропуском) — у ученика
    с полной явкой missed_level != insufficient_data."""
    teacher_id, token = await _new_user(db, role="teacher", name="teach")
    student_id, _ = await _new_user(db, role="student", name="stud")
    await _link_student_teacher(db, student_id=student_id, teacher_id=teacher_id)
    course_id = await _new_course(db, f"{_TAG} course-3lessons")
    await _enroll_student(db, student_id=student_id, course_id=course_id)

    now = datetime.now(UTC)
    for j in range(3):
        await _add_occurrence(db, teacher_id=teacher_id, student_id=student_id,
                              when=now - timedelta(days=6 - j), status="completed")
    for i in range(6):
        peer_id, _ = await _new_user(db, role="student", name=f"peer{i}")
        await _enroll_student(db, student_id=peer_id, course_id=course_id)
        for j in range(3):
            await _add_occurrence(
                db, teacher_id=teacher_id, student_id=peer_id,
                when=now - timedelta(days=6 - j),
                status="no_show" if (i % 2 == 0 and j == 0) else "completed",
            )

    body = await _dashboard(client, token, student_id, now - timedelta(days=10), now)
    assert body["attendance"]["missed_level"] != "insufficient_data"


# ============================== dynamics + pace ==============================


async def _new_task(db, *, course_id: int, uid: str) -> int:
    difficulty_id = (
        await db.execute(text("SELECT id FROM difficulties ORDER BY id LIMIT 1"))
    ).scalar()
    assert difficulty_id is not None, "нет difficulties — граф не собрать"
    content = {"type": "SA", "stem": f"{_TAG} условие {uid}"}
    return (
        await db.execute(
            text(
                "INSERT INTO tasks (task_content, solution_rules, course_id, "
                "difficulty_id, external_uid, max_score, order_position, created_at) "
                "VALUES (CAST(:tc AS jsonb), CAST(:sr AS jsonb), :cid, :did, :uid, 10, 1, "
                "  now() - interval '400 days') "
                "RETURNING id"
            ),
            {
                "tc": json.dumps(content),
                "sr": json.dumps({"max_score": 10, "accepted_answers": [f"{_TAG}-secret-{uid}"]}),
                "cid": course_id,
                "did": difficulty_id,
                "uid": f"{_TAG}-{uid}-{random.randint(10**8, 10**10)}",
            },
        )
    ).scalar()


async def _solve_task(db, *, student_id: int, course_id: int, task_id: int, when: datetime) -> None:
    attempt_id = (
        await db.execute(
            text(
                "INSERT INTO attempts (user_id, course_id, root_course_id, source_system) "
                "VALUES (:u, :c, :c, 'test') RETURNING id"
            ),
            {"u": student_id, "c": course_id},
        )
    ).scalar()
    await db.execute(
        text(
            "INSERT INTO task_results (user_id, task_id, attempt_id, score, max_score, "
            "  is_correct, submitted_at, received_at, count_retry, checked_at, source_system) "
            "VALUES (:u, :t, :a, 10, 10, true, :ts, :ts, 0, :ts, 'test')"
        ),
        {"u": student_id, "t": task_id, "a": attempt_id, "ts": when},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_dynamics_and_pace_verdict(db, client):
    """Текущая неделя: 4 сдачи, прошлая: 2 -> verdict 'accelerating',
    dynamics.first_try_rate.current/previous посчитаны по своим окнам."""
    teacher_id, token = await _new_user(db, role="teacher", name="teach")
    student_id, _ = await _new_user(db, role="student", name="stud")
    await _link_student_teacher(db, student_id=student_id, teacher_id=teacher_id)
    course_id = await _new_course(db, f"{_TAG} course-dyn")
    tasks = [await _new_task(db, course_id=course_id, uid=f"t{i}") for i in range(6)]
    await _enroll_student(db, student_id=student_id, course_id=course_id)

    now = datetime.now(UTC)
    # Прошлый отрезок (7..14 дней назад): 2 сдачи, обе с первого раза.
    for t in tasks[:2]:
        await _solve_task(db, student_id=student_id, course_id=course_id,
                          task_id=t, when=now - timedelta(days=8))
    # Текущий отрезок (0..7 дней): 4 сдачи, 3 с первого раза.
    for t in tasks[2:6]:
        await _solve_task(db, student_id=student_id, course_id=course_id,
                          task_id=t, when=now - timedelta(days=1))

    body = await _dashboard(client, token, student_id, now - timedelta(days=7), now)

    pace = body["pace"]
    assert pace["solved_per_week"] == 4.0
    assert pace["solved_per_week_previous"] == 2.0
    assert pace["verdict"] == "accelerating"

    ft = body["dynamics"]["first_try_rate"]
    assert ft["current"] == 1.0
    assert ft["previous"] == 1.0

    # Метрики без данных честно None (занятий/выдач не было).
    assert body["dynamics"]["attendance_rate"] == {"current": None, "previous": None}
    assert body["dynamics"]["homework_completion_rate"] == {"current": None, "previous": None}


# ============================== ranks ==============================


@pytest.mark.asyncio
async def test_ranks_in_dashboard_aggregates_only(db, client):
    """«Место среди учеников» в ответе дашборда: агрегаты есть, чужие email
    наружу не уходят; доступ по композитному гейту (teacher своего ученика)."""
    teacher_id, token = await _new_user(db, role="teacher", name="teach")
    student_id, _ = await _new_user(db, role="student", name="stud")
    await _link_student_teacher(db, student_id=student_id, teacher_id=teacher_id)
    course_id = await _new_course(db, f"{_TAG} course-ranks")
    tasks = [await _new_task(db, course_id=course_id, uid=f"t{i}") for i in range(4)]
    await _enroll_student(db, student_id=student_id, course_id=course_id)

    now = datetime.now(UTC)
    peer_emails: list[str] = []
    for i in range(6):
        peer_id, _ = await _new_user(db, role="student", name=f"rankpeer{i}")
        await _enroll_student(db, student_id=peer_id, course_id=course_id)
        for t in tasks[: i % 5]:
            await _solve_task(db, student_id=peer_id, course_id=course_id,
                              task_id=t, when=now - timedelta(days=1))
        row = (await db.execute(
            text("SELECT email FROM users WHERE id = :id"), {"id": peer_id}
        )).mappings().fetchone()
        peer_emails.append(row["email"])
    # У самого ученика тоже есть работа — иначе ранг по pace будет None.
    for t in tasks[:3]:
        await _solve_task(db, student_id=student_id, course_id=course_id,
                          task_id=t, when=now - timedelta(days=1))

    resp = await client.get(
        f"/api/v1/students/{student_id}/dashboard",
        params={"from": (now - timedelta(days=7)).isoformat(), "to": now.isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    for email in peer_emails:
        assert email not in resp.text, "email пира просочился в дашборд"

    body = resp.json()
    assert set(body["ranks"].keys()) == {"attendance", "first_try", "pace", "homework"}
    pace_rank = body["ranks"]["pace"]
    assert pace_rank is not None
    assert 1 <= pace_rank["rank"] <= pace_rank["of"]
    assert 0 <= pace_rank["percentile"] <= 100
    # Allowlist структуры (по ревью tsk-1578): в блоке ранга — только
    # агрегаты и СВОЁ значение (tsk-1585), ни id, ни имён, ни чужих
    # значений — схема response_model держит это на уровне контракта, тест —
    # на уровне регрессии.
    assert set(pace_rank.keys()) == {
        "rank", "of", "percentile", "value", "median", "group_average",
    }
    # tsk-1585: абсолютное значение ученика = то же число, из которого
    # считался ранг (3 сдачи за 7-дневный период).
    assert pace_rank["value"] is not None and pace_rank["value"] > 0
    assert f"{_TAG}-rankpeer" not in resp.text, "имя пира просочилось в ранги"
