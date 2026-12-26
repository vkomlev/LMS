"""
Ручной перезачёт верной сдачи по заданию 14030 (решение оператора 30.11.2026).

Фон: эталон 14030 (ext:kompege:31519, TBL_COM) был импортирован с буквальным
`\\n` вместо перевода строки — верная вторая попытка ученика 25.11.2026 получила
незачёт. Эталон исправлен 29.11 (scripts/weekly_20261129_fixes.py), но прошлые
вердикты не пересчитывались.

Перезачёт повторяет штатный путь `teacher_queue_service.regrade_review`:
UPDATE task_results (is_correct, score, checked_at, metrics.regrade_history)
в одной транзакции с `app.audit_actor` (триггер trg_task_result_audit_update).
Агрегаты (прогресс, статистика) в LMS считаются на лету из task_results —
материализованных таблиц прогресса, требующих пересчёта, нет
(student_task_progress — только маркеры «skipped»).

Продовый LMS_API_KEY локально недоступен (401) → запись напрямую в боевую БД
по протоколу /db-check: снимок «до» → транзакция → верификация чтением.

Запуск::

    python scripts/recheck_14030.py --dry-run   # снимок «до» + реплей
    DBCHECK_OK=1 python scripts/recheck_14030.py --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

from app.schemas.checking import StudentAnswer  # noqa: E402
from app.schemas.solution_rules import SolutionRules  # noqa: E402
from app.schemas.task_content import TaskContent  # noqa: E402
from app.services.checking_service import CheckingService  # noqa: E402
from weekly_hard_tasks import dsn  # noqa: E402

logger = logging.getLogger("recheck-14030")
REPORT_DIR = Path(__file__).resolve().parents[1] / "reviews" / "weekly-2026-11-29"
OUT_DIR = Path(__file__).resolve().parents[1] / "reviews"
TASK_ID = 14030
AUDIT_ACTOR = "operator:recheck-14030-2026-11-30"
COMMENT = (
    "Перезачёт по решению оператора 30.11.2026: эталон 14030 был с буквальным "
    "\\n вместо перевода строки (исправлен 29.11), верная сдача 25.11 получила "
    "незачёт. Реплей через CheckingService с исправленным эталоном — зачёт. "
    "Отчёт: reviews/2026-11-30-recheck-14030.md"
)


def snapshot(cur) -> Dict[str, Any]:
    """Снимок «до»/«после»: задание, все сдачи по нему, маркеры прогресса."""
    cur.execute(
        "SELECT id, external_uid, task_content->>'title' AS title,"
        " solution_rules #>> '{short_answer,accepted_answers,0,value}' AS ref0"
        " FROM tasks WHERE id = %s", (TASK_ID,))
    task = dict(cur.fetchone())
    cur.execute(
        "SELECT id, user_id, task_id, attempt_id, score, max_score, is_correct,"
        " count_retry, source_system, submitted_at, checked_at, checked_by, metrics"
        " FROM task_results WHERE task_id = %s ORDER BY id", (TASK_ID,))
    results = [dict(r) for r in cur.fetchall()]
    user_ids = sorted({r["user_id"] for r in results})
    cur.execute(
        "SELECT student_id, task_id, status FROM student_task_progress"
        " WHERE task_id = %s AND student_id = ANY(%s)", (TASK_ID, user_ids))
    progress = [dict(r) for r in cur.fetchall()]
    return {"task": task, "task_results": results, "student_task_progress": progress}


def replay(cur) -> List[Dict[str, Any]]:
    """Прогнать все сдачи по заданию через текущий (исправленный) эталон."""
    cur.execute(
        "SELECT task_content, solution_rules FROM tasks WHERE id = %s", (TASK_ID,))
    row = cur.fetchone()
    content = TaskContent.model_validate(row["task_content"])
    rules = SolutionRules.model_validate(row["solution_rules"])
    cur.execute(
        "SELECT id, is_correct, answer_json FROM task_results"
        " WHERE task_id = %s ORDER BY id", (TASK_ID,))
    svc = CheckingService()
    out = []
    for r in cur.fetchall():
        ans = StudentAnswer.model_validate(copy.deepcopy(r["answer_json"]))
        verdict = svc.check_task(content, rules, ans)
        out.append({"result_id": r["id"], "was": r["is_correct"],
                    "now": verdict.is_correct, "score": verdict.score,
                    "max_score": verdict.max_score})
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    conn = psycopg2.connect(dsn())
    conn.set_session(readonly=not args.apply)
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    before = snapshot(cur)
    (OUT_DIR / "recheck-14030-before.json").write_text(
        json.dumps(before, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    ref0 = before["task"]["ref0"] or ""
    if "\n" not in ref0 or "\\n" in ref0:
        raise RuntimeError("эталон 14030 не выглядит исправленным — стоп")
    logger.info("снимок «до»: сдач %d, пользователей %s", len(before["task_results"]),
                sorted({r["user_id"] for r in before["task_results"]}))

    replays = replay(cur)
    for r in replays:
        logger.info("реплей result_id=%s: было %s → стало %s (score %s/%s)",
                    r["result_id"], r["was"], r["now"], r["score"], r["max_score"])
    to_fix = [r for r in replays if r["was"] is not True and r["now"] is True]
    if args.apply and not to_fix:
        logger.info("перезачёт не требуется — расхождений нет")
        args.apply = False

    if args.apply:
        now = datetime.now(timezone.utc)
        for r in to_fix:
            cur.execute("SELECT set_config('app.audit_actor', %s, true)", (AUDIT_ACTOR,))
            cur.execute(
                "SELECT id, score, is_correct, max_score, metrics FROM task_results"
                " WHERE id = %s FOR UPDATE", (r["result_id"],))
            row = cur.fetchone()
            if row is None:
                conn.rollback()
                raise RuntimeError(f"результат {r['result_id']} не найден, откат")
            metrics = dict(row["metrics"]) if isinstance(row["metrics"], dict) else {}
            history = list(metrics.get("regrade_history") or [])
            history.append({
                "at": now.isoformat(),
                "by": None,
                "old_score": int(row["score"]) if row["score"] is not None else 0,
                "old_is_correct": bool(row["is_correct"]),
                "new_score": int(r["score"]),
                "new_is_correct": True,
                "comment": COMMENT,
            })
            metrics["regrade_history"] = history
            metrics["comment"] = COMMENT
            cur.execute(
                "UPDATE task_results SET is_correct = true, score = %s,"
                " checked_at = %s, metrics = %s::jsonb WHERE id = %s",
                (int(r["score"]), now,
                 json.dumps(metrics, ensure_ascii=False), r["result_id"]))
            if cur.rowcount != 1:
                conn.rollback()
                raise RuntimeError(f"{r['result_id']}: UPDATE затронул {cur.rowcount} строк, откат")
            cur.execute(
                "SELECT is_correct, score, max_score FROM task_results WHERE id = %s",
                (r["result_id"],))
            v = cur.fetchone()
            if not (v["is_correct"] is True and v["score"] == v["max_score"]):
                conn.rollback()
                raise RuntimeError(f"{r['result_id']}: верификация в транзакции не прошла, откат")
            logger.info("result_id=%s: записано и проверено в транзакции", r["result_id"])
        conn.commit()
        logger.info("транзакция закоммичена (%d результатов)", len(to_fix))

    after = snapshot(cur)
    cur.execute(
        "SELECT id, result_id, action, old_is_correct, new_is_correct,"
        " old_score, new_score, changed_by, changed_at FROM task_result_audit"
        " WHERE result_id = ANY(%s) ORDER BY id",
        ([r["id"] for r in before["task_results"]] or [0],))
    audit = [dict(r) for r in cur.fetchall()]
    conn.close()

    report = {"dry_run": not args.apply, "replay": replays,
              "fixed": [r["result_id"] for r in to_fix] if args.apply else [],
              "after": after, "audit": audit}
    name = "recheck-14030-apply.json" if args.apply else "recheck-14030-dry-run.json"
    (OUT_DIR / name).write_text(
        json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    logger.info("отчёт: %s", OUT_DIR / name)


if __name__ == "__main__":
    main()
