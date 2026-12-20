"""projects: several checklists per card

Revision ID: 4e8b2d6f0a19
Revises: 9a3d5e7b1c46
Create Date: 2026-12-20 18:00:00.000000

- task_checklist: a card's checklists, each with a title.
- checklist_item.checklist_id: the checklist an item belongs to. Each card's existing items move into one
  checklist titled "Checklist", so nothing is lost.
"""

import warnings

import sqlalchemy as sa
from advanced_alchemy.types import GUID, DateTimeUTC
from alembic import op

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "4e8b2d6f0a19"
down_revision = "9a3d5e7b1c46"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_downgrades()


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.create_table(
        "task_checklist",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("task_id", sa.GUID(length=16), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["task_id"], ["task.id"], name=op.f("fk_task_checklist_task_id_task"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_checklist")),
    )
    op.create_index(op.f("ix_task_checklist_task_id"), "task_checklist", ["task_id"], unique=False)
    op.add_column("checklist_item", sa.Column("checklist_id", sa.GUID(length=16), nullable=True))
    op.execute(
        "INSERT INTO task_checklist (id, task_id, title, position, created_at, updated_at) "
        "SELECT gen_random_uuid(), task_id, 'Checklist', 0, now(), now() FROM checklist_item GROUP BY task_id"
    )
    op.execute("UPDATE checklist_item i SET checklist_id = c.id FROM task_checklist c WHERE c.task_id = i.task_id")
    op.alter_column("checklist_item", "checklist_id", nullable=False)
    op.create_foreign_key(
        op.f("fk_checklist_item_checklist_id_task_checklist"),
        "checklist_item",
        "task_checklist",
        ["checklist_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index(op.f("ix_checklist_item_checklist_id"), "checklist_item", ["checklist_id"], unique=False)


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index(op.f("ix_checklist_item_checklist_id"), table_name="checklist_item")
    op.drop_constraint(op.f("fk_checklist_item_checklist_id_task_checklist"), "checklist_item", type_="foreignkey")
    op.drop_column("checklist_item", "checklist_id")
    op.drop_index(op.f("ix_task_checklist_task_id"), table_name="task_checklist")
    op.drop_table("task_checklist")
