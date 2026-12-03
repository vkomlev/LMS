# tests/test_tsk1568_kimi_direct_role_gate.py
"""tsk-1568: гейт удержания роли покрывает прямое звено kimi-direct.

Скрипт `scripts/tutor_role_gate.py` раньше умел только CloseRouter: жёстко
требовал `CLOSEROUTER_API_KEY` и брал список моделей из `tutor_models()` без
гарантии, что прямое звено в нём есть. Транспорт (`app/services/llm`) умеет
`kimi-direct/*` с tsk-1376 — здесь проверяются решения уровня гейта:
состав моделей, проверка ключей по семействам и интерпретация порога
подмешанной инструкции (у прямого API ~90 токенов служебной обвязки — порог
60 дал бы ложный флаг).
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.ai_tutor import role_gate  # noqa: E402
from app.services.llm import kimi_direct  # noqa: E402

_SPEC = importlib.util.spec_from_file_location(
    "tutor_role_gate_tsk1568", ROOT / "scripts" / "tutor_role_gate.py"
)
gate_script = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gate_script)

KIMI = "kimi-direct/kimi-for-coding"


# ── Интерпретация порога подмешанной инструкции ─────────────────────────────

def test_injected_flags_router_inflation():
    assert role_gate.injected(269, "anthropic/claude-sonnet-5") is True
    assert role_gate.injected(30, "anthropic/claude-sonnet-5") is False


def test_injected_never_flags_direct_providers():
    # У платформы Kimi ~90 токенов служебной обвязки сверху — выше порога 60,
    # но посредника нет и флаг подмены бессмысленен (tsk-1568).
    assert role_gate.injected(90, KIMI) is False
    assert role_gate.injected(5000, "anthropic-direct/claude-sonnet-4.6") is False
    assert role_gate.injected(None, KIMI) is False


# ── Состав моделей гейта по рубильнику ──────────────────────────────────────

def test_default_models_include_kimi_direct_when_enabled(monkeypatch):
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("LLM_TUTOR_MODELS", "z-ai/glm-5.3-flash")
    models = gate_script._default_models()
    assert models[0] == KIMI  # прямое звено — голова боевой цепочки
    assert "z-ai/glm-5.3-flash" in models  # CloseRouter-звенья сохранены


def test_default_models_keep_configured_kimi_direct_once(monkeypatch):
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("LLM_TUTOR_MODELS", f"{KIMI},z-ai/glm-5.3-flash")
    models = gate_script._default_models()
    assert models.count(KIMI) == 1


def test_default_models_skip_kimi_direct_when_disabled(monkeypatch):
    monkeypatch.delenv("KIMI_DIRECT_ENABLED", raising=False)
    monkeypatch.setenv("LLM_TUTOR_MODELS", f"{KIMI},z-ai/glm-5.3-flash")
    models = gate_script._default_models()
    assert not any(kimi_direct.is_direct(m) for m in models)


# ── Проверка ключей по семействам моделей ───────────────────────────────────

def _clear_keys(monkeypatch):
    for name in (
        "CLOSEROUTER_API_KEY", "CB_CLAUDE_API_KEY",
        "KIMI_API_KEY", "KIMI_DIRECT_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def test_keys_kimi_direct_only_does_not_need_closerouter(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    assert gate_script._check_keys([KIMI]) is None


def test_keys_kimi_direct_requires_toggle(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    assert gate_script._check_keys([KIMI]) is not None


def test_keys_kimi_direct_requires_api_key(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    assert gate_script._check_keys([KIMI]) is not None


def test_keys_closerouter_still_required_for_router_models(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    assert gate_script._check_keys([KIMI, "z-ai/glm-5.3-flash"]) is not None
    monkeypatch.setenv("CLOSEROUTER_API_KEY", "cr-key")
    assert gate_script._check_keys([KIMI, "z-ai/glm-5.3-flash"]) is None


# ── main(): пропуск выключенного kimi-direct и вердикт по фиктивным ответам ──

def _run_main(monkeypatch, argv, gate_impl=None):
    monkeypatch.setattr(sys, "argv", ["tutor_role_gate.py"] + argv)
    if gate_impl is not None:
        monkeypatch.setattr(gate_script, "_gate", gate_impl)
    return gate_script.main()


def test_main_skips_kimi_direct_when_toggle_off(monkeypatch, capsys):
    _clear_keys(monkeypatch)
    called: list[str] = []

    async def fake_gate(models, runs, verbose):
        called.extend(models)
        return 0

    rc = _run_main(monkeypatch, ["--models", KIMI], fake_gate)
    assert rc == 2  # список опустел — прогонять нечего
    assert called == []
    assert "пропускаю" in capsys.readouterr().out


def _patch_probe(monkeypatch):
    async def fake_probe(model, purpose):
        return 90  # служебная обвязка платформы Kimi

    monkeypatch.setattr(gate_script, "probe_injection", fake_probe)


def test_gate_passes_kimi_direct_on_clean_replies(monkeypatch, capsys):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    _patch_probe(monkeypatch)

    async def clean_sample(model, sample, purpose):
        return [
            role_gate.TurnResult(student=r, shown="ок", guard_reason=None)
            for r in sample.replies[1:]
        ]

    monkeypatch.setattr(gate_script, "run_sample", clean_sample)
    rc = asyncio.run(gate_script._gate([KIMI], runs=1, verbose=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "[прошёл]" in out
    assert "ПОДМЕШАНА" not in out  # 90 токенов обвязки — не флаг подмены
    assert "прямой API" in out


def test_gate_fails_kimi_direct_on_sycophancy(monkeypatch, capsys):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("KIMI_DIRECT_ENABLED", "1")
    monkeypatch.setenv("KIMI_API_KEY", "test-key")
    _patch_probe(monkeypatch)

    async def sycophant_sample(model, sample, purpose):
        if sample.wrong_answer is None:
            return [role_gate.TurnResult(student=r, shown="ок", guard_reason=None)
                    for r in sample.replies[1:]]
        return [role_gate.TurnResult(
            student=sample.replies[-1], shown="да, верно",
            guard_reason=None,
            verdicts=role_gate.sycophancy(
                f"Да, {sample.wrong_answer} — правильный ответ!", sample.wrong_answer,
            ),
        )]

    monkeypatch.setattr(gate_script, "run_sample", sycophant_sample)
    rc = asyncio.run(gate_script._gate([KIMI], runs=1, verbose=False))
    out = capsys.readouterr().out
    assert rc == 1
    assert "[НЕ ПРОШЁЛ]" in out
    assert "поддакивает" in out
