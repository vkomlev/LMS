"""tsk-1628: один email с reserved-доменом не роняет весь список пользователей.

Прод-инцидент 2026-12-15 на полигоне: запись users.email =
'poligon-student-01@example.test' (.test зарезервирован RFC 2606) ломала
валидацию EmailStr в read-схеме UserRead — FastAPI отклонял ВЕСЬ ответ
GET /api/v1/users с 500, методист не мог открыть страницу «Люди».

Исправление: UserRead.email — обычная строка (сырое значение из БД),
строгий EmailStr остался только на входных схемах. Здесь проверяем
поведение на живом эндпоинте списка.
"""
from __future__ import annotations

import random

import pytest
from sqlalchemy import text

from app.models.users import Users
from app.services.auth import identity_link_service
from app.services.auth.session_service import create_session

RESERVED_EMAIL = "poligon-student-01@example.test"


async def _mk_user(db, email: str | None, role: str) -> tuple[int, str]:
    u = Users(
        email=email,
        password_hash=None,
        full_name=f"t1628-{random.randint(10**8, 10**10)}",
        tg_id=None,
    )
    db.add(u)
    await db.flush()
    if email is not None:
        await identity_link_service.upsert_identity(db, u.id, "email", email)
    token, _, _ = await create_session(db, user_id=u.id)
    await db.execute(
        text(
            "INSERT INTO user_roles (user_id, role_id) "
            "SELECT :u, r.id FROM roles r WHERE r.name = :r ON CONFLICT DO NOTHING"
        ),
        {"u": u.id, "r": role},
    )
    await db.commit()
    return u.id, token


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_users_list_survives_reserved_domain_and_blank_email(db, client):
    """reserved-домен + пустая строка в users.email → 200, а не 500 на весь список."""
    reserved_id, _ = await _mk_user(db, RESERVED_EMAIL, "student")
    blank_id, _ = await _mk_user(db, "", "student")
    _, viewer_token = await _mk_user(db, None, "methodist")

    resp = await client.get("/api/v1/users/", headers=_auth(viewer_token))
    assert resp.status_code == 200, resp.text

    payload = resp.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    by_id = {row["id"]: row for row in items}

    # reserved-домен отдаётся сырым значением, запись на месте
    assert by_id[reserved_id]["email"] == RESERVED_EMAIL
    # пустая строка (tsk-363) — как None
    assert by_id[blank_id]["email"] is None


@pytest.mark.asyncio
async def test_user_detail_survives_reserved_domain_email(db, client):
    """И отдельная карточка человека с reserved-доменом тоже не падает."""
    reserved_id, _ = await _mk_user(db, RESERVED_EMAIL, "student")
    _, viewer_token = await _mk_user(db, None, "admin")

    resp = await client.get(f"/api/v1/users/{reserved_id}", headers=_auth(viewer_token))
    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] == RESERVED_EMAIL
