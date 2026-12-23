"""HR & Payroll: employees, salary history, attendance, leave and payroll.

Everything belongs to the selected company (`X-Company`). HR staff enter attendance and leave; roles with
the HR "approve" permission decide leave, change salaries and mark payroll paid.

Who sees what: roles with the HR "read" permission see every employee. Anyone else sees only their own
records, once HR links their sign-in account to an employee ("Login Account"); the read endpoints below
call `_viewer` for that instead of using a permission guard.
"""

from __future__ import annotations

import calendar
import re
import secrets
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any
from uuid import UUID, uuid4

from litestar import Controller, Response, delete, get, patch, post, put
from litestar.di import NamedDependency, Provide
from litestar.exceptions import NotFoundException, PermissionDeniedException
from litestar.params import FromPath, FromQuery, JSONBody
from sqlalchemy import extract, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models as m
from app.domain.accounts.guards import is_company_super_admin, requires_permission
from app.domain.accounts.members import company_role, has_placeholder_email
from app.domain.accounts.welcome import Sender, email_sign_in
from app.domain.crm.filters import company_today
from app.domain.hr.schemas import (
    Attendance,
    AttendanceCreate,
    AttendanceRegister,
    AttendanceRegisterDay,
    AttendanceRegisterRow,
    AttendanceSettingsData,
    AttendanceSheet,
    AttendanceSheetRow,
    AttendanceUpdate,
    Employee,
    EmployeeAccount,
    EmployeeCreate,
    EmployeeLogin,
    EmployeeLoginCreate,
    EmployeeUpdate,
    HrViewer,
    LeaveBalance,
    LeaveRequest,
    LeaveRequestCreate,
    LeaveRequestUpdate,
    LeaveType,
    LeaveTypeCreate,
    LeaveTypeUpdate,
    Month,
    MyAttendanceToday,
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
from app.domain.organization.scope import ListQuery, company_members, provide_list_query
from app.domain.organization.setup import DEFAULT_MEMBER_ROLE
from app.lib import crypt, xlsx
from app.lib.exceptions import ApplicationClientError, ApplicationConflictError
from app.lib.schema import Paginated

can_read = requires_permission(m.AppModule.HR, m.PermissionAction.READ)
can_create = requires_permission(m.AppModule.HR, m.PermissionAction.CREATE)
can_update = requires_permission(m.AppModule.HR, m.PermissionAction.UPDATE)
can_delete = requires_permission(m.AppModule.HR, m.PermissionAction.DELETE)
can_approve = requires_permission(m.AppModule.HR, m.PermissionAction.APPROVE)
"""Decide leave, change salaries and mark payroll paid."""

list_query_dependency = Provide(provide_list_query, sync_to_thread=False)
STARTING_SALARY = "Starting salary"
LOGIN_ROLE = DEFAULT_MEMBER_ROLE
"""Role of a login created from HR (Marketing); admins can change it in Settings → Users."""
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
    return [
        or_(
            m.Employee.name.ilike(like, escape="\\"),
            m.Employee.employee_no.ilike(like, escape="\\"),
            m.Employee.email.ilike(like, escape="\\"),
        )
    ]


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


async def _viewer(session: AsyncSession, user: m.User, company: m.Business) -> UUID | None:
    """None when the user sees every employee (HR "read"); otherwise the id of their own employee record."""
    if user.has_permission(m.AppModule.HR, m.PermissionAction.READ, company.id):
        return None
    own = await session.scalar(
        select(m.Employee.id).where(m.Employee.business_id == company.id, m.Employee.user_id == user.id)
    )
    if own is None:
        raise PermissionDeniedException(
            detail="You can see your HR records once HR links your account to your employee record"
        )
    return own


async def _account(
    session: AsyncSession, company: m.Business, user_id: UUID | None, own: UUID | None = None
) -> m.User | None:
    """A company member to link as an employee's sign-in account, not already linked to another employee."""
    if user_id is None:
        return None
    user = await session.get(m.User, user_id)
    if user is None or not (user.is_superuser or user.membership(company.id)):
        raise ApplicationClientError("That account isn't a member of this company")
    taken = await session.scalar(
        select(m.Employee.name).where(
            m.Employee.business_id == company.id, m.Employee.user_id == user.id, m.Employee.id != own if own else True
        )
    )
    if taken:
        raise ApplicationConflictError(f"{user.email} is already the account of {taken}")
    return user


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
    try:
        year, month = (int(part) for part in value.split("-"))
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        raise ApplicationClientError(f"Unknown month '{value}'. Use YYYY-MM, e.g. 2026-12") from None


def _month_label(month: str) -> str:
    """ "December 2026" """
    return _month(month)[0].strftime("%B %Y")


def _days(start: date, end: date) -> int:
    return (end - start).days + 1


EMPLOYEE_PREFIX = "PE"
"""Employee IDs look like "PE - 001": the prefix, a spaced dash and a number of at least 3 digits."""
EMPLOYEE_NO = re.compile(rf"^(?:{EMPLOYEE_PREFIX})?\s*-?\s*(\d{{1,6}})$", re.IGNORECASE)


def _format_employee_no(number: int) -> str:
    return f"{EMPLOYEE_PREFIX} - {number:03d}"


def employee_number(text: str) -> int | None:
    """The number in a typed Employee ID ("PE - 007", "pe-7", "PE007" or just "7"), or None if it isn't one."""
    match = EMPLOYEE_NO.match(text.strip())
    return int(match.group(1)) if match and int(match.group(1)) > 0 else None


def _employee_no(text: str) -> str:
    """A typed Employee ID in the house format, e.g. "7" -> "PE - 007"."""
    number = employee_number(text)
    if number is None:
        raise ApplicationClientError(f"Use the Employee ID format {_format_employee_no(1)} (or type just the number)")
    return _format_employee_no(number)


async def _next_employee_no(session: AsyncSession, company: m.Business) -> str:
    """The number after the company's highest, for a new employee whose ID is left blank."""
    numbers = [
        employee_number(no)
        for no in await session.scalars(select(m.Employee.employee_no).where(m.Employee.business_id == company.id))
    ]
    return _format_employee_no(max((n for n in numbers if n), default=0) + 1)


async def _login_role(session: AsyncSession, user: m.User, company: m.Business, role_id: UUID | None) -> m.Role:
    """Role of a login made from HR: Marketing unless another is picked. Another role is User Management work."""
    if role_id is None:
        return await company_role(session, company.id, LOGIN_ROLE)
    role = await session.scalar(select(m.Role).where(m.Role.id == role_id, m.Role.business_id == company.id))
    if role is None:
        raise ApplicationClientError(f"{company.name} has no such role")
    if role.name.lower() != LOGIN_ROLE.lower() and not (
        user.is_superuser or user.has_permission(m.AppModule.SETTINGS, m.PermissionAction.CREATE, company.id)
    ):
        raise PermissionDeniedException(
            detail=f"Your role can only give the {LOGIN_ROLE} role (needs Setting · Create)"
        )
    if role.is_system and not is_company_super_admin(user, company.id):
        raise PermissionDeniedException(detail="Only a Super Admin can give the Super Admin role")
    return role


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


# ---------- Employees and salary ----------
class EmployeeController(Controller):
    path = "/hr/employees"
    tags = ["HR"]
    dependencies = {"list_query": list_query_dependency}

    @get("/me", operation_id="GetHrViewer")
    async def hr_viewer(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> HrViewer:
        """Whether you see every employee, and your own employee record (if HR linked your account)."""
        manage = current_user.has_permission(m.AppModule.HR, m.PermissionAction.READ, company.id)
        own = await db_session.scalar(
            select(m.Employee).where(m.Employee.business_id == company.id, m.Employee.user_id == current_user.id)
        )
        return HrViewer(manage=manage, employee=Employee.from_model(own) if own else None)

    @get(operation_id="ListEmployees")
    async def list_employees(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
    ) -> Paginated[Employee]:
        """Everyone for HR; only yourself otherwise."""
        own = await _viewer(db_session, current_user, company)
        statement = select(m.Employee).where(m.Employee.business_id == company.id, *_employee_search(list_query.search))
        if own:
            statement = statement.where(m.Employee.id == own)
        if status := _status(m.EmployeeStatus, list_query.status):
            statement = statement.where(m.Employee.status == status)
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

    @get("/accounts", operation_id="ListEmployeeAccounts", guards=[can_read])
    async def employee_accounts(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[EmployeeAccount]:
        """Company members who can sign in, for an employee's "Login Account" (with whom each is linked to)."""
        linked = {
            user_id: (employee_id, name)
            for user_id, employee_id, name in await db_session.execute(
                select(m.Employee.user_id, m.Employee.id, m.Employee.name).where(
                    m.Employee.business_id == company.id, m.Employee.user_id.is_not(None)
                )
            )
        }
        return [
            EmployeeAccount(
                id=u.id,
                name=u.name,
                email=u.email,
                employee_id=linked[u.id][0] if u.id in linked else None,
                employee=linked[u.id][1] if u.id in linked else None,
            )
            for u in await company_members(db_session, company.id)
            if not has_placeholder_email(u)
        ]

    @post(operation_id="CreateEmployee", guards=[can_create])
    async def create_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[EmployeeCreate],
    ) -> Employee:
        """The starting salary is the first Salary History entry."""
        typed = (data.employee_no or "").strip()
        number = _employee_no(typed) if typed else await _next_employee_no(db_session, company)
        await _check_employee_no(db_session, company, number)
        account = await _account(db_session, company, data.user_id)
        if account is None and data.email:
            # The company member with the same email becomes their account, unless already linked.
            match = await db_session.scalar(select(m.User).where(func.lower(m.User.email) == data.email.lower()))
            if match and match.membership(company.id):
                taken = await db_session.scalar(
                    select(m.Employee.id).where(m.Employee.business_id == company.id, m.Employee.user_id == match.id)
                )
                account = None if taken else match
        employee = m.Employee(
            business_id=company.id,
            employee_no=number,
            name=data.name.strip(),
            email=data.email,
            phone=data.phone,
            user_id=account.id if account else None,
            position=data.position,
            join_date=data.join_date,
            basic_salary=Decimal(str(data.salary)),
            status=data.status,
        )
        employee.business, employee.user = company, account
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

    @get("/{employee_id:uuid}", operation_id="GetEmployee")
    async def get_employee(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
    ) -> Employee:
        own = await _viewer(db_session, current_user, company)
        if own and own != employee_id:
            raise NotFoundException(detail="Employee not found")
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
            changes["employee_no"] = _employee_no(changes["employee_no"])
            await _check_employee_no(db_session, company, changes["employee_no"], employee.id)
        if "user_id" in changes:
            employee.user = await _account(db_session, company, changes.pop("user_id"), employee.id)
            employee.user_id = employee.user.id if employee.user else None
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
        await db_session.delete(employee)

    @post("/{employee_id:uuid}/login", operation_id="CreateEmployeeLogin", guards=[can_create], status_code=200)
    async def create_login(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        data: JSONBody[EmployeeLoginCreate | None] = None,
    ) -> EmployeeLogin:
        """Give an employee a sign-in account from their name, email and phone, and link it ("Login Account").

        The account joins this company with the picked role (Marketing if none; an admin can change it later) and a
        temporary password, shown once. If an account with that email exists, it is linked instead (and joins
        this company with that role if it wasn't a member), keeping its password.
        """
        sender = Sender.of(current_user, company)
        employee = await _employee(db_session, company, employee_id)
        role = await _login_role(db_session, current_user, company, data.role_id if data else None)
        if employee.user_id:
            raise ApplicationConflictError(f"{employee.name} already has a login account")
        if not employee.email:
            raise ApplicationClientError(f"Add {employee.name}'s email first: it is their sign-in name")
        user = await db_session.scalar(select(m.User).where(func.lower(m.User.email) == employee.email.lower()))
        password = None
        joined = False
        if user is not None:
            taken = await db_session.scalar(
                select(m.Employee.name).where(m.Employee.business_id == company.id, m.Employee.user_id == user.id)
            )
            if taken:
                raise ApplicationConflictError(f"{user.email} is already the account of {taken}")
            if not (user.is_superuser or user.membership(company.id)):
                db_session.add(m.Membership(user_id=user.id, business_id=company.id, role_id=role.id))
                joined = True
        else:
            password = secrets.token_urlsafe(9)
            user = m.User(
                email=employee.email,
                name=employee.name,
                hashed_password=await crypt.get_password_hash(password),
                phones=[employee.phone] if employee.phone else [],
                status=m.RecordStatus.ACTIVE,
                default_business_id=company.id,
            )
            user.memberships = [m.Membership(business_id=company.id, role_id=role.id)]
            db_session.add(user)
            await db_session.flush()
        employee.user_id, employee.user = user.id, user
        await db_session.flush()
        # A new account gets its sign-in details; an existing one is told it can now use this company.
        sent = (
            await email_sign_in(user, sender, "new" if password else "added", password) if password or joined else None
        )
        return EmployeeLogin(
            employee=Employee.from_model(employee),
            name=user.name,
            email=user.email,
            temporary_password=password,
            existing_account=password is None,
            emailed=bool(sent and sent.emailed),
            email_problem=sent.problem if sent else None,
        )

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

    @get(operation_id="ListSalaryHistory")
    async def list_salary_history(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[SalaryChange]:
        """Newest first. Read-only: entries are written when a salary is set or changed. Only yours unless HR."""
        own = await _viewer(db_session, current_user, company)
        employee = own or employee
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

    @get("/export", operation_id="ExportSalaryHistory")
    async def export_salary_history(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Response[bytes]:
        """Every entry matching the table's search (and employee), as an Excel file."""
        own = await _viewer(db_session, current_user, company)
        employee = own or employee
        rows = await db_session.scalars(self._statement(company, list_query, employee).order_by(*self.ORDER))
        today, zone = company_today(company)
        columns = [
            xlsx.Column("Employee ID", width=12),
            xlsx.Column("Employee", width=24),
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
AUTO_ABSENT_DAYS = 62
"""How far back automatic Absent looks (the window stays small; older gaps are HR's to fill)."""


async def attendance_settings(session: AsyncSession, company: m.Business) -> m.AttendanceSettings:
    """The company's working hours, created with the defaults (09:00, 10 minutes' grace, Mon-Fri) on first use.
    Automatic Absent starts from that day, so nothing is marked for the past."""
    row = await session.scalar(select(m.AttendanceSettings).where(m.AttendanceSettings.business_id == company.id))
    if row is None:
        row = m.AttendanceSettings(business_id=company.id, auto_absent_since=company_today(company)[0])
        row.business = company
        session.add(row)
        await session.flush()
    return row


async def mark_absences(session: AsyncSession, company: m.Business) -> int:
    """Mark Absent every past working day on which an active employee with a Login Account has no attendance and
    no approved leave. Runs before attendance is read (lists, payroll, KPIs), so nothing needs to be scheduled."""
    settings = await attendance_settings(session, company)
    if not settings.auto_absent or settings.auto_absent_since is None:
        return 0
    today = company_today(company)[0]
    first = max(settings.auto_absent_since, today - timedelta(days=AUTO_ABSENT_DAYS))
    last = today - timedelta(days=1)
    if first > last:
        return 0
    employees = list(
        (
            await session.scalars(
                select(m.Employee).where(
                    m.Employee.business_id == company.id,
                    m.Employee.status == m.EmployeeStatus.ACTIVE,
                    m.Employee.user_id.is_not(None),
                    or_(m.Employee.join_date.is_(None), m.Employee.join_date <= last),
                )
            )
        ).unique()
    )
    if not employees:
        return 0
    ids = [e.id for e in employees]
    taken = set(
        (
            await session.execute(
                select(m.Attendance.employee_id, m.Attendance.work_date).where(
                    m.Attendance.employee_id.in_(ids), m.Attendance.work_date.between(first, last)
                )
            )
        )
        .tuples()
        .all()
    )
    for start, end, employee_id in (
        await session.execute(
            select(m.LeaveRequest.start_date, m.LeaveRequest.end_date, m.LeaveRequest.employee_id).where(
                m.LeaveRequest.employee_id.in_(ids),
                m.LeaveRequest.status == m.ApprovalStatus.APPROVED,
                m.LeaveRequest.start_date <= last,
                m.LeaveRequest.end_date >= first,
            )
        )
    ).tuples():
        taken.update((employee_id, start + timedelta(days=i)) for i in range(_days(start, end)))
    now = datetime.now(UTC)
    rows = [
        {
            "id": uuid4(),
            "employee_id": e.id,
            "work_date": day,
            "status": m.AttendanceStatus.ABSENT,
            "source": "Auto",
            "notes": "No check-in",
            "created_at": now,
            "updated_at": now,
        }
        for day in (first + timedelta(days=i) for i in range(_days(first, last)))
        if day.isoweekday() in settings.work_days
        for e in employees
        if (e.join_date is None or e.join_date <= day) and (e.id, day) not in taken
    ]
    if rows:
        # Two requests at once may both try: the unique (employee, day) rule keeps one row.
        await session.execute(
            pg_insert(m.Attendance).values(rows).on_conflict_do_nothing(constraint="uq_attendance_employee_date")
        )
    return len(rows)


async def _own_employee(session: AsyncSession, user: m.User, company: m.Business) -> m.Employee | None:
    return await session.scalar(
        select(m.Employee).where(m.Employee.business_id == company.id, m.Employee.user_id == user.id)
    )


def _now(company: m.Business) -> tuple[date, time]:
    today, zone = company_today(company)
    now = datetime.now(zone)
    return today, time(now.hour, now.minute)


def _late_after(settings: m.AttendanceSettings) -> time:
    start = datetime.combine(date.min, settings.work_start) + timedelta(minutes=settings.grace_minutes)
    return start.time()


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

    async def _today(self, session: AsyncSession, user: m.User, company: m.Business) -> MyAttendanceToday:
        settings = await attendance_settings(session, company)
        today, now = _now(company)
        employee = await _own_employee(session, user, company)
        row = leave = None
        if employee is not None:
            row = await session.scalar(
                select(m.Attendance).where(m.Attendance.employee_id == employee.id, m.Attendance.work_date == today)
            )
            leave = await session.scalar(
                select(m.LeaveType.name)
                .join(m.LeaveRequest, m.LeaveRequest.leave_type_id == m.LeaveType.id)
                .where(
                    m.LeaveRequest.employee_id == employee.id,
                    m.LeaveRequest.status == m.ApprovalStatus.APPROVED,
                    m.LeaveRequest.start_date <= today,
                    m.LeaveRequest.end_date >= today,
                )
                .limit(1)
            )
        return MyAttendanceToday(
            date=today,
            now=now.strftime("%H:%M"),
            employee=Employee.from_model(employee) if employee else None,
            attendance=Attendance.from_model(row) if row else None,
            on_leave=leave,
            work_day=today.isoweekday() in settings.work_days,
            late_after=_late_after(settings).strftime("%H:%M"),
            settings=AttendanceSettingsData.from_model(settings),
        )

    @get("/today", operation_id="GetMyAttendanceToday")
    async def my_today(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> MyAttendanceToday:
        """Your Check In / Check Out card for today (company time)."""
        return await self._today(db_session, current_user, company)

    @post("/check-in", operation_id="CheckIn", status_code=200)
    async def check_in(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> MyAttendanceToday:
        """Check yourself in now: Present up to start + grace (09:10 by default), Late after."""
        settings = await attendance_settings(db_session, company)
        if not settings.self_check_in:
            raise ApplicationClientError("Self check-in is turned off: HR records attendance")
        employee = await _own_employee(db_session, current_user, company)
        if employee is None:
            raise PermissionDeniedException(detail="Your account isn't linked to an employee record. Ask HR.")
        today, now = _now(company)
        card = await self._today(db_session, current_user, company)
        if card.on_leave:
            raise ApplicationClientError(f"You're on approved {card.on_leave} today")
        row = await db_session.scalar(
            select(m.Attendance).where(m.Attendance.employee_id == employee.id, m.Attendance.work_date == today)
        )
        if row is not None and row.check_in is not None:
            raise ApplicationConflictError(f"You already checked in at {row.check_in:%H:%M}")
        if row is None:
            row = m.Attendance(employee_id=employee.id, work_date=today)
            row.employee = employee
            db_session.add(row)
        late = today.isoweekday() in settings.work_days and now > _late_after(settings)
        row.check_in, row.source = now, "Self"
        row.status = m.AttendanceStatus.LATE if late else m.AttendanceStatus.PRESENT
        await db_session.flush()
        return await self._today(db_session, current_user, company)

    @post("/check-out", operation_id="CheckOut", status_code=200)
    async def check_out(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> MyAttendanceToday:
        """Check yourself out now (after checking in today)."""
        employee = await _own_employee(db_session, current_user, company)
        if employee is None:
            raise PermissionDeniedException(detail="Your account isn't linked to an employee record. Ask HR.")
        today, now = _now(company)
        row = await db_session.scalar(
            select(m.Attendance).where(m.Attendance.employee_id == employee.id, m.Attendance.work_date == today)
        )
        if row is None or row.check_in is None:
            raise ApplicationClientError("Check in first")
        if row.check_out is not None:
            raise ApplicationConflictError(f"You already checked out at {row.check_out:%H:%M}")
        row.check_out = max(now, row.check_in)
        await db_session.flush()
        return await self._today(db_session, current_user, company)

    @get("/settings", operation_id="GetAttendanceSettings")
    async def get_settings(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> AttendanceSettingsData:
        return AttendanceSettingsData.from_model(await attendance_settings(db_session, company))

    @put("/settings", operation_id="SaveAttendanceSettings", guards=[can_approve])
    async def save_settings(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[AttendanceSettingsData],
    ) -> AttendanceSettingsData:
        """Working hours (HR, Manager, Admin). Turning automatic Absent on starts it from today."""
        row = await attendance_settings(db_session, company)
        if data.auto_absent and not row.auto_absent:
            row.auto_absent_since = company_today(company)[0]
        row.work_start = time.fromisoformat(data.work_start)
        row.grace_minutes, row.work_days = data.grace_minutes, sorted(set(data.work_days))
        row.self_check_in, row.auto_absent = data.self_check_in, data.auto_absent
        await db_session.flush()
        return AttendanceSettingsData.from_model(row)

    @get(operation_id="ListAttendance")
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
        """Newest day first. `day` or `month` ("2026-12") narrows it to that day or month. Only yours unless HR."""
        await mark_absences(db_session, company)
        own = await _viewer(db_session, current_user, company)
        employee = own or employee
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

    @get("/register", operation_id="GetAttendanceRegister")
    async def attendance_register(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        month: FromQuery[Month],
    ) -> AttendanceRegister:
        """A month at a glance: every employee who isn't inactive (and had joined by the month's end), plus anyone
        with attendance that month, with each day's attendance and the month's totals. Only yours unless HR."""
        await mark_absences(db_session, company)
        own = await _viewer(db_session, current_user, company)
        settings = await attendance_settings(db_session, company)
        first, last = _month(month)
        recorded = select(m.Attendance.employee_id).where(m.Attendance.work_date.between(first, last))
        statement = select(m.Employee).where(
            m.Employee.business_id == company.id,
            *_employee_search(list_query.search),
            or_(
                (m.Employee.status != m.EmployeeStatus.INACTIVE)
                & or_(m.Employee.join_date.is_(None), m.Employee.join_date <= last),
                m.Employee.id.in_(recorded),
            ),
        )
        if own:
            statement = statement.where(m.Employee.id == own)
        employees = list((await db_session.scalars(statement.order_by(m.Employee.name))).unique())
        days = [first + timedelta(days=i) for i in range(_days(first, last))]
        saved: dict[tuple[UUID, date], m.Attendance] = {
            (a.employee_id, a.work_date): a
            for a in (
                await db_session.scalars(
                    select(m.Attendance).where(
                        m.Attendance.employee_id.in_([e.id for e in employees]),
                        m.Attendance.work_date.between(first, last),
                    )
                )
            ).unique()
        }
        rows = []
        for e in employees:
            cells = [saved.get((e.id, day)) for day in days]
            count = Counter(a.status for a in cells if a)
            rows.append(
                AttendanceRegisterRow(
                    employee_id=e.id,
                    employee_no=e.employee_no,
                    employee=e.name,
                    days=[Attendance.from_model(a) if a else None for a in cells],
                    present=count[m.AttendanceStatus.PRESENT],
                    late=count[m.AttendanceStatus.LATE],
                    absent=count[m.AttendanceStatus.ABSENT],
                    on_leave=count[m.AttendanceStatus.ON_LEAVE],
                )
            )
        return AttendanceRegister(
            month=month,
            today=company_today(company)[0],
            days=[AttendanceRegisterDay(date=day, work_day=day.isoweekday() in settings.work_days) for day in days],
            rows=rows,
        )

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
        await mark_absences(db_session, company)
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
            row.source = "HR"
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
        row.source = "HR"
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

    @get(operation_id="ListLeaveRequests")
    async def list_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[LeaveRequest]:
        """Pending first, then newest. Only yours unless HR."""
        own = await _viewer(db_session, current_user, company)
        employee = own or employee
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

    @get("/types", operation_id="ListLeaveTypes")
    async def list_types(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[LeaveType]:
        await _viewer(db_session, current_user, company)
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

    @get("/balance", operation_id="GetLeaveBalance")
    async def leave_balance(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee: FromQuery[UUID],
        year: FromQuery[int | None] = None,
    ) -> list[LeaveBalance]:
        """Days used (approved) and pending per leave type in the year (default: this year). Yours unless HR."""
        own = await _viewer(db_session, current_user, company)
        if own and own != employee:
            raise NotFoundException(detail="Employee not found")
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

    @post(operation_id="CreateLeaveRequest")
    async def create_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[LeaveRequestCreate],
    ) -> LeaveRequest:
        """Starts Pending; days default to every day from start to end.

        HR (HR "create") enters leave for anyone. Everyone else requests their own (their account must be an
        employee's Login Account), and the people who can approve it are notified.
        """
        manager = current_user.has_permission(m.AppModule.HR, m.PermissionAction.CREATE, company.id)
        own = None if manager else await _viewer(db_session, current_user, company)
        employee_id = data.employee_id or own
        if employee_id is None:
            raise ApplicationClientError("Choose the employee")
        if own and employee_id != own:
            raise PermissionDeniedException(detail="You can only request leave for yourself")
        employee = await _employee(db_session, company, employee_id)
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
        if own:
            when = f"{request.start_date:%d %b} – {request.end_date:%d %b %Y} · {float(request.days):g} day(s)"
            for approver in await company_members(db_session, company.id):
                if approver.has_permission(m.AppModule.HR, m.PermissionAction.APPROVE, company.id):
                    notify(
                        db_session,
                        business_id=company.id,
                        user=approver,
                        actor=current_user,
                        kind="leave_requested",
                        title=f"{employee.name} requested {leave_type.name}",
                        body=when,
                        link="/hr/leave",
                    )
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

    @delete("/{request_id:uuid}", operation_id="DeleteLeaveRequest")
    async def delete_leave(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request_id: FromPath[UUID],
    ) -> None:
        """Pending or rejected requests only; approved leave has marked attendance.

        HR (HR "delete") removes any; employees can cancel their own pending requests.
        """
        request = await self._get(db_session, company, request_id)
        if not current_user.has_permission(m.AppModule.HR, m.PermissionAction.DELETE, company.id):
            own = await _viewer(db_session, current_user, company)
            if request.employee_id != own or request.status != m.ApprovalStatus.PENDING:
                raise PermissionDeniedException(detail="You can only cancel your own pending requests")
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
                saved[day].status, saved[day].source = m.AttendanceStatus.ON_LEAVE, "Leave"
            else:
                row = m.Attendance(
                    employee_id=request.employee_id,
                    work_date=day,
                    status=m.AttendanceStatus.ON_LEAVE,
                    source="Leave",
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

    @get(operation_id="ListPayroll")
    async def list_payroll(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        month: FromQuery[Month | None] = None,
        employee: FromQuery[UUID | None] = None,
    ) -> Paginated[PayrollRecord]:
        """Only yours unless HR."""
        own = await _viewer(db_session, current_user, company)
        statement = self._statement(company, list_query, month, own or employee)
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

    @get("/export", operation_id="ExportPayroll")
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
        own = await _viewer(db_session, current_user, company)
        employee = own or employee
        rows = await db_session.scalars(self._statement(company, list_query, month, employee).order_by(*self.ORDER))
        currency = company.currency
        columns = [
            xlsx.Column("Employee ID", width=12),
            xlsx.Column("Employee", width=24),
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

    @get("/summary", operation_id="GetPayrollSummary")
    async def payroll_summary(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        month: FromQuery[Month],
    ) -> PayrollSummary:
        """The month's totals: yours only unless HR."""
        own = await _viewer(db_session, current_user, company)
        rows = await db_session.execute(
            select(m.PayrollRecord.status, func.count(), func.coalesce(func.sum(m.PayrollRecord.net_pay), 0))
            .join(m.Employee, m.PayrollRecord.employee_id == m.Employee.id)
            .where(
                m.Employee.business_id == company.id,
                m.PayrollRecord.period_month == _month(month)[0],
                m.PayrollRecord.employee_id == own if own else True,
            )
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
        await mark_absences(db_session, company)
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
        """Delete one payroll line, Pending or Paid (a paid one is removed from the records for good).

        Run the month again to recreate it.
        """
        row = await self._get(db_session, company, record_id)
        await db_session.delete(row)

    @delete("/run", operation_id="DeletePayrollRun", guards=[can_delete], status_code=200)
    async def delete_run(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        month: FromQuery[Month],
    ) -> dict[str, int]:
        """Undo "Run Payroll" for a month: every Pending line goes. Paid lines stay (undo their payment first)."""
        rows = list(
            (
                await db_session.scalars(
                    select(m.PayrollRecord)
                    .join(m.Employee, m.PayrollRecord.employee_id == m.Employee.id)
                    .where(m.Employee.business_id == company.id, m.PayrollRecord.period_month == _month(month)[0])
                )
            ).unique()
        )
        pending = [r for r in rows if r.status == m.PayrollStatus.PENDING]
        for row in pending:
            await db_session.delete(row)
        return {"deleted": len(pending), "paid": len(rows) - len(pending)}

    @post("/{record_id:uuid}/unpay", operation_id="UndoPayrollPayment", guards=[can_approve], status_code=200)
    async def undo_payment(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        record_id: FromPath[UUID],
    ) -> PayrollRecord:
        """Back to Pending (e.g. marked paid by mistake), so it can be changed or deleted."""
        row = await self._get(db_session, company, record_id)
        if row.status != m.PayrollStatus.PAID:
            raise ApplicationClientError(f"{row.employee.name}'s payroll isn't paid")
        row.status, row.payment_date, row.payment_method, row.paid_at = m.PayrollStatus.PENDING, None, None, None
        await db_session.flush()
        await db_session.refresh(row, ["net_pay"])
        return PayrollRecord.from_model(row)
