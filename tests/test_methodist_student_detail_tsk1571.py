"""tsk-1571: детальная сводка по ученику с дашборда методиста.

`GET /api/v1/methodist/students-dashboard/{student_id}`: ранг/персентиль/
медиана по когорте (только агрегаты, чужие ПД наружу не идут), строка общего
дашборда + родительские блоки (`student_dashboard_service`). Гейт:
methodist/admin — любой ученик, teacher — только свой (can_edit_progress).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services import methodist_students_dashboard_service as svc
from tests.test_methodist_students_dashboard_tsk1516 import (
    _create_occurrence_with_participant,
    _period_dates,
)
from tests.test_teacher_lesson_summary_tsk022_410 import _new_user

UTC = timezone.utc


# ============================ compute_ranks (unit) ============================


def _row(sid: int, att=None, ft=None, pace=None, hw=None) -> dict:
    return {
        "student_id": sid,
        "attendance": {"rate": att},
        "difficulty": {"first_try_rate": ft},
        "pace": {"solved_per_week": pace},
        "homework": {"on_time_rate": hw},
    }


def test_ranks_rank_percentile_median():
    students = [
        _row(1, att=1.0, ft=0.5, pace=10.0, hw=1.0),
        _row(2, att=0.5, ft=None, pace=5.0, hw=0.5),
        _row(3, att=None, ft=0.9, pace=None, hw=None),
    ]
    group = {
        "attendance_rate": 0.75, "first_try_rate": 0.7,
        "solved_per_week": 7.5, "on_time_rate": 0.75,
    }
    ranks = svc.compute_ranks(students, group, 2)

    # attendance: когорта [1.0, 0.5], ученик 2 — хвост.
    # tsk-1585: value — абсолютное значение самого ученика (0.5).
    assert ranks["attendance"] == {
        "rank": 2, "of": 2, "percentile": 0,
        "value": 0.5,
        "median": 0.75, "group_average": 0.75,
    }
    # first_try: у ученика 2 None — метрики «места» нет.
    assert ranks["first_try"] is None
    # pace: [10.0, 5.0], ранг 2, перцентиль 0; медиана 7.5.
    assert ranks["pace"]["rank"] == 2 and ranks["pace"]["of"] == 2
    # homework: [1.0, 0.5].
    assert ranks["homework"]["median"] == 0.75


def test_ranks_ties_share_rank():
    students = [_row(i, att=v) for i, v in enumerate([0.8, 0.8, 0.5], start=1)]
    group = {"attendance_rate": 0.7}
    ranks = svc.compute_ranks(students, group, 2)
    # Совпадение с лучшим: rank 1 (у двоих). Персентиль честный: обгоняем
    # одного (0.5) целиком + половина равного → (1 + 0.5)/2 = 75.
    assert ranks["attendance"]["rank"] == 1
    assert ranks["attendance"]["of"] == 3
    assert ranks["attendance"]["percentile"] == 75
    # Ничья на худшем месте: ранг 3 (конкуренция: 1,1,3), обгоняем никого,
    # равных кроме себя нет → перцентиль 0.
    ranks3 = svc.compute_ranks(students, group, 3)
    assert ranks3["attendance"]["rank"] == 3
    assert ranks3["attendance"]["percentile"] == 0


def test_ranks_single_person_cohort_percentile_100():
    students = [_row(1, att=0.5)]
    ranks = svc.compute_ranks(students, {"attendance_rate": 0.5}, 1)
    assert ranks["attendance"]["percentile"] == 100


def test_ranks_unknown_student_all_none():
    ranks = svc.compute_ranks([_row(1, att=0.5)], {"attendance_rate": 0.5}, 999)
    assert all(v is None for v in ranks.values())


# ============================ Эндпоинт ============================


async def _link_teacher(db, student_id: int, teacher_id: int) -> None:
    await db.execute(
        text(
            "INSERT INTO student_teacher_links (student_id, teacher_id) "
            "VALUES (:s, :t)"
        ),
        {"s": student_id, "t": teacher_id},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_detail_methodist_ok_with_ranks_and_dashboard(client, db):
    teacher_id, _ = await _new_user(db, role="teacher", name="a1571a")
    s1, _ = await _new_user(db, role="student", name="a1571a1")
    s2, _ = await _new_user(db, role="student", name="a1571a2")
    methodist_id, token = await _new_user(db, role="methodist", name="a1571a3")
    now = datetime.now(UTC)

    # s1 посетил оба занятия, s2 — одно из двух: rate 1.0 vs 0.5.
    for i in range(2):
        await _create_occurrence_with_participant(
            db, student_id=s1, teacher_id=teacher_id,
            scheduled_at=now - timedelta(days=1 + i), status="confirmed",
        )
    await _create_occurrence_with_participant(
        db, student_id=s2, teacher_id=teacher_id,
        scheduled_at=now - timedelta(days=1), status="confirmed",
    )
    await _create_occurrence_with_participant(
        db, student_id=s2, teacher_id=teacher_id,
        scheduled_at=now - timedelta(days=2), status="no_show",
    )

    from_d, to_d = _period_dates(now)
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{s2}",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # БД тестов разделяемая: когорта может включать учеников других тестов,
    # поэтому проверяем инварианты, а не абсолютный размер.
    assert body["cohort_size"] >= 2
    assert body["student"]["student_id"] == s2
    att = body["ranks"]["attendance"]
    assert 1 <= att["rank"] <= att["of"]
    assert 0 <= att["median"] <= 1
    assert att["group_average"] is not None

    # s1 (rate 1.0) строго лучше s2 (rate 0.5): ранг лучше при той же когорте.
    resp1 = await client.get(
        f"/api/v1/methodist/students-dashboard/{s1}",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp1.status_code == 200, resp1.text
    att1 = resp1.json()["ranks"]["attendance"]
    assert att1["rank"] == 1  # 1.0 — максимум, лучше некуда
    assert att["rank"] > att1["rank"]
    assert att["of"] == att1["of"]

    # Родительские блоки на месте (тот же контракт, что /students/{id}/dashboard).
    assert "courses" in body["dashboard"]
    assert "attendance" in body["dashboard"]
    assert "period_total" in body["dashboard"]
    # ПД чужих учеников в ответе нет: списка students нет, в ranks — только
    # агрегаты; full_name — только выбранного.
    assert "students" not in body
    assert body["student"]["full_name"] is not None
    _ = methodist_id


@pytest.mark.asyncio
async def test_detail_teacher_own_student_ok(client, db):
    teacher_id, token = await _new_user(db, role="teacher", name="a1571b")
    student_id, _ = await _new_user(db, role="student", name="a1571b1")
    now = datetime.now(UTC)
    await _link_teacher(db, student_id, teacher_id)
    await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=now - timedelta(days=1), status="confirmed",
    )
    from_d, to_d = _period_dates(now)
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{student_id}",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["student"]["student_id"] == student_id


@pytest.mark.asyncio
async def test_detail_teacher_other_student_forbidden(client, db):
    teacher_id, token = await _new_user(db, role="teacher", name="a1571c")
    other_teacher, _ = await _new_user(db, role="teacher", name="a1571c1")
    student_id, _ = await _new_user(db, role="student", name="a1571c2")
    now = datetime.now(UTC)
    # Ученик закреплён за ДРУГИМ преподавателем.
    await _link_teacher(db, student_id, other_teacher)
    await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=other_teacher,
        scheduled_at=now - timedelta(days=1), status="confirmed",
    )
    from_d, to_d = _period_dates(now)
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{student_id}",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403
    _ = teacher_id


@pytest.mark.asyncio
async def test_detail_student_role_forbidden(client, db):
    _sid, token = await _new_user(db, role="student", name="a1571d")
    resp = await client.get(
        "/api/v1/methodist/students-dashboard/1",
        params={"from": "2026-11-01", "to": "2026-11-16"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_detail_unknown_student_404(client, db):
    _mid, token = await _new_user(db, role="methodist", name="a1571e")
    resp = await client.get(
        "/api/v1/methodist/students-dashboard/99999999",
        params={"from": "2026-11-01", "to": "2026-11-16"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_detail_admin_ok(client, db):
    """admin — тот же полный доступ, что у методиста (гейт require_role)."""
    _admin_id, token = await _new_user(db, role="admin", name="a1571g")
    teacher_id, _ = await _new_user(db, role="teacher", name="a1571g1")
    student_id, _ = await _new_user(db, role="student", name="a1571g2")
    now = datetime.now(UTC)
    await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=now - timedelta(days=1), status="confirmed",
    )
    from_d, to_d = _period_dates(now)
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{student_id}",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["student"]["student_id"] == student_id


@pytest.mark.asyncio
async def test_detail_student_without_activity(client, db):
    """Ученик есть, но активности за период нет: student=None, сводка всё
    равно собирается (ряда дашборда нет — рангов тоже)."""
    _mid, token = await _new_user(db, role="methodist", name="a1571h")
    student_id, _ = await _new_user(db, role="student", name="a1571h1")
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{student_id}",
        params={"from": "2026-11-01", "to": "2026-11-16"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["student"] is None
    assert all(v is None for v in body["ranks"].values())
    assert body["dashboard"]["student_id"] == student_id


@pytest.mark.asyncio
async def test_detail_bad_date_400(client, db):
    _mid, token = await _new_user(db, role="methodist", name="a1571f")
    student_id, _ = await _new_user(db, role="student", name="a1571f1")
    resp = await client.get(
        f"/api/v1/methodist/students-dashboard/{student_id}",
        params={"from": "01.11.2026", "to": "2026-11-16"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 400
