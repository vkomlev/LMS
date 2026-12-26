"""Сервис /me — identities, прогресс по курсам, last-position, streak (Phase Y-3).

См. tech-spec Y-3 (LMS backend) §5.1-5.4, §7.6.
TZ-handling: streak compute ВСЕГДА в Europe/Moscow на стороне сервера; SPW
отображает значения как есть, без TZ-конверсии (см. tech-spec §4 и §5.4).
"""
import logging
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.identity_link import IdentityLink
from app.models.users import Users
from app.schemas.task_content import QUIZ_TASK_TYPES
# tsk-692: правило «добавленное после прохождения темы приходит рекомендуемым»
# — общая функция для движка и кабинета, чтобы карточка курса, программа курса
# и «следующий шаг» считали долг одинаково.
from app.services.content_grace_service import compute_graced_items, done_among
from app.services.requirement_override_service import reason_payload, resolve_levels
from app.services.trainers_service import trainers_enabled
from app.services.node_sequence import (
    anchor_of,
    in_after_part,
    in_tail,
    syllabus_tail_after_children_enabled,
    node_sequence,
    node_sequence_enabled,
)
from app.services.transparent_subcourse import absorbed_in_tree, task_key
# Y-3.2 (S3-A4): единая точка правды — учебный движок.
from app.services.learning_engine_service import PASS_THRESHOLD_RATIO, is_mentor_reviewed
# tsk-656: единственное место, где живёт правило «это реальная сдача ученика»,
# а не отметка преподавателя. Копировать условие сюда нельзя — разъедется.
from app.services.learning_gaps_service import (
    learning_path_results_filter,
    own_activity_results_filter,
    real_student_material_filter,
    real_student_results_filter,
)
from app.utils.task_title import clean_stem_text, humanize_task_title
from app.services import review_sla
from app.services.teacher_queue_service import mandatory_review_sql

logger = logging.getLogger(__name__)

IdentityKind = Literal["email", "tg", "vk"]


def mask_value(kind: IdentityKind, value: str) -> str:
    """Маскирование identity value для публичного response.

    Правила (см. tech-spec §5.1):
    - email → первые 3 + '***' + '@<домен>'; если local короче 3 → '***@<домен>'
    - tg → '***' + последние 4 символа
    - vk → первые 8 символов + '...' (если value длиннее 8; иначе как есть)
    """
    if kind == "email":
        if "@" not in value:
            return (value[:3] + "***") if len(value) >= 3 else "***"
        local, domain = value.split("@", 1)
        if len(local) >= 3:
            return f"{local[:3]}***@{domain}"
        return f"***@{domain}"
    if kind == "tg":
        return f"***{value[-4:]}" if len(value) >= 4 else f"***{value}"
    if kind == "vk":
        return f"{value[:8]}..." if len(value) > 8 else value
    return value


# ── /me профиль: full_name (tsk-223) ─────────────────────────────────────────

async def get_full_name(db: AsyncSession, user_id: int) -> str | None:
    """Вернуть `users.full_name` пользователя (или None, если не задан/нет строки).

    Тонкий read-метод для `GET /me`: `CurrentUser` не несёт ФИО, поэтому имя
    подгружается из БД отдельным запросом одной колонки.
    """
    result = await db.execute(
        select(Users.full_name).where(Users.id == user_id)
    )
    return result.scalar_one_or_none()


async def update_full_name(db: AsyncSession, user_id: int, full_name: str) -> str:
    """Записать нормализованное ФИО в `users.full_name` (tsk-223).

    Выполняет `flush` (без commit) — commit делает вызывающий эндпоинт вместе
    с audit-событием в одной транзакции. `full_name` ожидается уже прошедшим
    через `validate_full_name`.

    Args:
        db: async session.
        user_id: ID пользователя.
        full_name: нормализованное валидное ФИО.

    Returns:
        Записанное значение `full_name`.

    Raises:
        ValueError: если пользователь не найден.
    """
    user = await db.get(Users, user_id)
    if user is None:
        raise ValueError(f"Пользователь id={user_id} не найден.")
    user.full_name = full_name
    await db.flush()
    logger.info("full_name обновлён для user_id=%s", user_id)
    return full_name


# ── /me профиль: доп. поля — категория/класс/город/tz (tsk-427) ─────────────

async def get_profile(db: AsyncSession, user_id: int) -> dict | None:
    """Профильные поля пользователя одним запросом: ФИО + доп. поля tsk-427.

    Возвращает None, если пользователь не найден (для `/me` такого не
    бывает — `current_user` уже аутентифицирован; сигнатура симметрична
    остальным read-функциям сервиса).
    """
    result = await db.execute(
        select(
            Users.full_name,
            Users.category,
            Users.school_grade,
            Users.city,
            Users.timezone,
            Users.timezone_source,
        ).where(Users.id == user_id)
    )
    row = result.one_or_none()
    if row is None:
        return None
    return {
        "full_name": row.full_name,
        "category": row.category,
        "school_grade": row.school_grade,
        "city": row.city,
        "timezone": row.timezone,
        "timezone_source": row.timezone_source,
    }


async def update_profile_extra(
    db: AsyncSession,
    user_id: int,
    *,
    category: str | None = None,
    school_grade: int | None = None,
    city: str | None = None,
    timezone_value: str | None = None,
) -> None:
    """Записать доп. поля профиля: категория/класс/город/tz (tsk-427).

    Каждый параметр — «обновить, если передан» (None = не трогать), кроме
    одного случая: смена `category` на не-«школьник» сбрасывает
    `school_grade` в NULL, даже если явно не передан — иначе запись отклонит
    `ck_users_school_grade_only_for_school_student`, а хранить устаревший
    класс от прежней категории («студент вуза», class=9) вводит в
    заблуждение.

    Args:
        db: async session.
        user_id: ID пользователя.
        category: новая категория или None (не менять).
        school_grade: новый класс (1-11, диапазон уже проверен схемой) или
            None (не менять).
        city: новый город или None (не менять).
        timezone_value: новый часовой пояс (IANA id, уже проверен схемой)
            или None (не менять).

    Raises:
        ValueError: пользователь не найден, либо `school_grade` передан для
            эффективной категории, отличной от `school_student` (эффективная
            категория — переданная в этом же вызове, иначе текущая в БД).
    """
    user = await db.get(Users, user_id)
    if user is None:
        raise ValueError(f"Пользователь id={user_id} не найден.")

    effective_category = category if category is not None else user.category
    if school_grade is not None and effective_category != "school_student":
        raise ValueError("«Класс» можно указать только для категории «школьник».")

    if category is not None:
        user.category = category
        if category != "school_student":
            user.school_grade = None
    if school_grade is not None:
        user.school_grade = school_grade
    if city is not None:
        user.city = city
    if timezone_value is not None:
        user.timezone = timezone_value
        # tsk-588: пояс, пришедший этим путём, всегда выбран человеком — и
        # профилем ученика, и карточкой в кабинете методиста правят руками.
        # Пометка защищает значение от перезаписи автозахватом браузера.
        user.timezone_source = "manual"

    await db.flush()
    logger.info("Доп. поля профиля обновлены для user_id=%s", user_id)


async def apply_browser_timezone(
    db: AsyncSession,
    user_id: int,
    timezone_value: str,
) -> tuple[str | None, bool]:
    """Записать пояс, снятый с браузера, ЕСЛИ у человека его ещё нет (tsk-588, tsk-753).

    Правило приоритета (решение оператора 2026-08-08): ручной выбор сильнее
    системного пояса устройства.

    tsk-753 сузил правило до «автозахват только заполняет пустое». Прежняя
    редакция обновляла и своё же прежнее значение — и пояс переписывался при
    входе с любого чужого или рабочего компьютера, молча. Так у преподавателя
    оказался записан Екатеринбург вместо Красноярска, а рядом со временем
    занятия ей показали «(у вас 16:00)» — она прочла это как утверждение
    платформы и решила, что сломалось время. Переезд и поездка от этого не
    теряются: расхождение кабинет показывает вопросом, и ответ человека
    приходит сюда уже как ручной выбор (`PATCH /me` → `manual`).

    - пусто → записываем, источник `auto`;
    - пояс уже есть (любой источник) → не трогаем, `applied=false`.

    Args:
        db: async session.
        user_id: ID пользователя.
        timezone_value: IANA-идентификатор, уже проверенный схемой.

    Returns:
        Пара «пояс, который теперь у пользователя» и «была ли запись».

    Raises:
        ValueError: пользователь не найден.
    """
    user = await db.get(Users, user_id)
    if user is None:
        raise ValueError(f"Пользователь id={user_id} не найден.")

    if user.timezone:
        return user.timezone, False

    user.timezone = timezone_value
    user.timezone_source = "auto"
    await db.flush()
    logger.info(
        "Часовой пояс снят с браузера для user_id=%s: %s", user_id, timezone_value
    )
    return timezone_value, True


