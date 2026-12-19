"""Напоминание ученикам без привязанного мессенджера (tsk-1637).

**Боль.** Методист не может написать ученику, который не подключил TG/VK:
«не пришёл — мессенджер не подключён», повторяется еженедельно. Email не
используем (решение оператора).

**Что делает.** Раз в сутки находит активных учеников без единого канала
связи (`users.tg_id` пуст, нет `identity_link` kind='tg'/'vk', нет активной
строки `messenger_link`) и кладёт им ОДНО личное сообщение в чат LMS
(`messages`, sender_id=NULL — системный аккаунт, source_system='system').
После подключения мессенджера в профиле (`/me` → Настройки → Telegram/VK)
ученик выпадает из выборки сам.

**Защита от спама.** Не чаще раза в 7 дней на ученика: в выборке
`NOT EXISTS` по `messages` с тем же `message_type` за окно. Отдельной
таблицы/поля last-sent не заводим: таблица `messages` и есть журнал
отправки, дублирующее хранилище разошлось бы с фактом.

**Пометка методисту.** Готового badge-поля в карточке ученика нет —
бэйдж в расписании/карточке это отдельный фронт-объём (SPW). Поэтому
бэкенд даёт запросный эндпоинт `GET /methodist/students-without-messenger`
(`app/api/v1/methodist_messenger.py`): методист смотрит список по запросу,
фронт — отдельной задачей.

**Кого не трогаем.** Тестовые учётки и выпускники (коды тарифов test/demo/alumni),
слитые и заблокированные. Активный ученик — тот, у кого есть ДЕЙСТВУЮЩАЯ
платная подписка (`student_subscription.ends_on IS NULL`, код плана не
test/demo/alumni): чтение 2026-12-19 на прод-БД — из 50 учеников без
мессенджера платная подписка есть у 25, остальные без подписки — пустые
тестовые аккаунты, писать им нечего. Тот же критерий платной подписки,
что у суточного пересчёта начислений (charge_cron) — `NOT EXISTS`
негативных кодов, а не «есть какая-нибудь подписка».
"""

from __future__ import annotations

import logging
from typing import Any, List, Optional, Tuple

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cron_registry import register_interval_job
from app.db.session import async_session_factory
from app.services.learning_gap_signals_service import _NON_COUNTED_PLAN_CODES
from app.services.messages_service import MessagesService

logger = logging.getLogger(__name__)

#: ascii "MCRM" (Messenger Connect ReMinder) — не пересекается с соседними
#: ключами: RNGN 0x524E474E, PREF 0x50524546, RTNA 0x52544E41, CHRG 0x43485247.
_LOCK_KEY = 0x4D43524D

#: Тип сообщения в `messages`: и журнал отправки, и фильтр «не чаще раза в
#: 7 дней». Отдельный, чтобы не смешиваться с перепиской и прочими системными
#: сообщениями.
MESSAGE_TYPE = "messenger_connect_reminder"

_TICK_INTERVAL_HOURS = 24
#: Первый проход вскоре после старта, а не через сутки (тот же приём, что у
#: соседних кронов, — см. tsk-939/940).
_STARTUP_DELAY_MIN = 10

#: Окно повтора напоминания на ученика, дней (решение оператора: раз в 7 дней).
RESEND_INTERVAL_DAYS = 7

_BODY = (
    "Подключите уведомления, чтобы преподаватель мог связаться с вами, "
    "а напоминания приходили вовремя: в кабинете откройте "
    "«Настройки → Telegram/VK» и привяжите мессенджер. Это займёт пару минут."
)

#: Активные ученики без единого канала связи. Троттлинг — отдельным
#: условием, чтобы тот же SQL без него переиспользовал эндпоинт методиста
#: (там нужен полный список, а не «кому пора сегодня»). Подписка — отдельным
#: AND, чтобы её можно было выключить одним флагом (`include_unpaid`).
_WITHOUT_MESSENGER_SQL = """
SELECT u.id, u.full_name, u.email
FROM users u
JOIN user_roles ur ON ur.user_id = u.id
JOIN roles r ON r.id = ur.role_id AND r.name = 'student'
WHERE u.is_active
  AND u.merged_into_user_id IS NULL
  AND u.blocked_at IS NULL
  AND {paid_plan}
  AND u.tg_id IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM identity_link il
      WHERE il.user_id = u.id AND il.kind IN ('tg', 'vk')
  )
  AND NOT EXISTS (
      SELECT 1 FROM messenger_link ml
      WHERE ml.user_id = u.id AND ml.disabled_at IS NULL
  )
  {throttle}
ORDER BY u.id
"""

#: У ученика есть действующая платная подписка. Коды не-платных тарифов —
#: общий источник импортом, тот же, что у `real_student_plan_filter`
#: (tsk-891), а не вторая копия списка.
_PAID_PLAN_SQL = """EXISTS (
    SELECT 1 FROM student_subscription ss
    JOIN subscription_plan sp ON sp.id = ss.plan_id
    WHERE ss.student_id = u.id
      AND ss.ends_on IS NULL
      AND sp.code NOT IN ({non_counted_codes})
)""".format(
    non_counted_codes=", ".join(
        f"'{c}'" for c in _NON_COUNTED_PLAN_CODES
    )
)


