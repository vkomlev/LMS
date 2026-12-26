"""Домашняя работа: выдача, состав, срок, выполнение (tsk-741, фаза 3).

Что здесь есть и чего намеренно нет:

- **Выдача** (`issue`) собирает состав из СЛЕДУЮЩИХ незавершённых элементов
  программы ученика — в том же учебном порядке, в каком их отдаёт дерево курса.
  Отсюда бесплатно выполняется требование «теорию учить дома»: материалы в
  дереве стоят перед заданиями своего узла, и в выдачу они попадают первыми.
  Своего порядка здесь не заводится — иначе домашняя работа однажды разошлась
  бы с тем, что показывает ученику кабинет.
- **Выполнение НЕ хранится.** Считается у источника: задание — есть верный
  результат, материал — есть отметка прохождения. Ученик работает обычным
  путём из кабинета, а не «внутри ДЗ»; своя колонка была бы вторым источником
  правды и разъехалась бы с фактом в первый же день.
- **Ручной зачёт преподавателя пункт ДЗ закрывает.** Здесь — намеренно, в
  отличие от расчёта темпа (`homework_volume_service`), где ручные зачёты
  отсечены. Это два разных вопроса: «сделано ли задание» решает преподаватель
  (зачёл — значит закрыто, иначе он видел бы красную отметку, которую сам же
  и снял), а «с какой скоростью работает человек» — вопрос про его
  собственные сдачи, и ручные зачёты там задрали бы норму до недостижимой.
- **Отменённые выдачи остаются.** `cancelled_at` вместо удаления: преподаватель
  должен видеть, что задавал и почему передумал, а счётчики за прошлые недели
  не должны меняться задним числом.
- **Решённое после отмены своей выдачи не теряется (tsk-968).** Каждое
  переиздание пересобирает состав заново и корректно пропускает уже решённое
  — иначе завело бы дубль. Но если к моменту решения задание уже не входило
  ни в одну действующую выдачу (старая отменена раньше решения, новая его уже
  не предложит), ему было некуда попасть. `get_current`/`status_for_students`
  досчитывают такие «осиротевшие» решения поверх состава текущей выдачи
  (`_load_orphaned_items`/`_ORPHANED_COUNTS_SQL`) — работа не хранится нигде
  отдельно, это то же самое «считаем у источника», только не ограниченное
  списком одной выдачи.

Одна действующая выдача на ученика: новая гасит предыдущую (`cancelled_at`).
Иначе «текущее ДЗ» перестаёт быть определённым — а именно этот вопрос задаёт и
ученик в кабинете, и преподаватель перед занятием.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import (
    attendance_service,
    course_activity_service,
    homework_volume_service,
    junior_ege_content_service,
    program_scope_service,
)
# tsk-867: вес элемента — состав набирается до бюджета времени, а не до штук.
from app.services.lesson_window_sql import in_lesson_sql
from app.services.learning_gaps_service import learning_path_results_filter
from app.services.task_effort_service import (
    MATERIAL_EFFORT_SECONDS_PROXY,
    EffortTable,
    effort_for_tasks,
    load_effort_table,
)

logger = logging.getLogger(__name__)

#: Статусы дерева, означающие «с элементом покончено» — брать в ДЗ нечего.
_DONE_STATUSES = ("PASSED", "COMPLETED", "SKIPPED")

#: Задание, упершееся в лимит попыток, в домашнюю работу не кладём: ученик
#: физически не сможет его сдать, а в сводке оно будет висеть невыполненным.
_UNASSIGNABLE_TASK_STATUSES = ("BLOCKED_LIMIT",)

#: tsk-882: сколько пунктов сверх набора просмотреть вперёд. Нужно, чтобы
#: увидеть начало СЛЕДУЮЩЕЙ темы: без запаса набор кончается ровно на границе
#: и «что идёт дальше» неизвестно.
_THEORY_AHEAD_LOOKAHEAD = 20

#: Сколько материалов следующей темы уходит домой сверх бюджета. Требование
#: оператора 10.09: теорию читают дома, занятие — для работы, поэтому при
#: закрытии темы теория следующей задаётся ОБЯЗАТЕЛЬНО, даже если недельный
#: бюджет уже выбран. Потолок затем, что у тем разный размер: медиана — 4
#: материала, девять из десяти тем укладываются в семь, но есть и курс на 29,
#: и вот он превратил бы домашнюю работу в марафон.
_THEORY_AHEAD_MAX_ITEMS = 6

#: tsk-984: окно без свободных вечеров (следующее занятие завтра) — заданий не
#: даём, только теорию впереди, и не больше стольких материалов. Вечер после
#: занятия — не рабочий; шесть материалов «сверх бюджета» превращали его в
#: 46 минут при бюджете 29 (Леканова, 15.09).
_SHORT_WINDOW_THEORY_MAX_ITEMS = 3

#: tsk-1165: бюджет короткого окна, когда теории впереди не осталось.
#:
#: Правило tsk-984 «нет свободного вечера — только теория» у того, кто теорию
#: уже прошёл, означало «не задавать ничего»: карточка пустая, и ученик видит
#: поломку, а не замысел (Хайрварова 29.09: «была на уроке, но ДЗ не
#: обновилось» — за сутки так остались без выдачи 11 человек). Решение
#: оператора 29.09: задавать НЕМНОГО и объяснять, почему немного.
#:
#: Четверть часа — это два-три задания: вечер после занятия не рабочий, и
#: смысл здесь не в норме, а в том, чтобы человек не потерял нить до
#: завтрашнего урока. Основной объём по-прежнему ложится на длинное окно.
_SHORT_WINDOW_MIN_MINUTES = 15

#: tsk-1006: с какого недобора до нормы (в минутах на окно) добавляем
#: желательный ярус. Меньше — это один пункт на две минуты, шум.
_EXTRA_TIER_MIN_MINUTES = 10


def _homework_driven_sql(kind: str, item_id: str, ts: str) -> str:
    """Работа сделана ДОМА по выданному ДЗ: пункт был в выдаче ученику до
    момента `ts`, и `ts` не попал в окно занятия (tsk-1291).

    Такая работа не говорит, «над чем ученик работает сейчас»: её выбрала сама
    выдача. Учитывать её в активности — значит замкнуть кольцо: ДЗ из старого
    курса → ученик его решает → старый курс снова «последний» → следующее ДЗ
    опять оттуда. Работа на уроке и самостоятельная — по-прежнему в счёт.
    """
    return (
        "(EXISTS (SELECT 1 FROM homework_item hi "
        "   JOIN homework_assignment ha ON ha.id = hi.homework_id "
        "  WHERE ha.student_id = :sid "
        f"   AND hi.{kind}_id = {item_id} AND ha.issued_at <= {ts}) "
        f" AND NOT {in_lesson_sql(ts, ':sid')})"
    )


#: Корни ученика вне программы — сначала тот, где он работал последним (tsk-913).
#: Без активности вовсе — в порядке записи, как раньше: другого ориентира нет.
#: Домашняя работа по выданному ДЗ в активность не входит (tsk-1291).
_ROOTS_BY_ACTIVITY_SQL = f"""
WITH RECURSIVE roots AS (
    SELECT uc.course_id AS root, uc.course_id, uc.order_number
      FROM user_courses uc
     WHERE uc.user_id = :sid AND uc.is_active = true
    UNION
    SELECT r.root, cp.course_id, r.order_number
      FROM roots r
      JOIN course_parents cp ON cp.parent_course_id = r.course_id
),
last_task AS (
    SELECT r.root, max(tr.submitted_at) AS at
      FROM roots r
      JOIN tasks t ON t.course_id = r.course_id
      JOIN task_results tr ON tr.task_id = t.id AND tr.user_id = :sid
     WHERE NOT {_homework_driven_sql("task", "t.id", "tr.submitted_at")}
     GROUP BY r.root
),
last_material AS (
    SELECT r.root, max(coalesce(smp.completed_at, smp.skipped_at)) AS at
      FROM roots r
      JOIN materials m ON m.course_id = r.course_id
      JOIN student_material_progress smp
        ON smp.material_id = m.id AND smp.student_id = :sid
     WHERE NOT {_homework_driven_sql(
         "material", "m.id", "coalesce(smp.completed_at, smp.skipped_at)"
     )}
     GROUP BY r.root
)
SELECT r.root
  FROM (SELECT DISTINCT root, order_number FROM roots) r
  LEFT JOIN last_task lt ON lt.root = r.root
  LEFT JOIN last_material lm ON lm.root = r.root
 ORDER BY greatest(lt.at, lm.at) DESC NULLS LAST,
          r.order_number ASC NULLS LAST, r.root
