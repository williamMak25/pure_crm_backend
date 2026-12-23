from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from advanced_alchemy.base import UUIDv7AuditBase
from advanced_alchemy.types import DateTimeUTC
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Time,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.models._base import BusinessScopedMixin, Money
from app.db.models._enums import (
    ApprovalStatus,
    AttendanceStatus,
    EmployeeStatus,
    PaymentMethod,
    PayrollStatus,
    pg_enum,
)

if TYPE_CHECKING:
    from app.db.models._accounts import User


class Employee(BusinessScopedMixin, UUIDv7AuditBase):
    __tablename__ = "employee"
    __table_args__ = (
        UniqueConstraint("business_id", "employee_no", name="uq_employee_business_no"),
        UniqueConstraint("business_id", "user_id", name="uq_employee_business_user"),
        CheckConstraint("basic_salary >= 0", name="basic_salary_positive"),
        Index("ix_employee_business_status", "business_id", "status"),
        Index("ix_employee_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
    )

    user_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    """Their sign-in account: they then see their own HR records (one employee per account and company)."""
    employee_no: Mapped[str] = mapped_column(String(50))
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320), default=None)
    phone: Mapped[str | None] = mapped_column(String(50), default=None)
    position: Mapped[str | None] = mapped_column(String(100), default=None)
    join_date: Mapped[date | None] = mapped_column(Date, default=None)
    basic_salary: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"), server_default="0")
    status: Mapped[EmployeeStatus] = mapped_column(
        pg_enum(EmployeeStatus, "employee_status"),
        default=EmployeeStatus.ACTIVE,
        server_default=EmployeeStatus.ACTIVE.value,
    )

    user: Mapped[User | None] = relationship(lazy="joined")


class Attendance(UUIDv7AuditBase):
    __tablename__ = "attendance"
    __table_args__ = (
        UniqueConstraint("employee_id", "work_date", name="uq_attendance_employee_date"),
        CheckConstraint("check_out IS NULL OR check_in IS NULL OR check_out >= check_in", name="check_out_after_in"),
        Index("ix_attendance_work_date", "work_date"),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    work_date: Mapped[date] = mapped_column(Date)
    check_in: Mapped[time | None] = mapped_column(Time, default=None)
    check_out: Mapped[time | None] = mapped_column(Time, default=None)
    status: Mapped[AttendanceStatus] = mapped_column(
        pg_enum(AttendanceStatus, "attendance_status"),
        default=AttendanceStatus.PRESENT,
        server_default=AttendanceStatus.PRESENT.value,
    )
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    source: Mapped[str] = mapped_column(String(10), default="HR", server_default="HR")
    """Who made the row: HR (entered), Self (the employee checked in), Auto (Absent: no check-in that day),
    Leave (approved leave)."""

    employee: Mapped[Employee] = relationship(lazy="joined", innerjoin=True)


class LeaveType(BusinessScopedMixin, UUIDv7AuditBase):
    __tablename__ = "leave_type"
    __table_args__ = (UniqueConstraint("business_id", "name", name="uq_leave_type_business_name"),)

    name: Mapped[str] = mapped_column(String(100))
    is_paid: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    days_per_year: Mapped[int | None] = mapped_column(Integer, default=None)


class LeaveRequest(UUIDv7AuditBase):
    __tablename__ = "leave_request"
    __table_args__ = (
        CheckConstraint("end_date >= start_date", name="end_after_start"),
        CheckConstraint("days > 0", name="days_positive"),
        Index("ix_leave_request_status", "status"),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"), index=True)
    leave_type_id: Mapped[UUID] = mapped_column(ForeignKey("leave_type.id", ondelete="RESTRICT"), index=True)
    approved_by: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    """Who approved or rejected it."""
    requested_by: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    """Who entered it (told when it is decided)."""
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date] = mapped_column(Date)
    days: Mapped[Decimal] = mapped_column(Numeric(5, 1))
    """Half days allowed."""
    reason: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[ApprovalStatus] = mapped_column(
        pg_enum(ApprovalStatus, "approval_status"),
        default=ApprovalStatus.PENDING,
        server_default=ApprovalStatus.PENDING.value,
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTimeUTC(timezone=True), default=None)

    employee: Mapped[Employee] = relationship(lazy="joined", innerjoin=True)
    leave_type: Mapped[LeaveType] = relationship(lazy="joined", innerjoin=True)
    approver: Mapped[User | None] = relationship(foreign_keys=[approved_by], lazy="joined")


class PayrollRecord(UUIDv7AuditBase):
    __tablename__ = "payroll_record"
    __table_args__ = (
        UniqueConstraint("employee_id", "period_month", name="uq_payroll_employee_month"),
        CheckConstraint("extract(day from period_month) = 1", name="period_is_month_start"),
        CheckConstraint(
            "basic >= 0 AND allowance >= 0 AND overtime >= 0 AND bonus >= 0 AND deduction >= 0",
            name="amounts_positive",
        ),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="RESTRICT"), index=True)
    period_month: Mapped[date] = mapped_column(Date)
    """First day of the month the pay covers."""
    basic: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    allowance: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    overtime: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"), server_default="0")
    bonus: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"), server_default="0")
    deduction: Mapped[Decimal] = mapped_column(Money, default=Decimal("0"))
    unpaid_days: Mapped[Decimal] = mapped_column(Numeric(5, 1), default=Decimal("0"), server_default="0")
    """Unpaid leave and absent days in the month; the run deducts them at basic / days in the month."""
    net_pay: Mapped[Decimal] = mapped_column(
        Money, Computed("basic + allowance + overtime + bonus - deduction", persisted=True)
    )
    status: Mapped[PayrollStatus] = mapped_column(
        pg_enum(PayrollStatus, "payroll_status"),
        default=PayrollStatus.PENDING,
        server_default=PayrollStatus.PENDING.value,
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTimeUTC(timezone=True), default=None)
    payment_date: Mapped[date | None] = mapped_column(Date, default=None)
    payment_method: Mapped[PaymentMethod | None] = mapped_column(pg_enum(PaymentMethod, "payment_method"), default=None)
    notes: Mapped[str | None] = mapped_column(Text, default=None)

    employee: Mapped[Employee] = relationship(lazy="joined", innerjoin=True)


