"""hr: custom KPIs and typed-in actuals

Revision ID: 5d2a9c4f8e17
Revises: 8c4e1b7d3f62
Create Date: 2026-12-23 12:00:00.000000

- kpi_definition: a company's own KPIs (Super Admin and Manager add them); their actuals are typed in.
- kpi_target.manual_actual / manual_by_id: an actual typed in for that employee and month, used instead of the
  system's count.
"""

import warnings

import sqlalchemy as sa
from advanced_alchemy.types import GUID, DateTimeUTC
from alembic import op

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "5d2a9c4f8e17"
down_revision = "8c4e1b7d3f62"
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
        "kpi_definition",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("key", sa.String(length=50), nullable=False),
        sa.Column("label", sa.String(length=100), nullable=False),
        sa.Column("unit", sa.String(length=20), nullable=False),
        sa.Column("higher_is_better", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["business_id"], ["business.id"], name=op.f("fk_kpi_definition_business_id_business"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_kpi_definition")),
        sa.UniqueConstraint("business_id", "key", name="uq_kpi_definition_business_key"),
    )
    op.create_index(op.f("ix_kpi_definition_business_id"), "kpi_definition", ["business_id"], unique=False)
    op.add_column("kpi_target", sa.Column("manual_actual", sa.Numeric(16, 2), nullable=True))
    op.add_column("kpi_target", sa.Column("manual_by_id", sa.GUID(length=16), nullable=True))
    op.create_foreign_key(
        op.f("fk_kpi_target_manual_by_id_user_account"),
        "kpi_target",
        "user_account",
        ["manual_by_id"],
        ["id"],
        ondelete="SET NULL",
    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_constraint(op.f("fk_kpi_target_manual_by_id_user_account"), "kpi_target", type_="foreignkey")
    op.drop_column("kpi_target", "manual_by_id")
    op.drop_column("kpi_target", "manual_actual")
    op.drop_index(op.f("ix_kpi_definition_business_id"), table_name="kpi_definition")
    op.drop_table("kpi_definition")
