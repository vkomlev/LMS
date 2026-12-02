"""
Периодный дашборд ученика (tsk-494) — основа для будущего кабинета родителя
(tsk-478, read-only) и текущих teacher/methodist/admin. План:
docs/specs/2026-08-01-plan-tsk494-student-dashboard-api.md.

Принцип минимизации данных для менее доверенного зрителя (см. прецедент
tsk-460, reviews/2026-07-29-tsk460-solution-rules-leak.md): контракт НЕ
включает текст заявок помощи (``message``/``resolution_comment``) и
``solution_rules`` — только агрегаты/счётчики, заложено на уровне схемы
(``app/schemas/student_dashboard.py``), не постфильтром.

Переиспользует:
- ``teacher_lesson_summary_service.load_homework_window`` (tsk-473) — уже
  принимает произвольные ``window_from``/``window_to``, обобщать SQL не
  понадобилось.
- ``manual_progress_service.get_student_progress``/
  ``list_accessible_student_courses``/``ensure_can_edit_progress`` — дерево
  курса и ACL, без изменений.

Новое (разведка tsk-494 подтвердила: аналогов в коде нет):
- Агрегация "в часы занятий" — та же форма CTE, что ``load_homework_window``,
  с EXISTS против ``lesson_occurrence``/``lesson_occurrence_participant``.
  "Между занятиями" = ИТОГ (``load_homework_window`` за весь период) МИНУС
  "в часы занятий", арифметика в Python по каждой метрике — гарантия
  отсутствия задвоения по построению (обосновано в плане), не третий
  независимый SQL-запрос.
- Прогноз окончания курса — простая эвристика (темп за последние
  ``Settings.student_forecast_pace_weeks`` недель по ЭТОМУ курсу →
  экстраполяция на оставшиеся элементы дерева).
- Посещение за период (пропуски/незакрытые) — ``lesson_occurrence_participant.status``
  за окно occurrence. tsk-503 (решение оператора 2026-08-04): "закрыт" пропуск
  означает ФАКТИЧЕСКУЮ явку, не просто выбор новой даты. ``status='rescheduled'``
  сам по себе НЕ значит "закрыто" — нужно пройти цепочку
  ``rescheduled_to_occurrence_id`` до финального статуса участника (если
  очередной перенос снова ``no_show``/``declined``/``rescheduled`` — пропуск
  всё ещё открыт, идём по цепочке дальше). Прежняя версия останавливалась на
  первом ``rescheduled`` — это и было дефектом tsk-503.

Цветовая подсветка относительно сверстников (tsk-504, решения оператора
2026-08-06):
- Метрики: темп прохождения (per-course ``percent_complete``), доля пропусков
  (``attendance.missed``/``attendance.planned``), активность между занятиями
  (``between_lessons.tasks_completed + theory_completed``).
  ``period_total``/``in_class_hours`` НЕ подсвечиваются (решение оператора).
- Когорта — ДРУГИЕ активные ученики (``user_courses.is_active``, сам ученик
  исключён — оператор: "опираться можно на других учеников"). Порог
  ``>= Settings.student_dashboard_cohort_min_size`` (дефолт 5) — иначе
  ``insufficient_data``, а не молчаливое отсутствие подсветки.
- Для ``pace_level`` (percent_complete) когорта — активные ученики ТОГО ЖЕ
  ``course_id`` (метрика per-course, однозначно). Для ``missed_level``/
  ``between_lessons_activity_level`` (метрики общие для ученика, не per-course
  — расписание вообще не привязано к курсу, см. cross-project
  ``project_lms_pricing_model.md``) когорта — ОБЪЕДИНЕНИЕ активных учеников
  ВСЕХ корневых курсов, на которые записан ребёнок (прод: 33 из 47 активных
  учеников на 2026-08-06 записаны на ≥2 корневых курса одновременно —
  единственный курс как якорь потерял бы фактуру половине семей). Так же
  отражает исходную формулировку оператора ("опираться можно на других
  учеников ТЕХ ЖЕ курсОВ", множественное число), уточнённую позже до
  единственного числа уже применительно к per-course-метрике.
- Терциль (нижняя/средняя/верхняя треть распределения когорты) — простой и
  устойчивый к выбросам метод из вариантов, разрешённых оператором явно
  ("на усмотрение реализации"). Ранг ученика — доля пиров со значением ``<=``
  его собственного; ``rank < 1/3`` → ``worse``, ``< 2/3`` → ``average``, иначе
  ``better`` (для метрик, где "меньше — лучше", напр. доля пропусков, шкала
  инвертируется).
- Стражи честности малых выборок (tsk-1578, решение оператора 2026-12-01,
  после находки «1/1 посещение → Хуже сверстников»): собственная выборка
  ``< 3`` (прошедшие занятия для ``missed_level``/``between_lessons_activity_level``,
  выданные пункты для ``homework.level``) → ``insufficient_data``; связка
  распределения (доля пиров со значением, равным собственному, ``>= 2/3``)
  → ``insufficient_data``. Связка обязательна именно с инверсией шкалы:
  масса когорты на оптимуме (0 пропусков) давала ранг >= 2/3 → сырой
  ``better`` → инверсия → ``worse`` ученику с идеальным значением.
- **Производительность.** СОБСТВЕННОЕ значение ученика — ВСЕГДА точное, тем же
  кодом, что и раньше (``percent``/``attendance``/``between_lessons`` не
  меняются). Для распределения КОГОРТЫ (только чтобы найти терцильные
  границы, само число не публикуется) используются облегчённые bulk-запросы
  (``_bulk_percent_complete``/``_bulk_missed_ratio``/
  ``_bulk_between_lessons_activity``, GROUP BY по всем пирам ОДНИМ запросом) —
  не полный движок статусов на пира (что было бы N+1: до 30+ пиров × несколько
  запросов на каждого). Упрощения bulk-пути документированы у каждой функции;
  расхождение с точным движком возможно только в редких пограничных случаях
  (напр. хвост норматива за горизонтом генератора occurrence не учитывается у
  ПИРОВ) и не влияет на публикуемое числовое значение — только на позицию в
  терциле.
- **Минимизация данных** (tsk-460): в ответе нет ни сырых значений пиров, ни
  их состава/количества — только ``CohortLevel`` СВОЕГО ребёнка.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.services import (
    attendance_service,
    charge_service,
    course_position,
    homework_service,
    manual_progress_service,
    pricing_service,
    retention_service,
)
from app.services.lesson_window_sql import in_lesson_sql
# tsk-1578: вердикт темпа — те же пороги, что у дашборда методиста, одна
# шкала на оба экрана; «место среди учеников» — общий расчёт рангов tsk-1571.
from app.services import methodist_students_dashboard_service
from app.services.methodist_students_dashboard_service import _pace_verdict
from app.services.teacher_lesson_summary_service import (
    DONE_STATUSES,
    MANUAL_SOURCE,
    load_homework_window,
)
# tsk-656: правило «это реальная сдача ученика» — из одного места.
from app.services.learning_gaps_service import (
    learning_path_results_filter,
    SERVICE_COURSES_CTE,
    real_student_material_filter,
    real_student_results_filter,
)
# tsk-867: только ради аннотации — сам модуль импортируется лениво, чтобы не
# тянуть измеритель в путь, где вес не нужен вовсе.
from app.services.content_grace_service import compute_graced_items
from app.services.task_effort_service import EffortTable  # noqa: F401

_METRIC_KEYS = ("tasks_completed", "theory_completed", "first_try", "help_requested")

#: Дальше этого срока прогноз окончания не показывается вовсе (tsk-867).
#:
#: Расчёт в минутах честнее штучного, но у него появился новый способ выглядеть
#: нелепо: ученик, который делает только лёгкие задания по двадцать секунд, при
#: остатке в 87 часов получает финиш в 2061 году (замер на проде 09.09). Число
#: арифметически верное и совершенно бесполезное: дата за горизонтом жизни
#: курса не говорит родителю ничего, кроме «система сломалась».
#:
#: Пять лет — заведомо больше любой программы подготовки (самая длинная,
#: с седьмого класса до ЕГЭ, укладывается в четыре) и заведомо меньше срока, на
#: котором дата превращается в шутку. Что человек не успевает, видно по
#: `on_track`, и это остаётся сказанным.
FORECAST_HORIZON_WEEKS = 5 * 52

#: Статусы участия, означающие ФАКТИЧЕСКУЮ явку.
_ATTENDED_STATUSES = ("confirmed", "completed")
#: Статусы, при которых занятие не входит в норматив вовсе:
#: `rescheduled` — участие заменено другим (его место занимает целевая строка,
#: где бы она ни оказалась), `on_break` — ученик в перерыве.
NOT_COUNTED_STATUSES = ("rescheduled", "on_break")
_NOT_COUNTED_STATUSES = NOT_COUNTED_STATUSES

#: Ученик занятие ПРОПУСТИЛ — не пришёл и ничего взамен не выбрал. Публичное
#: имя (tsk-741): по нему домашняя работа решает, надо ли нагонять. Переноса
#: здесь нет намеренно — перенесённое занятие состоится, нагонять нечего, и
#: строка `rescheduled` всё равно заменена той, куда участие переехало.
#: На проде 130 участий `no_show` и ни одного из них с переносом — то есть эти
#: два состояния в данных не смешиваются.
MISSED_STATUSES = attendance_service.MISSED_STATUSES


def _subtract_metrics(total: dict[str, int], subset: dict[str, int]) -> dict[str, int]:
    """``total - subset`` по каждой метрике (см. docstring модуля — субтракция
    корректна по построению, subset ⊆ total на уровне затронутых заданий)."""
    return {key: max(0, total[key] - subset[key]) for key in _METRIC_KEYS}


async def _load_in_class_hours_window(
    db: AsyncSession, *, student_id: int, period_from: datetime, period_to: datetime,
) -> dict[str, int]:
    """Метрики ДЗ (тот же состав, что ``load_homework_window``), ограниченные
    объединением occurrence-окон ``[scheduled_at, +duration_minutes]`` этого
    ученика, пересекающихся с ``[period_from, period_to]``."""
    completed_row = (
        await db.execute(
            text(
                "WITH first_success AS ( "
                "    SELECT DISTINCT ON (tr.task_id) tr.task_id, tr.submitted_at "
                "    FROM task_results tr "
                "    JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL "
                "    WHERE tr.user_id = :student_id AND tr.is_correct = true "
                "      AND tr.source_system IS DISTINCT FROM :manual_source "
                # tsk-992: повтор пройденного — не «выполнено за период».
                f"      AND {learning_path_results_filter('tr')} "
                "      AND tr.submitted_at >= :period_from AND tr.submitted_at <= :period_to "
                f"      AND {in_lesson_sql('tr.submitted_at', ':student_id')} "
                "    ORDER BY tr.task_id, tr.submitted_at ASC "
                ") "
                "SELECT COUNT(*) AS completed, "
                "       COUNT(*) FILTER ( "
                "           WHERE NOT EXISTS ( "
                "               SELECT 1 FROM task_results tr2 "
                "               WHERE tr2.user_id = :student_id AND tr2.task_id = first_success.task_id "
                "                 AND tr2.submitted_at < first_success.submitted_at "
                "           ) "
                "       ) AS first_try "
                "FROM first_success"
            ),
            {
                "student_id": student_id,
                "manual_source": MANUAL_SOURCE,
                "period_from": period_from,
                "period_to": period_to,
            },
        )
    ).mappings().fetchone()

    help_count = (
        await db.execute(
            text(
                "SELECT COUNT(*) AS cnt FROM help_requests hr "
                "WHERE hr.student_id = :student_id "
                "  AND hr.created_at >= :period_from AND hr.created_at <= :period_to "
                f"  AND {in_lesson_sql('hr.created_at', ':student_id')}"
            ),
            {"student_id": student_id, "period_from": period_from, "period_to": period_to},
        )
    ).scalar()

    materials_completed = (
        await db.execute(
            text(
                "SELECT COUNT(*) AS cnt FROM student_material_progress smp "
                "WHERE smp.student_id = :student_id AND smp.status = 'completed' "
                "  AND smp.completed_at IS NOT NULL "
                "  AND smp.source IS DISTINCT FROM :manual_source "
                "  AND smp.completed_at >= :period_from AND smp.completed_at <= :period_to "
                f"  AND {in_lesson_sql('smp.completed_at', ':student_id')}"
            ),
            {
                "student_id": student_id,
                "manual_source": MANUAL_SOURCE,
                "period_from": period_from,
                "period_to": period_to,
            },
        )
    ).scalar()

    tasks_completed = int(completed_row["completed"] or 0) if completed_row else 0
    return {
        "tasks_completed": tasks_completed,
        "theory_completed": int(materials_completed or 0),
        "first_try": int(completed_row["first_try"] or 0) if completed_row else 0,
        "help_requested": int(help_count or 0),
    }


async def _list_active_student_courses(db: AsyncSession, student_id: int) -> list[dict[str, Any]]:
    """Активные курсы ученика (``user_courses.is_active``) — БЕЗ повторной
    ACL-проверки. ``manual_progress_service.list_accessible_student_courses``
    для этого не годится: она внутри звонит ``can_edit_progress`` ПО КАЖДОМУ
    курсу, а та функция не знает о роли `parent` (tsk-478) — с ней courses[]
    молча оставался бы пустым для родителя даже у реально записанного
    ученика (найдено живой проверкой на проде, не тестами: тестовый ученик в
    юнит-тестах случайно не имел записей на курсы, поэтому пустой список
    выглядел "правильным"). Доступ к ЭТОМУ ученику уже проверен вызывающим
    роутом (`_ensure_dashboard_access`) ДО вызова `get_student_dashboard` —
    повторная per-course проверка здесь избыточна и для parent-ветки просто
    ломает контракт."""
    rows = (
        await db.execute(
            text(
                "SELECT c.id AS course_id, c.title "
                "FROM user_courses uc "
                "JOIN courses c ON c.id = uc.course_id "
                "WHERE uc.user_id = :student_id AND uc.is_active = true "
                "ORDER BY uc.order_number ASC NULLS LAST, c.id"
            ),
            {"student_id": student_id},
        )
    ).mappings().fetchall()
    return [{"course_id": int(r["course_id"]), "title": r["title"]} for r in rows]


async def _load_attendance(
    db: AsyncSession, *, student_id: int, period_from: datetime, period_to: datetime,
    now: datetime, include_norm_diagnostics: bool,
) -> dict[str, Any]:
    """Посещение за период по НОРМАТИВУ (tsk-556, решение оператора 2026-08-04):
    «должен был посетить N, посетил M — значит пропусков N−M».

    Прежняя (статусная) модель считала пропуски по статусу каждой записи и
    ломалась на порядке и авторстве отметок: преподаватель ставит пропуск, потом
    сам же исправляет на явку; ученик не отменил занятие, отменил преподаватель,
    а ученик записался на другой день. Нормативная модель к этому безразлична —
    важен только итог.

    **Источник норматива — гибрид.** За часть периода, до которой генератор
    занятий уже дошёл, норматив берётся из ФАКТИЧЕСКИ заведённых занятий: это
    исторически верно и невосприимчиво к смене расписания среди периода (при
    откреплении ученика удаляются только БУДУЩИЕ `scheduled`-участия, прошлое
    остаётся; самих занятий система не удаляет нигде). За хвост периода за
    горизонтом генератора — из постоянного расписания за вычетом перерывов,
    тем же счётом, что и деньги (``charge_service.lesson_counts_for_period``).

    Переносы в норматив не входят вовсе: строка `rescheduled` заменена другой
    строкой, и та посчитается там, куда переехала. Поэтому перенос не может
    стать пропуском ни сам по себе, ни задвоением — обход цепочки
    `rescheduled_to_occurrence_id` (tsk-503) здесь не нужен, инвариант держится
    по построению.

    :returns: ``planned`` (норматив за период), ``attended`` (посетил),
        ``missed`` (пропустил — из уже прошедших), ``upcoming`` (ещё впереди).
        Инвариант: ``planned == attended + missed + upcoming``. Плюс
        ``norm_source``/``not_conducted``/``discrepancy`` (tsk-557,
        `include_norm_diagnostics=False` держит их `None` — для
        родителя/гостевой ссылки).
    """
    elapsed_to = min(period_to, now)
    row = (
        await db.execute(
            text(
                "SELECT "
                "  count(*) FILTER (WHERE lo.scheduled_at <= :elapsed_to) AS elapsed, "
                "  count(*) FILTER (WHERE lo.scheduled_at <= :elapsed_to "
                "                     AND lop.status = ANY(:attended)) AS attended, "
                "  count(*) AS generated, "
                "  max(lo.scheduled_at) AS last_generated "
                "FROM lesson_occurrence_participant lop "
                "JOIN lesson_occurrence lo ON lo.id = lop.occurrence_id "
                "WHERE lop.student_id = :student_id "
                "  AND lo.scheduled_at >= :period_from AND lo.scheduled_at <= :period_to "
                "  AND NOT (lop.status = ANY(:not_counted))"
            ),
            {
                "student_id": student_id,
                "period_from": period_from,
                "period_to": period_to,
                "elapsed_to": elapsed_to,
                "attended": list(_ATTENDED_STATUSES),
                "not_counted": list(_NOT_COUNTED_STATUSES),
            },
        )
    ).mappings().fetchone()

    elapsed = int(row["elapsed"] or 0)
    attended = int(row["attended"] or 0)
    planned = int(row["generated"] or 0)
    # tsk-1586: живая явка (отметка преподавателя) ДО компенсаций tsk-916 —
    # для пометки самостоятельных «на живых занятиях был N раз».
    live_attended = attended

    # tsk-916: пропуск по статусу — гипотеза. Погашенный (работал в окне
    # своего часа без отметки, отработал чужой час, переехал в другой слот —
    # а старое занятие осталось с ним) считается посещённым: правило общее с
    # нормой ДЗ и серией пропусков (`attendance_service`), иначе родитель на
    # дашборде видел бы «пропустил 2», а преподаватель в карточке — «все
    # отработаны».
    if elapsed > attended:
        by_status, unpaid = attendance_service.totals(
            (
                await attendance_service.weekly(
                    db, student_ids=[student_id], since=period_from, until=elapsed_to
                )
            ).get(student_id, [])
        )
        paid = max(by_status - unpaid, 0)
        attended = min(attended + paid, elapsed)

    # Хвост периода за горизонтом генератора — по постоянному расписанию.
    # Горизонт берём по ЭТОМУ ученику: у прикреплённого позже занятий может
    # быть сгенерировано меньше, чем у остальных.
    horizon = await _generator_horizon(db, student_id=student_id, fallback=now)
    tail_from = max(horizon.date() + timedelta(days=1), period_from.date())
    tail_to = period_to.date()
    if tail_from <= tail_to:
        counts = await charge_service.lesson_counts_for_period(
            db, student_id=student_id, period_from=tail_from, period_to=tail_to,
        )
        # `billable` — то же «за вычетом невыставляемого», что и у денег: хвост
        # всегда за горизонтом генератора, то есть в будущем, поэтому вычет
        # «ученик ещё не пришёл» (tsk-630) там нулевой по построению. Зовём
        # общее свойство, а не повторяем вычитание, чтобы норматив и деньги не
        # разъехались, если вычетов станет больше.
        planned += counts.billable

    norm_source: Optional[str] = None
    not_conducted: Optional[int] = None
    discrepancy: Optional[bool] = None
    if include_norm_diagnostics:
        resolution = await pricing_service.resolve_attendance_frequency(
            db, student_id=student_id,
        )
        norm_source = resolution.source
        discrepancy = resolution.discrepancy
        if resolution.source == "inferred_from_price" and resolution.weekly_lessons is not None:
            # При активном расписании разница уже отражена в `planned` по
            # построению (гибридный источник считает прошлое по факту); при
            # `unknown` считать нечем. Сигнал есть только здесь — расписания
            # нет вовсе, а генератор занятий никогда не заполнит его сам.
            elapsed_days = max((elapsed_to - period_from).days, 0)
            expected_from_price = resolution.weekly_lessons * elapsed_days // 7
            not_conducted = max(0, expected_from_price - elapsed)

    return {
        "planned": planned,
        "attended": attended,
        "live_attended": live_attended,
        "missed": max(0, elapsed - attended),
        "upcoming": max(0, planned - elapsed),
        "norm_source": norm_source,
        "not_conducted": not_conducted,
        "discrepancy": discrepancy,
    }


async def _generator_horizon(
    db: AsyncSession, *, student_id: int, fallback: datetime
) -> datetime:
    """До какой даты занятия этому ученику уже сгенерированы.

    Считается по ВСЕМ его занятиям, не только попавшим в период: период может
    целиком лежать в прошлом, а горизонт — далеко впереди, и тогда хвоста по
    расписанию быть не должно вовсе. Занятий нет совсем (только что прикреплён
    или их и не будет) — горизонт «сейчас», весь будущий хвост считается по
    расписанию.
    """
    last = (
        await db.execute(
            text(
                "SELECT max(lo.scheduled_at) FROM lesson_occurrence_participant lop "
                "JOIN lesson_occurrence lo ON lo.id = lop.occurrence_id "
                "WHERE lop.student_id = :student_id"
            ),
            {"student_id": student_id},
        )
    ).scalar()
    return max(last, fallback) if last is not None else fallback


def _tercile_level(
    value: Optional[float],
    peer_values: list[float],
    *,
    higher_is_better: bool,
    cohort_size: int,
    min_cohort: int,
    own_sample: Optional[int] = None,
    min_own_sample: int = 3,
) -> str:
    """Классифицировать ``value`` относительно ``peer_values`` (tsk-504).

    ``cohort_size`` — размер когорты ПО ЗАПИСИ на курс (``user_courses``),
    а не ``len(peer_values)``: у части пиров конкретная метрика может быть
    неопределена (напр. ``planned == 0``) и они отфильтрованы из
    ``peer_values`` — порог "фактуры" при этом решает ЗАПИСЬ, а не то, у
    скольких пиров метрика посчиталась (иначе порог оператора ``>= 5``
    незаметно сузился бы до другого числа).

    Ранг — доля пиров со значением ``<=`` собственного (не строгое
    неравенство: иначе ученик, равный ХУДШЕМУ пиру, ранжировался бы как 0-й
    ранг вместо честного "на уровне нижней трети").

    Стражи честности малых выборок (tsk-1578, решение оператора 2026-12-01):

    - ``own_sample`` (объём собственных данных за период: прошедшие занятия
      для посещаемости/активности, выданные пункты для ДЗ) меньше
      ``min_own_sample`` — ``insufficient_data``. Доля по одному-двум
      занятиям почти бинарна (0 или 1/2) и неустойчива; терциль по ней —
      ложная точность.
    - Связка распределения: доля пиров, чьё значение РОВНО равно значению
      ученика, >= 2/3 — ``insufficient_data``. Иначе инверсия шкалы для
      «меньше = лучше» метрик штрафует ученика за равенство лучшим: при
      массе когорты на оптимуме (0 пропусков) ранг максимален → сырой тир
      «better» → после инверсии «worse» (наблюдение чипа tsk-1578 на проде:
      все 26 учеников с нулём пропусков получали «Хуже сверстников»).
    """
    if value is None or cohort_size < min_cohort or not peer_values:
        return "insufficient_data"
    if own_sample is not None and own_sample < min_own_sample:
        return "insufficient_data"
    # Сравнение с округлением до 4 знаков: свои и пировские значения считаются
    # одинаковыми формулами, но у части метрик (напр. completion) в пути есть
    # round(..., 4) — точное == могло бы развести математически равные
    # значения (по ревью tsk-1578).
    tie_share = (
        sum(1 for v in peer_values if round(v, 4) == round(value, 4)) / len(peer_values)
    )
    if tie_share >= 2 / 3:
        return "insufficient_data"
    rank = sum(1 for v in peer_values if v <= value) / len(peer_values)
    if rank < 1 / 3:
        tier = "worse"
    elif rank < 2 / 3:
        tier = "average"
    else:
        tier = "better"
    if not higher_is_better:
        tier = {"worse": "better", "better": "worse", "average": "average"}[tier]
    return tier


async def _active_course_peers(
    db: AsyncSession, *, course_ids: list[int], exclude_student_id: int,
) -> list[int]:
    """Другие активные ученики (``user_courses.is_active``) курсов
    ``course_ids`` — сам ``exclude_student_id`` исключён по построению
    (оператор: "опираться можно на других учеников", tsk-504)."""
    if not course_ids:
        return []
    rows = (
        await db.execute(
            text(
                "SELECT DISTINCT user_id FROM user_courses "
                "WHERE course_id = ANY(:course_ids) AND is_active = true "
                "  AND user_id != :exclude_id"
            ),
            {"course_ids": course_ids, "exclude_id": exclude_student_id},
        )
    ).scalars().all()
    return [int(r) for r in rows]


async def _bulk_percent_complete(
    db: AsyncSession, *, peer_ids: list[int], task_ids: list[int], material_ids: list[int],
) -> dict[int, float]:
    """Процент прохождения ЭТОГО дерева курса для каждого пира, ОДНИМ
    запросом (не движок статусов на пира — см. docstring модуля).

    Приближение: "пройдено" — задание с ЛЮБЫМ верным результатом
    (``is_correct=true``, попытка не отменена) либо явно пропущенное
    (``student_task_progress.status='skipped'``); материал — ``completed``
    либо ``skipped``. Не учитывает ``BLOCKED_LIMIT`` и прочие промежуточные
    состояния движка — им и так не место в "пройдено", расхождения с точным
    движком нет. Пир без единого результата в выдачу не попадёт — учтён как
    0 через ``unnest(:peer_ids)`` (LEFT JOIN), а не молча пропущен.
    """
    total = len(task_ids) + len(material_ids)
    if not peer_ids or total == 0:
        return {}
    rows = (
        await db.execute(
            text(
                "WITH task_done AS ( "
                "  SELECT user_id, COUNT(DISTINCT task_id) AS n FROM ( "
                "    SELECT tr.user_id, tr.task_id FROM task_results tr "
                "    JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL "
                "    WHERE tr.task_id = ANY(:task_ids) AND tr.is_correct = true "
                "      AND tr.user_id = ANY(:peer_ids) "
                "    UNION "
                "    SELECT stp.student_id AS user_id, stp.task_id FROM student_task_progress stp "
                "    WHERE stp.task_id = ANY(:task_ids) AND stp.status = 'skipped' "
                "      AND stp.student_id = ANY(:peer_ids) "
                "  ) x GROUP BY user_id "
                "), material_done AS ( "
                "  SELECT student_id AS user_id, COUNT(DISTINCT material_id) AS n "
                "  FROM student_material_progress "
                "  WHERE material_id = ANY(:material_ids) AND status IN ('completed', 'skipped') "
                "    AND student_id = ANY(:peer_ids) "
                "  GROUP BY student_id "
                ") "
                "SELECT p.user_id, COALESCE(td.n, 0) + COALESCE(md.n, 0) AS done "
                "FROM unnest(CAST(:peer_ids AS int[])) AS p(user_id) "
                "LEFT JOIN task_done td ON td.user_id = p.user_id "
                "LEFT JOIN material_done md ON md.user_id = p.user_id"
            ),
            {"peer_ids": peer_ids, "task_ids": task_ids, "material_ids": material_ids},
        )
    ).mappings().fetchall()
    return {int(r["user_id"]): int(r["done"]) / total * 100.0 for r in rows}


async def _bulk_missed_ratio(
    db: AsyncSession, *, peer_ids: list[int], period_from: datetime, period_to: datetime, now: datetime,
) -> dict[int, float]:
    """``missed/planned`` для каждого пира, ОДНИМ запросом.

    Упрощение относительно точного ``_load_attendance`` (см. docstring
    модуля): ``planned`` — только УЖЕ сгенерированные occurrence в периоде,
    БЕЗ хвоста по расписанию за горизонтом генератора (тот хвост требует
    per-student `_generator_horizon` — снова N+1). Занятия генерируются на
    3 недели вперёд (проектная память) — хвост существен только для периодов
    длиннее этого горизонта. Пир с ``planned == 0`` в выдачу не попадает —
    ratio для него не определён, не 0 (0 пропусков при 0 занятий — не
    "отлично", а "нечего сравнивать")."""
    if not peer_ids:
        return {}
    elapsed_to = min(period_to, now)
    rows = (
        await db.execute(
            text(
                "SELECT lop.student_id AS user_id, "
                "  count(*) FILTER (WHERE lo.scheduled_at <= :elapsed_to) AS elapsed, "
                "  count(*) FILTER (WHERE lo.scheduled_at <= :elapsed_to "
                "                     AND lop.status = ANY(:attended)) AS attended, "
                "  count(*) AS planned "
                "FROM lesson_occurrence_participant lop "
                "JOIN lesson_occurrence lo ON lo.id = lop.occurrence_id "
                "WHERE lop.student_id = ANY(:peer_ids) "
                "  AND lo.scheduled_at >= :period_from AND lo.scheduled_at <= :period_to "
                "  AND NOT (lop.status = ANY(:not_counted)) "
                "GROUP BY lop.student_id"
            ),
            {
                "peer_ids": peer_ids, "period_from": period_from, "period_to": period_to,
                "elapsed_to": elapsed_to, "attended": list(_ATTENDED_STATUSES),
                "not_counted": list(_NOT_COUNTED_STATUSES),
            },
        )
    ).mappings().fetchall()
    result: dict[int, float] = {}
    for r in rows:
        planned = int(r["planned"] or 0)
        if planned <= 0:
            continue
        elapsed = int(r["elapsed"] or 0)
        attended = int(r["attended"] or 0)
        result[int(r["user_id"])] = max(0, elapsed - attended) / planned
    return result


async def _bulk_between_lessons_activity(
    db: AsyncSession, *, peer_ids: list[int], period_from: datetime, period_to: datetime,
) -> dict[int, float]:
    """"Между занятиями" активность (``tasks_completed + theory_completed``
    вне occurrence-окон) для каждого пира, ДВУМЯ запросами (задания +
    материалы, не по одному на пира — см. docstring модуля).

    Пир без единого результата за период НЕ появится ни в одной из двух
    выборок — инициализируем 0 явно для всех ``peer_ids``, иначе он выпал бы
    из распределения когорты вместо честного "наименее активный"."""
    activity: dict[int, float] = {uid: 0.0 for uid in peer_ids}
    if not peer_ids:
        return activity
    task_rows = (
        await db.execute(
            text(
                "SELECT tr.user_id, "
                "  COUNT(DISTINCT tr.task_id) AS total_n, "
                "  COUNT(DISTINCT tr.task_id) FILTER ( "
                f"    WHERE {in_lesson_sql('tr.submitted_at', 'tr.user_id')} "
                "  ) AS in_class_n "
                "FROM task_results tr "
                "JOIN attempts a ON a.id = tr.attempt_id AND a.cancelled_at IS NULL "
                "WHERE tr.user_id = ANY(:peer_ids) AND tr.is_correct = true "
                "  AND tr.source_system IS DISTINCT FROM :manual_source "
                f"  AND {learning_path_results_filter('tr')} "
                "  AND tr.submitted_at >= :period_from AND tr.submitted_at <= :period_to "
                "GROUP BY tr.user_id"
            ),
            {
                "peer_ids": peer_ids, "manual_source": MANUAL_SOURCE,
                "period_from": period_from, "period_to": period_to,
            },
        )
    ).mappings().fetchall()
    material_rows = (
        await db.execute(
            text(
                "SELECT smp.student_id AS user_id, "
                "  COUNT(DISTINCT smp.material_id) AS total_n, "
                "  COUNT(DISTINCT smp.material_id) FILTER ( "
                f"    WHERE {in_lesson_sql('smp.completed_at', 'smp.student_id')} "
                "  ) AS in_class_n "
                "FROM student_material_progress smp "
                "WHERE smp.student_id = ANY(:peer_ids) AND smp.status = 'completed' "
                "  AND smp.completed_at IS NOT NULL "
                "  AND smp.source IS DISTINCT FROM :manual_source "
                "  AND smp.completed_at >= :period_from AND smp.completed_at <= :period_to "
                "GROUP BY smp.student_id"
            ),
            {
                "peer_ids": peer_ids, "manual_source": MANUAL_SOURCE,
                "period_from": period_from, "period_to": period_to,
            },
        )
    ).mappings().fetchall()
    for r in task_rows:
        activity[int(r["user_id"])] += max(0, int(r["total_n"]) - int(r["in_class_n"]))
    for r in material_rows:
        activity[int(r["user_id"])] += max(0, int(r["total_n"]) - int(r["in_class_n"]))
    return activity


async def _program_progress(
    db: AsyncSession, *, student_id: int, now: datetime
) -> Optional[dict[str, Any]]:
    """Успевает ли ученик пройти программу подготовки к сроку (tsk-815).

    `None` — он не записан ни на одну программу; тогда вопрос «успеет ли» не
    стоит, и пустой блок только занимал бы место на экране.

    Числа берутся из `homework_volume_service`, а не считаются заново: у
    преподавателя в сводке и у родителя на дашборде обязан быть ОДИН ответ на
    вопрос «сколько нужно в неделю». Две разные формулы здесь означали бы, что
    родителю и учителю система говорит разное про одного ребёнка.
    """
    from app.services import homework_volume_service

    plan = await homework_volume_service.compute(db, student_id=student_id, now=now)
    if plan.program_kind is None or plan.program_deadline is None:
        return None

    # Прогноз: при нынешнем темпе. Ноль темпа — предсказывать не по чему, и
    # выдуманная дата тут хуже пустого места: родитель принял бы её за оценку.
    #
    # tsk-867: считается В МИНУТАХ РАБОТЫ, когда вес измерен. В штуках прогноз
    # врал в обе стороны: остаток «1342 элемента» при темпе «5.5 в неделю» —
    # это 244 недели, если элементы одинаковые, но они разновесные, и у
    # человека, идущего по тестам с выбором ответа, столько же элементов
    # занимает вчетверо меньше времени. Штучный счёт остаётся запасным — на
    # случай пустой телеметрии, где вес мерить нечем.
    forecast: Optional[date] = None
    weeks_needed: Optional[float] = None
    if (
        plan.fact_minutes_per_week is not None
        and plan.fact_minutes_per_week > 0
        and plan.remaining_minutes is not None
    ):
        weeks_needed = plan.remaining_minutes / plan.fact_minutes_per_week
    elif plan.fact_per_week > 0:
        weeks_needed = plan.remaining_items / plan.fact_per_week
    if weeks_needed is not None and weeks_needed <= FORECAST_HORIZON_WEEKS:
        forecast = now.date() + timedelta(days=int(weeks_needed * 7))

    return {
        "kind": plan.program_kind,
        "deadline": plan.program_deadline,
        "remaining": plan.remaining_items,
        "target_per_week": plan.target_per_week,
        "fact_per_week": plan.fact_per_week,
        "lesson_share": plan.lesson_share,
        "forecast_date": forecast,
        # tsk-867: то же самое в минутах работы — единица, в которой считается
        # норма. Пусто — вес не измерен (пустая телеметрия).
        "remaining_minutes": plan.remaining_minutes,
        "target_minutes_per_week": plan.target_minutes_per_week,
        "fact_minutes_per_week": plan.fact_minutes_per_week,
        # «Успевает» — по ФАКТУ, а не по выданному объёму: объём это то, что
        # мы задали, а вопрос родителя про то, что выходит на самом деле.
        # Сравниваются минуты, когда они есть: в штуках «делает 20 из нужных
        # 20» уживалось с двукратным отставанием по времени.
        "on_track": (
            plan.fact_minutes_per_week >= plan.target_minutes_per_week
            if plan.fact_minutes_per_week is not None
            and plan.target_minutes_per_week is not None
            else plan.fact_per_week >= plan.target_per_week
        ),
        "early_target_per_week": plan.early_target_per_week,
        "summer_target_per_week": plan.summer_target_per_week,
        "early_target_minutes_per_week": plan.early_target_minutes_per_week,
        "summer_target_minutes_per_week": plan.summer_target_minutes_per_week,
        "early_deadline": plan.early_deadline,
        "summer_deadline": plan.summer_deadline,
    }


async def _load_course_pace_and_forecast(
    db: AsyncSession,
    *,
    student_id: int,
    course_id: int,
    items: list[dict[str, Any]],
    now: datetime,
    pace_weeks: int,
    effort_table: Optional["EffortTable"] = None,
) -> tuple[Optional[date], bool]:
    """(дата прогноза окончания | None, курс уже пройден целиком).

    Темп — сколько элементов ИМЕННО ЭТОГО курса (по ``task_id``/``material_id``
    из уже посчитанного ``items``) ученик завершил за последние ``pace_weeks``
    недель, делённое на ``pace_weeks``. При темпе 0 или уже пройденном курсе —
    ``None`` (не делить на ноль)."""
    countable = [i for i in items if i["item_type"] != "course"]
    done = sum(1 for i in countable if i["status"] in DONE_STATUSES)
    total = len(countable)
    remaining = total - done
    if remaining <= 0:
        return None, True

    if pace_weeks <= 0:
        # Некорректная конфигурация (STUDENT_FORECAST_PACE_WEEKS<=0) — не
        # делить на ноль/отрицательное число, прогноз просто недоступен.
        return None, False

    task_ids = [i["item_id"] for i in countable if i["item_type"] == "task"]
    material_ids = [i["item_id"] for i in countable if i["item_type"] == "material"]
    since = now - timedelta(weeks=pace_weeks)

    # tsk-656: темп считается ТОЛЬКО по тому, что ученик сдал сам. Ручная
    # отметка преподавателя закрывает задание законно (в `done` выше она
    # учтена — задание действительно пройдено), но темпом ученика не является:
    # ставится пачками до 473 штук в минуту. У ученика 4526 на проде за окно
    # было 660 ручных зачётов против 4 реальных сдач — прогноз считал ~166
    # элементов в неделю вместо одного и обещал финиш почти завтра.
    # Решение оператора (2026-08-23): при нехватке реальных сдач прогноз не
    # показывается вовсе (ниже уже есть ветка `pace_per_week <= 0 → None`) —
    # честнее, чем предсказывать по данным, которых нет.
    # Соседняя метрика ДЗ в этом же модуле фильтр держала с самого начала.
    done_recent_tasks = (
        await db.execute(
            text(
                "SELECT COUNT(DISTINCT tr.task_id) FROM task_results tr "
                "WHERE tr.user_id = :student_id AND tr.is_correct = true "
                f"  AND {real_student_results_filter('tr')} "
                "  AND tr.task_id = ANY(:task_ids) AND tr.submitted_at >= :since"
            ),
            {"student_id": student_id, "task_ids": task_ids, "since": since},
        )
    ).scalar() or 0
    done_recent_materials = (
        await db.execute(
            text(
                "SELECT COUNT(DISTINCT smp.material_id) FROM student_material_progress smp "
                "WHERE smp.student_id = :student_id AND smp.status = 'completed' "
                # tsk-656: у материалов та же история — 4662 ручные отметки
                # против 2186 настоящих прохождений.
                f"  AND {real_student_material_filter('smp')} "
                "  AND smp.material_id = ANY(:material_ids) AND smp.completed_at >= :since"
            ),
            {"student_id": student_id, "material_ids": material_ids, "since": since},
        )
    ).scalar() or 0

    pace_per_week = (int(done_recent_tasks) + int(done_recent_materials)) / pace_weeks
    if pace_per_week <= 0:
        return None, False

    # tsk-867: срок считается в МИНУТАХ РАБОТЫ, когда вес измерен. Внутри
    # одного курса разброс меньше, чем по всей программе, но он тот же по
    # природе: теория узла идёт секунды, задача с решением — минуты, и курс,
    # где осталась одна теория, заканчивается совсем не тогда, когда обещает
    # деление штук на штуки.
    weighted = await _course_forecast_weeks(
        db,
        student_id=student_id,
        countable=countable,
        since=since,
        pace_weeks=pace_weeks,
        now=now,
        table=effort_table,
    )
    weeks_left = weighted if weighted is not None else remaining / pace_per_week
    # Тот же горизонт, что у прогноза по программе: дата за пять лет — не
    # предсказание, а повод усомниться в системе.
    if weeks_left > FORECAST_HORIZON_WEEKS:
        return None, False
    forecast_dt = now + timedelta(weeks=weeks_left)
    return forecast_dt.date(), False


async def _course_forecast_weeks(
    db: AsyncSession,
    *,
    student_id: int,
    countable: list[dict[str, Any]],
    since: datetime,
    pace_weeks: int,
    now: datetime,
    table: Optional["EffortTable"] = None,
) -> Optional[float]:
    """Сколько недель до конца курса ПО ВРЕМЕНИ РАБОТЫ (tsk-867).

    `None` — считать нечем: вес не измерен либо за окно ученик не сделал в
    этом курсе ничего. Тогда вызывающий остаётся на штучном счёте; выдумывать
    вес нельзя, иначе родителю показалась бы дата, посчитанная из ничего.
    """
    from app.services.task_effort_service import (
        MATERIAL_EFFORT_SECONDS_PROXY,
        effort_for_tasks,
        load_effort_table,
    )

    if table is None:
        table = await load_effort_table(db)
    if table.overall is None:
        return None

    task_ids = [i["item_id"] for i in countable if i["item_type"] == "task"]
    weights = await effort_for_tasks(db, task_ids=task_ids, table=table)

    def _seconds(item: dict[str, Any]) -> float:
        if item["item_type"] == "material":
            return MATERIAL_EFFORT_SECONDS_PROXY
        return float(weights.get(item["item_id"]) or table.overall or 0.0)

    remaining_seconds = sum(
        _seconds(i) for i in countable if i["status"] not in DONE_STATUSES
    )
    if remaining_seconds <= 0:
        return None

    # Темп — вес того, что ученик закрыл САМ за окно. Список пройденного
    # берётся из уже посчитанных `items`: отдельный запрос дал бы второй ответ
    # на вопрос «что сделано», а расходиться этим двум ответам нельзя.
    done_ids = {
        i["item_id"]
        for i in countable
        if i["item_type"] == "task" and i["status"] in DONE_STATUSES
    }
    recent_tasks = set(
        (
            await db.execute(
                text(
                    "SELECT DISTINCT tr.task_id FROM task_results tr "
                    "WHERE tr.user_id = :sid AND tr.is_correct = true "
                    f"  AND {real_student_results_filter('tr')} "
                    "  AND tr.task_id = ANY(:ids) AND tr.submitted_at >= :since"
                ),
                {"sid": student_id, "ids": sorted(done_ids), "since": since},
            )
        ).scalars().all()
    )
    material_ids = [i["item_id"] for i in countable if i["item_type"] == "material"]
    recent_materials = int(
        (
            await db.execute(
                text(
                    "SELECT COUNT(DISTINCT smp.material_id) "
                    "  FROM student_material_progress smp "
                    " WHERE smp.student_id = :sid AND smp.status = 'completed' "
                    f"   AND {real_student_material_filter('smp')} "
                    "   AND smp.material_id = ANY(:ids) AND smp.completed_at >= :since"
                ),
                {"sid": student_id, "ids": material_ids, "since": since},
            )
        ).scalar()
        or 0
    )
    done_seconds = sum(
        float(weights.get(tid) or table.overall or 0.0) for tid in recent_tasks
    ) + recent_materials * MATERIAL_EFFORT_SECONDS_PROXY
    pace_seconds_per_week = done_seconds / pace_weeks
    if pace_seconds_per_week <= 0:
        return None
    return remaining_seconds / pace_seconds_per_week


async def _program_root_ids(
    db: AsyncSession, *, student_id: int, now: datetime,
) -> tuple[Optional[dict[str, Any]], set[int]]:
    """Блок программы подготовки (`_program_progress`) + id корневых курсов,
    входящих в неё (tsk-921).

    Общий подсчёт для дашборда персонала/родителя и ученического среза
    progress-detail (tsk-991): курс программы обязан показывать ОДИН прогноз
    любому зрителю — расхождение было бы третьим случаем той же ошибки,
    что и с нормой ДЗ (см. docstring `get_student_dashboard`)."""
    program_block = await _program_progress(db, student_id=student_id, now=now)
    root_ids: set[int] = set()
    if program_block is not None:
        from app.services import homework_volume_service

        grade = (
            await db.execute(
                text("SELECT school_grade FROM users WHERE id = :uid"),
                {"uid": student_id},
            )
        ).scalar()
        program = await homework_volume_service.program_for_student(
            db, student_id=student_id, grade=grade, today=now.date(),
        )
        root_ids = {int(c) for c in (program or {}).get("root_ids", [])}
    return program_block, root_ids


async def _remaining_effort_minutes(
    db: AsyncSession, *, countable: list[dict[str, Any]], table: "EffortTable",
) -> Optional[float]:
    """Остаток курса в минутах работы (tsk-991, П2 педагогического аудита).

    Тот же источник веса, что у прогноза окончания (`_course_forecast_weeks`):
    задание — измеренная медиана (`task_effort_service`), материал —
    измеренное значение либо прокси (`EffortTable.material_effort_seconds`).
    `None` — вес мерить нечем (пустая телеметрия); тогда ориентир для ученика
    остаётся штучный (`remaining_count`), а не выдуманное число минут.
    """
    if table.overall is None:
        return None

    from app.services.task_effort_service import effort_for_tasks

    task_ids = [i["item_id"] for i in countable if i["item_type"] == "task"]
    weights = await effort_for_tasks(db, task_ids=task_ids, table=table)

    def _seconds(item: dict[str, Any]) -> float:
        if item["item_type"] == "material":
            return table.material_effort_seconds()
        return float(weights.get(item["item_id"]) or table.overall or 0.0)

    remaining_seconds = sum(
        _seconds(i) for i in countable if i["status"] not in DONE_STATUSES
    )
    return round(remaining_seconds / 60, 1)


async def get_course_progress_detail(
    db: AsyncSession,
    *,
    student_id: int,
    course_id: int,
    now: Optional[datetime] = None,
) -> Optional[dict[str, Any]]:
    """Student-safe срез позиции в курсе (tsk-991, П2 педагогического аудита
    2026-09-17): «сколько осталось», прогноз окончания, «ты сейчас здесь →
    следующий шаг», мягкий сигнал темпа.

    Переиспользует ТОТ ЖЕ расчёт, что дашборд персонала/родителя
    (`course_position`, `_load_course_pace_and_forecast`, `task_effort_service`,
    `_program_root_ids`) — меняется только набор отдаваемых полей, не алгоритм.

    Сознательно НЕ считает и не отдаёт `pace_level` (терциль относительно
    когорты активных учеников курса, tsk-504): у большинства курсов когорта
    меньше порога `student_dashboard_cohort_min_size`, и сравнение в такой
    группе демотивирует и по сути раскрывает соседей по группе. Вызывающий
    (гейт `assert_course_access`, «свой профиль», как у остальных `/me/*`)
    обязан проверить доступ ДО вызова — эта функция ACL не проверяет.

    :returns: `None` — в курсе нет ни одного элемента (пустой узел без
        материалов и заданий); тогда показывать прогресс нечего.
    """
    now = now or datetime.now(timezone.utc)
    settings = Settings()

    data = await manual_progress_service.get_student_progress(
        db, student_id=student_id, course_id=course_id,
    )
    # tsk-918/tsk-692: прощённое содержимое — не в счёт, как в кабинете
    # ученика и в сводке преподавателя.
    graced = await compute_graced_items(db, student_id, course_id)
    items = [
        i
        for i in data["items"]
        if not (
            (i["item_type"] == "task" and int(i["item_id"]) in graced.tasks)
            or (
                i["item_type"] == "material"
                and int(i["item_id"]) in graced.materials
            )
        )
    ]
    countable = [i for i in items if i["item_type"] != "course"]
    if not countable:
        return None

    anchor = await course_position.anchor_for(db, student_id=student_id, items=items)
    pos = course_position.position(items, course_id=course_id, anchor=anchor)

    from app.services.task_effort_service import load_effort_table

    effort_table = await load_effort_table(db)
    forecast_date, is_completed = await _load_course_pace_and_forecast(
        db,
        student_id=student_id,
        course_id=course_id,
        items=items,
        now=now,
        pace_weeks=settings.student_forecast_pace_weeks,
        effort_table=effort_table,
    )

    # tsk-921: курс программы подготовки показывает ОДИН прогноз — из блока
    # программы, по минутам, а не свой штучный (см. `_program_root_ids`).
    program_block, program_root_ids = await _program_root_ids(
        db, student_id=student_id, now=now,
    )
    if (
        program_block is not None
        and course_id in program_root_ids
        and not is_completed
    ):
        forecast_date = program_block["forecast_date"]

    done_count = sum(1 for i in countable if i["status"] in DONE_STATUSES)
    remaining_count = len(countable) - done_count
    remaining_minutes = await _remaining_effort_minutes(
        db, countable=countable, table=effort_table,
    )

    return {
        "course_id": course_id,
        "percent_complete": pos.percent_complete,
        "is_completed": is_completed,
        "remaining_count": remaining_count,
        "remaining_minutes": remaining_minutes,
        "forecast_completion_date": forecast_date,
        "current_section_title": pos.current_section_title,
        "current_item_title": pos.current_item_title,
        "behind_count": pos.behind_count,
        "behind_section_title": pos.behind_section_title,
        "behind_item_title": pos.behind_item_title,
        "pace_status": (
            "completed"
            if is_completed
            else "behind" if pos.behind_count > 0 else "on_track"
        ),
    }


async def get_student_dashboard(
    db: AsyncSession,
    *,
    student_id: int,
    period_from: datetime,
    period_to: datetime,
    viewer_is_staff: bool = False,
) -> dict[str, Any]:
    """Собрать периодный дашборд ученика (tsk-494) — состав из 5 пунктов
    задачи: курсы+прогресс+прогноз, итог за период, посещение, ДЗ между
    занятиями, произвольный период. Вызывающий обязан проверить доступ
    (композитный гейт роута — ``can_edit_progress`` ИЛИ родительская связка,
    tsk-478) ДО вызова — эта функция сама ACL не проверяет и потому не
    принимает ``current_user`` (раньше принимала для проброса в
    `list_accessible_student_courses`, но та внутренняя ACL-проверка
    ломала courses[] для роли `parent` — см. `_list_active_student_courses`).

    :param viewer_is_staff: персонал (`can_edit_progress` — сервис/admin/
        methodist/teacher) видит норматив из цены в `attendance` (tsk-557);
        родитель/гостевая ссылка — `False` по умолчанию, поля остаются `None`.
    :raises ValueError: ``period_from``/``period_to`` naive (без timezone) —
        CLAUDE.md Date/Time Safety, тут не reject-им молча подменой на
        локальное "сейчас"."""
    if period_from.tzinfo is None or period_to.tzinfo is None:
        raise ValueError("period_from/period_to должны быть timezone-aware")
    now = datetime.now(period_to.tzinfo)
    settings = Settings()
    # tsk-867: вес элементов — один снимок на весь экран. Прогноз по каждому
    # курсу считается в минутах работы, и снимать таблицу на курс значило бы
    # пересчитывать телеметрию по пять-десять раз за одно открытие дашборда.
    from app.services.task_effort_service import load_effort_table

    effort_table = await load_effort_table(db)

    period_total = await load_homework_window(
        db, student_id=student_id, window_from=period_from, window_to=period_to,
    )
    in_class_hours = await _load_in_class_hours_window(
        db, student_id=student_id, period_from=period_from, period_to=period_to,
    )
    between_lessons = _subtract_metrics(period_total, in_class_hours)
    attendance = await _load_attendance(
        db, student_id=student_id, period_from=period_from, period_to=period_to, now=now,
        include_norm_diagnostics=viewer_is_staff,
    )

    accessible = await _list_active_student_courses(db, student_id)
    min_cohort = settings.student_dashboard_cohort_min_size

    # tsk-504: когорта для missed_level/between_lessons_activity_level —
    # объединение активных учеников ВСЕХ корневых курсов ребёнка (метрики не
    # per-course, см. docstring модуля).
    own_course_ids = [c["course_id"] for c in accessible]
    global_peer_ids = await _active_course_peers(
        db, course_ids=own_course_ids, exclude_student_id=student_id,
    )
    missed_peer_ratios = await _bulk_missed_ratio(
        db, peer_ids=global_peer_ids, period_from=period_from, period_to=period_to, now=now,
    )
    own_missed_ratio = (
        attendance["missed"] / attendance["planned"] if attendance["planned"] else None
    )
    # tsk-1578: страж малой собственной выборки — при <3 прошедших занятиях
    # доля пропусков почти бинарна, терциль по ней ложен.
    attendance["missed_level"] = _tercile_level(
        own_missed_ratio, list(missed_peer_ratios.values()),
        higher_is_better=False, cohort_size=len(global_peer_ids), min_cohort=min_cohort,
        own_sample=attendance["attended"] + attendance["missed"],
    )

    # tsk-741: выполнение ДЗ — показатель того же уровня, что посещаемость и
    # активность между занятиями, и меряется ТОЙ ЖЕ шкалой терцилей по когорте
    # (`_tercile_level`). Своя шкала здесь была бы третьей в одном экране, и
    # «высокий» в ней значил бы не то же, что «высокий» рядом.
    homework_status = (await homework_service.status_for_students(
        db, student_ids=[student_id], now=now,
    )).get(student_id)
    homework_peer_ratios = await homework_service.completion_ratio_for_students(
        db, student_ids=global_peer_ids, period_from=period_from, period_to=period_to,
    )
    # tsk-971: числа за период — той же выборкой, что и доля: «сделано M из
    # N» и «X%» на одном экране обязаны сходиться.
    own_homework_period = (await homework_service.completion_for_students(
        db, student_ids=[student_id], period_from=period_from, period_to=period_to,
    )).get(student_id)
    own_homework_ratio = (
        own_homework_period["done"] / own_homework_period["total"]
        if own_homework_period else None
    )
    homework_level = _tercile_level(
        own_homework_ratio, list(homework_peer_ratios.values()),
        higher_is_better=True, cohort_size=len(global_peer_ids), min_cohort=min_cohort,
        # tsk-1578: собственная выборка — сколько пунктов выдали за период.
        own_sample=(own_homework_period or {}).get("total"),
    )

    activity_peer_values = await _bulk_between_lessons_activity(
        db, peer_ids=global_peer_ids, period_from=period_from, period_to=period_to,
    )
    own_activity = between_lessons["tasks_completed"] + between_lessons["theory_completed"]
    between_lessons_activity_level = _tercile_level(
        own_activity, list(activity_peer_values.values()),
        higher_is_better=True, cohort_size=len(global_peer_ids), min_cohort=min_cohort,
        # tsk-1578: тот же страж периода, что у посещаемости: активность «между
        # занятиями» при <3 занятиях — слишком короткая полоса для сравнения.
        own_sample=attendance["attended"] + attendance["missed"],
    )

    # tsk-1578: динамика периода — те же метрики за предыдущий равный по
    # длине отрезок (окно сдвинуто на свою длину назад от period_from).
    # Родитель видит не только «как сейчас», но и тренд: «посещаемость
    # выросла на 8 п.п. к прошлому месяцу». Определения current/previous
    # совпадают, иначе дельта на экране сравнивала бы разное.
    length = period_to - period_from
    prev_to = period_from - timedelta(microseconds=1)
    prev_from = prev_to - length
    prev_attendance = await _load_attendance(
        db, student_id=student_id, period_from=prev_from, period_to=prev_to,
        now=now, include_norm_diagnostics=False,
    )
    prev_period_total = await load_homework_window(
        db, student_id=student_id, window_from=prev_from, window_to=prev_to,
    )
    prev_homework_period = (await homework_service.completion_for_students(
        db, student_ids=[student_id], period_from=prev_from, period_to=prev_to,
    )).get(student_id)

    def _rate(num: Optional[float], den: Optional[float]) -> Optional[float]:
        if not den:
            return None
        return round(num / den, 4)

    dynamics = {
        "attendance_rate": {
            "current": _rate(attendance["attended"], attendance["planned"]),
            "previous": _rate(prev_attendance["attended"], prev_attendance["planned"]),
        },
        "first_try_rate": {
            "current": _rate(period_total["first_try"], period_total["tasks_completed"]),
            "previous": _rate(prev_period_total["first_try"], prev_period_total["tasks_completed"]),
        },
        "homework_completion_rate": {
            "current": _rate(
                (own_homework_period or {}).get("done"),
                (own_homework_period or {}).get("total"),
            ),
            "previous": _rate(
                (prev_homework_period or {}).get("done"),
                (prev_homework_period or {}).get("total"),
            ),
        },
    }

    # tsk-1578: вердикт темпа — падает/стабильно/ускоряется. Те же пороги,
    # что у дашборда методиста (`_pace_verdict`): одна шкала вердикта на
    # оба экрана, иначе методист и родитель увидели бы разное про темп.
    weeks = length.total_seconds() / (7 * 24 * 3600)
    solved_per_week = (
        round(period_total["tasks_completed"] / weeks, 2) if weeks > 0 else None
    )
    prev_solved_per_week = (
        round(prev_period_total["tasks_completed"] / weeks, 2) if weeks > 0 else None
    )
    pace_verdict = _pace_verdict(solved_per_week, prev_solved_per_week)

    # tsk-815: успевает ли ребёнок к экзамену. Единственный блок дашборда,
    # смотрящий ВПЕРЁД: остальные отвечают «что было за период». Считается тем
    # же сервисом, что и норма домашней работы, — иначе у преподавателя и у
    # родителя появились бы два разных ответа на один вопрос.
    # tsk-921/tsk-991: подсчёт корневых курсов программы вынесен в
    # `_program_root_ids` — тот же вопрос «какой прогноз один» встаёт и у
    # ученического среза progress-detail, второй копией эту логику заводить
    # нельзя (см. docstring функции).
    program_block, program_root_ids = await _program_root_ids(
        db, student_id=student_id, now=now,
    )
    # tsk-921: служебные курсы (tsk-877) — как в сводке преподавателя (tsk-893):
    # клиент показывает их одной строкой, без «сейчас» и прогноза.
    service_course_ids: set[int] = {
        int(row[0])
        for row in (
            await db.execute(
                text(f"WITH RECURSIVE {SERVICE_COURSES_CTE} SELECT id FROM service_courses")
            )
        ).all()
    }

    courses: list[dict[str, Any]] = []
    for course in accessible:
        course_id = course["course_id"]
        data = await manual_progress_service.get_student_progress(
            db, student_id=student_id, course_id=course_id,
        )
        # tsk-918: прощённое (правило tsk-692) — не в счёт, как в сводке
        # (tsk-907) и в кабинете ученика; иначе родитель видел бы 96% там, где
        # курс пройден целиком.
        graced = await compute_graced_items(db, student_id, course_id)
        items = [
            i
            for i in data["items"]
            if not (
                (i["item_type"] == "task" and int(i["item_id"]) in graced.tasks)
                or (
                    i["item_type"] == "material"
                    and int(i["item_id"]) in graced.materials
                )
            )
        ]
        countable = [i for i in items if i["item_type"] != "course"]
        anchor = await course_position.anchor_for(db, student_id=student_id, items=items)
        pos = course_position.position(items, course_id=course_id, anchor=anchor)
        percent = pos.percent_complete
        total = len(countable)

        # tsk-504: когорта per-course (метрика однозначно привязана к
        # course_id) — активные ученики ИМЕННО этого курса.
        course_peer_ids = await _active_course_peers(
            db, course_ids=[course_id], exclude_student_id=student_id,
        )
        task_ids = [i["item_id"] for i in countable if i["item_type"] == "task"]
        material_ids = [i["item_id"] for i in countable if i["item_type"] == "material"]
        percent_peer_values = await _bulk_percent_complete(
            db, peer_ids=course_peer_ids, task_ids=task_ids, material_ids=material_ids,
        )
        pace_level = _tercile_level(
            float(percent) if total else None, list(percent_peer_values.values()),
            higher_is_better=True, cohort_size=len(course_peer_ids), min_cohort=min_cohort,
        )

        forecast_date, is_completed = await _load_course_pace_and_forecast(
            db,
            student_id=student_id,
            course_id=course_id,
            items=items,
            now=now,
            pace_weeks=settings.student_forecast_pace_weeks,
            # tsk-867: таблица весов снимается ОДИН раз на дашборд. Внутри неё
            # LATERAL по всем сдачам окна: снимать её на каждый курс ученика
            # значило бы считать телеметрию по пять-десять раз за один экран.
            effort_table=effort_table,
        )

        courses.append({
            "course_id": course_id,
            "title": course["title"],
            "percent_complete": percent,
            "pace_level": pace_level,
            "current_section_title": pos.current_section_title,
            "current_item_title": pos.current_item_title,
            "behind_count": pos.behind_count,
            "behind_section_title": pos.behind_section_title,
            "behind_item_title": pos.behind_item_title,
            "forecast_completion_date": (
                program_block["forecast_date"]
                if course_id in program_root_ids and not is_completed
                else forecast_date
            ),
            "is_completed": is_completed,
            "is_service": course_id in service_course_ids,
        })

    # tsk-1578: «место среди учеников» — ранг/персентиль/медиана/среднее
    # группы по когорте. Тот же расчёт, что у детальной сводки методиста
    # (tsk-1571): один период — один ранг у всех зрителей. Внутрь общего
    # ответа, а не отдельным эндпоинтом: гостевая ссылка `/p/{token}` ходит
    # без сессии и отдельный гейтированный эндпоинт ей недоступен. Только
    # агрегаты — чужие имена и значения наружу не отдаются (решение
    # оператора 01.12). Период конвертируем в МСК-даты — как в tsk-1571.
    _msk = timezone(timedelta(hours=3))
    cohort = await methodist_students_dashboard_service.get_students_dashboard(
        db,
        from_date=period_from.astimezone(_msk).date().isoformat(),
        to_date=period_to.astimezone(_msk).date().isoformat(),
    )
    ranks = methodist_students_dashboard_service.compute_ranks(
        cohort["students"], cohort["group_average"], student_id,
    )

    return {
        "student_id": student_id,
        "period_from": period_from,
        "period_to": period_to,
        "courses": courses,
        "period_total": {
            "tasks_completed": period_total["tasks_completed"],
            "theory_completed": period_total["theory_completed"],
            "first_try": period_total["first_try"],
            "help_requested_count": period_total["help_requested"],
        },
        "in_class_hours": {
            "tasks_completed": in_class_hours["tasks_completed"],
            "theory_completed": in_class_hours["theory_completed"],
            "first_try": in_class_hours["first_try"],
            "help_requested_count": in_class_hours["help_requested"],
        },
        "between_lessons": {
            "tasks_completed": between_lessons["tasks_completed"],
            "theory_completed": between_lessons["theory_completed"],
            "first_try": between_lessons["first_try"],
            "help_requested_count": between_lessons["help_requested"],
        },
        "attendance": attendance,
        "between_lessons_activity_level": between_lessons_activity_level,
        # tsk-1578: динамика периода и вердикт темпа (см. выше).
        "dynamics": dynamics,
        "pace": {
            "solved_per_week": solved_per_week,
            "solved_per_week_previous": prev_solved_per_week,
            "verdict": pace_verdict,
        },
        # tsk-1578: «место среди учеников» (см. расчёт выше).
        "ranks": ranks,
        # tsk-741: домашняя работа — план рядом с фактом. `assigned_*` пустые,
        # если ученику ничего не задавали; `completion_ratio` пуста, если за
        # период выдач не было. Ноль в этих полях означал бы «не сделал», а это
        # другое утверждение.
        "homework": {
            "assigned_total": (homework_status or {}).get("assigned_total"),
            "assigned_done": (homework_status or {}).get("assigned_done"),
            "assigned_extra_total": (homework_status or {}).get("assigned_extra_total"),
            "assigned_extra_done": (homework_status or {}).get("assigned_extra_done"),
            "assigned_orphaned_done": (homework_status or {}).get("assigned_orphaned_done"),
            "assigned_on_lesson": (homework_status or {}).get("assigned_on_lesson"),
            "due_at": (homework_status or {}).get("due_at"),
            "is_overdue": (homework_status or {}).get("is_overdue"),
            "completion_ratio": (
                round(own_homework_ratio, 2) if own_homework_ratio is not None else None
            ),
            "level": homework_level,
            "period_assignments": (own_homework_period or {}).get("assignments"),
            "period_total": (own_homework_period or {}).get("total"),
            "period_done": (own_homework_period or {}).get("done"),
            "period_on_lesson": (own_homework_period or {}).get("on_lesson"),
        },
        "program": program_block,
        # tsk-032: серия активных недель между занятиями. Считается тем же
        # определением события, что и `between_lessons` выше (общий код —
        # `retention_service`), поэтому число и серия не могут разойтись.
        "retention": await retention_service.get_retention_summary(
            db, student_id=student_id,
        ),
    }


__all__ = ["get_course_progress_detail", "get_student_dashboard"]
