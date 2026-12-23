"""Request and response bodies for HR & Payroll. Response field names match the frontend's types."""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

import msgspec

from app.db import models as m
from app.lib.schema import CamelizedBaseStruct

Name = Annotated[str, msgspec.Meta(min_length=1, max_length=200)]
Email = Annotated[str, msgspec.Meta(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$", max_length=254)]
Phone = Annotated[str, msgspec.Meta(max_length=50)]
Amount = Annotated[float, msgspec.Meta(ge=0, le=1_000_000_000_000)]
Notes = Annotated[str, msgspec.Meta(max_length=2000)]
Clock = Annotated[str, msgspec.Meta(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]
"""A time of day as the forms send it, "09:00"."""
Month = Annotated[str, msgspec.Meta(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]
"""A pay month, "2026-12"."""


def _money(value: object) -> float:
    return float(value or 0)  # type: ignore[arg-type]


def _clock(value: dt.time | None) -> str | None:
    return value.strftime("%H:%M") if value else None


# ---------- Employees ----------
class Employee(CamelizedBaseStruct):
    id: UUID
    employee_no: str
    name: str
    email: str | None
    phone: str | None
    user_id: UUID | None
    """The sign-in account linked to this employee: they see their own HR records."""
    account: str | None
    """That account's email."""
    position: str | None
    join_date: dt.date | None
    salary: float
    status: m.EmployeeStatus

    @classmethod
    def from_model(cls, e: m.Employee) -> Employee:
        return cls(
            id=e.id,
            employee_no=e.employee_no,
            name=e.name,
            email=e.email,
            phone=e.phone,
            user_id=e.user_id,
            account=e.user.email if e.user else None,
            position=e.position,
            join_date=e.join_date,
            salary=_money(e.basic_salary),
            status=e.status,
        )


class EmployeeCreate(CamelizedBaseStruct):
    name: Name
    employee_no: Annotated[str, msgspec.Meta(max_length=50)] | None = None
    """Blank = a random unused "PEM-" number with 4 digits, e.g. PEM-4821."""
    email: Email | None = None
    phone: Phone | None = None
    user_id: UUID | None = None
    """Their sign-in account. Blank = the company member with the same email, if any."""
    position: Annotated[str, msgspec.Meta(max_length=100)] | None = None
    join_date: dt.date | None = None
    salary: Amount = 0
    """The starting basic salary (recorded in Salary History)."""
    status: m.EmployeeStatus = m.EmployeeStatus.ACTIVE


class EmployeeUpdate(CamelizedBaseStruct, omit_defaults=True):
    """The basic salary changes through `POST /hr/employees/{id}/salary`, so it is recorded in Salary History."""

    name: Name | msgspec.UnsetType = msgspec.UNSET
    employee_no: Annotated[str, msgspec.Meta(min_length=1, max_length=50)] | msgspec.UnsetType = msgspec.UNSET
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    user_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    position: Annotated[str, msgspec.Meta(max_length=100)] | None | msgspec.UnsetType = msgspec.UNSET
    join_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    status: m.EmployeeStatus | msgspec.UnsetType = msgspec.UNSET


class EmployeeAccount(CamelizedBaseStruct):
    """A company member who can be linked to an employee ("Login Account")."""

    id: UUID
    name: str
    email: str
    employee_id: UUID | None
    """The employee already linked to this account, if any."""
    employee: str | None = None
    """That employee's name."""


class EmployeeLogin(CamelizedBaseStruct):
    """After "Create a new login": the linked account, and its temporary password (shown once)."""

    employee: Employee
    name: str
    email: str
    temporary_password: str | None
    """None when an account with this email already existed (it was linked, and keeps its password)."""
    existing_account: bool
    emailed: bool = False
    """The sign-in email went out (a new account, or an existing one newly added to this company)."""
    email_problem: str | None = None


class EmployeeLoginCreate(CamelizedBaseStruct):
    """Optional body of "Create a new login": the account's role (blank = Marketing)."""

    role_id: UUID | None = None


class HrViewer(CamelizedBaseStruct):
    """What the signed-in user may see in HR (GET /hr/employees/me)."""

    manage: bool
    """Has the HR "read" permission: sees every employee's records."""
    employee: Employee | None
    """Their own employee record, if HR linked their account to one."""


# ---------- Salary history ----------
class SalaryChange(CamelizedBaseStruct):
    id: UUID
    employee_id: UUID
    employee_no: str
    employee: str
    previous_salary: float | None
    new_salary: float
    effective_date: dt.date
    reason: str
    notes: str | None
    approved_by: str | None
    created_at: dt.datetime

    @classmethod
    def from_model(cls, c: m.SalaryChange) -> SalaryChange:
        e = c.employee
        return cls(
            id=c.id,
            employee_id=e.id,
            employee_no=e.employee_no,
            employee=e.name,
            previous_salary=None if c.previous_salary is None else _money(c.previous_salary),
            new_salary=_money(c.new_salary),
            effective_date=c.effective_date,
            reason=c.reason,
            notes=c.notes,
            approved_by=c.approved_by.name if c.approved_by else None,
            created_at=c.created_at,
        )


class SalaryChangeCreate(CamelizedBaseStruct):
    new_salary: Amount
    effective_date: dt.date
    reason: Annotated[str, msgspec.Meta(min_length=1, max_length=100)]
    notes: Notes | None = None


# ---------- Attendance ----------
class Attendance(CamelizedBaseStruct):
    id: UUID
    employee_id: UUID
    employee_no: str
    employee: str
    date: dt.date
    check_in: str | None
    check_out: str | None
    hours: float | None
    status: m.AttendanceStatus
    notes: str | None
    source: str
    """HR (entered), Self (checked in), Auto (Absent: no check-in that day) or Leave (approved leave)."""

    @classmethod
    def from_model(cls, a: m.Attendance) -> Attendance:
        e = a.employee
        hours = None
        if a.check_in and a.check_out:
            minutes = (a.check_out.hour * 60 + a.check_out.minute) - (a.check_in.hour * 60 + a.check_in.minute)
            hours = round(minutes / 60, 2)
        return cls(
            id=a.id,
            employee_id=e.id,
            employee_no=e.employee_no,
            employee=e.name,
            date=a.work_date,
            check_in=_clock(a.check_in),
            check_out=_clock(a.check_out),
            hours=hours,
            status=a.status,
            notes=a.notes,
            source=a.source,
        )


class AttendanceCreate(CamelizedBaseStruct):
    employee_id: UUID
    date: dt.date
    status: m.AttendanceStatus = m.AttendanceStatus.PRESENT
    check_in: Clock | None = None
    check_out: Clock | None = None
    notes: Notes | None = None


class AttendanceUpdate(CamelizedBaseStruct, omit_defaults=True):
    date: dt.date | msgspec.UnsetType = msgspec.UNSET
    status: m.AttendanceStatus | msgspec.UnsetType = msgspec.UNSET
    check_in: Clock | None | msgspec.UnsetType = msgspec.UNSET
    check_out: Clock | None | msgspec.UnsetType = msgspec.UNSET
    notes: Notes | None | msgspec.UnsetType = msgspec.UNSET


class AttendanceRegisterDay(CamelizedBaseStruct):
    date: dt.date
    work_day: bool
    """One of the company's working days (Settings → working days)."""


class AttendanceRegisterRow(CamelizedBaseStruct):
    """One employee's month: `days` lines up with the register's days (None = nothing recorded)."""

    employee_id: UUID
    employee_no: str
    employee: str
    days: list[Attendance | None]
    present: int
    late: int
    absent: int
    on_leave: int


class AttendanceRegister(CamelizedBaseStruct):
    """The monthly register (muster roll): one row per employee, one column per day."""

    month: str
    today: dt.date
    days: list[AttendanceRegisterDay]
    rows: list[AttendanceRegisterRow]


class AttendanceMark(CamelizedBaseStruct):
    employee_id: UUID
    status: m.AttendanceStatus
    check_in: Clock | None = None
    check_out: Clock | None = None
    notes: Notes | None = None


class AttendanceSettingsData(CamelizedBaseStruct):
    """Working hours for self check-in: Late after start + grace; Absent for working days with no check-in."""

    work_start: Clock
    grace_minutes: Annotated[int, msgspec.Meta(ge=0, le=240)]
    work_days: Annotated[list[Annotated[int, msgspec.Meta(ge=1, le=7)]], msgspec.Meta(min_length=1, max_length=7)]
    """ISO weekdays: 1 = Monday … 7 = Sunday."""
    self_check_in: bool
    auto_absent: bool

    @classmethod
    def from_model(cls, x: m.AttendanceSettings) -> AttendanceSettingsData:
        return cls(
            work_start=x.work_start.strftime("%H:%M"),
            grace_minutes=x.grace_minutes,
            work_days=sorted(x.work_days),
            self_check_in=x.self_check_in,
            auto_absent=x.auto_absent,
        )


class MyAttendanceToday(CamelizedBaseStruct):
    """The signed-in employee's Check In / Check Out card."""

    date: dt.date
    now: str
    """Company time, "09:04"."""
    employee: Employee | None
    """None when the account isn't any employee's Login Account."""
    attendance: Attendance | None
    on_leave: str | None
    work_day: bool
    late_after: str
    """Checking in after this time is Late ("09:10")."""
    settings: AttendanceSettingsData


class AttendanceSheet(CamelizedBaseStruct):
    """ "Mark attendance" for one day: every listed employee's row is created or replaced."""

    date: dt.date
    entries: Annotated[list[AttendanceMark], msgspec.Meta(min_length=1, max_length=1000)]


class AttendanceSheetRow(CamelizedBaseStruct):
    """One active employee on the day's sheet, with their saved attendance (if any)."""

    employee_id: UUID
    employee_no: str
    employee: str
    attendance: Attendance | None
    on_leave: str | None
    """The approved leave type covering this day, if any."""


# ---------- Leave ----------
class LeaveType(CamelizedBaseStruct):
    id: UUID
    name: str
    is_paid: bool
    days_per_year: int | None

    @classmethod
    def from_model(cls, t: m.LeaveType) -> LeaveType:
        return cls(id=t.id, name=t.name, is_paid=t.is_paid, days_per_year=t.days_per_year)


class LeaveTypeCreate(CamelizedBaseStruct):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)]
    is_paid: bool = True
    days_per_year: Annotated[int, msgspec.Meta(ge=0, le=366)] | None = None


class LeaveTypeUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)] | msgspec.UnsetType = msgspec.UNSET
    is_paid: bool | msgspec.UnsetType = msgspec.UNSET
    days_per_year: Annotated[int, msgspec.Meta(ge=0, le=366)] | None | msgspec.UnsetType = msgspec.UNSET


