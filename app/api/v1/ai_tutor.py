"""ИИ-наставник ученика: эндпоинты (tsk-572 этап 2).

Стриминг обязателен по UX: без него ученик смотрит в пустой экран весь ответ
целиком, а p99 первого байта равен p99 полного ответа.

Деградация вместо ошибки: если модель недоступна, ученик получает не «500», а
понятную строку и предложение позвать преподавателя. Заявку при этом НЕ создаём
автоматически — решение оператора: непрошеная заявка от каждого сбоя завалила бы
преподавателя.
"""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_async_db,
    get_current_user,
    require_role,
    resolve_student_owner,
)
from app.auth.current_user import CurrentUser
from app.core.config import Settings
from app.services import entitlements_service, help_attempt_gate
from app.services.ai_tutor import session_service
from app.services.ai_tutor.answer_guard import TutorStreamGuard
from app.services.llm import TUTOR_MAX_TOKENS, Budget, LLMError, stream
from app.utils.exceptions import DomainError

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/ai-tutor", tags=["ai_tutor"])
settings = Settings()

_DEGRADED_TEXT = (
    "Наставник сейчас недоступен. Это не из-за тебя — сбой на нашей стороне. "
    "Позови преподавателя: он разберёт задание вместе с тобой."
)
_LIMIT_TEXT = (
    "Мы уже долго ходим по кругу. Дальше быстрее будет с преподавателем — "
    "напиши ему, он посмотрит задание вместе с тобой."
)


class TutorSessionRead(BaseModel):
    """Состояние разговора. Плашка о видимости — обязательное поле, не опция."""

    session_id: int
    task_id: int
    mode: str
    turns: int
    status: str
    soft_limit_reached: bool
    visibility_notice: str = Field(
        default=(
            "Этот разговор видят твой преподаватель и методист — "
            "они помогают, а не проверяют."
        ),
        description="Показывается ДО первой реплики: ученик должен знать, кто это прочитает",
    )
    messages: list[dict] = Field(default_factory=list)


class TutorAskRequest(BaseModel):
    message: Optional[str] = Field(
        None, max_length=4000,
        description="Реплика ученика. Пусто на первом обращении — наставник начинает сам.",
    )


def _resolve_student(current_user: CurrentUser, student_id: Optional[int]) -> int:
    """Кому принадлежит разговор.

    Само правило — общий страж `resolve_student_owner`: ту же оговорку про
    сервисный вызов повторяет каждая поверхность, доступная боту, и разойтись
    им нельзя. Чужой разговор с наставником особенно чувствителен: там ученик
    пишет откровенно.
    """
    return resolve_student_owner(
        current_user, student_id, subject="разговор ничей"
    )


def _enabled() -> bool:
    """Рубильник: выключенный наставник не ломает ничего остального."""
    return getattr(settings, "ai_tutor_enabled", True)


def _deny(decision) -> DomainError:
    """Отказ подписки в виде, из которого клиент соберёт предложение апгрейда.

    Текст «недоступно» без объяснения — тупик; с объяснением — шаг воронки,
    поэтому подсказка едет в теле отказа, а не теряется в коде ответа.
    """
    return DomainError(
        detail=(
            decision.upgrade_hint
            or "ИИ-наставник не входит в ваш тариф."
        ),
        status_code=403,
        payload={
            "code": "subscription_denied",
            "outcome": decision.outcome,
            "limit": decision.limit,
            "remaining": decision.remaining,
            "upgrade_hint": decision.upgrade_hint,
        },
    )


_SUBSCRIPTION_403 = {
    403: {
        "description": (
            "tsk-301: наставник не входит в тариф либо исчерпан месячный лимит. "
            "Тело содержит `payload.upgrade_hint` — что даёт апгрейд."
        )
    }
}

#: tsk-1384: заметка разговора, открытого кнопкой «Не понимаю, с чего начать».
NO_START_TUTOR_NOTE = "Не понимаю, с чего начать"

