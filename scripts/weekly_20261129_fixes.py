"""
Правки по недельному разбору трудных заданий 26.10–29.11.2026.

* **14030, 14031** (Демоверсия ЕГЭ-2027, задание 25, TBL_COM): эталон в
  `short_answer.accepted_answers` импортирован с БУКВАЛЬНЫМ `\\n` вместо
  перевода строки — сдача с реальными переводами строк совпасть не может.
  Ученик 25.11.2026 сдал точно верный ответ на 14030 и получил незачёт.
  Содержание эталонов пересчитано решателем и верно; правим только
  представление: `\\n` → настоящий перевод строки.

Продовый LMS_API_KEY локально недоступен (401), поэтому запись — напрямую
в боевую БД по протоколу /db-check (снимок «до» → транзакция → верификация
чтением). Правила перед записью валидируются схемой SolutionRules, прошлые
сдачи учеников прогоняются через CheckingService (реплей).

Запуск::

    python scripts/weekly_20261129_fixes.py --dry-run   # было → стало + реплей сдач
    DBCHECK_OK=1 python scripts/weekly_20261129_fixes.py --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import logging
import sys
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

logger = logging.getLogger("weekly-2026-11-29")
REPORT_DIR = Path(__file__).resolve().parents[1] / "reviews" / "weekly-2026-11-29"

TASK_IDS = (14030, 14031)


def fix_rules(rules: Dict[str, Any]) -> Dict[str, Any]:
    """Заменить буквальный `\\n` на перевод строки в принимаемых ответах."""
    rules = copy.deepcopy(rules)
    for ans in rules["short_answer"]["accepted_answers"]:
        if "\\n" in ans["value"]:
            ans["value"] = ans["value"].replace("\\n", "\n")
    return rules


def replay(current: Dict[str, Any], rules_dict: Dict[str, Any],
           subs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Прогнать прошлые сдачи учеников через новые правила."""
    svc = CheckingService()
    content = TaskContent.model_validate(current["task_content"])
    rules = SolutionRules.model_validate(rules_dict)
    out = []
    for s in subs:
        ans = StudentAnswer.model_validate(copy.deepcopy(s["answer_json"]))
        try:
            verdict = svc.check_task(content, rules, ans).is_correct
        except Exception as exc:  # отчёт о сбое, а не молчание
            logger.warning("сдача %s не проверилась: %s", s["id"], exc)
            verdict = f"error: {exc}"
        out.append({"result_id": s["id"], "was": s["is_correct"], "now": verdict})
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    g = parser.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    subs = json.loads((REPORT_DIR / "subs.json").read_text(encoding="utf-8"))

    conn = psycopg2.connect(dsn())
    conn.set_session(readonly=not args.apply)
    cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)

    report = []
    for task_id in TASK_IDS:
        cur.execute("SELECT id, task_content, solution_rules FROM tasks WHERE id = %s", (task_id,))
        row = cur.fetchone()
        if row is None:
            raise RuntimeError(f"задание {task_id} не найдено")
        current = {"task_content": row["task_content"], "solution_rules": row["solution_rules"]}
        (REPORT_DIR / f"before_{task_id}.json").write_text(
            json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")

        new_rules = fix_rules(current["solution_rules"])
        SolutionRules.model_validate(new_rules)  # валидация до записи
        values = [a["value"] for a in new_rules["short_answer"]["accepted_answers"]]
        if not all("\n" in v and "\\n" not in v for v in values):
            raise RuntimeError(f"{task_id}: после правки эталон не выглядит многострочным")

        entry: Dict[str, Any] = {"id": task_id,
                                 "replay": replay(current, new_rules, subs.get(str(task_id), []))}
        logger.info("id=%s: реплей сдач %s", task_id,
                    [(r["was"], r["now"]) for r in entry["replay"]])

        if args.apply:
            cur.execute(
                "UPDATE tasks SET solution_rules = %s::jsonb, updated_at = now() WHERE id = %s",
                (json.dumps(new_rules, ensure_ascii=False), task_id))
            if cur.rowcount != 1:
                conn.rollback()
                raise RuntimeError(f"{task_id}: UPDATE затронул {cur.rowcount} строк, откат")
            cur.execute(
                "SELECT solution_rules #>> '{short_answer,accepted_answers,0,value}' FROM tasks"
                " WHERE id = %s", (task_id,))
            stored = cur.fetchone()[0]
            entry["after_ok"] = "\n" in stored and "\\n" not in stored
            if not entry["after_ok"]:
                conn.rollback()
                raise RuntimeError(f"{task_id}: верификация в транзакции не прошла, откат")
            conn.commit()
            logger.info("id=%s: записано и проверено чтением", task_id)
        report.append(entry)

    conn.close()
    name = "apply.json" if args.apply else "dry_run.json"
    (REPORT_DIR / name).write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                   encoding="utf-8")
    logger.info("отчёт: %s", REPORT_DIR / name)


if __name__ == "__main__":
    main()