class LeaveRequest(CamelizedBaseStruct):
    id: UUID
    employee_id: UUID
    employee_no: str
    employee: str
    leave_type_id: UUID
    leave_type: str
    is_paid: bool
    start_date: dt.date
    end_date: dt.date
    days: float
    reason: str | None
    status: m.ApprovalStatus
    decided_by: str | None
    decided_at: dt.datetime | None
    created_at: dt.datetime

    @classmethod
    def from_model(cls, r: m.LeaveRequest) -> LeaveRequest:
        e = r.employee
        return cls(
            id=r.id,
            employee_id=e.id,
            employee_no=e.employee_no,
            employee=e.name,
            leave_type_id=r.leave_type_id,
            leave_type=r.leave_type.name,
            is_paid=r.leave_type.is_paid,
            start_date=r.start_date,
            end_date=r.end_date,
            days=float(r.days),
            reason=r.reason,
            status=r.status,
            decided_by=r.approver.name if r.approver else None,
            decided_at=r.decided_at,
            created_at=r.created_at,
        )


HalfDays = Annotated[float, msgspec.Meta(gt=0, le=366, multiple_of=0.5)]


class LeaveRequestCreate(CamelizedBaseStruct):
    leave_type_id: UUID
    start_date: dt.date
    end_date: dt.date
    days: HalfDays | None = None
    """Blank = every day from start to end. 0.5 for a half day."""
    reason: Notes | None = None
    employee_id: UUID | None = None
    """Who takes the leave (HR). Blank = yourself: employees request their own leave."""


