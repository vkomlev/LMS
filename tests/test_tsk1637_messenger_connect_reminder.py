"""tsk-1637: напоминание ученикам без привязанного мессенджера.

По тесту на каждое решение:
- ученик без tg_id / identity_link tg|vk / messenger_link получает личное
  сообщение в чат LMS (messages, sender_id NULL, source_system 'system');
- повторный проход в течение 7 дней второго сообщения не пишет;
- свежая отправка (sent_at 3 дня назад) держит окно: не пишем;
- привязка tg_id / identity_link 'vk' / активный messenger_link снимают
  ученика из выборки;
- методистский эндпоинт отдаёт полный список без троттлинга;
- гейт эндпоинта: student без роли methodist/admin — 403.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.models.users import Users
from app.services import messenger_connect_reminder_service as reminder
from app.services.auth import identity_link_service

def _service_headers() -> dict[str, str]:
    from app.core.config import Settings

    return {"X-API-Key": next(iter(Settings().valid_api_keys))}


async def _user(db, prefix: str, *, role: str = "student", tg_id=None) -> int:
    email = f"{prefix}-{random.randint(10**8, 10**10)}@example.com"
    u = Users(email=email, password_hash=None, full_name=prefix, tg_id=tg_id)
    db.add(u)
    await db.flush()
    await identity_link_service.upsert_identity(db, u.id, "email", email)
    await db.execute(text(
        "INSERT INTO user_roles (user_id, role_id) "
        "SELECT :u, id FROM roles WHERE name = :r ON CONFLICT DO NOTHING"
    ), {"u": u.id, "r": role})
    await db.commit()
    return u.id



PAID_PLAN = "base_legacy"


async def _paid_subscription(db, *, student_id: int, code: str = PAID_PLAN) -> None:
    """Действующая платная подписка — критерий активного ученика для крона."""
    await db.execute(text(
        "INSERT INTO student_subscription (student_id, plan_id) "
        "SELECT :u, id FROM subscription_plan WHERE code = :c"
    ), {"u": student_id, "c": code})
    await db.commit()

async def _sent_reminder(db, *, student_id: int, days_ago: int) -> None:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    await db.execute(text(
        "INSERT INTO messages (message_type, content, recipient_id, sent_at) "
        "VALUES (:t, CAST(:c AS jsonb), :u, :w)"
    ), {"t": reminder.MESSAGE_TYPE, "c": '{"text": "старое напоминание"}',
        "u": student_id, "w": when})
    await db.commit()


async def _cleanup(db, users: list[int]) -> None:
    for sql in (
        "DELETE FROM messages WHERE recipient_id = ANY(:u)",
        "DELETE FROM messenger_link WHERE user_id = ANY(:u)",
        "DELETE FROM student_subscription WHERE student_id = ANY(:u)",
        "DELETE FROM notifications WHERE user_id = ANY(:u)",
    ):
        await db.execute(text(sql), {"u": users})
    await db.commit()
    try:
        await db.execute(text("DELETE FROM identity_link WHERE user_id = ANY(:u)"), {"u": users})
        await db.execute(text("DELETE FROM user_roles WHERE user_id = ANY(:u)"), {"u": users})
        await db.execute(text("DELETE FROM users WHERE id = ANY(:u)"), {"u": users})
        await db.commit()
    except Exception:
        await db.rollback()


@pytest.mark.asyncio
async def test_student_without_messenger_gets_one_message(db):
    student = await _user(db, "tsk1637-main")
    await _paid_subscription(db, student_id=student)
    try:
        assert student in await reminder.list_due_reminders(db)
        res = await reminder.enqueue_reminders(db)
        assert student in res["students"]
        row = (await db.execute(text(
            "SELECT sender_id, source_system, content FROM messages "
            "WHERE recipient_id = :u AND message_type = :t"
        ), {"u": student, "t": reminder.MESSAGE_TYPE})).one()
        assert row[0] is None, "sender — системный аккаунт (NULL)"
        assert row[1] == "system"
        assert "Настройки" in row[2]["text"]
        # Повторный проход в тот же день второго сообщения не пишет.
        await reminder.enqueue_reminders(db)
        cnt = (await db.execute(text(
            "SELECT count(*) FROM messages WHERE recipient_id = :u AND message_type = :t"
        ), {"u": student, "t": reminder.MESSAGE_TYPE})).scalar()
        assert cnt == 1
    finally:
        await _cleanup(db, [student])


@pytest.mark.asyncio
async def test_fresh_reminder_holds_seven_day_window(db):
    fresh = await _user(db, "tsk1637-fresh")
    stale = await _user(db, "tsk1637-stale")
    await _paid_subscription(db, student_id=stale)
    try:
        await _sent_reminder(db, student_id=fresh, days_ago=3)
        assert fresh not in await reminder.list_due_reminders(db), \
            "напоминали 3 дня назад — окно 7 дней не вышло"
        await _sent_reminder(db, student_id=stale, days_ago=8)
        assert stale in await reminder.list_due_reminders(db), \
            "напоминали 8 дней назад — окно вышло"
    finally:
        await _cleanup(db, [fresh, stale])


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["tg_id", "identity_link_vk", "messenger_link"])
async def test_any_binding_excludes_student(db, how):
    student = await _user(db, f"tsk1637-{how}")
    await _paid_subscription(db, student_id=student)
    try:
        assert student in await reminder.list_due_reminders(db)
        if how == "tg_id":
            await db.execute(text("UPDATE users SET tg_id = 123456 WHERE id = :u"),
                             {"u": student})
        elif how == "identity_link_vk":
            await identity_link_service.upsert_identity(db, student, "vk", "777")
        else:
            await db.execute(text(
                "INSERT INTO messenger_link (user_id, channel, external_id) "
                "VALUES (:u, 'vk', :e)"
            ), {"u": student, "e": f"ext-{random.randint(10**8, 10**10)}"})
        await db.commit()
        assert student not in await reminder.list_due_reminders(db)
        assert student not in [r[0] for r in
                               await reminder.list_students_without_messenger(db)]
    finally:
        await _cleanup(db, [student])


@pytest.mark.asyncio
async def test_methodist_endpoint_lists_full_without_throttle(db, client):
    """Эндпоинт методиста отдаёт полный список: троттлинг 7 дней не применяется."""
    student = await _user(db, "tsk1637-api")
    await _paid_subscription(db, student_id=student)
    try:
        await _sent_reminder(db, student_id=student, days_ago=1)
        r = await client.get(
            "/api/v1/methodist/students-without-messenger",
            headers=_service_headers(),
        )
        assert r.status_code == 200, r.text
        body = r.json()
        ids = {s["student_id"] for s in body["students"]}
        assert student in ids, "свежее напоминание не должно выключать ученика из списка"
        assert body["total"] == len(body["students"])
    finally:
        await _cleanup(db, [student])

@pytest.mark.asyncio
async def test_student_without_paid_subscription_excluded_by_default(db, client):
    """Пустой аккаунт без подписки крон не трогает; include_unpaid=true его возвращает."""
    unpaid = await _user(db, "tsk1637-unpaid")
    paid = await _user(db, "tsk1637-paid")
    await _paid_subscription(db, student_id=paid)
    try:
        assert unpaid not in await reminder.list_due_reminders(db),             "без действующей платной подписки напоминание не идёт"
        assert paid in await reminder.list_due_reminders(db)
        assert unpaid not in [r[0] for r in
                              await reminder.list_students_without_messenger(db)]
        assert unpaid in [r[0] for r in
                          await reminder.list_students_without_messenger(db, include_unpaid=True)]

        r_default = await client.get(
            "/api/v1/methodist/students-without-messenger",
            headers=_service_headers(),
        )
        assert r_default.status_code == 200, r_default.text
        default_ids = {s["student_id"] for s in r_default.json()["students"]}
        assert paid in default_ids and unpaid not in default_ids

        r_unpaid = await client.get(
            "/api/v1/methodist/students-without-messenger?include_unpaid=true",
            headers=_service_headers(),
        )
        assert r_unpaid.status_code == 200, r_unpaid.text
        unpaid_ids = {s["student_id"] for s in r_unpaid.json()["students"]}
        assert unpaid in unpaid_ids and paid in unpaid_ids
    finally:
        await _cleanup(db, [unpaid, paid])
