from __future__ import annotations

import logging
from typing import List, Optional
from fastapi import APIRouter, Depends, Body, HTTPException, status, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.current_user import CurrentUser
from app.api.deps import require_role, get_async_db, get_db
from app.schemas.user_courses import (
    UserCourseBulkCreate,
    UserCourseListResponse,
    UserCourseReorderRequest,
    UserCourseRead,
    UserCourseSwitchDirection,
    UserCourseWithCourse,
)
from app.services.user_courses_service import UserCoursesService
from app.services.teacher_courses_service import TeacherCoursesService
from app.services.user_roles_service import UserRolesService
from app.models.user_courses import UserCourses
from app.models.users import Users
from sqlalchemy import select
from app.schemas.courses import CourseRead

router = APIRouter(tags=["user_courses"])
logger = logging.getLogger(__name__)

user_courses_service = UserCoursesService()
teacher_courses_service = TeacherCoursesService()
user_roles_service = UserRolesService()


def _is_teacher_role(role_name: str) -> bool:
    """Проверяет, является ли роль преподавательской."""
    role_lower = role_name.lower().strip()
    return role_lower in ["teacher", "преподаватель"]


async def _user_has_teacher_role(db: AsyncSession, user_id: int) -> bool:
    """Проверяет, имеет ли пользователь роль преподавателя."""
    from app.models.association_tables import t_user_roles
    from app.models.roles import Roles
    
    stmt = (
        select(Roles.name)
        .join(t_user_roles, Roles.id == t_user_roles.c.role_id)
        .where(t_user_roles.c.user_id == user_id)
    )
    result = await db.execute(stmt)
    roles = [row[0] for row in result.fetchall()]
    
    return any(_is_teacher_role(role) for role in roles)


async def _get_teacher_courses(
    db: AsyncSession,
    user_id: int,
    order_by_order: bool = True
) -> List[UserCourseWithCourse]:
    """Получить курсы преподавателя из teacher_courses."""
    from app.models.association_tables import t_teacher_courses
    from app.models.courses import Courses
    
    stmt = (
        select(Courses, t_teacher_courses.c.linked_at)
        .join(t_teacher_courses, Courses.id == t_teacher_courses.c.course_id)
        .where(t_teacher_courses.c.teacher_id == user_id)
    )
    
    # Сортировка; tsk-996: id курса — добивка при равном linked_at (массовая привязка)
    if order_by_order:
        stmt = stmt.order_by(t_teacher_courses.c.linked_at.desc(), Courses.id.desc())
    else:
        stmt = stmt.order_by(t_teacher_courses.c.linked_at.asc(), Courses.id.asc())
    
    result = await db.execute(stmt)
    rows = result.all()
    
    courses_list = []
    for course, linked_at in rows:
        course_read = CourseRead.model_validate(course)
        course_data = UserCourseWithCourse(
            user_id=user_id,
            course_id=course.id,
            added_at=linked_at,  # Используем linked_at как added_at для совместимости
            order_number=None,  # У преподавателей нет order_number
            course=course_read,
        )
        courses_list.append(course_data)
    
    return courses_list


async def _get_student_courses(
    db: AsyncSession,
    user_id: int,
    order_by_order: bool = True
) -> List[UserCourseWithCourse]:
    """Получить курсы студента из user_courses."""
    stmt = select(UserCourses).where(UserCourses.user_id == user_id)
    
    # tsk-996: course_id — добивка при равных order_number/added_at
    if order_by_order:
        stmt = stmt.order_by(
            UserCourses.order_number.asc().nulls_last(),
            UserCourses.added_at.asc(),
            UserCourses.course_id.asc(),
        )
    else:
        stmt = stmt.order_by(UserCourses.added_at.asc(), UserCourses.course_id.asc())
    
    # Явно загружаем связанные курсы
    stmt = stmt.options(selectinload(UserCourses.course))
    
    result = await db.execute(stmt)
    user_courses = list(result.scalars().all())

    # tsk-1643: верхние корни для схлопывания подкурсов в одну строку кабинета.
    from app.services.learning_engine_service import resolve_top_roots

    roots = await resolve_top_roots(
        db, [uc.course_id for uc in user_courses if uc.course is not None]
    )

    courses_list = []
    for uc in user_courses:
        # Проверяем, что курс загружен
        if uc.course is None:
            # Если курс не найден, пропускаем эту запись
            continue

        root_id, _root_uid, root_title = roots.get(uc.course_id, (None, None, None))

        # Преобразуем курс в схему
        course_read = CourseRead.model_validate(uc.course)

        course_data = UserCourseWithCourse(
            user_id=uc.user_id,
            course_id=uc.course_id,
            added_at=uc.added_at,
            order_number=uc.order_number,
            is_active=bool(uc.is_active),
            root_course_id=root_id,
            root_title=root_title,
            course=course_read,
        )
        courses_list.append(course_data)
    
    return courses_list


