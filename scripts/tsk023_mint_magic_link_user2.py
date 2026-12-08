"""tsk-023 (SPW) — сгенерировать РЕАЛЬНЫЙ magic-link токен для
victor.komlev@mail.ru (user_id=2, роли admin/methodist/teacher/student/
marketer) для живой проверки графиков дашборда родителя: нужен методист,
чтобы создать `/p/{token}` (ParentAccessLinksBlock) для реального ученика —
сессия текущего живого браузера авторизована под другим аккаунтом
(142, student-only), у него нет methodist-доступа.

По образцу scripts/tsk545_mint_magic_link_user142.py — тот же сервисный путь
`create_magic_link`, без похода через email.

Запуск (DSN прод-роли из .mcp.json):
    DBCHECK_OK=1 python scripts/tsk023_mint_magic_link_user2.py --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EMAIL = "victor.komlev@mail.ru"


def load_prod_dsn_asyncpg_style() -> str:
    mcp = json.loads((PROJECT_ROOT / ".mcp.json").read_text(encoding="utf-8"))
    raw = mcp["mcpServers"]["learn_prod_db"]["args"][-1]
    parts = urlsplit(raw)
    if "5.42.107.253" not in (parts.hostname or ""):
        raise RuntimeError(f"Ожидался прод-хост, получено: {parts.hostname}")
    return (
        f"postgresql+asyncpg://{parts.username}:{unquote(parts.password)}"
        f"@{parts.hostname}:{parts.port}{parts.path}"
    )


async def main(apply: bool) -> int:
    import os

    os.environ["DATABASE_URL"] = load_prod_dsn_asyncpg_style()

    sys.path.insert(0, str(PROJECT_ROOT))
    from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
    from sqlalchemy.orm import sessionmaker

    from app.services.auth.magic_link_service import create_magic_link

    mode = "APPLY (COMMIT)" if apply else "DRY-RUN (ROLLBACK)"
    print(f"=== tsk-023: mint magic-link for {EMAIL} — {mode} ===\n")

    engine = create_async_engine(os.environ["DATABASE_URL"])
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async with session_factory() as db:
        token = await create_magic_link(db, EMAIL)
        if apply:
            await db.commit()
            print(f"COMMIT. TOKEN={token}")
            print(f"CONSUME_URL=https://learn.victor-komlev.ru/auth/magic-link/consume?token={token}")
        else:
            await db.rollback()
            print("ROLLBACK — dry-run, токен не сохранён.")

        await engine.dispose()
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(apply=args.apply)))