"""


async def order_roots_by_activity(db: AsyncSession, *, student_id: int) -> list[int]:
    """Корневые курсы ученика (все ``user_courses``) в порядке последней
    активности по своему дереву — первый элемент и есть «курс, над которым
    ученик работает сейчас» (tsk-913/tsk-917). Без активности вовсе — в
    порядке записи, как раньше: другого ориентира нет.

    Публичная обёртка над `_ROOTS_BY_ACTIVITY_SQL`, вынесенная из `_next_items`
    для переиспользования на экране прогресса (tsk-917, п.4) — тот же принцип,
    не второй способ определения «активного курса».
    """
    return list(
        (await db.execute(text(_ROOTS_BY_ACTIVITY_SQL), {"sid": student_id}))
        .scalars()
        .all()
    )


async def _program_roots(db: AsyncSession, *, student_id: int) -> list[int]:
    """Корневые курсы программы подготовки ученика (tsk-869).

    Пустой список — ученик вне программ ЕГЭ/ОГЭ; тогда домашнюю работу берут
    из всех его курсов, как было раньше: других ориентиров у такого ученика
    нет.

    Программу определяет `homework_volume_service` — здесь она НЕ выбирается
    заново, иначе «программа ученика» стала бы двумя разными ответами в двух
    местах (у ОГЭшника, которому открыли материалы ЕГЭ, они разошлись бы
    сразу).
    """
    program = await homework_volume_service.program_for_student(
        db,
        student_id=student_id,
        grade=(
            await db.execute(
                text("SELECT school_grade FROM users WHERE id = :uid"),
                {"uid": student_id},
            )
        ).scalar(),
        today=datetime.now(timezone.utc).date(),
    )
    return list(program["root_ids"]) if program else []


async def _next_items(
    db: AsyncSession,
    *,
    student_id: int,
    limit: int,
    minutes_budget: Optional[int] = None,
    effort_table: Optional[EffortTable] = None,
    theory_only: bool = False,
    exclude: Optional[set[tuple[str, int]]] = None,
    theory_ahead: bool = True,
) -> list[dict[str, Any]]:
    """Следующие незавершённые элементы программы ученика — до бюджета.

    tsk-1006: `exclude` — пункты, уже взятые в другой ярус той же выдачи;
    `theory_ahead=False` — без надбавки теории следующей темы (желательный
    ярус идёт следом за обязательным, и теорию тот уже взял).

    tsk-984: `theory_only` — окно без свободных вечеров: берутся только
    ведущие материалы (до `limit`), задания не выдаются, надбавка теории
    следующей темы не применяется.

    Идёт по корневым курсам в порядке `user_courses.order_number` и внутри
    каждого — по учебному порядку дерева (`manual_progress_service.
    get_student_progress`). Дорого (обход дерева), но выдача бывает раз в
    занятие на ученика; чтение готового ДЗ этот путь не трогает вовсе.

    **Набор идёт до БЮДЖЕТА ВРЕМЕНИ** (`minutes_budget`, tsk-867), а `limit` —
    ограждение сверху по штукам. Ограничения работают вместе, и кончается
    набор по тому, которое сработает раньше:

    * без ограждения серия заданий с выбором ответа по 12-15 секунд набрала бы
      недельные 75 минут только на трёхстах штуках — это не учебная работа;
    * без бюджета времени двадцать задач с решением дают 79 минут там, где
      двадцать тестов дают четыре, — то есть ровно тот разброс, ради которого
      задача и заводилась.

    Первый элемент берётся всегда, даже если он один перекрывает бюджет:
    выдача без состава бессмысленна, а «задача на 40 минут» — это законный
    состав из одного пункта, а не ошибка расчёта.

    `minutes_budget=None` (вес не измерен) — набор по штукам, как раньше.
    """
    # Локальный импорт: `manual_progress_service` тянет движок и репозитории,
    # а этот модуль зовут из сводки преподавателя — цикла быть не должно.
    from app.services import manual_progress_service
    from app.services.content_grace_service import compute_graced_items

    # tsk-869: у ученика программы подготовки состав берётся ТОЛЬКО из её
    # курсов. Раньше обход шёл по всем записям `user_courses`, и домой уходило
    # что угодно из соседних курсов — на проде так попадали «Собираем
    # Бот-Угадайку», «Знакомство с SQLite», вводные курсы школы. К экзамену
    # это не готовит, а место в недельном объёме занимает.
    #
    # Вне программ подготовки поведение прежнее: там «программа ученика» — и
    # есть все его курсы, других ориентиров нет.
    roots = await _program_roots(db, student_id=student_id)
    if not roots:
        # tsk-913: вне программы курсы идут в порядке ПОСЛЕДНЕЙ АКТИВНОСТИ, а
        # не записи. Правило оператора 12.09: «ДЗ должно быть по курсу, над
        # которым сейчас работает ученик». Порядок записи это не отражает:
        # первым в нём стоит то, на что записали раньше всех, — обычно летний
        # курс, который забросили, — и домой уходили его хвосты, пока ученик
        # уже занимался другим. Активность считается по ВСЕМУ дереву корня:
        # ученик работает в подкурсах, а записан на корень.
        roots = await order_roots_by_activity(db, student_id=student_id)

    # tsk-886: курсы, выведенные из работы, в подбор не идут — ни корнем, ни
    # темой внутри дерева. Каскада нет (граница tsk-873): выключенный корень не
    # выключает подкурсы, поэтому проверяется КАЖДЫЙ узел, а не только корень.
    # Берём весь список разом: он ограничен числом выведенных курсов (на 10.09
    # их ноль из 843), а спрашивать про каждый узел обхода было бы дороже.
    inactive_courses = await course_activity_service.load_inactive_course_ids(db)
    roots = [c for c in roots if int(c) not in inactive_courses]

    # tsk-1276: закрытый замком корень домой не задаём — вместо него идёт курс,
    # который надо пройти раньше (обычно индивидуальный курс повторения). Он
    # стоит первым: пока замок висит, вся работа — там. Без этого программа
    # ученика (88, 112) не видела курса повторения вовсе, и 07.10 ученику под
    # замком автоматически выдали задания закрытого курса.
    from app.services import dependency_lock_service

    locks = await dependency_lock_service.locked_roots(db, student_id)
    if locks:
        # По цепочке до первого открытого курса («112 -> 88 -> 2106» даёт 2106):
        # промежуточный курс сам закрыт, задавать из него нельзя. Выведенный
        # из работы пререквизит тоже не задаём.
        required = list(dict.fromkeys(
            dependency_lock_service.first_open(locks, int(c))
            for c in roots if int(c) in locks
        ))
        required = [c for c in required if c not in locks and c not in inactive_courses]
        roots = required + [c for c in roots if int(c) not in locks and c not in required]

    # tsk-882: собираем НЕ ТОЛЬКО набор, но и хвост за ним — что идёт следом
    # по учебному порядку. Без хвоста не ответить на вопрос «закрывает ли эта
    # выдача тему» и нечем взять теорию следующей.
    pending: list[dict[str, Any]] = []
    lookahead = limit + _THEORY_AHEAD_LOOKAHEAD
    for course_id in roots:
        if len(pending) >= lookahead:
            break
        progress = await manual_progress_service.get_student_progress(
            db, student_id=student_id, course_id=int(course_id)
        )
        # tsk-838: содержимое, добавленное в курс ПОСЛЕ того, как ученик прошёл
        # тему, для него необязательно (правило tsk-692) — движок такие элементы
        # не предлагает и не считает в прогрессе. Выдача про это правило не
        # знала и клала их в домашнюю работу: ученица прошла «Первую программу»
        # 21 июля, 7 сентября в курс досыпали два задания, и 8 сентября они
        # пришли ей на дом как долг по пройденной теме.
        graced = await compute_graced_items(db, student_id, int(course_id))

        for item in progress.get("items", []):
            if len(pending) >= lookahead:
                break
            if item["item_type"] not in ("task", "material"):
                continue
            if item["status"] in _DONE_STATUSES:
                continue
            # tsk-886: тема (подкурс) выведена из работы — её содержимое домой
            # не задаём, хотя в прогрессе ученика оно по-прежнему видно.
            if int(item["course_id"]) in inactive_courses:
                continue
            item_id = int(item["item_id"])
            if exclude and (item["item_type"], item_id) in exclude:
                continue
            if item["item_type"] == "task" and item_id in graced.tasks:
                continue
            if item["item_type"] == "material" and item_id in graced.materials:
                continue
            if (
                item["item_type"] == "task"
                and item_id in await junior_ege_content_service.hidden_task_ids(
                    db, student_id=student_id, course_id=int(item["course_id"])
                )
            ):
                continue
            if (
                item["item_type"] == "task"
                and item["status"] in _UNASSIGNABLE_TASK_STATUSES
            ):
                continue
            pending.append(
                {
                    "kind": item["item_type"],
                    "item_id": int(item["item_id"]),
                    "title": item.get("title"),
                    # tsk-882: тема, которой принадлежит пункт. Нужна только
                    # здесь и наружу не отдаётся — снимается перед возвратом.
                    "topic_id": int(item["course_id"]),
                }
            )

    if theory_only:
        # Только материалы, и только до первого невыполненного задания: за
        # ним начинается работа, а не чтение.
        theory: list[dict[str, Any]] = []
        for item in pending:
            if item["kind"] != "material":
                break
            theory.append(item)
            if len(theory) >= limit:
                break
        return _strip_topics(theory)

    picked = pending[:limit]
    if minutes_budget is not None and effort_table is not None and picked:
        picked = _trim_to_budget(
            picked,
            minutes_budget=minutes_budget,
            weights=await effort_for_tasks(
                db,
                task_ids=[i["item_id"] for i in picked if i["kind"] == "task"],
                table=effort_table,
            ),
            table=effort_table,
        )
    if not theory_ahead:
        return _strip_topics(picked)
    return _strip_topics(_with_theory_ahead(picked, pending))


def _with_theory_ahead(
    picked: list[dict[str, Any]], pending: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Добавить теорию следующей темы, если эта выдача закрывает текущую.

    Требование оператора 10.09: «теорию желательно изучать дома (материалы и
    видео), поэтому если тема подходит к концу — обязательно задавать теорию
    на дом». Смысл в том, чтобы занятие уходило на работу, а не на чтение:
    ученик приходит, уже зная материал следующей темы.

    Условие «тема подходит к концу» берётся не порогом в процентах, а фактом:
    после этой выдачи в теме не остаётся ни одного незавершённого пункта.
    Порог пришлось бы подбирать, а факт виден точно — и ровно он означает,
    что на следующем занятии человек будет уже в новой теме.

    Материалы добавляются СВЕРХ бюджета времени, как и первый элемент выдачи:
    иначе правило не работало бы в самом частом случае — тема закрывается
    заданиями, набранными ровно под бюджет, и теории места уже нет.

    Ничего не делает, если выдача пуста, тему не закрывает или следующая тема
    начинается сразу с задания (теории у неё нет).
    """
    if not picked:
        return picked
    taken = {(i["kind"], i["item_id"]) for i in picked}
    tail = [i for i in pending if (i["kind"], i["item_id"]) not in taken]

    current_topic = picked[-1]["topic_id"]
    if any(i["topic_id"] == current_topic for i in tail):
        return picked  # тема не закрывается — теория следующей не к спеху

    ahead: list[dict[str, Any]] = []
    for item in tail:
        # Только ведущие материалы следующей темы: дошли до её первого
        # задания — теория кончилась, дальше уже работа.
        if item["kind"] != "material" or item["topic_id"] == current_topic:
            break
        ahead.append(item)
        if len(ahead) >= _THEORY_AHEAD_MAX_ITEMS:
            break
    if ahead:
        logger.info(
            "ДЗ: тема %s закрывается выдачей, добавляем теорию следующей: %s материалов",
            current_topic, len(ahead),
        )
    return picked + ahead