# tsk-433 Волна 3: чтение связей людей открыто кабинету методиста.
# Персональные данные, поэтому только методист и админ; `is_service` в
# require_role пропускает ТГ-ботов, которые ходят с ключом в адресе.
_PEOPLE_READ_GATE = require_role("methodist", "admin")

# tsk-433 Волна 3.2: зачисление на курсы из кабинета. Роли те же, что на
# чтении людей; отдельная константа — чтобы запись можно было сузить позже,
# не трогая чтение.
_PEOPLE_WRITE_GATE = require_role("methodist", "admin")

@router.get(
    "/users/{user_id}/courses",
    response_model=UserCourseListResponse,
    summary="Получить список курсов пользователя",
    description=(
        "Получить список курсов пользователя с информацией о курсах.\n\n"
        "**Особенности:**\n"
        "- Пользователь может быть одновременно и преподавателем, и студентом\n"
        "- Если параметр `role` не указан - возвращаются курсы из обеих таблиц (объединенный список)\n"
        "- Если параметр `role=teacher` - возвращаются только курсы преподавателя из `teacher_courses`\n"
        "- Если параметр `role=student` - возвращаются только курсы студента из `user_courses`\n\n"
        "**Параметры:**\n"
        "- `role` (опционально): Фильтр по роли (`teacher` или `student`). Если не указан - возвращаются все курсы\n"
        "- `order_by_order`: Если True, сортировать по order_number (для студентов) или по linked_at (для преподавателей), иначе по added_at/linked_at\n\n"
        "**Примеры:**\n"
        "- `GET /api/v1/users/2/courses` - все курсы пользователя (и как преподавателя, и как студента)\n"
        "- `GET /api/v1/users/2/courses?role=teacher` - только курсы преподавателя\n"
        "- `GET /api/v1/users/2/courses?role=student` - только курсы студента"
    ),
    responses={
        200: {
            "description": "Список курсов пользователя с информацией о курсах",
        },
        404: {
            "description": "Пользователь не найден",
        },
        400: {
            "description": "Некорректное значение параметра role (должно быть 'teacher' или 'student')",
        },
        403: {"description": "Invalid or missing API Key"},
    },
)
async def get_user_courses_endpoint(
    user_id: int,
    role: Optional[str] = Query(
        None,
        description=(
            "Фильтр по роли: 'teacher' - только курсы преподавателя, "
            "'student' - только курсы студента. "
            "Если не указан - возвращаются курсы из обеих таблиц."
        ),
        examples=["teacher", "student"]
    ),
    order_by_order: bool = Query(True, description="Сортировать по order_number (True) или по added_at (False)"),
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(_PEOPLE_READ_GATE),
) -> UserCourseListResponse:
    """
    Получить список курсов пользователя с информацией о курсах.
    
    Поддерживает пользователей с несколькими ролями одновременно.
    """
    # Проверяем существование пользователя
    user = await db.get(Users, user_id)
    if user is None:
        from fastapi import HTTPException
        raise HTTPException(status_code=404, detail=f"Пользователь с ID {user_id} не найден")
    
    courses_list = []
    
    # Нормализуем параметр role
    role_normalized = None
    if role:
        role_lower = role.lower().strip()
        if role_lower in ["teacher", "преподаватель"]:
            role_normalized = "teacher"
        elif role_lower in ["student", "студент"]:
            role_normalized = "student"
        else:
            from fastapi import HTTPException
            raise HTTPException(
                status_code=400,
                detail=f"Некорректное значение параметра role: '{role}'. Допустимые значения: 'teacher', 'student'"
            )
    
    # Если роль указана явно - возвращаем курсы только из соответствующей таблицы
    if role_normalized == "teacher":
        courses_list = await _get_teacher_courses(db, user_id, order_by_order)
    elif role_normalized == "student":
        courses_list = await _get_student_courses(db, user_id, order_by_order)
    else:
        # Если роль не указана - возвращаем курсы из обеих таблиц
        # Для объединенного списка используем сортировку по дате (added_at/linked_at)
        # независимо от order_by_order, так как у преподавателей нет order_number
        teacher_courses = await _get_teacher_courses(db, user_id, order_by_order=False)
        student_courses = await _get_student_courses(db, user_id, order_by_order=False)
        
        # Объединяем списки
        courses_list = teacher_courses + student_courses
        
        # Сортируем объединенный список по added_at/linked_at
        # (для преподавателей это linked_at, для студентов - added_at)
        # Применяем order_by_order к финальной сортировке
        if order_by_order:
            # Сортируем по убыванию даты (новые сначала)
            courses_list.sort(key=lambda x: x.added_at, reverse=True)
        else:
            # Сортируем по возрастанию даты (старые сначала)
            courses_list.sort(key=lambda x: x.added_at)
    
    return UserCourseListResponse(
        user_id=user_id,
        courses=courses_list,
    )


