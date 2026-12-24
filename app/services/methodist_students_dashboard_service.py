"""tsk-1516: дашборд методиста по ученикам — посещаемость, трудности, скорость,
дисциплина ДЗ за месяц/год/произвольный период.

Формулы зафиксированы в задаче tsk-1516 (Root). Источники read-only:
``lesson_occurrence_participant`` (посещаемость), ``help_requests`` +
``learning_events.event_type='hint_open'`` + ``task_results`` (трудности,
скорость), ``learning_time_session`` (время на задание), ``homework_assignment`` /
``homework_item`` (дисциплина ДЗ). Просмотр подсказок учеником фиксируется НЕ в
``task_hint_drafts`` (это черновики методиста), а в ``learning_events``
(событие ``hint_open`` — тот же источник, что в ``task_results_service``).

Отклонения: к прошлому периоду той же длительности и к среднему по группе
(группа = ученики с любой активностью за текущий период).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import statistics
from typing import Any, Optional
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import attendance_service, charge_service

MSK = ZoneInfo("Europe/Moscow")

# Вердикт темпа: пороги относительно прошлого периода.
_PACE_FALLING = 0.8
_PACE_ACCELERATING = 1.2


def _msk_bounds(
    from_date: str, to_date: str,
) -> tuple[datetime, datetime, datetime, datetime]:
    """[from, to] по МСК (to включительно) → UTC-границы текущего и прошлого
    периода той же длительности."""
    d_from = datetime.strptime(from_date, "%Y-%m-%d").date()
    d_to = datetime.strptime(to_date, "%Y-%m-%d").date()
    if d_to < d_from:
        raise ValueError("to must be >= from")
    days = (d_to - d_from).days + 1
    if days > 366:
        raise ValueError("period must be at most 366 days")
    cur_from = datetime.combine(d_from, datetime.min.time(), tzinfo=MSK)
    cur_to = datetime.combine(d_to, datetime.min.time(), tzinfo=MSK) + timedelta(days=1)
    prev_to = cur_from
    prev_from = cur_from - timedelta(days=days)
    return cur_from, cur_to, prev_from, prev_to


# Формула посещаемости (tsk-1586) — НОРМАТИВНАЯ, та же, что у доната ученика
# (student_dashboard_service._load_attendance, tsk-556/916): «должен был
# посетить N, посетил M». Знаменатель — ВСЕ заведённые занятия периода, кроме
# 'rescheduled'/'on_break' (перенос заменён другой строкой и посчитается там,
# куда переехал); числитель — прошедшие занятия с явкой ('confirmed'/
# 'completed') ПЛЮС погашенные пропуски tsk-916 (работал в окне своего/чужого
# часа, переехал в другой слот) по общему правилу attendance_service.weekly —
# ОДНИМ батч-запросом на всю когорту, не N запросов. Статусная модель
# tsk-1533 давала расхождение с донатом (у Четверенко 11% в списке при 6/9=67%
# в донате): погашенный no_show и переносы она считала пропусками.
_ATTENDED_STATUSES = ("confirmed", "completed")
_NOT_COUNTED_STATUSES = ("rescheduled", "on_break")

_ATTENDANCE_COUNTS_SQL = text("""
    SELECT p.student_id,
           COUNT(*) FILTER (WHERE o.scheduled_at <= :elapsed_to) AS elapsed,
           COUNT(*) FILTER (WHERE o.scheduled_at <= :elapsed_to
                              AND p.status IN ('confirmed', 'completed')) AS attended,
           COUNT(*) AS planned
    FROM lesson_occurrence_participant p
    JOIN lesson_occurrence o ON o.id = p.occurrence_id
    WHERE o.scheduled_at >= :from_ts AND o.scheduled_at < :to_ts
      AND NOT (p.status = ANY(:not_counted))
    GROUP BY p.student_id
""")

# Горизонт генератора по когорте (для хвоста норматива за его пределами) —
# аналог student_dashboard_service._generator_horizon, но одним запросом.
_GENERATOR_HORIZON_SQL = text("""
    SELECT p.student_id, MAX(o.scheduled_at) AS last_at
    FROM lesson_occurrence_participant p
    JOIN lesson_occurrence o ON o.id = p.occurrence_id
    WHERE p.student_id = ANY(:ids)
    GROUP BY p.student_id
