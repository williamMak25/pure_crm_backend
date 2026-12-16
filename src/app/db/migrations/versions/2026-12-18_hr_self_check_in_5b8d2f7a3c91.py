"""hr: employee self check-in and automatic Absent

Revision ID: 5b8d2f7a3c91
Revises: 4b8e1d7c2a90
Create Date: 2026-12-18 12:00:00.000000

- attendance.source: HR (entered), Self (checked in), Auto (Absent: no check-in), Leave (approved leave).
  Existing rows are HR, except the On Leave rows that leave approval created (Leave).
- attendance_settings: per company working hours (start 09:00, 10 minutes' grace, Monday-Friday),
  self check-in and automatic Absent switches.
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
revision = "5b8d2f7a3c91"
down_revision = "4b8e1d7c2a90"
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
    op.add_column("attendance", sa.Column("source", sa.String(length=10), server_default="HR", nullable=False))
    op.execute(
        "UPDATE attendance a SET source = 'Leave' FROM leave_request l JOIN leave_type t ON t.id = l.leave_type_id "
        "WHERE a.status = 'On Leave' AND l.employee_id = a.employee_id AND l.status = 'Approved' "
        "AND a.work_date BETWEEN l.start_date AND l.end_date AND a.notes = t.name"
    )
    op.create_table(
        "attendance_settings",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("work_start", sa.Time(), server_default="09:00", nullable=False),
        sa.Column("grace_minutes", sa.Integer(), server_default="10", nullable=False),
        sa.Column("work_days", postgresql.ARRAY(sa.Integer()), server_default="{1,2,3,4,5}", nullable=False),
        sa.Column("self_check_in", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("auto_absent", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("auto_absent_since", sa.Date(), nullable=True),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.CheckConstraint("grace_minutes BETWEEN 0 AND 240", name=op.f("ck_attendance_settings_grace_range")),
        sa.ForeignKeyConstraint(
            ["business_id"],
            ["business.id"],
            name=op.f("fk_attendance_settings_business_id_business"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_attendance_settings")),
        sa.UniqueConstraint("business_id", name="uq_attendance_settings_business"),
    )
    op.create_index(op.f("ix_attendance_settings_business_id"), "attendance_settings", ["business_id"], unique=False)


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_table("attendance_settings")
    op.drop_column("attendance", "source")