@router.post(
    "/users/{user_id}/courses/bulk",
    response_model=List[UserCourseRead],
    summary="Массовая привязка курсов к пользователю",
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {
            "description": "Курсы успешно привязаны к пользователю",
        },
        400: {
            "description": "Ошибка валидации (пустой список курсов, дубликаты)",
        },
        404: {
            "description": "Пользователь не найден",
        },
        409: {
            "description": (
                "Курс вложен в другой (зачислять можно только на корневой) "
                "ЛИБО курс выведен из работы (`courses.is_active = false`, "
                "tsk-886). В обоих случаях не зачисляется НИ ОДИН курс пачки."
            )
        },
        403: {"description": "Invalid or missing API Key"},
    },
)
async def bulk_assign_courses_endpoint(
    user_id: int,
    payload: UserCourseBulkCreate = Body(
        ...,
        description="Список ID курсов для привязки",
        examples=[
            {
                "summary": "Привязать несколько курсов",
                "value": {"course_ids": [1, 2, 3]},
            },
        ],
    ),
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(_PEOPLE_WRITE_GATE),
) -> List[UserCourseRead]:
    """
    Массовая привязка курсов к пользователю.

    Правила:
    - Курсы привязываются с автоматической нумерацией (order_number устанавливается триггером БД).
    - Если курс уже привязан к пользователю, он пропускается (не создается дубликат).
    - Порядок в списке course_ids определяет порядок order_number.

    Ошибки:
    - 400: Пустой список курсов или некорректные данные.
    - 404: Пользователь не найден.
    - 409: Курс вложен в другой — зачислять можно только на корневые (tsk-433).
    """
    try:
        created_user_courses = await user_courses_service.bulk_assign_courses(
            db, user_id, payload.course_ids
        )
    except SQLAlchemyError as exc:
        # Триггер `trg_check_user_course_no_parents` запрещает зачисление на
        # курс, у которого есть родитель: ученику выдаётся корневой курс, а
        # главы внутри открываются движком. Без этой ветки методист получал бы
        # голый 500 вместо объяснения (тот же приём, что с циклом иерархии
        # в Волне 2.3).
        if "has parents" in str(exc).lower():
            await db.rollback()
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    "Зачислять можно только на курс верхнего уровня. "
                    "Выбранный курс вложен в другой — зачислите на курс, "
                    "внутри которого он лежит."
                ),
            ) from exc
        raise

    return [UserCourseRead.model_validate(uc) for uc in created_user_courses]


