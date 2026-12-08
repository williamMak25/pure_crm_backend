"""HR & Payroll: departments, employees, salary history, attendance, leave and payroll.

Everything belongs to the selected company (`X-Company`). HR staff enter attendance and leave; roles with
the HR "approve" permission decide leave, change salaries and mark payroll paid.
"""

from __future__ import annotations

import calendar
import re
from collections import defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID

from litestar import Controller, Response, delete, get, patch, post
from litestar.di import NamedDependency, Provide
from litestar.exceptions import NotFoundException
from litestar.params import FromPath, FromQuery, JSONBody
from sqlalchemy import extract, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models as m
from app.domain.accounts.guards import requires_permission
from app.domain.crm.filters import company_today
from app.domain.hr.schemas import (
    Attendance,
    AttendanceCreate,
    AttendanceSheet,
    AttendanceSheetRow,
    AttendanceUpdate,
    Department,
    DepartmentCreate,
    DepartmentUpdate,
    Employee,
    EmployeeCreate,
    EmployeeUpdate,
    LeaveBalance,
    LeaveRequest,
    LeaveRequestCreate,
    LeaveRequestUpdate,
    LeaveType,
    LeaveTypeCreate,
    LeaveTypeUpdate,
    Month,
    PayrollPay,
    PayrollRecord,
    PayrollRun,
    PayrollRunResult,
    PayrollSummary,
    PayrollUpdate,
    SalaryChange,
    SalaryChangeCreate,
)
from app.domain.notifications.controllers import notify
from app.domain.organization.scope import ListQuery, provide_list_query
from app.lib import xlsx
from app.lib.exceptions import ApplicationClientError, ApplicationConflictError
from app.lib.schema import Paginated

can_read = requires_permission(m.AppModule.HR, m.PermissionAction.READ)
can_create = requires_permission(m.AppModule.HR, m.PermissionAction.CREATE)
can_update = requires_permission(m.AppModule.HR, m.PermissionAction.UPDATE)
can_delete = requires_permission(m.AppModule.HR, m.PermissionAction.DELETE)
can_approve = requires_permission(m.AppModule.HR, m.PermissionAction.APPROVE)
"""Decide leave, change salaries and mark payroll paid."""

list_query_dependency = Provide(provide_list_query, sync_to_thread=False)
EMPLOYEE_NO = re.compile(r"^EMP-(\d+)$")
STARTING_SALARY = "Starting salary"
CENT = Decimal("0.01")


# ---------- helpers ----------
def _status[E](enum: type[E], value: str | None) -> E | None:
    if not value:
        return None
    try:
        return enum(value)  # type: ignore[call-arg]
    except ValueError:
        allowed = ", ".join(s.value for s in enum)  # type: ignore[attr-defined]
        raise ApplicationClientError(f"Unknown status '{value}'. Use one of: {allowed}") from None


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _employee_search(text: str | None) -> list[Any]:
    if not text:
        return []
    like = _like(text)
    return [or_(m.Employee.name.ilike(like, escape="\\"), m.Employee.employee_no.ilike(like, escape="\\"))]


async def _page(session: AsyncSession, statement: Any, query: ListQuery, *order: Any) -> tuple[list[Any], int]:
    total = await session.scalar(select(func.count()).select_from(statement.order_by(None).subquery())) or 0
    rows = await session.scalars(statement.order_by(*order).limit(query.page_size).offset(query.offset))
    return list(rows.unique()), total


def _paginated[T](items: list[T], total: int, query: ListQuery) -> Paginated[T]:
    return Paginated(items=items, total=total, page=query.page, page_size=query.page_size)


async def _employee(session: AsyncSession, company: m.Business, employee_id: UUID) -> m.Employee:
    employee = await session.get(m.Employee, employee_id)
    if employee is None or employee.business_id != company.id:
        raise NotFoundException(detail="Employee not found")
    return employee


async def _department(session: AsyncSession, company: m.Business, department_id: UUID | None) -> m.Department | None:
    if department_id is None:
        return None
    department = await session.get(m.Department, department_id)
    if department is None or department.business_id != company.id:
        raise ApplicationClientError("That department isn't in this company")
    return department


async def _leave_type(session: AsyncSession, company: m.Business, leave_type_id: UUID) -> m.LeaveType:
    leave_type = await session.get(m.LeaveType, leave_type_id)
    if leave_type is None or leave_type.business_id != company.id:
        raise ApplicationClientError("That leave type isn't in this company")
    return leave_type


def _time(value: str | None) -> time | None:
    return time.fromisoformat(value) if value else None


def _check_times(check_in: time | None, check_out: time | None) -> None:
    if check_in and check_out and check_out < check_in:
        raise ApplicationClientError("Check out must be after check in")


def _month(value: str) -> tuple[date, date]:
    """First and last day of a "2026-12" month."""
    year, month = (int(part) for part in value.split("-"))
    return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])


def _month_label(month: str) -> str:
    """ "December 2026" """
    return _month(month)[0].strftime("%B %Y")


def _days(start: date, end: date) -> int:
    return (end - start).days + 1


async def _next_employee_no(session: AsyncSession, company: m.Business) -> str:
    numbers = await session.scalars(select(m.Employee.employee_no).where(m.Employee.business_id == company.id))
    highest = max((int(match[1]) for no in numbers if (match := EMPLOYEE_NO.match(no))), default=0)
    return f"EMP-{highest + 1:03d}"


async def _check_employee_no(session: AsyncSession, company: m.Business, number: str, own: UUID | None = None) -> None:
    taken = await session.scalar(
        select(m.Employee.id).where(
            m.Employee.business_id == company.id,
            func.lower(m.Employee.employee_no) == number.lower(),
            m.Employee.id != own if own else True,
        )
    )
    if taken:
        raise ApplicationConflictError(f"Another employee already has Employee ID {number}")


