"""tsk-1604: пересчёт устаревших незачётов по 5 заданиям (решение оператора 07.12).

Повод — еженедельный чек stale-verdicts: работы расходятся с нынешними эталонами.
Разобраны восемь заданий; пересчитываем пять, где расхождение формальное
(регистр, кириллица, допустимый второй вариант ответа):

  4809 — условие Фано: эталон 15 проверен перебором, свободных слов ровно 15;
  4786, 2337 — ID магазина: эталон содержит m9/M9/М9 и M20/М20;
  272  — список с повтором: эталон принимает два варианта;
  4818 — двоичная запись: эталон принимает с 0b и без.

Задание 187 (24 работы): проверено отдельно — эталон расширять не нужно, движок
уже принимает верные ответы в табличной форме (24 из 40 проходят, включая вариант
с точкой в конце). Остальные 16 — реально неверные ответы («4» вместо «3»,
опечатка «не делиться») или техническая отправка SA_COM в задание TBL_COM.
Задание 5640 — ручная проверка (задание на код), не автопересчёт.

Вердикт не выдумывается: каждая работа прогоняется через
`CheckingService.check_task` — тот же код, что на приёме ответа. В базу пишется
только то, что вернул движок, и только если он подтверждает зачёт.

Протокол /db-check: dry-run по умолчанию, сверка состояния «до», одна транзакция,
проверка числа строк, верификация до коммита, пересчёт student_course_state.

Запуск (из корня LMS):
  python scripts/tsk1604_regrade_stale_verdicts.py
  DBCHECK_OK=1 python scripts/tsk1604_regrade_stale_verdicts.py --apply
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(PROJECT_ROOT / ".env")

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.schemas.checking import StudentAnswer  # noqa: E402
from app.schemas.task_content import TaskContent  # noqa: E402
from app.services.checking_service import CheckingService  # noqa: E402
from app.services.learning_engine_service import LearningEngineService  # noqa: E402

TASK_IDS = (4809, 4786, 2337, 272, 4818, 187)
CHECKED_BY = 0
VERDICT_COMMENT = (
    "Пересчёт после уточнения правил проверки (tsk-1604, 07.12): "
    "ответ совпадает с нынешним эталоном"
)

SQL_CANDIDATES = text("""
    SELECT tr.id, tr.task_id, tr.user_id, tr.score, tr.max_score, tr.is_correct,
           tr.checked_by, tr.answer_json, t.task_content, t.solution_rules,
           t.max_score AS task_max_score, t.course_id
    FROM task_results tr
    JOIN tasks t ON t.id = tr.task_id
    WHERE tr.task_id = ANY(:task_ids)
      AND tr.is_correct = false
      AND tr.score = 0
      AND tr.checked_by IS NULL
    ORDER BY tr.task_id, tr.id
""")


async def run(apply: bool) -> int:
    settings = Settings()
    engine = create_async_engine(settings.database_url, echo=False)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    service = CheckingService()
    learning = LearningEngineService()
    print(f"Режим: {'ЗАПИСЬ' if apply else 'DRY-RUN'}")

    try:
        async with factory() as db:
            rows = (await db.execute(SQL_CANDIDATES, {"task_ids": list(TASK_IDS)})).mappings().all()
            print(f"кандидатов: {len(rows)}")

            planned: dict[int, tuple[int, int, int]] = {}
            skipped: list[tuple[int, int, str]] = []
            for row in rows:
                rid, tid = int(row["id"]), int(row["task_id"])
                try:
                    content = TaskContent.model_validate(row["task_content"])
                    rules = service.build_solution_rules(
                        row["solution_rules"], fallback_max_score=row["task_max_score"] or 1
                    )
                    result = service.check_task(
                        content, rules, StudentAnswer.model_validate(row["answer_json"])
                    )
                except Exception as exc:  # noqa: BLE001 — одна битая работа не рушит прогон
                    skipped.append((rid, tid, f"движок не разобрал: {exc.__class__.__name__}"))
                    continue
                if result.is_correct is not True:
                    skipped.append((rid, tid, "движок не подтверждает зачёт"))
                    continue
                planned[rid] = (int(result.score), int(result.max_score), tid)

            by_task: dict[int, int] = {}
            for _score, _max_score, tid in planned.values():
                by_task[tid] = by_task.get(tid, 0) + 1
            print("к пересчёту:", len(planned), "по заданиям:", dict(sorted(by_task.items())))
            print("пропущено:", len(skipped))
            for rid, tid, why in skipped[:12]:
                print(f"  работа {rid} (задание {tid}): {why}")

            if not apply or not planned:
                print("DRY-RUN: ничего не записано." if not apply else "нечего пересчитывать.")
                await db.rollback()
                return 0

            now = datetime.now(timezone.utc)
            for rid, (score, _max_score, _tid) in planned.items():
                res = await db.execute(
                    text(
                        "UPDATE task_results SET is_correct = true, score = :s,"
                        " checked_at = :now, checked_by = :by,"
                        " metrics = CASE WHEN jsonb_typeof(metrics) = 'object' THEN metrics ELSE '{}'::jsonb END"
                        "   || jsonb_build_object('comment', CAST(:c AS text))"
                        " WHERE id = :id AND is_correct = false AND score = 0 AND checked_by IS NULL"
                    ),
                    {"s": score, "now": now, "by": CHECKED_BY, "c": VERDICT_COMMENT, "id": rid},
                )
                if res.rowcount != 1:
                    raise RuntimeError(f"работа {rid}: обновлено {res.rowcount} строк вместо 1")

            course_ids = sorted({int(r["course_id"]) for r in rows if int(r["id"]) in planned})
            for course_id in course_ids:
                roots = await learning.list_active_roots_of_node(db, 3, course_id)
                for root_id in roots:
                    await learning.compute_course_state(db, 3, root_id, update_state_table=True)
                print(f"состояние курса пересчитано: узел {course_id}, корни {roots}")

            check = (
                await db.execute(
                    text(
                        "SELECT count(*) FROM task_results"
                        " WHERE id = ANY(:ids) AND is_correct AND checked_by = :by"
                    ),
                    {"ids": list(planned), "by": CHECKED_BY},
                )
            ).scalar_one()
            if int(check) != len(planned):
                raise RuntimeError(f"верификация: {check} из {len(planned)}")

            await db.commit()
            print(f"Записано и проверено: {check} из {len(planned)}")
            return 0
    finally:
        await engine.dispose()


def main() -> int:
    parser = argparse.ArgumentParser(description="tsk-1604: пересчёт устаревших незачётов")
    parser.add_argument("--apply", action="store_true", help="записать (по умолчанию dry-run)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING)
    return asyncio.run(run(args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
