"""hr: employee contacts, payroll extras, salary history, leave types

Revision ID: 6c2e8a4f1b70
Revises: 8f4b2c6d1a39
Create Date: 2026-12-08 12:00:00.000000

- employee: email, phone. attendance: notes. leave_request: requested_by (told when it is decided).
- payroll_record: overtime, bonus, unpaid_days, payment_date, payment_method, notes; net_pay now
  basic + allowance + overtime + bonus - deduction.
- salary_change: HR → Salary History, written whenever an employee's basic salary is set or changed.
- Every company gets the default leave types (Annual 10, Casual 6, Sick 30 days, Unpaid).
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
revision = "6c2e8a4f1b70"
down_revision = "8f4b2c6d1a39"
branch_labels = None
depends_on = None

LEAVE_TYPES = (
    ("Annual Leave", True, 10),
    ("Casual Leave", True, 6),
    ("Sick Leave", True, 30),
    ("Unpaid Leave", False, None),
)
OLD_NET = "basic + allowance - deduction"
NEW_NET = "basic + allowance + overtime + bonus - deduction"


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


def _net_pay(expression: str) -> None:
    op.drop_column("payroll_record", "net_pay")
    op.add_column(
        "payroll_record",
        sa.Column("net_pay", sa.Numeric(14, 2), sa.Computed(expression, persisted=True), nullable=False),
    )


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.add_column("employee", sa.Column("email", sa.String(length=320), nullable=True))
    op.add_column("employee", sa.Column("phone", sa.String(length=50), nullable=True))
    op.add_column("attendance", sa.Column("notes", sa.Text(), nullable=True))
    op.add_column("leave_request", sa.Column("requested_by", sa.GUID(length=16), nullable=True))
    op.create_foreign_key(
        op.f("fk_leave_request_requested_by_user_account"),
        "leave_request",
        "user_account",
        ["requested_by"],
        ["id"],
        ondelete="SET NULL",
    )

    op.add_column("payroll_record", sa.Column("overtime", sa.Numeric(14, 2), server_default="0", nullable=False))
    op.add_column("payroll_record", sa.Column("bonus", sa.Numeric(14, 2), server_default="0", nullable=False))
    op.add_column("payroll_record", sa.Column("unpaid_days", sa.Numeric(5, 1), server_default="0", nullable=False))
    op.add_column("payroll_record", sa.Column("payment_date", sa.Date(), nullable=True))
    op.add_column(
        "payroll_record",
        sa.Column(
            "payment_method",
            postgresql.ENUM(name="payment_method", create_type=False),
            nullable=True,
        ),
    )
    op.add_column("payroll_record", sa.Column("notes", sa.Text(), nullable=True))
    op.drop_constraint(op.f("ck_payroll_record_amounts_positive"), "payroll_record", type_="check")
    op.create_check_constraint(
        op.f("ck_payroll_record_amounts_positive"),
        "payroll_record",
        "basic >= 0 AND allowance >= 0 AND overtime >= 0 AND bonus >= 0 AND deduction >= 0",
    )
    _net_pay(NEW_NET)

    op.create_table(
        "salary_change",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("employee_id", sa.GUID(length=16), nullable=False),
        sa.Column("previous_salary", sa.Numeric(14, 2), nullable=True),
        sa.Column("new_salary", sa.Numeric(14, 2), nullable=False),
        sa.Column("effective_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.String(length=100), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("approved_by_id", sa.GUID(length=16), nullable=True),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.CheckConstraint("new_salary >= 0", name=op.f("ck_salary_change_new_salary_positive")),
        sa.ForeignKeyConstraint(
            ["business_id"], ["business.id"], name=op.f("fk_salary_change_business_id_business"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"], ["employee.id"], name=op.f("fk_salary_change_employee_id_employee"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["approved_by_id"],
            ["user_account.id"],
            name=op.f("fk_salary_change_approved_by_id_user_account"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_salary_change")),
    )
    op.create_index(op.f("ix_salary_change_business_id"), "salary_change", ["business_id"], unique=False)
    op.create_index(
        "ix_salary_change_employee_effective", "salary_change", ["employee_id", "effective_date"], unique=False
    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index("ix_salary_change_employee_effective", table_name="salary_change")
    op.drop_index(op.f("ix_salary_change_business_id"), table_name="salary_change")
    op.drop_table("salary_change")
    _net_pay(OLD_NET)
    op.drop_constraint(op.f("ck_payroll_record_amounts_positive"), "payroll_record", type_="check")
    op.create_check_constraint(
        op.f("ck_payroll_record_amounts_positive"), "payroll_record", "basic >= 0 AND allowance >= 0 AND deduction >= 0"
    )
    for column in ("notes", "payment_method", "payment_date", "unpaid_days", "bonus", "overtime"):
        op.drop_column("payroll_record", column)
    op.drop_constraint(op.f("fk_leave_request_requested_by_user_account"), "leave_request", type_="foreignkey")
    op.drop_column("leave_request", "requested_by")
    op.drop_column("attendance", "notes")
    op.drop_column("employee", "phone")
    op.drop_column("employee", "email")


def data_upgrades() -> None:
    """Default leave types for every company (new companies get them from `setup_company`)."""
    conn = op.get_bind()
    for (business_id,) in conn.execute(sa.text("SELECT id FROM business")):
        for name, is_paid, days in LEAVE_TYPES:
            conn.execute(
                sa.text(
                    "INSERT INTO leave_type (id, business_id, name, is_paid, days_per_year, created_at, updated_at) "
                    "VALUES (:id, :business_id, :name, :is_paid, :days, now(), now()) "
                    "ON CONFLICT ON CONSTRAINT uq_leave_type_business_name DO NOTHING"
                ),
                {"id": uuid.uuid4(), "business_id": business_id, "name": name, "is_paid": is_paid, "days": days},
            )


def data_downgrades() -> None:
    """Leave types stay (the table predates this revision)."""
