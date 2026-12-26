"""
Точечные правки по недельному разбору трудных заданий 29.11–07.12.2026 (tsk-1607).

Что правим (все — представление условия/эталона, смысл и ответ не меняются):

* **2101** (курс 1941): эталон «А280» кириллицей, 5 учеников набирают латинскую A
  (визуально неотличима) — добавляем принимаемый ответ `a280`.

* **8309** (курс 1314): условие просит «2-4 слова» про категорию, в которой есть и
  часовые пояса, и даты на стыке суток; эталон — дословная формулировка из урока.
  6 из 7 учеников ответили по существу и получили незачёт; одна ученица написала
  в помощь «Не согласна, что ответ не принимается». Добавляем варианты,
  каноническая формула остаётся первой и главной.

Прод-LMS_API_KEY локально недоступен — запись идёт напрямую в боевую БД по
протоколу /db-check (снимок «до» → план → транзакция → верификация чтением →
реплей сдач через CheckingService). Правила валидируются схемой SolutionRules.

Запуск::

    python scripts/weekly_20261207_fixes.py --dry-run
    DBCHECK_OK=1 python scripts/weekly_20261207_fixes.py --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import psycopg2  # noqa: E402
import psycopg2.extras  # noqa: E402

from app.schemas.checking import StudentAnswer  # noqa: E402
from app.schemas.solution_rules import SolutionRules  # noqa: E402
from app.schemas.task_content import TaskContent  # noqa: E402
from app.services.checking_service import CheckingService  # noqa: E402
from weekly_hard_tasks import dsn  # noqa: E402

logger = logging.getLogger("weekly-2026-12-07")
REPORT_DIR = Path(__file__).resolve().parents[1] / "reviews" / "weekly-2026-12-07"


def add_answers(rules: Dict[str, Any], answers: list[str]) -> Dict[str, Any]:
    """Дописать принимаемые ответы, не трогая уже существующие и их порядок."""
    rules = copy.deepcopy(rules)
    accepted = rules["short_answer"]["accepted_answers"]
    have = {a["value"] for a in accepted}
    for value in answers:
        if value not in have:
            accepted.append({"score": 1, "value": value})
    return rules


#: задание → (принимаемые ответы, чем проверяем после правки)
FIXES: Dict[int, Dict[str, Any]] = {
    2101: {
        "add": ["a280"],
        "should_pass": ["А280", "a280", "A280"],
        "should_fail": ["Б120", "280"],
    },
    8309: {
        "add": ["часовые пояса", "ошибки часовых поясов", "часовой пояс",
                "даты на стыке суток"],
        "should_pass": ["часовые пояса", "ошибки часовых поясов", "Даты на стыке суток.",
                        "часовые пояса и даты на стыке суток"],
        "should_fail": ["электронное письмо"],
    },
}


def replay(content: TaskContent, rules: SolutionRules, values: list[str]) -> list[Dict[str, Any]]:
    svc = CheckingService()
    out = []
    for value in values:
        ans = StudentAnswer.model_validate({"type": content.type, "response": {"value": value}})
        try:
            verdict = svc.check_task(content, rules, ans).is_correct
        except Exception as exc:  # noqa: BLE001 — отчёт о сбое, а не молчание
            logger.warning("значение %r не проверилось: %s", value[:40], exc)
            verdict = f"error: {exc}"
        out.append({"value": value[:120], "is_correct": verdict})
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true")
    group.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)

    conn = psycopg2.connect(dsn())
    conn.set_session(readonly=not args.apply)
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    report = []
    for task_id, fix in FIXES.items():
        cur.execute("SELECT id, task_content, solution_rules, updated_at FROM tasks WHERE id = %s",
                    (task_id,))
        row = cur.fetchone()
        if row is None:
            raise RuntimeError(f"задание {task_id} не найдено")
        current = {"task_content": row["task_content"], "solution_rules": row["solution_rules"]}
        (REPORT_DIR / f"before_{task_id}.json").write_text(
            json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")

        content = TaskContent.model_validate(current["task_content"])
        old_rules = SolutionRules.model_validate(current["solution_rules"])
        new_rules_dict = add_answers(current["solution_rules"], fix["add"])
        new_rules = SolutionRules.model_validate(new_rules_dict)  # валидация до записи

        baseline = {
            "should_pass": replay(content, old_rules, fix["should_pass"]),
            "should_fail": replay(content, old_rules, fix["should_fail"]),
        }
        after = {
            "should_pass": replay(content, new_rules, fix["should_pass"]),
            "should_fail": replay(content, new_rules, fix["should_fail"]),
        }
        bad = [x for x in after["should_pass"] if x["is_correct"] is not True] + \
              [x for x in after["should_fail"] if x["is_correct"] is not False]
        if bad:
            raise RuntimeError(f"{task_id}: после правки реплей неверен: {bad}")

        entry: Dict[str, Any] = {
            "id": task_id,
            "added": fix["add"],
            "baseline": baseline,
            "after": after,
        }
        logger.info("id=%s: было %s, стало %s", task_id,
                    [x["is_correct"] for x in baseline["should_pass"]],
                    [x["is_correct"] for x in after["should_pass"]])

        if args.apply:
            cur.execute(
                "UPDATE tasks SET solution_rules = %s::jsonb, updated_at = now() WHERE id = %s",
                (json.dumps(new_rules_dict, ensure_ascii=False), task_id))
            if cur.rowcount != 1:
                conn.rollback()
                raise RuntimeError(f"{task_id}: UPDATE затронул {cur.rowcount} строк, откат")
            cur.execute(
                "SELECT solution_rules->'short_answer'->'accepted_answers', updated_at"
                " FROM tasks WHERE id = %s", (task_id,))
            stored, updated_at = cur.fetchone()
            wanted = [a["value"] for a in new_rules_dict["short_answer"]["accepted_answers"]]
            entry["after_ok"] = [a["value"] for a in stored] == wanted
            if not entry["after_ok"]:
                conn.rollback()
                raise RuntimeError(f"{task_id}: верификация в транзакции не прошла, откат")
            conn.commit()
            logger.info("id=%s: записано и проверено чтением (updated_at=%s)", task_id, updated_at)
        report.append(entry)

    conn.close()
    name = "apply.json" if args.apply else "dry_run.json"
    (REPORT_DIR / name).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    logger.info("отчёт: %s", REPORT_DIR / name)


if __name__ == "__main__":
    main()
