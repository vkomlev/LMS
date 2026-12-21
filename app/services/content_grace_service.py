"""tsk-692: содержимое, добавленное после прохождения темы, не становится долгом.

# Что именно решается

Раньше всё, что методист добавлял в курс ПОСЛЕ того, как ученик прошёл тему,
немедленно превращалось в его долг: человек закрыл раздел, а через неделю в нём
снова горит «не сделано». Чинилось это руками оператора — то есть не чинилось.
Живые случаи разбирались в tsk-690 (материалы-«Вопросы», подкурс «Черепашья
графика», «Кэш и мемоизация» в курсе «Рекурсия в Python»).

# Правило (выбрано оператором 27.08)

Новое обязательное содержимое приходит тому, кто тему уже прошёл, **как
рекомендуемое**: он видит, что появилось новое, но это не долг. Для того, кто
тему не проходил, оно остаётся **обязательным**.

Отклонённые варианты и почему: «не показывать прошедшим вовсе» — важное
дополнение к теме они бы никогда не увидели; «долг только по явной отметке при
правке» — требует действия человека при каждой правке, а такие правила у нас
дважды не сработали (tsk-495, tsk-669).

# Где живёт правило и почему здесь

В вычислении учебного пути, а не в момент правки курса и не в самой отметке
уровня обязательности:

* `requirement_level` — одна отметка на всех учеников сразу; «обязательно для
  Пети и рекомендуемо для Маши» ею не выразить в принципе;
* «в момент правки курса» пришлось бы при каждом добавлении элемента обойти всех
  учеников курса и записать каждому персональное исключение. Точек, где
  содержимое появляется, несколько (пакетный импорт, экран методиста, скрипты
  правки данных) — пропустишь одну, и правило молча не сработает. Это ровно тот
  класс, на котором мы уже дважды обожглись;
* здесь знание о прошлом ученика уже под рукой: движок и так считает, что
  пройдено. Новое знание нужно ровно одно — «когда элемент появился», и это
  свойство самого элемента, а не ученика.

# Что считается «уже прошёл»

Не курс целиком и не «тема» в методическом смысле, а **узел дерева курсов** —
тот курс, в котором лежит элемент, плюс его предки (это нужно, когда добавили
не элемент, а целый подкурс: у нового узла своих закрытых элементов нет, и
судить можно только по родителю).

Для узла берётся `T` — время последнего засчитанного ученику элемента этого узла
(с учётом всего поддерева). Узел считается пройденным на момент `T`, если **все**
его сейчас незакрытые обязательные элементы появились позже `T`. Если хоть один
незакрытый элемент старше `T` — значит ученик узел не закрывал, и правило не
применяется вовсе.

Отсюда обратный случай выполняется по построению: у не проходившего либо нет
засчитанных элементов узла (`T` не определён), либо среди незакрытых есть старые
— в обоих случаях правило молчит и новое содержимое остаётся обязательным.

# Второй критерий: «ушёл вперёд» по порядку обхода (tsk-1261)

Правило узла молчит в двух живых случаях: новый подкурс подвешен прямо к
корню (в корне у всех есть старое незакрытое — 2104 «Дотренировка», 05.10) и
вставка в середину темы у ученика, однажды пропустившего старое задание. Поэтому
элемент прощается ещё и тогда, когда к моменту его появления ученик уже закрыл
хоть один элемент, стоящий ПОСЛЕ него в порядке обхода (`_graced_by_position`).
Порядок тот же, что у движка (tsk-1250), строится из уже загруженных данных —
запросов не добавляется. Пропущенное до вставки остаётся долгом. Замер на проде
06.10: прощение добавилось у 11 учеников, ни у кого не убавилось.

tsk-1294: «после него» — только в том же узле (курсе, где лежит элемент). По
всему дереву критерий прощал темы, которые ученик не проходил: зачёт из дальней
темы (ДЗ вразнобой, массовый зачёт 22.07) читался как «ушёл вперёд». Случай
подкурса под корнем (2104) снят тем, что 2104 стал рекомендуемым; новый подкурс
внутри пройденной темы покрывает правило узла.

# Чего правило НЕ делает

Оно ничего не пересчитывает задним числом и ничего не закрывает за ученика:
баллы, попытки и отметки о прохождении не трогаются. Оно только снимает
обязательность — то есть может лишь убрать долг, но не добавить.

`tasks.created_at` у заданий, заведённых до tsk-692, равен NULL и читается как
«существовало всегда»: такие задания правило не прощает никогда и, попав в
незакрытые, блокируют прощение всего узла. В день выката это даёт ноль изменений
по заданиям — накопленное чинилось разово (tsk-690), правило чинит будущее.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.learning_gaps_service import learning_path_results_filter
from app.services.node_sequence import (
    NodeEntry,
    anchor_of,
    node_sequence,
    node_sequence_enabled,
    segment_entries,
    walk_steps,
)
from app.services.transparent_subcourse import task_key

logger = logging.getLogger(__name__)

_GRACE_CACHE_KEY = "tsk692_content_grace_cache"

# Порог зачёта задания. Держим то же значение, что в learning_engine_service:
# импортировать оттуда нельзя — движок сам зовёт этот модуль (кольцо импорта).
_PASS_THRESHOLD_RATIO = 0.5

# Уровни, которые движок считает обязательными к прохождению. Ровно тот же
# набор, что в фильтрах learning_engine_service и me_service.
_REQUIRED_LEVELS = ("required", "skippable")

# tsk-1330: префикс course_uid индивидуальных курсов (individual_courses_service).
INDIVIDUAL_UID_PREFIX = "ind:"


@dataclass(frozen=True)
class GracedItems:
    """Элементы, которые ученику показываются рекомендуемыми вместо обязательных."""

    tasks: frozenset[int] = frozenset()
    materials: frozenset[int] = frozenset()

    def __bool__(self) -> bool:
        return bool(self.tasks or self.materials)


EMPTY_GRACE = GracedItems()


@dataclass
class _Item:
    """Один обязательный элемент узла глазами правила."""

    kind: str  # "task" | "material"
    item_id: int
    course_id: int
    order_position: Optional[int]
    created_at: Optional[datetime]  # None — «существовало всегда»
    done: bool  # ученик элемент закрыл
    done_at: Optional[datetime]  # когда закрыл; None при done=True — неизвестно
    # tsk-996 (фаза B): действующий якорь задания — (id, order_position)
    # материала своего курса; None — задание в конце узла. Фаза D:
    # `anchor_course_id` — курс материала; у задания прозрачного подкурса это
    # может быть хозяин, и тогда в обходе задание стоит в голове хозяина.
    anchor_material_id: Optional[int] = None
    anchor_order_position: Optional[int] = None
    anchor_course_id: Optional[int] = None
    # tsk-1198: место задания прозрачного подкурса в списке хозяина — ключ
    # группы якоря в голове хозяина (фаза D), как у движка.
    host_order_position: Optional[int] = None
    # tsk-1403: `materials.placement` — у материала свой, у задания — его
    # материала-якоря; 'after_children' ставит элемент в хвост узла.
    placement: Optional[str] = None


@dataclass
class _Node:
    """Узел дерева: свои элементы + собранные из поддерева."""

    own: List[_Item] = field(default_factory=list)
    children: List[int] = field(default_factory=list)
    # (order_number, child_id) — порядок подкурсов для обхода (tsk-1261).
    child_order: List[Tuple[Optional[int], int]] = field(default_factory=list)


def grace_cache(db: AsyncSession) -> Dict[Tuple[int, int], GracedItems]:
    """Кеш правила, живущий ровно столько же, сколько сессия БД.

    Ключ — (ученик, корень дерева). За один HTTP-запрос движок обходит одно и то
    же дерево по многу раз (см. tsk-662), и без кеша каждый обход стоил бы трёх
    лишних запросов.
    """
    cache = db.info.get(_GRACE_CACHE_KEY)
    if cache is None:
        cache = {}
        db.info[_GRACE_CACHE_KEY] = cache
    return cache


def invalidate_grace_cache(db: AsyncSession) -> None:
    """Сбросить кеш правила: в этой сессии изменилось содержимое или прогресс."""
    db.info.pop(_GRACE_CACHE_KEY, None)


# Рёбра дерева и все обязательные элементы каждого узла — одним запросом на
# дерево. `path` защищает от цикла в `course_parents` тем же приёмом, что и
# остальные рекурсивные обходы в проекте (иначе запрос не вернул бы неверный
# ответ, а ушёл бы в бесконечную рекурсию).
_TREE_EDGES_SQL = """
WITH RECURSIVE tree AS (
    SELECT CAST(:root_id AS integer) AS node_id,
           ARRAY[CAST(:root_id AS integer)] AS path
    UNION ALL
    SELECT cp.course_id, t.path || cp.course_id
    FROM tree t
    JOIN course_parents cp ON cp.parent_course_id = t.node_id
    WHERE NOT cp.course_id = ANY(t.path)
)
SELECT DISTINCT cp.parent_course_id AS parent_id, cp.course_id AS child_id,
       cp.order_number