# ── /me/identities ──────────────────────────────────────────────────────────

async def get_identities(db: AsyncSession, user_id: int) -> list[dict]:
    """Список identities пользователя с masked values, sorted by created_at ASC."""
    result = await db.execute(
        select(IdentityLink)
        .where(IdentityLink.user_id == user_id)
        # tsk-996: бэкфил M2/M6 дал identity равный created_at — добивка id.
        .order_by(IdentityLink.created_at.asc(), IdentityLink.id.asc())
    )
    items: list[dict] = []
    for link in result.scalars():
        items.append(
            {
                "kind": link.kind,
                "value_masked": mask_value(link.kind, link.value),
                "created_at": link.created_at,
                "last_used_at": link.last_used_at,
            }
        )
    return items


# ── /me/courses ─────────────────────────────────────────────────────────────

# Single-roundtrip CTE — батч-запрос по всем активным курсам пользователя,
# избегаем N+1 (см. tech-spec §5.2). Дерево курса собирается рекурсивно через
# course_parents; tasks_done считает задания с PASS по последнему результату
# (та же логика, что в learning_engine_service.compute_course_state).
_COURSES_PROGRESS_SQL = """
WITH RECURSIVE active_uc AS (
    SELECT user_id, course_id, order_number
    FROM user_courses
    WHERE user_id = :user_id AND is_active = true
),
course_trees AS (
    SELECT root.course_id AS root_course_id,
           root.course_id AS member_course_id,
           0 AS depth
    FROM active_uc root
    UNION ALL
    SELECT ct.root_course_id, cp.course_id, ct.depth + 1
    FROM course_trees ct
    JOIN course_parents cp ON cp.parent_course_id = ct.member_course_id
),
-- tsk-261 (A1, вторая часть): DISTINCT обязателен. `course_trees` — рекурсия по
-- `course_parents`, а он many-to-many: узел с несколькими родителями попадает в
-- дерево ПО СТРОКЕ НА КАЖДЫЙ ПУТЬ, а не по строке на узел. Без DISTINCT
-- `COUNT(*)` в tasks_total считал фантомы: на проде у курса 871 выходило 220
-- заданий против 172 реальных (+28%). Раздувание у «всего» и «сделано» разное,
-- поэтому процент оставался кривым даже после снятия фильтра finished_at —
-- то есть одного снятия фильтра для жалобы «неверный процент» НЕ хватало.
tasks_per_root AS (
    SELECT DISTINCT ct.root_course_id, t.id AS task_id
    FROM course_trees ct
    JOIN tasks t ON t.course_id = ct.member_course_id
    WHERE t.is_active = true
      AND t.requirement_level IN ('required', 'skippable')
),
materials_per_root AS (
    SELECT DISTINCT ct.root_course_id, m.id AS material_id
    FROM course_trees ct
    JOIN materials m ON m.course_id = ct.member_course_id
    WHERE m.is_active = true
      AND m.requirement_level IN ('required', 'skippable')
),
-- tsk-261 (A1): фильтра `a.finished_at IS NOT NULL` здесь БЫТЬ НЕ ДОЛЖНО.
-- `attempts` в LMS — курсового уровня: одна попытка на пару (ученик, курс)
-- копит результаты многих задач и живёт открытой, пока ученик проходит курс
-- (`finished_at` ей никто не проставляет — на проде завершены 78 попыток из
-- 352). Фильтр отбрасывал всё, что ученик решает прямо сейчас: задачи в
-- дереве показывались пройденными, а счётчик рядом давал ноль, и процент
-- считался по одним материалам (жалоба QA «задачи все пройдены, но по ним
-- ноль, прогресс 37%» — ровно этот случай, воспроизведён до цифры).
-- Правило «пройдено» теперь то же, что в learning_engine.compute_course_state
-- и в syllabus-статусах: последний результат по задаче, попытка не аннулирована.
last_attempt_per_task AS (
    SELECT DISTINCT ON (tr.task_id)
        tr.task_id, tr.score, tr.max_score, tr.received_at
    FROM task_results tr
    INNER JOIN attempts a
        ON a.id = tr.attempt_id
       AND a.user_id = :user_id
       AND a.cancelled_at IS NULL
    WHERE tr.user_id = :user_id
      -- tsk-992: сдача повтора не меняет «пройдено».
      AND __LEARNING_PATH__
    ORDER BY tr.task_id, tr.submitted_at DESC, tr.id DESC
),
tasks_total_per_root AS (
    SELECT root_course_id, COUNT(*) AS tasks_total
    FROM tasks_per_root
    GROUP BY root_course_id
),
tasks_done_per_root AS (
    SELECT tpr.root_course_id,
           COUNT(*) FILTER (
               WHERE (
                   lap.max_score > 0
                   AND (lap.score::float / lap.max_score) >= :pass_ratio
               )
               OR stp.task_id IS NOT NULL
           ) AS tasks_done
    FROM tasks_per_root tpr
    LEFT JOIN last_attempt_per_task lap USING (task_id)
    LEFT JOIN student_task_progress stp
        ON stp.task_id = tpr.task_id
       AND stp.student_id = :user_id
       AND stp.status = 'skipped'
    GROUP BY tpr.root_course_id
),
materials_total_per_root AS (
    SELECT root_course_id, COUNT(*) AS materials_total
    FROM materials_per_root
    GROUP BY root_course_id
),
materials_done_per_root AS (
    SELECT mpr.root_course_id, COUNT(*) AS materials_done
    FROM materials_per_root mpr
    JOIN student_material_progress smp
        ON smp.material_id = mpr.material_id
       AND smp.student_id = :user_id
       AND smp.status IN ('completed', 'skipped')
    GROUP BY mpr.root_course_id
),
last_active_per_root AS (
    SELECT root_course_id,
           GREATEST(MAX(tr_max), MAX(smp_max)) AS last_active_at
    FROM (
        SELECT tpr.root_course_id,
               MAX(tr.received_at) AS tr_max,
               NULL::timestamptz AS smp_max
        FROM tasks_per_root tpr
        LEFT JOIN task_results tr ON tr.task_id = tpr.task_id AND tr.user_id = :user_id
        GROUP BY tpr.root_course_id
        UNION ALL
        SELECT mpr.root_course_id,
               NULL::timestamptz AS tr_max,
               MAX(COALESCE(smp.completed_at, smp.skipped_at)) AS smp_max
        FROM materials_per_root mpr
        LEFT JOIN student_material_progress smp
            ON smp.material_id = mpr.material_id
           AND smp.student_id = :user_id
           AND smp.status IN ('completed', 'skipped')
        GROUP BY mpr.root_course_id
    ) U
    GROUP BY root_course_id
)
SELECT
    uc.course_id,
    c.course_uid,
    c.title,
    uc.order_number,
    COALESCE(tt.tasks_total, 0)      AS tasks_total,
    COALESCE(td.tasks_done, 0)       AS tasks_done,
    COALESCE(mt.materials_total, 0)  AS materials_total,
    COALESCE(md.materials_done, 0)   AS materials_done,
    la.last_active_at,
    scs.state                        AS course_state
FROM active_uc uc
JOIN courses c ON c.id = uc.course_id
LEFT JOIN tasks_total_per_root     tt ON tt.root_course_id = uc.course_id
LEFT JOIN tasks_done_per_root      td ON td.root_course_id = uc.course_id
LEFT JOIN materials_total_per_root mt ON mt.root_course_id = uc.course_id
LEFT JOIN materials_done_per_root  md ON md.root_course_id = uc.course_id
LEFT JOIN last_active_per_root     la ON la.root_course_id = uc.course_id
LEFT JOIN student_course_state    scs ON scs.course_id = uc.course_id AND scs.student_id = :user_id
ORDER BY la.last_active_at DESC NULLS LAST, uc.order_number ASC NULLS LAST, uc.course_id
""".replace("__LEARNING_PATH__", learning_path_results_filter("tr"))


