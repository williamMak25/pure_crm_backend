"""hr: KPI targets and quarterly performance reviews

Revision ID: 3a7f1c9e2b64
Revises: 9d4b7e2a5c18
Create Date: 2026-12-12 12:00:00.000000

- kpi_target: an employee's monthly KPIs (metric, target, weight). Actuals are counted by the API.
- performance_review: a manager's quarterly review (competency ratings, comments, KPI and final score).
"""

import uuid
import warnings
from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op
from advanced_alchemy.types import (
    EncryptedString,
    EncryptedText,
    GUID,
    ORA_JSONB,
    DateTimeUTC,
    StoredObject,
    PasswordHash,
)
from sqlalchemy import Text  # pyright: ignore  # noqa: F401
from sqlalchemy.dialects import postgresql

if TYPE_CHECKING:
    from collections.abc import Sequence  # pyright: ignore

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore
sa.ORA_JSONB = ORA_JSONB  # pyright: ignore
sa.EncryptedString = EncryptedString  # pyright: ignore
sa.EncryptedText = EncryptedText  # pyright: ignore
sa.StoredObject = StoredObject  # pyright: ignore
sa.PasswordHash = PasswordHash  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "3a7f1c9e2b64"
down_revision = "9d4b7e2a5c18"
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


def _audit() -> list[sa.Column]:
    return [
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
    ]


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.create_table(
        "kpi_target",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("employee_id", sa.GUID(length=16), nullable=False),
        sa.Column("period_month", sa.Date(), nullable=False),
        sa.Column("metric", sa.String(length=50), nullable=False),
        sa.Column("target", sa.Numeric(16, 2), nullable=False),
        sa.Column("weight", sa.Integer(), nullable=False),
        sa.Column("set_by_id", sa.GUID(length=16), nullable=True),
        *_audit(),
        sa.CheckConstraint("extract(day from period_month) = 1", name=op.f("ck_kpi_target_period_is_month_start")),
        sa.CheckConstraint("target >= 0", name=op.f("ck_kpi_target_target_positive")),
        sa.CheckConstraint("weight BETWEEN 1 AND 100", name=op.f("ck_kpi_target_weight_range")),
        sa.ForeignKeyConstraint(
            ["business_id"], ["business.id"], name=op.f("fk_kpi_target_business_id_business"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"], ["employee.id"], name=op.f("fk_kpi_target_employee_id_employee"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["set_by_id"], ["user_account.id"], name=op.f("fk_kpi_target_set_by_id_user_account"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_kpi_target")),
        sa.UniqueConstraint("employee_id", "period_month", "metric", name="uq_kpi_target_employee_month_metric"),
    )
    op.create_index(op.f("ix_kpi_target_business_id"), "kpi_target", ["business_id"], unique=False)
    op.create_index("ix_kpi_target_business_month", "kpi_target", ["business_id", "period_month"], unique=False)

    op.create_table(
        "performance_review",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("employee_id", sa.GUID(length=16), nullable=False),
        sa.Column("quarter_start", sa.Date(), nullable=False),
        sa.Column("ratings", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False),
        sa.Column("comments", sa.Text(), nullable=True),
        sa.Column("kpi_score", sa.Numeric(6, 2), nullable=True),
        sa.Column("final_score", sa.Numeric(6, 2), nullable=True),
        sa.Column("reviewer_id", sa.GUID(length=16), nullable=True),
        sa.Column("submitted_at", sa.DateTimeUTC(timezone=True), nullable=True),
        *_audit(),
        sa.ForeignKeyConstraint(
            ["business_id"],
            ["business.id"],
            name=op.f("fk_performance_review_business_id_business"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employee.id"],
            name=op.f("fk_performance_review_employee_id_employee"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reviewer_id"],
            ["user_account.id"],
            name=op.f("fk_performance_review_reviewer_id_user_account"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_performance_review")),
        sa.UniqueConstraint("employee_id", "quarter_start", name="uq_performance_review_employee_quarter"),
    )
    op.create_index(op.f("ix_performance_review_business_id"), "performance_review", ["business_id"], unique=False)
    op.create_index(
        "ix_performance_review_business_quarter", "performance_review", ["business_id", "quarter_start"], unique=False
    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_table("performance_review")
    op.drop_table("kpi_target")
