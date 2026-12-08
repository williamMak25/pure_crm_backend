"""Request and response bodies for HR & Payroll. Response field names match the frontend's types."""

from __future__ import annotations

import datetime as dt
from typing import Annotated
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


# ---------- Departments ----------
class Department(CamelizedBaseStruct):
    id: UUID
    name: str
    head_id: UUID | None
    head: str | None
    employees: int
    status: m.RecordStatus

    @classmethod
    def from_model(cls, d: m.Department, employees: int = 0) -> Department:
        return cls(
            id=d.id,
            name=d.name,
            head_id=d.head_employee_id,
            head=d.head.name if d.head else None,
            employees=employees,
            status=d.status,
        )


class DepartmentCreate(CamelizedBaseStruct):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)]
    head_id: UUID | None = None
    status: m.RecordStatus = m.RecordStatus.ACTIVE


class DepartmentUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)] | msgspec.UnsetType = msgspec.UNSET
    head_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    status: m.RecordStatus | msgspec.UnsetType = msgspec.UNSET


# ---------- Employees ----------
class Employee(CamelizedBaseStruct):
    id: UUID
    employee_no: str
    name: str
    email: str | None
    phone: str | None
    department_id: UUID | None
    department: str | None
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
            department_id=e.department_id,
            department=e.department.name if e.department else None,
            position=e.position,
            join_date=e.join_date,
            salary=_money(e.basic_salary),
            status=e.status,
        )


class EmployeeCreate(CamelizedBaseStruct):
    name: Name
    employee_no: Annotated[str, msgspec.Meta(max_length=50)] | None = None
    """Blank = the next "EMP-001" number."""
    email: Email | None = None
    phone: Phone | None = None
    department_id: UUID | None = None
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
    department_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    position: Annotated[str, msgspec.Meta(max_length=100)] | None | msgspec.UnsetType = msgspec.UNSET
    join_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    status: m.EmployeeStatus | msgspec.UnsetType = msgspec.UNSET


# ---------- Salary history ----------
class SalaryChange(CamelizedBaseStruct):
    id: UUID
    employee_id: UUID
    employee_no: str
    employee: str
    department: str | None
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
            department=e.department.name if e.department else None,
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
    department: str | None
    date: dt.date
    check_in: str | None
    check_out: str | None
    hours: float | None
    status: m.AttendanceStatus
    notes: str | None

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
            department=e.department.name if e.department else None,
            date=a.work_date,
            check_in=_clock(a.check_in),
            check_out=_clock(a.check_out),
            hours=hours,
            status=a.status,
            notes=a.notes,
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


class AttendanceMark(CamelizedBaseStruct):
    employee_id: UUID
    status: m.AttendanceStatus
    check_in: Clock | None = None
    check_out: Clock | None = None
    notes: Notes | None = None


class AttendanceSheet(CamelizedBaseStruct):
    """ "Mark attendance" for one day: every listed employee's row is created or replaced."""

    date: dt.date
    entries: Annotated[list[AttendanceMark], msgspec.Meta(min_length=1, max_length=1000)]


class AttendanceSheetRow(CamelizedBaseStruct):
    """One active employee on the day's sheet, with their saved attendance (if any)."""

    employee_id: UUID
    employee_no: str
    employee: str
    department: str | None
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
    department: str | None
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
            department=e.department.name if e.department else None,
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
    employee_id: UUID
    leave_type_id: UUID
    start_date: dt.date
    end_date: dt.date
    days: HalfDays | None = None
    """Blank = every day from start to end. 0.5 for a half day."""
    reason: Notes | None = None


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
    department: str | None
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
            department=e.department.name if e.department else None,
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