async def get_courses_with_progress(db: AsyncSession, user_id: int) -> list[dict]:
    """Список активных курсов пользователя с агрегированным progress (single roundtrip).

    Логика progress:
    - tasks_total/done — count из дерева курса (root + потомки через course_parents)
    - tasks_done — count distinct task_id с PASS по последней завершённой попытке
      (score/max_score >= 0.5; та же логика, что в LearningEngineService.compute_course_state)
    - materials_total/done — count из student_material_progress (status='completed')
    - last_active_at — MAX(received_at task_results) ∪ MAX(completed_at student_material_progress)
    - is_completed — student_course_state.state == 'COMPLETED'
    - percent — округлённое (tasks_done + materials_done) / (tasks_total + materials_total) * 100

    Sort: last_active_at DESC NULLS LAST, order_number ASC NULLS LAST.
    """
    result = await db.execute(
        text(_COURSES_PROGRESS_SQL),
        {"user_id": user_id, "pass_ratio": PASS_THRESHOLD_RATIO},
    )
    rows = result.mappings().all()
    # tsk-1643: верхние корни для схлопывания подкурсов в кабинете (один запрос
    # на весь список, не N резолвов).
    from app.services.learning_engine_service import resolve_top_roots

    roots = await resolve_top_roots(db, [int(r["course_id"]) for r in rows])
    items: list[dict] = []
    for row in rows:
        root_id, root_uid, root_title = roots.get(
            int(row["course_id"]), (None, None, None)
        )
        # tsk-692: содержимое, добавленное после того, как ученик прошёл тему,
        # в знаменатель не идёт — иначе процент прохождения у него падал бы от
        # каждой правки курса, а «пройдено» никогда не становилось бы 100%.
        # Считаем ровно тем же правилом, что и учебный движок (общая функция,
        # не копия условия), иначе цифра на карточке курса разошлась бы с тем,
        # что движок предлагает делать дальше.
        graced = await compute_graced_items(db, user_id, int(row["course_id"]))
        tasks_total = max(0, row["tasks_total"] - len(graced.tasks))
        materials_total = max(0, row["materials_total"] - len(graced.materials))
        # tsk-1361: понижено может быть и закрытое (решение учителя, выпавший
        # номер) — из «сделано» вычитаем ровно его, как вычли из «всего».
        graced_tasks_done, graced_materials_done = await done_among(db, user_id, graced)
        tasks_done = max(0, row["tasks_done"] - graced_tasks_done)
        materials_done = max(0, row["materials_done"] - graced_materials_done)
        denominator = tasks_total + materials_total
        if denominator > 0:
            percent = round(((tasks_done + materials_done) / denominator) * 100)
        else:
            percent = 0
        items.append(
            {
                "course_id": row["course_id"],
                "course_uid": row["course_uid"],
                "title": row["title"],
                "order_number": row["order_number"],
                "progress": {
                    "tasks_total": tasks_total,
                    "tasks_done": tasks_done,
                    "materials_total": materials_total,
                    "materials_done": materials_done,
                    "percent": percent,
                },
                "last_active_at": row["last_active_at"],
                "is_completed": row["course_state"] == "COMPLETED",
                "root_course_id": root_id,
                "root_course_uid": root_uid,
                "root_title": root_title,
            }
        )
    return items


# ── /me/last-position ───────────────────────────────────────────────────────

# tsk-656: «продолжить с места» ведёт туда, где ученик остановился САМ.
# Ручная отметка преподавателя перебрасывала его на задание, которое он даже
# не открывал: отметки ставятся пачками и всегда свежее реальной работы.
_LAST_ACTIVITY_SQL = f"""
WITH last_task AS (
    SELECT tr.received_at AS ts, t.course_id, 'task'::text AS kind, t.id AS task_id, t.external_uid, NULL::int AS material_id
    FROM task_results tr
    JOIN tasks t ON t.id = tr.task_id
    WHERE tr.user_id = :user_id
      AND {real_student_results_filter("tr")}
    -- tsk-996: пакетная проверка пишет равный received_at — добивка id.
    ORDER BY tr.received_at DESC NULLS LAST, tr.id DESC
    LIMIT 1
),
last_material AS (
    SELECT smp.completed_at AS ts, m.course_id, 'material'::text AS kind, NULL::int AS task_id, NULL::text AS external_uid, m.id AS material_id
    FROM student_material_progress smp
    JOIN materials m ON m.id = smp.material_id
    WHERE smp.student_id = :user_id AND smp.status = 'completed'
      AND {real_student_material_filter("smp")}
    ORDER BY smp.completed_at DESC NULLS LAST, smp.material_id DESC
    LIMIT 1
)
SELECT * FROM (
    SELECT * FROM last_task
    UNION ALL
    SELECT * FROM last_material
) U
-- tsk-996: при равном ts — задание ('task' > 'material'), как и выходило
-- у обычного плана (задание идёт первым в UNION ALL).
ORDER BY ts DESC NULLS LAST, kind DESC
LIMIT 1
"""


# Корень дерева активных курсов студента, содержащего листовой course_id.
# Идёт ВВЕРХ от листа через course_parents (тот же граф, что _COURSES_PROGRESS_SQL
# обходит вниз) и матчит на один из активных user_courses (root). tsk-127.
_ROOT_OF_LEAF_SQL = """
WITH RECURSIVE active_uc AS (
    SELECT course_id
    FROM user_courses
    WHERE user_id = :user_id AND is_active = true
),
course_trees AS (
    SELECT root.course_id AS root_course_id,
           root.course_id AS member_course_id
    FROM active_uc root
    UNION ALL
    SELECT ct.root_course_id, cp.course_id
    FROM course_trees ct
    JOIN course_parents cp ON cp.parent_course_id = ct.member_course_id
)
SELECT c.id AS root_course_id, c.course_uid AS root_course_uid
FROM course_trees ct
JOIN courses c ON c.id = ct.root_course_id
WHERE ct.member_course_id = :leaf_course_id
-- Сам себе корень — вперёд: лист, который ученику записан, и есть его корень.
-- Дальше — по id, чтобы выбор был устойчивым: LIMIT 1 без сортировки на узле
-- под двумя записанными деревьями возвращал разный корень от запроса к запросу
-- (tsk-264: от этого выбора теперь зависит счёт попыток, а не только вывод).
ORDER BY (c.id = :leaf_course_id) DESC, c.id ASC
LIMIT 1
"""


async def _resolve_root_course(
    db: AsyncSession, user_id: int, leaf_course_id: int
) -> tuple[int, str | None]:
    """Корневой курс дерева активных курсов студента, содержащего leaf_course_id.

    Args:
        db: async session.
        user_id: ID студента.
        leaf_course_id: ID листового (или любого) курса дерева.

    Returns:
        (root_course_id, root_course_uid). Если лист не входит ни в одно
        активное дерево — лист считается сам себе корнем (fallback).
    """
    row = (
        await db.execute(
            text(_ROOT_OF_LEAF_SQL),
            {"user_id": user_id, "leaf_course_id": leaf_course_id},
        )
    ).mappings().first()
    if row is not None:
        return int(row["root_course_id"]), row["root_course_uid"]
    # Fallback: лист вне активных деревьев — берём его собственный uid.
    own = (
        await db.execute(
            text("SELECT course_uid FROM courses WHERE id = :cid"),
            {"cid": leaf_course_id},
        )
    ).mappings().first()
    return leaf_course_id, (own["course_uid"] if own else None)


