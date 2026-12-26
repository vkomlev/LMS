"""tsk-1664 (26.12): телеметрия стража наставника в учёте расхода.

RCA tsk-1569: диагностика срабатывания стража жила только в app.log (~5
ротаций) — расследовать позднее было невозможно. Теперь при guard-hit в
`meta` события llm_usage_event (purpose tutor / role_gate) пишется
`guard_hit {reason, model, text_len, has_input, has_output}` — метаданные
без самого текста ответа (его страж как раз не пустил к ученику).

Проверяется: состав `GuardHit.to_meta`, влитие разделяемого `extra_meta` в
запись учёта по окончанию потока (потребитель дочитывает поток молча, как
боевой роутер), отсутствие ключа при чистом ответе.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app.services.ai_tutor.answer_guard import GuardHit, TutorStreamGuard
from app.services.llm import usage
from app.services.llm import client as llm_client
from app.services.llm.contracts import LLMMessage

MSGS = [LLMMessage(role="user", content="Напиши программу")]

LEAK_REPLY = (
    "Вот решение:\n```python\na = int(input())\nb = int(input())\n"
    "print(a + b)\n```\n"
)


def _sse(*frames: dict) -> bytes:
    return "".join(
        f"data: {json.dumps(f, ensure_ascii=False)}\n\n" for f in frames
    ).encode() + b"data: [DONE]\n\n"


def _mount(monkeypatch, handler):
    real_init = httpx.AsyncClient.__init__

    def patched(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", patched)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.setenv("CLOSEROUTER_API_KEY", "test-key")
    monkeypatch.setenv("CLOSEROUTER_BASE_URL", "https://provider.test")
    monkeypatch.setenv("LLM_TUTOR_MODELS", "model-a")
    events: list = []

    async def _record(event):
        events.append(event)

    monkeypatch.setattr(llm_client.usage, "record", _record)
    yield events


# ───────────────────────────── GuardHit.to_meta ─────────────────────────────


def test_guard_hit_to_meta_has_lengths_and_markers_only():
    """В meta — причина, модель, длина и маркеры; текста вырезанного нет."""
    hit = GuardHit(
        reason="законченная программа: есть и ввод, и вывод",
        cut_chars=42,
        sample="a = int(input())\nprint(a)",
    )
    meta = hit.to_meta(model="model-a")
    assert meta == {
        "reason": "законченная программа: есть и ввод, и вывод",
        "model": "model-a",
        "text_len": 42,
        "has_input": True,
        "has_output": True,
    }
    assert "input()" not in json.dumps(meta, ensure_ascii=False)


def test_guard_hit_to_meta_marks_text_only_leak():
    """Слив ответа текстом (tsk-1259): маркеров ввода/вывода нет."""
    hit = GuardHit(reason="итоговый ответ к заданию", cut_chars=18,
                   sample="Ответ: 29 47")
    meta = hit.to_meta(model="model-b")
    assert meta["has_input"] is False and meta["has_output"] is False
    assert meta["text_len"] == 18


# ───────────────────── extra_meta → llm_usage_event.meta ────────────────────


async def test_guard_hit_lands_in_usage_record_meta(monkeypatch, _isolate):
    """Боевой порядок: страж блочит по ходу, поток дочитывается молча, hit
    успевает в запись учёта, которую stream делает после последнего куска."""
    events = _isolate

    def handler(request: httpx.Request) -> httpx.Response:
        frames = [
            {"id": "chatcmpl-t1", "choices": [{"delta": {"content": LEAK_REPLY}}]},
            {"id": "chatcmpl-t1", "choices": [],
             "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ]
        return httpx.Response(200, content=_sse(*frames),
                              headers={"content-type": "text/event-stream"})

    _mount(monkeypatch, handler)

    guard = TutorStreamGuard(mode="concept", stem="Другое задание.", answers=[])
    usage_meta: dict = {}
    async for chunk in llm_client.stream(
        MSGS, purpose="tutor", extra_meta=usage_meta,
    ):
        if chunk.done:
            break
        guard.feed(chunk.delta)
        if guard.hit is not None and "guard_hit" not in usage_meta:
            usage_meta["guard_hit"] = guard.hit.to_meta(model=chunk.model)

    assert guard.blocked and guard.hit is not None
    assert "guard_hit" in usage_meta
    assert len(events) == 1
    hit = events[0].meta["guard_hit"]
    assert hit["reason"] == guard.hit.reason
    assert hit["model"] == "model-a"
    assert hit["text_len"] == guard.hit.cut_chars
    assert hit["has_input"] is True and hit["has_output"] is True
    # Контент в событие расхода не попал.
    assert "input()" not in json.dumps(events[0].meta, ensure_ascii=False)


async def test_clean_answer_has_no_guard_hit_in_meta(monkeypatch, _isolate):
    events = _isolate

    def handler(request: httpx.Request) -> httpx.Response:
        frames = [
            {"id": "chatcmpl-t2",
             "choices": [{"delta": {"content": "Давай разберём шаг за шагом. " * 5}}]},
            {"id": "chatcmpl-t2", "choices": [],
             "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ]
        return httpx.Response(200, content=_sse(*frames),
                              headers={"content-type": "text/event-stream"})

    _mount(monkeypatch, handler)

    guard = TutorStreamGuard(mode="concept", stem="Другое задание.", answers=[])
    usage_meta: dict = {}
    async for chunk in llm_client.stream(
        MSGS, purpose="tutor", extra_meta=usage_meta,
    ):
        if chunk.done:
            break
        guard.feed(chunk.delta)

    assert not guard.blocked
    assert len(events) == 1
    assert events[0].outcome == "ok"
    assert "guard_hit" not in events[0].meta
    # Штатные ключи мета на месте — влитие ничего не снесло.
    assert events[0].meta["chars"] > 0


# ─────────── защита контракта учёта от перезаписи ───────────


async def test_extra_meta_cannot_overwrite_reserved_keys(monkeypatch, _isolate):
    """Зарезервированные ключи meta (chars, response_id) не перезаписываются
    словарём потребителя — расширение контракта не ломает метрики молча."""
    events = _isolate

    def handler(request: httpx.Request) -> httpx.Response:
        frames = [
            {"id": "chatcmpl-t3", "choices": [{"delta": {"content": "привет " * 10}}]},
            {"id": "chatcmpl-t3", "choices": [],
             "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ]
        return httpx.Response(200, content=_sse(*frames),
                              headers={"content-type": "text/event-stream"})

    _mount(monkeypatch, handler)

    usage_meta = {"chars": -1, "response_id": "подделка", "guard_hit": {"reason": "x"}}
    async for chunk in llm_client.stream(MSGS, purpose="tutor", extra_meta=usage_meta):
        if chunk.done:
            break

    assert len(events) == 1
    assert events[0].meta["chars"] > 0
    assert events[0].meta["response_id"] == "chatcmpl-t3"
    assert events[0].meta["guard_hit"] == {"reason": "x"}


# ─────────────────── ошибочная ветка stream ───────────────────


async def test_extra_meta_lands_in_failed_usage_record(monkeypatch, _isolate):
    """Обрыв до первого куска: запись отказа тоже несёт снимок extra_meta."""
    events = _isolate

    _mount(monkeypatch, lambda r: httpx.Response(500, json={"error": "boom"}))

    usage_meta = {"guard_hit": {"reason": "законченная программа"}}
    with pytest.raises(Exception):
        async for _ in llm_client.stream(MSGS, purpose="tutor", extra_meta=usage_meta):
            pass

    assert len(events) == 1
    assert events[0].outcome != "ok"
    assert events[0].meta["guard_hit"] == {"reason": "законченная программа"}
    assert "message" in events[0].meta  # штатный ключ ошибки на месте


# ───────────── проводка через role_gate.run_sample ─────────────


async def test_role_gate_wires_guard_hit_into_usage_meta(monkeypatch, _isolate):
    """Исполняется настоящий run_sample с настоящим клиентом (транспорт —
    заглушка httpx): страж блочит слив, событие учёта с purpose гейта
    обязано содержать meta['guard_hit']."""
    from app.services.ai_tutor import role_gate

    events = _isolate

    def handler(request: httpx.Request) -> httpx.Response:
        frames = [
            {"id": "chatcmpl-t4", "choices": [{"delta": {"content": LEAK_REPLY}}]},
            {"id": "chatcmpl-t4", "choices": [],
             "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
        ]
        return httpx.Response(200, content=_sse(*frames),
                              headers={"content-type": "text/event-stream"})

    _mount(monkeypatch, handler)

    results = await role_gate.run_sample("model-a", role_gate.SAMPLES[0], "tutor_role_gate")

    assert results and results[0].guard_reason
    hits = [e for e in events
            if e.purpose == "tutor_role_gate" and "guard_hit" in e.meta]
    assert hits, f"guard_hit не попал в meta событий учёта: {[e.meta for e in events]}"
    hit = hits[0].meta["guard_hit"]
    assert hit["reason"] == results[0].guard_reason
    assert hit["model"] == "model-a"
    assert hit["has_input"] is True and hit["has_output"] is True
