# app/api/main.py

import logging
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.core.logger import setup_logging
from app.utils.exceptions import DomainError  # ✅ добавлено

# Роутеры
from app.api.v1.users import router as users_router
from app.api.v1.crud import create_crud_router, create_composite_router
from app.api.v1.user_achievements import router as user_achievements_router
from app.api.v1.user_courses import router as user_courses_router
from app.api.v1.user_roles import router as user_roles_router
from app.api.v1.user_roles import catalog_router as roles_catalog_router
from app.api.v1.course_dependencies import router as course_dependencies_router
from app.api.v1.individual_courses import router as individual_courses_router
from app.api.v1.access_requests import router as access_requests_router
from app.api.v1.student_teacher_links import router as student_teacher_links_router
from app.api.v1.messages_extra import router as messages_extra_router  
from app.api.v1.tasks_extra import router as tasks_extra_router
from app.api.v1.grading_criteria import router as grading_criteria_router
from app.api.v1.hint_drafts import router as hint_drafts_router
from app.api.v1.courses_extra import router as courses_extra_router
from app.api.v1.materials_extra import router as materials_extra_router
from app.api.v1.user_courses_extra import router as user_courses_extra_router
from app.api.v1.meta_tasks import router as meta_tasks_router
from app.api.v1.checking import router as checking_router
from app.api.v1.attempts import router as attempts_router
from app.api.v1.task_results_extra import router as task_results_extra_router
from app.api.v1.learning import router as learning_router
from app.api.v1.teacher_learning import router as teacher_learning_router
from app.api.v1.teacher_help_requests import router as teacher_help_requests_router
from app.api.v1.teacher_reviews import router as teacher_reviews_router
from app.api.v1.teacher_workload import router as teacher_workload_router
from app.api.v1.media import router as media_router  # tsk-110 ADR-0040
from app.api.v1.ai_tutor import router as ai_tutor_router  # tsk-572 этап 2
from app.api.v1.learning_gaps import router as learning_gaps_router  # tsk-572 фаза 7
from app.services import learning_gaps_cron_service as _learning_gaps_cron  # tsk-572 фаза 7

# Схемы и сервисы
from app.schemas.users import UserCreate, UserRead, UserUpdate
from app.services.users_service import UsersService

from app.schemas.achievements import (
    AchievementCreate, AchievementRead, AchievementUpdate
)
from app.services.achievements_service import AchievementsService

from app.schemas.courses import CourseCreate, CourseRead, CourseUpdate
from app.services.courses_service import CoursesService

from app.schemas.difficulty_levels import (
    DifficultyLevelCreate, DifficultyLevelRead, DifficultyLevelUpdate
)
from app.services.difficulty_levels_service import DifficultyLevelsService

from app.schemas.roles import RoleCreate, RoleRead, RoleUpdate
from app.services.roles_service import RolesService

from app.schemas.materials import MaterialCreate, MaterialRead, MaterialUpdate
from app.services.materials_service import MaterialsService

from app.schemas.messages import MessageCreate, MessageRead, MessageUpdate
from app.services.messages_service import MessagesService

from app.schemas.notifications import (
    NotificationCreate, NotificationRead, NotificationUpdate
)
from app.services.notifications_service import NotificationsService

from app.schemas.social_posts import (
    SocialPostCreate, SocialPostRead, SocialPostUpdate
)
from app.services.social_posts_service import SocialPostsService

from app.schemas.tasks import TaskCreate, TaskRead, TaskUpdate
from app.services.tasks_service import TasksService

from app.schemas.user_achievements import (
    UserAchievementCreate, UserAchievementRead, UserAchievementUpdate
)
from app.services.user_achievements_service import UserAchievementsService

from app.services.user_courses_service import UserCoursesService

from app.schemas.task_results import (
    TaskResultCreate, TaskResultRead, TaskResultUpdate
)
from app.services.task_results_service import TaskResultsService



# Настраиваем логи (файлы + консоль)
setup_logging()
logger = logging.getLogger("api.main")
API_PREFIX = "/api/v1"

app = FastAPI(title="LMS Core API")

from app.core.config import Settings as _Settings
_cors_settings = _Settings()

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_settings.cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    # tsk-624: без этого списка браузер прячет заголовок от кода страницы —
    # кабинет физически не может прочитать `Retry-After` из ответа 503 и
    # отступить на указанную паузу. Заголовок сам по себе бесполезен, пока
    # он не объявлен здесь.
    # tsk-1247: `ETag` — версия сценария тренажёра (`GET /trainers/{slug}`).
    expose_headers=["Retry-After", "ETag"],
)

# Request-ID для сквозной трассировки (Этап 4 tsk-004). Регистрируется
# ПОСЛЕ CORS чтобы CORS-preflight responses (`OPTIONS`) тоже получали
# X-Request-ID заголовок. ContextVar используется в logging filter
# `RequestIDFilter` и в `audit_service.log_event` (details.request_id).
from app.api.middleware.request_id import RequestIDMiddleware
app.add_middleware(RequestIDMiddleware)

# ✅ Content-Type enforcement (tsk-161, P0): без него CORS не защищает
# JSON-эндпоинты от cross-subdomain session-riding (см. ADR/план tsk-161) —
# запрос с Content-Type: text/plain (CORS-"простой", без preflight) и JSON
# внутри тела всё равно успешно парсится FastAPI. OPTIONS/GET/тела без
# Content-Length не затрагиваются.
from app.api.middleware.content_type_guard import ContentTypeGuardMiddleware
app.add_middleware(ContentTypeGuardMiddleware)