FROM course_parents cp
WHERE cp.parent_course_id IN (SELECT node_id FROM tree)
  AND cp.course_id IN (SELECT node_id FROM tree)
"""

_TREE_NODES_SQL = """
WITH RECURSIVE tree AS (
    SELECT CAST(:root_id AS integer) AS node_id,
           ARRAY[CAST(:root_id AS integer)] AS path
    UNION ALL
    SELECT cp.course_id, t.path || cp.course_id
    FROM tree t
    JOIN course_parents cp ON cp.parent_course_id = t.node_id
    WHERE NOT cp.course_id = ANY(t.path)
)
SELECT DISTINCT node_id FROM tree
"""

# Обязательные элементы дерева с датой появления и временем зачёта у ученика.
#
# Задание засчитано, если ПОСЛЕДНИЙ его результат — проходной (та же логика, что
# в compute_course_state) либо оно помечено пропущенным. Материал засчитан по
# student_material_progress. Время зачёта — момент, по которому и определяется,
# что было «до», а что «после».
#
# Признак «засчитано» (`done`) и время зачёта (`done_at`) — ДВЕ РАЗНЫЕ колонки, и
# это принципиально. Подставить зачёту без отметки времени условный ноль
# (`epoch`) нельзя: `T` узла упало бы в 1970, любой элемент курса оказался бы
# «новее последнего зачёта», и правило простило бы узел целиком — то есть сняло
# бы обязательность там, где ученик просто не дошёл. На боевой базе таких строк
# сегодня нет (проверено 27.08: 7264 зачтённых материала, ни одного без времени),
# но появиться они могут — например ручным зачётом мимо сервиса. Поэтому зачёт с
# неизвестным временем читается как «когда закрыл — неизвестно» и отменяет
# прощение узла, а не занижает его границу.
_TREE_ITEMS_SQL = f"""
/* tsk692-grace-items */
WITH last_per_task AS (
    SELECT DISTINCT ON (tr.task_id)
        tr.task_id, tr.score, tr.max_score, tr.submitted_at
    FROM task_results tr
    INNER JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL
    WHERE tr.user_id = :student_id
      -- tsk-992: сдача повтора не меняет «закрыто» и время закрытия.
      AND {learning_path_results_filter('tr')}
      AND tr.task_id IN (
          SELECT id FROM tasks
          WHERE course_id = ANY(:tree_ids)
            AND is_active = true
            AND requirement_level = ANY(:levels)
      )
    ORDER BY tr.task_id, tr.submitted_at DESC, tr.id DESC
)
SELECT
    'task' AS kind,
    t.id AS item_id,
    t.course_id,
    t.order_position,
    t.created_at,
    (
        stp.status = 'skipped'
        OR (
            lp.max_score > 0
            AND lp.score::float / lp.max_score >= :pass_threshold
        )
    ) AS done,
    CASE
        WHEN stp.status = 'skipped' THEN COALESCE(stp.skipped_at, stp.updated_at)
        WHEN lp.max_score > 0
             AND lp.score::float / lp.max_score >= :pass_threshold
            THEN lp.submitted_at
    END AS done_at,
    -- tsk-996 (фаза B): действующий якорь задания (материал того же курса,
    -- любой — и неактивный); иначе NULL — задание в конце узла. Фаза D:
    -- или материал прозрачного хозяина курса задания (tsk-1198) — только
    -- ПЕРВОГО, в порядке `transparent_links` и `TasksService.anchor_course_ids`:
    -- подкурс, по ошибке разметки прозрачный для двух уроков, ученик видит
    -- в первом, и якорь на материал второго не действует.
    am.id AS anchor_material_id,
    am.order_position AS anchor_order_position,
    am.course_id AS anchor_course_id,
    t.host_order_position,
    am.placement