@router.post(
    "/users/{user_id}/courses/switch-direction",
    response_model=UserCourseListResponse,
    summary="Сменить направление ученика: новые курсы включить, старые выключить",
    responses={
        200: {"description": "Список курсов ученика после смены (с `is_active`)."},
        400: {"description": "Пустая операция или курс в обоих списках."},
        404: {"description": "Ученик не найден или не записан на курс к выключению."},
        409: {"description": "Новый курс вложен в другой или выведен из работы — не изменено ничего."},
    },
)
async def switch_direction_endpoint(
    user_id: int,
    payload: UserCourseSwitchDirection = Body(...),
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(_PEOPLE_WRITE_GATE),
) -> UserCourseListResponse:
    """Смена направления одним действием (tsk-1291).

    Старые курсы выключаются, а не удаляются: прогресс сохраняется, курс
    можно включить обратно этой же ручкой (передать его в `enroll_course_ids`).
    Операция атомарна — при любом отказе не меняется ничего.
    """
    if await db.get(Users, user_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Пользователь с ID {user_id} не найден")
    try:
        await user_courses_service.switch_direction(
            db,
            user_id,
            payload.enroll_course_ids,
            payload.deactivate_course_ids,
        )
    except SQLAlchemyError as exc:
        await db.rollback()
        if "has parents" in str(exc).lower():
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                detail=(
                    "Зачислять можно только на курс верхнего уровня. "
                    "Выбранный курс вложен в другой — ничего не изменено."
                ),
            ) from exc
        raise
    except Exception:
        await db.rollback()
        raise
    logger.info(
        "tsk-1291: смена направления ученика %s: +%s −%s (кто: %s)",
        user_id, payload.enroll_course_ids, payload.deactivate_course_ids,
        current_user.id,
    )
    return UserCourseListResponse(
        user_id=user_id,
        courses=await _get_student_courses(db, user_id),
    )


@router.patch(
    "/users/{user_id}/courses/reorder",
    response_model=List[UserCourseRead],
    summary="Переупорядочить курсы пользователя",
    status_code=status.HTTP_200_OK,
    responses={
        200: {
            "description": "Курсы успешно переупорядочены",
        },
        400: {
            "description": "Ошибка валидации (некорректные порядковые номера, курсы не принадлежат пользователю)",
        },
        404: {
            "description": "Пользователь не найден",
        },
        403: {"description": "Invalid or missing API Key"},
    },
)
async def reorder_user_courses_endpoint(
    user_id: int,
    payload: UserCourseReorderRequest = Body(
        ...,
        description="Список курсов с их порядковыми номерами",
        examples=[
            {
                "summary": "Переупорядочить курсы",
                "value": {
                    "course_orders": [
                        {"course_id": 1, "order_number": 1},
                        {"course_id": 2, "order_number": 2},
                        {"course_id": 3, "order_number": 3},
                    ]
                },
            },
        ],
    ),
    db: AsyncSession = Depends(get_db),
) -> List[UserCourseRead]:
    """
    Переупорядочить курсы пользователя (явное обновление order_number).
    
    Правила:
    - Каждый курс должен быть указан с его новым порядковым номером.
    - Порядковые номера должны быть уникальными и начинаться с 1.
    - Все указанные курсы должны быть привязаны к пользователю.
    
    Ошибки:
    - 400: Некорректные порядковые номера или курсы не принадлежат пользователю.
    - 404: Пользователь не найден.
    """
    # Преобразуем список CourseOrderItem в список словарей для сервиса
    course_orders = [
        {"course_id": item.course_id, "order_number": item.order_number}
        for item in payload.course_orders
    ]
    
    updated_user_courses = await user_courses_service.reorder_courses(
        db, user_id, course_orders
    )
    
    return [UserCourseRead.model_validate(uc) for uc in updated_user_courses]