class LeaveRequestUpdate(CamelizedBaseStruct, omit_defaults=True):
    """Only pending requests can be changed."""

    leave_type_id: UUID | msgspec.UnsetType = msgspec.UNSET
    start_date: dt.date | msgspec.UnsetType = msgspec.UNSET
    end_date: dt.date | msgspec.UnsetType = msgspec.UNSET
    days: HalfDays | None | msgspec.UnsetType = msgspec.UNSET
    reason: Notes | None | msgspec.UnsetType = msgspec.UNSET


class LeaveBalance(CamelizedBaseStruct):
    leave_type_id: UUID
    leave_type: str
    is_paid: bool
    allowance: int | None
    """Days per year; None = no limit."""
    used: float
    """Approved days in the year."""
    pending: float
    remaining: float | None


# ---------- Payroll ----------
class PayrollRecord(CamelizedBaseStruct):
    id: UUID
    employee_id: UUID
    employee_no: str
    employee: str
    month: str
    basic: float
    allowance: float
    overtime: float
    bonus: float
    unpaid_days: float
    deduction: float
    net_pay: float
    payment_date: dt.date | None
    payment_method: m.PaymentMethod | None
    status: m.PayrollStatus
    notes: str | None

    @classmethod
    def from_model(cls, p: m.PayrollRecord) -> PayrollRecord:
        e = p.employee
        return cls(
            id=p.id,
            employee_id=e.id,
            employee_no=e.employee_no,
            employee=e.name,
            month=p.period_month.strftime("%Y-%m"),
            basic=_money(p.basic),
            allowance=_money(p.allowance),
            overtime=_money(p.overtime),
            bonus=_money(p.bonus),
            unpaid_days=float(p.unpaid_days or 0),
            deduction=_money(p.deduction),
            net_pay=_money(p.net_pay),
            payment_date=p.payment_date,
            payment_method=p.payment_method,
            status=p.status,
            notes=p.notes,
        )


