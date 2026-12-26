"""tsk-430/435 (Календарь LMS): панель преподавателя, ad-hoc, reschedule, группы.

Покрывает:
- `GET /teacher/lesson-occurrences`: ownership 403, живой флаг `is_overdue`
  на КАЖДОГО участника (только для `status='scheduled'`, не для
  `confirmed`/будущих).
- `POST /teacher/lesson-occurrences/{id}/attendance`: manual_present/absent
  на конкретного участника, 409 на `rescheduled`.
- `POST /teacher/lesson-occurrences/add-student`: создание ad-hoc + участник,
  403 teacher-mismatch, 422 неверная роль, 409 коллизия (по УЧЕНИКУ, не
  преподавателю — групповая модель tsk-435).
- `GET /lesson-occurrences/available-slots`, `POST .../reschedule`,
  `POST .../ad-hoc`: часы работы школы, коллизии по ученику, перенос
  помечает старое УЧАСТИЕ `rescheduled` и создаёт новый occurrence.
"""
from __future__ import annotations

import random
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from app.models.lesson_occurrence import LessonOccurrence
from app.models.lesson_occurrence_participant import LessonOccurrenceParticipant
from app.models.lesson_slot import LessonSlot
from app.models.lesson_slot_teacher import LessonSlotTeacher
from app.models.operating_hours import OperatingHours
from app.models.users import Users
from app.services.auth.session_service import create_session

MSK = ZoneInfo("Europe/Moscow")


# ============================== Helpers ==============================


async def _create_user(db, *, role: str | None = None, prefix: str = "tsk430") -> int:
    email = f"{prefix}-{random.randint(10**8, 10**10)}@example.com"
    u = Users(email=email, password_hash=None, full_name=f"{prefix}-user", tg_id=None)
    db.add(u)
    await db.flush()
    if role:
        r = await db.execute(text("SELECT id FROM roles WHERE name=:n"), {"n": role})
        row = r.fetchone()
        if row is None:
            await db.execute(
                text("INSERT INTO roles (name) VALUES (:n) ON CONFLICT DO NOTHING"),
                {"n": role},
            )
            r = await db.execute(text("SELECT id FROM roles WHERE name=:n"), {"n": role})
            row = r.fetchone()
        role_id = int(row[0])
        await db.execute(
            text(
                "INSERT INTO user_roles (user_id, role_id) "
                "VALUES (:u, :r) ON CONFLICT DO NOTHING"
            ),
            {"u": u.id, "r": role_id},
        )
    await db.commit()
    return u.id


async def _create_occurrence_with_participant(
    db, *, student_id: int, teacher_id: int, scheduled_at: datetime,
    status: str = "scheduled", duration_minutes: int = 60,
) -> int:
    occ = LessonOccurrence(
        slot_id=None, teacher_id=teacher_id, scheduled_at=scheduled_at,
        duration_minutes=duration_minutes,
    )
    db.add(occ)
    await db.flush()
    db.add(LessonOccurrenceParticipant(occurrence_id=occ.id, student_id=student_id, status=status))
    occ_id = occ.id
    await db.commit()
    return occ_id


async def _set_operating_hours_for_weekday_of(db, day: date, *, start=time(9, 0), end=time(21, 0)) -> None:
    """Ставит operating_hours на weekday конкретной календарной даты (MSK)."""
    row = OperatingHours(
        weekday=day.weekday(), start_time=start, end_time=end, timezone="Europe/Moscow",
    )
    db.add(row)
    await db.commit()


def _next_day_with_operating_hours_seeded() -> date:
    """Ближайший день (>= завтра), для которого удобно ставить operating_hours."""
    return (datetime.now(dt_timezone.utc) + timedelta(days=1)).date()


async def _create_slot_at(
    db, *, teacher_id: int, moment_local: datetime, duration_minutes: int = 60,
) -> int:
    """Активный слот расписания ровно на день недели и время этого момента.

    tsk-587: перенос и запись ученика принимают только времена реальных
    слотов, поэтому тесту мало настроить часы работы школы — нужен слот.
    """
    slot = LessonSlot(
        teacher_id=teacher_id,
        weekday=moment_local.weekday(),
        start_time=moment_local.time(),
        duration_minutes=duration_minutes,
        timezone="Europe/Moscow",
        is_active=True,
    )
    db.add(slot)
    await db.flush()
    db.add(LessonSlotTeacher(slot_id=slot.id, teacher_id=teacher_id, is_active=True))
    slot_id = slot.id
    await db.commit()
    return slot_id