# tsk-993 (П4): отказ «сначала попробуй сам» на открытии нового разговора.
_ATTEMPT_409 = {
    409: {
        "description": (
            "tsk-993: при HELP_REQUIRES_ATTEMPT=true новый разговор открывается "
            "только после своей сдачи по заданию или с описанием «где застрял» "
            "(`stuck_note`, не короче 20 символов) либо `stuck_reason=no_start` "
            "(tsk-1384). `payload.code` = "
            "`attempt_required`, `detail` — текст для ученика."
        )
    }
}


async def _enforce_attempt_gate(
    db: AsyncSession,
    *,
    owner: int,
    task_id: int,
    stuck_note: Optional[str],
    stuck_reason: Optional[str] = None,
) -> None:
    """Гейт П4 — только если разговор будет НОВЫМ (tsk-993).

    Начатый разговор доводится до конца при любом положении рубильника:
    иначе включение гейта оборвало бы разговоры, начатые до него.
    """
    if not help_attempt_gate.is_enabled():
        return
    if await session_service.has_live_session(db, student_id=owner, task_id=task_id):
        return
    # Несуществующему заданию — честное «не найдено», а не «сначала попробуй».
    active = (await db.execute(
        text("SELECT 1 FROM tasks WHERE id = :tid AND is_active"), {"tid": task_id}
    )).first()
    if active is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"задание {task_id} не найдено или неактивно")
    await help_attempt_gate.enforce(
        db, student_id=owner, task_id=task_id, stuck_note=stuck_note, surface="ai_tutor",
        stuck_reason=stuck_reason,
    )