# ---------- Departments ----------
class DepartmentController(Controller):
    path = "/hr/departments"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    async def _counts(self, session: AsyncSession, ids: list[UUID]) -> dict[UUID, int]:
        if not ids:
            return {}
        rows = await session.execute(
            select(m.Employee.department_id, func.count())
            .where(m.Employee.department_id.in_(ids), m.Employee.status != m.EmployeeStatus.INACTIVE)
            .group_by(m.Employee.department_id)
        )
        return dict(rows.tuples().all())

    async def _check_name(self, session: AsyncSession, company: m.Business, name: str, own: UUID | None = None) -> None:
        taken = await session.scalar(
            select(m.Department.id).where(
                m.Department.business_id == company.id,
                func.lower(m.Department.name) == name.strip().lower(),
                m.Department.id != own if own else True,
            )
        )
        if taken:
            raise ApplicationConflictError(f"A department named {name} already exists")

    async def _head(self, session: AsyncSession, company: m.Business, head_id: UUID | None) -> m.Employee | None:
        return await _employee(session, company, head_id) if head_id else None

    @get(operation_id="ListDepartments", guards=[can_read])
    async def list_departments(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
    ) -> Paginated[Department]:
        """Employee counts leave out inactive employees."""
        statement = select(m.Department).where(m.Department.business_id == company.id)
        if status := _status(m.RecordStatus, list_query.status):
            statement = statement.where(m.Department.status == status)
        if list_query.search:
            statement = statement.where(m.Department.name.ilike(_like(list_query.search), escape="\\"))
        items, total = await _page(db_session, statement, list_query, m.Department.name)
        counts = await self._counts(db_session, [d.id for d in items])
        return _paginated([Department.from_model(d, counts.get(d.id, 0)) for d in items], total, list_query)

    @post(operation_id="CreateDepartment", guards=[can_create])
    async def create_department(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[DepartmentCreate],
    ) -> Department:
        await self._check_name(db_session, company, data.name)
        head = await self._head(db_session, company, data.head_id)
        department = m.Department(business_id=company.id, name=data.name.strip(), status=data.status)
        department.business, department.head = company, head
        department.head_employee_id = head.id if head else None
        db_session.add(department)
        await db_session.flush()
        return Department.from_model(department)

    @patch("/{department_id:uuid}", operation_id="UpdateDepartment", guards=[can_update])
    async def update_department(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        department_id: FromPath[UUID],
        data: JSONBody[DepartmentUpdate],
    ) -> Department:
        department = await _department(db_session, company, department_id)
        assert department is not None  # noqa: S101
        changes = data.to_dict()
        if "name" in changes:
            await self._check_name(db_session, company, changes["name"], department.id)
            department.name = changes["name"].strip()
        if "head_id" in changes:
            department.head = await self._head(db_session, company, changes["head_id"])
            department.head_employee_id = department.head.id if department.head else None
        if "status" in changes:
            department.status = changes["status"]
        await db_session.flush()
        counts = await self._counts(db_session, [department.id])
        return Department.from_model(department, counts.get(department.id, 0))

    @delete("/{department_id:uuid}", operation_id="DeleteDepartment", guards=[can_delete])
    async def delete_department(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        department_id: FromPath[UUID],
    ) -> None:
        """Its employees stay, without a department."""
        department = await _department(db_session, company, department_id)
        await db_session.delete(department)