class SalaryChange(BusinessScopedMixin, UUIDv7AuditBase):
    """One change of an employee's basic salary (HR → Salary History). Written when the salary is set or changed."""

    __tablename__ = "salary_change"
    __table_args__ = (
        CheckConstraint("new_salary >= 0", name="new_salary_positive"),
        Index("ix_salary_change_employee_effective", "employee_id", "effective_date"),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    previous_salary: Mapped[Decimal | None] = mapped_column(Money, default=None)
    """None for the starting salary."""
    new_salary: Mapped[Decimal] = mapped_column(Money)
    effective_date: Mapped[date] = mapped_column(Date)
    reason: Mapped[str] = mapped_column(String(100))
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    approved_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), default=None
    )

    employee: Mapped[Employee] = relationship(lazy="joined", innerjoin=True)
    approved_by: Mapped[User | None] = relationship(lazy="joined")


class KpiTarget(BusinessScopedMixin, UUIDv7AuditBase):
    """One KPI an employee is measured on in a month: the target and its weight. The actual is counted by
    the system (`app.domain.hr.performance.METRICS`)."""

    __tablename__ = "kpi_target"
    __table_args__ = (
        UniqueConstraint("employee_id", "period_month", "metric", name="uq_kpi_target_employee_month_metric"),
        CheckConstraint("extract(day from period_month) = 1", name="period_is_month_start"),
        CheckConstraint("target >= 0", name="target_positive"),
        CheckConstraint("weight BETWEEN 1 AND 100", name="weight_range"),
        Index("ix_kpi_target_business_month", "business_id", "period_month"),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    period_month: Mapped[date] = mapped_column(Date)
    metric: Mapped[str] = mapped_column(String(50))
    target: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    weight: Mapped[int] = mapped_column(Integer)
    """Percent; an employee's weights for a month add up to 100."""
    set_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    manual_actual: Mapped[Decimal | None] = mapped_column(Numeric(16, 2), default=None)
    """An actual typed in by a Super Admin or Manager: used instead of the system's count (custom KPIs need it)."""
    manual_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)