async def get_last_position(db: AsyncSession, user_id: int) -> dict | None:
    """Последняя активность пользователя + резолв next-item (CB §5.3, LMS spec §5.3).

    Возвращает dict (см. LastPositionRead) или None если ничего не открывал.

    Логика (per spec §5.3):
    1. Найти MAX(received_at task_results) ∪ MAX(completed_at student_material_progress) → course_id, last_active_at
    2. Если ученик ничего не открывал → None
    3. Если course_state == 'COMPLETED' → type='course_completed'
    4. Иначе вызвать `LearningEngineService.resolve_next_item(user_id)` → следующий material/task
       (через дерево курса; engine упорядочивает по user_courses.order_number)
    5. blocked_dependency / blocked_limit / none → возвращаем type='course_completed' если
       text/material progress есть, иначе None — frontend Continue widget может deep-link
       на курс с подсказкой о блокировке
    """
    # Step 1: найти последнюю активность
    result = await db.execute(text(_LAST_ACTIVITY_SQL), {"user_id": user_id})
    row = result.mappings().first()
    if row is None:
        return None

    last_active_course_id = row["course_id"]
    last_ts = row["ts"]

    # Получим course_uid + title + course_state для last-active курса
    course_row = (
        await db.execute(
            text(
                """
                SELECT c.id, c.course_uid, c.title, scs.state
                FROM courses c
                LEFT JOIN student_course_state scs
                    ON scs.course_id = c.id AND scs.student_id = :user_id
                WHERE c.id = :course_id
                """
            ),
            {"user_id": user_id, "course_id": last_active_course_id},
        )
    ).mappings().first()
    if course_row is None:
        return None

    if course_row["state"] == "COMPLETED":
        root_id, root_uid = await _resolve_root_course(db, user_id, last_active_course_id)
        return {
            "course_id": last_active_course_id,
            "course_uid": course_row["course_uid"],
            "course_title": course_row["title"],
            "root_course_id": root_id,
            "root_course_uid": root_uid,
            "type": "course_completed",
            "last_active_at": last_ts,
        }

    # Step 4: вызов learning engine для NEXT item
    # Импорт inline во избежание circular import (engine → repos → ...)
    from app.services.learning_engine_service import LearningEngineService

    engine = LearningEngineService()
    next_item = await engine.resolve_next_item(db, student_id=user_id)
    next_course_id = next_item.course_id or last_active_course_id

    # Корень дерева next-item (tsk-127): движок уже знает root_course_id —
    # берём его как авторитетный, uid догружаем; иначе резолвим по листу.
    if next_item.root_course_id is not None:
        root_id = next_item.root_course_id
        root_uid_row = (
            await db.execute(
                text("SELECT course_uid FROM courses WHERE id = :cid"),
                {"cid": root_id},
            )
        ).mappings().first()
        root_uid = root_uid_row["course_uid"] if root_uid_row else None
    else:
        root_id, root_uid = await _resolve_root_course(db, user_id, next_course_id)

    # Если NEXT в другом курсе — обновим course_uid/title под него
    if next_course_id != last_active_course_id:
        next_course_row = (
            await db.execute(
                text("SELECT id, course_uid, title FROM courses WHERE id = :course_id"),
                {"course_id": next_course_id},
            )
        ).mappings().first()
        if next_course_row is not None:
            course_row = next_course_row

    if next_item.type == "material":
        return {
            "course_id": next_course_id,
            "course_uid": course_row["course_uid"],
            "course_title": course_row["title"],
            "root_course_id": root_id,
            "root_course_uid": root_uid,
            "type": "material",
            "material_id": next_item.material_id,
            "last_active_at": last_ts,
        }

    if next_item.type == "task":
        # Получим external_uid для deeplink в SPW
        ext_row = (
            await db.execute(
                text("SELECT external_uid FROM tasks WHERE id = :task_id"),
                {"task_id": next_item.task_id},
            )
        ).mappings().first()
        return {
            "course_id": next_course_id,
            "course_uid": course_row["course_uid"],
            "course_title": course_row["title"],
            "root_course_id": root_id,
            "root_course_uid": root_uid,
            "type": "task",
            "task_id": next_item.task_id,
            "external_uid": ext_row["external_uid"] if ext_row else None,
            "last_active_at": last_ts,
        }

    # next_item.type ∈ {'none', 'blocked_dependency', 'blocked_limit'}:
    # все active курсы пройдены или заблокированы. Трактуем как course_completed
    # (last-active course — курс к которому виджет «Продолжить» отправит без действия).
    fallback_root_id, fallback_root_uid = await _resolve_root_course(
        db, user_id, last_active_course_id
    )
    return {
        "course_id": last_active_course_id,
        "course_uid": course_row["course_uid"],
        "course_title": course_row["title"],
        "root_course_id": fallback_root_id,
        "root_course_uid": fallback_root_uid,
        "type": "course_completed",
        "last_active_at": last_ts,
    }


# ── /me/streak ──────────────────────────────────────────────────────────────

# CTE расчёта streak в TZ Europe/Moscow (см. tech-spec §5.4):
# 1) active_days — distinct дни активности (по received_at::date в Europe/Moscow)
# 2) numbered — gap-detection через ROW_NUMBER:
#    для DESC-упорядоченных последовательных дней `d + rn*1d` константа
#    (newest=T,rn=1 → T+1; T-1,rn=2 → T+1; T-2,rn=3 → T+1)
#    Y-3.1 fix: исходный spec использовал DESC + минус (математически ломалось — см. test_streak_logic).
# 3) current_run — записи с MAX(grp) → самый свежий run; внешний Python-код обнуляет
#    streak если last < today-1.
# tsk-656: «активный день» — день, когда ОТВЕЧАЛ САМ УЧЕНИК. Ручная отметка
# преподавателя (`manual_teacher`, 74% строк `task_results` на проде, ставится
# пачками до 473 штук в минуту) — не занятие ученика: серия росла бы за дни,
# когда он ничего не делал, и геймификация показывала бы чужую заслугу.
# Правило источника берётся из `learning_gaps_service`, а не переписывается тут.
_STREAK_SQL = f"""
WITH active_days AS (
    SELECT DISTINCT (tr.received_at AT TIME ZONE 'Europe/Moscow')::date AS d
    FROM task_results tr
    WHERE tr.user_id = :user_id
      -- tsk-992: день, когда ученик только повторял, серию не рвёт.
      AND {own_activity_results_filter("tr")}
),
numbered AS (
    SELECT d,
           d + (ROW_NUMBER() OVER (ORDER BY d DESC))::int * INTERVAL '1 day' AS grp
    FROM active_days
),
current_run AS (
    SELECT COUNT(*) AS streak_days, MAX(d) AS last_active_date
    FROM numbered
    WHERE grp = (SELECT MAX(grp) FROM numbered)
)
SELECT streak_days, last_active_date FROM current_run
"""


async def get_streak(db: AsyncSession, user_id: int) -> dict:
    """Streak дней подряд в Europe/Moscow (см. tech-spec §5.4).

    Streak обнуляется если last_active_date < (today_moscow - 1 day).
    today_active — true если сегодня (Europe/Moscow) есть task_result.
    """
    row = (await db.execute(text(_STREAK_SQL), {"user_id": user_id})).mappings().first()
    streak_days = int(row["streak_days"]) if row and row["streak_days"] else 0
    last_active_date: date | None = row["last_active_date"] if row else None

    # Today в Europe/Moscow
    today_row = (
        await db.execute(text("SELECT (now() AT TIME ZONE 'Europe/Moscow')::date AS today"))
    ).mappings().first()
    today_msk: date = today_row["today"]

    # Обнуление streak если last < yesterday
    if last_active_date is not None:
        gap_days = (today_msk - last_active_date).days
        if gap_days > 1:
            streak_days = 0
            last_active_date = None

    today_active = last_active_date == today_msk

    return {
        "streak_days": streak_days,
        "last_active_date": last_active_date,
        "today_active": today_active,
    }


# ── Phase Y-4: /me/history ──────────────────────────────────────────────────

HistoryFilter = Literal["all", "pending_review", "passed", "failed"]