# ---------- Employees and salary ----------
class EmployeeController(Controller):
    path = "/hr/employees"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    @get(operation_id="ListEmployees", guards=[can_read])
    async def list_employees(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        department: FromQuery[UUID | None] = None,
    ) -> Paginated[Employee]:
        statement = select(m.Employee).where(m.Employee.business_id == company.id, *_employee_search(list_query.search))
        if status := _status(m.EmployeeStatus, list_query.status):
            statement = statement.where(m.Employee.status == status)
        if department:
            statement = statement.where(m.Employee.department_id == department)
        items, total = await _page(db_session, statement, list_query, m.Employee.employee_no)
        return _paginated([Employee.from_model(e) for e in items], total, list_query)

    @get("/options", operation_id="ListEmployeeOptions", guards=[can_read])
    async def employee_options(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[Employee]:
        """Every employee who isn't inactive, by name: the employee pickers in HR forms."""
        rows = await db_session.scalars(
            select(m.Employee)
            .where(m.Employee.business_id == company.id, m.Employee.status != m.EmployeeStatus.INACTIVE)
            .order_by(m.Employee.name)
        )
        return [Employee.from_model(e) for e in rows.unique()]

    @post(operation_id="CreateEmployee", guards=[can_create])
    async def create_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[EmployeeCreate],
    ) -> Employee:
        """The starting salary is the first Salary History entry."""
        number = (data.employee_no or "").strip() or await _next_employee_no(db_session, company)
        await _check_employee_no(db_session, company, number)
        department = await _department(db_session, company, data.department_id)
        employee = m.Employee(
            business_id=company.id,
            employee_no=number,
            name=data.name.strip(),
            email=data.email,
            phone=data.phone,
            department_id=department.id if department else None,
            position=data.position,
            join_date=data.join_date,
            basic_salary=Decimal(str(data.salary)),
            status=data.status,
        )
        employee.business, employee.department = company, department
        db_session.add(employee)
        await db_session.flush()
        if data.salary:
            db_session.add(
                m.SalaryChange(
                    business_id=company.id,
                    employee_id=employee.id,
                    previous_salary=None,
                    new_salary=employee.basic_salary,
                    effective_date=data.join_date or company_today(company)[0],
                    reason=STARTING_SALARY,
                    approved_by_id=current_user.id,
                )
            )
        return Employee.from_model(employee)

    @get("/{employee_id:uuid}", operation_id="GetEmployee", guards=[can_read])
    async def get_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
    ) -> Employee:
        return Employee.from_model(await _employee(db_session, company, employee_id))

    @patch("/{employee_id:uuid}", operation_id="UpdateEmployee", guards=[can_update])
    async def update_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        data: JSONBody[EmployeeUpdate],
    ) -> Employee:
        employee = await _employee(db_session, company, employee_id)
        changes = data.to_dict()
        if "employee_no" in changes:
            changes["employee_no"] = changes["employee_no"].strip()
            await _check_employee_no(db_session, company, changes["employee_no"], employee.id)
        if "department_id" in changes:
            employee.department = await _department(db_session, company, changes.pop("department_id"))
            employee.department_id = employee.department.id if employee.department else None
        for key, value in changes.items():
            setattr(employee, key, value.strip() if key == "name" else value)
        await db_session.flush()
        return Employee.from_model(employee)

    @delete("/{employee_id:uuid}", operation_id="DeleteEmployee", guards=[can_delete])
    async def delete_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
    ) -> None:
        """Also removes their attendance, leave and salary history. Employees with payroll are kept."""
        employee = await _employee(db_session, company, employee_id)
        if await db_session.scalar(
            select(m.PayrollRecord.id).where(m.PayrollRecord.employee_id == employee.id).limit(1)
        ):
            raise ApplicationConflictError(
                f"{employee.name} has payroll records and can't be deleted. Set them Inactive instead."
            )
        await db_session.execute(
            m.Department.__table__.update()
            .where(m.Department.head_employee_id == employee.id)
            .values(head_employee_id=None)
        )
        await db_session.delete(employee)

    @post("/{employee_id:uuid}/salary", operation_id="ChangeSalary", guards=[can_approve])
    async def change_salary(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        data: JSONBody[SalaryChangeCreate],
    ) -> SalaryChange:
        """Sets the new basic salary (used by the next payroll run) and records it, approved by you."""
        employee = await _employee(db_session, company, employee_id)
        new_salary = Decimal(str(data.new_salary)).quantize(CENT)
        if new_salary == employee.basic_salary:
            raise ApplicationClientError(f"{employee.name}'s basic salary is already {new_salary:,.2f}")
        change = m.SalaryChange(
            business_id=company.id,
            employee_id=employee.id,
            previous_salary=employee.basic_salary,
            new_salary=new_salary,
            effective_date=data.effective_date,
            reason=data.reason.strip(),
            notes=data.notes,
            approved_by_id=current_user.id,
        )
        change.business, change.employee, change.approved_by = company, employee, current_user
        employee.basic_salary = new_salary
        db_session.add(change)
        await db_session.flush()
        return SalaryChange.from_model(change)


