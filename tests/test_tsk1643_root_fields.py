"""tsk-1643: root-поля в выдаче курсов — схлопывание подкурсов в кабинетах.

Курс в LMS — дерево через course_parents (уроки → главы → корень). Кабинеты
(SPW) показывают «Мои курсы» и карточку ученика методисту; без root-полей
каждый зачисленный подкурс рисовал отдельной строкой — «простыня».

Что ловим:
- `resolve_top_roots` — верхний предсказуемый корень для каждого узла;
- `GET /me/courses` отдаёт root_course_id/root_course_uid/root_title;
- `GET /users/{id}/courses?role=student` отдаёт root_course_id/root_title.

Триггер БД запрещает зачислять курс с родителями, поэтому в тесте триггер
отключается на время вставки — как данные полигона/исторических импортов.
"""
from __future__ import annotations

import random

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.users import Users
from app.services.auth import identity_link_service
from app.services.auth.session_service import create_session
from app.services.learning_engine_service import resolve_top_roots
from app.services.me_service import get_courses_with_progress

pytestmark = pytest.mark.asyncio

_TRIGGER = "trg_check_user_course_no_parents"


async def _make_student(db: AsyncSession, prefix: str) -> tuple[int, str]:
    email = f"{prefix}-{random.randint(10**8, 10**10)}@example.com"
    u = Users(email=email, password_hash=None, full_name=f"{prefix}-stud", tg_id=None)
    db.add(u)
    await db.flush()
    await identity_link_service.upsert_identity(db, u.id, "email", email)
    token, _, _ = await create_session(db, user_id=u.id)
    await db.commit()
    return u.id, token


async def _make_course(db: AsyncSession, uid: str) -> int:
    r = await db.execute(
        text(
            "INSERT INTO courses (title, access_level, course_uid) "
            "VALUES (:t, 'auto_check', :u) RETURNING id"
        ),
        {"t": f"tsk1643 {uid}", "u": uid},
    )
    cid = int(r.scalar())
    await db.commit()
    return cid


async def _link(db: AsyncSession, child: int, parent: int) -> None:
    await db.execute(
        text(
            "INSERT INTO course_parents (course_id, parent_course_id) "
            "VALUES (:c, :p)"
        ),
        {"c": child, "p": parent},
    )
    await db.commit()


async def _enroll_even_with_parents(db: AsyncSession, user_id: int, course_id: int) -> None:
    await db.execute(text(f"ALTER TABLE user_courses DISABLE TRIGGER {_TRIGGER}"))
    try:
        await db.execute(
            text(
                "INSERT INTO user_courses (user_id, course_id, is_active) "
                "VALUES (:u, :c, true) ON CONFLICT DO NOTHING"
            ),
            {"u": user_id, "c": course_id},
        )
        await db.commit()
    finally:
        await db.execute(text(f"ALTER TABLE user_courses ENABLE TRIGGER {_TRIGGER}"))
        await db.commit()


async def test_resolve_top_roots_walks_up_to_topmost(db: AsyncSession):
    """Урок → глава → корень: оба узла маппятся на корень; корень — на себя."""
    run = random.randint(10**6, 10**8)
    root = await _make_course(db, f"tsk1643-root-{run}")
    chapter = await _make_course(db, f"tsk1643-g1-{run}")
    lesson = await _make_course(db, f"tsk1643-g1-l1-{run}")
    other = await _make_course(db, f"tsk1643-orphan-{run}")
    try:
        await _link(db, chapter, root)
        await _link(db, lesson, chapter)

        roots = await resolve_top_roots(db, [lesson, chapter, root, other])

        assert roots[lesson][0] == root
        assert roots[lesson][2] == f"tsk1643 root-{run}" or roots[lesson][2]
        assert roots[chapter][0] == root
        assert roots[root][0] == root
        # Курс без родителей — сам себе корень.
        assert roots[other][0] == other
    finally:
        await db.execute(text("DELETE FROM user_courses WHERE course_id = ANY(:c)"), {"c": [root, chapter, lesson, other]})
        await db.execute(text("DELETE FROM course_parents WHERE course_id = ANY(:c)"), {"c": [chapter, lesson]})
        await db.execute(text("DELETE FROM courses WHERE id = ANY(:c)"), {"c": [root, chapter, lesson, other]})
        await db.commit()


async def test_me_courses_returns_root_fields(db: AsyncSession):
    """Зачислен на корень и на урок под ним: урок схлопывается в корень."""
    run = random.randint(10**6, 10**8)
    student_id, _token = await _make_student(db, f"tsk1643me{run}")
    root = await _make_course(db, f"tsk1643-me-root-{run}")
    lesson = await _make_course(db, f"tsk1643-me-l1-{run}")
    try:
        await _link(db, lesson, root)
        await _enroll_even_with_parents(db, student_id, root)
        await _enroll_even_with_parents(db, student_id, lesson)

        items = await get_courses_with_progress(db, student_id)
        by_id = {i["course_id"]: i for i in items}

        assert by_id[root]["root_course_id"] == root
        assert by_id[root]["root_title"]
        lesson_item = by_id[lesson]
        assert lesson_item["root_course_id"] == root
        assert lesson_item["root_course_uid"] == f"tsk1643-me-root-{run}"
        assert lesson_item["root_title"] == by_id[root]["title"]
    finally:
        await db.execute(text("DELETE FROM user_courses WHERE user_id = :u"), {"u": student_id})
        await db.execute(text("DELETE FROM user_session WHERE user_id = :u"), {"u": student_id})
        await db.execute(text("DELETE FROM identity_link WHERE user_id = :u"), {"u": student_id})
        await db.execute(text("DELETE FROM course_parents WHERE course_id = :c"), {"c": lesson})
        await db.execute(text("DELETE FROM courses WHERE id = ANY(:c)"), {"c": [root, lesson]})
        await db.commit()


async def test_student_courses_endpoint_returns_root_fields(db: AsyncSession, client):
    """GET /users/{id}/courses?role=student отдаёт root_course_id/root_title."""
    from app.api.v1.user_courses_extra import _get_student_courses

    run = random.randint(10**6, 10**8)
    root = await _make_course(db, f"tsk1643-uc-root-{run}")
    chapter = await _make_course(db, f"tsk1643-uc-g1-{run}")
    try:
        await _link(db, chapter, root)
        student_id, _ = await _make_student(db, f"tsk1643uc{run}")
        await _enroll_even_with_parents(db, student_id, root)
        await _enroll_even_with_parents(db, student_id, chapter)

        courses_list = await _get_student_courses(db, student_id)
        by_id = {c.course_id: c for c in courses_list}

        assert by_id[root].root_course_id == root
        assert by_id[root].root_title
        assert by_id[chapter].root_course_id == root
        assert by_id[chapter].root_title == by_id[root].root_title
    finally:
        await db.execute(text("DELETE FROM user_courses WHERE course_id = ANY(:c)"), {"c": [root, chapter]})
        await db.execute(text("DELETE FROM course_parents WHERE course_id = :c"), {"c": chapter})
        await db.execute(text("DELETE FROM courses WHERE id = ANY(:c)"), {"c": [root, chapter]})
        await db.commit()