FROM tasks t
LEFT JOIN materials am
    ON am.id = t.anchor_material_id
   AND (
       am.course_id = t.course_id
       OR am.course_id = (
           SELECT cp.parent_course_id FROM course_parents cp
           WHERE cp.course_id = t.course_id
             AND cp.is_transparent
           ORDER BY cp.order_number ASC NULLS LAST, cp.parent_course_id
           LIMIT 1
       )
   )
LEFT JOIN last_per_task lp ON lp.task_id = t.id
LEFT JOIN student_task_progress stp
    ON stp.task_id = t.id AND stp.student_id = :student_id
WHERE t.course_id = ANY(:tree_ids)
  AND t.is_active = true
  AND t.requirement_level = ANY(:levels)
UNION ALL
SELECT
    'material' AS kind,
    m.id,
    m.course_id,
    m.order_position,
    m.created_at,
    (smp.status IN ('completed', 'skipped')) AS done,
    CASE
        WHEN smp.status IN ('completed', 'skipped')
            THEN COALESCE(smp.completed_at, smp.skipped_at)
    END,
    NULL,
    NULL,
    NULL,
    NULL,
    m.placement
FROM materials m
LEFT JOIN student_material_progress smp
    ON smp.material_id = m.id AND smp.student_id = :student_id