class SalaryHistoryController(Controller):
    path = "/hr/salary-history"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    @get(operation_id="ListSalaryHistory", guards=[can_read])
    async def list_salary_history(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[SalaryChange]:
        """Newest first. Read-only: entries are written when a salary is set or changed."""
        statement = self._statement(company, list_query, employee)
        items, total = await _page(db_session, statement, list_query, *self.ORDER)
        return _paginated([SalaryChange.from_model(c) for c in items], total, list_query)

    ORDER = (m.SalaryChange.effective_date.desc(), m.SalaryChange.created_at.desc())

    @staticmethod
    def _statement(company: m.Business, query: ListQuery, employee: UUID | None) -> Any:
        statement = (
            select(m.SalaryChange)
            .join(m.Employee, m.SalaryChange.employee_id == m.Employee.id)
            .where(m.SalaryChange.business_id == company.id, *_employee_search(query.search))
        )
        return statement.where(m.SalaryChange.employee_id == employee) if employee else statement

    @get("/export", operation_id="ExportSalaryHistory", guards=[can_read])
    async def export_salary_history(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Response[bytes]:
        """Every entry matching the table's search (and employee), as an Excel file."""
        rows = await db_session.scalars(self._statement(company, list_query, employee).order_by(*self.ORDER))
        today, zone = company_today(company)
        columns = [
            xlsx.Column("Employee ID", width=12),
            xlsx.Column("Employee", width=24),
            xlsx.Column("Department", width=18),
            xlsx.Column(f"Previous Salary ({company.currency})", "money", 20),
            xlsx.Column(f"New Salary ({company.currency})", "money", 20),
            xlsx.Column(f"Change ({company.currency})", "money", 16),
            xlsx.Column("Effective Date", "date", 15),
            xlsx.Column("Reason", width=18),
            xlsx.Column("Approved By", width=20),
            xlsx.Column("Notes", width=30),
            xlsx.Column("Recorded On", "datetime", 18),
        ]
        data = (
            (
                c.employee.employee_no,
                c.employee.name,
                c.employee.department.name if c.employee.department else None,
                c.previous_salary,
                c.new_salary,
                None if c.previous_salary is None else c.new_salary - c.previous_salary,
                c.effective_date,
                c.reason,
                c.approved_by.name if c.approved_by else None,
                c.notes,
                c.created_at.astimezone(zone),
            )
            for c in rows.unique()
        )
        content = xlsx.workbook("Salary History", columns, data, f"{company.name} · Salary History")
        return xlsx.download(content, f"salary-history-{company.slug}-{today:%Y-%m-%d}.xlsx")


# ---------- Attendance ----------
class AttendanceController(Controller):
    path = "/hr/attendance"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    async def _get(self, session: AsyncSession, company: m.Business, attendance_id: UUID) -> m.Attendance:
        row = await session.get(m.Attendance, attendance_id)
        if row is None or row.employee.business_id != company.id:
            raise NotFoundException(detail="Attendance not found")
        return row

    async def _taken(self, session: AsyncSession, employee_id: UUID, day: date, own: UUID | None = None) -> None:
        exists = await session.scalar(
            select(m.Attendance.id).where(
                m.Attendance.employee_id == employee_id,
                m.Attendance.work_date == day,
                m.Attendance.id != own if own else True,
            )
        )
        if exists:
            raise ApplicationConflictError(f"There is already attendance for this employee on {day:%d %b %Y}")

    @get(operation_id="ListAttendance", guards=[can_read])
    async def list_attendance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        day: FromQuery[date | None] = None,
        employee: FromQuery[UUID | None] = None,
        month: FromQuery[Month | None] = None,
    ) -> Paginated[Attendance]:
        """Newest day first. `day` or `month` ("2026-12") narrows it to that day or month."""
        statement = (
            select(m.Attendance)
            .join(m.Employee, m.Attendance.employee_id == m.Employee.id)
            .where(m.Employee.business_id == company.id, *_employee_search(list_query.search))
        )
        if status := _status(m.AttendanceStatus, list_query.status):
            statement = statement.where(m.Attendance.status == status)
        if day:
            statement = statement.where(m.Attendance.work_date == day)
        if month:
            first, last = _month(month)
            statement = statement.where(m.Attendance.work_date.between(first, last))
        if employee:
            statement = statement.where(m.Attendance.employee_id == employee)
        items, total = await _page(db_session, statement, list_query, m.Attendance.work_date.desc(), m.Employee.name)
        return _paginated([Attendance.from_model(a) for a in items], total, list_query)

    @post(operation_id="CreateAttendance", guards=[can_create])
    async def create_attendance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[AttendanceCreate],
    ) -> Attendance:
        employee = await _employee(db_session, company, data.employee_id)
        await self._taken(db_session, employee.id, data.date)
        check_in, check_out = _time(data.check_in), _time(data.check_out)
        _check_times(check_in, check_out)
        row = m.Attendance(
            employee_id=employee.id,
            work_date=data.date,
            status=data.status,
            check_in=check_in,
            check_out=check_out,
            notes=data.notes,
        )
        row.employee = employee
        db_session.add(row)
        await db_session.flush()
        return Attendance.from_model(row)

    @get("/sheet", operation_id="GetAttendanceSheet", guards=[can_read])
    async def attendance_sheet(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        day: FromQuery[date],
    ) -> list[AttendanceSheetRow]:
        """Every employee who isn't inactive (and had joined by then), with that day's attendance and approved leave."""
        employees = list(
            (
                await db_session.scalars(
                    select(m.Employee)
                    .where(
                        m.Employee.business_id == company.id,
                        m.Employee.status != m.EmployeeStatus.INACTIVE,
                        or_(m.Employee.join_date.is_(None), m.Employee.join_date <= day),
                    )
                    .order_by(m.Employee.name)
                )
            ).unique()
        )
        ids = [e.id for e in employees]
        saved = {
            a.employee_id: a
            for a in (
                await db_session.scalars(
                    select(m.Attendance).where(m.Attendance.employee_id.in_(ids), m.Attendance.work_date == day)
                )
            ).unique()
        }
        leave = {
            r.employee_id: r.leave_type.name
            for r in (
                await db_session.scalars(
                    select(m.LeaveRequest).where(
                        m.LeaveRequest.employee_id.in_(ids),
                        m.LeaveRequest.status == m.ApprovalStatus.APPROVED,
                        m.LeaveRequest.start_date <= day,
                        m.LeaveRequest.end_date >= day,
                    )
                )
            ).unique()
        }
        return [
            AttendanceSheetRow(
                employee_id=e.id,
                employee_no=e.employee_no,
                employee=e.name,
                department=e.department.name if e.department else None,
                attendance=Attendance.from_model(saved[e.id]) if e.id in saved else None,
                on_leave=leave.get(e.id),
            )
            for e in employees
        ]

    @post("/sheet", operation_id="SaveAttendanceSheet", guards=[can_create])
    async def save_attendance_sheet(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[AttendanceSheet],
    ) -> list[Attendance]:
        """Create or replace the day's attendance of each listed employee."""
        ids = {entry.employee_id for entry in data.entries}
        employees = {
            e.id: e
            for e in (
                await db_session.scalars(
                    select(m.Employee).where(m.Employee.id.in_(ids), m.Employee.business_id == company.id)
                )
            ).unique()
        }
        if len(employees) != len(ids):
            raise ApplicationClientError("Some of these employees aren't in this company")
        saved = {
            a.employee_id: a
            for a in (
                await db_session.scalars(
                    select(m.Attendance).where(m.Attendance.employee_id.in_(ids), m.Attendance.work_date == data.date)
                )
            ).unique()
        }
        rows = []
        for entry in data.entries:
            check_in, check_out = _time(entry.check_in), _time(entry.check_out)
            _check_times(check_in, check_out)
            row = saved.get(entry.employee_id)
            if row is None:
                row = m.Attendance(employee_id=entry.employee_id, work_date=data.date)
                row.employee = employees[entry.employee_id]
                db_session.add(row)
            row.status, row.check_in, row.check_out, row.notes = entry.status, check_in, check_out, entry.notes
            rows.append(row)
        await db_session.flush()
        return [Attendance.from_model(row) for row in rows]

    @patch("/{attendance_id:uuid}", operation_id="UpdateAttendance", guards=[can_update])
    async def update_attendance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        attendance_id: FromPath[UUID],
        data: JSONBody[AttendanceUpdate],
    ) -> Attendance:
        row = await self._get(db_session, company, attendance_id)
        changes = data.to_dict()
        if "date" in changes:
            await self._taken(db_session, row.employee_id, changes["date"], row.id)
            row.work_date = changes["date"]
        if "check_in" in changes:
            row.check_in = _time(changes["check_in"])
        if "check_out" in changes:
            row.check_out = _time(changes["check_out"])
        _check_times(row.check_in, row.check_out)
        if "status" in changes:
            row.status = changes["status"]
        if "notes" in changes:
            row.notes = changes["notes"]
        await db_session.flush()
        return Attendance.from_model(row)

    @delete("/{attendance_id:uuid}", operation_id="DeleteAttendance", guards=[can_delete])
    async def delete_attendance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        attendance_id: FromPath[UUID],
    ) -> None:
        await db_session.delete(await self._get(db_session, company, attendance_id))