_HISTORY_SQL = f"""
SELECT
    tr.id AS task_result_id,
    tr.task_id,
    t.external_uid AS task_external_uid,
    t.course_id,
    c.course_uid,
    c.title AS course_title,
    t.task_content->>'title' AS task_title_raw,
    t.task_content->>'stem' AS task_stem,
    t.task_content->>'type' AS type,
    CASE
        WHEN tr.is_correct IS NULL THEN 'pending_review'
        WHEN tr.is_correct = TRUE  THEN 'passed'
        WHEN tr.is_correct = FALSE THEN 'failed'
        ELSE 'pending_review'
    END AS status,
    tr.score,
    tr.max_score,
    tr.metrics->>'comment' AS comment,
    tr.received_at,
    tr.submitted_at,
    tr.checked_at,
    -- tsk-992: сдача повтора пройденного задания, а не шаг учебного пути.
    (tr.source_system = 'retrieval') AS is_retrieval,
    -- tsk-994: сдача задания итогового среза — диагностика после курса.
    (tr.source_system = 'final_check') AS is_final_check,
    -- tsk-1176: работа ждёт преподавателя — тот же предикат, что у очереди.
    (tr.checked_at IS NULL AND {mandatory_review_sql('t')}) AS awaits_teacher
FROM task_results tr
JOIN tasks t ON t.id = tr.task_id
LEFT JOIN courses c ON c.id = t.course_id
WHERE tr.user_id = :user_id
  AND (
       :filter = 'all'
    OR (:filter = 'pending_review' AND tr.is_correct IS NULL)
    OR (:filter = 'passed'         AND tr.is_correct = TRUE)
    -- tsk-992/tsk-994: неверный повтор или срез — не «надо доделать»:
    -- задание уже пройдено.
    OR (:filter = 'failed'         AND tr.is_correct = FALSE
                                   AND {learning_path_results_filter('tr')})
  )
-- tsk-996: ручные отметки и пакетная проверка дают равный received_at —
-- без добивки строки прыгали между страницами.
ORDER BY tr.received_at DESC, tr.id DESC
LIMIT :limit OFFSET :offset
"""


# ── Phase Y-6.2: /me/courses/{course_id}/syllabus-states ────────────────────

# Single SQL: tasks + materials поддерева курса с last task_result и
# completed_at для материалов. tree_ids собирается заранее на стороне
# Python через LearningEngineService._collect_courses_in_order, чтобы
# сохранить depth-first порядок с учётом course_parents.order_number.
#
# attempts_used = COUNT task_results по active (cancelled_at IS NULL) attempts
# ЭТОГО корня (tsk-264) — парность с learning_engine_service.compute_task_state
# (Y-5.3 fix). Узел графа переиспользуется несколькими курсами: лимит попыток
# считается в границах корня (новый курс — свежие попытки), а last_per_task
# (прогресс: passed) остаётся общим для всех корней — что ученик знает, то знает.
# attempts_limit_effective: квиз (SC_Qw/MC_Qw) → 1 (tsk-124, перебивает всё);
# иначе override → tasks.max_attempts → DEFAULT_MAX_ATTEMPTS.
_SYLLABUS_TASKS_SQL = f"""
WITH last_per_task AS (
    SELECT DISTINCT ON (tr.task_id)
        tr.task_id,
        tr.is_correct,
        tr.checked_at,
        tr.score,
        tr.max_score,
        tr.submitted_at
    FROM task_results tr
    INNER JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL
    WHERE tr.user_id = :user_id
      -- tsk-992: сдача повтора не меняет статус и не тратит лимит попыток.
      AND {learning_path_results_filter("tr")}
      AND tr.task_id IN (
          SELECT id FROM tasks
          WHERE course_id = ANY(:tree_ids)
            AND is_active = true
      )
    ORDER BY tr.task_id, tr.submitted_at DESC, tr.id DESC
),
attempts_per_task AS (
    SELECT tr.task_id, COUNT(*) AS used
    FROM task_results tr
    INNER JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL
    INNER JOIN tasks qt ON qt.id = tr.task_id
    WHERE tr.user_id = :user_id
      AND {learning_path_results_filter("tr")}
      AND (
            -- Квиз: ответ один навсегда, submit отклоняет повтор глобально
            -- (409) — значит и счёт общий, иначе покажем «попытка есть» там,
            -- где сервер ответить не даст. Паритет с compute_task_state.
            qt.task_content->>'type' IN ('SC_Qw', 'MC_Qw')
            OR a.root_course_id = :root_course_id
      )
      AND tr.task_id IN (
          SELECT id FROM tasks
          WHERE course_id = ANY(:tree_ids)
            AND is_active = true
      )
    GROUP BY tr.task_id
),
override_per_task AS (
    SELECT task_id, max_attempts_override AS lim
    FROM student_task_limit_override
    WHERE student_id = :user_id
),
open_course_attempt AS (
    SELECT DISTINCT a.course_id
    FROM attempts a
    WHERE a.user_id = :user_id
      AND a.cancelled_at IS NULL
      AND a.finished_at IS NULL
      AND a.course_id = ANY(:tree_ids)
)
SELECT
    t.id AS task_id,
    t.course_id,
    t.order_position,
    t.host_order_position,
    t.is_active,
    t.requirement_level,
    t.task_content->>'type' AS task_type,
    -- tsk-684: название, тип и uid отдаются прямо здесь. Раньше кабинет
    -- добирал их запросом `GET /tasks/by-course/{{id}}` НА КАЖДЫЙ подкурс: у
    -- флагмана это 55 запросов и 6,7 МБ полного содержимого заданий ради
    -- шести коротких полей (замер 26.08). Все поля лежат в строках, которые
    -- этот SELECT уже читает, — новых обращений к базе ноль.
    t.external_uid,
    t.task_content->>'title' AS curated_title,
    -- Запасная подпись нужна только заданию без своего названия: таких 45 из
    -- 6409 активных (бой, 26.08). Кому название не нужно — NULL, чтобы не
    -- возить условие задачи впустую. LEFT(600) — предел выборки из базы: stem
    -- бывает до 47 КБ, а подписи хватает первых строк.
    CASE
        WHEN COALESCE(BTRIM(t.task_content->>'title'), '') = ''
        THEN LEFT(t.task_content->>'stem', 600)
    END AS stem_head,
    COALESCE((t.solution_rules->>'manual_review_required')::boolean, false) AS manual_review_required,
    stp.status AS progress_status,
    stp.skipped_at,
    lp.is_correct AS last_is_correct,
    lp.checked_at AS last_checked_at,
    lp.score AS last_score,
    lp.max_score AS last_max_score,
    lp.submitted_at AS last_submitted_at,
    COALESCE(ap.used, 0) AS attempts_used,
    CASE
        WHEN t.task_content->>'type' IN ('SC_Qw', 'MC_Qw') THEN 1
        ELSE COALESCE(op.lim, t.max_attempts, :default_max)
    END AS attempts_limit_effective,
    EXISTS (
        SELECT 1 FROM open_course_attempt oc WHERE oc.course_id = t.course_id
    ) AS has_open_attempt,
    -- tsk-996 (фаза B): якорь — материал (любой, и неактивный: его задания
    -- стоят на его месте) с его курсом; действует ли он в узле, решает
    -- `anchor_of`: свой курс задания или прозрачный хозяин (фаза D).
    -- Удалённый материал даёт NULL — задание в конце узла.
    am.id AS anchor_material_id,
    am.order_position AS anchor_order_position,
    am.course_id AS anchor_course_id,
    am.placement AS anchor_placement
FROM tasks t
LEFT JOIN materials am
    ON am.id = t.anchor_material_id
LEFT JOIN last_per_task lp ON lp.task_id = t.id
LEFT JOIN attempts_per_task ap ON ap.task_id = t.id
LEFT JOIN override_per_task op ON op.task_id = t.id
LEFT JOIN student_task_progress stp
    ON stp.task_id = t.id
   AND stp.student_id = :user_id
   AND stp.status = 'skipped'
WHERE t.course_id = ANY(:tree_ids)
  AND t.is_active = true
ORDER BY t.course_id, t.order_position ASC NULLS LAST, t.id ASC
"""

_SYLLABUS_MATERIALS_SQL = """
SELECT
    m.id AS material_id,
    m.course_id,
    m.is_active,
    m.requirement_level,
    m.order_position,
    m.placement,
    -- tsk-684: см. комментарий в _SYLLABUS_TASKS_SQL. Для материалов кабинет
    -- ходил в `GET /courses/{id}/materials` на каждый подкурс ради названия
    -- и типа — обе колонки уже здесь, в этой же строке.
    m.title,
    m.type AS material_type,
    smp.status AS progress_status,
    smp.completed_at,
    smp.skipped_at
FROM materials m
LEFT JOIN student_material_progress smp
    ON smp.material_id = m.id
   AND smp.student_id = :user_id
   AND smp.status IN ('completed', 'skipped')
WHERE m.course_id = ANY(:tree_ids)
  AND m.is_active = true
ORDER BY m.course_id,
         m.order_position ASC NULLS LAST,
         m.id ASC
"""