# ✅ новый хэндлер доменных ошибок — минимально инвазивно
@app.exception_handler(DomainError)
async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
    """
    Единая обработка доменных ошибок.
    Возвращает предсказуемый ответ и статус из исключения.
    """
    body = {"error": "domain_error", "detail": str(exc.detail) if exc.detail else "Domain error occurred"}
    if getattr(exc, "payload", None):
        body["payload"] = exc.payload
    status_code = getattr(exc, "status_code", status.HTTP_400_BAD_REQUEST)
    logger.warning("DomainError at %s: %s (status=%s)", request.url.path, body, status_code)
    return JSONResponse(status_code=status_code, content=body)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    # Преобразуем ошибки в сериализуемый формат
    serializable_errors = []
    for error in errors:
        serializable_error = {
            "loc": error.get("loc", []),
            "msg": str(error.get("msg", "")),
            "type": str(error.get("type", "")),
        }
        if "ctx" in error:
            serializable_error["ctx"] = {k: str(v) for k, v in error["ctx"].items()}
        serializable_errors.append(serializable_error)

    # Observability: для attempts/answers логируем контекст по answer.type
    path = request.url.path or ""
    if "/attempts/" in path and "/answers" in path:
        answer_types_from_errors = []
        for err in errors:
            loc = err.get("loc") or []
            if "answer" in loc or "type" in loc:
                inp = err.get("input")
                if inp is not None:
                    answer_types_from_errors.append({"loc": loc, "input": inp})
        if answer_types_from_errors:
            logger.warning(
                "Ошибка валидации POST /attempts/.../answers (answer.type): path=%s, detail=%s",
                path,
                answer_types_from_errors,
            )

    logger.warning("Validation error at %s: %s", request.url.path, serializable_errors)
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": serializable_errors},
    )

# tsk-624: перегрузка (кончились подключения к базе) — это 503 с паузой на
# повтор, а не 500. Регистрируется по типу исключения, поэтому проверяется
# РАНЬШЕ общего обработчика ниже: Starlette ищет обработчик по цепочке
# наследования, а `Exception` живёт отдельным, самым внешним слоем.
from sqlalchemy.exc import TimeoutError as SQLAlchemyPoolTimeout
from app.api.error_handlers import db_pool_timeout_handler

app.add_exception_handler(SQLAlchemyPoolTimeout, db_pool_timeout_handler)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    logger.error("Unhandled exception at %s: %s", request.url.path, exc, exc_info=True)
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={"detail": "Internal server error"},
    )

@app.get("/health", tags=["health"])
async def health_check():
    return {"status": "ok"}


# Подключаем все CRUD-роутеры:

""" app.include_router(
    create_crud_router(
        prefix="/users", tags=["users"],
        service=UsersService(),
        create_schema=UserCreate, read_schema=UserRead, update_schema=UserUpdate,
    ),
    prefix=API_PREFIX,
)
app.include_router(users_router, prefix=API_PREFIX) """
app.include_router(users_router, prefix=API_PREFIX)

app.include_router(
    create_crud_router(
        prefix="/achievements", tags=["achievements"],
        service=AchievementsService(),
        create_schema=AchievementCreate, read_schema=AchievementRead, update_schema=AchievementUpdate,
    ),
    prefix=API_PREFIX,
)
app.include_router(courses_extra_router, prefix=API_PREFIX)
app.include_router(
    create_crud_router(
        prefix="/courses", tags=["courses"],
        service=CoursesService(),
        create_schema=CourseCreate, read_schema=CourseRead, update_schema=CourseUpdate,
        # DELETE курса обслуживает courses_extra.delete_course_endpoint (tsk-121):
        # отказ 409 при наличии связей / каскад по ?cascade=true. Generic-delete отключён.
        include_delete=False,
    ),
    prefix=API_PREFIX,
)

app.include_router(
    create_crud_router(
        prefix="/difficulty-levels", tags=["difficulty_levels"],
        service=DifficultyLevelsService(),
        create_schema=DifficultyLevelCreate, read_schema=DifficultyLevelRead, update_schema=DifficultyLevelUpdate,
    ),
    prefix=API_PREFIX,
)

# `/roles/catalog` объявлен ДО общего CRUD: иначе литеральный путь уйдёт в
# `/roles/{item_id}` и упадёт на попытке прочитать «catalog» числом.
app.include_router(roles_catalog_router, prefix=API_PREFIX)

app.include_router(
    create_crud_router(
        prefix="/roles", tags=["roles"],
        service=RolesService(),
        create_schema=RoleCreate, read_schema=RoleRead, update_schema=RoleUpdate,
    ),
    prefix=API_PREFIX,
)

# Сначала подключаем materials_extra (маршруты /materials/search, /materials/upload и т.д.),
# чтобы они матчились раньше CRUD /materials/{item_id} — иначе "search" воспринимается как item_id.
app.include_router(materials_extra_router, prefix=API_PREFIX)
app.include_router(
    create_crud_router(
        prefix="/materials", tags=["materials"],
        service=MaterialsService(),
        create_schema=MaterialCreate, read_schema=MaterialRead, update_schema=MaterialUpdate,
    ),
    prefix=API_PREFIX,
)

# Бизнес-операции с сообщениями (send/reply/forward и т.п.)
app.include_router(messages_extra_router, prefix=API_PREFIX)

app.include_router(
    create_crud_router(
        prefix="/messages", tags=["messages"],
        service=MessagesService(),
        create_schema=MessageCreate, read_schema=MessageRead, update_schema=MessageUpdate,
    ),
    prefix=API_PREFIX,
)


