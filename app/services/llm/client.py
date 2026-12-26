"""Транспорт к LLM-провайдеру (tsk-572 этап 1).

Контракт: docs/specs/2026-08-06-contract-llm-client.md.
Два входа — `complete` (батч, tsk-302) и `stream` (интерактив, tsk-572) — над
одним конвейером: резолв → остывание → вызов по цепочке моделей → учёт → ошибки.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import AsyncIterator, Iterable, Optional, Sequence

import httpx

from app.services.llm import anthropic_direct, cooldown, kimi_direct, providers, usage
from app.services.llm.identity import OpeningSniffer, check_input_tokens, check_response_id
from app.services.llm.contracts import (
    Budget,
    LLMChunk,
    LLMConfigError,
    LLMCooldown,
    LLMError,
    LLMMalformed,
    LLMMessage,
    LLMQuotaExceeded,
    LLMRateLimited,
    LLMResult,
    LLMTimeout,
    LLMUnavailable,
    LLMUpstreamUnavailable,
    LLMIdentityMismatch,
    LLMUpstreamError,
    UsageRecord,
)

logger = logging.getLogger(__name__)

# Подстрока, по которой узнаём отбой по квоте КЛЮЧА (не по балансу аккаунта).
# Формулировка провайдера, поймана живьём: "pre-consume quota failed, user
# remaing quota: $0.00045" — опечатка в "remaing" его собственная.
_QUOTA_MARKER = "quota"

# Заглушка провайдера ТЕКСТОМ ОТВЕТА при HTTP 200 и без поля `error` (tsk-959):
# "[req_35e09394] [glm-5.3] **Bad request from AI provider** - Your request was
# rejected by the AI provider …" — и биллинг по минимуму 1000 токенов. Поймано
# живьём 15–16.09 на `z-ai/glm-5.3`, полосами по часам, при любых параметрах
# запроса (`glm-5.3-flash` в ту же минуту отвечала). Для судьи это было «ok» в
# учёте и `unparsable_verdict` на разборе — работа ждала следующего тика; для
# наставника — этот текст ушёл бы ученику в чат как реплика.
_STUB_MARKER = "bad request from ai provider"
# Заглушка начинается с "[req_" — по этому префиксу поток придерживает первые
# куски до решения; обычная реплика с "[" не начинается.
_STUB_PREFIX = "[req_"
_STUB_SNIFF_CHARS = 160


def _check_content_stub(text: str) -> None:
    """Поднять `LLMUpstreamError`, если провайдер вернул заглушку об ошибке текстом."""
    if _STUB_MARKER in text[:_STUB_SNIFF_CHARS * 2].lower():
        raise LLMUpstreamError(
            f"провайдер вернул заглушку об ошибке текстом ответа: {text[:200]!r}"
        )


class _StubSniffer:
    """Придержать начало потока, пока не ясно, реплика это или заглушка.

    Куски, начинающиеся с `[req_`, копятся до `_STUB_SNIFF_CHARS`: нашли маркер —
    исключение, не нашли — отдаём накопленное. Остальные потоки проходят без
    задержки: первый же кусок не с `[req_` снимает подозрение навсегда.
    """

    def __init__(self) -> None:
        self._held = ""
        self._decided = False

    def feed(self, delta: str) -> str:
        if self._decided:
            return delta
        self._held += delta
        probe = self._held.lstrip()
        if not probe:
            return ""
        if not _STUB_PREFIX.startswith(probe[: len(_STUB_PREFIX)]):
            # Начало не похоже на заглушку — больше не придерживаем.
            return self._release()
        if len(probe) < _STUB_SNIFF_CHARS:
            return ""
        _check_content_stub(probe)
        return self._release()

    def finish(self) -> str:
        """Поток кончился раньше, чем набралось на решение — проверить и отдать."""
        if self._decided:
            return ""
        _check_content_stub(self._held)
        return self._release()

    def _release(self) -> str:
        self._decided = True
        held, self._held = self._held, ""
        return held


def _raise_for_status(status: int, body: str, provider: str = providers.PROVIDER_NAME) -> None:
    """HTTP-статус → класс ошибки по таблице §5.

    429 остужает тот провайдер, который его прислал: отбой прямого API Anthropic
    не должен останавливать CloseRouter, и наоборот (tsk-1259).
    """
    if status == 429:
        cooldown.start(provider, providers.cooldown_seconds())
        raise LLMRateLimited(f"429 от провайдера: {body[:200]}")
    if status in (401, 403):
        raise LLMConfigError(f"{status}: ключ отвергнут провайдером — {body[:200]}")
    if status == 404:
        raise LLMConfigError(f"404: модель или путь не найдены — {body[:200]}")
    if status >= 500:
        # Не голый LLMUnavailable: 5xx пришёл ОТ провайдера и относится к
        # конкретной модели — цепочка обязана попробовать следующую (tsk-666).
        raise LLMUpstreamUnavailable(f"{status} от провайдера: {body[:200]}")
    if status >= 400:
        raise LLMMalformed(f"{status}: неожиданный ответ — {body[:200]}")


def _check_payload_error(payload: dict) -> None:
    """Поднять ошибку, если тело содержит `error` при внешне успешном ответе.

    Провайдер умеет отдавать HTTP 200 + `text/event-stream`, внутри которого
    лежит `{"error": {...}, "status": 502}`. Клиент, который смотрит только на
    статус, покажет ученику ПУСТОЙ ОТВЕТ как нормальный. Проверено живьём.
    """
    err = payload.get("error")
    if not err:
        return
    message = err.get("message", "") if isinstance(err, dict) else str(err)
    if _QUOTA_MARKER in message.lower():
        raise LLMQuotaExceeded(f"квота ключа исчерпана: {message[:300]}")
    raise LLMUpstreamError(f"ошибка upstream внутри успешного ответа: {message[:300]}")


def _payload(
    messages: Sequence[LLMMessage],
    *,
    model: str,
    temperature: float,
    max_tokens: int,
    stream: bool,
    seed: Optional[int],
    response_format: Optional[dict],
) -> dict:
    body: dict = {
        "model": model,
        "messages": [m.as_payload() for m in messages],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if seed is not None:
        # Просьба чипа tsk-302 (§12.1): при повторной калибровке рубрики
        # расхождение вердиктов должно означать правку рубрики, а не дрожание
        # модели. temperature=0 сам по себе детерминизма не даёт.
        body["seed"] = seed
    if response_format is not None:
        body["response_format"] = response_format
    route = providers.request_provider(model)
    if route is not None:
        body["provider"] = route
    return body


def _timeout(budget: Budget) -> httpx.Timeout:
    """Таймауты одной попытки.

    `read` — это предел ОДНОГО чтения, в том числе чтения заголовков ответа.
    Раньше здесь стоял общий бюджет (40 c у интерактива), и модель, которая не
    прислала даже заголовки, забирала его целиком: до следующей в цепочке ученик
    не доживал (tsk-671). Берём предел ПОПЫТКИ — 12 c у интерактива (это его
    предел первого куска), 30 c у батча. Для потока это безопасно: между кусками
    генерации проходят миллисекунды, а если пауза всё же случится посреди ответа,
    уже написанное покажется как незавершённый ответ, а не как ошибка.

    `write` — общий потолок вызова: отправка запроса заведомо короче любой
    попытки, и отдельного предела ей не нужно.
    """
    return httpx.Timeout(
        connect=budget.connect_timeout,
        read=budget.attempt_timeout,
        write=budget.total_timeout,
        pool=budget.connect_timeout,
    )


def _rotate_by_cooldown(chain: list[str]) -> list[str]:
    """Отказавшие недавно модели — в конец очереди (ротация, tsk-671).

    Не выбрасываем, а откладываем: если остывают ВСЕ, порядок просто сохранится
    и мы попробуем их снова — остаться без наставника хуже, чем сходить к
    сомнительной модели. Состав цепочки при этом неизменен: он утверждён стендом.
    """
    if len(chain) < 2:
        return chain
    fresh = [m for m in chain if not cooldown.is_cooling("model:" + m)]
    cooling = [m for m in chain if cooldown.is_cooling("model:" + m)]
    if fresh and cooling:
        logger.info(
            "LLM: модели остывают после отказа, отложены в конец: %s",
            ", ".join(cooling),
        )
    return fresh + cooling


def _ready_chain(chain: list[str]) -> list[tuple[str, providers.ProviderConfig]]:
    """Модели цепочки с готовым подключением, без сетевого вызова.

    Подключение выбирается по метке (tsk-1259): `anthropic-direct/*` — прямой
    API, остальное — CloseRouter. Модель без ключа или с остывающим провайдером
    пропускается; если не осталось ни одной — поднимается ошибка первой, как
    раньше поднималась ошибка единственного провайдера.
    """
    ready: list[tuple[str, providers.ProviderConfig]] = []
    first_error: Optional[LLMError] = None
    for candidate in chain:
        cfg = providers.resolve_for(candidate)
        left = cooldown.remaining(cfg.name)
        if not cfg.usable:
            if cfg.name == providers.PROVIDER_NAME:
                reason = "ключ провайдера не задан (CLOSEROUTER_API_KEY / CB_CLAUDE_API_KEY)"
            elif cfg.name == anthropic_direct.PROVIDER_NAME:
                reason = ("прямой API Anthropic выключен или без ключа "
                          "(ANTHROPIC_DIRECT_ENABLED / CLAUDE_API_KEY)")
            else:
                reason = ("прямой API Kimi выключен или без ключа "
                          "(KIMI_DIRECT_ENABLED / KIMI_API_KEY)")
            err: LLMError = LLMConfigError(reason)
        elif left > 0:
            err = LLMCooldown(f"провайдер остывает ещё {left:.0f} c после 429 ({cfg.name})")
        else:
            ready.append((candidate, cfg))
            continue
        first_error = first_error or err
        logger.info("LLM: модель %s пропущена: %s", candidate, err)
    if not ready:
        raise first_error or LLMConfigError("цепочка моделей пуста — нечего вызывать")
    return ready


def _url(cfg: providers.ProviderConfig) -> str:
    if cfg.name == anthropic_direct.PROVIDER_NAME:
        return f"{cfg.base_url}/v1/messages"
    return cfg.chat_url


def _body(
    cfg: providers.ProviderConfig, messages: Sequence[LLMMessage], *, model: str,
    temperature: float, max_tokens: int, stream: bool, seed: Optional[int],
    response_format: Optional[dict],
) -> dict:
    """Тело запроса в формате провайдера: Messages API или OpenAI-совместимое."""
    if cfg.name == anthropic_direct.PROVIDER_NAME:
        return anthropic_direct.payload(messages, model=model, max_tokens=max_tokens,
                                        stream=stream)
    body = _payload(messages, model=model, temperature=temperature, max_tokens=max_tokens,
                    stream=stream, seed=seed, response_format=response_format)
    if cfg.name == kimi_direct.PROVIDER_NAME:
        # Модели подписки рассуждающие (дефолт effort max) — наставнику критичен
        # первый кусок, поэтому effort прижимаем (kimi_direct.extra_body).
        # temperature платформа фиксирует в 1: при 0.6/0.0 отвечает 400
        # «invalid temperature: only 1 is allowed for this model» (живой отлов,
        # проверка 19.11) — перезаписываем после _payload.
        body["model"] = kimi_direct.bare_model(model)
        body["temperature"] = 1
        body.update(kimi_direct.extra_body())
        if stream:
            # tsk-1657: без этого флага платформа не присылает usage-кадры в потоке
            # (11/11 tutor-вызовов за неделю 17–23.12 сошли с tokens_in=0, разбор
            # 24.12), и гейт раздутого входа (tsk-1376) был слеп.
            body["stream_options"] = {"include_usage": True}
    return body


def _headers(cfg: providers.ProviderConfig) -> dict[str, str]:
    if cfg.name == anthropic_direct.PROVIDER_NAME:
        return anthropic_direct.headers(cfg.api_key or "")
    return {
        "Authorization": f"Bearer {cfg.api_key}",
        "Content-Type": "application/json",
    }


def _models_for(model: Optional[str], chain: Iterable[str]) -> list[str]:
    """Явная модель отменяет цепочку: вызывающий знает, что делает."""
    if model:
        return [model]
    models = list(chain)
    if not models:
        raise LLMConfigError("цепочка моделей пуста — нечего вызывать")
    return models


async def _usage_ok(
    *, purpose: str, student_id: Optional[int], model: str, provider: str,
    tokens_in: int, tokens_out: int, duration_ms: int, outcome: str, meta: dict | None = None,
) -> None:
    await usage.record(UsageRecord(
        purpose=purpose, student_id=student_id, model=model, provider=provider,
        tokens_in=tokens_in, tokens_out=tokens_out, duration_ms=duration_ms,
        outcome=outcome, meta=meta or {},
    ))


def _stream_meta(started: float, first_at: Optional[float], text_len: int) -> dict:
    """Мета потоковой записи учёта: сколько ученик ждал НАЧАЛА текста (tsk-683).

    `duration_ms` меряет поток целиком и на вопрос «уложились ли в предел
    первого токена» (`Budget.INTERACTIVE.first_token_timeout`) не отвечает: по
    учёту расхода видно только «ok» или «LLMTimeout», а не то, сколько ученик
    смотрел в «Наставник думает…» до первой буквы. Ради tsk-680 пришлось
    поднимать отдельный замерщик на проде — с этим ключом та же мерка снимается
    по уже накопленным строкам.

    Ключ пишется, только когда кусок реально пришёл. У пустого потока и у
    отказа до первого куска ждать было нечего, и ноль здесь соврал бы сильнее
    пропуска: он неотличим от мгновенного ответа. Различить эти случаи можно по
    `chars` — он пишется всегда.
    """
    meta: dict = {"chars": text_len}
    if first_at is not None:
        meta["first_ms"] = int((first_at - started) * 1000)
    return meta


# ──────────────────────────────── Батч ──────────────────────────────────────


async def complete(
    messages: Sequence[LLMMessage],
    *,
    model: Optional[str] = None,
    temperature: float = 0.0,
    max_tokens: int = 1024,
    purpose: str,
    student_id: Optional[int] = None,
    budget: Budget = Budget.BATCH,
    seed: Optional[int] = None,
    response_format: Optional[dict] = None,
    chain: Optional[Sequence[str]] = None,
) -> LLMResult:
    """Один батч-вызов. Текст отдаётся как есть — предметный разбор у потребителя.

    `model=None` — идти по цепочке `chain` (по умолчанию `LLM_JUDGE_MODELS`) до
    первой рабочей.
    """
    base_chain = providers.judge_models() if chain is None else chain
    ready = _ready_chain(_rotate_by_cooldown(_models_for(model, base_chain)))
    chain = [candidate for candidate, _ in ready]
    last_error: Optional[LLMError] = None
    # Потолок на ВЕСЬ вызов, а не на каждую модель по отдельности (tsk-678) —
    # тот же сторож, что уже стоит в потоковой ветке. До 25.08 он батчу был не
    # нужен: таймаут не переходил к следующей модели, и вызов обрывался на
    # первой. Теперь переход включён (tsk-671), и без потолка одна работа стоит
    # до четырёх моделей подряд — а пачка из десяти переживает срок пометки
    # «работа взята», после чего следующий тик берёт ту же работу и провайдеру
    # платят за неё дважды.
    deadline = time.monotonic() + budget.total_timeout
    prompt_chars = sum(len(m.content or "") for m in messages)

    async with httpx.AsyncClient(timeout=_timeout(budget)) as http:
        for candidate, cfg in ready:
            if last_error is not None and time.monotonic() >= deadline:
                logger.warning(
                    "LLM: бюджет %.0f c исчерпан, цепочку дальше не перебираем "
                    "(назначение=%s)", budget.total_timeout, purpose,
                )
                break
            attempts = 0
            started = time.monotonic()
            while True:
                attempts += 1
                try:
                    resp = await http.post(
                        _url(cfg), headers=_headers(cfg),
                        json=_body(cfg, messages, model=candidate, temperature=temperature,
                                   max_tokens=max_tokens, stream=False, seed=seed,
                                   response_format=response_format),
                    )
                    body = resp.text
                    _raise_for_status(resp.status_code, body, cfg.name)
                    try:
                        payload = json.loads(body)
                    except json.JSONDecodeError as exc:
                        raise LLMMalformed(f"ответ не JSON: {body[:200]}") from exc
                    if cfg.name == anthropic_direct.PROVIDER_NAME:
                        payload = anthropic_direct.normalize_message(payload)
                    # tsk-1376: отпечаток id — для ВСЕХ провайдеров, как в потоке.
                    # Раньше проверка стояла внутри ветки прямого API, и судья через
                    # маршрутизатор её не проходил вовсе: за 12–19.10 он принял 304
                    # вердикта от подмен (gemini-3.6 → `msg_<hex>`, gpt-5.6-sol →
                    # `chatcmpl-msg_01…`, 2093 токена подмешанной инструкции).
                    response_id = str(payload.get("id") or "")
                    check_response_id(candidate, response_id)
                    _check_payload_error(payload)

                    choices = payload.get("choices") or []
                    if not choices:
                        raise LLMMalformed(f"в ответе нет choices: {body[:200]}")
                    text_out = (choices[0].get("message") or {}).get("content") or ""
                    _check_content_stub(text_out)
                    usage_block = payload.get("usage") or {}
                    # tsk-1376: раздутый вход — подмешанная инструкция; вердикт не
                    # берём, `LLMIdentityMismatch` ведёт к следующей модели и повтору.
                    check_input_tokens(candidate, prompt_chars,
                                       int(usage_block.get("prompt_tokens") or 0))
                    duration_ms = int((time.monotonic() - started) * 1000)

                    await _usage_ok(
                        purpose=purpose, student_id=student_id, model=candidate,
                        provider=cfg.name, tokens_in=int(usage_block.get("prompt_tokens") or 0),
                        tokens_out=int(usage_block.get("completion_tokens") or 0),
                        duration_ms=duration_ms, outcome="ok",
                        # Позиция в цепочке и число попыток (tsk-678). Без них
                        # запись «разбор занял 95 c» неразличима: это одна
                        # медленная попытка или таймаут 60 c плюс удачный повтор?
                        # Разбор замедления упёрся ровно в это — по учёту расхода
                        # ответить было нечем.
                        meta={"attempt": attempts, "chain_pos": chain.index(candidate) + 1,
                              "chain_len": len(chain), "response_id": response_id[:40]},
                    )
                    return LLMResult(
                        text=text_out, model=candidate,
                        tokens_in=int(usage_block.get("prompt_tokens") or 0),
                        tokens_out=int(usage_block.get("completion_tokens") or 0),
                        duration_ms=duration_ms, attempts=attempts,
                    )

                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    err: LLMError = (
                        LLMTimeout(f"таймаут бюджета {budget.value}: {exc}")
                        if isinstance(exc, httpx.TimeoutException)
                        else LLMUnavailable(f"сетевая ошибка: {exc}")
                    )
                    if attempts <= budget.timeout_retries:
                        logger.info("LLM: повтор после %s (модель %s)", type(exc).__name__, candidate)
                        continue
                    last_error = err
                except LLMError as exc:
                    last_error = exc

                await _usage_ok(
                    purpose=purpose, student_id=student_id, model=candidate,
                    provider=cfg.name, tokens_in=0, tokens_out=0,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    outcome=type(last_error).__name__,
                    meta={"message": str(last_error)[:300], "attempt": attempts,
                          "chain_pos": chain.index(candidate) + 1, "chain_len": len(chain)},
                )
                break  # к следующей модели цепочки или к выходу

            if last_error is not None and last_error.try_next_model:
                # Ротация (tsk-671), та же логика, что в потоковой ветке.
                cooldown.start("model:" + candidate, providers.model_cooldown_seconds())
            if last_error is not None and not last_error.try_next_model:
                raise last_error

    raise last_error or LLMUnavailable("цепочка моделей исчерпана без результата")


# ────────────────────────────── Интерактив ──────────────────────────────────


def _sse_lines_to_payloads(chunk_text: str) -> Iterable[dict]:
    """Разобрать блок SSE в объекты. `[DONE]` пропускаем, битые строки — тоже."""
    for line in chunk_text.splitlines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            continue
        try:
            yield json.loads(data)
        except json.JSONDecodeError:
            logger.debug("LLM: пропущен неразбираемый SSE-кадр: %.120s", data)



def sse_payloads_from_chunks(chunks: Iterable[str], carry: dict) -> Iterable[dict]:
    """Разобрать сетевые куски SSE, НЕ теряя кадр на границе чтения.

    Сеть режет поток произвольно, и кадр запросто приходит разорванным пополам
    между двумя чтениями. Разбор каждого куска по отдельности молча выбрасывал
    такой кадр — ответ выходил слегка неправильным («что ужеовал сделать»
    вместо «что уже попробовал»). Это не ловится ничем, кроме чтения глазами:
    ни ошибки, ни лога, просто кривая фраза.

    `carry` — изменяемый словарь с ключом `buf`: незавершённый хвост переносится
    между вызовами. Вынесено функцией, чтобы проверялось тестом без сети.
    """
    separator = "\n\n"
    buffer = carry.get("buf", "") + "".join(chunks)
    head, sep, tail = buffer.rpartition(separator)
    carry["buf"] = tail
    if not sep:
        return []
    return list(_sse_lines_to_payloads(head + separator))


async def stream(
    messages: Sequence[LLMMessage],
    *,
    model: Optional[str] = None,
    temperature: float = 0.6,
    max_tokens: int = 1024,
    purpose: str,
    student_id: Optional[int] = None,
    budget: Budget = Budget.INTERACTIVE,
    seed: Optional[int] = None,
    extra_meta: Optional[dict] = None,
) -> AsyncIterator[LLMChunk]:
    """Потоковый вызов.

    Ошибка ДО первого куска поднимается исключением — потребитель показывает
    деградацию (кнопку преподавателя). Ошибка ПОСЛЕ первого куска не поднимается:
    приходит финальный чанк с `truncated=True`, чтобы ученик увидел то, что уже
    написано, и предложение продолжить, а не стёртый экран с ошибкой.

    `model=None` — цепочка `LLM_TUTOR_MODELS`. Переход к следующей модели возможен
    только пока не отдан ни один кусок: подменять модель на середине фразы нельзя.

    `extra_meta` — изменяемый словарь потребителя, снимок которого вливается в
    `meta` записи учёта (tsk-1664). Запись делается в конце потока, поэтому то,
    что потребитель наполнил по ходу чтения (например, `guard_hit` стража
    наставника), успевает в событие: потребитель дочитывает поток до конца.
    """
    ready = _ready_chain(_rotate_by_cooldown(_models_for(model, providers.tutor_models())))
    chain = [candidate for candidate, _ in ready]
    last_error: Optional[LLMError] = None
    # tsk-1376: что сделала КАЖДАЯ модель цепочки. Наружу уходит одна последняя
    # ошибка, а разбор «почему наставник промолчал» требует всех: 18.10 цепочка
    # дала 404, подмену и таймаут — в журнале остался только таймаут.
    attempts: list[dict] = []
    # Потолок на ВЕСЬ вызов, а не на каждую модель по отдельности (tsk-671).
    # Ученик ждёт один раз: четыре модели по 40 c — это не «надёжность», это
    # три минуты в «Наставник думает…» с заблокированным полем ввода.
    deadline = time.monotonic() + budget.total_timeout

    async with httpx.AsyncClient(timeout=_timeout(budget)) as http:
        for candidate, cfg in ready:
            if last_error is not None and time.monotonic() >= deadline:
                logger.warning(
                    "LLM: бюджет %.0f c исчерпан, цепочку дальше не перебираем",
                    budget.total_timeout,
                )
                break
            started = time.monotonic()
            first_at: Optional[float] = None
            got_any = False
            text_len = 0
            tokens_in = tokens_out = 0
            sniffer = _StubSniffer()
            # tsk-1259: подмена модели маршрутизатором — по id ответа и по
            # самоназванию в первой фразе, до того как кусок уйдёт ученику.
            opening = OpeningSniffer(candidate)
            response_id: Optional[str] = None
            remaining = deadline - time.monotonic()
            # Наблюдаемость перебора (tsk-671). Без этих двух строк «ученик ждёт»
            # выглядит одинаково при молчащей модели, при зависшем запросе и при
            # исправной работе: в учёте расхода запись появляется только ПОСЛЕ
            # завершения попытки, поэтому незавершённая попытка невидима вовсе.
            logger.info(
                "LLM: пробую модель %s (%d из %d), назначение=%s",
                candidate, chain.index(candidate) + 1, len(chain), purpose,
            )

            try:
                # Своих обёрток `asyncio.timeout`/`wait_for` здесь НЕТ и быть не
                # должно (tsk-671, дважды проверено на бою). Этот код исполняется
                # внутри генератора, который отдаёт ответ ученику по кускам, а его
                # крутит anyio-группа задач Starlette. Собственный предел поверх
                # неё либо не срабатывает вовсе, либо вешает запрос намертво —
                # так, что не помогает и отмена. Ожидание ограничивает
                # `read`-таймаут httpx (12 c у интерактива, он же покрывает
                # чтение заголовков) — штатный механизм, живущий в той же
                # anyio-области, что и сам поток.
                async with http.stream(
                    "POST", _url(cfg), headers=_headers(cfg),
                    json=_body(cfg, messages, model=candidate, temperature=temperature,
                               max_tokens=max_tokens, stream=True, seed=seed,
                               response_format=None),
                ) as resp:
                    if resp.status_code != 200:
                        body = (await resp.aread()).decode("utf-8", "ignore")
                        _raise_for_status(resp.status_code, body, cfg.name)

                    # Хвост НЕЛЬЗЯ терять: сеть режет поток произвольно, и кадр
                    # запросто приходит разорванным пополам между двумя
                    # чтениями. Разбор каждого куска по отдельности молча
                    # выбрасывал такой кадр — ответ выходил слегка неправильным
                    # («что ужеовал сделать» вместо «что уже попробовал»),
                    # и это не ловится ничем, кроме чтения глазами.
                    buffer = ""
                    # Читаем ПРОСТЫМ `async for`. Оборачивать `__anext__` в
                    # `asyncio.wait_for` нельзя: он уносит чтение в ОТДЕЛЬНУЮ
                    # задачу, а httpx держит поток в anyio-области отмены,
                    # привязанной к задаче, которая поток открыла. Нарушение
                    # этой привязки и дало зависание, которое не снималось
                    # ничем — ни таймаутами, ни отменой (tsk-671, мой же
                    # дефект: до этой обёртки вызовы в приложении проходили).
                    # Ожидание первого куска ограничивает `read`-таймаут httpx
                    # (он же покрывает чтение заголовков) — это штатный
                    # механизм, а не самодельный.
                    async for raw in resp.aiter_text():
                        buffer += raw
                        # Предел первого куска проверяем ДО разбора кадров и до `continue`
                        # (tsk-671). Раньше он стоял ниже, и его пропускал любой поток,
                        # который сыплет байты, не закрывая кадр: провайдер «думает» вслух,
                        # конец кадра не приходит, `continue` уводит на следующую итерацию —
                        # и проверка не выполняется НИ РАЗУ. Таймаут httpx тут тоже не
                        # спасает: байты идут, каждое чтение укладывается в свой предел.
                        # Ученик в это время смотрит в «Наставник думает…», а ротация не
                        # срабатывает, потому что формально отказа нет.
                        if (
                            first_at is None
                            and budget.first_token_timeout is not None
                            and time.monotonic() - started > budget.first_token_timeout
                        ):
                            raise LLMTimeout(
                                f"первый токен не пришёл за {budget.first_token_timeout} c"
                            )
                        head, sep, tail = buffer.rpartition("\n\n")
                        if not sep:
                            continue
                        buffer = tail
                        for payload in _sse_lines_to_payloads(head + "\n\n"):
                            if cfg.name == anthropic_direct.PROVIDER_NAME:
                                payload = anthropic_direct.normalize_event(payload)
                            # Ошибка внутри HTTP 200 — главная ловушка провайдера.
                            _check_payload_error(payload)
                            if response_id is None and payload.get("id"):
                                response_id = str(payload["id"])
                                check_response_id(candidate, response_id)

                            block = payload.get("usage") or {}
                            if block:
                                tokens_in = int(block.get("prompt_tokens") or tokens_in)
                                tokens_out = int(block.get("completion_tokens") or tokens_out)

                            for choice in payload.get("choices") or []:
                                delta = (choice.get("delta") or {}).get("content") or ""
                                if not delta:
                                    continue
                                if first_at is None:
                                    first_at = time.monotonic()
                                # Заглушка провайдера текстом (tsk-959) — отсев до
                                # того, как кусок уйдёт ученику.
                                delta = opening.feed(sniffer.feed(delta))
                                if not delta:
                                    continue
                                got_any = True
                                text_len += len(delta)
                                yield LLMChunk(delta=delta, model=candidate)

                tail = opening.feed(sniffer.finish()) + opening.finish()
                if tail:
                    got_any = True
                    text_len += len(tail)
                    yield LLMChunk(delta=tail, model=candidate)

                duration_ms = int((time.monotonic() - started) * 1000)
                # extra_meta вливается ПЕРВЫМ: зарезервированные ключи контракта
                # учёта (chars, first_ms, response_id, message) не имеют права
                # быть перезаписаны словарём потребителя.
                meta = {**(dict(extra_meta) if extra_meta else {}),
                        **_stream_meta(started, first_at, text_len),
                        "response_id": (response_id or "")[:40]}
                if cfg.name == kimi_direct.PROVIDER_NAME and tokens_in == 0:
                    # tsk-1657: честная пометка — include_usage запрошен, но если
                    # платформа кадр всё же не прислала, гейт раздутого входа по
                    # этой записи работать не может (видно по учёту, а не по нулю).
                    meta["usage_missing"] = True
                await _usage_ok(
                    purpose=purpose, student_id=student_id, model=candidate,
                    provider=cfg.name, tokens_in=tokens_in, tokens_out=tokens_out,
                    duration_ms=duration_ms, outcome="ok", meta=meta,
                )
                yield LLMChunk(
                    done=True, model=candidate, tokens_in=tokens_in,
                    tokens_out=tokens_out, duration_ms=duration_ms,
                )
                return

            except TimeoutError:
                # Потолок попытки: цепочка идёт дальше, но общий бюджет вызова
                # при этом уже почти исчерпан — проверка перед следующей
                # моделью его и остановит.
                last_error = LLMTimeout(
                    f"попытка не уложилась в остаток бюджета {budget.value}"
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = (
                    LLMTimeout(f"таймаут бюджета {budget.value}: {exc}")
                    if isinstance(exc, httpx.TimeoutException)
                    else LLMUnavailable(f"сетевая ошибка: {exc}")
                )
            except LLMError as exc:
                last_error = exc

            # Обрыв во время придержки первой фразы (tsk-1259): придержанное
            # проверяем и отдаём, как отдали бы без придержки, — иначе обрыв на
            # первых словах стирал бы уже написанное. Подмену — не отдаём.
            if not isinstance(last_error, LLMIdentityMismatch):
                try:
                    held = opening.finish()
                except LLMIdentityMismatch as exc:
                    held, last_error = "", exc
                if held:
                    got_any = True
                    text_len += len(held)
                    yield LLMChunk(delta=held, model=candidate)

            duration_ms = int((time.monotonic() - started) * 1000)
            await _usage_ok(
                purpose=purpose, student_id=student_id, model=candidate,
                provider=cfg.name, tokens_in=tokens_in, tokens_out=tokens_out,
                duration_ms=duration_ms, outcome=type(last_error).__name__,
                meta={**(dict(extra_meta) if extra_meta else {}),
                      "message": str(last_error)[:300],
                      **_stream_meta(started, first_at, text_len)},
            )
            attempts.append({
                "model": candidate,
                "outcome": type(last_error).__name__,
                "ms": duration_ms,
                "message": str(last_error)[:160],
            })

            if got_any:
                # Поток уже начался — обрыв показываем как незавершённый ответ,
                # а не как ошибку: стирать написанное на глазах у ученика хуже.
                logger.warning(
                    "LLM: поток оборван после %d символов (модель %s): %s",
                    text_len, candidate, last_error,
                )
                yield LLMChunk(
                    done=True, truncated=True, model=candidate,
                    tokens_in=tokens_in, tokens_out=tokens_out, duration_ms=duration_ms,
                )
                return

            if last_error is not None and last_error.try_next_model:
                # Ротация (tsk-671): модель только что отказала — следующий
                # ученик её какое-то время обходит, а не платит за тот же отказ.
                cooldown.start("model:" + candidate,
                               providers.model_cooldown_seconds())
            if not last_error.try_next_model:
                last_error.attempts = attempts
                raise last_error
            logger.warning(
                "LLM: модель %s не подошла (%s), беру следующую из цепочки",
                candidate, type(last_error).__name__,
            )

    final = last_error or LLMUnavailable("цепочка моделей исчерпана без результата")
    final.attempts = attempts
    raise final