def _plan_clause(*, include_unpaid: bool) -> str:
    """Условие по подписке: платная действующая, либо нет условия совсем."""
    return "true" if include_unpaid else _PAID_PLAN_SQL


async def list_students_without_messenger(
    db: AsyncSession, *, include_unpaid: bool = False
) -> List[Tuple[int, Optional[str], Optional[str]]]:
    """(id, full_name, email) учеников без привязанного мессенджера.

    По умолчанию — только с действующей платной подпиской (крон и штатный
    просмотр методиста); `include_unpaid=True` — полный список для разбора
    методистом/админом (пустые аккаунты без подписки включая).
    """
    sql = _WITHOUT_MESSENGER_SQL.format(
        paid_plan=_plan_clause(include_unpaid=include_unpaid),
        throttle="",
    )
    rows = (await db.execute(text(sql))).fetchall()
    return [(int(r[0]), r[1], r[2]) for r in rows]


async def list_due_reminders(
    db: AsyncSession, *, days: int = RESEND_INTERVAL_DAYS
) -> List[int]:
    """ID учеников, которым пора напомнить (мессенджера нет и окно 7 дней вышло).

    Крон всегда смотрит только учеников с действующей платной подпиской.
    """
    throttle = (
        "AND NOT EXISTS ("
        " SELECT 1 FROM messages m"
        " WHERE m.recipient_id = u.id AND m.message_type = :kind"
        "   AND m.sent_at > now() - make_interval(days => :days)"
        ")"
    )
    sql = _WITHOUT_MESSENGER_SQL.format(
        paid_plan=_plan_clause(include_unpaid=False),
        throttle=throttle,
    )
    rows = (await db.execute(text(sql), {"days": days, "kind": MESSAGE_TYPE})).fetchall()
    return [int(r[0]) for r in rows]


async def enqueue_reminders(
    db: AsyncSession,
    *,
    days: int = RESEND_INTERVAL_DAYS,
    dry_run: bool = False,
    limit: Optional[int] = None,
) -> dict[str, Any]:
    """Положить напоминание каждому ученику без мессенджера, кому пора.

    :param days: окно повтора напоминания на ученика, дней.
    :param dry_run: только посчитать, ничего не записывая.
    :param limit: страховка от ошибки в условии: разосланное живым людям не
        отменить.
    :returns: сводка прохода.
    """
    due = await list_due_reminders(db, days=days)
    targets = due if limit is None else due[:limit]
    if not dry_run:
        service = MessagesService()
        for student_id in targets:
            # sender_id=None — системный аккаунт; дубли на почту/мессенджеры
            # в send_message при sender_id=None не ставятся (системные
            # сообщения не дублируются — тот же контракт, что у store_inbound).
            await service.send_message(
                db,
                message_type=MESSAGE_TYPE,
                content={"text": _BODY},
                recipient_id=student_id,
                sender_id=None,
                source_system="system",
            )
    logger.info(
        "tsk-1637: учеников без мессенджера (кому пора) %s, напоминаний "
        "положено %s%s",
        len(due), len(targets), " (пробный прогон)" if dry_run else "",
    )
    return {"due_total": len(due), "queued": len(targets), "students": targets}


async def reminder_tick() -> dict[str, Any]:
    """Один автоматический проход под advisory-lock (несколько worker'ов)."""
    async with async_session_factory() as db:
        got = await db.execute(
            text("SELECT pg_try_advisory_xact_lock(:k) AS locked"),
            {"k": _LOCK_KEY},
        )
        if not bool(got.scalar()):
            logger.debug("tsk-1637: проход уже идёт в другом worker'е")
            return {"skipped": True}
        return await enqueue_reminders(db, days=RESEND_INTERVAL_DAYS)


async def _safe_tick() -> None:
    """Обёртка для планировщика: упавший проход оставляет след и не роняет остальные."""
    try:
        await reminder_tick()
    except Exception:
        logger.exception(
            "tsk-1637: проход напоминаний о подключении мессенджера упал — "
            "за этот раз никому не написано"
        )


_scheduler: Optional[AsyncIOScheduler] = None


def start_scheduler() -> Optional[AsyncIOScheduler]:
    """Поднять суточный проход напоминаний."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        return _scheduler

    scheduler = AsyncIOScheduler(timezone="UTC")
    register_interval_job(
        scheduler,
        _safe_tick,
        job_id="tsk1637_messenger_connect_reminder_tick",
        startup_delay_min=_STARTUP_DELAY_MIN,
        hours=_TICK_INTERVAL_HOURS,
    )
    scheduler.start()
    _scheduler = scheduler
    logger.info(
        "tsk-1637: планировщик напоминаний о подключении мессенджера поднят, "
        "интервал %s ч",
        _TICK_INTERVAL_HOURS,
    )
    return scheduler


def stop_scheduler() -> None:
    """Остановить проход при остановке приложения."""
    global _scheduler
    if _scheduler is not None and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None