app.include_router(
    create_crud_router(
        prefix="/notifications", tags=["notifications"],
        service=NotificationsService(),
        create_schema=NotificationCreate, read_schema=NotificationRead, update_schema=NotificationUpdate,
    ),
    prefix=API_PREFIX,
)

app.include_router(
    create_crud_router(
        prefix="/social-posts", tags=["social_posts"],
        service=SocialPostsService(),
        create_schema=SocialPostCreate, read_schema=SocialPostRead, update_schema=SocialPostUpdate,
    ),
    prefix=API_PREFIX,
)
app.include_router(tasks_extra_router, prefix=API_PREFIX)
# tsk-590: до generic CRUD `/tasks/{task_id}` — иначе `{task_id}` съедает и
# слово `grading-criteria`, и адреса очереди вычитки отвечают 422 «не удалось
# разобрать строку как число» (тот же класс, что мёртвый `/tasks/search`,
# tsk-493).
app.include_router(grading_criteria_router, prefix=API_PREFIX)
# tsk-1220: тоже до generic CRUD `/tasks/{task_id}` — по той же причине.
app.include_router(hint_drafts_router, prefix=API_PREFIX)
app.include_router(
    create_crud_router(
        prefix="/tasks", tags=["tasks"],
        service=TasksService(),
        create_schema=TaskCreate, read_schema=TaskRead, update_schema=TaskUpdate,
        # tsk-1388: правка условия/правила через общий PUT — ручная правка
        manual_edit_fields=frozenset({"task_content", "solution_rules"}),
    ),
    prefix=API_PREFIX,
)


# UserAchievements (composite PK: user_id + achievement_id)
app.include_router(user_achievements_router, prefix=API_PREFIX)


# UserCourses (composite PK: user_id + course_id)
app.include_router(user_courses_router, prefix=API_PREFIX)
app.include_router(user_courses_extra_router, prefix=API_PREFIX)


# Регистрируем extra_router ПЕРЕД CRUD роутером, чтобы специфичные маршруты не перехватывались CRUD
app.include_router(task_results_extra_router, prefix=API_PREFIX)
app.include_router(
    create_crud_router(
        prefix="/task-results", tags=["task_results"],
        service=TaskResultsService(),
        create_schema=TaskResultCreate, read_schema=TaskResultRead, update_schema=TaskResultUpdate,
    ),
    prefix=API_PREFIX,
)

# User ←→ Roles
app.include_router(user_roles_router, prefix=API_PREFIX)

# Student ↔ Teacher
app.include_router(student_teacher_links_router, prefix=API_PREFIX)

# Teacher ↔ Courses
from app.api.v1.teacher_courses import router as teacher_courses_router
app.include_router(teacher_courses_router, prefix=API_PREFIX)

# Зависимости и заявки на доступ к ролям
app.include_router(course_dependencies_router, prefix=API_PREFIX)
# tsk-1249: индивидуальный курс ученику с замком на основные курсы.
app.include_router(individual_courses_router, prefix=API_PREFIX)

app.include_router(access_requests_router, prefix=API_PREFIX)

app.include_router(meta_tasks_router, prefix=API_PREFIX)

app.include_router(checking_router, prefix=API_PREFIX)

app.include_router(attempts_router, prefix=API_PREFIX)
app.include_router(learning_router, prefix=API_PREFIX)
app.include_router(teacher_learning_router, prefix=API_PREFIX)
app.include_router(teacher_workload_router, prefix=API_PREFIX)
app.include_router(teacher_help_requests_router, prefix=API_PREFIX)
app.include_router(teacher_reviews_router, prefix=API_PREFIX)

# Назначение курсов ученику учителем (tsk-031)
from app.api.v1.teacher_assignments import router as teacher_assignments_router
app.include_router(teacher_assignments_router, prefix=API_PREFIX)

# Штатная правка прогресса ученика преподавателем (tsk-297)
from app.api.v1.teacher_progress import router as teacher_progress_router
app.include_router(teacher_progress_router, prefix=API_PREFIX)

# tsk-741: домашняя работа — выдача, состав, срок, выполнение.
from app.api.v1.homework import router as homework_router
app.include_router(homework_router, prefix=API_PREFIX)

# История выполнения задания учеником для преподавателя (tsk-349)
from app.api.v1.teacher_task_history import router as teacher_task_history_router
app.include_router(teacher_task_history_router, prefix=API_PREFIX)
from app.api.v1.dependency_locks import router as dependency_locks_router
app.include_router(dependency_locks_router, prefix=API_PREFIX)
from app.api.v1.student_achievements import router as student_achievements_router
app.include_router(student_achievements_router, prefix=API_PREFIX)  # tsk-997

# tsk-1255: импорт урока из файлов автора (разбор → черновик → публикация)
from app.api.v1.lesson_imports import router as lesson_imports_router
app.include_router(lesson_imports_router, prefix=API_PREFIX)

# tsk-1024: расхождение ручной цены и расписания — сигнал персоналу
from app.api.v1.price_schedule_mismatches import router as price_schedule_mismatches_router
app.include_router(price_schedule_mismatches_router, prefix=API_PREFIX)

# Поиск задания в кабинете преподавателя по номеру/тексту (tsk-353)
from app.api.v1.teacher_task_search import router as teacher_task_search_router
app.include_router(teacher_task_search_router, prefix=API_PREFIX)

# Лента активности учеников для преподавателя (tsk-408)
from app.api.v1.teacher_activity_feed import router as teacher_activity_feed_router
app.include_router(teacher_activity_feed_router, prefix=API_PREFIX)