# ============================== Teacher list + is_overdue ==============================


@pytest.mark.asyncio
async def test_teacher_list_403_for_other_teacher(db, client):
    teacher_a = await _create_user(db, role="teacher", prefix="tsk430-teachA")
    teacher_b = await _create_user(db, role="teacher", prefix="tsk430-teachB")
    token_b, _, _ = await create_session(db, user_id=teacher_b)

    resp = await client.get(
        "/api/v1/teacher/lesson-occurrences",
        params={"teacher_id": teacher_a},
        headers={"Authorization": f"Bearer {token_b}"},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_teacher_list_is_overdue_only_for_scheduled_past(db, client):
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    overdue_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) - timedelta(minutes=30),
        status="scheduled",
    )
    confirmed_past_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) - timedelta(minutes=30),
        status="confirmed",
    )
    future_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=2),
        status="scheduled",
    )

    resp = await client.get(
        "/api/v1/teacher/lesson-occurrences",
        params={"teacher_id": teacher_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    by_id = {item["id"]: item["participants"][0]["is_overdue"] for item in resp.json()}
    assert by_id[overdue_id] is True
    assert by_id[confirmed_past_id] is False
    assert by_id[future_id] is False


@pytest.mark.asyncio
async def test_teacher_list_group_occurrence_has_all_participants(db, client):
    student_a = await _create_user(db, role="student", prefix="tsk430-stuA")
    student_b = await _create_user(db, role="student", prefix="tsk430-stuB")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
    )
    db.add(LessonOccurrenceParticipant(occurrence_id=occ_id, student_id=student_b, status="scheduled"))
    await db.commit()

    resp = await client.get(
        "/api/v1/teacher/lesson-occurrences",
        params={"teacher_id": teacher_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    item = next(i for i in resp.json() if i["id"] == occ_id)
    assert {p["student_id"] for p in item["participants"]} == {student_a, student_b}


@pytest.mark.asyncio
async def test_teacher_list_participant_has_full_name(db, client):
    """tsk-757: имя участника приходит вместе с занятием.

    Ученик здесь не связан с преподавателем ни одним курсом — ровно случай
    оператора, где панель показывала «Ученик #id»: имя подставлялось из
    ростера (ученики по курсам преподавателя), а этого ученика там не было.
    """
    student_id = await _create_user(db, role="student", prefix="tsk757-stu")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk757-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
    )

    resp = await client.get(
        "/api/v1/teacher/lesson-occurrences",
        params={"teacher_id": teacher_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    item = next(i for i in resp.json() if i["id"] == occ_id)
    participant = next(p for p in item["participants"] if p["student_id"] == student_id)
    assert participant["full_name"] == "tsk757-stu-user"


@pytest.mark.asyncio
async def test_teacher_list_participant_order_stable_after_attendance_update(db, client):
    """tsk-441: список участников не должен "прыгать" после отметки явки —
    без ORDER BY Postgres не гарантирует порядок строк после UPDATE, и
    учитель кликает по позиции, а не по конкретному человеку."""
    student_a = await _create_user(db, role="student", prefix="tsk441-stuA")
    student_b = await _create_user(db, role="student", prefix="tsk441-stuB")
    student_c = await _create_user(db, role="student", prefix="tsk441-stuC")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk441-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
    )
    db.add(LessonOccurrenceParticipant(occurrence_id=occ_id, student_id=student_b, status="scheduled"))
    db.add(LessonOccurrenceParticipant(occurrence_id=occ_id, student_id=student_c, status="scheduled"))
    await db.commit()

    async def _order() -> list[int]:
        resp = await client.get(
            "/api/v1/teacher/lesson-occurrences",
            params={"teacher_id": teacher_id},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text
        item = next(i for i in resp.json() if i["id"] == occ_id)
        return [p["student_id"] for p in item["participants"]]

    before = await _order()
    assert before == [student_a, student_b, student_c]

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/attendance",
        params={"teacher_id": teacher_id},
        json={"student_id": student_b, "action": "manual_present"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text

    after = await _order()
    assert after == before


# ============================== Teacher manual attendance ==============================


@pytest.mark.asyncio
async def test_teacher_manual_present_confirms(db, client):
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) - timedelta(minutes=15),
        status="scheduled",
    )

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/attendance",
        params={"teacher_id": teacher_id},
        json={"student_id": student_id, "action": "manual_present"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"


@pytest.mark.asyncio
async def test_teacher_manual_absent_overrides_existing_no_show(db, client):
    """Преподаватель может исправить ошибочный no_show вручную (не заблокировано)."""
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) - timedelta(minutes=30),
        status="no_show",
    )

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/attendance",
        params={"teacher_id": teacher_id},
        json={"student_id": student_id, "action": "manual_present"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "confirmed"


@pytest.mark.asyncio
async def test_teacher_attendance_409_when_rescheduled(db, client):
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        status="rescheduled",
    )

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/attendance",
        params={"teacher_id": teacher_id},
        json={"student_id": student_id, "action": "manual_present"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 409, resp.text


@pytest.mark.asyncio
async def test_teacher_attendance_404_for_non_participant(db, client):
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    other_student_id = await _create_user(db, role="student", prefix="tsk430-other")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
    )

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/attendance",
        params={"teacher_id": teacher_id},
        json={"student_id": other_student_id, "action": "manual_present"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 404, resp.text


# ============================== add-student ==============================


@pytest.mark.asyncio
async def test_add_student_creates_ad_hoc_occurrence(db, client):
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token, _, _ = await create_session(db, user_id=teacher_id)

    # tsk-1661: dev-БД школы имеет узкие committed operating_hours (сб 10–12),
    # а ad-hoc теперь проверяется против них — закрываем тестовое время окном.
    scheduled_at = datetime.now(dt_timezone.utc) + timedelta(hours=3)
    await _set_operating_hours_for_weekday_of(db, scheduled_at.date(), start=time(0, 0), end=time(23, 59))

    resp = await client.post(
        "/api/v1/teacher/lesson-occurrences/add-student",
        json={
            "teacher_id": teacher_id,
            "student_id": student_id,
            "scheduled_at": scheduled_at.isoformat(),
            "duration_minutes": 45,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["slot_id"] is None
    assert body["teacher_id"] == teacher_id

    participant_row = (
        await db.execute(
            text(
                "SELECT status FROM lesson_occurrence_participant "
                "WHERE occurrence_id = :oid AND student_id = :sid"
            ),
            {"oid": body["id"], "sid": student_id},
        )
    ).fetchone()
    assert participant_row is not None
    assert participant_row[0] == "scheduled"


@pytest.mark.asyncio
async def test_add_student_403_teacher_mismatch(db, client):
    teacher_a = await _create_user(db, role="teacher", prefix="tsk430-teachA")
    teacher_b = await _create_user(db, role="teacher", prefix="tsk430-teachB")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token_b, _, _ = await create_session(db, user_id=teacher_b)

    resp = await client.post(
        "/api/v1/teacher/lesson-occurrences/add-student",
        json={
            "teacher_id": teacher_a,
            "student_id": student_id,
            "scheduled_at": (datetime.now(dt_timezone.utc) + timedelta(hours=3)).isoformat(),
            "duration_minutes": 45,
        },
        headers={"Authorization": f"Bearer {token_b}"},
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
async def test_add_student_422_wrong_role(db, client):
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    not_a_student = await _create_user(db, prefix="tsk430-plain")
    token, _, _ = await create_session(db, user_id=teacher_id)

    resp = await client.post(
        "/api/v1/teacher/lesson-occurrences/add-student",
        json={
            "teacher_id": teacher_id,
            "student_id": not_a_student,
            "scheduled_at": (datetime.now(dt_timezone.utc) + timedelta(hours=3)).isoformat(),
            "duration_minutes": 45,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_add_student_no_conflict_different_students_same_teacher_time(db, client):
    """Групповая модель (tsk-435): ДРУГОЙ ученик на то же время того же
    преподавателя больше НЕ конфликтует — это и есть группа."""
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_a = await _create_user(db, role="student", prefix="tsk430-studA")
    student_b = await _create_user(db, role="student", prefix="tsk430-studB")
    token, _, _ = await create_session(db, user_id=teacher_id)

    scheduled_at = datetime.now(dt_timezone.utc) + timedelta(hours=5)
    await _set_operating_hours_for_weekday_of(db, scheduled_at.date(), start=time(0, 0), end=time(23, 59))
    await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id, scheduled_at=scheduled_at,
        duration_minutes=60,
    )

    resp = await client.post(
        "/api/v1/teacher/lesson-occurrences/add-student",
        json={
            "teacher_id": teacher_id,
            "student_id": student_b,
            "scheduled_at": (scheduled_at + timedelta(minutes=30)).isoformat(),
            "duration_minutes": 60,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_add_student_409_collision_same_student(db, client):
    """Коллизия теперь по УЧЕНИКУ: тот же ученик не может быть в двух местах одновременно."""
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token, _, _ = await create_session(db, user_id=teacher_id)

    scheduled_at = datetime.now(dt_timezone.utc) + timedelta(hours=5)
    await _set_operating_hours_for_weekday_of(db, scheduled_at.date(), start=time(0, 0), end=time(23, 59))
    await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id, scheduled_at=scheduled_at,
        duration_minutes=60,
    )

    resp = await client.post(
        "/api/v1/teacher/lesson-occurrences/add-student",
        json={
            "teacher_id": teacher_id,
            "student_id": student_id,
            "scheduled_at": (scheduled_at + timedelta(minutes=30)).isoformat(),
            "duration_minutes": 60,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 409, resp.text


# ============================== add-participant to existing occurrence ==============================


@pytest.mark.asyncio
async def test_add_participant_to_existing_occurrence(db, client):
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_a = await _create_user(db, role="student", prefix="tsk430-studA")
    student_b = await _create_user(db, role="student", prefix="tsk430-studB")
    token, _, _ = await create_session(db, user_id=teacher_id)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=2),
    )

    resp = await client.post(
        f"/api/v1/teacher/lesson-occurrences/{occ_id}/participants",
        params={"teacher_id": teacher_id},
        json={"student_id": student_b},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["student_id"] == student_b

    count = (
        await db.execute(
            text("SELECT COUNT(*) FROM lesson_occurrence_participant WHERE occurrence_id = :oid"),
            {"oid": occ_id},
        )
    ).scalar()
    assert count == 2


# ============================== available-slots / reschedule / ad-hoc ==============================


@pytest.mark.asyncio
async def test_available_slots_empty_without_schedule_slots(db, client):
    """tsk-587: часов работы школы мало — без активных слотов предлагать
    нечего (раньше выдавалась получасовая сетка по всему рабочему дню)."""
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
    )

    resp = await client.get(
        "/api/v1/lesson-occurrences/available-slots",
        params={"occurrence_id": occ_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == []


@pytest.mark.asyncio
async def test_available_slots_are_schedule_slot_times_only(db, client):
    """tsk-587, главный регресс: в списке только времена реальных слотов.

    Школа открыта с 09:00 до 21:00, слот один — 11:00. Старая сетка шагом в
    полчаса вернула бы 09:00, 09:30, … 20:00; теперь ровно 11:00.
    """
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)
    slot_local = datetime.combine(target_day, time(11, 0), tzinfo=MSK)
    await _create_slot_at(db, teacher_id=teacher_id, moment_local=slot_local)

    occ_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )

    resp = await client.get(
        "/api/v1/lesson-occurrences/available-slots",
        params={"occurrence_id": occ_id, "limit": 5},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    candidates = resp.json()
    assert len(candidates) > 0
    for item in candidates:
        local = datetime.fromisoformat(item["scheduled_at"]).astimezone(MSK)
        assert local.weekday() == target_day.weekday()
        assert local.time() == time(11, 0), "предложено время, которого нет в расписании"


@pytest.mark.asyncio
async def test_reschedule_creates_new_marks_old_participant_rescheduled(db, client):
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)

    new_local = datetime.combine(target_day, time(11, 0), tzinfo=MSK)
    new_utc = new_local.astimezone(dt_timezone.utc)
    slot_id = await _create_slot_at(db, teacher_id=teacher_id, moment_local=new_local)

    old_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )

    resp = await client.post(
        f"/api/v1/lesson-occurrences/{old_id}/reschedule",
        json={"new_scheduled_at": new_utc.isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    new_occ = resp.json()
    assert new_occ["my_status"] == "scheduled"
    assert new_occ["id"] != old_id
    # tsk-587: занятие принадлежит слоту, а не висит отдельно с slot_id=NULL.
    assert new_occ["slot_id"] == slot_id

    old_row = (
        await db.execute(
            text(
                "SELECT status, rescheduled_to_occurrence_id FROM lesson_occurrence_participant "
                "WHERE occurrence_id = :oid AND student_id = :sid"
            ),
            {"oid": old_id, "sid": student_id},
        )
    ).fetchone()
    assert old_row[0] == "rescheduled"
    assert old_row[1] == new_occ["id"]


@pytest.mark.asyncio
async def test_reschedule_joins_existing_occurrence_at_same_time(db, client):
    """tsk-464: если на выбранное время у того же преподавателя УЖЕ есть
    occurrence — перенос присоединяет ученика к нему, а не создаёт второй
    параллельный occurrence (живой инцидент: ученик перенёс занятие точно
    на время уже идущего группового урока — получил отдельный ad-hoc вместо
    места в существующей группе)."""
    student_a = await _create_user(db, role="student", prefix="tsk464-stuA")
    student_b = await _create_user(db, role="student", prefix="tsk464-stuB")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk464-teach")
    token_a, _, _ = await create_session(db, user_id=student_a)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)

    new_local = datetime.combine(target_day, time(11, 0), tzinfo=MSK)
    new_utc = new_local.astimezone(dt_timezone.utc)
    await _create_slot_at(db, teacher_id=teacher_id, moment_local=new_local)

    old_id = await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )

    # Уже существующий групповой occurrence того же преподавателя ровно на
    # это же время — student_b уже в нём.
    existing_id = await _create_occurrence_with_participant(
        db, student_id=student_b, teacher_id=teacher_id,
        scheduled_at=new_utc, duration_minutes=60,
    )

    resp = await client.post(
        f"/api/v1/lesson-occurrences/{old_id}/reschedule",
        json={"new_scheduled_at": new_utc.isoformat()},
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert resp.status_code == 201, resp.text
    new_occ = resp.json()
    assert new_occ["id"] == existing_id, "должен присоединиться к существующему occurrence, не создать новый"

    total_occurrences = (
        await db.execute(
            text(
                "SELECT COUNT(*) FROM lesson_occurrence WHERE teacher_id = :tid "
                "AND scheduled_at = :at"
            ),
            {"tid": teacher_id, "at": new_utc},
        )
    ).scalar()
    assert total_occurrences == 1, "не должно появиться второго occurrence на то же время"

    b_status = (
        await db.execute(
            text(
                "SELECT status FROM lesson_occurrence_participant "
                "WHERE occurrence_id = :oid AND student_id = :sid"
            ),
            {"oid": existing_id, "sid": student_b},
        )
    ).scalar()
    assert b_status == "scheduled", "участник существующего occurrence не должен быть затронут"

    old_row = (
        await db.execute(
            text(
                "SELECT status, rescheduled_to_occurrence_id FROM lesson_occurrence_participant "
                "WHERE occurrence_id = :oid AND student_id = :sid"
            ),
            {"oid": old_id, "sid": student_a},
        )
    ).fetchone()
    assert old_row[0] == "rescheduled"
    assert old_row[1] == existing_id


@pytest.mark.asyncio
async def test_reschedule_does_not_affect_other_group_participants(db, client):
    student_a = await _create_user(db, role="student", prefix="tsk430-stuA")
    student_b = await _create_user(db, role="student", prefix="tsk430-stuB")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token_a, _, _ = await create_session(db, user_id=student_a)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)

    new_local = datetime.combine(target_day, time(11, 0), tzinfo=MSK)
    await _create_slot_at(db, teacher_id=teacher_id, moment_local=new_local)

    old_id = await _create_occurrence_with_participant(
        db, student_id=student_a, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )
    db.add(LessonOccurrenceParticipant(occurrence_id=old_id, student_id=student_b, status="scheduled"))
    await db.commit()

    resp = await client.post(
        f"/api/v1/lesson-occurrences/{old_id}/reschedule",
        json={"new_scheduled_at": new_local.astimezone(dt_timezone.utc).isoformat()},
        headers={"Authorization": f"Bearer {token_a}"},
    )
    assert resp.status_code == 201, resp.text

    b_status = (
        await db.execute(
            text(
                "SELECT status FROM lesson_occurrence_participant "
                "WHERE occurrence_id = :oid AND student_id = :sid"
            ),
            {"oid": old_id, "sid": student_b},
        )
    ).scalar()
    assert b_status == "scheduled", "Перенос участника A не должен трогать участника B"


@pytest.mark.asyncio
async def test_reschedule_422_without_active_slot_even_inside_operating_hours(db, client):
    """Часы работы школы одни (09:00-21:00, слота нет вовсе) — перенос всё
    равно отклоняется, но теперь по единственной причине: нет активного
    слота на это время. Раньше (до tsk-967) 422 наступал уже на проверке
    часов работы, до проверки слота — тест исторически проходил по обеим
    причинам сразу и не различал их."""
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day, start=time(9, 0), end=time(21, 0))

    old_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )

    # 23:00 MSK — вне часов работы 09:00-21:00, и слота на это время тоже нет.
    new_local = datetime.combine(target_day, time(23, 0), tzinfo=MSK)
    resp = await client.post(
        f"/api/v1/lesson-occurrences/{old_id}/reschedule",
        json={"new_scheduled_at": new_local.astimezone(dt_timezone.utc).isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_reschedule_accepted_outside_operating_hours_when_slot_is_active(db, client):
    """tsk-967 (Кожемякин), «с расходящимися часами»: `operating_hours`
    настроены (09:00-21:00), но активный слот стоит В 23:00 — ВНЕ этого
    окна. Перенос всё равно принимается: решающий факт — активный слот,
    часы работы школы больше не барьер."""
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day, start=time(9, 0), end=time(21, 0))

    new_local = datetime.combine(target_day, time(23, 0), tzinfo=MSK)
    slot_id = await _create_slot_at(db, teacher_id=teacher_id, moment_local=new_local)

    old_id = await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id,
        scheduled_at=datetime.now(dt_timezone.utc) + timedelta(hours=1),
        duration_minutes=60,
    )

    resp = await client.post(
        f"/api/v1/lesson-occurrences/{old_id}/reschedule",
        json={"new_scheduled_at": new_local.astimezone(dt_timezone.utc).isoformat()},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["slot_id"] == slot_id


@pytest.mark.asyncio
async def test_ad_hoc_creates_occurrence_at_schedule_slot(db, client):
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)
    scheduled_local = datetime.combine(target_day, time(12, 0), tzinfo=MSK)
    slot_id = await _create_slot_at(db, teacher_id=teacher_id, moment_local=scheduled_local)

    resp = await client.post(
        "/api/v1/lesson-occurrences/ad-hoc",
        json={
            "teacher_id": teacher_id,
            "scheduled_at": scheduled_local.astimezone(dt_timezone.utc).isoformat(),
            "duration_minutes": 60,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["my_status"] == "scheduled"
    assert body["teacher_id"] == teacher_id
    # tsk-587: запись идёт в занятие слота, а не в отдельное с slot_id=NULL.
    assert body["slot_id"] == slot_id


@pytest.mark.asyncio
async def test_ad_hoc_422_time_without_schedule_slot(db, client):
    """tsk-587: ученик не может протолкнуть время, которого нет в списке."""
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token, _, _ = await create_session(db, user_id=student_id)

    target_day = _next_day_with_operating_hours_seeded()
    await _set_operating_hours_for_weekday_of(db, target_day)
    # Слот есть, но в другое время — школа открыта, занятия в 17:00 нет.
    await _create_slot_at(
        db, teacher_id=teacher_id,
        moment_local=datetime.combine(target_day, time(12, 0), tzinfo=MSK),
    )
    off_grid_local = datetime.combine(target_day, time(17, 0), tzinfo=MSK)

    resp = await client.post(
        "/api/v1/lesson-occurrences/ad-hoc",
        json={
            "teacher_id": teacher_id,
            "scheduled_at": off_grid_local.astimezone(dt_timezone.utc).isoformat(),
            "duration_minutes": 60,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_ad_hoc_409_collision(db, client):
    teacher_id = await _create_user(db, role="teacher", prefix="tsk430-teach")
    student_id = await _create_user(db, role="student", prefix="tsk430-stud")
    token, _, _ = await create_session(db, user_id=student_id)

    # Секунды обнулены: слот хранит время начала, и сверка идёт точная.
    scheduled_at = (datetime.now(dt_timezone.utc) + timedelta(hours=2)).replace(
        second=0, microsecond=0,
    )
    await _create_occurrence_with_participant(
        db, student_id=student_id, teacher_id=teacher_id, scheduled_at=scheduled_at,
        duration_minutes=60,
    )

    # Слот на пересекающееся время есть — значит отказ будет именно из-за
    # занятости ученика (409), а не из-за отсутствия слота (422).
    busy_local = (scheduled_at + timedelta(minutes=15)).astimezone(MSK)
    await _create_slot_at(
        db, teacher_id=teacher_id, moment_local=busy_local, duration_minutes=30,
    )

    resp = await client.post(
        "/api/v1/lesson-occurrences/ad-hoc",
        json={
            "teacher_id": teacher_id,
            "scheduled_at": (scheduled_at + timedelta(minutes=15)).isoformat(),
            "duration_minutes": 30,
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 409, resp.text