# tsk-231 фаза 6: CTE `dostupno` — зеркало условия из `resolve_next_item`
# (блокировать может только ДОСТУПНЫЙ ученику курс). Условие обязано стоять в
# обоих местах: движок отдаёт «следующий шаг», а этот запрос рисует синтабус, и
# разойдись они — ученик видел бы замок на странице курса, продолжая нормально
# получать задания (или наоборот). Расхождение молчаливое: ни тест эндпоинта,
# ни ошибка его не покажут.
#
# Доступность = дерево активных зачислений, а НЕ сам список `user_courses`:
# закрепить ученика можно только на корневом курсе (триггер
# `trg_check_user_course_no_parents`), а 79 из 81 прод-зависимости требуют
# подкурс. Проверка «есть запись в user_courses» для них ложна всегда и молча
# сняла бы 214 из 248 действующих блокировок у 38 учеников.
#
# `path` в обходе — защита от цикла в `course_parents` (тот же приём, что в
# `course_dependencies_enrollment_service`): без него запрос ушёл бы в
# бесконечную рекурсию, а не отдал неверный ответ.
_BLOCKED_COURSES_SQL = """
WITH RECURSIVE dostupno AS (
    SELECT uc.course_id AS node_id, ARRAY[uc.course_id] AS path
    FROM user_courses uc
    WHERE uc.user_id = :user_id AND uc.is_active
    UNION ALL
    SELECT cp.course_id, d.path || cp.course_id
    FROM dostupno d
    JOIN course_parents cp ON cp.parent_course_id = d.node_id
    WHERE NOT (cp.course_id = ANY(d.path))
)
SELECT DISTINCT cd.course_id, cd.required_course_id, rc.title, rc.course_uid
FROM course_dependencies cd
JOIN courses rc ON rc.id = cd.required_course_id
WHERE cd.course_id = ANY(:tree_ids)
  AND cd.required_course_id IN (SELECT node_id FROM dostupno)
  AND NOT EXISTS (
      SELECT 1 FROM student_course_state scs
      WHERE scs.student_id = :user_id
        AND scs.course_id = cd.required_course_id
        AND scs.state = 'COMPLETED'
  )
-- tsk-996: порядок задан явно. Без ORDER BY порядок строк DISTINCT решает
-- план: Sort+Unique даёт возрастание id, HashAggregate — порядок по хешу.
-- План зависит от статистики таблиц и может смениться между двумя вызовами
-- (на dev-базе — общий план подготовленного запроса с 6-го исполнения), и
-- один и тот же ученик получал замки в разном порядке.
ORDER BY cd.course_id, cd.required_course_id
"""


# Длина запасной подписи задания в syllabus-states. Клиент режет её до своей
# ширины сам (SPW `makeTaskFallbackTitle`, 72 символа) — здесь запас, чтобы
# после чистки разметки было из чего резать, и потолок, чтобы условие задачи
# целиком не уехало в оглавление.
_SYLLABUS_STEM_PREVIEW_MAX_LEN = 200


def _syllabus_stem_preview(stem_head: str | None) -> str | None:
    """Кусок очищенного условия задачи — запасная подпись, когда своей нет.

    :param stem_head: начало `task_content->>'stem'` (уже обрезано в SQL) или
        None, если у задания есть curated title.
    :returns: однострочный текст без разметки и HTML-сущностей, не длиннее
        `_SYLLABUS_STEM_PREVIEW_MAX_LEN`; None, если подписи из stem не вышло.

    Чистка та же, что у `humanize_task_title` (общий `clean_stem_text`), но
    готовую подпись здесь не собираем: её формат — дело клиента, и он у
    оглавления курса свой («Задание: …»), не такой, как в истории попыток.
    """
    if not stem_head:
        return None
    cleaned = clean_stem_text(stem_head)
    if not cleaned:
        return None
    return cleaned[:_SYLLABUS_STEM_PREVIEW_MAX_LEN]


def _compute_syllabus_task_status(row: dict) -> str:
    """Маппинг last task_result + attempts → public-status строка.

    Правила (см. tech-spec syllabus-states):
    - passed         — last is_correct=TRUE у авто-типов (SC/MC/SA) сразу (checked_at
                       им не ставится); у ручных (SA_COM/TA) — только при checked_at NOT NULL;
                       также квиз (SC_Qw/MC_Qw) с is_correct=NULL и score-ratio >= порога
    - pending_review — last is_correct=TRUE, checked_at IS NULL ТОЛЬКО у ручных
                       SA_COM/TA (Y-6 optimistic, ждёт проверки учителя)
    - failed         — last is_correct=FALSE и attempts_used < limit;
                       также квиз с is_correct=NULL, score-ratio < порога, attempts_used < limit
    - blocked_limit  — is_correct=FALSE/квиз с недобором баллов и attempts_used >= limit
    - in_progress    — нет task_result, но есть открытый course-level attempt
    - not_started    — нет task_result и нет открытого attempt

    Квиз-вопросы (SC_Qw/MC_Qw, ADR-0003) авто-проверяемые: checking_service пишет
    is_correct=NULL и score=max_score при ответе. Статус считаем по score-ratio —
    паритет с learning_engine_service.compute_task_state (тот же PASS_THRESHOLD_RATIO),
    чтобы syllabus и движок не расходились (tsk-125). Серверный passed снимает
    необходимость клиентской нормализации pending_review→passed на стороне SPW.
    """
    last_submitted = row["last_submitted_at"]
    is_correct = row["last_is_correct"]
    checked_at = row["last_checked_at"]
    attempts_used = int(row["attempts_used"] or 0)
    limit_eff = int(row["attempts_limit_effective"] or 0)
    has_open = bool(row["has_open_attempt"])

    if last_submitted is None:
        if row.get("progress_status") == "skipped":
            return "skipped"
        return "in_progress" if has_open else "not_started"

    if is_correct is True:
        task_type = row.get("task_type") or ""
        # TA — всегда ручная (рубрики, submit ставит optimistic-PASSED is_correct=TRUE):
        # passed только после checked_at, иначе pending_review (Y-6).
        if task_type == "TA":
            return "passed" if checked_at is not None else "pending_review"
        # SA_COM/TBL_COM: ось обязательности проверки — НЕ тип задания, а
        # manual_review_required (та же ось, что teacher_queue_service.mandatory_
        # review_sql, tsk-247). Раньше здесь стоял blanket task_type-whitelist
        # (MANUAL_REVIEW_TASK_TYPES) — «починили не тот слой» (см. tsk-420): для
        # manual_review_required=false авто-чек уже вынес вердикт, учителю нечего
        # проверять (очередь опциональная), checked_at может не проставиться никогда —
        # верно решённое задание вечно висело pending_review и не попадало в % (QA,
        # tsk-414: «решила все 6, а прогресс 5/6»).
        if task_type in ("SA_COM", "TBL_COM") and row.get("manual_review_required"):
            return "passed" if checked_at is not None else "pending_review"
        # Авто-проверяемые (SC/MC/SA, и SA_COM/TBL_COM с manual_review_required=false):
        # учителя нет, checked_at не ставится → верный ответ = passed сразу. tsk-214:
        # раньше правило «checked_at обязателен» применялось ко ВСЕМ типам, и correct
        # auto-задачи вечно висели pending_review, не попадая в % выполнения
        # (пройденный на 100% курс показывал 37%).
        return "passed"
    if is_correct is None:
        if (row.get("task_type") or "") in QUIZ_TASK_TYPES:
            # Квиз: статус по score-ratio (паритет с compute_task_state), tsk-125.
            max_score = int(row["last_max_score"] or 0)
            score = int(row["last_score"] or 0)
            if max_score > 0 and (score / max_score) >= PASS_THRESHOLD_RATIO:
                return "passed"
            if limit_eff > 0 and attempts_used >= limit_eff:
                return "blocked_limit"
            return "failed"
        # legacy pre-Y-6 pending state (TA/SA_COM до optimistic-PASSED backfill)
        return "pending_review"
    # is_correct is False
    # tsk-1134: работу проверяет наставник — лимит не действует, возврат на
    # доработку не блокирует повторную сдачу (паритет с compute_task_state).
    if is_mentor_reviewed(row.get("task_type"), row.get("manual_review_required")):
        return "failed"
    if limit_eff > 0 and attempts_used >= limit_eff:
        return "blocked_limit"
    return "failed"