WHERE m.course_id = ANY(:tree_ids)
  AND m.is_active = true
  AND m.requirement_level = ANY(:levels)
"""


async def compute_graced_items(
    db: AsyncSession,
    student_id: int,
    root_course_id: int,
) -> GracedItems:
    """Элементы дерева `root_course_id`, переставшие быть долгом для ученика.

    :param db: сессия БД.
    :param student_id: ID ученика.
    :param root_course_id: корень дерева курса. Передавать надо максимально
        верхний известный узел: правило смотрит и на предков, а выше
        переданного корня оно их не увидит.

        Отсюда известное ограничение. `compute_course_state` зовётся и для
        отдельных подкурсов (проверка `course_dependencies`), и там правило
        видит только поддерево этого подкурса. Если элемент прощён благодаря
        ПРЕДКУ подкурса — а так бывает ровно в одном случае, когда добавили
        целый новый подкурс без единого закрытого элемента, — состояние такого
        подкурса до COMPLETED не дойдёт, и зависимость на него останется
        запертой. Это не хуже, чем сегодня (замок и так висит), а не лучше;
        всё, что ученик видит сам — «следующий шаг», программа курса, процент на
        карточке — считается от корня и правилом покрыто. На 27.08 на проде
        случаев нет: единственное прощение живёт в курсе 1451, зависимостей на
        него нет ни одной.
    :returns: ID заданий и материалов, которые ученику показываются
        рекомендуемыми вместо обязательных. Пустой набор — правило не
        сработало нигде, поведение прежнее.
    """
    cache = grace_cache(db)
    cached = cache.get((student_id, root_course_id))
    if cached is not None:
        return cached

    if read_from_overrides_enabled():
        result = await _from_overrides(db, student_id, root_course_id)
    else:
        result = await _compute(db, student_id, root_course_id)
    cache[(student_id, root_course_id)] = result
    return result


async def graced_for_roots(
    db: AsyncSession, student_id: int, root_ids: Optional[Iterable[int]] = None
) -> GracedItems:
    """Прощённое по НЕСКОЛЬКИМ корням разом — для расчётов остатка (tsk-912).

    `root_ids=None` — все действующие записи ученика на курсы. Нужен там, где
    остаток считается одним SQL по всему дереву: норма домашней работы
    (`homework_volume_service`) и подрезка программы (`program_scope_service`).
    Обе считали остаток ВМЕСТЕ с прощёнными элементами, хотя сама выдача их
    не берёт (`homework_service._next_items`): норму требовали за то, что
    задать не могли. У Литовкина 12.09 в остатке сидело 21 задание Python
    при курсе, пройденном целиком, — ≈4% нормы.
    """
    if root_ids is None:
        root_ids = (
            await db.execute(
                text(
                    "SELECT course_id FROM user_courses "
                    " WHERE user_id = :sid AND is_active = true"
                ),
                {"sid": student_id},
            )
        ).scalars().all()
    tasks: Set[int] = set()
    materials: Set[int] = set()
    for root_id in root_ids:
        graced = await compute_graced_items(db, student_id, int(root_id))
        tasks |= graced.tasks
        materials |= graced.materials
    if not tasks and not materials:
        return EMPTY_GRACE
    return GracedItems(tasks=frozenset(tasks), materials=frozenset(materials))


REASON_NEW_CONTENT = "grace_new_content"
REASON_AHEAD = "grace_ahead"


def read_from_overrides_enabled() -> bool:
    """tsk-1361 Б2: брать понижённое из таблицы переопределений, а не считать.

    Рубильник `REQUIREMENT_OVERRIDE_READ_ENABLED` (по умолчанию выключен).
    Читается из окружения на каждый вызов: `Settings()` целиком здесь не нужен.
    """
    return os.getenv("REQUIREMENT_OVERRIDE_READ_ENABLED", "false").lower() in ("true", "1", "yes")


async def _from_overrides(
    db: AsyncSession, student_id: int, root_course_id: int
) -> GracedItems:
    """Понижённое ученику по единому источнику (tsk-1361), в пределах дерева корня.

    Строки в таблице общие для всех корней (решение оператора 15.10: прошёл
    тему в одном курсе — необязательно везде), но выдача — только элементы
    ЭТОГО дерева: движок и карточка курса вычитают из «всего» количество, и
    понижение из соседнего курса занизило бы их знаменатель. В набор входят и
    выпавшие номера программы (`program_trim`), и решения учителя.

    Индивидуальный курс (`ind:`) — как и при расчёте на лету, без понижений:
    иначе решение по основному курсу снимало бы замок tsk-1276.
    """
    # Отложенный импорт: requirement_override_service сам импортирует этот модуль.
    from app.services.requirement_override_service import resolve_levels

    root_uid = (
        await db.execute(
            text("SELECT course_uid FROM courses WHERE id = :root_id"),
            {"root_id": root_course_id},
        )
    ).scalar()
    if root_uid and root_uid.startswith(INDIVIDUAL_UID_PREFIX):
        return EMPTY_GRACE

    resolved = await resolve_levels(db, student_id)
    if not resolved.demoted:
        return EMPTY_GRACE
    tree_ids = [
        int(r[0])
        for r in (
            await db.execute(text(_TREE_NODES_SQL), {"root_id": root_course_id})
        ).fetchall()
    ]
    task_ids = [i for k, i in resolved.demoted if k == "task"]
    material_ids = [i for k, i in resolved.demoted if k == "material"]
    in_tree = (
        await db.execute(
            text(
                "SELECT 'task', id FROM tasks "
                " WHERE id = ANY(CAST(:t AS int[])) AND course_id = ANY(CAST(:tree AS int[])) "
                "UNION ALL "
                "SELECT 'material', id FROM materials "
                " WHERE id = ANY(CAST(:m AS int[])) AND course_id = ANY(CAST(:tree AS int[]))"
            ),
            {"t": task_ids, "m": material_ids, "tree": tree_ids},
        )
    ).fetchall()
    if not in_tree:
        return EMPTY_GRACE
    return GracedItems(
        tasks=frozenset(int(i) for k, i in in_tree if k == "task"),
        materials=frozenset(int(i) for k, i in in_tree if k == "material"),
    )


# Сколько из понижённого ученик уже закрыл — тем же признаком «закрыто», что
# и счётчики «сделано» (последний результат проходной либо пропуск; материал
# пройден или пропущен). Расчёт на лету закрытое не прощает никогда, а решение
# учителя и выпавший номер могут понизить и закрытое — без вычета «сделано»
# обогнало бы «всего».
_DONE_AMONG_SQL = f"""
/* tsk1361-done-among */
WITH last_per_task AS (
    SELECT DISTINCT ON (tr.task_id) tr.task_id, tr.score, tr.max_score
    FROM task_results tr
    INNER JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL
    WHERE tr.user_id = :student_id
      AND {learning_path_results_filter('tr')}
      AND tr.task_id = ANY(CAST(:t AS int[]))
    ORDER BY tr.task_id, tr.submitted_at DESC, tr.id DESC
)
SELECT
    (SELECT count(*) FROM (
        SELECT task_id FROM last_per_task
         WHERE max_score > 0 AND score::float / max_score >= :pass_threshold
        UNION
        SELECT task_id FROM student_task_progress
         WHERE student_id = :student_id AND status = 'skipped'
           AND task_id = ANY(CAST(:t AS int[]))
    ) d) AS tasks_done,
    (SELECT count(*) FROM student_material_progress
      WHERE student_id = :student_id AND status IN ('completed', 'skipped')
        AND material_id = ANY(CAST(:m AS int[]))) AS materials_done