class PayrollRun(CamelizedBaseStruct):
    month: Month


class PayrollRunResult(CamelizedBaseStruct):
    month: str
    created: int
    """New Pending lines (one per active employee who had none for the month)."""
    skipped: int
    """Employees who already had a line for the month."""


class PayrollUpdate(CamelizedBaseStruct, omit_defaults=True):
    """Only Pending lines can be changed."""

    basic: Amount | msgspec.UnsetType = msgspec.UNSET
    allowance: Amount | msgspec.UnsetType = msgspec.UNSET
    overtime: Amount | msgspec.UnsetType = msgspec.UNSET
    bonus: Amount | msgspec.UnsetType = msgspec.UNSET
    deduction: Amount | msgspec.UnsetType = msgspec.UNSET
    notes: Notes | None | msgspec.UnsetType = msgspec.UNSET


class PayrollPay(CamelizedBaseStruct):
    ids: Annotated[list[UUID], msgspec.Meta(min_length=1, max_length=1000)]
    payment_date: dt.date
    payment_method: m.PaymentMethod


class PayrollSummary(CamelizedBaseStruct):
    month: str
    employees: int
    total: float
    paid: float
    pending: float
    paid_count: int
    pending_count: int


# ---------- Performance: monthly KPIs and quarterly reviews ----------
Quarter = Annotated[str, msgspec.Meta(pattern=r"^\d{4}-Q[1-4]$")]
"""A review quarter, "2026-Q4"."""


class KpiMetric(CamelizedBaseStruct):
    """A KPI: one the system counts by itself, or the company's own (`custom`, actuals typed in)."""

    key: str
    label: str
    group: str
    """Sales, Activities, Projects or Attendance."""
    unit: str
    """count, money or percent."""
    higher_is_better: bool
    needs_account: bool
    """Counted from the employee's sign-in account (CRM and project work), so it needs a Login Account."""
    description: str
    custom: bool = False


class KpiMetricInput(CamelizedBaseStruct):
    """A company's own KPI (Super Admin and Manager)."""

    label: Annotated[str, msgspec.Meta(min_length=1, max_length=100)]
    unit: Literal["count", "money", "percent"] = "count"
    higher_is_better: bool = True
    description: Annotated[str, msgspec.Meta(max_length=500)] | None = None


