"""Попытка-владелец вложения к ответу exam run (tsk-1528 follow-up).

Revision ID: tsk1528_exam_attachments
Revises: tsk1542_reorder_after_delete
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "tsk1528_exam_attachments"
down_revision: Union[str, None] = "tsk1542_reorder_after_delete"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("exam_run_item", sa.Column("attachment_attempt_id", sa.Integer(), sa.ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True))


def downgrade() -> None:
    op.drop_column("exam_run_item", "attachment_attempt_id")
