"""tsk-1516: дашборд методиста по ученикам — агрегаты за период.

Период задаётся календарными датами по МСК (`to` включительно); отклонения
считаются к прошлому периоду той же длительности и к среднему по группе.
Формулы — в задаче tsk-1516 и docstring сервиса.

tsk-1571: детализация по ученику — `GET /students-dashboard/{student_id}`
(ранг/персентиль/медиана по когорте + родительские блоки сводки). Гейт
methodist|admin|teacher: teacher — только свой ученик (тот же
`can_edit_progress`, что у `/students/{id}/dashboard`).

tsk-1588: общий список (`GET /students-dashboard`) открыт и роли teacher —
это дашборд преподавателя «Мои ученики» в SPW. Teacher без methodist/admin
видит ТОЛЬКО своих учеников (`student_teacher_links`) и среднее по своей
группе; student_id вне его списка — 403 (тот же текст, что у деталки).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_async_db, require_role
from app.schemas.student_dashboard import StudentDashboardRead
from app.services import (
    manual_progress_service,
    methodist_students_dashboard_service as svc,
    roles_service,
    student_dashboard_service,
)
from app.services.methodist_students_dashboard_service import MSK

router = APIRouter(
    prefix="/methodist", tags=["methodist_students_dashboard"],
)

# tsk-1588: teacher добавлен в гейт списка — пункт «Дашборд» кабинета
# преподавателя ведёт сюда; ACL «только свои» накладывается внутри эндпоинта.
_METHODIST_GATE = require_role("methodist", "admin", "teacher")

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class AttendanceRead(BaseModel):
    planned: int
    attended: int
    #: Живая явка (отметка преподавателя) без компенсаций tsk-916 — пометка
    #: самостоятельных «на живых занятиях был N раз» при attended−live ≥ 2
    #: (tsk-1586).
    live_attended: int = 0
    rate: Optional[float] = None
    prev_rate: Optional[float] = None


class DifficultyRead(BaseModel):
    help_requests: int
    help_requests_prev: int
    hint_opens: int
    hint_opens_prev: int
    solved: int
    solved_first_try: int
    first_try_rate: Optional[float] = None
    first_try_rate_prev: Optional[float] = None


class PaceRead(BaseModel):
    avg_task_seconds: Optional[float] = None
    solved_per_week: Optional[float] = None
    solved_per_week_prev: Optional[float] = None
    verdict: Optional[Literal["falling", "on_track", "accelerating"]] = None


class HomeworkRead(BaseModel):
    assigned: int
    done_on_time: int
    on_time_rate: Optional[float] = None
    on_time_rate_prev: Optional[float] = None


class ProgramPaceRead(BaseModel):
    """tsk-1536: успевает ли ученик к экзамену (расчёт tsk-815).

    Тот же расчёт и порог, что в сводке преподавателя на занятии
    (student-verdict.ts): null в `on_track` — данных о темпе пока нет.

    tsk-1666: `kind`/`deadline` Optional и поле `computed_at` — записанный на
    программу ученик без строки в methodist_readiness_cache (тик крона ещё
    не дошёл) получает блок с kind=None, deadline=None, computed_at=None:
    фронт показывает «расчёт ещё не прошёл», а не падает со 422.
    """

    kind: Optional[Literal["oge", "ege"]]
    deadline: Optional[str]
    # Когда фоновый тик посчитал вердикт (UTC, ISO). None — ещё не считал.
    # Обязательное nullable-поле (без default): сервис всегда кладёт ключ в
    # словарь, контракт «ключ есть, значение может быть null» честнее optional.
    computed_at: Optional[str]
    on_track: Optional[bool] = None
    # tsk-1592: величина запаса/отставания — колонка «К экзамену» показывает
    # НАСКОЛЬКО и сортируется по числу. Плюс в дефиците — отстаёт, минус —
    # перевыполняет; `plan_share` — факт к плану (для процента).
    deficit_minutes_per_week: Optional[float] = None
    deficit_items_per_week: Optional[float] = None
    plan_share: Optional[float] = None


class StudentDashboardRowRead(BaseModel):
    student_id: int
    full_name: Optional[str] = None
    # tsk-1533: без explicit-поля Pydantic-схема ответа молча отрезала бы
    # last_activity_at от сервиса (extra=ignore по умолчанию).
    last_activity_at: Optional[str] = None
    attendance: AttendanceRead
    difficulty: DifficultyRead
    pace: PaceRead
    homework: HomeworkRead
    # tsk-1536: None — ученик не записан на программу подготовки с дедлайном.
    program: Optional[ProgramPaceRead] = None


class GroupAverageRead(BaseModel):
    attendance_rate: Optional[float] = None
    first_try_rate: Optional[float] = None
    on_time_rate: Optional[float] = None
    solved_per_week: Optional[float] = None
    help_requests: Optional[float] = None
    hint_opens: Optional[float] = None


class StudentsDashboardRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    prev_from: str
    prev_to: str
    students: list[StudentDashboardRowRead]
    group_average: GroupAverageRead


@router.get("/students-dashboard", response_model=StudentsDashboardRead)
async def get_students_dashboard(
    from_: str = Query(..., alias="from", description="Начало периода, YYYY-MM-DD (МСК)"),
    to: str = Query(..., description="Конец периода включительно, YYYY-MM-DD (МСК)"),
    student_id: Optional[int] = Query(default=None, description="Один ученик (опционально)"),
    # tsk-1588 (по ревью): «только свои» из кабинета преподавателя. Параметр
    # может только СУЗИТЬ выдачу (доступ расширить не может): без methodist/
    # admin он фактически всегда включён, с ролями — по запросу клиента.
    own_only: bool = Query(
        default=False,
        description="Ограничить выдачу своими учениками (student_teacher_links)",
    ),
    exclude_graduates_test: bool = Query(
        default=True,
        description="Скрыть учеников с активной подпиской «Выпускник»/«Test» (tsk-1535)",
    ),
    db: AsyncSession = Depends(get_async_db),
    current_user=Depends(_METHODIST_GATE),
) -> StudentsDashboardRead:
    """Посещаемость, доля трудностей, скорость и дисциплина ДЗ по ученикам.

    methodist/admin — вся когорта; teacher (tsk-1588) — только свои ученики
    (`student_teacher_links`) и среднее по ним; запрошенный student_id вне
    своего списка — общий 403, как у детального экрана (не раскрываем ACL).
    """
    for value, name in ((from_, "from"), (to, "to")):
        if not _DATE_RE.match(value):
            raise HTTPException(400, f"{name} must be YYYY-MM-DD")

    # tsk-1588: ACL «только свои». Полный доступ methodist/admin; teacher
    # без них — только student_teacher_links; own_only принудительно сужает
    # и совмещённую роль (кабинет преподавателя показывает только своих —
    # иначе его подпись «ваши ученики» врёт).
    allowed_ids: Optional[set[int]] = None
    if not current_user.is_service:
        roles = {r.lower().strip() for r in await roles_service.get_user_role_names(db, current_user.id)}
        if own_only or not roles & {"methodist", "admin"}:
            rows = (
                await db.execute(
                    text("SELECT student_id FROM student_teacher_links WHERE teacher_id = :tid"),
                    {"tid": current_user.id},
                )
            ).fetchall()
            allowed_ids = {int(r.student_id) for r in rows}
            if student_id is not None and student_id not in allowed_ids:
                raise HTTPException(
                    status.HTTP_403_FORBIDDEN,
                    detail="Доступ к сводке этого ученика запрещён",
                )

    try:
        data = await svc.get_students_dashboard(
            db, from_date=from_, to_date=to, student_id=student_id,
            exclude_graduates_test=exclude_graduates_test,
            allowed_student_ids=allowed_ids,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return StudentsDashboardRead(**data)


# tsk-1571: детальный экран — методист/admin любого, teacher только своего.
_DETAIL_GATE = require_role("methodist", "admin", "teacher")


class RankRead(BaseModel):
    """Место ученика по одной метрике: ранг, размер когорты, перцентиль,
    медиана и среднее когорты (tsk-1571, решение оператора 01.12).
    `value` — абсолютное значение самого ученика (tsk-1585): то же число,
    из которого считался ранг, новых расчётов не добавляет."""

    rank: int
    of: int
    percentile: int
    value: Optional[float] = None
    median: Optional[float] = None
    group_average: Optional[float] = None


class StudentDashboardDetailRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: str = Field(alias="from")
    to: str
    prev_from: str
    prev_to: str
    cohort_size: int
    ranks: dict[str, Optional[RankRead]]
    # Строка общего дашборда по выбранному ученику; None — у ученика не было
    # активности за период (детальная сводка ниже при этом всё равно есть).
    student: Optional[StudentDashboardRowRead] = None
    # Родительские блоки сводки (тот же сервис, что /students/{id}/dashboard).
    dashboard: StudentDashboardRead


async def _ensure_detail_access(db: AsyncSession, current_user, student_id: int) -> None:
    """methodist/admin — любой ученик; teacher — только свой (can_edit_progress).

    Общий текст 403 для «нет роли» и «не свой ученик»: require_role уже
    отсекла прочие роли, здесь не раскрываем детали ACL."""
    if current_user.is_service:
        return
    roles = {r.lower().strip() for r in await roles_service.get_user_role_names(db, current_user.id)}
    if roles & {"methodist", "admin"}:
        return
    if "teacher" in roles and await manual_progress_service.can_edit_progress(
        db, current_user, student_id,
    ):
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Доступ к сводке этого ученика запрещён")


@router.get("/students-dashboard/{student_id}", response_model=StudentDashboardDetailRead)
async def get_student_dashboard_detail(
    student_id: int,
    from_: str = Query(..., alias="from", description="Начало периода, YYYY-MM-DD (МСК)"),
    to: str = Query(..., description="Конец периода включительно, YYYY-MM-DD (МСК)"),
    exclude_graduates_test: bool = Query(
        default=True,
        description="Скрыть учеников с активной подпиской «Выпускник»/«Test» (tsk-1535)",
    ),
    db: AsyncSession = Depends(get_async_db),
    current_user=Depends(_DETAIL_GATE),
) -> StudentDashboardDetailRead:
    """Индивидуальная сводка: метрики дашборда + ранг в когорте + блоки
    родительского дашборда (курсы, посещение, ДЗ, программа)."""
    for value, name in ((from_, "from"), (to, "to")):
        if not _DATE_RE.match(value):
            raise HTTPException(400, f"{name} must be YYYY-MM-DD")
    await _ensure_detail_access(db, current_user, student_id)

    exists = (
        await db.execute(text("SELECT 1 FROM users WHERE id = :id"), {"id": student_id})
    ).scalar()
    if not exists:
        raise HTTPException(404, "student not found")

    # Когорта целиком (без student_id-фильтра — иначе ранг не посчитать);
    # та же функция, что у списка, тяжёлые расчёты не дублируются.
    try:
        data = await svc.get_students_dashboard(
            db, from_date=from_, to_date=to,
            exclude_graduates_test=exclude_graduates_test,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    row = next(
        (r for r in data["students"] if r["student_id"] == student_id), None,
    )
    ranks = svc.compute_ranks(data["students"], data["group_average"], student_id)

    # Родительские блоки — существующий сервис периодного дашборда; границы
    # те же МСК-даты, конвертируем в tz-aware интервал [from, to+1day).
    d_from = datetime.strptime(from_, "%Y-%m-%d").date()
    d_to = datetime.strptime(to, "%Y-%m-%d").date()
    period_from = datetime.combine(d_from, datetime.min.time(), tzinfo=MSK)
    period_to = datetime.combine(d_to, datetime.min.time(), tzinfo=MSK) + timedelta(days=1)
    detail = await student_dashboard_service.get_student_dashboard(
        db,
        student_id=student_id,
        period_from=period_from,
        period_to=period_to,
        viewer_is_staff=True,
    )

    return StudentDashboardDetailRead(
        **{
            "from": from_,
            "to": to,
            "prev_from": data["prev_from"],
            "prev_to": data["prev_to"],
            "cohort_size": len(data["students"]),
            "ranks": ranks,
            "student": row,
            "dashboard": detail,
        },
    )
