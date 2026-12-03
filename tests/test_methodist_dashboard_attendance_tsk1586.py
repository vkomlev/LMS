"""tsk-1586: посещаемость методистского дашборда — нормативная модель
tsk-556/916, а не статусная tsk-1533.

Регрессия расхождения «донат vs список»: у Четверенко (id 4543) список
показывал 11% (1/9 по статусам), а донат — 67% (6/9): погашенный no_show
(работал в окне своего часа) и перенос статусная модель считала пропусками.
Теперь список и ранг считаются тем же нормативом, что и донат
(student_dashboard_service._load_attendance), батчем через
attendance_service.weekly.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone

import pytest
from sqlalchemy import text

from app.services import methodist_students_dashboard_service as svc
from app.services import student_dashboard_service
from tests.test_teacher_lesson_summary_tsk022_410 import (
    _create_occurrence_with_participant,
    _new_course,
    _new_task,
    _new_user,
)

UTC = timezone.utc
MSK = timezone(timedelta(hours=3))


def _last_full_week(now: datetime) -> tuple[str, str, datetime, datetime]:
    """Прошлая полная календарная неделя (пн–вс) по МСК: целиком в прошлом,
    ровно одна календарная неделя — норматив и weekly считаются по ней."""
    today = now.astimezone(MSK).date()
    monday = today - timedelta(days=today.weekday() + 7)
    sunday = monday + timedelta(days=6)
    from_dt = datetime.combine(monday, time.min, tzinfo=MSK)
    to_dt = datetime.combine(sunday, time.min, tzinfo=MSK) + timedelta(days=1)
    return monday.isoformat(), sunday.isoformat(), from_dt, to_dt


async def _lesson_at(
    db, *, student_id: int, teacher_id: int, monday: datetime,
    weekday: int, status: str,
) -> int:
    at = monday + timedelta(days=weekday) + timedelta(hours=12)
    return await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=at, status=status,
    )


async def _insert_real_result(
    db, *, student_id: int, task_id: int, course_id: int, at: datetime,
) -> None:
    """Сдача с source_system='spw_web' — «настоящая» работа ученика
    (real_student_results_filter), засчитывается как присутствие на часе."""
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
            "VALUES (:u, :t, :a, 10, 10, true, :ts, :ts, 0, :ts, 'spw_web')"
        ),
        {"u": student_id, "t": task_id, "a": attempt_id, "ts": at},
    )
    await db.commit()


async def _attach_weekly_slot(
    db, *, student_id: int, teacher_id: int, weekday: int,
) -> None:
    """Активный слот 1 раз в неделю — план недели для attendance_service."""
    slot_id = (
        await db.execute(
            text(
                "INSERT INTO lesson_slot (teacher_id, weekday, start_time, duration_minutes) "
                "VALUES (:t, :w, '12:00', 60) RETURNING id"
            ),
            {"t": teacher_id, "w": weekday},
        )
    ).scalar()
    await db.execute(
        text(
            "INSERT INTO lesson_slot_student (slot_id, student_id, is_active) "
            "VALUES (:s, :u, true)"
        ),
        {"s": slot_id, "u": student_id},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_normative_attendance_paid_no_show_matches_donut(db):
    """E2E-регрессия tsk-1586: no_show + перенос + компенсация.

    Неделя ученика: 2 явки, no_show с работой в окне часа (погашен),
    no_show без работы (тоже погашен — неделя по плану перевыполнена:
    слот 1/нед, отработано 3 часа), перенос (в норматив не входит).
    Статусная модель дала бы 2/4 = 0.5; норматив — 4/4 = 1.0, и это
    обязано совпасть с донатом (_load_attendance) до четвёртого знака.
    """
    teacher_id, _ = await _new_user(db, role="teacher", name="a1586a")
    student_id, _ = await _new_user(db, role="student", name="a1586a")
    now = datetime.now(UTC)
    from_d, to_d, from_dt, to_dt = _last_full_week(now)
    monday = from_dt

    await _attach_weekly_slot(
        db, student_id=student_id, teacher_id=teacher_id, weekday=2,
    )
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=0, status="confirmed")
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=1, status="confirmed")
    wed_id = await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                              monday=monday, weekday=2, status="no_show")
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=3, status="no_show")
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=4, status="rescheduled")

    # Компенсация среды: ученик работал в окне своего часа (12:05–12:25 МСК),
    # преподаватель явку не отметил. >= LESSON_PRESENCE_MIN_ITEMS сдач.
    course_id = await _new_course(db, "tsk1586 компенсация")
    wed_noon = monday + timedelta(days=2, hours=12, minutes=5)
    for i in range(3):
        task_id = await _new_task(db, course_id=course_id, uid=f"a1586a{i}")
        await _insert_real_result(
            db, student_id=student_id, task_id=task_id, course_id=course_id,
            at=wed_noon + timedelta(minutes=10 * i),
        )
    _ = wed_id

    data = await svc.get_students_dashboard(db, from_date=from_d, to_date=to_d)
    row = next(r for r in data["students"] if r["student_id"] == student_id)
    assert row["attendance"]["planned"] == 4  # перенос не входит в норматив
    assert row["attendance"]["attended"] == 4  # оба no_show погашены
    assert row["attendance"]["live_attended"] == 2  # живая явка — только отметки
    assert row["attendance"]["rate"] == 1.0

    # Донат того же периода — тот же норматив: расхождение недопустимо.
    donut = await student_dashboard_service._load_attendance(
        db, student_id=student_id,
        period_from=from_dt, period_to=to_dt - timedelta(microseconds=1),
        now=now, include_norm_diagnostics=False,
    )
    assert donut["planned"] == row["attendance"]["planned"]
    assert donut["attended"] == row["attendance"]["attended"]
    assert donut["live_attended"] == row["attendance"]["live_attended"]


@pytest.mark.asyncio
async def test_normative_attendance_unpaid_no_show_lowers_rate(db):
    """Маппинг норматив→процент без компенсации: no_show не погашен (неделя
    не отработана), перенос не в счёт: 1/2 = 0.5, и снова ровно как донат."""
    teacher_id, _ = await _new_user(db, role="teacher", name="a1586b")
    student_id, _ = await _new_user(db, role="student", name="a1586b")
    now = datetime.now(UTC)
    from_d, to_d, from_dt, to_dt = _last_full_week(now)
    monday = from_dt

    # Два слота в неделю — план 2, отработан 1: пропуск не погашен.
    await _attach_weekly_slot(db, student_id=student_id, teacher_id=teacher_id, weekday=0)
    await _attach_weekly_slot(db, student_id=student_id, teacher_id=teacher_id, weekday=1)
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=0, status="confirmed")
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=1, status="no_show")
    await _lesson_at(db, student_id=student_id, teacher_id=teacher_id,
                     monday=monday, weekday=2, status="rescheduled")

    data = await svc.get_students_dashboard(db, from_date=from_d, to_date=to_d)
    row = next(r for r in data["students"] if r["student_id"] == student_id)
    assert row["attendance"]["planned"] == 2
    assert row["attendance"]["attended"] == 1
    assert row["attendance"]["live_attended"] == 1  # компенсаций нет — пометки нет
    assert row["attendance"]["rate"] == 0.5

    donut = await student_dashboard_service._load_attendance(
        db, student_id=student_id,
        period_from=from_dt, period_to=to_dt - timedelta(microseconds=1),
        now=now, include_norm_diagnostics=False,
    )
    assert donut["planned"] == row["attendance"]["planned"]
    assert donut["attended"] == row["attendance"]["attended"]
    assert donut["live_attended"] == row["attendance"]["live_attended"]


@pytest.mark.asyncio
async def test_rank_uses_normative_attendance(db):
    """Ранг «Место среди учеников» пересчитывается по нормативному rate:
    ученик с погашенным no_show (норматив 1.0) ранжируется выше ученика
    с непогашенным (0.5), хотя по статусной модели оба были 0.5."""
    teacher_id, _ = await _new_user(db, role="teacher", name="a1586c")
    s_paid, _ = await _new_user(db, role="student", name="a1586c1")
    s_unpaid, _ = await _new_user(db, role="student", name="a1586c2")
    now = datetime.now(UTC)
    from_d, to_d, _, _ = _last_full_week(now)
    monday = datetime.strptime(from_d, "%Y-%m-%d").date()
    monday_dt = datetime.combine(monday, time.min, tzinfo=MSK)

    await _attach_weekly_slot(db, student_id=s_paid, teacher_id=teacher_id, weekday=1)
    await _lesson_at(db, student_id=s_paid, teacher_id=teacher_id,
                     monday=monday_dt, weekday=0, status="confirmed")
    await _lesson_at(db, student_id=s_paid, teacher_id=teacher_id,
                     monday=monday_dt, weekday=1, status="no_show")

    await _attach_weekly_slot(db, student_id=s_unpaid, teacher_id=teacher_id, weekday=0)
    await _attach_weekly_slot(db, student_id=s_unpaid, teacher_id=teacher_id, weekday=1)
    await _lesson_at(db, student_id=s_unpaid, teacher_id=teacher_id,
                     monday=monday_dt, weekday=0, status="confirmed")
    await _lesson_at(db, student_id=s_unpaid, teacher_id=teacher_id,
                     monday=monday_dt, weekday=1, status="no_show")

    data = await svc.get_students_dashboard(db, from_date=from_d, to_date=to_d)
    rows = {r["student_id"]: r for r in data["students"]}
    assert rows[s_paid]["attendance"]["rate"] == 1.0
    assert rows[s_unpaid]["attendance"]["rate"] == 0.5

    ranks_paid = svc.compute_ranks(data["students"], data["group_average"], s_paid)
    ranks_unpaid = svc.compute_ranks(data["students"], data["group_average"], s_unpaid)
    assert ranks_paid["attendance"]["rank"] < ranks_unpaid["attendance"]["rank"]