"""


async def done_among(db: AsyncSession, student_id: int, graced: GracedItems) -> Tuple[int, int]:
    """(заданий, материалов) из `graced`, которые ученик уже закрыл."""
    if not graced:
        return 0, 0
    row = (
        await db.execute(
            text(_DONE_AMONG_SQL),
            {
                "student_id": student_id,
                "t": sorted(graced.tasks),
                "m": sorted(graced.materials),
                "pass_threshold": _PASS_THRESHOLD_RATIO,
            },
        )
    ).one()
    return int(row[0] or 0), int(row[1] or 0)


async def _compute(
    db: AsyncSession, student_id: int, root_course_id: int
) -> GracedItems:
    """Расчёт без кеша — набор прощённого из `compute_grace_reasons`."""
    reasons = await compute_grace_reasons(db, student_id, root_course_id)
    if not reasons:
        return EMPTY_GRACE
    return GracedItems(
        tasks=frozenset(i for k, i in reasons if k == "task"),
        materials=frozenset(i for k, i in reasons if k == "material"),
    )


async def compute_grace_reasons(
    db: AsyncSession, student_id: int, root_course_id: int
) -> Dict[Tuple[str, int], str]:
    """tsk-1361: прощённое дерева с кодом критерия, без кеша.

    Ключ — (`task`|`material`, id), значение — `REASON_NEW_CONTENT` (правило
    узла) или `REASON_AHEAD` (правило «ушёл вперёд»). Если сработали оба —
    пишется правило узла: его объяснение ученику понятнее.

    Расчёт: три запроса на дерево, дальше чистый Python.

    Запросы — узлы дерева, рёбра между ними и все обязательные элементы дерева
    сразу. Ни один из них не растёт по числу элементов или подкурсов: именно
    рост «запрос на узел» был первопричиной заторов движка (tsk-662), и
    повторять его здесь нельзя.

    tsk-1330: индивидуальный курс (`course_uid` вида `ind:…`) правилом не
    покрывается. Его собирают под одного ученика, и всё, что преподаватель
    добавил туда позже, добавлено именно ему — это долг, а не «новинка для
    прошедших». Иначе досыпанное в пройденный курс повторения прощалось и
    снимало замок с основных курсов (4569, 12.10).
    """
    root_uid = (
        await db.execute(
            text("SELECT course_uid FROM courses WHERE id = :root_id"),
            {"root_id": root_course_id},
        )
    ).scalar()
    if root_uid and root_uid.startswith(INDIVIDUAL_UID_PREFIX):
        return {}

    node_rows = (
        await db.execute(text(_TREE_NODES_SQL), {"root_id": root_course_id})
    ).fetchall()
    tree_ids = [int(r[0]) for r in node_rows]
    if not tree_ids:
        return {}

    edge_rows = (
        await db.execute(text(_TREE_EDGES_SQL), {"root_id": root_course_id})
    ).fetchall()

    item_rows = (
        await db.execute(
            text(_TREE_ITEMS_SQL),
            {
                "student_id": student_id,
                "tree_ids": tree_ids,
                "levels": list(_REQUIRED_LEVELS),
                "pass_threshold": _PASS_THRESHOLD_RATIO,
            },
        )
    ).fetchall()
    if not item_rows:
        return {}

    nodes: Dict[int, _Node] = {cid: _Node() for cid in tree_ids}
    for parent_id, child_id, order_number in edge_rows:
        parent = nodes.get(int(parent_id))
        if parent is not None and int(child_id) in nodes:
            parent.children.append(int(child_id))
            parent.child_order.append((order_number, int(child_id)))

    for (
        kind, item_id, course_id, order_position, created_at, done, done_at,
        anchor_material_id, anchor_order_position, anchor_course_id,
        host_order_position, placement,
    ) in item_rows:
        node = nodes.get(int(course_id))
        if node is None:
            continue
        node.own.append(
            _Item(
                kind=str(kind),
                item_id=int(item_id),
                course_id=int(course_id),
                order_position=order_position,
                created_at=created_at,
                done=bool(done),
                done_at=done_at,
                anchor_material_id=anchor_material_id,
                anchor_order_position=anchor_order_position,
                anchor_course_id=anchor_course_id,
                host_order_position=host_order_position,
                placement=placement,
            )
        )

    reasons: Dict[Tuple[str, int], str] = {}
    for course_id in nodes:
        subtree = _subtree_ids(nodes, course_id)
        items = [item for cid in subtree for item in nodes[cid].own]
        for item in _graced_in_node(items):
            reasons[(item.kind, item.item_id)] = REASON_NEW_CONTENT

    for item in _graced_by_position(nodes, root_course_id):
        reasons.setdefault((item.kind, item.item_id), REASON_AHEAD)

    if reasons:
        logger.info(
            "tsk-692: ученик %s, дерево курса %s — снята обязательность: "
            "заданий %s, материалов %s",
            student_id,
            root_course_id,
            sum(1 for k, _ in reasons if k == "task"),
            sum(1 for k, _ in reasons if k == "material"),
        )
    return reasons


def _subtree_ids(nodes: Dict[int, _Node], course_id: int) -> Set[int]:
    """ID узлов поддерева: сам курс и все его потомки.

    Обход итеративный, с множеством посещённых: `course_parents` — связь
    многие-ко-многим, один узел висит под несколькими родителями и попадает в
    дерево по строке на каждый путь, а не на узел (tsk-261). Без `visited`
    элементы такого узла учлись бы по нескольку раз, а цикл в иерархии увёл бы
    обход в бесконечность.
    """
    subtree: Set[int] = set()
    stack: List[int] = [course_id]
    while stack:
        current = stack.pop()
        if current in subtree or current not in nodes:
            continue
        subtree.add(current)
        stack.extend(nodes[current].children)
    return subtree


def _graced_in_node(items: Sequence[_Item]) -> Iterable[_Item]:
    """Незакрытые элементы узла, которым правило снимает обязательность.

    Узел прощает, если ученик его когда-то закрыл целиком: время последнего
    зачёта `T` определено, и КАЖДЫЙ незакрытый сейчас элемент появился позже
    `T`. Незакрытый элемент без даты появления (`created_at IS NULL`, задания
    старше tsk-692) считается существовавшим всегда — он не прощается сам и
    отменяет прощение всего узла.

    Зачёт без отметки времени тоже отменяет прощение: «закрыл, но неизвестно
    когда» — это отсутствие ответа на главный вопрос правила, а не разрешение
    сдвинуть границу в прошлое.
    """
    done = [i for i in items if i.done]
    if not done:
        # Ученик в этом узле не закрыл ничего — он его и не проходил.
        return ()
    if any(i.done_at is None for i in done):
        return ()

    undone = [i for i in items if not i.done]
    if not undone:
        return ()

    t_cut = max(i.done_at for i in done if i.done_at is not None)
    for item in undone:
        if item.created_at is None or item.created_at <= t_cut:
            # Есть незакрытый элемент, существовавший к моменту последнего
            # зачёта, — значит узел не был пройден. Не прощаем ничего.
            return ()
    return tuple(undone)


def _order_key(order_position: Optional[int], item_id: int) -> Tuple[int, int, int]:
    """Паритет с SQL `order_position ASC NULLS LAST, id ASC` (как `_order_key` движка)."""
    return (0 if order_position is not None else 1, order_position or 0, item_id)


def _walk_sequence(nodes: Dict[int, _Node], root_id: int) -> List[_Item]:
    """Все обязательные элементы дерева в порядке учебного обхода.

    tsk-996: порядок узла и обход — общая `node_sequence`; при
    NODE_SEQUENCE_ENABLED=false — прежний код (`_walk_sequence_legacy`).
    """
    if node_sequence_enabled():
        return _walk_sequence_by_node_sequence(nodes, root_id)
    return _walk_sequence_legacy(nodes, root_id)


def _walk_sequence_by_node_sequence(nodes: Dict[int, _Node], root_id: int) -> List[_Item]:
    """`_walk_sequence` по шагам `node_sequence` (tsk-996).

    Дерево уже загружено целиком (три запроса на дерево), поэтому обход идёт
    без запросов: подразделы узла — его `child_order`. Прозрачные подкурсы
    правило по-прежнему обходит как обычные подразделы.

    Фаза D: задание прозрачного подкурса с якорем на материал хозяина стоит в
    голове хозяина сразу после материала — там же, где его видит ученик
    (движок). Узел задания (`course_id`, по нему правило ищет зачёты «в том
    же узле») не меняется — меняется только место в обходе.
    """
    def children_of(course_id: int) -> List[Tuple[int, Optional[int]]]:
        node = nodes.get(course_id)
        if node is None:
            return []
        return [(child_id, order_number) for order_number, child_id in node.child_order]

    # Где элемент стоит в обходе: свой узел либо, для задания с якорем на
    # материал прозрачного хозяина (SQL уже отобрал только такие), — хозяин.
    placed: Dict[int, List[_Item]] = {cid: [] for cid in nodes}
    for cid, node in nodes.items():
        for item in node.own:
            host = item.anchor_course_id
            if (
                item.kind == "task"
                and item.anchor_material_id is not None
                and host is not None
                and int(host) != cid
                and int(host) in nodes
            ):
                placed[int(host)].append(item)
            else:
                placed[cid].append(item)

    sequence: List[_Item] = []
    by_node: Dict[int, List[NodeEntry]] = {}
    for course_id, segment in walk_steps(root_id, children_of):
        if course_id not in nodes:
            continue
        own = placed[course_id]
        if course_id not in by_node:
            by_node[course_id] = node_sequence(
                materials=[
                    (i.item_id, i.order_position, i.course_id, i.placement)
                    for i in own if i.kind == "material"
                ],
                tasks=[
                    (
                        i.item_id,
                        task_key(
                            i.order_position, i.item_id,
                            host_order_position=i.host_order_position,
                            absorbed=i.course_id != course_id,
                        ),
                        anchor_of(
                            i.anchor_material_id, i.anchor_order_position, i.course_id,
                            absorbed=i.course_id != course_id,
                            anchor_course_id=i.anchor_course_id,
                            host_course_id=course_id,
                            anchor_placement=i.placement,
                        ),
                    )
                    for i in own if i.kind == "task"
                ],
            )
        items = {(i.kind, i.item_id): i for i in own}
        sequence.extend(
            items[(e.kind, e.item_id)] for e in segment_entries(by_node[course_id], segment)
        )
    return sequence


def _walk_sequence_legacy(nodes: Dict[int, _Node], root_id: int) -> List[_Item]:
    """Прежний `_walk_sequence` — путь NODE_SEQUENCE_ENABLED=false (tsk-996).

    Порядок тот же, что у `LearningEngineService._walk_tree` (tsk-1250):
    материалы узла, затем его подкурсы по `order_number`, затем задания узла.
    Узел, висящий под несколькими родителями, учитывается по первому
    вхождению. Обход итеративный: глубина дерева на проде небольшая, но
    рекурсия здесь ничего не даёт, а цикл в иерархии отсекается `seen`.
    """
    sequence: List[_Item] = []
    seen: Set[int] = set()
    # Стек «что сделать»: ("node", id) — раскрыть узел, ("tasks", id) — выдать задания.
    stack: List[Tuple[str, int]] = [("node", root_id)]
    while stack:
        action, course_id = stack.pop()
        node = nodes.get(course_id)
        if node is None:
            continue
        if action == "tasks":
            sequence.extend(
                sorted(
                    (i for i in node.own if i.kind == "task"),
                    key=lambda i: _order_key(i.order_position, i.item_id),
                )
            )
            continue
        if course_id in seen:
            continue
        seen.add(course_id)
        sequence.extend(
            sorted(
                (i for i in node.own if i.kind == "material"),
                key=lambda i: _order_key(i.order_position, i.item_id),
            )
        )
        stack.append(("tasks", course_id))
        children = sorted(node.child_order, key=lambda c: _order_key(c[0], c[1]))
        for _order, child_id in reversed(children):
            stack.append(("node", child_id))
    return sequence


def _node_completed_before(item: _Item, node_items: Sequence[_Item]) -> bool:
    """tsk-1645: узел темы завершён К МОМЕНТУ появления элемента.

    Завершённым считается узел, в котором все элементы, существовавшие к
    моменту появления `item` (`created_at IS NULL` — «существовало всегда» —
    тоже блокирует, если не закрыто), имеют зачёт. Незакрытый старый
    элемент — признак «тема в работе»: ученик её ещё встретит в потоке, и
    досыпка ему обязательна. Ручной пропуск (`status='skipped'`) учителя
    здесь работает как обычный зачёт, но одиночный пропуск в непройденной
    теме завершённости не создаёт — незакрытые соседи узел «в работе»
    держат.
    """
    if item.created_at is None:
        return False
    for other in node_items:
        if other is item:
            continue
        if (other.created_at is None or other.created_at < item.created_at) and not other.done:
            return False
    return True


def _graced_by_position(nodes: Dict[int, _Node], root_id: int) -> List[_Item]:
    """tsk-1261: элементы, появившиеся ПОЗАДИ ученика, — не долг.

    Критерий «ушёл вперёд»: к моменту появления элемента X ученик уже закрыл
    хоть один элемент, стоящий ПОСЛЕ X в порядке обхода курса. Закрывает два
    живых случая, мимо которых проходит правило узла (`_graced_in_node`):

    * новый подкурс подвешен прямо к корню (2104 «Дотренировка», 05.10) —
      судить по корню бесполезно, в нём у любого есть незакрытое старое; а
      по порядку видно, что ученик уже решал темы после позиции подкурса;
    * задания вставлены в середину пройденной темы (10363–10382, 07.09) —
      правило узла отключалось от одного пропущенного старого задания.

    tsk-1645: критерий «ушёл вперёд» применяется только к узлу, завершённому
    к моменту появления X (`_node_completed_before`). Иначе правило понижало
    досыпку в ТЕКУЩУЮ тему идущего в срок ученика: зачёты позже позиции
    вставки в той же теме читались как «ушёл вперёд», хотя ученик стоял на
    этой теме (импорт 14008–14028 от 18.11: десятки учеников, сдающих в срок,
    получили пропуски новых заданий своей живой темы).

    Пропущенное ДО вставки при этом остаётся долгом: прощается только
    появившееся позже, чем ученик ушёл дальше. Элементы без даты появления
    (`created_at IS NULL`) не прощаются, зачёт без времени не считается
    доказательством «ушёл вперёд».
    """
    sequence = _walk_sequence(nodes, root_id)
    graced: List[_Item] = []
    # Идём с конца: для каждой позиции знаем самый РАННИЙ зачёт среди
    # элементов правее В ТОМ ЖЕ УЗЛЕ. X прощён, если этот зачёт раньше
    # появления X.
    #
    # tsk-1294: только свой узел. Зачёт из дальней темы не доказывает, что
    # ученик проходил тему X: ДЗ и работа на занятиях идут вразнобой, а
    # 22.07 у учеников ЕГЭ разом зачлись задания всех номеров. По всему
    # дереву правило прощало целые непройденные темы (4507: подразделы
    # задания 23 созданы 01.09 → next-item уводил в задание 24).
    earliest_after: Dict[int, datetime] = {}
    for item in reversed(sequence):
        node_earliest = earliest_after.get(item.course_id)
        if (
            not item.done
            and item.created_at is not None
            and node_earliest is not None
            and node_earliest < item.created_at
            and _node_completed_before(item, nodes[item.course_id].own)
        ):
            graced.append(item)
        if item.done and item.done_at is not None:
            if node_earliest is None or item.done_at < node_earliest:
                earliest_after[item.course_id] = item.done_at
    return graced