# ---------- Leave ----------
class LeaveController(Controller):
    path = "/hr/leaves"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    async def _get(self, session: AsyncSession, company: m.Business, request_id: UUID) -> m.LeaveRequest:
        row = await session.get(m.LeaveRequest, request_id)
        if row is None or row.employee.business_id != company.id:
            raise NotFoundException(detail="Leave request not found")
        return row

    async def _check(self, session: AsyncSession, request: m.LeaveRequest) -> None:
        if request.end_date < request.start_date:
            raise ApplicationClientError("The leave must end on or after its first day")
        if request.end_date.year != request.start_date.year:
            raise ApplicationClientError("Split leave that crosses the new year into one request per year")
        if request.days > _days(request.start_date, request.end_date):
            raise ApplicationClientError("Days can't be more than the dates cover")
        overlap = await session.scalar(
            select(m.LeaveRequest)
            .where(
                m.LeaveRequest.employee_id == request.employee_id,
                m.LeaveRequest.id != request.id if request.id else True,
                m.LeaveRequest.status != m.ApprovalStatus.REJECTED,
                m.LeaveRequest.start_date <= request.end_date,
                m.LeaveRequest.end_date >= request.start_date,
            )
            .limit(1)
        )
        if overlap is not None:
            raise ApplicationConflictError(
                f"{request.employee.name} already has {overlap.leave_type.name} from "
                f"{overlap.start_date:%d %b} to {overlap.end_date:%d %b %Y} ({overlap.status.value})"
            )

    async def _used(self, session: AsyncSession, employee_id: UUID, year: int) -> dict[tuple[UUID, str], float]:
        rows = await session.execute(
            select(m.LeaveRequest.leave_type_id, m.LeaveRequest.status, func.sum(m.LeaveRequest.days))
            .where(
                m.LeaveRequest.employee_id == employee_id,
                extract("year", m.LeaveRequest.start_date) == year,
                m.LeaveRequest.status != m.ApprovalStatus.REJECTED,
            )
            .group_by(m.LeaveRequest.leave_type_id, m.LeaveRequest.status)
        )
        return {(type_id, status.value): float(days) for type_id, status, days in rows.tuples()}

    @get(operation_id="ListLeaveRequests", guards=[can_read])
    async def list_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[LeaveRequest]:
        """Pending first, then newest."""
        statement = (
            select(m.LeaveRequest)
            .join(m.Employee, m.LeaveRequest.employee_id == m.Employee.id)
            .where(m.Employee.business_id == company.id, *_employee_search(list_query.search))
        )
        if status := _status(m.ApprovalStatus, list_query.status):
            statement = statement.where(m.LeaveRequest.status == status)
        if employee:
            statement = statement.where(m.LeaveRequest.employee_id == employee)
        pending_first = (m.LeaveRequest.status != m.ApprovalStatus.PENDING).asc()
        items, total = await _page(
            db_session, statement, list_query, pending_first, m.LeaveRequest.start_date.desc(), m.LeaveRequest.id
        )
        return _paginated([LeaveRequest.from_model(r) for r in items], total, list_query)

    @get("/types", operation_id="ListLeaveTypes", guards=[can_read])
    async def list_types(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[LeaveType]:
        rows = await db_session.scalars(
            select(m.LeaveType).where(m.LeaveType.business_id == company.id).order_by(m.LeaveType.name)
        )
        return [LeaveType.from_model(t) for t in rows.unique()]

    @post("/types", operation_id="CreateLeaveType", guards=[can_approve])
    async def create_type(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[LeaveTypeCreate],
    ) -> LeaveType:
        await self._check_type_name(db_session, company, data.name)
        leave_type = m.LeaveType(
            business_id=company.id, name=data.name.strip(), is_paid=data.is_paid, days_per_year=data.days_per_year
        )
        leave_type.business = company
        db_session.add(leave_type)
        await db_session.flush()
        return LeaveType.from_model(leave_type)

    async def _check_type_name(
        self, session: AsyncSession, company: m.Business, name: str, own: UUID | None = None
    ) -> None:
        taken = await session.scalar(
            select(m.LeaveType.id).where(
                m.LeaveType.business_id == company.id,
                func.lower(m.LeaveType.name) == name.strip().lower(),
                m.LeaveType.id != own if own else True,
            )
        )
        if taken:
            raise ApplicationConflictError(f"A leave type named {name} already exists")

    @patch("/types/{leave_type_id:uuid}", operation_id="UpdateLeaveType", guards=[can_approve])
    async def update_type(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        leave_type_id: FromPath[UUID],
        data: JSONBody[LeaveTypeUpdate],
    ) -> LeaveType:
        leave_type = await _leave_type(db_session, company, leave_type_id)
        changes = data.to_dict()
        if "name" in changes:
            await self._check_type_name(db_session, company, changes["name"], leave_type.id)
            changes["name"] = changes["name"].strip()
        for key, value in changes.items():
            setattr(leave_type, key, value)
        await db_session.flush()
        return LeaveType.from_model(leave_type)

    @delete("/types/{leave_type_id:uuid}", operation_id="DeleteLeaveType", guards=[can_approve])
    async def delete_type(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        leave_type_id: FromPath[UUID],
    ) -> None:
        leave_type = await _leave_type(db_session, company, leave_type_id)
        if await db_session.scalar(
            select(m.LeaveRequest.id).where(m.LeaveRequest.leave_type_id == leave_type.id).limit(1)
        ):
            raise ApplicationConflictError(f"{leave_type.name} is used by leave requests and can't be deleted")
        await db_session.delete(leave_type)

    @get("/balance", operation_id="GetLeaveBalance", guards=[can_read])
    async def leave_balance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee: FromQuery[UUID],
        year: FromQuery[int | None] = None,
    ) -> list[LeaveBalance]:
        """Days used (approved) and pending per leave type in the year (default: this year)."""
        await _employee(db_session, company, employee)
        used = await self._used(db_session, employee, year or company_today(company)[0].year)
        types = await db_session.scalars(
            select(m.LeaveType).where(m.LeaveType.business_id == company.id).order_by(m.LeaveType.name)
        )
        out = []
        for t in types.unique():
            approved = used.get((t.id, m.ApprovalStatus.APPROVED.value), 0.0)
            pending = used.get((t.id, m.ApprovalStatus.PENDING.value), 0.0)
            remaining = None if t.days_per_year is None else t.days_per_year - approved
            out.append(
                LeaveBalance(
                    leave_type_id=t.id,
                    leave_type=t.name,
                    is_paid=t.is_paid,
                    allowance=t.days_per_year,
                    used=approved,
                    pending=pending,
                    remaining=remaining,
                )
            )
        return out

    @post(operation_id="CreateLeaveRequest", guards=[can_create])
    async def create_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[LeaveRequestCreate],
    ) -> LeaveRequest:
        """Starts Pending. Days default to every day from start to end."""
        employee = await _employee(db_session, company, data.employee_id)
        leave_type = await _leave_type(db_session, company, data.leave_type_id)
        request = m.LeaveRequest(
            employee_id=employee.id,
            leave_type_id=leave_type.id,
            start_date=data.start_date,
            end_date=data.end_date,
            days=Decimal(str(data.days or max(_days(data.start_date, data.end_date), 1))),
            reason=data.reason,
            requested_by=current_user.id,
        )
        request.employee, request.leave_type, request.approver = employee, leave_type, None
        await self._check(db_session, request)
        db_session.add(request)
        await db_session.flush()
        return LeaveRequest.from_model(request)

    @patch("/{request_id:uuid}", operation_id="UpdateLeaveRequest", guards=[can_update])
    async def update_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request_id: FromPath[UUID],
        data: JSONBody[LeaveRequestUpdate],
    ) -> LeaveRequest:
        request = await self._get(db_session, company, request_id)
        if request.status != m.ApprovalStatus.PENDING:
            raise ApplicationClientError(f"This request is already {request.status.value.lower()}")
        changes = data.to_dict()
        if "leave_type_id" in changes:
            request.leave_type = await _leave_type(db_session, company, changes.pop("leave_type_id"))
            request.leave_type_id = request.leave_type.id
        dates_changed = "start_date" in changes or "end_date" in changes
        request.start_date = changes.pop("start_date", request.start_date)
        request.end_date = changes.pop("end_date", request.end_date)
        if "days" in changes or dates_changed:
            days = changes.pop("days", None)
            request.days = Decimal(str(days or _days(request.start_date, request.end_date)))
        if "reason" in changes:
            request.reason = changes["reason"]
        await self._check(db_session, request)
        await db_session.flush()
        return LeaveRequest.from_model(request)

    @delete("/{request_id:uuid}", operation_id="DeleteLeaveRequest", guards=[can_delete])
    async def delete_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request_id: FromPath[UUID],
    ) -> None:
        """Pending or rejected requests only; approved leave has marked attendance."""
        request = await self._get(db_session, company, request_id)
        if request.status == m.ApprovalStatus.APPROVED:
            raise ApplicationClientError("Approved leave can't be deleted")
        await db_session.delete(request)

    async def _decide(
        self,
        session: AsyncSession,
        company: m.Business,
        actor: m.User,
        request: m.LeaveRequest,
        status: m.ApprovalStatus,
    ) -> LeaveRequest:
        if request.status != m.ApprovalStatus.PENDING:
            raise ApplicationClientError(f"This request is already {request.status.value.lower()}")
        request.status, request.approved_by, request.approver = status, actor.id, actor
        request.decided_at = datetime.now(UTC)
        verb = "approved" if status == m.ApprovalStatus.APPROVED else "rejected"
        requester = await session.get(m.User, request.requested_by) if request.requested_by else None
        notify(
            session,
            business_id=company.id,
            user=requester,
            actor=actor,
            kind=f"leave_{verb}",
            title=f"{actor.name} {verb} {request.employee.name}'s {request.leave_type.name}",
            body=f"{request.start_date:%d %b} – {request.end_date:%d %b %Y} · {float(request.days):g} day(s)",
            link="/hr/leave",
        )
        await session.flush()
        return LeaveRequest.from_model(request)

    @post("/{request_id:uuid}/approve", operation_id="ApproveLeaveRequest", guards=[can_approve], status_code=200)
    async def approve_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request_id: FromPath[UUID],
    ) -> LeaveRequest:
        """Checks the yearly allowance and marks each day of the leave "On Leave" in Attendance."""
        request = await self._get(db_session, company, request_id)
        allowance = request.leave_type.days_per_year
        if allowance is not None and request.status == m.ApprovalStatus.PENDING:
            used = (await self._used(db_session, request.employee_id, request.start_date.year)).get(
                (request.leave_type_id, m.ApprovalStatus.APPROVED.value), 0.0
            )
            if used + float(request.days) > allowance:
                left = max(allowance - used, 0)
                raise ApplicationClientError(
                    f"{request.employee.name} has {left:g} of {allowance} days of {request.leave_type.name} "
                    f"left in {request.start_date.year}"
                )
        decided = await self._decide(db_session, company, current_user, request, m.ApprovalStatus.APPROVED)
        dates = [request.start_date + timedelta(days=i) for i in range(_days(request.start_date, request.end_date))]
        saved = {
            a.work_date: a
            for a in (
                await db_session.scalars(
                    select(m.Attendance).where(
                        m.Attendance.employee_id == request.employee_id, m.Attendance.work_date.in_(dates)
                    )
                )
            ).unique()
        }
        for day in dates:
            if day in saved:
                saved[day].status = m.AttendanceStatus.ON_LEAVE
            else:
                row = m.Attendance(
                    employee_id=request.employee_id,
                    work_date=day,
                    status=m.AttendanceStatus.ON_LEAVE,
                    notes=request.leave_type.name,
                )
                row.employee = request.employee
                db_session.add(row)
        return decided

    @post("/{request_id:uuid}/reject", operation_id="RejectLeaveRequest", guards=[can_approve], status_code=200)
    async def reject_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request_id: FromPath[UUID],
    ) -> LeaveRequest:
        request = await self._get(db_session, company, request_id)
        return await self._decide(db_session, company, current_user, request, m.ApprovalStatus.REJECTED)


