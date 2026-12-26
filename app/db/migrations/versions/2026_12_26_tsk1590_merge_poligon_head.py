"""tsk-1590 (догон 26.12): повторная склейка голов миграций.

Revision ID: tsk1590_merge_poligon_20261226
Revises: tsk1590_merge_poligon, tsk1528_exam_attachments
Create Date: 2026-12-26

После догона полигона (мерж main 25.12) основная ветка получила новую
ревизию `tsk1528_exam_attachments` с родителем `tsk1542_reorder_after_delete`,
а вершина полигона — `tsk1590_merge_poligon`. Голов снова две, и
`alembic upgrade head` падает на multiple heads. Эта пустая ревизия
объявляет обе головы родителями; собственных операций нет — схема уже
приведена обеими ветками.
"""
from typing import Sequence, Union

from alembic import op  # noqa: F401


revision: str = "tsk1590_merge_poligon_20261226"
down_revision: Union[str, Sequence[str], None] = (
    "tsk1590_merge_poligon",
    "tsk1528_exam_attachments",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