# tsk-742: кураторство — доска куратора, раскладка, недельный отчёт.
from app.api.v1.curator import router as curator_router
app.include_router(curator_router, prefix=API_PREFIX)

# Upsert правил назначения из публикатора (tsk-120, ADR-0042)
from app.api.v1.assignment_rules_admin import router as assignment_rules_admin_router
app.include_router(assignment_rules_admin_router, prefix=API_PREFIX)

# SPW auth — Phase Y-1
from app.api.v1.auth.magic_link import router as magic_link_router
from app.api.v1.auth.tg import router as tg_router
from app.api.v1.auth.vk import router as vk_router
from app.api.v1.auth.session import router as session_router
from app.api.v1.auth.link_token import router as link_token_router
from app.api.v1.auth.admin_login_link import router as admin_login_link_router
from app.api.v1.me import router as me_router
from app.api.v1.me_notifications import router as me_notifications_router
from app.api.v1.embed_api import router as embed_router
from app.api.v1.learning_guest import router as learning_guest_router
from app.api.v1.guest_quiz import router as guest_quiz_router
from app.api.v1.me_quiz_funnel import router as me_quiz_funnel_router
from app.api.v1.guest_funnel import router as guest_funnel_router
from app.api.v1.guest_diagnostic import router as guest_diagnostic_router
from app.api.v1.auth.test_session import router as auth_test_session_router

app.include_router(magic_link_router, prefix=API_PREFIX)
app.include_router(tg_router, prefix=API_PREFIX)
app.include_router(vk_router, prefix=API_PREFIX)
app.include_router(session_router, prefix=API_PREFIX)
app.include_router(link_token_router, prefix=API_PREFIX)
app.include_router(admin_login_link_router, prefix=API_PREFIX)
app.include_router(me_router, prefix=API_PREFIX)
app.include_router(me_notifications_router, prefix=API_PREFIX)
# Phase Y-5: embed-api без /api/v1 префикса (display-only iframe surface)
app.include_router(embed_router)
app.include_router(learning_guest_router, prefix=API_PREFIX)
# tsk-053: квиз-лид-магнит. Регистрируется ПОСЛЕ learning_guest, но затенения нет:
# у того все пути литеральные (/session, /attempts, /task/{id}, /courses/{uid}),
# ветка /quiz/* с ними не пересекается.
app.include_router(guest_quiz_router, prefix=API_PREFIX)
app.include_router(me_quiz_funnel_router, prefix=API_PREFIX)  # tsk-1139
app.include_router(guest_funnel_router, prefix=API_PREFIX)  # tsk-1139
# tsk-053 фаза 2: ЕГЭ-диагностика. Ветка /diagnostic/* с квизовой не пересекается.
app.include_router(guest_diagnostic_router, prefix=API_PREFIX)
app.include_router(auth_test_session_router, prefix=API_PREFIX)
# tsk-1247: интерактивные тренажёры — публичные ручки за TRAINERS_ENABLED.
from app.api.v1.trainers import router as trainers_router  # noqa: E402
app.include_router(trainers_router, prefix=API_PREFIX)
# tsk-1524: карта прогресса ЕГЭ/ОГЭ за EXAM_PROGRESS_ENABLED.
from app.api.v1.exam_progress import router as exam_progress_router  # noqa: E402
app.include_router(exam_progress_router, prefix=API_PREFIX)

# Phase Y-6: methodist escalations
from app.api.v1.methodist_escalations import router as methodist_escalations_router
app.include_router(methodist_escalations_router, prefix=API_PREFIX)
from app.api.v1.admin_new_users import router as admin_new_users_router
app.include_router(admin_new_users_router, prefix=API_PREFIX)

# tsk-303 Поток B: обращения о проблемах системы/контента и идеи фич
from app.api.v1.feedback_reports import router as feedback_reports_router
app.include_router(feedback_reports_router, prefix=API_PREFIX)

# tsk-428 (Календарь LMS Фаза 1): admin-расписание (operating-hours, lesson-slots)
from app.api.v1.lesson_calendar_admin import router as lesson_calendar_admin_router
app.include_router(lesson_calendar_admin_router, prefix=API_PREFIX)
from app.api.v1.schedule_groups import router as schedule_groups_router  # tsk-1124
app.include_router(schedule_groups_router, prefix=API_PREFIX)

# tsk-429 (Календарь LMS Фаза 2): явка ученика (attendance, /me/lesson-occurrences)
from app.api.v1.lesson_occurrences import router as lesson_occurrences_router
app.include_router(lesson_occurrences_router, prefix=API_PREFIX)

# tsk-430 (Календарь LMS Фаза 3): панель преподавателя (attendance, add-student)
from app.api.v1.teacher_lesson_occurrences import router as teacher_lesson_occurrences_router
app.include_router(teacher_lesson_occurrences_router, prefix=API_PREFIX)

# tsk-431 (Календарь LMS Фаза 4): pending lesson_reminder для TG_LMS student-поллера
from app.api.v1.student_lesson_reminders import router as student_lesson_reminders_router
app.include_router(student_lesson_reminders_router, prefix=API_PREFIX)

# tsk-494 (дашборд ученика — данные/API для будущего кабинета родителя tsk-478)
from app.api.v1.student_dashboard import router as student_dashboard_router
app.include_router(student_dashboard_router, prefix=API_PREFIX)

# tsk-478 (кабинет родителя): связка родитель↔ученик
from app.api.v1.parent_student_links import router as parent_student_links_router
app.include_router(parent_student_links_router, prefix=API_PREFIX)

