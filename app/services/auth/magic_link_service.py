"""Сервис одноразовых email magic-link.

Phase Y-1.5: добавлено auto-create user при verify (см. ADR-0021).
Race-safety: вставка user идёт в SAVEPOINT (db.begin_nested) — IntegrityError
на partial unique index откатывает только nested-транзакцию, не основную,
поэтому magic_link.consumed_at сохраняется.
"""
import hashlib
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.magic_link import MagicLink
from app.models.users import Users
from app.services.audit_service import log_event
from app.services.email_transport import email_configured, send_html_email
from app.services.auth import identity_link_service
from app.services.auth.exceptions import IdentityConflictError

logger = logging.getLogger(__name__)

_TOKEN_BYTES = 32
_TTL_MINUTES = 15
ADMIN_ISSUED_TTL_HOURS = 24  # tsk-930: публичная — endpoint ссылается на неё в audit-деталях


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hash_token(raw: bytes) -> bytes:
    return hashlib.sha256(raw).digest()


async def create_magic_link(
    db: AsyncSession,
    email: str,
    pd_consent_id: Optional[int] = None,
) -> str:
    """Создать одноразовый токен и сохранить hash; вернуть raw hex-токен.

    `pd_consent_id` — согласие на обработку ПДн, данное при запросе ссылки на
    новый адрес (tsk-1335): на verify ему проставится созданный пользователь.
    """
    raw = os.urandom(_TOKEN_BYTES)
    token_hash = _hash_token(raw)
    link = MagicLink(
        email=email,
        token_hash=token_hash,
        expires_at=_now() + timedelta(minutes=_TTL_MINUTES),
        pd_consent_id=pd_consent_id,
    )
    db.add(link)
    await db.flush()
    return raw.hex()


async def create_magic_link_for_user(
    db: AsyncSession,
    user_id: int,
    issued_by_user_id: int | None,
    ttl_hours: int = ADMIN_ISSUED_TTL_HOURS,
) -> tuple["MagicLink", str]:
    """Admin-выдача (tsk-930): токен напрямую на `user_id`, без email.

    В отличие от `create_magic_link` (по email, TTL=15 мин — не трогается
    этим путём), verify резолвит пользователя НАПРЯМУЮ по `user_id`, минуя
    email/identity_link — ровно случай ученика без привязанной почты и ВК.
    TTL длиннее (по умолчанию 24 ч): передача ссылки «в лс» не мгновенна.
    Возвращает (строка БД, СЫРОЙ hex-токен) — токен виден вызывающему один раз.

    `issued_by_user_id=None` — выдача сервисным X-API-Key (tsk-1651): у
    сервисного токена нет users.id, колонка nullable.
    """
    raw = os.urandom(_TOKEN_BYTES)
    link = MagicLink(
        email=None,
        user_id=user_id,
        issued_by_user_id=issued_by_user_id,
        token_hash=_hash_token(raw),
        expires_at=_now() + timedelta(hours=ttl_hours),
    )
    db.add(link)
    await db.flush()
    return link, raw.hex()


async def is_known_recipient(db: AsyncSession, email: str) -> bool:
    """Есть ли на платформе аккаунт с этим адресом (tsk-755).

    Считается известным и полноценный вход по почте (`identity_link kind='email'`),
    и адрес, стоящий только в карточке ученика (`users.email`) — по нему
    `verify` попадёт в существующий аккаунт, а не заведёт новый.

    Наружу этот признак НЕ отдаётся: ответ на запрос ссылки остаётся одинаковым
    для любого адреса, иначе по форме входа можно было бы перебором узнать, кто
    у нас учится. Признак нужен для журнала — чтобы оператор видел попытки
    входа на адреса, которых ни у кого нет (живой случай 01.09.2026: ученик
    неделю не мог войти из-за опечатки в своём же адресе).
    """
    normalized = email.lower()
    if await identity_link_service.find_identity(db, "email", normalized) is not None:
        return True
    orphan = (await db.execute(
        select(Users.id).where(func.lower(Users.email) == normalized)
    )).first()
    return orphan is not None


async def send_magic_link_email(
    token: str,
    email: str,
    settings: Settings,
    link_mode: bool = False,
) -> None:
    """Отправить magic-link транспортом из EMAIL_BACKEND (smtp/resend).

    `link_mode=True` (Phase Y-3): добавляет query-параметр `link_mode=1` в callback URL —
    SPW использует его, чтобы переключить страницу /auth/magic-link/consume в режим
    привязки email к существующему аккаунту вместо логина.
    """
    suffix = "&link_mode=1" if link_mode else ""
    link_url = f"{settings.public_base_url}/auth/magic-link/consume?token={token}{suffix}"

    if not email_configured(settings):
        # Dev-fallback: транспорт не настроен — логируем готовую ссылку,
        # оператор видит её в LMS stdout и переходит вручную.
        logger.warning(
            "Почтовый транспорт не настроен — письмо не отправлено. DEV magic-link для %s: %s",
            email, link_url,
        )
        return

    await send_html_email(
        settings,
        email,
        "Вход на платформу",
        f"<p>Для входа перейдите по ссылке (действительна {_TTL_MINUTES} мин):</p>"
        f'<p><a href="{link_url}">{link_url}</a></p>',
    )


