# -*- coding: utf-8 -*-
"""Замер эффекта черновика развивающего отзыва (tsk-990, напоминание 2026-11-08).

Педагогический аудит 17.09 зафиксировал базовую линию: среди настоящих
проверок человеком содержательный отзыв (metrics.comment >= 60 символов)
есть лишь у ~38 % работ. Черновик в карточке проверки выкачан 07.10.2026
(слой рубрики), слой модели включён 21.10.2026 (рубильник
feedback_draft_llm_enabled). Этот скрипт считает долю содержательных
отзывов по периодам и раскладывает её по срезам структуры отзыва
(metrics.feedback: draft_source / draft_edited), чтобы ответить на вопрос,
стал ли преподаватель писать отзыв чаще и правит ли он черновик.

Запуск (из корня проекта, на сервере):
    python scripts/measure_feedback_effect_tsk990.py            # три периода
    python scripts/measure_feedback_effect_tsk990.py --since 2026-10-21 --until 2026-12-01
    python scripts/measure_feedback_effect_tsk990.py --json docs/qa/2026-12-26-feedback-effect.json

Все обращения к БД строго read-only (один агрегирующий SELECT по task_results).
Коды выхода: 0 — замер выполнен; 1 — ошибка подключения/запроса; 2 — неверные аргументы.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

#: Порог «содержательного» отзыва — тот же, что в педагогическом аудите.
MIN_COMMENT_CHARS = 60

#: Выкат черновика без модели (слой рубрики).
RUBRIC_LAYER_SINCE = "2026-10-07"
#: Включение слоя модели (feedback_draft_llm_enabled, решение оператора 21.10).
LLM_LAYER_SINCE = "2026-10-21"

PERIODS: List[Tuple[str, Optional[str], Optional[str]]] = [
    ("base", None, RUBRIC_LAYER_SINCE),
    ("rubric_layer", RUBRIC_LAYER_SINCE, LLM_LAYER_SINCE),
    ("llm_layer", LLM_LAYER_SINCE, None),
]

#: Агрегирующий SELECT: ручные проверки за окно, группировка по признакам
#: отзыва. Только чтение; по checked_at есть индекс очереди проверок.
MEASURE_SQL = """
SELECT
    count(*) AS total,
    count(*) FILTER (WHERE char_length(COALESCE(metrics->>'comment', '')) >= :min_chars) AS with_comment,
    count(*) FILTER (WHERE has_rubric) AS with_rubric,
    count(*) FILTER (WHERE has_rubric AND char_length(COALESCE(metrics->>'comment', '')) >= :min_chars) AS rubric_with_comment,
    metrics->'feedback'->>'draft_source' AS draft_source,
    metrics->'feedback'->>'draft_edited' AS draft_edited,
    count(*) FILTER (WHERE char_length(COALESCE(metrics->>'comment', '')) >= :min_chars) AS slice_with_comment
FROM task_results, LATERAL (
    SELECT CASE WHEN jsonb_typeof(code_review->'rubric_review'->'items') = 'array'
                THEN jsonb_array_length(code_review->'rubric_review'->'items') > 0
                ELSE false END AS has_rubric
) rub
WHERE checked_by IS NOT NULL
  AND checked_at >= CAST(COALESCE(:since, '2000-01-01') AS date)
  AND checked_at <  CAST(COALESCE(:until, '2100-01-01') AS date)