""")


async def _attendance_normative(
    db: AsyncSession, *, from_ts: datetime, to_ts: datetime, now: datetime,
) -> dict[int, dict[str, int]]:
    """{ученик: {planned, elapsed, attended}} — норматив tsk-556/916 по когорте.

    Зеркалит student_dashboard_service._load_attendance, но батчем:
    * базовые счётчики — одним SQL по всем ученикам периода;
    * погашенные пропуски — один батч attendance_service.weekly на когорту;
    * хвост периода за горизонтом генератора — по постоянному расписанию
      (charge_service.lesson_counts_for_period), только для учеников, чей
      горизонт раньше конца периода (на практике — единицы, обычно ноль).
    """
    period_to_incl = to_ts - timedelta(microseconds=1)
    elapsed_to = min(period_to_incl, now)
    rows = (
        await db.execute(
            _ATTENDANCE_COUNTS_SQL,
            {
                "from_ts": from_ts,
                "to_ts": to_ts,
                "elapsed_to": elapsed_to,
                "not_counted": list(_NOT_COUNTED_STATUSES),
            },
        )
    ).mappings().all()
    result = {
        int(r["student_id"]): {
            "planned": int(r["planned"] or 0),
            "elapsed": int(r["elapsed"] or 0),
            "attended": int(r["attended"] or 0),
            # tsk-1586: живая явка по отметке, ДО компенсаций tsk-916 —
            # пометка самостоятельных в списке («на живых занятиях — N»).
            "live_attended": int(r["attended"] or 0),
        }
        for r in rows
    }
    if not result:
        return result

    # tsk-916: пропуск по статусу — гипотеза; погашенный считается посещением.
    candidates = [
        sid for sid, v in result.items() if v["elapsed"] > v["attended"]
    ]
    if candidates:
        by_student = await attendance_service.weekly(
            db, student_ids=candidates, since=from_ts, until=elapsed_to,
        )
        for sid in candidates:
            by_status, unpaid = attendance_service.totals(
                by_student.get(sid, [])
            )
            paid = max(by_status - unpaid, 0)
            v = result[sid]
            v["attended"] = min(v["attended"] + paid, v["elapsed"])

    # Хвост периода за горизонтом генератора — по постоянному расписанию,
    # тем же счётом, что и деньги (как в _load_attendance).
    tails = await _schedule_tail_planned(
        db, student_ids=list(result), from_ts=from_ts, to_ts=to_ts, now=now,
    )
    for sid, n in tails.items():
        result[sid]["planned"] += n
    return result


async def _schedule_tail_planned(
    db: AsyncSession, *, student_ids: list[int],
    from_ts: datetime, to_ts: datetime, now: datetime,
) -> dict[int, int]:
    """{ученик: занятий по постоянному расписанию за хвост периода}.

    Хвост — дни за горизонтом генератора занятий (у ученика без занятий
    горизонт — «сейчас», поэтому хвост возможен только в будущие дни периода).
    Горизонт — одним батч-запросом; сам счёт хвоста
    (``charge_service.lesson_counts_for_period``) — тот же, что у денег и
    доната, и вызывается только для учеников, у которых хвост непуст.
    """
    if not student_ids:
        return {}
    period_to_incl = to_ts - timedelta(microseconds=1)
    horizons = {
        int(r["student_id"]): r["last_at"]
        for r in (
            await db.execute(
                _GENERATOR_HORIZON_SQL, {"ids": list(student_ids)},
            )
        ).mappings().all()
    }
    out: dict[int, int] = {}
    for sid in student_ids:
        last_at = horizons.get(sid)
        horizon = max(last_at, now) if last_at is not None else now
        tail_from = max(horizon.date() + timedelta(days=1), from_ts.date())
        if tail_from <= period_to_incl.date():
            counts = await charge_service.lesson_counts_for_period(
                db, student_id=sid,
                period_from=tail_from, period_to=period_to_incl.date(),
            )
            if counts.billable:
                out[sid] = counts.billable
    return out

# Последняя активность на платформе (tsk-1533) — без привязки к периоду:
# max(submitted_at решений, created_at обращений, окончание учебных сессий).
# Фильтр по списку студентов дашборда нужен, чтобы не сканировать всю историю
# трёх таблиц.
_LAST_ACTIVITY_SQL = text("""
    SELECT student_id, MAX(at) AS last_activity_at
    FROM (
        SELECT user_id AS student_id, submitted_at AS at
        FROM task_results
        WHERE user_id = ANY(:ids)
        UNION ALL
        SELECT student_id, created_at
        FROM help_requests
        WHERE student_id = ANY(:ids)
        UNION ALL
        SELECT student_id, ended_at
        FROM learning_time_session
        WHERE student_id = ANY(:ids)
          AND ended_at IS NOT NULL
          AND ended_at > started_at
    ) sources
    GROUP BY student_id