# tsk-498 (родительская ссылка без регистрации): выдача/отзыв + публичный дашборд
from app.api.v1.parent_access_links import (
    public_router as parent_access_links_public_router,
    router as parent_access_links_router,
)
app.include_router(parent_access_links_router, prefix=API_PREFIX)
app.include_router(parent_access_links_public_router, prefix=API_PREFIX)

# tsk-505 (кабинет маркетолога): тарифы курсов и расчётная цена ученика
from app.api.v1.marketer_pricing import router as marketer_pricing_router
app.include_router(marketer_pricing_router, prefix=API_PREFIX)

# tsk-506 (кабинет маркетолога): мини-CRM лидов + узкий поиск учеников для привязки
from app.api.v1.marketer_leads import router as marketer_leads_router
app.include_router(marketer_leads_router, prefix=API_PREFIX)

# tsk-718: служебный вход лидов для соседних систем (переписка Авито).
# Отдельно от кабинета: кабинет закрыт для сервисных ключей, а машине нужен
# идемпотентный вход по паре «источник + внешний номер человека».
from app.api.v1.integrations_leads import router as integrations_leads_router
app.include_router(integrations_leads_router, prefix=API_PREFIX)
from app.api.v1.integrations_quiz_funnel import router as integrations_quiz_funnel_router
app.include_router(integrations_quiz_funnel_router, prefix=API_PREFIX)  # tsk-1139
from app.api.v1.tg_deep_link import bot_router as tg_link_bot_router, me_router as tg_link_me_router
app.include_router(tg_link_me_router, prefix=API_PREFIX)  # tsk-1253
app.include_router(tg_link_bot_router, prefix=API_PREFIX)  # tsk-1253
from app.api.v1.messenger_link import hook_router as messenger_hook_router, me_router as messenger_me_router
app.include_router(messenger_me_router, prefix=API_PREFIX)  # tsk-1253, этап Б
app.include_router(messenger_hook_router, prefix=API_PREFIX)  # tsk-1253, этап Б
from app.api.v1.messenger_link import staff_router as messenger_staff_router
app.include_router(messenger_staff_router, prefix=API_PREFIX)  # tsk-1398, срочная связь
from app.api.v1.messenger_link import student_bot_router as messenger_bot_router
app.include_router(messenger_bot_router, prefix=API_PREFIX)  # tsk-1398, сообщения из бота TG

# tsk-301 Фаза 9: управление тарифами персоналом (marketer/admin, преподавателю нельзя)
from app.api.v1.subscriptions import router as subscriptions_router
app.include_router(subscriptions_router, prefix=API_PREFIX)

# tsk-511/512 (кабинет маркетолога): помесячные начисления и ручная цена ученика
from app.api.v1.marketer_charges import router as marketer_charges_router
app.include_router(marketer_charges_router, prefix=API_PREFIX)

# tsk-010 (приём оплаты): чек от ученика/родителя и очередь подтверждения
from app.api.v1.me_payments import router as me_payments_router
app.include_router(me_payments_router, prefix=API_PREFIX)

from app.api.v1.marketer_payments import router as marketer_payments_router
app.include_router(marketer_payments_router, prefix=API_PREFIX)

# tsk-925 (кабинет маркетолога): дашборд главной страницы — шесть KPI-плиток
from app.api.v1.marketer_dashboard import router as marketer_dashboard_router
app.include_router(marketer_dashboard_router, prefix=API_PREFIX)

# tsk-010: оплата картой и приём уведомлений от платёжного сервиса.
# Адрес уведомлений открыт (сервис стучится без нашей сессии) — защита в том,
# что зачисление идёт только по перезапросу платежа у самого сервиса.
from app.api.v1.payments_gateway import router as payments_gateway_router
app.include_router(payments_gateway_router, prefix=API_PREFIX)

# tsk-1254: покупка курса целиком и срок доступа (за рубильником COURSE_PURCHASE_ENABLED).
from app.api.v1.course_purchases import router as course_purchases_router
app.include_router(course_purchases_router, prefix=API_PREFIX)

# tsk-010: оплата родителем по гостевой ссылке (без входа). Публичный контур,
# защита — сверка начисления с учеником из ссылки + ограничение частоты.
from app.api.v1.public_parent_payments import router as public_parent_payments_router
app.include_router(public_parent_payments_router, prefix=API_PREFIX)

# tsk-010: ручная отметка оплаты в карточке ученика (методист/маркетолог/админ).
from app.api.v1.staff_payments import router as staff_payments_router
app.include_router(staff_payments_router, prefix=API_PREFIX)

# tsk-513 (кабинет методиста): перерывы ученика — гасят занятия и влияют на цену
from app.api.v1.methodist_breaks import router as methodist_breaks_router
app.include_router(methodist_breaks_router, prefix=API_PREFIX)

# tsk-888: сводный счётчик «уделить время»/«пора усложнить» по школе за период
from app.api.v1.methodist_attention_summary import router as methodist_attention_summary_router
app.include_router(methodist_attention_summary_router, prefix=API_PREFIX)

# tsk-1500: ручные разблокировки жёсткой последовательности подкурсов
from app.api.v1.methodist_progression import router as methodist_progression_router
app.include_router(methodist_progression_router, prefix=API_PREFIX)

# tsk-1516: дашборд методиста по ученикам (посещаемость/трудности/скорость/ДЗ)
from app.api.v1.methodist_students_dashboard import router as methodist_students_dashboard_router
app.include_router(methodist_students_dashboard_router, prefix=API_PREFIX)