class KpiActualInput(CamelizedBaseStruct):
    """A typed-in actual for one of the employee's KPIs that month; None goes back to the system's count."""

    metric: Annotated[str, msgspec.Meta(min_length=1, max_length=50)]
    actual: Annotated[float, msgspec.Meta(ge=0, le=1_000_000_000_000)] | None = None


class KpiTargetInput(CamelizedBaseStruct):
    metric: Annotated[str, msgspec.Meta(min_length=1, max_length=50)]
    target: Annotated[float, msgspec.Meta(ge=0, le=1_000_000_000_000)]
    weight: Annotated[int, msgspec.Meta(ge=1, le=100)]


class KpiTargetSet(CamelizedBaseStruct):
    """An employee's KPIs for a month; the weights add up to 100. An empty list clears them."""

    targets: Annotated[list[KpiTargetInput], msgspec.Meta(max_length=8)]


class KpiCopy(CamelizedBaseStruct):
    from_month: Month
    to_month: Month


class KpiLine(CamelizedBaseStruct):
    metric: str
    label: str
    unit: str
    higher_is_better: bool
    target: float
    weight: int
    actual: float | None
    """None when there was nothing to measure (e.g. no activities due), or no Login Account for a CRM KPI."""
    achievement: float | None
    """Percent of target reached, capped at 120."""
    manual: bool = False
    """The actual was typed in by a Super Admin or Manager (not counted by the system)."""
    custom: bool = False
    """The company's own KPI: its actual is only ever typed in."""


class EmployeeRef(CamelizedBaseStruct):
    id: UUID
    employee_no: str
    name: str
    has_account: bool


class ScorecardSummary(CamelizedBaseStruct):
    employee: EmployeeRef
    targets: int
    score: float | None
    band: str | None
    """Exceeds, Meets or Below; None without targets."""


class Scorecard(CamelizedBaseStruct):
    employee: EmployeeRef
    month: str
    lines: list[KpiLine]
    score: float | None
    band: str | None
    measured_weight: int = 0
    """How much of the weight the score rests on: KPIs with nothing to measure are left out of it."""


class ReviewMonth(CamelizedBaseStruct):
    month: str
    score: float | None
    band: str | None


class ReviewInput(CamelizedBaseStruct):
    ratings: dict[str, Annotated[int, msgspec.Meta(ge=1, le=5)]]
    comments: Annotated[str, msgspec.Meta(max_length=5000)] | None = None


class ReviewSummary(CamelizedBaseStruct):
    employee: EmployeeRef
    quarter: str
    status: str
    """Not started, Draft or Submitted."""
    kpi_score: float | None
    manager_rating: float | None
    """Average competency rating as a percent (5/5 = 100)."""
    final_score: float | None
    band: str | None


class ReviewVersion(CamelizedBaseStruct):
    """An earlier submitted state of a review, kept when it was edited."""

    version: int
    ratings: dict[str, int]
    comments: str | None
    kpi_score: float | None
    manager_rating: float | None
    final_score: float | None
    band: str | None
    reviewer: str | None
    submitted_at: dt.datetime


class Review(ReviewSummary):
    competencies: list[str]
    ratings: dict[str, int]
    comments: str | None
    months: list[ReviewMonth]
    reviewer: str | None
    submitted_at: dt.datetime | None
    kpi_weight: int
    """Share of the KPI score in the final score (percent); the rest is the manager's rating."""
    history: list[ReviewVersion] = []
    """Earlier submitted versions, newest first (HR only)."""
    can_edit_submitted: bool = False
    """The viewer may edit it once submitted (Super Admin and Manager roles)."""


class ScoreSeries(CamelizedBaseStruct):
    employee: EmployeeRef
    scores: list[float | None]
    """One per month in `ScoreTrend.months`; None without targets (or nothing measured)."""


class ScoreTrend(CamelizedBaseStruct):
    """KPI scores over recent months: each employee's, and the team average."""

    months: list[str]
    team: list[float | None]
    """Average of the employees with a score that month."""
    employees: list[ScoreSeries]
