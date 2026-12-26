"""tsk-1444: слить дубль задания 2938 в 2058 (курс 138, Поляков 4406).

Что делает (в одной транзакции):
1. ДЗ: пункты с 2938 переводит на 2058; если в домашке уже есть 2058 — пункт
   2938 удаляет (уникальный индекс `uq_homework_item_task` не даст дубль).
2. Задание 2938: `is_active=false` + пометка в `content_provenance`
   (прежняя пометка сохраняется в ключе `previous`).
3. `--copy-hint`: переносит текстовую подсказку 2938 (tsk-1385) в 2058.
4. Пересчитывает `student_course_state` затронутым ученикам.

Проверка — кодом самого сервиса: `homework_service.get_history` до и после
по каждому ученику (сделано/всего в каждой домашке) + состояние курса.
Без `--apply` всё откатывается (пробный прогон).

Запуск на прод-сервере под app (.env с прод-DSN):
    DBCHECK_OK=1 ./venv/bin/python scripts/tsk1444_merge_duplicate_task.py [--copy-hint] [--apply]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text

from app.db.session import async_session_factory
from app.services import homework_service
from app.services.learning_engine_service import LearningEngineService

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("tsk1444")

KEEP = 2058
DROP = 2938
COURSE = 138
_engine = LearningEngineService()


async def _homework_snapshot(db: Any, student_ids: list[int]) -> dict[tuple[int, int], tuple]:
    """(ученик, домашка) -> (сделано, всего, доп. сделано, доп. всего) по сервису."""
    snap: dict[tuple[int, int], tuple] = {}
    for sid in student_ids:
        for hw in await homework_service.get_history(db, student_id=sid, limit=500):
            snap[(sid, int(hw["id"]))] = (
                hw.get("done"), hw.get("total"), hw.get("extra_done"), hw.get("extra_total"),
            )
    return snap


async def _course_states(db: Any, student_ids: list[int], *, write: bool) -> dict[tuple[int, int], str]:
    """(ученик, корень) -> состояние курса по движку."""
    out: dict[tuple[int, int], str] = {}
    for sid in student_ids:
        for root in await _engine.list_active_roots_of_node(db, sid, COURSE):
            st = await _engine.compute_course_state(db, sid, root, update_state_table=write)
            out[(sid, root)] = st.state
    return out


async def main(apply: bool, copy_hint: bool) -> int:
    """Выполнить слияние; вернуть код выхода (0 — успех)."""
    async with async_session_factory() as db:
        hw_students = [r[0] for r in (await db.execute(text(
            "SELECT DISTINCT ha.student_id FROM homework_item hi "
            "JOIN homework_assignment ha ON ha.id = hi.homework_id "
            "WHERE hi.task_id IN (:k, :d) ORDER BY 1"), {"k": KEEP, "d": DROP})).fetchall()]
        course_students = [r[0] for r in (await db.execute(text(
            "SELECT DISTINCT tr.user_id FROM task_results tr JOIN tasks t ON t.id = tr.task_id "
            "WHERE t.course_id = :c ORDER BY 1"), {"c": COURSE})).fetchall()]
        logger.info("учеников с ДЗ: %s, с сдачами в курсе %s: %s",
                    len(hw_students), COURSE, len(course_students))

        hw_before = await _homework_snapshot(db, hw_students)
        cs_before = await _course_states(db, course_students, write=False)

        deleted = (await db.execute(text(
            "DELETE FROM homework_item d WHERE d.task_id = :d AND EXISTS ("
            " SELECT 1 FROM homework_item k WHERE k.homework_id = d.homework_id AND k.task_id = :k) "
            "RETURNING d.id, d.homework_id, d.tier"), {"k": KEEP, "d": DROP})).fetchall()
        moved = (await db.execute(text(
            "UPDATE homework_item SET task_id = :k WHERE task_id = :d RETURNING id, homework_id"),
            {"k": KEEP, "d": DROP})).fetchall()
        logger.info("ДЗ: удалено пунктов-дублей %s %s, переведено %s",
                    len(deleted), [tuple(r) for r in deleted], len(moved))

        old = (await db.execute(text(
            "SELECT is_active, content_provenance, task_content->'hints_text' AS h "
            "FROM tasks WHERE id = :d"), {"d": DROP})).mappings().one()
        provenance = {
            "source": "manual_script",
            "edited_by": "tsk-1444",
            "edited_at": datetime.now(timezone.utc).isoformat(),
            "fields": ["is_active"],
            "reason": f"duplicate_of:{KEEP} (тот же Поляков 4406 из второй партии импорта)",
            "previous": old["content_provenance"],
        }
        await db.execute(text(
            "UPDATE tasks SET is_active = false, content_provenance = CAST(:p AS jsonb), "
            "updated_at = now() WHERE id = :d"), {"d": DROP, "p": json.dumps(provenance, ensure_ascii=False)})

        if copy_hint:
            await db.execute(text(
                "UPDATE tasks SET task_content = jsonb_set(task_content, '{hints_text}', CAST(:h AS jsonb)), "
                "content_provenance = CAST(:p AS jsonb), updated_at = now() WHERE id = :k"),
                {"k": KEEP, "h": json.dumps(old["h"], ensure_ascii=False),
                 "p": json.dumps({"source": "manual_script", "edited_by": "tsk-1444",
                                  "edited_at": provenance["edited_at"], "fields": ["task_content"],
                                  "reason": f"hints_text перенесён из дубля {DROP} (hint-draft:118)"},
                                 ensure_ascii=False)})
            logger.info("подсказка перенесена в %s", KEEP)

        hw_after = await _homework_snapshot(db, hw_students)
        cs_after = await _course_states(db, course_students, write=apply)

        worse = 0
        for key in sorted(set(hw_before) | set(hw_after)):
            b, a = hw_before.get(key), hw_after.get(key)
            if b != a:
                # Ухудшение — выросло число невыполненных обязательных пунктов.
                regress = a is None or b is None or (
                    (a[1] or 0) - (a[0] or 0) > (b[1] or 0) - (b[0] or 0)
                )
                worse += regress
                logger.info("ДЗ ученик=%s дз=%s: %s -> %s%s", key[0], key[1], b, a,
                            "  <-- ХУЖЕ" if regress else "")
        rank = {"NOT_STARTED": 0, "IN_PROGRESS": 1, "COMPLETED": 2}
        for key in sorted(set(cs_before) | set(cs_after)):
            b, a = cs_before.get(key), cs_after.get(key)
            if b != a:
                regress = rank.get(a or "", -1) < rank.get(b or "", -1)
                worse += regress
                logger.info("курс ученик=%s корень=%s: %s -> %s%s", key[0], key[1], b, a,
                            "  <-- ХУЖЕ" if regress else "")
        logger.info("ухудшений: %s", worse)

        if apply and worse == 0:
            await db.commit()
            logger.info("COMMIT")
        else:
            await db.rollback()
            logger.info("ROLLBACK (%s)", "есть ухудшения" if worse else "пробный прогон")
    return 1 if worse else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="зафиксировать изменения")
    ap.add_argument("--copy-hint", action="store_true", help="перенести hints_text 2938 в 2058")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.apply, args.copy_hint)))