# tsk-929: форма захвата заявки на продающих лендингах сайта — перед переходом
# в Telegram, а не вместо него. Публичный контур без гостевой сессии, защита —
# rate-limit по IP + honeypot.
from app.api.v1.public_leads import router as public_leads_router
app.include_router(public_leads_router, prefix=API_PREFIX)

# tsk-1070: публичная цена курса для движка лендингов сайта (только чтение,
# без авторизации — кабинет маркетолога сервисный ключ не пускает намеренно).
from app.api.v1.public_course_offer import router as public_course_offer_router
app.include_router(public_course_offer_router, prefix=API_PREFIX)

# tsk-182: учебный полигон QA — только ветка `poligon`, никогда не мержится в main.
from app.api.v1.poligon import router as poligon_router
app.include_router(poligon_router, prefix=API_PREFIX)

# tsk-110 ADR-0040: CAS media endpoint (публичный, без auth)
app.include_router(media_router, prefix=API_PREFIX)
app.include_router(ai_tutor_router, prefix=API_PREFIX)  # tsk-572: ИИ-наставник
app.include_router(learning_gaps_router, prefix=API_PREFIX)  # tsk-572: сигналы повторения

# tsk-577: обзор освоения по ВСЕМ темам для методиста (не только провалы).
from app.api.v1.topic_mastery import router as topic_mastery_router
app.include_router(topic_mastery_router, prefix=API_PREFIX)

# tsk-674 фаза 1: пожелания ученика по осеннему расписанию + охват опроса.
from app.api.v1.schedule_preferences import router as schedule_preferences_router
app.include_router(schedule_preferences_router, prefix=API_PREFIX)

# tsk-674 фаза 2: помощник вёрстки — спрос по часам, предложение сетки, применение.
from app.api.v1.schedule_plan import router as schedule_plan_router
app.include_router(schedule_plan_router, prefix=API_PREFIX)

# tsk-674 фаза 3: запись нового ученика в свободные слоты и заявки «не нашёл время».
from app.api.v1.schedule_booking import router as schedule_booking_router
app.include_router(schedule_booking_router, prefix=API_PREFIX)

# tsk-674 фаза 1: суточный проход напоминаний тем, кто пожеланий не оставил.
# Кладёт строку в inbox — оттуда её видит и кабинет, и student-бот TG_LMS.
from app.services import schedule_preference_reminder_service as _pref_reminder


@app.on_event("startup")
async def _start_schedule_preference_reminders() -> None:
    try:
        _pref_reminder.start_scheduler()
    except Exception:
        logger.exception("tsk-674: не удалось запустить напоминания о пожеланиях")


@app.on_event("shutdown")
async def _stop_schedule_preference_reminders() -> None:
    try:
        _pref_reminder.stop_scheduler()
    except Exception:
        logger.exception("tsk-674: не удалось остановить напоминания о пожеланиях")


# tsk-1177: мягкий возврат затихших учеников. Рубильник REENGAGE_NUDGE_ENABLED
# (по умолчанию выключен) проверяется внутри start_scheduler.
from app.services import reengage_nudge_service as _reengage_nudge


@app.on_event("startup")
async def _start_reengage_nudge() -> None:
    try:
        _reengage_nudge.start_scheduler()
    except Exception:
        logger.exception("tsk-1177: не удалось запустить мягкий возврат")


@app.on_event("shutdown")
async def _stop_reengage_nudge() -> None:
    try:
        _reengage_nudge.stop_scheduler()
    except Exception:
        logger.exception("tsk-1177: не удалось остановить мягкий возврат")


# Phase Y-6: APScheduler для escalation cron (review-loop).
# Multi-worker safe через PG advisory lock внутри tick'а.
from app.services import escalation_service as _y6_escalation_service


@app.on_event("startup")
async def _start_y6_escalation_scheduler() -> None:
    try:
        _y6_escalation_service.start_scheduler()
    except Exception:
        logger.exception("Y-6: failed to start escalation scheduler")


@app.on_event("shutdown")
async def _stop_y6_escalation_scheduler() -> None:
    try:
        _y6_escalation_service.stop_scheduler()
    except Exception:
        logger.exception("Y-6: failed to stop escalation scheduler")


# tsk-428 (Календарь LMS Фаза 1): APScheduler для генератора lesson_occurrence.
# Тот же multi-worker-safe паттерн (PG advisory lock), отдельный lock-ключ.
from app.services import lesson_occurrence_generator_service as _lesson_calendar_service


@app.on_event("startup")
async def _start_learning_gaps_scheduler() -> None:
    """tsk-572: суточный проход датчика учебных пробелов."""
    try:
        _learning_gaps_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-572: не удалось запустить проход датчика пробелов")


@app.on_event("shutdown")
async def _stop_learning_gaps_scheduler() -> None:
    try:
        _learning_gaps_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-572: не удалось остановить проход датчика пробелов")


# tsk-596: декоратор ниже был потерян коммитом 066002e (tsk-572, фаза 7) —
# новый обработчик вставили ровно между `@app.on_event("startup")` и этой
# функцией, из-за чего генератор занятий на старте не поднимался вовсе.
@app.on_event("startup")
async def _start_lesson_occurrence_generator_scheduler() -> None:
    try:
        _lesson_calendar_service.start_scheduler()
    except Exception:
        logger.exception("tsk-428: failed to start lesson_occurrence_generator scheduler")


@app.on_event("shutdown")
async def _stop_lesson_occurrence_generator_scheduler() -> None:
    try:
        _lesson_calendar_service.stop_scheduler()
    except Exception:
        logger.exception("tsk-428: failed to stop lesson_occurrence_generator scheduler")