async def consume_magic_link(
    db: AsyncSession,
    token: str,
) -> "MagicLink | None":
    """
    Найти и погасить magic_link по raw hex-токену.
    Возвращает MagicLink если валиден, None если не найден или истёк или уже использован.
    """
    try:
        raw = bytes.fromhex(token)
    except ValueError:
        return None
    token_hash = _hash_token(raw)
    result = await db.execute(
        select(MagicLink).where(
            MagicLink.token_hash == token_hash,
            MagicLink.consumed_at.is_(None),
            MagicLink.expires_at > _now(),
        )
    )
    link = result.scalar_one_or_none()
    if link is None:
        return None
    link.consumed_at = _now()
    await db.flush()
    return link


async def peek_magic_link(
    db: AsyncSession,
    token: str,
) -> "MagicLink | None":
    """Phase Y-3: проверить magic_link БЕЗ consume.

    Используется в /auth/magic-link/verify {link_mode=True} — подтверждает
    владение email, но не помечает токен использованным; consume произойдёт
    в /me/identity/email/link при фактической привязке identity.

    Возвращает MagicLink если валиден (не consumed, не expired), иначе None.
    """
    try:
        raw = bytes.fromhex(token)
    except ValueError:
        return None
    token_hash = _hash_token(raw)
    result = await db.execute(
        select(MagicLink).where(
            MagicLink.token_hash == token_hash,
            MagicLink.consumed_at.is_(None),
            MagicLink.expires_at > _now(),
        )
    )
    return result.scalar_one_or_none()


def mask_email(email: str) -> str:
    """Маскировать email для audit_event details: первые 3 + *** + домен.

    Публичная утилита слоя auth: тем же видом почта пишется в журнал из
    vk_oauth_service (tsk-755), чтобы записи о входе выглядели одинаково.
    """
    if "@" not in email:
        return email[:3] + "***"
    local, domain = email.split("@", 1)
    return local[:3] + "***@" + domain


async def get_or_create_user_by_email(
    db: AsyncSession,
    email: str,
    ip: str | None,
    user_agent: str | None,
) -> tuple[Users, bool]:
    """Найти пользователя по email-identity или создать нового атомарно.

    Email уже должен быть нормализован (lowercase) до вызова.
    Race-safe: INSERT users + identity_link выполняется в SAVEPOINT через
    db.begin_nested(). При IntegrityError (concurrent partial unique violation)
    откатывается только nested savepoint — magic_link.consumed_at в основной
    транзакции сохраняется. Возвращает (user, created_flag).
    """
    user = await identity_link_service.get_user_by_identity(db, "email", email)
    if user is not None:
        return user, False

    # Осиротевшая почта: users.email заполнен (сотрудник вписал её в карточку
    # через PATCH /users/{id} или импорт), а identity_link kind='email' нет.
    # Раньше здесь был 409 (ADR-0021 §2), и ученик, заведённый через ВК без
    # почты, не мог войти по ссылке (tsk-1258). Теперь привязываем: переход по
    # ссылке из письма доказывает владение ящиком, а адрес в карточку поставил
    # сотрудник. Та же логика уже действует при входе через ВК (tsk-755,
    # match_source="users_email_orphan"). Каждая такая привязка — в журнал.
    orphan = (await db.execute(
        select(Users).where(func.lower(Users.email) == email.lower())
    )).scalar_one_or_none()
    if orphan is not None:
        # link_existing_user: INSERT в savepoint и разбор гонки двух переходов.
        await identity_link_service.link_existing_user(db, orphan.id, "email", email)
        await log_event(
            db,
            "auth.magic_link.orphan_linked",
            user_id=orphan.id,
            ip=ip,
            user_agent=user_agent,
            details={"identity_kind": "email", "value_masked": mask_email(email)},
        )
        logger.info(
            "auth.magic_link.orphan_linked user_id=%d email=%s", orphan.id, mask_email(email)
        )
        return orphan, False

    new_user = Users(email=email, password_hash=None, full_name=None, tg_id=None)
    try:
        async with db.begin_nested():
            db.add(new_user)
            await db.flush()
            await identity_link_service.upsert_identity(db, new_user.id, "email", email)
            # Y-4 pre-S5: auto-assign student role в той же savepoint-транзакции
            # с user INSERT. На IntegrityError откатимся целиком (включая user)
            # — никакого partial-state.
            from app.services.auth.role_assign_service import ensure_student_role
            await ensure_student_role(
                db, new_user.id, channel="magic_link", origin="auto_registration"
            )
    except IntegrityError:
        existing = await identity_link_service.get_user_by_identity(db, "email", email)
        if existing is None:
            raise
        logger.info("magic_link verify: race resolved, reusing existing user_id=%d", existing.id)
        return existing, False

    await log_event(
        db,
        "user.registered.via_magic_link",
        user_id=new_user.id,
        ip=ip,
        user_agent=user_agent,
        details={"identity_kind": "email", "value_masked": mask_email(email)},
    )
    # tsk-1338: маркетологам — уведомление о новой регистрации (сбой не ломает вход).
    from app.services.registration_notify_service import notify_marketers_new_user
    await notify_marketers_new_user(db, new_user.id, "magic_link")
    logger.info("user.registered.via_magic_link user_id=%d", new_user.id)
    return new_user, True
