"""tsk-1638: приём .odp/.odt при сдаче работ (ученики ОГЭ, LibreOffice).

Разведка: в LMS нет белого списка расширений при загрузке вложений ответа —
`POST /attempts/{id}/attachments` принимает любой файл в пределах
MAX_ATTACHMENT_SIZE_BYTES; скачивание через `/api/v1/media` знает MIME odp/odt;
`safe_name` и `ensure_extension` (tsk-1595) не теряют odp/odt-расширения.
Отказ, который видят ученики, живёт на клиенте (accept-атрибут формы) — это
отдельная фронт-задача. Эти тесты — регрессионный замок: .odp/.odt принимаются
наравне с .pptx/.docx на всём пути «имя → ключ → MIME → скачивание».
"""
from __future__ import annotations

import random
from pathlib import Path

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.models.users import Users
from app.services import attachment_storage as storage
from app.services.auth import identity_link_service
from tests.test_attempt_attachments import _delete_attempt_files


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Презентация.odp", "attachment.odp"),
        ("Презентация.odt", "attachment.odt"),
        ("document.odp", "document.odp"),
        ("document.odt", "document.odt"),
        ("Проект.pptx", "attachment.pptx"),
        ("Отчёт.docx", "attachment.docx"),
    ],
)
def test_safe_name_keeps_office_extensions(raw, expected):
    assert storage.safe_name(raw) == expected


@pytest.mark.parametrize(
    ("media_type", "expected_ext"),
    [
        ("application/vnd.oasis.opendocument.presentation", ".odp"),
        ("application/vnd.oasis.opendocument.text", ".odt"),
        ("application/vnd.openxmlformats-officedocument.presentationml.presentation", ".pptx"),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", ".docx"),
    ],
)
def test_extension_by_mime_includes_odp_odt(media_type, expected_ext):
    assert storage.ensure_extension("key_without_ext", media_type) == f"key_without_ext{expected_ext}"
    assert storage._EXT_BY_TYPE[media_type] == expected_ext


async def _create_attempt(client, db) -> int:
    """Свежий ученик и попытка без курса: стендовая БД делает первого
    пользователя `alumni`, и гейт tsk-673 отказывает чужой учётке."""
    settings = Settings()
    api_key = settings.valid_api_keys[0]
    email = f"tsk1638-{random.randint(10**8, 10**10)}@example.com"
    u = Users(email=email, password_hash=None, full_name="tsk1638", tg_id=None)
    db.add(u)
    await db.flush()
    await identity_link_service.upsert_identity(db, u.id, "email", email)
    await db.execute(text(
        "INSERT INTO user_roles (user_id, role_id) "
        "SELECT :u, id FROM roles WHERE name = 'student' ON CONFLICT DO NOTHING"
    ), {"u": u.id})
    await db.commit()
    create = await client.post(
        f"/api/v1/attempts?api_key={api_key}",
        json={"user_id": int(u.id), "course_id": None, "source_system": "test"},
    )
    assert create.status_code == 201, create.text
    return int(create.json()["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filename", "content_type"),
    [
        ("presentation.odp", "application/vnd.oasis.opendocument.presentation"),
        ("document.odt", "application/vnd.oasis.opendocument.text"),
        ("presentation.pptx",
         "application/vnd.openxmlformats-officedocument.presentationml.presentation"),
        ("document.docx",
         "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ],
)
async def test_attempt_upload_accepts_odp_odt_like_pptx_docx(db, client, filename, content_type):
    settings = Settings()
    api_key = settings.valid_api_keys[0]
    attempt_id = await _create_attempt(client, db)
    try:
        upload = await client.post(
            f"/api/v1/attempts/{attempt_id}/attachments?api_key={api_key}",
            files={"file": (filename, b"fake-office-content", content_type)},
        )
        assert upload.status_code == 201, upload.text
        body = upload.json()
        assert body["filename"] == filename
        suffix = Path(body["attachment_id"]).suffix
        assert suffix == Path(filename).suffix, "расширение сохранилось в ключе"
    finally:
        _delete_attempt_files(attempt_id)
