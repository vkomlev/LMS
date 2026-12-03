"""tsk-1590: склейка голов полигона и основной ветки миграций.

Revision ID: tsk1590_merge_poligon
Revises: tsk1542_reorder_after_delete, poligon_20260725_010000
Create Date: 2026-12-03

Полигонная ветка ответвилась от `tsk235_session_replaced_by` (24.07) миграцией
`poligon_20260725_010000` (таблицы полигона: courses.price, poligon_promo_codes,
poligon_promo_redemptions, poligon_enrollments). Основная ветка за это время
ушла на 106 ревизий вперёд и заканчивается на `tsk1542_reorder_after_delete`.

После слияния кода (догон полигона до main) у истории две головы, и
`alembic upgrade head` падает на multiple heads. Эта ревизия объявляет обе
головы родителями и становится общей вершиной; собственных операций нет —
схема уже приведена обеими ветками.

Порядок применения на полигонной БД: сначала основная цепочка (106 ревизий от
`tsk235_session_replaced_by` до `tsk1542_reorder_after_delete`), затем эта
склейка. Полигонная ревизия к этому моменту уже применена — она была вершиной
до догона.
"""
from typing import Sequence, Union

revision: str = "tsk1590_merge_poligon"
down_revision: Union[str, Sequence[str], None] = (
    "tsk1542_reorder_after_delete",
    "poligon_20260725_010000",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