class KpiDefinition(BusinessScopedMixin, UUIDv7AuditBase):
    """A company's own KPI (beyond the ones the system counts). Its actuals are entered by hand each month."""

    __tablename__ = "kpi_definition"
    __table_args__ = (UniqueConstraint("business_id", "key", name="uq_kpi_definition_business_key"),)

    key: Mapped[str] = mapped_column(String(50))
    """"custom_…": what `kpi_target.metric` stores."""
    label: Mapped[str] = mapped_column(String(100))
    unit: Mapped[str] = mapped_column(String(20))
    """count, money or percent."""
    higher_is_better: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    description: Mapped[str | None] = mapped_column(Text, default=None)


class PerformanceReview(BusinessScopedMixin, UUIDv7AuditBase):
    """A quarterly review by a manager: competency ratings and comments, combined with the quarter's KPI score.
    The employee sees it once submitted. Editing a submitted review keeps the earlier one as a version."""

    __tablename__ = "performance_review"
    __table_args__ = (
        UniqueConstraint("employee_id", "quarter_start", name="uq_performance_review_employee_quarter"),
        Index("ix_performance_review_business_quarter", "business_id", "quarter_start"),
    )

    employee_id: Mapped[UUID] = mapped_column(ForeignKey("employee.id", ondelete="CASCADE"))
    quarter_start: Mapped[date] = mapped_column(Date)
    """First day of the quarter (1 Jan, 1 Apr, 1 Jul or 1 Oct)."""
    ratings: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    """Competency -> 1..5."""
    comments: Mapped[str | None] = mapped_column(Text, default=None)
    kpi_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    """The quarter's KPI score (%) when submitted; None when no KPI targets were set."""
    final_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTimeUTC(timezone=True), default=None)

    employee: Mapped[Employee] = relationship(lazy="joined", innerjoin=True)
    reviewer: Mapped[User | None] = relationship(lazy="joined")


class PerformanceReviewVersion(UUIDv7AuditBase):
    """An earlier submitted state of a review, kept when the review is edited (its performance history)."""

    __tablename__ = "performance_review_version"
    __table_args__ = (UniqueConstraint("review_id", "version", name="uq_performance_review_version"),)

    review_id: Mapped[UUID] = mapped_column(ForeignKey("performance_review.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    """1 = the first submission, 2 = the first edit's predecessor, and so on."""
    ratings: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict, server_default="{}")
    comments: Mapped[str | None] = mapped_column(Text, default=None)
    kpi_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    final_score: Mapped[Decimal | None] = mapped_column(Numeric(6, 2), default=None)
    reviewer_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    submitted_at: Mapped[datetime] = mapped_column(DateTimeUTC(timezone=True))
    """When this version was submitted."""

    reviewer: Mapped[User | None] = relationship(lazy="joined")


class AttendanceSettings(BusinessScopedMixin, UUIDv7AuditBase):
    """The company's working hours for self check-in: Late after start + grace, and Absent for working days
    with no check-in (from `auto_absent_since`)."""

    __tablename__ = "attendance_settings"
    __table_args__ = (
        UniqueConstraint("business_id", name="uq_attendance_settings_business"),
        CheckConstraint("grace_minutes BETWEEN 0 AND 240", name="grace_range"),
    )

    work_start: Mapped[time] = mapped_column(Time, default=time(9, 0), server_default="09:00")
    grace_minutes: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    work_days: Mapped[list[int]] = mapped_column(
        ARRAY(Integer), default=lambda: [1, 2, 3, 4, 5], server_default="{1,2,3,4,5}"
    )
    """ISO weekdays (1 = Monday … 7 = Sunday)."""
    self_check_in: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    auto_absent: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    auto_absent_since: Mapped[date | None] = mapped_column(Date, default=None)
    """First day that can be marked Absent automatically (set when the settings are first used)."""
