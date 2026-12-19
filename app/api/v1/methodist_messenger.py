"""tsk-1637: пометка методисту — ученики без привязанного мессенджера.

Бэйдж в карточке/расписании — отдельный фронт-объём (SPW), поэтому здесь
запросный эндпоинт: методист смотрит список по требованию. Тот же SQL-фильтр,
что у суточного напоминания (`messenger_connect_reminder_service`), но без
троттлинга «раз в 7 дней» — список актуальный на момент запроса. По умолчанию
— только ученики с действующей платной подпиской (как у крона);
`?include_unpaid=true` — полный список для разбора методистом/админом.
"""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_async_db, require_role
from app.services import messenger_connect_reminder_service as reminder

router = APIRouter(prefix="/methodist", tags=["methodist_messenger"])


class StudentWithoutMessengerRead(BaseModel):
    student_id: int = Field(..., description="ID ученика")
    full_name: Optional[str] = Field(None, description="Имя ученика")
    email: Optional[str] = Field(None, description="Email ученика")


class StudentsWithoutMessengerRead(BaseModel):
    total: int = Field(..., description="Сколько учеников без привязанного мессенджера")
    students: List[StudentWithoutMessengerRead]


@router.get(
    "/students-without-messenger",
    response_model=StudentsWithoutMessengerRead,
    summary="Ученики без привязанного мессенджера (TG/VK)",
)
async def get_students_without_messenger(
    include_unpaid: bool = Query(
        False,
        description=(
            "true — включить учеников без действующей платной подписки "
            "(полный список для разбора методистом/админом). По умолчанию "
            "список как у суточного напоминания: только платящие ученики."
        ),
    ),
    db: AsyncSession = Depends(get_async_db),
    current_user=Depends(require_role("methodist", "admin")),
) -> StudentsWithoutMessengerRead:
    """Список активных учеников без единого канала связи (TG/VK).

    Источник тот же, что у суточного напоминания tsk-1637: пустой `tg_id`,
    нет `identity_link` kind='tg'/'vk', нет активной строки `messenger_link`;
    по умолчанию требуется действующая платная подписка (код плана не
    test/demo/alumni). Список полный (не только те, кому уже ушло
    напоминание), троттлинга «раз в 7 дней» здесь нет.
    """
    rows = await reminder.list_students_without_messenger(db, include_unpaid=include_unpaid)
    return StudentsWithoutMessengerRead(
        total=len(rows),
        students=[
            StudentWithoutMessengerRead(student_id=sid, full_name=name, email=email)
            for sid, name, email in rows
        ],
    )