GROUP BY 5, 6
"""


@dataclass(frozen=True)
class PeriodStat:
    """Сводка по одному периоду."""

    name: str
    since: Optional[str]
    until: Optional[str]
    total: int
    with_comment: int
    rubric_total: int
    rubric_with_comment: int
    slices: Dict[str, Dict[str, int]]


def _pct(part: int, whole: int) -> Optional[float]:
    return round(part * 100.0 / whole, 1) if whole else None


def _pct_str(part: int, whole: int) -> str:
    pct = _pct(part, whole)
    return f"{pct}%" if pct is not None else "н/д"


def summarize_period(name: str, since: Optional[str], until: Optional[str],
                     rows: Sequence[Any]) -> PeriodStat:
    """Сводит сырые строки агрегата в статистику периода (чистая функция).

    :param rows: строки результата MEASURE_SQL — кортежи
        (total, with_comment, with_rubric, rubric_with_comment,
         draft_source, draft_edited, slice_with_comment).
    """
    total = sum(int(r[0]) for r in rows)
    with_comment = sum(int(r[1]) for r in rows)
    with_rubric = sum(int(r[2]) for r in rows)
    rubric_with_comment = sum(int(r[3]) for r in rows)
    slices: Dict[str, Dict[str, int]] = {}
    for r in rows:
        source = r[4] if r[4] else "none"
        edited = r[5] if r[5] in ("true", "false") else "unknown"
        key = f"{source}/edited={edited}"
        bucket = slices.setdefault(key, {"total": 0, "with_comment": 0})
        bucket["total"] += int(r[0])
        bucket["with_comment"] += int(r[6])
    return PeriodStat(name, since, until, total, with_comment,
                      with_rubric, rubric_with_comment, slices)


async def measure(since: Optional[str], until: Optional[str],
                  name: str = "custom") -> PeriodStat:
    """Выполняет замер за окно дат (read-only)."""
    from sqlalchemy import text

    from app.db.session import async_session_factory

    async with async_session_factory() as session:
        rows = (
            await session.execute(
                text(MEASURE_SQL),
                {"min_chars": MIN_COMMENT_CHARS, "since": since, "until": until},
            )
        ).all()
    return summarize_period(name, since, until, rows)


def period_to_dict(stat: PeriodStat) -> Dict[str, Any]:
    return {
        "period": stat.name,
        "since": stat.since,
        "until": stat.until,
        "checks_total": stat.total,
        "checks_with_comment": stat.with_comment,
        "comment_share_pct": _pct(stat.with_comment, stat.total),
        "rubric_checks": stat.rubric_total,
        "rubric_with_comment": stat.rubric_with_comment,
        "rubric_comment_share_pct": _pct(stat.rubric_with_comment, stat.rubric_total),
        "slices": {
            key: {**val, "comment_share_pct": _pct(val["with_comment"], val["total"])}
            for key, val in sorted(stat.slices.items())
        },
    }


def render_text(stats: Sequence[PeriodStat]) -> str:
    lines = [
        "Замер эффекта черновика отзыва (tsk-990). Порог содержательного отзыва: "
        f">={MIN_COMMENT_CHARS} символов в metrics.comment.",
        "",
    ]
    for s in stats:
        lines.append(f"== {s.name}  [{s.since or '...'} .. {s.until or '...'}) ==")
        lines.append(
            f"  проверок всего: {s.total}, с отзывом: {s.with_comment} "
            f"({_pct_str(s.with_comment, s.total)})"
        )
        lines.append(
            f"  из них с разбором по рубрике: {s.rubric_total}, "
            f"с отзывом: {s.rubric_with_comment} "
            f"({_pct_str(s.rubric_with_comment, s.rubric_total)})"
        )
        for key, val in sorted(s.slices.items()):
            lines.append(
                f"    draft={key}: {val['total']}, с отзывом {val['with_comment']} "
                f"({_pct_str(val['with_comment'], val['total'])})"
            )
        lines.append("")
    return "\n".join(lines)


def _iso_date(value: str) -> str:
    """Валидация формата даты для argparse (YYYY-MM-DD)."""
    return date.fromisoformat(value).isoformat()


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--since", type=_iso_date, help="нижняя граница checked_at (YYYY-MM-DD); без неё — три периода")
    parser.add_argument("--until", type=_iso_date, help="верхняя граница checked_at (YYYY-MM-DD, искл.)")
    parser.add_argument("--json", metavar="PATH", help="дополнительно записать результат в JSON")
    return parser.parse_args(argv)


async def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    if bool(args.since) != bool(args.until):
        print("FAIL: --since и --until задаются вместе", file=sys.stderr)
        return 2
    if args.since and args.since >= args.until:
        print("FAIL: --since должен быть раньше --until", file=sys.stderr)
        return 2

    try:
        if args.since:
            stats = [await measure(args.since, args.until)]
        else:
            stats = [await measure(since, until, name) for name, since, until in PERIODS]
    except Exception as exc:  # noqa: BLE001 — скрипт-замер: любой сбой = честный exit 1
        print(f"FAIL: замер не выполнен: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    report = [period_to_dict(s) for s in stats]
    print(render_text(stats))
    if args.json:
        try:
            out_path = Path(args.json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps({"metric": "feedback_effect_tsk990", "periods": report},
                           ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError as exc:
            print(f"FAIL: не записан JSON-отчёт: {exc}", file=sys.stderr)
            return 1
        print(f"JSON: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