def _strip_topics(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Убрать служебное поле темы: наружу состав выдачи отдаётся без него."""
    return [{k: v for k, v in item.items() if k != "topic_id"} for item in items]


async def _items_minutes(
    db: AsyncSession, *, items: list[dict[str, Any]], table: EffortTable
) -> int:
    """Во сколько минут работы оценивается состав выдачи.

    Оценка, а не обещание: вес задания — медиана времени «открыл → ответил»
    без чтения теории и без повторных попыток, а вес материала вовсе прокси
    ([[tsk-868]]). Поэтому на экране число подписано «≈».
    """
    weights = await effort_for_tasks(
        db,
        task_ids=[i["item_id"] for i in items if i["kind"] == "task"],
        table=table,
    )
    seconds = 0.0
    for item in items:
        if item["kind"] == "material":
            # tsk-904: измеренный вес теории, когда наблюдений хватает.
            seconds += table.material_effort_seconds()
        else:
            seconds += weights.get(item["item_id"]) or table.overall or 0.0
    return int(round(seconds / 60))


def _trim_to_budget(
    picked: list[dict[str, Any]],
    *,
    minutes_budget: int,
    weights: dict[int, Optional[float]],
    table: EffortTable,
) -> list[dict[str, Any]]:
    """Обрезать набранный список по бюджету времени (tsk-867).

    Элемент, которого нет в таблице весов (задание удалено между обходом и
    взвешиванием), считается по общей медиане, а не пропускается: пропуск
    занизил бы бюджет молча и пустил бы в выдачу лишний пункт.
    """
    budget_seconds = minutes_budget * 60.0
    spent = 0.0
    result: list[dict[str, Any]] = []
    for item in picked:
        if item["kind"] == "material":
            cost = table.material_effort_seconds()
        else:
            cost = weights.get(item["item_id"]) or table.overall or 0.0
        # Первый пункт берётся всегда: выдача без состава бессмысленна, а одна
        # задача на сорок минут — законный состав, а не ошибка расчёта.
        if result and spent + cost > budget_seconds:
            break
        result.append(item)
        spent += cost
    return result


async def issue(
    db: AsyncSession,
    *,
    student_id: int,
    due_at: datetime,
    source: str,
    issued_by: Optional[int] = None,
    occurrence_id: Optional[int] = None,
    volume_override: Optional[int] = None,
    note: Optional[str] = None,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Выдать домашнюю работу. Гасит предыдущую действующую выдачу.

    Args:
        db: async session (коммит — на вызывающем).
        student_id: кому.
        due_at: срок — обычно начало следующего занятия.
        source: `auto` (по формуле) или `teacher` (рука преподавателя).
        issued_by: кто выдал; None у автоматической выдачи.
        occurrence_id: занятие, после которого выдано.
        volume_override: сколько элементов задать вместо расчёта формулы —
            преподаватель вправе задать своё число, норма при этом всё равно
            считается и уходит в `volume_details` (иначе потом не понять, от
            чего он отступил и на сколько).
        note: комментарий преподавателя.
        now: момент выдачи (для тестов).

    Returns:
        Словарь выдачи — тот же, что отдаёт `get_current`.

    Raises:
        ValueError: срок в прошлом либо в программе не осталось элементов.
    """
    moment = now or datetime.now(timezone.utc)
    if due_at <= moment:
        raise ValueError("Срок домашней работы должен быть в будущем.")

    # tsk-798: объём программы пересчитывается ЗДЕСЬ, до подбора состава.
    # Порядок важен: план решает, какие задания вообще попадут ученику в обход,
    # и посчитай мы его после — первая выдача собралась бы по старому объёму.
    # Выдача происходит раз в несколько дней, то есть план обновляется ровно
    # с той частотой, с какой меняется картина, и без отдельного расписания.
    await program_scope_service.refresh_for_student(
        db, student_id=student_id, now=moment
    )

    plan = await homework_volume_service.compute(db, student_id=student_id, now=moment)
    # Дни — до БЛИЖАЙШЕГО целого, не отбрасыванием: выдача идёт через час
    # после начала занятия (отметка явки), а срок — начало следующего, и
    # «5 дней 23 часа» с отбрасыванием давало 5 вместо 6. На проде 17.09 у
    # Тихомировой окно чт→ср получило долю 0.8 вместо 1.0 (tsk-984).
    days = max(int(round((due_at - moment).total_seconds() / 86400)), 1)
    # tsk-984: доля недели — по свободным вечерам, а не по дням. Вечер после
    # занятия не рабочий: у «вторник–среда» окно вт→ср — ноль вечеров, и вся
    # норма ложится на ср→вт. Сумма долей за неделю по-прежнему единица.
    lesson_days = await attendance_service.lesson_days_per_week(db, student_id=student_id)
    share = attendance_service.free_evening_share(
        window_days=days, lesson_days_per_week=lesson_days,
    )
    # tsk-984 / tsk-1165: «короткое окно» — до следующего занятия нет ни
    # одного свободного вечера. Сначала пробуем дать только теорию; если её
    # впереди нет, `theory_only` снимается и идёт небольшой набор заданий
    # (см. ниже). `short_window` остаётся признаком режима: он решает и
    # подпись на экране, и то, что желательного яруса здесь не бывает.
    short_window = volume_override is None and share <= 0
    theory_only = short_window
    minutes_budget = homework_volume_service.minutes_for_window(plan, share=share)

    # tsk-867: ведёт БЮДЖЕТ ВРЕМЕНИ, штуки остаются ограждением. Ограждением
    # служит штучный ПОТОЛОК, а не штучная норма: норма посчитана из того же
    # «факт × 1.2», что и минутная, и взяв её, мы бы отдали ведущую роль
    # обратно штукам — то есть не изменили бы ничего.
    #
    # Явное число преподавателя отменяет бюджет времени целиком: он сказал
    # «задай двенадцать», и получить в ответ четыре — не то, о чём он просил.
    if volume_override is not None:
        volume, minutes_budget = int(volume_override), None
    elif theory_only:
        volume = _SHORT_WINDOW_THEORY_MAX_ITEMS
    elif minutes_budget is not None:
        volume = max(
            int(round(
                homework_volume_service.ceiling_for(plan.fact_per_week) * share
            )),
            1,
        )
    else:
        volume = homework_volume_service.volume_for_window(plan, share=share)
    if volume <= 0:
        raise ValueError(
            "Программа пройдена: ученик идёт с опережением, и задавать больше "
            "нечего. Добавьте ему курс — тогда домашняя работа появится снова."
        )

    effort_table = (
        await load_effort_table(db)
        if minutes_budget is not None and not theory_only else None
    )
    items = await _next_items(
        db,
        student_id=student_id,
        limit=volume,
        minutes_budget=None if theory_only else minutes_budget,
        effort_table=effort_table,
        theory_only=theory_only,
    )
    if not items and theory_only:
        # tsk-1165: теории впереди нет — вместо пустой карточки даём короткий
        # набор заданий на четверть часа. Вес нужен обязательно: без него
        # бюджет времени не работает, и «немного» превратилось бы в обычную
        # выдачу по штукам.
        effort_table = effort_table or await load_effort_table(db)
        theory_only = False
        minutes_budget = _SHORT_WINDOW_MIN_MINUTES
        items = await _next_items(
            db,
            student_id=student_id,
            limit=volume,
            minutes_budget=minutes_budget,
            effort_table=effort_table,
        )
    if not items:
        raise ValueError(
            "Программа пройдена: ученик идёт с опережением, и задавать больше "
            "нечего. Добавьте ему курс — тогда домашняя работа появится снова."
        )

    # tsk-1006: желательный ярус — «чтобы нагнать норму». Обязательный объём
    # ограничен шагом роста от темпа ученика, а «нужно к сроку» у отстающего
    # выше; разница на это окно и есть желательное. Тем же порядком, следом
    # за обязательным, без надбавок. Только при автоматическом расчёте: явное
    # число преподавателя — его решение целиком; на окне «только теория» и
    # без измеренного веса яруса нет.
    #
    # tsk-1646: разрыв меряем между ПЛАНОВЫМ нормативом и ФАКТОМ, а не между
    # целью и нормативом. Нагон за пропуски занятий (tsk-914) поднимает
    # норматив до цели, и «target = minutes = 90 при факте 60» (ученик 4508)
    # гасило рекомендацию у неработающего. Порог _EXTRA_TIER_MIN_MINUTES
    # остаётся для идущих в срок; отстающим (по тому же критерию, что и
    # «on_track» в расчёте нормы, — факт ниже цели, — или с просроченной
    # выдачей) хватает бюджета в одну минуту: короткое окно не должно
    # добивать рекомендацию (ученик 4675: бюджет 4 мин при разрыве 22).
    extra_items: list[dict[str, Any]] = []
    extra_budget: Optional[int] = None
    if (
        volume_override is None
        and not theory_only
        # tsk-1165: в коротком окне ярус «чтобы нагнать» неуместен — мы тут
        # наоборот сознательно задаём меньше нормы.
        and not short_window
        and minutes_budget is not None
        and effort_table is not None
        and plan.minutes_per_week is not None
        and plan.fact_minutes_per_week is not None
        and plan.target_minutes_per_week is not None
    ):
        gap_per_week = plan.minutes_per_week - plan.fact_minutes_per_week
        behind = plan.fact_minutes_per_week < plan.target_minutes_per_week
        overdue = False
        if not behind:
            # Действующая выдача с истёкшим сроком и несданными пунктами —
            # тот же критерий, что в сводке преподавателя (`is_overdue`).
            status = await status_for_students(
                db, student_ids=[student_id], now=moment
            )
            overdue = bool(status.get(student_id, {}).get("is_overdue"))
        if gap_per_week > 0:
            min_budget = 1 if (behind or overdue) else _EXTRA_TIER_MIN_MINUTES
            extra_budget = int(round(gap_per_week * share))
            if extra_budget >= min_budget:
                extra_items = await _next_items(
                    db,
                    student_id=student_id,
                    limit=max(volume, 1),
                    minutes_budget=extra_budget,
                    effort_table=effort_table,
                    exclude={(i["kind"], int(i["item_id"])) for i in items},
                    theory_ahead=False,
                )
            else:
                extra_budget = None

    await db.execute(
        text(
            "UPDATE homework_assignment SET cancelled_at = :now "
            " WHERE student_id = :sid AND cancelled_at IS NULL"
        ),
        {"sid": student_id, "now": moment},
    )

    details = plan.as_details()
    details["requested_volume"] = volume
    details["window_days"] = days
    # tsk-984: из чего сложилась доля окна — чтобы «почему сегодня только
    # теория» и «почему в среду вся неделя» читались по снимку.
    details["lesson_days_per_week"] = lesson_days
    details["free_evening_share"] = round(share, 2)
    details["theory_only"] = theory_only
    # tsk-1165: почему задано немного — это и объясняет экран ученику.
    details["short_window"] = short_window
    if volume_override is not None:
        details["volume_override"] = int(volume_override)
    # tsk-867: снимок бюджета и фактического веса состава. Пересчитывать вес
    # при чтении нельзя: таблица весов живая, и «сколько минут было задано»
    # менялось бы задним числом при каждом открытии экрана.
    if minutes_budget is not None and effort_table is not None:
        details["minutes_budget"] = minutes_budget
        details["planned_minutes"] = await _items_minutes(
            db, items=items, table=effort_table
        )
    # tsk-1006: снимок желательного яруса — бюджет и вес; ноль пунктов при
    # ненулевом бюджете значит «нагонять уже нечем» (программа кончилась).
    details["extra_minutes_budget"] = extra_budget
    details["extra_volume"] = len(extra_items)
    if extra_items and effort_table is not None:
        details["extra_planned_minutes"] = await _items_minutes(
            db, items=extra_items, table=effort_table
        )

    homework_id = (
        await db.execute(
            text(
                "INSERT INTO homework_assignment "
                "  (student_id, issued_at, due_at, source, issued_by, occurrence_id, "
                "   planned_volume, volume_details, note) "
                "VALUES (:sid, :now, :due, :source, :by, :occ, :vol, "
                "        CAST(:details AS jsonb), :note) "
                "RETURNING id"
            ),
            {
                "sid": student_id,
                "now": moment,
                "due": due_at,
                "source": source,
                "by": issued_by,
                "occ": occurrence_id,
                # Сколько ЗАДАНО, а не сколько разрешал расчёт: при бюджете
                # времени (tsk-867) штучный лимит — только ограждение, и набор
                # почти всегда кончается раньше него. Расчётное число осталось
                # в `volume_details.requested_volume`.
                "vol": len(items),
                "details": json.dumps(details, ensure_ascii=False),
                "note": note,
            },
        )
    ).scalar_one()

    tiered = [(i, "required") for i in items] + [(i, "extra") for i in extra_items]
    for position, (item, tier) in enumerate(tiered):
        await db.execute(
            text(
                "INSERT INTO homework_item "
                "  (homework_id, kind, task_id, material_id, position, tier) "
                "VALUES (:hid, :kind, :task_id, :material_id, :pos, :tier)"
            ),
            {
                "hid": homework_id,
                "kind": item["kind"],
                "task_id": item["item_id"] if item["kind"] == "task" else None,
                "material_id": item["item_id"] if item["kind"] == "material" else None,
                "pos": position,
                "tier": tier,
            },
        )

    logger.info(
        "tsk-741: выдано ДЗ id=%s ученику %s — %s элементов (+%s желательных), "
        "срок %s, источник %s",
        homework_id, student_id, len(items), len(extra_items), due_at, source,
    )
    result = await get_current(db, student_id=student_id)
    assert result is not None  # только что вставили
    return result


#: Перерыв, до которого соседнее занятие считается той же парой. Сдвоенный
#: час — это один учебный блок: между его половинами домашней работы не бывает,
#: и срок «до второй пары» ученик выполнить физически не может. На проде такие
#: блоки у 22 учеников, 52 пары (замер 02.09).
PAIRED_LESSON_GAP_MINUTES = 20

#: Сколько дней даём на работу, если следующего занятия в расписании нет.
#: Неделя — шаг сетки школы: у большинства занятия раз в неделю, и «до
#: следующего» для них ровно столько.
_FALLBACK_DUE_DAYS = 7


async def next_due_for(
    db: AsyncSession,
    *,
    student_id: int,
    after: datetime,
    now: Optional[datetime] = None,
) -> datetime:
    """Срок домашней работы: начало СЛЕДУЮЩЕГО занятия ученика.

    Занятия в расписании нет — неделя от «сейчас». Общая функция для ручной
    выдачи и автоматической: два разных ответа на вопрос «до когда» означали
    бы, что преподаватель и система задают ДЗ на разные сроки.
    """
    moment = now or datetime.now(timezone.utc)
    gap = timedelta(minutes=PAIRED_LESSON_GAP_MINUTES)

    # Берём занятия, ЗАКАНЧИВАЮЩИЕСЯ после `after`, — то есть вместе с тем,
    # которое в этот момент идёт. Без него не собрать блок: сдвоенный час
    # склеивается по «конец предыдущего — начало следующего».
    rows = (
        await db.execute(
            text(
                "SELECT lo.scheduled_at, lo.duration_minutes "
                "  FROM lesson_occurrence lo "
                "  JOIN lesson_occurrence_participant lop "
                "    ON lop.occurrence_id = lo.id AND lop.student_id = :sid "
                " WHERE lop.status <> 'rescheduled' "
                "   AND lo.scheduled_at + (lo.duration_minutes || ' minutes')::interval "
                "       > :after "
                " ORDER BY lo.scheduled_at ASC LIMIT 20"
            ),
            {"sid": student_id, "after": after},
        )
    ).fetchall()

    block_end = after
    for scheduled_at, duration_minutes in rows:
        if scheduled_at <= block_end + gap:
            # То же занятие или вторая половина сдвоенного часа — срока здесь
            # нет: ученик всё это время сидит на уроке.
            block_end = max(
                block_end, scheduled_at + timedelta(minutes=int(duration_minutes))
            )
            continue
        if scheduled_at > moment:
            return scheduled_at
        # Занятие уже прошло (отмечают задним числом) — двигаем блок дальше.
        block_end = max(
            block_end, scheduled_at + timedelta(minutes=int(duration_minutes))
        )
    return moment + timedelta(days=_FALLBACK_DUE_DAYS)


async def auto_issue_after_lesson(
    db: AsyncSession,
    *,
    student_id: int,
    occurrence_id: int,
    occurrence_at: datetime,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Задать домашнюю работу сразу после занятия — по темпу и классу.

    Зовётся, когда преподаватель отметил, что ученик БЫЛ на занятии. Молчит и
    возвращает `None`, если:

    - выключен переключатель `homework_auto_issue_enabled` (по умолчанию —
      выключен, включение без выката);
    - по этому занятию уже выдавали (преподаватель поправляет статус задним
      числом — а каждая новая выдача гасит прежнюю, и ученик потерял бы то,
      что уже начал делать);
    - после начала занятия ученику уже что-то выдали — обычно это сам
      преподаватель нажал «Задать домашнюю работу» в карточке. Его выдача идёт
      без `occurrence_id`, и без этой ветки отметка явки затирала бы её своей;
    - задавать нечего (программа пройдена) или срок не собрался.

    Срок — начало СЛЕДУЮЩЕГО занятия ученика; нет такого в расписании —
    неделя. Ошибки не поднимает: отметка явки не должна падать из-за
    домашней работы.
    """
    from app.core import settings_store

    if not settings_store.get_bool("homework_auto_issue_enabled"):
        return None

    moment = now or datetime.now(timezone.utc)
    # «Уже задавали» — это не только «мы сами по этому занятию», но и «после
    # начала занятия ученику что-то выдали». Второе — про преподавателя: он
    # задаёт из карточки ученика, и та выдача идёт БЕЗ `occurrence_id`, потому
    # что кнопка живёт не в занятии. Проверка только по `occurrence_id` её не
    # видела, и отметка явки затирала работу преподавателя своей: ученик
    # получал один список, а задавали ему другой (вопрос оператора 02.09).
    already = (
        await db.execute(
            text(
                "SELECT 1 FROM homework_assignment "
                " WHERE student_id = :sid "
                "   AND (occurrence_id = :oid "
                "        OR (cancelled_at IS NULL AND issued_at >= :since)) "
                " LIMIT 1"
            ),
            {"sid": student_id, "oid": occurrence_id, "since": occurrence_at},
        )
    ).first()
    if already is not None:
        return None

    # Сдвоенный час: после первой пары домашней работы не бывает — ученик
    # сразу идёт на вторую. Выдать здесь значит дать задание со сроком «через
    # перемену» и через час погасить его следующей выдачей (вопрос оператора
    # 02.09). Ждём конца блока.
    #
    # tsk-1291: ждём, только пока следующая пара ещё идёт или на ней была явка
    # (тогда выдаст она сама). Пара, закончившаяся без явки, ждать не должна:
    # её выдача не случится никогда, и ученик оставался без ДЗ неделями
    # (Мочалов: был на 07:00 и 08:00 26.09, на 09:00 не пришёл — новой выдачи
    # не было с 05.09). Повтор после неявки делает обработчик по окончании
    # урока: он перебирает посещённые занятия за последние часы.
    paired_ahead = (
        await db.execute(
            text(
                # Перерыв подставлен константой проекта, а не параметром:
                # `(:gap || ' minutes')` требует строки и падает на int.
                "SELECT 1 "
                "  FROM lesson_occurrence cur "
                "  JOIN lesson_occurrence nxt ON nxt.scheduled_at > cur.scheduled_at "
                "  JOIN lesson_occurrence_participant lop "
                "    ON lop.occurrence_id = nxt.id AND lop.student_id = :sid "
                "   AND lop.status <> 'rescheduled' "
                " WHERE cur.id = :oid "
                "   AND nxt.scheduled_at <= cur.scheduled_at "
                "       + (cur.duration_minutes || ' minutes')::interval "
                f"       + interval '{PAIRED_LESSON_GAP_MINUTES} minutes' "
                "   AND (lop.status IN ('confirmed', 'completed') "
                "        OR nxt.scheduled_at "
                "           + (nxt.duration_minutes || ' minutes')::interval > :now) "
                " LIMIT 1"
            ),
            {"sid": student_id, "oid": occurrence_id, "now": moment},
        )
    ).first()
    if paired_ahead is not None:
        logger.info(
            "tsk-741: ДЗ ученику %s не выдаём после занятия %s — сдвоенный час, "
            "ждём конца блока",
            student_id, occurrence_id,
        )
        return None

    due_at = await next_due_for(
        db, student_id=student_id, after=occurrence_at, now=moment
    )

    try:
        return await issue(
            db,
            student_id=student_id,
            due_at=due_at,
            source="auto",
            occurrence_id=occurrence_id,
            now=moment,
        )
    except ValueError as exc:
        # Программа пройдена целиком — это не ошибка занятия.
        logger.info(
            "tsk-741: автовыдача ДЗ ученику %s пропущена: %s", student_id, exc
        )
        return None


#: Состав действующей выдачи с отметкой выполнения, посчитанной у источника.
#: Один запрос: экран ученика и сводка преподавателя зовут его часто.

# ── tsk-1041: «сделано ДОМА» ─────────────────────────────────────────────
#
# Оператор 21.09: «невыполненное ДЗ, если оно делается на уроке, не должно
# засчитываться в качестве ДЗ — это работа на уроке» (Ундасынова: задание из
# субботней выдачи решено в 12:24 на том же субботнем уроке и стояло «1 из 10
# сделано»). Пункт остаётся в списке и в «всего», но в «сделано» не входит и
# помечается «на уроке». Урок — окно занятия ученика по расписанию, тот же
# признак, которым считается доля «на занятиях сделано N% работы»
# (`homework_volume_service._LESSON_WORK_SQL`); перенесённое участие не в
# счёт — тот урок живёт под другим occurrence.
#
# Ниже — строители SQL-условий, а не готовые куски: один и тот же предикат
# нужен в пяти выборках с разными псевдонимами ученика и разными границами
# времени, и копии уже разъезжались (см. [[feedback_shared_predicate_must_be_called_not_copied]]).


def _in_lesson_sql(ts: str, sid: str) -> str:
    """`ts` попадает в окно занятия, на котором был ученик `sid` (tsk-1111)."""
    return in_lesson_sql(ts, sid)


def _task_done_sql(
    sid: str, task_id: str, *, at_home: bool, after: str = "", until: str = ""
) -> str:
    """Есть верная сдача задания; `at_home=True` — хотя бы одна вне урока.

    `after`/`until` — необязательные границы по `submitted_at` (SQL-выражения),
    нужны осиротевшим решениям tsk-968 и срезу `as_of`.
    """
    bounds = ""
    if after:
        bounds += f" AND tr.submitted_at > {after}"
    if until:
        bounds += f" AND tr.submitted_at <= {until}"
    home = f" AND NOT {_in_lesson_sql('tr.submitted_at', sid)}" if at_home else ""
    return (
        "EXISTS (SELECT 1 FROM task_results tr "
        "  JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL "
        f" WHERE tr.user_id = {sid} AND tr.task_id = {task_id} "
        # tsk-992: повтор дома не превращает «решено на уроке» в «решено дома».
        f"   AND {learning_path_results_filter('tr')} "
        f"   AND tr.is_correct = true{bounds}{home})"
    )


def _material_done_sql(
    sid: str, material_id: str, *, at_home: bool, after: str = "", until: str = ""
) -> str:
    """Материал пройден или пропущен; `at_home=True` — пройден не на уроке.

    Пропуск (`skipped`) — решение преподавателя (tsk-919), он засчитывается
    всегда. Пройденный без времени (старые записи) считаем домашним: доказать
    обратное нечем.
    """
    at = "coalesce(smp.completed_at, smp.skipped_at)"
    bounds = ""
    if after:
        bounds += f" AND {at} > {after}"
    if until:
        bounds += f" AND {at} <= {until}"
    home = (
        " AND (smp.status = 'skipped' OR smp.completed_at IS NULL "
        f"      OR NOT {_in_lesson_sql('smp.completed_at', sid)})"
        if at_home
        else ""
    )
    return (
        "EXISTS (SELECT 1 FROM student_material_progress smp "
        f" WHERE smp.student_id = {sid} AND smp.material_id = {material_id} "
        f"   AND smp.status IN ('completed', 'skipped'){bounds}{home})"
    )


def _item_done_sql(
    sid: str, kind: str, task_id: str, material_id: str, *, at_home: bool,
    after: str = "", until: str = "",
) -> str:
    """Пункт любого рода закрыт (дома или вообще) — общее условие для счётчиков."""
    return (
        f"(({kind} = 'task' AND {_task_done_sql(sid, task_id, at_home=at_home, after=after, until=until)}) "
        f"OR ({kind} = 'material' AND {_material_done_sql(sid, material_id, at_home=at_home, after=after, until=until)}))"
    )


_ITEMS_SQL = """
SELECT hi.id, hi.kind, hi.task_id, hi.material_id, hi.position, hi.tier,
       -- tsk-1041: «сделано» — только дома; решённое на уроке — отдельно.
       {done_home} AS done,
       ({done_any} AND NOT {done_home}) AS on_lesson,
       t.course_id AS task_course_id,
       m.title AS material_title,
       m.course_id AS material_course_id,
       -- tsk-838: из чего клиент строит ссылку НА САМ элемент. Адрес урока —
       -- `/courses/{course_uid}/task/{external_uid}`, то есть числовых id для
       -- него мало: нужен `course_uid` узла и внешний код задания.
       tc.course_uid AS task_course_uid,
       mc.course_uid AS material_course_uid,
       -- Название задания живёт в jsonb `task_content`, отдельной колонки нет
       -- (`project_lms_task_title_lives_in_task_content`); стем и внешний код
       -- нужны `humanize_task_title` как запасные имена.
       t.task_content->>'title' AS task_title,
       t.task_content->>'stem'  AS task_stem,
       t.external_uid           AS task_external_uid
  FROM homework_item hi
  LEFT JOIN tasks t ON t.id = hi.task_id
  LEFT JOIN materials m ON m.id = hi.material_id
  LEFT JOIN courses tc ON tc.id = t.course_id
  LEFT JOIN courses mc ON mc.id = m.course_id
 WHERE hi.homework_id = :hid
 ORDER BY hi.position
""".replace(
    "{done_home}",
    _item_done_sql(":sid", "hi.kind", "hi.task_id", "hi.material_id", at_home=True),
).replace(
    "{done_any}",
    _item_done_sql(":sid", "hi.kind", "hi.task_id", "hi.material_id", at_home=False),
)


#: tsk-968: задания/материалы прошлых (уже ОТМЕНЁННЫХ) выдач того же ученика,
#: решённые ПОСЛЕ отмены своей выдачи и с тех пор не встретившиеся ни в одной
#: более поздней выдаче (включая текущую). Каждое переиздание пересобирает
#: состав заново из дерева прогресса и корректно ПРОПУСКАЕТ уже решённое —
#: иначе завело бы дубль (см. `_next_items`/`_DONE_STATUSES`), — но если к
#: моменту решения задание уже не входило ни в одну ДЕЙСТВУЮЩУЮ выдачу
#: (старая отменена раньше, чем решено, а новая уже не предложит решённое),
#: ему было некуда попасть: билет в счёт «X из N» терялся навсегда. Реальный
#: случай (Крук Анастасия, 4503): #149 отменено 15.09 14:02 в момент, когда
#: подошёл срок и по занятию переиздалось ДЗ; три её задания решены позже в
#: тот же день и на следующий, но не вошли ни в #255 (2 пункта), ни в #282
#: (27 пунктов) — оба раза `_next_items` увидел их уже решёнными и корректно
#: не предложил снова. Работа настоящая (запись в `task_results` есть), но
#: `get_current`/`status_for_students` смотрели только на состав ОДНОЙ,
#: текущей выдачи — эта выборка достаёт то, что осталось за её пределами.
_ORPHANED_ITEMS_SQL = """
WITH cancelled_items AS (
    SELECT hi.kind, hi.task_id, hi.material_id, hi.tier,
           hi.homework_id AS old_homework_id, ha.cancelled_at
      FROM homework_item hi
      JOIN homework_assignment ha ON ha.id = hi.homework_id
     WHERE ha.student_id = :sid AND ha.cancelled_at IS NOT NULL
),
done_after_cancel AS (
    -- tsk-1041: решённое на уроке — не домашняя работа, сюда не попадает.
    SELECT ci.*, {done_after_home} AS done_after
      FROM cancelled_items ci
),
-- Одно и то же задание могло осиротеть в нескольких отменённых наборах
-- подряд — берём один раз.
orphaned AS (
    SELECT DISTINCT ON (kind, coalesce(task_id, material_id))
           kind, task_id, material_id, tier
      FROM done_after_cancel d
     WHERE done_after
       AND NOT EXISTS (
            SELECT 1 FROM homework_item hi2
              JOIN homework_assignment ha2 ON ha2.id = hi2.homework_id
             WHERE ha2.student_id = :sid
               AND ha2.issued_at >= d.cancelled_at
               AND ha2.id <> d.old_homework_id
               AND ( (d.kind = 'task' AND hi2.kind = 'task' AND hi2.task_id = d.task_id)
                  OR (d.kind = 'material' AND hi2.kind = 'material' AND hi2.material_id = d.material_id) )
       )
     -- tsk-996: при равном cancelled_at tier — из более ранней выдачи.
     ORDER BY kind, coalesce(task_id, material_id), cancelled_at, old_homework_id
)
SELECT o.kind, o.task_id, o.material_id, o.tier,
       t.course_id AS task_course_id,
       m.title AS material_title,
       m.course_id AS material_course_id,
       tc.course_uid AS task_course_uid,
       mc.course_uid AS material_course_uid,
       t.task_content->>'title' AS task_title,
       t.task_content->>'stem'  AS task_stem,
       t.external_uid           AS task_external_uid
  FROM orphaned o
  LEFT JOIN tasks t ON t.id = o.task_id
  LEFT JOIN materials m ON m.id = o.material_id
  LEFT JOIN courses tc ON tc.id = t.course_id
  LEFT JOIN courses mc ON mc.id = m.course_id
 -- tsk-996: позиции нумеруются по порядку строк — он задан явно, а не планом.
 ORDER BY o.kind, coalesce(o.task_id, o.material_id)
""".replace(
    "{done_after_home}",
    _item_done_sql(
        ":sid", "ci.kind", "ci.task_id", "ci.material_id",
        at_home=True, after="ci.cancelled_at",
    ),
)


async def _load_orphaned_items(
    db: AsyncSession, *, student_id: int, start_position: int
) -> list[dict[str, Any]]:
    """Потерянные в стыке переиздания решения (tsk-968) — см. `_ORPHANED_ITEMS_SQL`.

    Всегда `done=True`: попадание в эту выборку и означает «решено, но нигде
    больше не числится». Позиции продолжают список действующей выдачи —
    пункт остаётся видимым и кликабельным, просто идёт последним.
    """
    from app.utils.task_title import humanize_task_title

    rows = (
        await db.execute(text(_ORPHANED_ITEMS_SQL), {"sid": student_id})
    ).mappings().fetchall()
    items: list[dict[str, Any]] = []
    for position, row in enumerate(rows, start=start_position):
        if row["kind"] == "task":
            title = humanize_task_title(
                int(row["task_id"]),
                row["task_title"],
                row["task_stem"],
                row["task_external_uid"],
            )
            course_id = row["task_course_id"]
            course_uid = row["task_course_uid"]
        else:
            title = row["material_title"]
            course_id = row["material_course_id"]
            course_uid = row["material_course_uid"]
        items.append(
            {
                "kind": row["kind"],
                "item_id": int(row["task_id"] or row["material_id"]),
                "course_id": int(course_id) if course_id is not None else None,
                "title": title,
                "done": True,
                "on_lesson": False,
                # tsk-1193: решено из прошлой выдачи — в «N из M» текущей не
                # входит, считается отдельно (`orphaned_done`).
                "orphaned": True,
                "position": position,
                "tier": row["tier"],
                "course_uid": course_uid,
                "external_uid": (
                    row["task_external_uid"] if row["kind"] == "task" else None
                ),
            }
        )
    return items


async def _load_items(
    db: AsyncSession, *, homework_id: int, student_id: int
) -> list[dict[str, Any]]:
    """Состав выдачи с отметками выполнения."""
    from app.utils.task_title import humanize_task_title

    rows = (
        await db.execute(text(_ITEMS_SQL), {"hid": homework_id, "sid": student_id})
    ).mappings().fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        if row["kind"] == "task":
            title = humanize_task_title(
                int(row["task_id"]),
                row["task_title"],
                row["task_stem"],
                row["task_external_uid"],
            )
            course_id = row["task_course_id"]
            course_uid = row["task_course_uid"]
        else:
            title = row["material_title"]
            course_id = row["material_course_id"]
            course_uid = row["material_course_uid"]
        items.append(
            {
                "kind": row["kind"],
                "item_id": int(row["task_id"] or row["material_id"]),
                "course_id": int(course_id) if course_id is not None else None,
                "title": title,
                "done": bool(row["done"]),
                "on_lesson": bool(row["on_lesson"]),
                "position": int(row["position"]),
                "tier": row["tier"],
                # tsk-838: чтобы пункт списка открывался нажатием. Оба поля
                # необязательны: узел мог остаться без `course_uid`, и тогда
                # пункт просто не станет ссылкой — но и не исчезнет.
                "course_uid": course_uid,
                "external_uid": (
                    row["task_external_uid"] if row["kind"] == "task" else None
                ),
            }
        )
    return items


def _to_homework_dict(
    row: Any, items: list[dict[str, Any]], *, moment: datetime
) -> dict[str, Any]:
    """Собрать словарь выдачи из строки `homework_assignment` и её состава.

    Общий хвост `get_current`/`get_history` (tsk-1005): без него подсчёт
    `done`/`planned_minutes`/`is_overdue` неизбежно разъехался бы между
    «текущей» выдачей и её же записью в истории.
    """
    # tsk-1006: «X из N» — обязательное; желательное — отдельно и на
    # просрочку не влияет.
    # tsk-1193: «N из M» — строго по составу выдачи; решённое из прошлых
    # выдач (tsk-968) — отдельным числом, без слияния в одну дробь.
    own = [i for i in items if not i.get("orphaned")]
    required = [i for i in own if i.get("tier", "required") != "extra"]
    extra = [i for i in own if i.get("tier") == "extra"]
    orphaned_done = sum(
        1 for i in items if i.get("orphaned") and i.get("tier", "required") != "extra"
    )
    done = sum(1 for i in required if i["done"])
    raw_details = row["volume_details"]
    planned_minutes = (
        raw_details.get("planned_minutes") if isinstance(raw_details, dict) else None
    )
    return {
        "id": int(row["id"]),
        "student_id": int(row["student_id"]),
        "issued_at": row["issued_at"],
        "due_at": row["due_at"],
        "source": row["source"],
        "issued_by": row["issued_by"],
        "occurrence_id": row["occurrence_id"],
        "planned_volume": int(row["planned_volume"]),
        # tsk-867: во сколько минут работы оценён состав В МОМЕНТ ВЫДАЧИ.
        # None — выдача сделана до перехода на бюджет времени либо вес тогда
        # не был измерен; экран в этом случае обходится без оценки.
        "planned_minutes": planned_minutes,
        "volume_details": row["volume_details"],
        "note": row["note"],
        "items": items,
        "total": len(required),
        "done": done,
        "extra_total": len(extra),
        "extra_done": sum(1 for i in extra if i["done"]),
        "orphaned_done": orphaned_done,
        # tsk-1041: решено на уроке — в списке есть, в «сделано» нет.
        "on_lesson": sum(1 for i in required if i.get("on_lesson")),
        "is_overdue": bool(row["due_at"] <= moment and done < len(required)),
    }


async def get_current(
    db: AsyncSession, *, student_id: int, now: Optional[datetime] = None
) -> Optional[dict[str, Any]]:
    """Действующая домашняя работа ученика или None, если её нет.

    «Действующая» — неотменённая и самая свежая. Просроченную не прячем:
    невыполненное ДЗ с прошедшим сроком — ровно то, что должен увидеть и
    ученик, и преподаватель перед занятием.
    """
    moment = now or datetime.now(timezone.utc)
    row = (
        await db.execute(
            text(
                "SELECT id, student_id, issued_at, due_at, source, issued_by, "
                "       occurrence_id, planned_volume, volume_details, note "
                "  FROM homework_assignment "
                " WHERE student_id = :sid AND cancelled_at IS NULL "
                " ORDER BY issued_at DESC, id DESC LIMIT 1"
            ),
            {"sid": student_id},
        )
    ).mappings().fetchone()
    if row is None:
        return None

    items = await _load_items(db, homework_id=int(row["id"]), student_id=student_id)
    # tsk-968: добавить решённое, потерянное в стыке предыдущих переизданий —
    # см. `_load_orphaned_items`. Идёт последним, не переставляя основной
    # список.
    items = items + await _load_orphaned_items(
        db, student_id=student_id, start_position=len(items)
    )
    return _to_homework_dict(row, items, moment=moment)


async def get_history(
    db: AsyncSession, *, student_id: int, limit: int = 50, now: Optional[datetime] = None
) -> list[dict[str, Any]]:
    """История ВСЕХ выдач ученика (включая отменённые), новые сверху (tsk-1005).

    В отличие от `get_current` (одна действующая выдача) — весь ряд
    `homework_assignment`, а не срез «сейчас»: тюнинг движка выдачи смотрит на
    историю решений формулы во времени (`volume_details` каждой выдачи), не
    только на текущее состояние.

    Осиротевшие решения (tsk-968, `_load_orphaned_items`) сюда НЕ подмешиваются:
    это добавка для подсчёта ТЕКУЩЕГО прогресса поверх состава одной активной
    выдачи, а у зафиксированной исторической записи состав ровно тот, что был
    выдан — подмешивать в неё решения из других выдач значило бы переписывать
    историю задним числом.
    """
    moment = now or datetime.now(timezone.utc)
    rows = (
        await db.execute(
            text(
                "SELECT id, student_id, issued_at, due_at, source, issued_by, "
                "       occurrence_id, planned_volume, volume_details, note, cancelled_at "
                "  FROM homework_assignment "
                " WHERE student_id = :sid "
                " ORDER BY issued_at DESC, id DESC "
                " LIMIT :limit"
            ),
            {"sid": student_id, "limit": limit},
        )
    ).mappings().fetchall()

    result: list[dict[str, Any]] = []
    current_marked = False
    for row in rows:
        items = await _load_items(db, homework_id=int(row["id"]), student_id=student_id)
        entry = _to_homework_dict(row, items, moment=moment)
        entry["cancelled_at"] = row["cancelled_at"]
        # tsk-1193: у ДЕЙСТВУЮЩЕЙ выдачи — то же «ещё K решено из прошлых
        # выдач», что в `get_current`, иначе история и карточка ученика снова
        # разойдутся. Только число: состав записи остаётся ровно выданным.
        if row["cancelled_at"] is None and not current_marked:
            current_marked = True
            orphaned = await _load_orphaned_items(
                db, student_id=student_id, start_position=len(items)
            )
            entry["orphaned_done"] = sum(
                1 for i in orphaned if i.get("tier", "required") != "extra"
            )
        result.append(entry)
    return result


#: Свёртка «сколько задано / сколько сделано / просрочено» сразу на группу.
#: Отдельный запрос от `_ITEMS_SQL`: сводке преподавателя нужны числа по
#: каждому участнику, а не состав — тянуть состав на группу из 8 человек
#: значило бы вернуть сотни строк ради трёх чисел.
_SUMMARY_SQL = """
WITH current AS (
    SELECT DISTINCT ON (ha.student_id)
           ha.id, ha.student_id, ha.due_at, ha.planned_volume, ha.issued_at
      FROM homework_assignment ha
     WHERE ha.student_id = ANY(:student_ids)
       -- Состояние НА МОМЕНТ `as_of`, а не «сейчас» (tsk-741, дефект 02.09).
       -- Выдача существовала к этому моменту и не была к нему отменена.
       -- `cancelled_at IS NULL` в чистом виде здесь неверен: каждая новая
       -- выдача гасит предыдущую, поэтому у прошедшего занятия «неотменённой»
       -- оказывалась та, что выдали ПОСЛЕ него, — и преподаватель видел на
       -- прошедшем занятии домашнюю работу к следующему.
       AND ha.issued_at <= :as_of
       AND (ha.cancelled_at IS NULL OR ha.cancelled_at > :as_of)
     ORDER BY ha.student_id, ha.issued_at DESC, ha.id DESC
),
counted AS (
    -- tsk-1041: «сделано» — дома; решённое на уроке — отдельным числом.
    SELECT c.student_id, c.id, c.due_at, c.issued_at,
           count(hi.id) FILTER (WHERE hi.tier <> 'extra') AS total,
           count(hi.id) FILTER (WHERE hi.tier = 'extra') AS extra_total,
           count(*) FILTER (WHERE hi.tier = 'extra' AND {done_home}) AS extra_done,
           count(*) FILTER (WHERE hi.tier <> 'extra' AND {done_home}) AS done,
           count(*) FILTER (
               WHERE hi.tier <> 'extra' AND {done_any} AND NOT {done_home}
           ) AS on_lesson
      FROM current c
      LEFT JOIN homework_item hi ON hi.homework_id = c.id
     GROUP BY c.student_id, c.id, c.due_at, c.issued_at
)
SELECT * FROM counted
""".replace(
    "{done_home}",
    _item_done_sql("c.student_id", "hi.kind", "hi.task_id", "hi.material_id", at_home=True),
).replace(
    "{done_any}",
    _item_done_sql("c.student_id", "hi.kind", "hi.task_id", "hi.material_id", at_home=False),
)


#: tsk-968: то же самое, что `_ORPHANED_ITEMS_SQL`, но пачкой на группу и
#: только числом — сводке занятия нужны счётчики, а не состав (см.
#: комментарий у `_SUMMARY_SQL`). Симметрична срезу `as_of`: решение и отмена
#: старой выдачи должны были случиться ДО момента, на который считается
#: сводка, иначе в прошлом занятии появился бы пункт из будущего.
_ORPHANED_COUNTS_SQL = """
WITH cancelled_items AS (
    SELECT hi.kind, hi.task_id, hi.material_id, hi.tier,
           hi.homework_id AS old_homework_id, ha.student_id, ha.cancelled_at
      FROM homework_item hi
      JOIN homework_assignment ha ON ha.id = hi.homework_id
     WHERE ha.student_id = ANY(:student_ids) AND ha.cancelled_at IS NOT NULL
       AND ha.cancelled_at <= :as_of
),
done_after_cancel AS (
    -- tsk-1041: только решённое дома.
    SELECT ci.*, {done_after_home} AS done_after
      FROM cancelled_items ci
)
SELECT student_id,
       count(DISTINCT kind || ':' || coalesce(task_id, material_id)) AS orphaned_count
  FROM done_after_cancel d
 WHERE done_after AND d.tier <> 'extra'
   AND NOT EXISTS (
        SELECT 1 FROM homework_item hi2
          JOIN homework_assignment ha2 ON ha2.id = hi2.homework_id
         WHERE ha2.student_id = d.student_id
           AND ha2.issued_at >= d.cancelled_at AND ha2.issued_at <= :as_of
           AND ha2.id <> d.old_homework_id
           AND ( (d.kind = 'task' AND hi2.kind = 'task' AND hi2.task_id = d.task_id)
              OR (d.kind = 'material' AND hi2.kind = 'material' AND hi2.material_id = d.material_id) )
   )
 GROUP BY student_id
""".replace(
    "{done_after_home}",
    _item_done_sql(
        "ci.student_id", "ci.kind", "ci.task_id", "ci.material_id",
        at_home=True, after="ci.cancelled_at", until=":as_of",
    ),
)


async def status_for_students(
    db: AsyncSession,
    *,
    student_ids: list[int],
    now: Optional[datetime] = None,
    as_of: Optional[datetime] = None,
) -> dict[int, dict[str, Any]]:
    """Состояние ДЗ каждого ученика группы НА МОМЕНТ `as_of`.

    `as_of` — «какую домашнюю работу человек должен был принести к этому
    моменту». Для сводки занятия это ВРЕМЯ ЗАНЯТИЯ, а не «сейчас»: иначе у
    прошедшего занятия показывается выдача, сделанная по его итогам, то есть
    домашняя работа к СЛЕДУЮЩЕМУ занятию (дефект, замеченный оператором
    02.09). По умолчанию — «сейчас», прежнее поведение.

    `now` отвечает на другой вопрос — просрочена ли выдача. Для прошедшего
    занятия это по-прежнему настоящее время: срок либо прошёл, либо нет,
    независимо от того, какое занятие мы разглядываем.

    Ученик без выдачи в ответе отсутствует — это не то же самое, что «выдача
    пустая»: первое значит «ещё не задавали», второе невозможно (пустую выдачу
    `issue` не создаёт).
    """
    if not student_ids:
        return {}
    moment = now or datetime.now(timezone.utc)
    as_of_moment = as_of or moment
    rows = (
        await db.execute(
            text(_SUMMARY_SQL),
            {"student_ids": student_ids, "as_of": as_of_moment},
        )
    ).mappings().fetchall()
    # tsk-968: решённое, потерянное в стыке переиздания — см.
    # `_ORPHANED_COUNTS_SQL`. Только у тех, у кого уже есть строка в `rows`:
    # без действующей на `as_of` выдачи ученик и раньше не участвовал в
    # сводке, это не меняем.
    orphaned_counts = (
        await db.execute(
            text(_ORPHANED_COUNTS_SQL),
            {"student_ids": student_ids, "as_of": as_of_moment},
        )
    ).mappings().fetchall()
    orphaned_by_student = {
        int(r["student_id"]): int(r["orphaned_count"]) for r in orphaned_counts
    }
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        # tsk-1193: осиротевшие — отдельным числом, не в «N из M».
        orphaned = orphaned_by_student.get(int(row["student_id"]), 0)
        total = int(row["total"] or 0)
        done = int(row["done"] or 0)
        result[int(row["student_id"])] = {
            "homework_id": int(row["id"]),
            "issued_at": row["issued_at"],
            "due_at": row["due_at"],
            "assigned_total": total,
            "assigned_done": done,
            "assigned_extra_total": int(row["extra_total"] or 0),
            "assigned_extra_done": int(row["extra_done"] or 0),
            "assigned_orphaned_done": orphaned,
            # tsk-1041: решено на уроке — не домашняя работа.
            "assigned_on_lesson": int(row["on_lesson"] or 0),
            "is_overdue": bool(row["due_at"] <= moment and done < total),
        }
    return result


#: Доля выполненного из выданного за период — на группу одним запросом.
#: Берутся выдачи, СОЗДАННЫЕ в периоде, включая отменённые: отменённая выдача
#: всё равно была работой, которую человеку давали, и вычёркивать её задним
#: числом значило бы менять прошлые показатели.
#: Выдано и сделано ЗА ПЕРИОД, по каждому ученику (tsk-741, tsk-971).
#:
#: Пункты считаются БЕЗ ДУБЛЕЙ: переиздание (tsk-968 — после каждого занятия)
#: кладёт нерешённое в новый набор заново, и по выдачам один и тот же пункт
#: попадал в «выдано» дважды-трижды. У Крук за неделю три выдачи с 27, 2 и 27
#: пунктами при 30 разных — «выдано 56» родителю было бы враньём.
#:
#: «Сделано» — у источника (верная сдача / отметка материала), как везде в
#: домашней работе. Пункт, решённый после отмены своей выдачи (tsk-968),
#: здесь считается сам собой: он всё равно был выдан в периоде.
_PERIOD_SQL = """
WITH scoped AS (
    SELECT ha.id, ha.student_id
      FROM homework_assignment ha
     WHERE ha.student_id = ANY(:student_ids)
       AND ha.issued_at >= :period_from AND ha.issued_at <= :period_to
),
items AS (
    SELECT DISTINCT s.student_id, hi.kind, hi.task_id, hi.material_id
      FROM scoped s
      JOIN homework_item hi ON hi.homework_id = s.id
     WHERE hi.tier <> 'extra'
)
SELECT i.student_id,
       (SELECT count(*) FROM scoped x WHERE x.student_id = i.student_id) AS assignments,
       count(*) AS total,
       -- tsk-1041: «сделано» — дома; решённое на уроке — отдельно.
       count(*) FILTER (WHERE {done_home}) AS done,
       count(*) FILTER (WHERE {done_any} AND NOT {done_home}) AS on_lesson
  FROM items i
 GROUP BY i.student_id
""".replace(
    "{done_home}",
    _item_done_sql("i.student_id", "i.kind", "i.task_id", "i.material_id", at_home=True),
).replace(
    "{done_any}",
    _item_done_sql("i.student_id", "i.kind", "i.task_id", "i.material_id", at_home=False),
)


async def completion_for_students(
    db: AsyncSession,
    *,
    student_ids: list[int],
    period_from: datetime,
    period_to: datetime,
) -> dict[int, dict[str, int]]:
    """Выдано / сделано за период без дублей, по каждому ученику (tsk-971).

    Ключи: ``assignments`` (сколько раз задавали), ``total`` (разных пунктов
    выдано), ``done`` (из них закрыто). Ученик, которому за период ничего не
    выдавали, в ответе отсутствует — у него нет чисел, и подставлять нули
    нельзя: это превратило бы «ему не задавали» в «он не сделал».
    """
    if not student_ids:
        return {}
    rows = (
        await db.execute(
            text(_PERIOD_SQL),
            {
                "student_ids": student_ids,
                "period_from": period_from,
                "period_to": period_to,
            },
        )
    ).mappings().fetchall()
    return {
        int(row["student_id"]): {
            "assignments": int(row["assignments"] or 0),
            "total": int(row["total"] or 0),
            "done": int(row["done"] or 0),
            "on_lesson": int(row["on_lesson"] or 0),
        }
        for row in rows
        if int(row["total"] or 0) > 0
    }


async def completion_ratio_for_students(
    db: AsyncSession,
    *,
    student_ids: list[int],
    period_from: datetime,
    period_to: datetime,
) -> dict[int, float]:
    """Доля выполненного из выданного за период, по каждому ученику (0..1).

    Ученик, которому за период ничего не выдавали, в ответе отсутствует — у
    него нет доли, и подставлять ему ноль нельзя: это превратило бы «ему не
    задавали» в «он не сделал» и утянуло бы его вниз в сравнении с группой.

    tsk-971: та же выборка, что и числа для дашборда (`completion_for_students`),
    не своя — иначе доля и «сделано M из N» на одном экране разошлись бы.
    """
    counts = await completion_for_students(
        db, student_ids=student_ids, period_from=period_from, period_to=period_to,
    )
    return {sid: c["done"] / c["total"] for sid, c in counts.items()}


async def cancel(
    db: AsyncSession, *, homework_id: int, now: Optional[datetime] = None
) -> bool:
    """Отменить выдачу. Идемпотентно: уже отменённая остаётся как была.

    Returns:
        True — выдача была действующей и стала отменённой.
    """
    moment = now or datetime.now(timezone.utc)
    result = await db.execute(
        text(
            "UPDATE homework_assignment SET cancelled_at = :now "
            " WHERE id = :hid AND cancelled_at IS NULL"
        ),
        {"hid": homework_id, "now": moment},
    )
    return bool(result.rowcount)


def format_homework_count(done: int, total: int, orphaned_done: int = 0) -> str:
    """Единая подпись счёта ДЗ (tsk-1193): «N из M» + «ещё K решено из прошлых выдач».

    Та же формула, что `homeworkCountLabel` в SPW: на всех экранах и в
    уведомлениях счёт по составу выдачи и решённое из прошлых выдач не
    сливаются в одну дробь.
    """
    label = f"{done} из {total}"
    if orphaned_done > 0:
        label += f" · ещё {orphaned_done} решено из прошлых выдач"
    return label