async def _collect_section_meta(
    db: AsyncSession,
    courses_repo: Any,
    root_id: int,
) -> list[dict]:
    """Depth-first walk дерева с meta для рендера syllabus sections (Phase Y-6.2 ext).

    Параллельный walker к `LearningEngineService._collect_courses_in_order`
    (тот возвращает только IDs); этот возвращает богатый dict для SPW
    sticky-headers — `course_id`, `title`, `depth`, `parent_course_id`,
    `order_number`. Совпадает с logic _collect_courses_in_order по сортировке
    (order_number ASC NULLS LAST, затем id) — items[] и sections[] идут в одном
    порядке.

    Args:
        db: async session.
        courses_repo: instance CoursesRepository (для get_children + get).
        root_id: ID корневого course.

    Returns:
        list[dict] — depth-first walk; первый элемент = root.
    """
    result: list[dict] = []

    root_course = await courses_repo.get(db, root_id)
    if root_course is None:
        return result
    result.append(
        {
            "course_id": root_course.id,
            "title": root_course.title,
            "depth": 0,
            "parent_course_id": None,
            "order_number": None,
        }
    )

    async def walk(parent_id: int, depth: int) -> None:
        # tsk-662: `get_child_rows`, а не `get_children` — sticky-headers
        # нужны title/depth/order_number, а не родители узла; подгрузка
        # родителей стоила ВТОРОГО запроса на каждый узел дерева (до 103).
        children = await courses_repo.get_child_rows(db, parent_id)
        # Ключ сортировки берём у движка, а не копируем: sections[] и items[]
        # обязаны идти в одном порядке, а копия правила разъезжается молча.
        from app.services.learning_engine_service import LearningEngineService

        sorted_children = sorted(
            children,
            key=lambda x: LearningEngineService._order_key(x[1], x[0]),  # noqa: SLF001
        )
        for course_id, order, title in sorted_children:
            result.append(
                {
                    "course_id": course_id,
                    "title": title,
                    "depth": depth,
                    "parent_course_id": parent_id,
                    "order_number": order,
                }
            )
            await walk(course_id, depth + 1)

    await walk(root_id, 1)
    return result


def _with_after_sections(section_meta: list[dict], course_ids: set[int]) -> list[dict]:
    """Вставить раздел-дубль узла `part: "after"` после его последнего потомка.

    tsk-1403: материалы «после подразделов» ученик видит после подкурсов узла,
    поэтому программа показывает их отдельным разделом с тем же `course_id` и
    заголовком узла. `section_meta` — обход в глубину, так что потомки узла —
    это идущие следом разделы с большей глубиной.
    """
    result: list[dict] = []
    # Стек открытых узлов с after-частью: (depth, дубль раздела).
    pending: list[tuple[int, dict]] = []
    for meta in section_meta:
        while pending and pending[-1][0] >= meta["depth"]:
            result.append(pending.pop()[1])
        result.append(meta)
        if meta["course_id"] in course_ids:
            pending.append((meta["depth"], {**meta, "part": "after"}))
    while pending:
        result.append(pending.pop()[1])
    return result


def _syllabus_material_item(m: dict, graced: Any, reasons: dict) -> dict:
    """Элемент `items[]` программы курса для материала (вынесено, tsk-996)."""
    return {
        "kind": "material",
        "material_id": int(m["material_id"]),
        "course_id": int(m["course_id"]),
        "status": (
            "skipped"
            if m["progress_status"] == "skipped"
            else "completed" if m["completed_at"] is not None else "not_started"
        ),
        "requirement_level": (
            "recommended"
            if int(m["material_id"]) in graced.materials
            else m["requirement_level"]
        ),
        "requirement_reason": (
            reason_payload(reasons.get(("material", int(m["material_id"]))))
            if int(m["material_id"]) in graced.materials
            else None
        ),
        "is_active": bool(m["is_active"]),
        "completed_at": m["completed_at"],
        "title": m["title"],
        "material_type": m["material_type"],
    }


def _syllabus_task_item(t: dict, graced: Any, reasons: dict) -> dict:
    """Элемент `items[]` программы курса для задания (вынесено, tsk-996)."""
    return {
        "kind": "task",
        "task_id": int(t["task_id"]),
        "course_id": int(t["course_id"]),
        "status": _compute_syllabus_task_status(t),
        "requirement_level": (
            "recommended"
            if int(t["task_id"]) in graced.tasks
            else t["requirement_level"]
        ),
        "requirement_reason": (
            reason_payload(reasons.get(("task", int(t["task_id"]))))
            if int(t["task_id"]) in graced.tasks
            else None
        ),
        "is_active": bool(t["is_active"]),
        "attempts_used": int(t["attempts_used"] or 0),
        "attempts_limit_effective": int(t["attempts_limit_effective"] or 0),
        "attempts_unlimited": is_mentor_reviewed(
            t["task_type"], t["manual_review_required"]
        ),
        "last_score": int(t["last_score"]) if t["last_score"] is not None else None,
        "last_max_score": (
            int(t["last_max_score"]) if t["last_max_score"] is not None else None
        ),
        "last_submitted_at": t["last_submitted_at"],
        "external_uid": t["external_uid"],
        # Пустая строка и NULL для клиента — одно и то же «названия
        # нет»; отдаём одну форму, чтобы он не проверял обе.
        "title": (t["curated_title"] or "").strip() or None,
        "task_type": t["task_type"],
        "stem_preview": _syllabus_stem_preview(t["stem_head"]),
    }


