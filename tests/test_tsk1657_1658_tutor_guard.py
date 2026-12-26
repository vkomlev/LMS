"""tsk-1657 + tsk-1658 (24.12): usage в потоке kimi-direct и заглушка стража.

tsk-1657: llm_usage_event.tokens_in=0 у всех tutor-вызовов kimi-direct
(разбор docs/qa/2026-12-24-tutor-weekly.md) — платформа не присылает usage-кадры
в потоке без stream_options.include_usage. Проверяется: флаг уходит в теле,
usage-кадр разбирается в учёт, а при его отсутствии в meta честно пишется
usage_missing (гейт раздутого входа по такой строке работать не может).

tsk-1658: при отсечке стражом по причине «итоговый ответ к заданию» ученик
получал заглушку про «готовую программу» (или обрыв) — теперь заглушка под
причину: про готовое решение и уточняющий вопрос. Проверяется: слив числового
ответа даёт новую заглушку, слив программы — прежнюю.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.services.ai_tutor.answer_guard import (
    ANSWER_BLOCKED_NOTICE,
    BLOCKED_NOTICE,
    TutorStreamGuard,
    blocked_notice,
)
from app.services.llm import kimi_direct, providers, usage
from app.services.llm import client as llm_client
from app.services.llm.contracts import LLMMessage

MSGS = [
    LLMMessage(role="system", content="Ты наставник."),
    LLMMessage(role="user", content="Привет"),
]
DIRECT = "kimi-direct/kimi-for-coding"

STEM_63 = (
    "Напишите программу, которая запрашивает у пользователя цену за\n"
    "килограмм фруктов в рублях (дробное число) и вес покупки в граммах\n"
    "(целое). Посчитайте, сколько стоит покупка, и выведите стоимость в\n"
    "виде двух целых чисел через пробел: рубли и копейки.\n\n"
    "Запустите программу с вводом:\n```\n84.20\n350\n```\n"
    "Введите два числа через пробел в поле «Ответ»."
)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("CLOSEROUTER_API_KEY", "router-key")
    monkeypatch.setenv("CLOSEROUTER_BASE_URL", "https://provider.test")
    monkeypatch.setenv("KIMI_API_KEY", "kimi-key")
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("LLM_TUTOR_MODELS", DIRECT)
    yield


def _mount(monkeypatch, handler):
    real_init = httpx.AsyncClient.__init__

    def patched(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched)


def _kimi_stream(usage_block: dict | None) -> bytes:
    frames = [
        {"id": "chatcmpl-kimiTest123", "choices": [{"delta": {"role": "assistant"}}]},
        {"id": "chatcmpl-kimiTest123", "choices": [{"delta": {"content": "Давай разберёмся. " * 12}}]},
    ]
    if usage_block is not None:
        # OpenAI: usage приходит последним кадром с пустым choices.
        frames.append({"id": "chatcmpl-kimiTest123", "choices": [], "usage": usage_block})
    return "".join(f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames
                   ).encode() + b"data: [DONE]\n\n"


# ───────────────────────────── tsk-1657 ─────────────────────────────


async def test_kimi_stream_requests_include_usage(monkeypatch):
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.setdefault("bodies", []).append(body)
        if body["stream"]:
            return httpx.Response(200, content=_kimi_stream(None),
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={
            "id": "chatcmpl-b1", "choices": [{"message": {"content": "ок"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        })

    _mount(monkeypatch, handler)
    [c async for c in llm_client.stream(MSGS, purpose="tutor", model=DIRECT)]
    await llm_client.complete(MSGS, purpose="tutor", model=DIRECT)
    stream_body, batch_body = captured["bodies"]
    assert stream_body["stream_options"] == {"include_usage": True}
    # Батч-режим флаг не нужен: usage и так в теле ответа.
    assert "stream_options" not in batch_body


async def test_kimi_stream_usage_frame_is_recorded(monkeypatch):
    events: list[usage.UsageRecord] = []

    async def _record(event):
        events.append(event)

    monkeypatch.setattr(llm_client.usage, "record", _record)
    _mount(monkeypatch, lambda r: httpx.Response(
        200, content=_kimi_stream({"prompt_tokens": 148, "completion_tokens": 31}),
        headers={"content-type": "text/event-stream"}))

    chunks = [c async for c in llm_client.stream(MSGS, purpose="tutor", model=DIRECT)]
    done = chunks[-1]
    assert done.done and done.tokens_in == 148 and done.tokens_out == 31
    assert len(events) == 1
    assert events[0].tokens_in == 148 and events[0].tokens_out == 31
    assert events[0].meta.get("usage_missing") is not True


async def test_kimi_stream_without_usage_frame_is_marked(monkeypatch):
    events: list[usage.UsageRecord] = []

    async def _record(event):
        events.append(event)

    monkeypatch.setattr(llm_client.usage, "record", _record)
    _mount(monkeypatch, lambda r: httpx.Response(
        200, content=_kimi_stream(None),
        headers={"content-type": "text/event-stream"}))

    chunks = [c async for c in llm_client.stream(MSGS, purpose="tutor", model=DIRECT)]
    assert chunks[-1].done and chunks[-1].tokens_in == 0
    assert len(events) == 1
    assert events[0].meta.get("usage_missing") is True


async def test_other_providers_untouched_by_usage_fix(monkeypatch):
    """Blast-radius (tsk-1657): у других провайдеров тело и мета прежние."""
    events: list[usage.UsageRecord] = []
    captured: dict = {}

    async def _record(event):
        events.append(event)

    monkeypatch.setattr(llm_client.usage, "record", _record)
    monkeypatch.setenv("LLM_TUTOR_MODELS", "z-ai/glm-5.3-flash")

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        frame = {"id": "chatcmpl-9", "choices": [{"delta": {"content": "привет " * 20}}]}
        return httpx.Response(200, content=f"data: {json.dumps(frame)}\n\n".encode(),
                              headers={"content-type": "text/event-stream"})

    _mount(monkeypatch, handler)
    chunks = [c async for c in llm_client.stream(MSGS, purpose="tutor")]
    assert chunks[-1].done
    assert "stream_options" not in captured["body"]
    assert len(events) == 1
    assert "usage_missing" not in events[0].meta


# ───────────────────────────── tsk-1658 ─────────────────────────────


def _stream(guard: TutorStreamGuard, text: str, step: int) -> str:
    out = "".join(guard.feed(text[i:i + step]) for i in range(0, len(text), step))
    return out + guard.finish()


@pytest.mark.parametrize("step", [1, 7, 10_000])
def test_answer_leak_gets_answer_stub(step: int):
    """Слив итогового ответа (сессия 348): заглушка про решение, не про программу."""
    guard = TutorStreamGuard(mode="debug", stem=STEM_63, answers=["29 47"])
    reply = "Смотри: 84.20 × 0.35 = 29.47, значит рубли 29, копейки 47.\n## Ответ:\n29 47\n"
    shown = _stream(guard, reply, step)
    assert guard.blocked
    assert "29 47" not in shown and "29.47" not in shown
    assert ANSWER_BLOCKED_NOTICE.strip() in shown
    assert "Готовую программу" not in shown
    # Разговор продолжается: уточняющий вопрос есть, а ответа в нём нет.
    assert "трудность" in shown


@pytest.mark.parametrize("step", [1, 7, 10_000])
def test_code_leak_keeps_program_stub(step: int):
    """Слив программы — прежняя заглушка про готовую программу."""
    guard = TutorStreamGuard(mode="concept", stem="Другое задание про список.", answers=[])
    reply = "Вот решение:\n```python\na = int(input())\nb = int(input())\nprint(a + b)\n```\n"
    shown = _stream(guard, reply, step)
    assert guard.blocked
    assert "print(a + b)" not in shown
    assert BLOCKED_NOTICE.strip() in shown
    assert ANSWER_BLOCKED_NOTICE.strip() not in shown


def test_blocked_notice_dispatches_on_reason():
    assert blocked_notice("итоговый ответ к заданию") == ANSWER_BLOCKED_NOTICE
    assert blocked_notice("расчёт на данных задания: 84.20 × 0.35 = 29.47") == ANSWER_BLOCKED_NOTICE
    assert blocked_notice("итоговый ответ к заданию в блоке") == ANSWER_BLOCKED_NOTICE
    assert blocked_notice("законченная программа: есть и ввод, и вывод") == BLOCKED_NOTICE
    assert blocked_notice("режим thin: собранный код равен ответу") == BLOCKED_NOTICE
