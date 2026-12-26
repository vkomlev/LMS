"""Выгрузка диалогов наставника для стенда tutor_replay_bakeoff (tsk-1395).

Только SELECT. Пишет JSON: сессии с репликами + данные заданий (без эталона
в открытом виде — solution_rules уезжает как есть, эталон извлекается локально
через accepted_answers при сборке датасета).
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, "/opt/lms")


async def main() -> None:
    from dotenv import load_dotenv
    load_dotenv("/opt/lms/.env")
    url = os.environ["DATABASE_URL"]

    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy import text

    engine = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://", 1)
                                 if url.startswith("postgresql://") else url)
    try:
        async with engine.connect() as conn:
            sessions = (await conn.execute(text("""
                SELECT s.id, s.task_id, s.mode, s.student_answer_snapshot, s.created_at
                FROM ai_tutor_session s
                WHERE s.status IN ('closed','expired')
                  AND (SELECT count(*) FROM ai_tutor_message m WHERE m.session_id = s.id
                       AND m.role = 'student') >= 1
                ORDER BY s.id DESC LIMIT 30
            """))).mappings().all()
            out = []
            for s in sessions:
                msgs = (await conn.execute(text(
                    "SELECT role, content FROM ai_tutor_message WHERE session_id = :sid ORDER BY id"),
                    {"sid": s["id"]})).mappings().all()
                task = (await conn.execute(text("""
                    SELECT t.task_content, t.solution_rules, c.title AS course_title
                    FROM tasks t LEFT JOIN courses c ON c.id = t.course_id WHERE t.id = :tid
                """), {"tid": s["task_id"]})).mappings().first()
                if task is None:
                    continue
                out.append({
                    "id": s["id"], "task_id": s["task_id"], "mode": s["mode"],
                    "student_answer_snapshot": s["student_answer_snapshot"],
                    "created_at": str(s["created_at"]),
                    "messages": [{"role": m["role"], "content": m["content"]} for m in msgs],
                    "task": {
                        "task_content": task["task_content"],
                        "solution_rules": task["solution_rules"],
                        "course_title": task["course_title"],
                    },
                })
        with open("/tmp/tutor_dialogs_raw.json", "w", encoding="utf-8") as f:
            json.dump({"sessions": out}, f, ensure_ascii=False)
        print(f"exported {len(out)} sessions")
    finally:
        await engine.dispose()


asyncio.run(main())