@router.get(
    "/tasks/{task_id}",
    response_model=TutorSessionRead,
    responses={**_SUBSCRIPTION_403, **_ATTEMPT_409},
    summary="Открыть разговор с наставником по заданию",
)
async def get_session(
    task_id: int,
    student_id: Optional[int] = None,
    stuck_note: Optional[str] = Query(
        None,
        max_length=help_attempt_gate.STUCK_NOTE_MAX_LEN,
        description=(
            "tsk-993: где ученик застрял, своими словами. Учитывается только при "
            "открытии НОВОГО разговора: уходит в первую реплику наставника, а при "
            "HELP_REQUIRES_ATTEMPT=true без своей сдачи нужна заметка не короче "
            "20 символов"
        ),
    ),
    stuck_reason: Optional[Literal["no_start"]] = Query(
        None,
        description=(
            "tsk-1384: `no_start` — ученик нажал «Не понимаю, с чего начать»: "
            "открывает НОВЫЙ разговор без своей сдачи и без заметки, как "
            "заметка не короче 20 символов; наставник начинает с этого"
        ),
    ),
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> TutorSessionRead:
    """Состояние разговора текущего ученика по заданию (создаёт при первом входе).

    Сессия жёстко привязана к `current_user`: чужой разговор по чужому заданию
    недостижим — идентификатор сессии в запрос вообще не передаётся.
    """
    if not _enabled():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Наставник выключен")
    owner = _resolve_student(current_user, student_id)

    # tsk-301: точка принуждения — открытие НОВОГО разговора. Проверяем до
    # создания сессии: пустой разговор, который нельзя продолжить, хуже честного
    # отказа с предложением апгрейда.
    #
    # Уже существующий разговор отдаём всегда. Иначе ученик, исчерпавший лимит,
    # не смог бы даже открыть свой диалог — а обещание «начатый разговор
    # доводится до конца» держится именно на том, что он до него дотянется.
    # Расход при этом не растёт: платит реплика, а не просмотр.
    existing = (
        await db.execute(
            text(
                "SELECT 1 FROM ai_tutor_session "
                " WHERE student_id = :sid AND task_id = :tid"
            ),
            {"sid": owner, "tid": task_id},
        )
    ).first()
    if existing is None:
        gate = await entitlements_service.check(
            db, student_id=owner, capability="ai_tutor"
        )
        if entitlements_service.should_block(
            gate, capability="ai_tutor", student_id=owner
        ):
            raise _deny(gate)

    # tsk-993 (П4): после тарифа — сначала «нельзя по тарифу», потом
    # «сначала попробуй сам»: апгрейд гейт попытки не снимет.
    await _enforce_attempt_gate(
        db, owner=owner, task_id=task_id, stuck_note=stuck_note, stuck_reason=stuck_reason
    )
    # tsk-1384: без своей заметки «не знаю, с чего начать» и есть заметка —
    # наставник начинает разговор с первого шага, а не с разбора ответа.
    if stuck_reason == help_attempt_gate.STUCK_REASON_NO_START and not (stuck_note or "").strip():
        stuck_note = NO_START_TUTOR_NOTE

    try:
        session, _ = await session_service.get_or_create(
            db, student_id=owner, task_id=task_id, stuck_note=stuck_note
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))

    rows = await session_service.history(db, session.id)
    return TutorSessionRead(
        session_id=session.id, task_id=session.task_id, mode=session.mode,
        turns=session.turns, status=session.status,
        soft_limit_reached=session.soft_limit_reached,
        # Системный промпт ученику не показываем: это инструкция наставнику,
        # а не часть разговора.
        messages=[
            {"role": r["role"], "content": r["content"], "truncated": r["truncated"]}
            for r in rows if r["role"] != "system"
        ],
    )


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post(
    "/tasks/{task_id}/ask",
    responses={**_SUBSCRIPTION_403, **_ATTEMPT_409},
    summary="Спросить наставника (поток server-sent events)",
)
async def ask(
    task_id: int,
    body: TutorAskRequest,
    student_id: Optional[int] = None,
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> StreamingResponse:
    """Отправить реплику и получить ответ потоком.

    Ошибка ДО первого куска превращается в понятную деградацию, а не в 5xx:
    ученику незачем видеть код ошибки, ему нужен следующий шаг. Ошибка ПОСЛЕ
    первого куска приходит как `truncated` — написанное не стирается.
    """
    if not _enabled():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Наставник выключен")

    owner = _resolve_student(current_user, student_id)
    # tsk-993 (П4): `ask` тоже открывает разговор, если открытого нет — без
    # гейта здесь его обходили бы, минуя GET. Реплика ученика служит
    # описанием «где застрял»: это тот же текст своими словами.
    await _enforce_attempt_gate(db, owner=owner, task_id=task_id, stuck_note=body.message)
    try:
        session, _ = await session_service.get_or_create(
            db, student_id=owner, task_id=task_id
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))

    if session.hard_limit_reached:
        await session_service.close(db, session.id)
        await db.commit()

        async def _limited() -> AsyncIterator[str]:
            yield _sse("delta", {"text": _LIMIT_TEXT})
            yield _sse("done", {"offer_teacher": True, "limit_reached": True})

        return StreamingResponse(_limited(), media_type="text/event-stream")

    # tsk-301: единица лимита — обращение к модели, поэтому списание здесь, а не
    # при создании сессии. Разговор, начатый до исчерпания, доводится до конца:
    # `allow_overrun` включается по факту «ходы уже были», а не по тарифу
    # (решения 2C и 19 брифа — одно правило на оба случая).
    #
    # Резерв идёт ДО вызова модели: иначе две вкладки ученика съедят одну
    # единицу дважды. Неудачный вызов возвращает её через `release` ниже.
    gate = await entitlements_service.check_and_reserve(
        db, student_id=owner, allow_overrun=session.turns > 0
    )
    if entitlements_service.should_block(
        gate, capability="ai_tutor", student_id=owner
    ):
        raise _deny(gate)

    student_text = (body.message or "").strip() or None
    if student_text:
        await session_service.add_message(db, session.id, "student", student_text)
    messages = await session_service.build_llm_messages(db, session, student_text)
    answers = await session_service.guard_answers(db, task_id)
    student_said = await session_service.student_said(db, session)
    await session_service.bump_turn(db, session.id)
    await db.commit()

    # Своего предела ожидания здесь НЕТ намеренно (tsk-671). Обёртка
    # `asyncio.timeout` вокруг этого генератора выглядит очевидной, но он
    # отдаёт ответ ученику по кускам и крутится в anyio-группе задач Starlette:
    # собственный предел поверх неё на бою либо не срабатывал вовсе, либо
    # вешал запрос намертво. Ожидание ограничивает `read`-таймаут httpx внутри
    # клиента моделей — он живёт в той же anyio-области, что и сам поток.

    async def _generate() -> AsyncIterator[str]:
        collected: list[str] = []
        model_used = ""
        truncated = False
        # tsk-1664: срабатывание стража уходит в meta события учёта расхода.
        # Словарь разделяемый: stream() снимает его в запись по окончании потока,
        # а по ходу чтения мы его наполняем. Текста ответа здесь нет — только
        # причина, модель, длина вырезанного и маркеры ввода/вывода.
        usage_meta: dict = {}
        # tsk-748: между моделью и учеником теперь стоит страж. Инструкция
        # запрещала готовое решение и раньше — 31.08 модель просто не стала её
        # соблюдать, и запретить это текстом нельзя в принципе.
        # tsk-1259: и пошаговый расчёт до итогового числа — по эталону задания.
        # tsk-1342: цитата того, что ученик написал сам, — не слив эталона.
        guard = TutorStreamGuard(
            mode=session.mode, stem=session.task_stem_snapshot, answers=answers,
            student_said=student_said,
        )
        try:
            async for chunk in stream(
                messages, purpose="tutor", student_id=owner,
                budget=Budget.INTERACTIVE, max_tokens=TUTOR_MAX_TOKENS,
                extra_meta=usage_meta,
            ):
                if chunk.done:
                    model_used = chunk.model
                    truncated = chunk.truncated
                    break
                if guard.blocked:
                    # Поток НЕ обрываем: дочитываем молча. Обрыв генератора
                    # унёс бы запись учёта расхода (она делается после конца
                    # потока) — то есть слив стоил бы денег и остался невидим в
                    # расходе. Ученику при этом уже ничего не уходит.
                    continue
                # Отказ ученику страж дописывает сам, внутри `feed`: он знает,
                # на каком месте оборвал, и лишнего куска после него не будет.
                safe = guard.feed(chunk.delta)
                if guard.hit is not None and "guard_hit" not in usage_meta:
                    usage_meta["guard_hit"] = guard.hit.to_meta(model=chunk.model)
                if safe:
                    collected.append(safe)
                    yield _sse("delta", {"text": safe})
        except LLMError as exc:
            # Деградация: наставник молчит, но ученик не в тупике.
            # tsk-1376: ERROR, а не WARNING, и с исходом каждой модели: ход без
            # ответа — это ученик без помощи, его должен видеть любой чек логов.
            attempts = list(getattr(exc, "attempts", ()) or ())
            logger.error(
                "ai_tutor: ход без ответа session=%s student=%s turn=%s: %s; цепочка: %s",
                session.id, owner, session.turns + 1, exc,
                ", ".join(f"{a['model']}={a['outcome']}/{a['ms']}мс" for a in attempts) or "—",
            )
            try:
                await session_service.note_failure(
                    db, session.id, turn=session.turns + 1,
                    error=f"{type(exc).__name__}: {exc}", attempts=attempts,
                )
            except Exception:  # noqa: BLE001 — журнал не должен отнять у ученика ответ
                logger.exception("ai_tutor: не записан сбой хода session=%s", session.id)
                await db.rollback()
            # tsk-301: единица списана до вызова — возвращаем её. Ученик не
            # обязан платить лимитом за наш сбой; без явной отдачи потеря была
            # бы молчаливой и накапливалась бы ровно в дни неполадок провайдера.
            await entitlements_service.release(db, gate, student_id=owner)
            await db.commit()
            yield _sse("delta", {"text": _DEGRADED_TEXT})
            yield _sse("done", {"offer_teacher": True, "degraded": True})
            return

        tail = guard.finish()
        if tail:
            collected.append(tail)
            yield _sse("delta", {"text": tail})
        # Граница телеметрии (tsk-1664): хит, выставленный только что в
        # guard.finish() (незакрытый блок в конце потока, суд последней строки),
        # в meta события учёта не попадает — запись stream() уже сделана. Он
        # всё равно уходит в журнал приложения и в meta сессии (`note_turn`
        # ниже), поэтому след не теряется; в учёте такие хиты — редкий хвост.

        text_out = "".join(collected).strip()
        if text_out:
            # В архив разговора идёт РОВНО то, что видел ученик: карточка
            # преподавателя не должна показывать код, которого на экране не было.
            # Что вырезано и почему — в журнале приложения и в `meta` сессии.
            await session_service.add_message(
                db, session.id, "tutor", text_out, model=model_used, truncated=truncated
            )
        await session_service.note_turn(
            db, session.id, model=model_used,
            guard_hit=(
                {
                    "reason": guard.hit.reason,
                    "cut_chars": guard.hit.cut_chars,
                    "model": model_used,
                    "mode": session.mode,
                    "turn": session.turns + 1,
                }
                if guard.hit else None
            ),
        )
        await db.commit()
        yield _sse("done", {
            "truncated": truncated,
            "offer_teacher": session.soft_limit_reached,
            "turns": session.turns + 1,
            # Клиенту полезно знать, что ответ обрезан не сбоем, а правилом:
            # «наставник замолчал» и «наставник отказался решать за тебя» —
            # разные вещи, и вторую он может показать спокойным тоном.
            "guarded": guard.blocked,
        })

    return StreamingResponse(_generate(), media_type="text/event-stream", headers={
        # Без этого прокси буферизует поток и стриминг превращается в обычный
        # ответ целиком — ровно то, ради отказа от чего он и делался.
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })


