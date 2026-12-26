"""tsk-990: замер эффекта черновика отзыва (scripts/measure_feedback_effect_tsk990.py).

Покрывает:
- summarize_period: агрегация сырых строк агрегата (чистая функция);
- разбивка по срезам draft_source/draft_edited, включая «none» и «unknown»;
- MEASURE_SQL выполняется на тестовой БД (read-only SELECT, пустой результат —
  валидный отчёт).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from measure_feedback_effect_tsk990 import (  # noqa: E402
    MEASURE_SQL,
    MIN_COMMENT_CHARS,
    period_to_dict,
    render_text,
    summarize_period,
)

# (total, with_comment, with_rubric, rubric_with_comment,
#  draft_source, draft_edited, slice_with_comment)
ROWS = [
    (4, 3, 4, 3, "llm", "true", 3),
    (2, 1, 2, 1, "llm", "false", 1),
    (3, 1, 3, 1, "rubric", "true", 1),
    (1, 0, 0, 0, None, None, 0),
]


def test_summarize_totals_and_rubric_share() -> None:
    stat = summarize_period("llm_layer", "2026-10-21", None, ROWS)
    assert stat.total == 10
    assert stat.with_comment == 5
    assert stat.rubric_total == 9
    assert stat.rubric_with_comment == 5
    d = period_to_dict(stat)
    assert d["comment_share_pct"] == 50.0
    assert d["rubric_comment_share_pct"] == pytest.approx(55.6)


def test_summarize_slices_group_nulls_and_unknown() -> None:
    stat = summarize_period("p", None, None, ROWS + [(1, 1, 1, 1, "llm", "garbage", 1)])
    assert stat.slices["none/edited=unknown"] == {"total": 1, "with_comment": 0}
    assert stat.slices["llm/edited=unknown"] == {"total": 1, "with_comment": 1}
    assert stat.slices["rubric/edited=true"]["total"] == 3


def test_render_text_shows_period_and_threshold() -> None:
    stat = summarize_period("base", None, "2026-10-07", ROWS)
    out = render_text([stat])
    assert "base" in out and "2026-10-07" in out
    assert str(MIN_COMMENT_CHARS) in out


@pytest.mark.asyncio
async def test_measure_sql_counts_seeded_rows(db) -> None:
    """Метрика считается на реальных данных: порог 60 символов, checked_by
    обязателен, рубрика = непустой массив items, NULL-метрики не падают."""
    from tests.test_grade_endpoint_y4 import (
        _pick_or_create_task,
        _setup_student_with_email,
    )

    student_id, _ = await _setup_student_with_email(db)
    task_id, _ = await _pick_or_create_task(db)
    rubric = {"rubric_review": {"items": [{"title": "Пункт", "met": "yes"}]}}
    comment_59 = "x" * 59
    comment_60 = "y" * 60
    rows = [
        # (metrics, code_review, checked_by, ожидание: counted/comment/rubric)
        ({"comment": comment_59}, rubric, student_id),          # 1/0/1
        ({"comment": comment_60}, rubric, student_id),          # 1/1/1
        (None, None, student_id),                               # 1/0/0
        ({"comment": comment_60}, None, student_id),            # 1/1/0
        ({"comment": comment_60, "feedback": {"draft_source": "llm", "draft_edited": True}},
         {"rubric_review": {"items": []}}, student_id),         # 1/1/0 (items пуст)
        ({"comment": comment_60}, rubric, None),                # исключён (checked_by NULL)
    ]
    for metrics, code_review, checked_by in rows:
        await db.execute(
            text(
                "INSERT INTO task_results (user_id, task_id, score, metrics, code_review, "
                "checked_by, checked_at, submitted_at, received_at) "
                "VALUES (:uid, :tid, 1, CAST(:m AS jsonb), CAST(:cr AS jsonb), :cb, "
                "CAST('2020-06-01' AS timestamptz), now(), now())"
            ),
            {
                "uid": student_id, "tid": task_id,
                "m": json.dumps(metrics), "cr": json.dumps(code_review),
                "cb": checked_by,
            },
        )
    got = (
        await db.execute(
            text(MEASURE_SQL), {"min_chars": MIN_COMMENT_CHARS,
                                "since": "2020-05-01", "until": "2020-07-01"}
        )
    ).all()
    stat = summarize_period("seeded", None, None, got)
    assert stat.total == 5
    assert stat.with_comment == 3
    assert stat.rubric_total == 2
    assert stat.rubric_with_comment == 1
    assert stat.slices["none/edited=unknown"]["total"] == 4
    assert stat.slices["llm/edited=true"]["total"] == 1
