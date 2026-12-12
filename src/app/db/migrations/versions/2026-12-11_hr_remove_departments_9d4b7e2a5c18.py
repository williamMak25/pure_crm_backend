"""hr: remove departments, one employee per account and company

Revision ID: 9d4b7e2a5c18
Revises: 6c2e8a4f1b70
Create Date: 2026-12-11 12:00:00.000000

- Departments are dropped (the table, employee.department_id and the department head).
- employee.user_id was unique across companies; it is now unique per company, so one sign-in account can
  be an employee of each company it belongs to. A linked employee sees only their own HR records.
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

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades", "data_upgrades", "data_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore
sa.ORA_JSONB = ORA_JSONB  # pyright: ignore
sa.EncryptedString = EncryptedString  # pyright: ignore
sa.EncryptedText = EncryptedText  # pyright: ignore
sa.StoredObject = StoredObject  # pyright: ignore
sa.PasswordHash = PasswordHash  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "9d4b7e2a5c18"
down_revision = "6c2e8a4f1b70"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_upgrades()
        data_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        data_downgrades()
        schema_downgrades()


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.drop_constraint("fk_department_head_employee_id", "department", type_="foreignkey")
    op.drop_constraint(op.f("fk_employee_department_id_department"), "employee", type_="foreignkey")
    op.drop_index(op.f("ix_employee_department_id"), table_name="employee")
    op.drop_column("employee", "department_id")
    op.drop_table("department")
    op.drop_constraint(op.f("uq_employee_user_id"), "employee", type_="unique")
    op.create_unique_constraint("uq_employee_business_user", "employee", ["business_id", "user_id"])


def schema_downgrades() -> None:
    """schema downgrade migrations go here. Departments come back empty."""
    op.drop_constraint("uq_employee_business_user", "employee", type_="unique")
    op.create_unique_constraint(op.f("uq_employee_user_id"), "employee", ["user_id"])
    op.create_table(
        "department",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("head_employee_id", sa.GUID(length=16), nullable=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "status",
            postgresql.ENUM(name="record_status", create_type=False),
            server_default="Active",
            nullable=False,
        ),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["business_id"], ["business.id"], name=op.f("fk_department_business_id_business"), ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_department")),
        sa.UniqueConstraint("business_id", "name", name="uq_department_business_name"),
    )
    op.create_index(op.f("ix_department_business_id"), "department", ["business_id"], unique=False)
    op.add_column("employee", sa.Column("department_id", sa.GUID(length=16), nullable=True))
    op.create_index(op.f("ix_employee_department_id"), "employee", ["department_id"], unique=False)
    op.create_foreign_key(
        op.f("fk_employee_department_id_department"),
        "employee",
        "department",
        ["department_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_foreign_key(
        "fk_department_head_employee_id",
        "department",
        "employee",
        ["head_employee_id"],
        ["id"],
        ondelete="SET NULL",
    )


def data_upgrades() -> None:
    """Nothing to move: department names are dropped with the table."""


def data_downgrades() -> None:
    """Nothing to restore."""