""")

_TASKS_SQL = text("""
    WITH first_correct AS (
        SELECT DISTINCT ON (r.user_id, r.task_id)
               r.user_id, r.task_id, r.count_retry
        FROM task_results r
        WHERE r.submitted_at >= :from_ts AND r.submitted_at < :to_ts
          AND r.is_correct IS TRUE
        ORDER BY r.user_id, r.task_id, r.submitted_at
    )
    SELECT user_id AS student_id,
           COUNT(*) AS solved,
           COUNT(*) FILTER (WHERE count_retry = 0) AS solved_first_try
    FROM first_correct
    GROUP BY user_id
""")

_HELP_SQL = text("""
    SELECT student_id, COUNT(*) AS help_requests
    FROM help_requests
    WHERE created_at >= :from_ts AND created_at < :to_ts
    GROUP BY student_id
""")

_HINTS_SQL = text("""
    SELECT student_id, COUNT(*) AS hint_opens
    FROM learning_events
    WHERE event_type = 'hint_open'
      AND created_at >= :from_ts AND created_at < :to_ts
    GROUP BY student_id
""")

_TIME_SQL = text("""
    SELECT student_id,
           AVG(seconds)::float AS avg_task_seconds
    FROM learning_time_session
    WHERE item_type = 'task'
      AND started_at >= :from_ts AND started_at < :to_ts
    GROUP BY student_id
""")

# tsk-1537: авто-архив недельного ДЗ отменяет назначение ровно в срок
# (cancelled_at = due_at); старый фильтр `cancelled_at IS NULL` стирал всю
# историю авто-выдач (дашборд показывал 0/0). Правило: назначение считается,
# если оно активно ИЛИ отменено не раньше срока (отмена = конец жизненного
# цикла, а не досрочная ревокация). Досрочно отменённые (перепланирование)
# не считаются. Разведка по базе: 75% cancelled — жизненный цикл, 25% —
# досрочные ревокации.
_HOMEWORK_SQL = text("""
    SELECT a.student_id,
           COUNT(i.id) AS assigned,
           COUNT(i.id) FILTER (
               WHERE EXISTS (
                     SELECT 1 FROM task_results r
                     WHERE r.user_id = a.student_id
                       AND r.task_id = i.task_id
                       AND r.is_correct IS TRUE
                       AND r.submitted_at >= a.issued_at
                       AND r.submitted_at <= a.due_at
                 )
           ) AS done_on_time
    FROM homework_assignment a
    JOIN homework_item i ON i.homework_id = a.id
                          AND i.kind = 'task'
                          AND i.tier = 'required'
    WHERE (a.cancelled_at IS NULL OR a.cancelled_at >= a.due_at)
      AND a.issued_at >= :from_ts AND a.issued_at < :to_ts
    GROUP BY a.student_id
""")


def _rate(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if den is None or den == 0:
        return None
    return round(num / den, 4)


def _pace_verdict(current: Optional[float], previous: Optional[float]) -> Optional[str]:
    if current is None or previous is None or previous == 0:
        return None
    ratio = current / previous
    if ratio < _PACE_FALLING:
        return "falling"
    if ratio > _PACE_ACCELERATING:
        return "accelerating"
    return "on_track"


async def _period_rows(db: AsyncSession, sql: Any, params: dict) -> dict[int, Any]:
    rows = (await db.execute(sql, params)).fetchall()
    return {int(r.student_id): r for r in rows}


# tsk-1535: планы, которые методист прячет галочкой «убрать выпускников и
# тариф Тест» — subscription_plan.id 1 «Test» и 9 «Выпускник».
# Исключение — АКТИВНАЯ подписка (ends_on IS NULL): ушедший из школы
# «Выпускник» с закончившейся подпиской не считается.
_EXCLUDED_PLAN_IDS = (1, 9)

_EXCLUDED_PLANS_SQL = text("""
    SELECT s.student_id
    FROM student_subscription s
    WHERE s.ends_on IS NULL
      AND s.plan_id = ANY(:plan_ids)
      AND s.student_id = ANY(:ids)
