"""tsk-1588: общий список-дашборд открыт роли teacher — «только свои».

Кабинет преподавателя в SPW показывает этот дашборд как «Дашборд» (пункт меню).
ACL: чистая роль teacher видит только учеников из student_teacher_links
(и среднее по своей группе); student_id вне списка — 403 с общим текстом,
как у детального экрана. methodist/admin по-прежнему видят всю когорту.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.services import methodist_students_dashboard_service as svc
from tests.test_methodist_students_dashboard_tsk1516 import (
    _period_dates,
    backfill_readiness_cache,
)
from tests.test_methodist_students_dashboard_tsk1535 import (
    _active_student_with_solved_task,
)
from tests.test_teacher_lesson_summary_tsk022_410 import _new_user

UTC = timezone.utc


@pytest_asyncio.fixture(autouse=True)
async def _backfill_readiness(db):
    """Закрыть кэшем вердиктов программных учеников dev-БД (tsk-1661).

    Без строки кэша сервис отдаёт program с kind=None, а схема ответа требует
    Literal — ответ не собирается. См. backfill_readiness_cache.
    """
    await backfill_readiness_cache(db)


async def _link(db, *, student_id: int, teacher_id: int) -> None:
    await db.execute(
        text(
            "INSERT INTO student_teacher_links (student_id, teacher_id) "
            "VALUES (:s, :t) ON CONFLICT DO NOTHING"
        ),
        {"s": student_id, "t": teacher_id},
    )
    await db.commit()


@pytest.mark.asyncio
async def test_service_allowed_ids_filters_cohort(db):
    """allowed_student_ids: когорта — только разрешённые, остальные выпали."""
    own_id = await _active_student_with_solved_task(db, tag="a1588own")
    other_id = await _active_student_with_solved_task(db, tag="a1588other")

    from_d, to_d = _period_dates(datetime.now(UTC))
    data = await svc.get_students_dashboard(
        db, from_date=from_d, to_date=to_d,
        allowed_student_ids={own_id},
    )
    ids = {r["student_id"] for r in data["students"]}
    assert own_id in ids
    assert other_id not in ids


@pytest.mark.asyncio
async def test_service_allowed_ids_group_average_over_own_only(db):
    """Среднее по группе при ACL — то же, что у когорты из одного разрешённого
    ученика (точное свойство: среднее по своим, а не по всей школе)."""
    own_id = await _active_student_with_solved_task(db, tag="a1588ownavg")
    await _active_student_with_solved_task(db, tag="a1588otheravg")

    from_d, to_d = _period_dates(datetime.now(UTC))
    data_single = await svc.get_students_dashboard(
        db, from_date=from_d, to_date=to_d, student_id=own_id,
    )
    data_own = await svc.get_students_dashboard(
        db, from_date=from_d, to_date=to_d,
        allowed_student_ids={own_id},
    )
    assert [r["student_id"] for r in data_own["students"]] == [own_id]
    assert data_own["group_average"] == data_single["group_average"]


@pytest.mark.asyncio
async def test_own_only_param_narrows_elevated_role(db):
    """own_only=True сужает и совмещённую роль teacher+methodist (по ревью
    tsk-1588: кабинет преподавателя всегда показывает только своих)."""
    teacher_id, _token = await _new_user(db, role="teacher", name="a1588tm")
    await db.execute(
        text(
            "INSERT INTO user_roles (user_id, role_id) "
            "SELECT :u, r.id FROM roles r WHERE r.name = 'methodist' "
            "ON CONFLICT DO NOTHING"
        ),
        {"u": teacher_id},
    )
    await db.commit()
    own_id = await _active_student_with_solved_task(db, tag="a1588tmown")
    await _active_student_with_solved_task(db, tag="a1588tmother")
    await _link(db, student_id=own_id, teacher_id=teacher_id)

    from_d, to_d = _period_dates(datetime.now(UTC))
    data = await svc.get_students_dashboard(
        db, from_date=from_d, to_date=to_d, allowed_student_ids={own_id},
    )
    # Уровень сервиса: фильтр идентичен независимо от ролей зрителя.
    assert [r["student_id"] for r in data["students"]] == [own_id]


@pytest.mark.asyncio
async def test_teacher_endpoint_sees_only_linked_students(client, db):
    """API: teacher получает 200, но только свои ученики."""
    teacher_id, token = await _new_user(db, role="teacher", name="a1588t")
    own_id = await _active_student_with_solved_task(db, tag="a1588apiown")
    other_id = await _active_student_with_solved_task(db, tag="a1588apiother")
    await _link(db, student_id=own_id, teacher_id=teacher_id)

    from_d, to_d = _period_dates(datetime.now(UTC))
    resp = await client.get(
        "/api/v1/methodist/students-dashboard",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    ids = {r["student_id"] for r in resp.json()["students"]}
    assert own_id in ids
    assert other_id not in ids


@pytest.mark.asyncio
async def test_teacher_endpoint_foreign_student_id_forbidden(client, db):
    """API: teacher с student_id чужого ученика — 403 (общий текст ACL)."""
    teacher_id, token = await _new_user(db, role="teacher", name="a1588t2")
    foreign_id = await _active_student_with_solved_task(db, tag="a1588apiforeign")

    from_d, to_d = _period_dates(datetime.now(UTC))
    resp = await client.get(
        "/api/v1/methodist/students-dashboard",
        params={"from": from_d, "to": to_d, "student_id": foreign_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_teacher_endpoint_own_student_id_ok(client, db):
    """API: teacher со student_id СВОЕГО ученика — 200 (по ревью tsk-1588)."""
    teacher_id, token = await _new_user(db, role="teacher", name="a1588t3")
    own_id = await _active_student_with_solved_task(db, tag="a1588apiownsid")
    await _link(db, student_id=own_id, teacher_id=teacher_id)

    from_d, to_d = _period_dates(datetime.now(UTC))
    resp = await client.get(
        "/api/v1/methodist/students-dashboard",
        params={"from": from_d, "to": to_d, "student_id": own_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert [r["student_id"] for r in resp.json()["students"]] == [own_id]


@pytest.mark.asyncio
async def test_teacher_methodist_own_only_narrows(client, db):
    """API: совмещённая роль с own_only=true видит только своих (по ревью)."""
    teacher_id, token = await _new_user(db, role="teacher", name="a1588tm2")
    await db.execute(
        text(
            "INSERT INTO user_roles (user_id, role_id) "
            "SELECT :u, r.id FROM roles r WHERE r.name = 'methodist' "
            "ON CONFLICT DO NOTHING"
        ),
        {"u": teacher_id},
    )
    await db.commit()
    own_id = await _active_student_with_solved_task(db, tag="a1588tmown2")
    await _active_student_with_solved_task(db, tag="a1588tmother2")
    await _link(db, student_id=own_id, teacher_id=teacher_id)

    from_d, to_d = _period_dates(datetime.now(UTC))
    headers = {"Authorization": f"Bearer {token}"}
    base = {"from": from_d, "to": to_d}

    full = await client.get(
        "/api/v1/methodist/students-dashboard", params=base, headers=headers,
    )
    assert full.status_code == 200, full.text
    assert own_id in {r["student_id"] for r in full.json()["students"]}

    own = await client.get(
        "/api/v1/methodist/students-dashboard",
        params={**base, "own_only": "true"},
        headers=headers,
    )
    assert own.status_code == 200, own.text
    assert [r["student_id"] for r in own.json()["students"]] == [own_id]


@pytest.mark.asyncio
async def test_methodist_still_sees_full_cohort(client, db):
    """Регрессия гейта: методист видит и своих, и чужих."""
    _methodist_id, token = await _new_user(db, role="methodist", name="a1588m")
    a_id = await _active_student_with_solved_task(db, tag="a1588ma")
    b_id = await _active_student_with_solved_task(db, tag="a1588mb")

    from_d, to_d = _period_dates(datetime.now(UTC))
    resp = await client.get(
        "/api/v1/methodist/students-dashboard",
        params={"from": from_d, "to": to_d},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    ids = {r["student_id"] for r in resp.json()["students"]}
    assert {a_id, b_id} <= ids