# tsk-429 (Календарь LMS Фаза 2): APScheduler для reminder + auto-no_show.
from app.services import lesson_attendance_cron_service as _lesson_attendance_cron_service


@app.on_event("startup")
async def _start_lesson_attendance_scheduler() -> None:
    try:
        _lesson_attendance_cron_service.start_scheduler()
    except Exception:
        logger.exception("tsk-429: failed to start lesson_attendance scheduler")


@app.on_event("shutdown")
async def _stop_lesson_attendance_scheduler() -> None:
    try:
        _lesson_attendance_cron_service.stop_scheduler()
    except Exception:
        logger.exception("tsk-429: failed to stop lesson_attendance scheduler")


# tsk-521: проверка целостности ссылок на файлы в контенте. Тот же
# multi-worker-safe паттерн (PG advisory lock), отдельный lock-ключ.
from app.services import link_audit_service as _link_audit_service


@app.on_event("startup")
async def _start_link_audit_scheduler() -> None:
    try:
        _link_audit_service.start_scheduler()
    except Exception:
        logger.exception("tsk-521: failed to start link_audit scheduler")


@app.on_event("shutdown")
async def _stop_link_audit_scheduler() -> None:
    try:
        _link_audit_service.stop_scheduler()
    except Exception:
        logger.exception("tsk-521: failed to stop link_audit scheduler")


# tsk-593: суточная проверка вложений — «ссылка есть, файла в хранилище нет».
# Тот же multi-worker-safe паттерн (PG advisory lock), отдельный lock-ключ.
from app.services import attachment_audit_service as _attachment_audit_service


@app.on_event("startup")
async def _start_attachment_audit_scheduler() -> None:
    try:
        _attachment_audit_service.start_scheduler()
    except Exception:
        logger.exception("tsk-593: failed to start attachment_audit scheduler")


@app.on_event("shutdown")
async def _stop_attachment_audit_scheduler() -> None:
    try:
        _attachment_audit_service.stop_scheduler()
    except Exception:
        logger.exception("tsk-593: failed to stop attachment_audit scheduler")


# tsk-541: фоновый пересчёт student_course_state для целей course_dependencies
# (подкурсов, никогда не покрытых resolve_next_item/manual_progress_service).
# Тот же multi-worker-safe паттерн (PG advisory lock), отдельный lock-ключ.
from app.services import course_dependency_state_cron_service as _course_dep_state_cron


@app.on_event("startup")
async def _start_course_dependency_state_scheduler() -> None:
    try:
        _course_dep_state_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-541: failed to start course_dependency_state scheduler")


@app.on_event("shutdown")
async def _stop_course_dependency_state_scheduler() -> None:
    try:
        _course_dep_state_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-541: failed to stop course_dependency_state scheduler")


# tsk-1361: фоновая сверка переопределений обязательности (фаза А — тень).
from app.services import requirement_override_sync_cron_service as _req_override_cron


@app.on_event("startup")
async def _start_requirement_override_scheduler() -> None:
    try:
        _req_override_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-1361: failed to start requirement_override_sync scheduler")


@app.on_event("shutdown")
async def _stop_requirement_override_scheduler() -> None:
    try:
        _req_override_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-1361: failed to stop requirement_override_sync scheduler")


# tsk-591: простой ученика во время занятия — сигнал преподавателю (событие в
# ленту + уведомление). Тот же multi-worker-safe паттерн, отдельный lock-ключ.
from app.services import lesson_idle_cron_service as _lesson_idle_cron


@app.on_event("startup")
async def _start_lesson_idle_scheduler() -> None:
    try:
        _lesson_idle_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-591: не удалось запустить тик простоя на занятии")


@app.on_event("shutdown")
async def _stop_lesson_idle_scheduler() -> None:
    try:
        _lesson_idle_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-591: не удалось остановить тик простоя на занятии")


# tsk-1536: материализованный вердикт «успевает к экзамену» для дашборда
# методиста. Расчёт живёт только в этом тике (два инцидента 504 от in-request
# и фонового прогрева внутри запроса). Тот же multi-worker-safe паттерн,
# отдельный lock-ключ.
from app.services import methodist_readiness_cron_service as _readiness_cron


@app.on_event("startup")
async def _start_methodist_readiness_scheduler() -> None:
    try:
        _readiness_cron.start_scheduler()
    except Exception:
        logger.exception(
            "tsk-1536: не удалось запустить пересчёт readiness методиста"
        )


@app.on_event("shutdown")
async def _stop_methodist_readiness_scheduler() -> None:
    try:
        _readiness_cron.stop_scheduler()
    except Exception:
        logger.exception(
            "tsk-1536: не удалось остановить пересчёт readiness методиста"
        )


# tsk-032: фиксация вех удержания (`user_achievements`). Сама недельная серия
# считается на лету при чтении и от тика НЕ зависит — тик только проставляет
# earned_at выполненным вехам. Тот же multi-worker-safe паттерн, отдельный ключ.
from app.services import retention_achievements_cron_service as _retention_cron


@app.on_event("startup")
async def _start_retention_achievements_scheduler() -> None:
    try:
        _retention_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-032: failed to start retention_achievements scheduler")


@app.on_event("shutdown")
async def _stop_retention_achievements_scheduler() -> None:
    try:
        _retention_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-032: failed to stop retention_achievements scheduler")


# tsk-742: недельный отчёт по активности кураторов. Планировщик просыпается
# каждый час, отправляет только в понедельник утром и только при включённом
# рубильнике `curator_weekly_report_enabled` (по умолчанию выключен).
from app.services import curator_report_cron_service as _curator_report_cron