@router.post(
    "/tasks/{task_id}/close",
    status_code=status.HTTP_204_NO_CONTENT,
    response_model=None,
    summary="Закрыть разговор",
)
async def close_session(
    task_id: int,
    student_id: Optional[int] = None,
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(get_current_user),
) -> None:
    owner = _resolve_student(current_user, student_id)
    session, _created = await session_service.get_or_create(
        db, student_id=owner, task_id=task_id
    )
    await session_service.close(db, session.id)
    await db.commit()


# ─────────────── Чтение разговоров персоналом (tsk-572) ─────────────────────

_STAFF_GATE = require_role("teacher", "methodist", "admin")


@router.get(
    "/students/{student_id}/sessions",
    summary="Разговоры ученика с наставником (преподавателю и методисту)",
)
async def student_sessions(
    student_id: int,
    limit: int = 20,
    db: AsyncSession = Depends(get_async_db),
    current_user: CurrentUser = Depends(_STAFF_GATE),
) -> list[dict]:
    """Разговоры ученика — то, что обещано ему плашкой.

    Ученику ДО первой реплики говорится: «этот разговор видят твой преподаватель
    и методист». Без этой ручки обещание было ложным — экрана не существовало
    вовсе. Ложное обещание в интерфейсе хуже отсутствующей функции: подросток
    пишет откровенно, полагаясь на то, что взрослые прочитают и помогут.

    Системный промпт наружу не отдаём: это инструкция наставнику, а не часть
    разговора, и в карточке ученика она только мешает.
    """
    rows = (await db.execute(text("""
        SELECT s.id, s.task_id, s.mode, s.status, s.turns, s.created_at,
               s.task_stem_snapshot, s.student_answer_snapshot, c.title AS course_title
        FROM ai_tutor_session s
        LEFT JOIN courses c ON c.id = s.course_id
        WHERE s.student_id = :sid
        ORDER BY s.created_at DESC
        LIMIT :limit
    """), {"sid": student_id, "limit": limit})).mappings().all()

    out: list[dict] = []
    for r in rows:
        msgs = (await db.execute(text("""
            SELECT role, content, created_at, truncated
            FROM ai_tutor_message
            WHERE session_id = :sid AND role <> 'system'
            ORDER BY id
        """), {"sid": r["id"]})).mappings().all()
        item = dict(r)
        item["messages"] = [dict(m) for m in msgs]
        out.append(item)
    return out