# ---------- Payroll ----------
class PayrollController(Controller):
    path = "/hr/payroll"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    async def _get(self, session: AsyncSession, company: m.Business, record_id: UUID) -> m.PayrollRecord:
        row = await session.get(m.PayrollRecord, record_id)
        if row is None or row.employee.business_id != company.id:
            raise NotFoundException(detail="Payroll record not found")
        return row

    @staticmethod
    def _pending(row: m.PayrollRecord) -> None:
        if row.status != m.PayrollStatus.PENDING:
            raise ApplicationClientError(f"{row.employee.name}'s payroll is already paid")

    @get(operation_id="ListPayroll", guards=[can_read])
    async def list_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        month: FromQuery[Month | None] = None,
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[PayrollRecord]:
        statement = self._statement(company, list_query, month, employee)
        items, total = await _page(db_session, statement, list_query, *self.ORDER)
        return _paginated([PayrollRecord.from_model(p) for p in items], total, list_query)

    ORDER = (m.PayrollRecord.period_month.desc(), m.Employee.employee_no)

    @staticmethod
    def _statement(company: m.Business, query: ListQuery, month: str | None, employee: UUID | None) -> Any:
        statement = (
            select(m.PayrollRecord)
            .join(m.Employee, m.PayrollRecord.employee_id == m.Employee.id)
            .where(m.Employee.business_id == company.id, *_employee_search(query.search))
        )
        if status := _status(m.PayrollStatus, query.status):
            statement = statement.where(m.PayrollRecord.status == status)
        if month:
            statement = statement.where(m.PayrollRecord.period_month == _month(month)[0])
        if employee:
            statement = statement.where(m.PayrollRecord.employee_id == employee)
        return statement

    @get("/export", operation_id="ExportPayroll", guards=[can_read])
    async def export_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        month: FromQuery[Month | None] = None,
        employee: FromQuery[UUID | None] = None,
    ) -> Response[bytes]:
        """Every line matching the table's filters (month, status, search), as an Excel file with totals."""
        rows = await db_session.scalars(self._statement(company, list_query, month, employee).order_by(*self.ORDER))
        currency = company.currency
        columns = [
            xlsx.Column("Employee ID", width=12),
            xlsx.Column("Employee", width=24),
            xlsx.Column("Department", width=18),
            xlsx.Column("Month", width=10),
            xlsx.Column(f"Basic Salary ({currency})", "money", 18, total=True),
            xlsx.Column(f"Allowances ({currency})", "money", 16, total=True),
            xlsx.Column(f"Overtime ({currency})", "money", 16, total=True),
            xlsx.Column(f"Bonus ({currency})", "money", 16, total=True),
            xlsx.Column("Unpaid Days", "number", 12, total=True),
            xlsx.Column(f"Deductions ({currency})", "money", 16, total=True),
            xlsx.Column(f"Net Salary ({currency})", "money", 18, total=True),
            xlsx.Column("Status", width=10),
            xlsx.Column("Payment Date", "date", 14),
            xlsx.Column("Payment Method", width=16),
            xlsx.Column("Notes", width=30),
        ]
        data = (
            (
                p.employee.employee_no,
                p.employee.name,
                p.employee.department.name if p.employee.department else None,
                p.period_month.strftime("%Y-%m"),
                p.basic,
                p.allowance,
                p.overtime,
                p.bonus,
                p.unpaid_days,
                p.deduction,
                p.net_pay,
                p.status.value,
                p.payment_date,
                p.payment_method.value if p.payment_method else None,
                p.notes,
            )
            for p in rows.unique()
        )
        period = _month_label(month) if month else "All months"
        content = xlsx.workbook("Payroll", columns, data, f"{company.name} · Payroll · {period}")
        return xlsx.download(content, f"payroll-{company.slug}-{month or 'all'}.xlsx")

    @get("/summary", operation_id="GetPayrollSummary", guards=[can_read])
    async def payroll_summary(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        month: FromQuery[Month],
    ) -> PayrollSummary:
        rows = await db_session.execute(
            select(m.PayrollRecord.status, func.count(), func.coalesce(func.sum(m.PayrollRecord.net_pay), 0))
            .join(m.Employee, m.PayrollRecord.employee_id == m.Employee.id)
            .where(m.Employee.business_id == company.id, m.PayrollRecord.period_month == _month(month)[0])
            .group_by(m.PayrollRecord.status)
        )
        by_status = {status: (count, float(total)) for status, count, total in rows.tuples()}
        paid_count, paid = by_status.get(m.PayrollStatus.PAID, (0, 0.0))
        pending_count, pending = by_status.get(m.PayrollStatus.PENDING, (0, 0.0))
        return PayrollSummary(
            month=month,
            employees=paid_count + pending_count,
            total=paid + pending,
            paid=paid,
            pending=pending,
            paid_count=paid_count,
            pending_count=pending_count,
        )

    @post("/run", operation_id="RunPayroll", guards=[can_create], status_code=200)
    async def run_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[PayrollRun],
    ) -> PayrollRunResult:
        """A Pending line for every employee who isn't inactive and had joined by the month's end.

        Basic = their basic salary. Unpaid leave (approved) and Absent days in the month are deducted at
        basic / days in the month. Employees who already have a line for the month are left as they are.
        """
        first, last = _month(data.month)
        employees = list(
            (
                await db_session.scalars(
                    select(m.Employee).where(
                        m.Employee.business_id == company.id,
                        m.Employee.status != m.EmployeeStatus.INACTIVE,
                        or_(m.Employee.join_date.is_(None), m.Employee.join_date <= last),
                    )
                )
            ).unique()
        )
        ids = [e.id for e in employees]
        existing = set(
            await db_session.scalars(
                select(m.PayrollRecord.employee_id).where(
                    m.PayrollRecord.employee_id.in_(ids), m.PayrollRecord.period_month == first
                )
            )
        )
        unpaid: dict[UUID, Decimal] = defaultdict(Decimal)
        absences = await db_session.execute(
            select(m.Attendance.employee_id, func.count())
            .where(
                m.Attendance.employee_id.in_(ids),
                m.Attendance.status == m.AttendanceStatus.ABSENT,
                m.Attendance.work_date.between(first, last),
            )
            .group_by(m.Attendance.employee_id)
        )
        for employee_id, count in absences.tuples():
            unpaid[employee_id] += Decimal(count)
        leave = await db_session.scalars(
            select(m.LeaveRequest)
            .join(m.LeaveType, m.LeaveRequest.leave_type_id == m.LeaveType.id)
            .where(
                m.LeaveRequest.employee_id.in_(ids),
                m.LeaveRequest.status == m.ApprovalStatus.APPROVED,
                m.LeaveType.is_paid.is_(False),
                m.LeaveRequest.start_date <= last,
                m.LeaveRequest.end_date >= first,
            )
        )
        for request in leave.unique():
            overlap = _days(max(request.start_date, first), min(request.end_date, last))
            unpaid[request.employee_id] += min(Decimal(overlap), request.days)

        days_in_month = Decimal(_days(first, last))
        created = 0
        for employee in employees:
            if employee.id in existing:
                continue
            basic = employee.basic_salary or Decimal(0)
            days = unpaid.get(employee.id, Decimal(0))
            deduction = min((basic / days_in_month * days).quantize(CENT, rounding=ROUND_HALF_UP), basic)
            db_session.add(
                m.PayrollRecord(
                    employee_id=employee.id,
                    period_month=first,
                    basic=basic,
                    allowance=Decimal(0),
                    overtime=Decimal(0),
                    bonus=Decimal(0),
                    unpaid_days=days,
                    deduction=deduction,
                    status=m.PayrollStatus.PENDING,
                )
            )
            created += 1
        await db_session.flush()
        return PayrollRunResult(month=data.month, created=created, skipped=len(existing))

    @post("/pay", operation_id="PayPayroll", guards=[can_approve], status_code=200)
    async def pay_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[PayrollPay],
    ) -> list[PayrollRecord]:
        """Mark Pending lines Paid on the payment date, with the payment method."""
        rows = list(
            (
                await db_session.scalars(
                    select(m.PayrollRecord)
                    .join(m.Employee, m.PayrollRecord.employee_id == m.Employee.id)
                    .where(m.PayrollRecord.id.in_(set(data.ids)), m.Employee.business_id == company.id)
                )
            ).unique()
        )
        if len(rows) != len(set(data.ids)):
            raise NotFoundException(detail="Some of these payroll records were not found")
        for row in rows:
            self._pending(row)
        now = datetime.now(UTC)
        for row in rows:
            row.status, row.payment_date, row.payment_method, row.paid_at = (
                m.PayrollStatus.PAID,
                data.payment_date,
                data.payment_method,
                now,
            )
        await db_session.flush()
        for row in rows:
            await db_session.refresh(row, ["net_pay"])
        return [PayrollRecord.from_model(row) for row in rows]

    @patch("/{record_id:uuid}", operation_id="UpdatePayroll", guards=[can_update])
    async def update_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        record_id: FromPath[UUID],
        data: JSONBody[PayrollUpdate],
    ) -> PayrollRecord:
        row = await self._get(db_session, company, record_id)
        self._pending(row)
        for key, value in data.to_dict().items():
            setattr(row, key, value if key == "notes" else Decimal(str(value)))
        await db_session.flush()
        await db_session.refresh(row, ["net_pay"])
        if row.net_pay < 0:
            raise ApplicationClientError("Deductions can't be more than the pay")
        return PayrollRecord.from_model(row)

    @delete("/{record_id:uuid}", operation_id="DeletePayroll", guards=[can_delete])
    async def delete_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        record_id: FromPath[UUID],
    ) -> None:
        """Pending lines only; run the month again to recreate it."""
        row = await self._get(db_session, company, record_id)
        self._pending(row)
        await db_session.delete(row)
