"""tsk-1646: рекомендованное ДЗ для отстающих.

Живые кейсы из диагноза (docs/qa/2026-12-21-skip-and-homework-diagnosis.md):

  * 4508: нагон за пропуски занятий поднял норматив до цели (90 = 90) при
    факте 60 — старое условие «target > minutes» гасило ярус совсем.
  * 4675: разрыв 22 мин при доле окна 0.2 давал бюджет ≈ 4 мин, порог 10
    отбрасывал ярус.
  * 4610: короткое окно (ноль свободных вечеров) — яруса by design нет
    (tsk-1165), фикс это не меняет.

Фикс: разрыв яруса — между плановым нормативом и фактом; порог
`_EXTRA_TIER_MIN_MINUTES` — только для идущих в срок, отстающим (факт ниже
цели — тот же критерий, что «on_track» в расчёте нормы, — или просроченная
выдача) хватает бюджета в одну минуту.

План (`VolumePlan`) подменяется через monkeypatch: кейсы диагноза — это
состояния плана, и так тест читает ровно условие фикса, а не пересборку
телеметрии. Состав выдачи собирается по реальной базе.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import homework_service, homework_volume_service
from app.services.homework_volume_service import VolumePlan
from tests.test_homework_minutes_tsk867 import (
    _calibrate,
    _cleanup,
    _course,
    _difficulty,
    _enroll,
    _student,
    _tasks,
    _unique_type,
)

UTC = timezone.utc


def _plan(
    *,
    minutes: int,
    target: int,
    fact_minutes: float,
) -> VolumePlan:
    """План в состоянии конкретного живого кейса; остальное — нейтрально."""
    return VolumePlan(
        grade=11,
        grade_assumed=False,
        exam_date=date(2027, 5, 25),
        weeks_to_exam=24.0,
        remaining_items=400,
        target_per_week=30,
        program_kind="ege",
        program_deadline=date(2027, 5, 25),
        program_tasks_remaining=400,
        fact_per_week=10.0,
        correct_ratio=None,
        quality_penalty_applied=False,
        volume_per_week=10,
        weeks_of_program_left=40,
        needs_more_program=False,
        exam_sprint=False,
        target_unreachable=False,
        missed_lessons=0,
        catch_up_factor=1.0,
        pace_gap=0,
        effort_measured=True,
        minutes_per_week=minutes,
        target_minutes_per_week=target,
        fact_minutes_per_week=fact_minutes,
        remaining_minutes=4000,
        missed_unpaid=0,
        catch_up_minutes=0,
    )


async def _behind_fixture(db, name: str):
    """Курс с измеренным весом и ученик; план подменяется кейсом через patch."""
    donor = await _student(db, f"donor-{name}")
    student = await _student(db, name)
    course, donor_course = await _course(db), await _course(db)
    difficulty = await _difficulty(db)
    task_type = _unique_type()
    probe = (await _tasks(
        db, course_id=donor_course, task_type=task_type, count=1,
        difficulty_id=difficulty,
    ))[0]
    await _calibrate(db, donor_id=donor, task_id=probe, course_id=donor_course,
                     seconds=180)
    await _tasks(db, course_id=course, task_type=task_type, count=40,
                 difficulty_id=difficulty)
    await _enroll(db, student_id=student, course_id=course)
    return student, course, donor_course, donor


@pytest.mark.asyncio
async def test_catch_up_eaten_gap_still_gets_extra(db, monkeypatch):
    """Кейс 4508: «90 = 90 при факте 60» — ярус обязан появиться."""
    student, course, donor_course, donor = await _behind_fixture(db,
        "tsk1646-4508"
    )
    try:
        monkeypatch.setattr(homework_volume_service, "compute", _fake_4508)
        now = datetime.now(UTC)
        hw = await homework_service.issue(
            db, student_id=student, due_at=now + timedelta(days=7),
            source="auto", now=now,
        )
        await db.commit()
        assert hw["extra_total"] > 0, (
            f"норматив догнал цель нагоном, а факт ниже — яруса нет: "
            f"{hw['volume_details']}"
        )
        assert hw["volume_details"]["extra_minutes_budget"] is not None
        tiers = [i["tier"] for i in hw["items"]]
        first_extra = tiers.index("extra")
        assert all(t == "required" for t in tiers[:first_extra])
    finally:
        await _cleanup(db, user_ids=[student, donor], course_ids=[course, donor_course])


@pytest.mark.asyncio
async def test_short_window_small_budget_still_gets_extra(db, monkeypatch):
    """Кейс 4675: бюджет яруса 4–7 мин (< 10) у отстающего — ярус остаётся."""
    student, course, donor_course, donor = await _behind_fixture(db,
        "tsk1646-4675"
    )
    try:
        monkeypatch.setattr(homework_volume_service, "compute", _fake_4675)
        now = datetime.now(UTC)
        hw = await homework_service.issue(
            db, student_id=student, due_at=now + timedelta(days=2),
            source="auto", now=now,
        )
        await db.commit()
        assert hw["extra_total"] > 0, (
            f"короткое окно не должно добивать рекомендацию отстающего: "
            f"{hw['volume_details']}"
        )
        assert 1 <= hw["volume_details"]["extra_minutes_budget"] < 10
    finally:
        await _cleanup(db, user_ids=[student, donor], course_ids=[course, donor_course])


@pytest.mark.asyncio
async def test_short_window_without_free_evening_stays_theory_only(db, monkeypatch):
    """Кейс 4610: окно без свободных вечеров — яруса by design нет (tsk-1165)."""
    student, course, donor_course, donor = await _behind_fixture(db,
        "tsk1646-4610"
    )
    try:
        monkeypatch.setattr(homework_volume_service, "compute", _fake_4675)
        now = datetime.now(UTC)
        hw = await homework_service.issue(
            db, student_id=student, due_at=now + timedelta(days=1),
            source="auto", now=now,
        )
        await db.commit()
        assert hw["extra_total"] == 0, (
            f"short_window: желательного яруса нет по дизайну tsk-1165"
        )
        assert hw["volume_details"]["short_window"] is True
    finally:
        await _cleanup(db, user_ids=[student, donor], course_ids=[course, donor_course])


@pytest.mark.asyncio
async def test_on_track_student_still_has_no_extra(db, monkeypatch):
    """Идущий в срок (факт выше нормы) — без яруса, как и раньше."""
    student, course, donor_course, donor = await _behind_fixture(db,
        "tsk1646-ontrack"
    )
    try:
        monkeypatch.setattr(homework_volume_service, "compute", _fake_ontrack)
        now = datetime.now(UTC)
        hw = await homework_service.issue(
            db, student_id=student, due_at=now + timedelta(days=7),
            source="auto", now=now,
        )
        await db.commit()
        assert hw["extra_total"] == 0
        assert all(i["tier"] == "required" for i in hw["items"])
    finally:
        await _cleanup(db, user_ids=[student, donor], course_ids=[course, donor_course])


@pytest.mark.asyncio
async def test_overdue_assignment_lowers_extra_threshold(db, monkeypatch):
    """Не отстаёт по факту, но выдача просрочена — порог яруса снижается.

    Норматив выше цели (нагон за пропуски), факт между целью и нормативом:
    без критерия просрочки бюджет 5 мин ушёл бы под порог 10.
    """
    student, course, donor_course, donor = await _behind_fixture(db,
        "tsk1646-overdue"
    )
    try:
        monkeypatch.setattr(homework_volume_service, "compute", _fake_overdue)
        now = datetime.now(UTC)
        # Первая выдача, которую ученик не сделал и просрочил.
        await homework_service.issue(
            db, student_id=student, due_at=now + timedelta(days=1),
            source="auto", now=now,
        )
        later = now + timedelta(days=2)
        hw = await homework_service.issue(
            db, student_id=student, due_at=later + timedelta(days=7),
            source="auto", now=later,
        )
        await db.commit()
        assert hw["extra_total"] > 0, (
            f"просроченная выдача не снизила порог яруса: {hw['volume_details']}"
        )
    finally:
        await _cleanup(db, user_ids=[student, donor], course_ids=[course, donor_course])


_PLAN_4508 = _plan(minutes=90, target=90, fact_minutes=60.0)
_PLAN_4675 = _plan(minutes=40, target=90, fact_minutes=0.0)
_PLAN_ONTRACK = _plan(minutes=90, target=90, fact_minutes=95.0)
# Нагон поднял норматив выше цели; факт между целью и нормативом.
_PLAN_OVERDUE = _plan(minutes=100, target=90, fact_minutes=95.0)


async def _fake_4508(db, *, student_id, now=None):
    return _PLAN_4508


async def _fake_4675(db, *, student_id, now=None):
    return _PLAN_4675


async def _fake_ontrack(db, *, student_id, now=None):
    return _PLAN_ONTRACK


async def _fake_overdue(db, *, student_id, now=None):
    return _PLAN_OVERDUE