async def get_syllabus_states(
    db: AsyncSession,
    user_id: int,
    root_course_id: int,
) -> dict:
    """Снимок состояний задач+материалов поддерева курса для SPW syllabus-рендера.

    Phase Y-6.2. Single SQL roundtrip per resource (tasks/materials/blocked):
    - tree_ids — depth-first traversal через `_collect_section_meta`
      (учитывает course_parents.order_number; те же правила сортировки,
      что и `LearningEngineService._collect_courses_in_order`)
    - per-task status — последний task_result × attempts_used × override
    - per-material status — student_material_progress.status='completed'
    - blocked_courses — course_dependencies без COMPLETED prerequisite
      в `student_course_state` пользователя. blocked_dependencies (tsk-231) —
      та же выборка, обогащённая ID+названием required-курса.
    - sections (Y-6.2 ext) — список подкурсов с titles+depth для SPW
      sticky-headers (нужно потому что `/courses/{id}/tree` legacy
      service-key only — недоступен студенту под cookie auth).

    Items emit'ятся: для каждого course в depth-first order — материалы
    (по order_position NULLS LAST, id) и задания (по order_position NULLS LAST,
    id) — тот же контракт, что и tasks_service.get_by_course() / LE
    next-item picker (см. docs/database-triggers-contract.md §13-14).

    Args:
        db: async session.
        user_id: ID студента.
        root_course_id: ID корневого course (любой узел дерева).

    Returns:
        dict {course_id, items, blocked_courses, sections}.
    """
    # Импорт inline во избежание circular import (engine → repos → ...)
    from app.services.learning_engine_service import (
        DEFAULT_MAX_ATTEMPTS,
        LearningEngineService,
    )

    engine = LearningEngineService()
    section_meta = await _collect_section_meta(db, engine._courses_repo, root_course_id)
    if not section_meta:
        section_meta = [
            {
                "course_id": root_course_id,
                "title": "",
                "depth": 0,
                "parent_course_id": None,
                "order_number": None,
            }
        ]
    tree_ids: list[int] = [m["course_id"] for m in section_meta]

    # tsk-264: попытки считаются в границах КОРНЯ дерева, а параметром сюда
    # приходит любой узел («ID корневого course (любой узел дерева)»). Для
    # среднего узла фильтр по нему самому не нашёл бы ни одной попытки —
    # приводим к настоящему корню тем же резолвером, что и остальной /me.
    attempts_root_id, _ = await _resolve_root_course(db, user_id, root_course_id)

    tasks_res = await db.execute(
        text(_SYLLABUS_TASKS_SQL),
        {
            "user_id": user_id,
            "tree_ids": tree_ids,
            "default_max": DEFAULT_MAX_ATTEMPTS,
            "root_course_id": attempts_root_id,
        },
    )
    task_rows = tasks_res.mappings().all()

    materials_res = await db.execute(
        text(_SYLLABUS_MATERIALS_SQL),
        {"user_id": user_id, "tree_ids": tree_ids},
    )
    material_rows = materials_res.mappings().all()

    blocked_res = await db.execute(
        text(_BLOCKED_COURSES_SQL),
        {"user_id": user_id, "tree_ids": tree_ids},
    )
    blocked_dep_rows = blocked_res.fetchall()
    # blocked_courses — прежний контракт (только ID), не трогаем ради
    # обратной совместимости; dict.fromkeys сохраняет порядок первого
    # появления и убирает дубли, если один узел заблокирован НЕСКОЛЬКИМИ
    # required-курсами (blocked_dependencies тогда даст несколько строк).
    blocked_courses: list[int] = list(dict.fromkeys(int(r[0]) for r in blocked_dep_rows))
    blocked_dependencies: list[dict] = [
        {
            "course_id": int(r[0]),
            "required_course_id": int(r[1]),
            "required_course_title": r[2],
            "required_course_uid": r[3],
        }
        for r in blocked_dep_rows
    ]

    # tsk-692: элементы, добавленные после того, как ученик прошёл тему,
    # показываются ему рекомендуемыми, а не обязательными. Правило считается от
    # КОРНЯ зачисления (`attempts_root_id`), а не от узла, на который открыт
    # экран: оно смотрит и на предков, и от середины дерева часть из них была
    # бы не видна — тогда программа курса и учебный движок разошлись бы в том,
    # что считать долгом.
    graced = await compute_graced_items(db, user_id, attempts_root_id)
    # tsk-1361: причина — только у того, что показано понижённым (тот же набор
    # `graced`), иначе строка причины разошлась бы с уровнем рядом с ней.
    reasons = (await resolve_levels(db, user_id)).reasons if graced else {}

    # tsk-1198: прозрачный подкурс, чей хозяин в этом дереве, — не раздел: его
    # элементы отдаются с course_id хозяина (SPW группирует по нему) и встают в
    # список хозяина на свои места; из sections он уходит.
    absorbed = await absorbed_in_tree(db, tree_ids)

    # Группировка по course_id для depth-first emit
    materials_by_course: dict[int, list[dict]] = {}
    # tsk-1247: тренажёр — материал узла, место ему даёт тот же `node_sequence`;
    # при выключенном рубильнике его в программе нет вовсе.
    show_trainers = trainers_enabled()
    for r in material_rows:
        if r["material_type"] == "trainer" and not show_trainers:
            continue
        m = dict(r)
        # tsk-996: настоящий курс материала — для ключа `node_sequence`.
        m["_src_course_id"] = int(m["course_id"])
        m["course_id"] = absorbed.get(int(m["course_id"]), m["course_id"])
        materials_by_course.setdefault(m["course_id"], []).append(m)
    tasks_by_course: dict[int, list[dict]] = {}
    for r in task_rows:
        t = dict(r)
        src = int(t["course_id"])
        # tsk-996: настоящий курс задания — для правила якоря `anchor_of`.
        t["_src_course_id"] = src
        t["_absorbed"] = src in absorbed
        t["course_id"] = absorbed.get(src, src)
        tasks_by_course.setdefault(t["course_id"], []).append(t)
    if absorbed:
        for host in set(absorbed.values()):
            tasks_by_course.get(host, []).sort(
                key=lambda t: task_key(
                    t["order_position"], int(t["task_id"]),
                    host_order_position=t["host_order_position"],
                    absorbed=t["_absorbed"],
                )
            )
        section_meta = [m for m in section_meta if m["course_id"] not in absorbed]
        tree_ids = [c for c in tree_ids if c not in absorbed]

    items: list[dict] = []
    after_sections: set[int] = set()
    # tsk-1403: при рубильнике весь хвост узла с подразделами (и задания без
    # якоря, включая влитые прозрачных подкурсов) уходит в раздел-дубль после
    # потомков — туда, где его выдаёт обход next-item. Узел без подразделов
    # дубля не получает: у него хвост и так идёт после головы.
    tail_to_after = syllabus_tail_after_children_enabled()
    with_children = {
        m["parent_course_id"] for m in section_meta if m.get("parent_course_id") is not None
    }
    if node_sequence_enabled():
        # tsk-996: порядок элементов раздела — общая `node_sequence` (голова,
        # затем хвост узла; подразделы идут своими секциями, как и прежде).
        # Фаза B: задание с якорем — сразу после своего материала.
        for cid in tree_ids:
            mats = {int(m["material_id"]): m for m in materials_by_course.get(cid, [])}
            tsks = {int(t["task_id"]): t for t in tasks_by_course.get(cid, [])}
            seq = node_sequence(
                materials=[
                    (mid, m["order_position"], m["_src_course_id"], m["placement"])
                    for mid, m in mats.items()
                ],
                tasks=[
                    (
                        tid,
                        task_key(
                            t["order_position"], tid,
                            host_order_position=t["host_order_position"],
                            absorbed=bool(t.get("_absorbed")),
                        ),
                        anchor_of(
                            t["anchor_material_id"], t["anchor_order_position"],
                            int(t["_src_course_id"]), absorbed=bool(t.get("_absorbed")),
                            anchor_course_id=t["anchor_course_id"], host_course_id=cid,
                            anchor_placement=t["anchor_placement"],
                        ),
                    )
                    for tid, t in tsks.items()
                ],
            )
            # tsk-1403: часть «после подразделов» (материал after_children и
            # задания с якорем на него) — своим разделом-дублем узла после его
            # последнего потомка; элементы помечены `part: "after"`. Остальные
            # элементы поля `part` не несут — ответ без after прежний.
            after_items: list[dict] = []
            for entry in seq:
                if entry.kind == "material":
                    item = _syllabus_material_item(mats[entry.item_id], graced, reasons)
                else:
                    item = _syllabus_task_item(tsks[entry.item_id], graced, reasons)
                if in_after_part(entry) or (
                    tail_to_after and cid in with_children and in_tail(entry)
                ):
                    item["part"] = "after"
                    after_items.append(item)
                else:
                    items.append(item)
            if after_items:
                items.extend(after_items)
                after_sections.add(cid)
        if after_sections:
            section_meta = _with_after_sections(section_meta, after_sections)
    else:
        for cid in tree_ids:
            for m in materials_by_course.get(cid, []):
                items.append(_syllabus_material_item(m, graced, reasons))
            for t in tasks_by_course.get(cid, []):
                items.append(_syllabus_task_item(t, graced, reasons))

    return {
        "course_id": root_course_id,
        "items": items,
        "blocked_courses": blocked_courses,
        "blocked_dependencies": blocked_dependencies,
        "sections": section_meta,
    }


async def get_history(
    db: AsyncSession,
    user_id: int,
    *,
    filter_: HistoryFilter = "all",
    limit: int = 50,
    offset: int = 0,
) -> list[dict]:
    """История попыток ученика с фильтрами (Phase Y-4 §4.2.5).

    Использует существующий M7 индекс idx_task_results_user_received
    для эффективной выборки по user_id + ORDER BY received_at DESC.
    """
    result = await db.execute(
        text(_HISTORY_SQL),
        {
            "user_id": user_id,
            "filter": filter_,
            "limit": limit,
            "offset": offset,
        },
    )
    rows = [dict(row) for row in result.mappings().all()]
    for row in rows:
        # tsk-453: раньше COALESCE(title, external_uid) отдавал ученику сырой
        # технический слаг задания («wp:task:komlev:...»), когда title пуст
        # (почти всегда, tsk-107) — тот же класс бага, что humanize_task_title
        # уже закрыл на стороне преподавателя (tsk-298), сюда просто не дошли.
        row["task_title"] = humanize_task_title(
            row["task_id"],
            row.pop("task_title_raw"),
            row.pop("task_stem"),
            row["task_external_uid"],
        )
        # tsk-1176: «проверим до …» — только у работ, которые реально ждут
        # преподавателя (у TA статус уже passed: оптимистичный зачёт).
        row["review_due_at"] = (
            review_sla.review_due_at(row["submitted_at"]) if row.pop("awaits_teacher") else None
        )
    return rows