""")

# tsk-1536: «успевает ли к экзамену» — дашборд ЧИТАЕТ готовые вердикты из
# methodist_readiness_cache (пишет фоновый тик methodist_readiness_cron_service).
# Расчёт tsk-815 (~8–12 с на ученика на прод-данных) в запросе запрещён —
# два инцидента 504 (17.11). Здесь только два дешёвых SELECT: кто записан на
# программные курсы (user_courses по индексу) и сами вердикты (по PK кэша).
_PROGRAM_ENROLLMENT_SQL = text("""
    SELECT user_id AS student_id
    FROM user_courses
    WHERE user_id = ANY(:ids) AND is_active = true
      AND course_id = ANY(:program_ids)
""")

_READINESS_SQL = text("""
    SELECT student_id, kind, deadline, on_track, details, computed_at
    FROM methodist_readiness_cache
    WHERE student_id = ANY(:ids)
""")


def _pace_numbers(details: Optional[dict[str, Any]]) -> dict[str, Any]:
    """tsk-1592: величина запаса/отставания из details кэша вердикта.

    Колонке «К экзамену» мало да/нет: методист ищет самых отстающих, поэтому
    рядом с вердиктом отдаём числовой разрыв. Знак: плюс — отстаёт (план минус
    факт), минус — перевыполняет. `plan_share` — факт к плану для процента.
    Шкала та же, что у вердикта: минуты, если вес измерен, иначе штуки.
    """
    empty = {
        "deficit_minutes_per_week": None,
        "deficit_items_per_week": None,
        "plan_share": None,
    }
    if not details:
        return empty
    target_min = details.get("target_minutes_per_week")
    fact_min = details.get("fact_minutes_per_week")
    if target_min is not None and fact_min is not None:
        return {
            "deficit_minutes_per_week": round(target_min - fact_min, 1),
            "deficit_items_per_week": None,
            "plan_share": (
                round(fact_min / target_min, 4) if target_min else None
            ),
        }
    target_items = details.get("target_per_week")
    fact_items = details.get("fact_per_week")
    if target_items is not None and fact_items is not None:
        return {
            "deficit_minutes_per_week": None,
            "deficit_items_per_week": round(target_items - fact_items, 1),
            "plan_share": (
                round(fact_items / target_items, 4) if target_items else None
            ),
        }
    return empty


async def _readiness_by_student(
    db: AsyncSession, student_ids: set[int],
) -> dict[int, dict]:
    """Блок «успевает ли к экзамену»: программные ученики → вердикт из кэша.

    Возвращает только учеников, записанных на программу подготовки:
    * строка кэша есть — готовый вердикт (on_track NULL — «нет данных»);
    * строки нет — ``{"kind": None, "deadline": None, "on_track": None,
      "computed_at": None}``: расчёт ещё не дошёл до этого ученика, фронт
      показывает «нет данных (расчёт ещё не прошёл)», а не «—».
    Ученик вне программ — в словаре отсутствует, на экране «—».
    """
    from app.services import homework_volume_service

    if not student_ids:
        return {}
    oge_ids, ege_ids = homework_volume_service.program_course_ids()
    program_ids = set(oge_ids) | set(ege_ids)
    if not program_ids:
        return {}

    rows = (
        await db.execute(
            _PROGRAM_ENROLLMENT_SQL,
            {"ids": list(student_ids), "program_ids": list(program_ids)},
        )
    ).fetchall()
    on_program = {int(r.student_id) for r in rows}
    if not on_program:
        return {}

    cached = {
        int(r.student_id): {
            "kind": r.kind,
            "deadline": r.deadline.isoformat() if r.deadline else None,
            "on_track": r.on_track,
            "computed_at": (
                r.computed_at.isoformat() if r.computed_at else None
            ),
            # tsk-1592: величина отставания/запаса — из тех же details, по
            # которым кроном посчитан вердикт (своей формулы не вводим).
            **_pace_numbers(r.details),
        }
        for r in (
            await db.execute(
                _READINESS_SQL, {"ids": list(on_program)},
            )
        ).fetchall()
    }
    pending = {
        "kind": None, "deadline": None, "on_track": None, "computed_at": None,
        "deficit_minutes_per_week": None, "deficit_items_per_week": None,
        "plan_share": None,
    }
    return {sid: cached.get(sid) or pending for sid in on_program}


async def get_students_dashboard(
    db: AsyncSession, *, from_date: str, to_date: str,
    student_id: Optional[int] = None,
    exclude_graduates_test: bool = True,
    allowed_student_ids: Optional[set[int]] = None,
) -> dict[str, Any]:
    """Агрегаты по ученикам за период + прошлый период + среднее по группе.

    tsk-1588: `allowed_student_ids` — ACL-фильтр (кабинет преподавателя):
    когорта и среднее по группе считаются только по этим ученикам.
    """
    cur_from, cur_to, prev_from, prev_to = _msk_bounds(from_date, to_date)
    cur = {"from_ts": cur_from, "to_ts": cur_to}
    prev = {"from_ts": prev_from, "to_ts": prev_to}

    now = datetime.now(timezone.utc)
    att_c = await _attendance_normative(db, from_ts=cur_from, to_ts=cur_to, now=now)
    att_p = await _attendance_normative(db, from_ts=prev_from, to_ts=prev_to, now=now)
    tasks_c = await _period_rows(db, _TASKS_SQL, cur)
    tasks_p = await _period_rows(db, _TASKS_SQL, prev)
    help_c = await _period_rows(db, _HELP_SQL, cur)
    help_p = await _period_rows(db, _HELP_SQL, prev)
    hints_c = await _period_rows(db, _HINTS_SQL, cur)
    hints_p = await _period_rows(db, _HINTS_SQL, prev)
    time_c = await _period_rows(db, _TIME_SQL, cur)
    hw_c = await _period_rows(db, _HOMEWORK_SQL, cur)
    hw_p = await _period_rows(db, _HOMEWORK_SQL, prev)

    # Группа — ученики с активностью за текущий ИЛИ прошлый период: иначе
    # резко упавший «до нуля» ученик (самый важный случай для вердикта
    # falling) выпадал бы из дашборда вместе со сравнением.
    student_ids = (
        set(att_c) | set(att_p)
        | set(tasks_c) | set(tasks_p)
        | set(help_c) | set(help_p)
        | set(hints_c) | set(hints_p)
        | set(hw_c) | set(hw_p)
        | set(time_c)
    )
    if student_id is not None:
        student_ids = {sid for sid in student_ids if sid == student_id}
    # tsk-1588: ACL преподавателя — сразу после сборки когорты, чтобы и
    # среднее по группе, и исключения tsk-1535 считались по своим ученикам.
    if allowed_student_ids is not None:
        student_ids &= allowed_student_ids

    # tsk-1535: активные подписи на «Выпускник»/«Test» исключаются по
    # умолчанию; с exclude_graduates_test=False дашборд показывает всех.
    if exclude_graduates_test and student_ids:
        rows = (
            await db.execute(
                _EXCLUDED_PLANS_SQL,
                {"plan_ids": list(_EXCLUDED_PLAN_IDS), "ids": list(student_ids)},
            )
        ).fetchall()
        student_ids -= {int(r.student_id) for r in rows}

    # tsk-1586 (ревью): ученики когорты БЕЗ занятий периода (попали по задачам/
    # ДЗ) — донат всё равно считает им норматив-хвост по постоянному расписанию
    # (горизонт генератора без занятий = «сейчас», хвост — будущие дни периода).
    # Прошлый период целиком в прошлом: хвост там пуст по построению.
    missing = sorted(student_ids - set(att_c))
    for sid, n in (
        await _schedule_tail_planned(
            db, student_ids=missing, from_ts=cur_from, to_ts=cur_to, now=now,
        )
    ).items():
        att_c[sid] = {"planned": n, "elapsed": 0, "attended": 0, "live_attended": 0}

    last_activity = (
        await _period_rows(db, _LAST_ACTIVITY_SQL, {"ids": list(student_ids)})
        if student_ids
        else {}
    )

    names: dict[int, Optional[str]] = {}
    if student_ids:
        rows = (
            await db.execute(
                text("SELECT id, full_name FROM users WHERE id = ANY(:ids)"),
                {"ids": list(student_ids)},
            )
        ).fetchall()
        names = {int(r.id): r.full_name for r in rows}

    # tsk-1536: вердикты «успевает к экзамену» из материализованного кэша —
    # только чтение, расчёта в запросе нет.
    readiness = await _readiness_by_student(db, student_ids)

    weeks = max((cur_to - cur_from).total_seconds() / (7 * 86400), 1 / 7)

    def _row(sid: int) -> dict[str, Any]:
        a_c, a_p = att_c.get(sid), att_p.get(sid)
        t_c, t_p = tasks_c.get(sid), tasks_p.get(sid)
        h_c, h_p = help_c.get(sid), help_p.get(sid)
        n_c, n_p = hints_c.get(sid), hints_p.get(sid)
        tm_c = time_c.get(sid)
        w_c, w_p = hw_c.get(sid), hw_p.get(sid)

        att_rate = _rate(
            a_c["attended"] if a_c else None, a_c["planned"] if a_c else None,
        )
        att_prev = _rate(
            a_p["attended"] if a_p else None, a_p["planned"] if a_p else None,
        )
        first_try = _rate(
            t_c.solved_first_try if t_c else None, t_c.solved if t_c else None,
        )
        first_try_prev = _rate(
            t_p.solved_first_try if t_p else None, t_p.solved if t_p else None,
        )
        solved_per_week = (
            round(t_c.solved / weeks, 2) if t_c and t_c.solved else None
        )
        solved_per_week_prev = (
            round(t_p.solved / weeks, 2) if t_p and t_p.solved else None
        )
        hw_rate = _rate(
            w_c.done_on_time if w_c else None, w_c.assigned if w_c else None,
        )
        hw_rate_prev = _rate(
            w_p.done_on_time if w_p else None, w_p.assigned if w_p else None,
        )

        return {
            "student_id": sid,
            "full_name": names.get(sid),
            "last_activity_at": (
                la.last_activity_at.isoformat()
                if (la := last_activity.get(sid)) is not None
                and la.last_activity_at is not None
                else None
            ),
            "attendance": {
                "planned": int(a_c["planned"]) if a_c else 0,
                "attended": int(a_c["attended"]) if a_c else 0,
                "live_attended": int(a_c["live_attended"]) if a_c else 0,
                "rate": att_rate,
                "prev_rate": att_prev,
            },
            "difficulty": {
                "help_requests": int(h_c.help_requests) if h_c else 0,
                "help_requests_prev": int(h_p.help_requests) if h_p else 0,
                "hint_opens": int(n_c.hint_opens) if n_c else 0,
                "hint_opens_prev": int(n_p.hint_opens) if n_p else 0,
                "solved": int(t_c.solved) if t_c else 0,
                "solved_first_try": int(t_c.solved_first_try) if t_c else 0,
                "first_try_rate": first_try,
                "first_try_rate_prev": first_try_prev,
            },
            "pace": {
                "avg_task_seconds": (
                    round(tm_c.avg_task_seconds, 1) if tm_c else None
                ),
                "solved_per_week": solved_per_week,
                "solved_per_week_prev": solved_per_week_prev,
                "verdict": _pace_verdict(solved_per_week, solved_per_week_prev),
            },
            "homework": {
                "assigned": int(w_c.assigned) if w_c else 0,
                "done_on_time": int(w_c.done_on_time) if w_c else 0,
                "on_time_rate": hw_rate,
                "on_time_rate_prev": hw_rate_prev,
            },
            # tsk-1536: None — ученик вне программ подготовки («—» на экране);
            # словарь с on_track/computed_at = None — «расчёт ещё не прошёл».
            "program": readiness.get(sid),
        }

    students = [_row(sid) for sid in sorted(student_ids)]

    def _avg(key_fn: Any) -> Optional[float]:
        vals = [key_fn(s) for s in students]
        vals = [v for v in vals if v is not None]
        return round(sum(vals) / len(vals), 4) if vals else None

    group = {
        "attendance_rate": _avg(lambda s: s["attendance"]["rate"]),
        "first_try_rate": _avg(lambda s: s["difficulty"]["first_try_rate"]),
        "on_time_rate": _avg(lambda s: s["homework"]["on_time_rate"]),
        "solved_per_week": _avg(lambda s: s["pace"]["solved_per_week"]),
        "help_requests": _avg(lambda s: s["difficulty"]["help_requests"]),
        "hint_opens": _avg(lambda s: s["difficulty"]["hint_opens"]),
    }

    return {
        "from": from_date,
        "to": to_date,
        "prev_from": prev_from.astimezone(MSK).date().isoformat(),
        "prev_to": (prev_to.astimezone(MSK).date() - timedelta(days=1)).isoformat(),
        "students": students,
        "group_average": group,
    }


# tsk-1571: метрики, по которым детальный экран показывает «место среди
# учеников». Значение — accessor к строке дашборда; направление «выше лучше»
# у всех четырёх, поэтому отдельного флага нет. Помощь/подсказки сюда НЕ
# входят: это счётчики, а не доли — зависят от нагрузки и читались бы как
# «чем меньше, тем лучше».
RANK_METRICS: dict[str, Any] = {
    "attendance": lambda s: s["attendance"]["rate"],
    "first_try": lambda s: s["difficulty"]["first_try_rate"],
    "pace": lambda s: s["pace"]["solved_per_week"],
    "homework": lambda s: s["homework"]["on_time_rate"],
}

# group_average-поле для каждой метрики ранга (контекст «среднее по группе»
# рядом с медианой — то же поле, что и в шапках колонок общего дашборда).
_RANK_GROUP_KEYS: dict[str, str] = {
    "attendance": "attendance_rate",
    "first_try": "first_try_rate",
    "pace": "solved_per_week",
    "homework": "on_time_rate",
}


def compute_ranks(
    students: list[dict[str, Any]],
    group_average: dict[str, Any],
    student_id: int,
) -> dict[str, Optional[dict[str, Any]]]:
    """Ранг/персентиль/медиана ученика по когорте за период (tsk-1571).

    Когорта по метрике — только ученики с не-None значением (у беззнаменательных
    метрики «места» нет, и ставить их в хвост — искажать ранг). Ранг 1 — лучший
    (по убыванию значения); при совпадении значений — одинаковый ранг
    (конкуренция рангов). Персентиль — доля когорты, которую ученик обгоняет:
    строго худшие целиком плюс половина равных (при когорте из одного человека
    — 100, «сам с собой не соревнуется»). Медиана — по той же когорте, для
    интерпретации ранга без ПД чужих учеников (чужие значения наружу не
    отдаются вообще).

    :returns: имя метрики → блок ранга; None — у выбранного ученика метрика
        не определена или когорта по ней пуста.
    """
    target_row = next(
        (s for s in students if s["student_id"] == student_id), None,
    )
    result: dict[str, Optional[dict[str, Any]]] = {}
    for name, accessor in RANK_METRICS.items():
        values = [accessor(s) for s in students]
        values = [v for v in values if v is not None]
        target = accessor(target_row) if target_row is not None else None
        if target is None or not values:
            result[name] = None
            continue
        of = len(values)
        # Позиция по убыванию: сколько значений СТРОГО лучше + 1. Совпадения
        # дают одинаковый ранг (конкуренция рангов), для школьного дашборда
        # этого достаточно, а «плотные» ранги 1,2,2,4 путают методиста.
        rank = 1 + sum(1 for v in values if v > target)
        worse = sum(1 for v in values if v < target)
        equals = of - rank - worse + 1  # равные, включая самого ученика
        percentile = (
            round((worse + 0.5 * (equals - 1)) / (of - 1) * 100) if of > 1 else 100
        )
        result[name] = {
            "rank": rank,
            "of": of,
            "percentile": percentile,
            # tsk-1585: абсолютное значение самого ученика — то же число, из
            # которого считался ранг (accessor к его строке), новых расчётов
            # нет. Округление как у медианы, чтобы value и median читались
            # одной точностью.
            "value": round(target, 4),
            "median": round(statistics.median(values), 4),
            "group_average": group_average.get(_RANK_GROUP_KEYS[name]),
        }
    return result
