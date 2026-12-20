"""hr: PE - 001 employee IDs and review versions

Revision ID: 2c6f8a1e4d37
Revises: 7e1a4c9d2f58
Create Date: 2026-12-20 01:00:00.000000

- Every Employee ID is renumbered to the "PE - 001" format, per company in join-date order (no join date last).
  One-way: the old IDs are not kept (a pg_dump was taken before).
- performance_review_version: when a submitted review is edited, its earlier state is kept here.
"""

import warnings

import sqlalchemy as sa
from advanced_alchemy.types import GUID, DateTimeUTC
from alembic import op
from sqlalchemy.dialects import postgresql

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "2c6f8a1e4d37"
down_revision = "7e1a4c9d2f58"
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
    op.execute(
        "UPDATE employee e SET employee_no = 'PE - ' || lpad(r.n::text, 3, '0') FROM ("
        "  SELECT id, row_number() OVER (PARTITION BY business_id ORDER BY join_date NULLS LAST, created_at) AS n"
        "  FROM employee"
        ") r WHERE e.id = r.id"
    )
    op.create_table(
        "performance_review_version",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("review_id", sa.GUID(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("ratings", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.Column("kpi_score", sa.Numeric(6, 2), nullable=True),
        sa.Column("final_score", sa.Numeric(6, 2), nullable=True),
        sa.Column("reviewer_id", sa.GUID(length=16), nullable=True),
        sa.Column("submitted_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["review_id"],
            ["performance_review.id"],
            name=op.f("fk_performance_review_version_review_id_performance_review"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["user_account.id"],
            name=op.f("fk_performance_review_version_reviewer_id_user_account"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_performance_review_version")),
        sa.UniqueConstraint("review_id", "version", name="uq_performance_review_version"),
    )
    op.create_index(
        op.f("ix_performance_review_version_review_id"), "performance_review_version", ["review_id"], unique=False
    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index(op.f("ix_performance_review_version_review_id"), table_name="performance_review_version")
    op.drop_table("performance_review_version")