@app.on_event("startup")
async def _start_curator_report_scheduler() -> None:
    try:
        _curator_report_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-742: не удалось поднять планировщик отчёта кураторства")


@app.on_event("shutdown")
async def _stop_curator_report_scheduler() -> None:
    try:
        _curator_report_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-742: не удалось остановить планировщик отчёта кураторства")


# tsk-302 этап 3: фоновая оценка кода ученика (чистота + признак ИИ-авторства).
# Приём ответа только помечает работу `pending`, считает этот тик — вызов модели
# слишком долгий для пользовательского пути. Тот же multi-worker-safe паттерн
# (PG advisory lock), отдельный lock-ключ.
from app.services import code_review_cron_service as _code_review_cron


@app.on_event("startup")
async def _start_code_review_scheduler() -> None:
    try:
        _code_review_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-302: failed to start code_review scheduler")


@app.on_event("shutdown")
async def _stop_code_review_scheduler() -> None:
    try:
        _code_review_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-302: failed to stop code_review scheduler")


# tsk-678: еженедельная проверка боевых цепочек моделей. Стенд сравнения моделей
# назывался периодическим с самого начала, но запускать его было некому — обе
# аварии 25.08 (мёртвая цепочка наставника, запасные судьи, которых нет) нашёл
# человек, полезший разбираться по другому поводу. Замок между воркерами здесь
# НЕ берётся намеренно: порядок очереди живёт в памяти процесса, см. модуль.
from app.services import llm_chain_check_cron_service as _llm_chain_check


@app.on_event("startup")
async def _start_llm_chain_check_scheduler() -> None:
    try:
        _llm_chain_check.start_scheduler()
    except Exception:
        logger.exception("tsk-678: failed to start llm_chain_check scheduler")


@app.on_event("shutdown")
async def _stop_llm_chain_check_scheduler() -> None:
    try:
        _llm_chain_check.stop_scheduler()
    except Exception:
        logger.exception("tsk-678: failed to stop llm_chain_check scheduler")


# tsk-596: суточный пересчёт текущего месяца начислений + страж «ходит, но не
# выставлен». До него строка месяца появлялась только при правке расписания
# или по кнопке в кабинете маркетолога, то есть первого числа не появлялась.
# Тот же multi-worker-safe паттерн (PG advisory lock), отдельный lock-ключ.
from app.services import charge_cron_service as _charge_cron


@app.on_event("startup")
async def _start_charge_cron_scheduler() -> None:
    try:
        _charge_cron.start_scheduler()
    except Exception:
        logger.exception("tsk-596: не удалось запустить автопересчёт начислений")


@app.on_event("shutdown")
async def _stop_charge_cron_scheduler() -> None:
    try:
        _charge_cron.stop_scheduler()
    except Exception:
        logger.exception("tsk-596: не удалось остановить автопересчёт начислений")

# tsk-1637: суточное напоминание ученикам без привязанного мессенджера — личное
# сообщение в чат LMS (messages). Multi-worker-safe через PG advisory lock.
from app.services import messenger_connect_reminder_service as _messenger_reminder


@app.on_event("startup")
async def _start_messenger_reminder_scheduler() -> None:
    try:
        _messenger_reminder.start_scheduler()
    except Exception:
        logger.exception("tsk-1637: не удалось запустить напоминания о подключении мессенджера")


@app.on_event("shutdown")
async def _stop_messenger_reminder_scheduler() -> None:
    try:
        _messenger_reminder.stop_scheduler()
    except Exception:
        logger.exception("tsk-1637: не удалось остановить напоминания о подключении мессенджера")


# tsk-1637: список учеников без мессенджера для методиста (пометка по запросу;
# бэйдж в карточке — отдельная фронт-задача SPW).
from app.api.v1.methodist_messenger import router as methodist_messenger_router

app.include_router(methodist_messenger_router, prefix=API_PREFIX)

# tsk-721: настройки школы, выбранные администратором в кабинете. Читаются в
# память при старте и обновляются фоном раз в минуту, чтобы правка порога
# действовала без перезапуска (сам сохраняющий процесс видит её сразу).
from app.core import settings_store as _settings_store
from app.api.v1.system_settings import router as system_settings_router

app.include_router(system_settings_router, prefix=API_PREFIX)

# tsk-755: попытки входа на адреса, которых нет ни у кого. Раньше их видел
# только тот, кто догадался сходить запросом в базу.
from app.api.v1.auth_signals import router as auth_signals_router

app.include_router(auth_signals_router, prefix=API_PREFIX)

# tsk-652: сводка «требует внимания» для преподавателя (gap-сигналы +
# непрочитанные student_idle/lesson_missed) — источник для push-хука в TG_LMS.
from app.api.v1.teacher_attention import router as teacher_attention_router

app.include_router(teacher_attention_router, prefix=API_PREFIX)


@app.on_event("startup")
async def _load_school_settings() -> None:
    # load_once не бросает наружу: не прочиталась таблица — школа работает на
    # переменных окружения и умолчаниях, как до задачи.
    await _settings_store.load_once()
    try:
        _settings_store.start_refresh_loop()
    except Exception:
        logger.exception("tsk-721: не удалось запустить обновление настроек школы")


@app.on_event("shutdown")
async def _stop_school_settings_refresh() -> None:
    try:
        _settings_store.stop_refresh_loop()
    except Exception:
        logger.exception("tsk-721: не удалось остановить обновление настроек школы")
