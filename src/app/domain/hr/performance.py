"""HR performance: monthly KPI targets with automatic actuals, and quarterly manager reviews.

Each KPI is counted by the system for one employee and one month (company time zone):
- Sales / Activities / Projects come from the employee's sign-in account ("Login Account"): leads and cards
  where they are the salesperson or the consultant, CRM activities assigned to them, project cards they are a
  member of.
- Attendance comes from the employee's attendance rows.

Score: each KPI's achievement (actual vs target, capped at 120%) weighted, over the KPIs that had something to
measure. 100%+ = Exceeds, 80-99% = Meets, below 80% = Below. A quarterly review's final score is 70% the
quarter's KPI score (the average of its months) and 30% the manager's competency ratings.

Roles with the HR "approve" permission (HR, Manager, Admin, Super Admin) set targets and write reviews;
everyone else sees only their own scorecards and submitted reviews.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from litestar import Controller, delete, get, post, put
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException, PermissionDeniedException
from litestar.params import FromPath, FromQuery, JSONBody, QueryParameter
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models as m
from app.domain.accounts.guards import is_company_super_admin
from app.domain.crm.filters import company_today
from app.domain.hr.controllers import _employee, _month, _viewer, can_approve, mark_absences
from app.domain.hr.schemas import (
    EmployeeRef,
    KpiActualInput,
    KpiCopy,
    KpiLine,
    KpiMetric,
    KpiMetricInput,
    KpiTargetSet,
    Month,
    Quarter,
    Review,
    ReviewInput,
    ReviewMonth,
    ReviewSummary,
    ReviewVersion,
    Scorecard,
    ScorecardSummary,
    ScoreSeries,
    ScoreTrend,
)
from app.domain.notifications.controllers import notify
from app.lib.exceptions import ApplicationClientError

CAP = 1.2
"""Achievement counts up to 120% of a target."""
KPI_WEIGHT = 70
"""Share of the KPI score in a review's final score; the rest is the manager's rating."""
COMPETENCIES = ("Quality of work", "Teamwork", "Communication", "Reliability", "Initiative")
NOT_STARTED, DRAFT, SUBMITTED = "Not started", "Draft", "Submitted"
MANAGER_ROLE = "Manager"
CUSTOM_PREFIX = "custom_"
"""Keys of a company's own KPIs."""


def super_admin_or_manager(user: m.User, company: m.Business) -> bool:
    """The client's choice of who edits submitted reviews, manages custom KPIs and types in actuals."""
    role = user.role_in(company.id)
    return is_company_super_admin(user, company.id) or (role is not None and role.name == MANAGER_ROLE)


def _require_super_admin_or_manager(user: m.User, company: m.Business) -> None:
    if not super_admin_or_manager(user, company):
        raise PermissionDeniedException(detail="Only Super Admin and Manager can do this")


Actuals = dict[UUID, float | None]
"""Employee id -> actual (None: nothing to measure)."""


@dataclass
class Period:
    first: date
    last: date
    start: datetime
    """`first` at midnight in the company's time zone."""
    end: datetime
    """The day after `last`, at midnight."""
    zone: ZoneInfo
    today: date


def _period(company: m.Business, month: str) -> Period:
    first, last = _month(month)
    today, zone = company_today(company)
    start = datetime.combine(first, time(), zone)
    end = datetime.combine(last + timedelta(days=1), time(), zone)
    return Period(first, last, start, end, zone, today)


@dataclass
class Metric:
    label: str
    group: str
    unit: str
    higher_is_better: bool
    needs_account: bool
    description: str
    count: Callable[[AsyncSession, m.Business, list[m.Employee], Period], Awaitable[Actuals]] | None
    """None for a company's own KPIs: their actuals are typed in."""


# ---------- counting ----------
def _accounts(employees: list[m.Employee]) -> dict[UUID, UUID]:
    """Sign-in account -> employee."""
    return {e.user_id: e.id for e in employees if e.user_id}


def _credit(accounts: dict[UUID, UUID], *users: UUID | None) -> set[UUID]:
    """The employees credited for a record: each listed account that belongs to one of them."""
    return {accounts[u] for u in users if u in accounts}


def _with_accounts(employees: list[m.Employee], counts: dict[UUID, float]) -> Actuals:
    """A count for everyone with a Login Account (0 if nothing happened); None for the others."""
    return {e.id: (counts.get(e.id, 0.0) if e.user_id else None) for e in employees}


def _percent(part: dict[UUID, int], whole: dict[UUID, int], employees: list[m.Employee]) -> Actuals:
    return {e.id: (round(100 * part.get(e.id, 0) / whole[e.id], 1) if whole.get(e.id) else None) for e in employees}


async def _leads(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    accounts = _accounts(employees)
    rows = await session.execute(
        select(m.Contact.salesperson_id, m.Contact.owner_id).where(
            m.Contact.business_id == company.id,
            m.Contact.kind == m.ContactKind.LEAD,
            m.Contact.created_at >= p.start,
            m.Contact.created_at < p.end,
            or_(m.Contact.salesperson_id.in_(accounts), m.Contact.owner_id.in_(accounts)),
        )
    )
    counts: dict[UUID, float] = defaultdict(float)
    for salesperson, owner in rows.tuples():
        for employee in _credit(accounts, salesperson, owner):
            counts[employee] += 1
    return _with_accounts(employees, counts)


async def _opportunities(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    accounts = _accounts(employees)
    rows = await session.execute(
        select(m.Deal.owner_id, m.Deal.consultant_id).where(
            m.Deal.business_id == company.id,
            m.Deal.created_at >= p.start,
            m.Deal.created_at < p.end,
            or_(m.Deal.owner_id.in_(accounts), m.Deal.consultant_id.in_(accounts)),
        )
    )
    counts: dict[UUID, float] = defaultdict(float)
    for owner, consultant in rows.tuples():
        for employee in _credit(accounts, owner, consultant):
            counts[employee] += 1
    return _with_accounts(employees, counts)


async def _outcomes(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> tuple[dict[UUID, list[Decimal]], dict[UUID, int]]:
    """Deals marked Won (with their amounts) and Lost in the month, per employee. A deal counts once, by the
    last Won/Lost change in the month."""
    accounts = _accounts(employees)
    log = m.ActivityLog
    rows = await session.execute(
        select(log.entity_id, log.data["to"].astext, m.Deal.owner_id, m.Deal.consultant_id, m.Deal.amount)
        .join(m.Deal, m.Deal.id == log.entity_id)
        .where(
            log.business_id == company.id,
            log.entity_type == "deal",
            log.data["field"].astext == "status",
            log.data["to"].astext.in_(("Won", "Lost")),
            log.created_at >= p.start,
            log.created_at < p.end,
            or_(m.Deal.owner_id.in_(accounts), m.Deal.consultant_id.in_(accounts)),
        )
        .order_by(log.created_at)
    )
    last: dict[UUID, tuple[str, UUID | None, UUID | None, Decimal | None]] = {}
    for deal_id, outcome, owner, consultant, amount in rows.tuples():
        last[deal_id] = (outcome, owner, consultant, amount)
    won: dict[UUID, list[Decimal]] = defaultdict(list)
    lost: dict[UUID, int] = defaultdict(int)
    for outcome, owner, consultant, amount in last.values():
        for employee in _credit(accounts, owner, consultant):
            if outcome == "Won":
                won[employee].append(amount or Decimal(0))
            else:
                lost[employee] += 1
    return won, lost


async def _deals_won(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    won, _ = await _outcomes(session, company, employees, p)
    return _with_accounts(employees, {e: float(len(amounts)) for e, amounts in won.items()})


async def _won_amount(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    won, _ = await _outcomes(session, company, employees, p)
    return _with_accounts(employees, {e: float(sum(amounts)) for e, amounts in won.items()})


async def _win_rate(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    won, lost = await _outcomes(session, company, employees, p)
    decided = {e.id: len(won.get(e.id, [])) + lost.get(e.id, 0) for e in employees if e.user_id}
    return _percent({e: len(a) for e, a in won.items()}, decided, employees)


async def _due_activities(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> list[tuple[UUID, date, datetime | None]]:
    """(employee, due date, done at) for CRM activities assigned to them and due in the month."""
    accounts = _accounts(employees)
    rows = await session.execute(
        select(m.DealActivity.assigned_to_id, m.DealActivity.due_date, m.DealActivity.done_at)
        .join(m.Deal, m.Deal.id == m.DealActivity.deal_id)
        .where(
            m.Deal.business_id == company.id,
            m.DealActivity.assigned_to_id.in_(accounts),
            m.DealActivity.due_date.between(p.first, p.last),
        )
    )
    return [(accounts[user], due, done) for user, due, done in rows.tuples()]


def _on_time(due: date, done: datetime | None, zone: ZoneInfo) -> bool:
    return done is not None and done.astimezone(zone).date() <= due


async def _activities_on_time(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> Actuals:
    rows = await _due_activities(session, company, employees, p)
    whole: dict[UUID, int] = defaultdict(int)
    part: dict[UUID, int] = defaultdict(int)
    for employee, due, done in rows:
        whole[employee] += 1
        part[employee] += _on_time(due, done, p.zone)
    return _percent(part, whole, employees)


async def _overdue_activities(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> Actuals:
    rows = await _due_activities(session, company, employees, p)
    counts: dict[UUID, float] = defaultdict(float)
    for employee, due, done in rows:
        late = (done is None and due < p.today) or (done is not None and not _on_time(due, done, p.zone))
        counts[employee] += late
    return _with_accounts(employees, counts)


async def _follow_ups_done(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> Actuals:
    accounts = _accounts(employees)
    log = m.ActivityLog
    rows = await session.execute(
        select(log.actor_id, func.count())
        .where(
            log.business_id == company.id,
            log.entity_type == "deal",
            log.data["field"].astext == "follow_up_date",
            log.data["to"].astext == "Done",
            log.actor_id.in_(accounts),
            log.created_at >= p.start,
            log.created_at < p.end,
        )
        .group_by(log.actor_id)
    )
    return _with_accounts(employees, {accounts[user]: float(n) for user, n in rows.tuples()})


async def _completed_cards(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> list[tuple[UUID, date | None, datetime]]:
    accounts = _accounts(employees)
    rows = await session.execute(
        select(m.task_member.c.user_id, m.Task.due_date, m.Task.completed_at)
        .join(m.Task, m.Task.id == m.task_member.c.task_id)
        .join(m.Board, m.Board.id == m.Task.board_id)
        .where(
            m.Board.business_id == company.id,
            m.task_member.c.user_id.in_(accounts),
            m.Task.completed_at >= p.start,
            m.Task.completed_at < p.end,
        )
    )
    return [(accounts[user], due, done) for user, due, done in rows.tuples()]


async def _cards_completed(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> Actuals:
    counts: dict[UUID, float] = defaultdict(float)
    for employee, _, _ in await _completed_cards(session, company, employees, p):
        counts[employee] += 1
    return _with_accounts(employees, counts)


async def _cards_on_time(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
    whole: dict[UUID, int] = defaultdict(int)
    part: dict[UUID, int] = defaultdict(int)
    for employee, due, done in await _completed_cards(session, company, employees, p):
        if due is not None:
            whole[employee] += 1
            part[employee] += _on_time(due, done, p.zone)
    return _percent(part, whole, employees)


async def _attendance(
    session: AsyncSession, employees: list[m.Employee], p: Period
) -> dict[UUID, dict[m.AttendanceStatus, int]]:
    rows = await session.execute(
        select(m.Attendance.employee_id, m.Attendance.status, func.count())
        .where(
            m.Attendance.employee_id.in_([e.id for e in employees]),
            m.Attendance.work_date.between(p.first, p.last),
        )
        .group_by(m.Attendance.employee_id, m.Attendance.status)
    )
    out: dict[UUID, dict[m.AttendanceStatus, int]] = defaultdict(dict)
    for employee, status, n in rows.tuples():
        out[employee][status] = n
    return out


async def _attendance_rate(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period
) -> Actuals:
    days = await _attendance(session, employees, p)
    s = m.AttendanceStatus
    present = {e: d.get(s.PRESENT, 0) + d.get(s.LATE, 0) for e, d in days.items()}
    worked = {e: present[e] + d.get(s.ABSENT, 0) for e, d in days.items()}
    return _percent(present, worked, employees)


def _days_with(status: m.AttendanceStatus) -> Callable[..., Awaitable[Actuals]]:
    async def count(session: AsyncSession, company: m.Business, employees: list[m.Employee], p: Period) -> Actuals:
        days = await _attendance(session, employees, p)
        return {e.id: float(days.get(e.id, {}).get(status, 0)) for e in employees}

    return count


METRICS: dict[str, Metric] = {
    "leads_handled": Metric(
        "New leads",
        "Sales",
        "count",
        True,
        True,
        "Leads added in the month where they are salesperson or owner.",
        _leads,
    ),
    "opportunities": Metric(
        "Leads converted",
        "Sales",
        "count",
        True,
        True,
        "Pipeline cards created in the month (leads converted) where they are salesperson or consultant.",
        _opportunities,
    ),
    "deals_won": Metric(
        "Deals won",
        "Sales",
        "count",
        True,
        True,
        "Cards marked Won in the month (salesperson or consultant).",
        _deals_won,
    ),
    "won_amount": Metric(
        "Won amount", "Sales", "money", True, True, "Total amount of the cards they won in the month.", _won_amount
    ),
    "win_rate": Metric(
        "Win rate", "Sales", "percent", True, True, "Won ÷ (Won + Lost) of the cards closed in the month.", _win_rate
    ),
    "activities_on_time": Metric(
        "Activities done on time",
        "Activities",
        "percent",
        True,
        True,
        "Share of the CRM activities assigned to them and due in the month that were done by the due date.",
        _activities_on_time,
    ),
    "overdue_activities": Metric(
        "Overdue activities",
        "Activities",
        "count",
        False,
        True,
        "CRM activities due in the month that were done late or are still open past their due date.",
        _overdue_activities,
    ),
    "follow_ups_done": Metric(
        "Follow-ups done",
        "Activities",
        "count",
        True,
        True,
        "Follow-ups they marked Done in the month.",
        _follow_ups_done,
    ),
    "cards_completed": Metric(
        "Project cards completed",
        "Projects",
        "count",
        True,
        True,
        "Project cards completed in the month where they are a member.",
        _cards_completed,
    ),
    "cards_on_time": Metric(
        "Project cards on time",
        "Projects",
        "percent",
        True,
        True,
        "Share of the cards they completed in the month (with a due date) that were done by the due date.",
        _cards_on_time,
    ),
    "attendance_rate": Metric(
        "Attendance rate",
        "Attendance",
        "percent",
        True,
        False,
        "(Present + Late) ÷ (Present + Late + Absent) days in the month; leave doesn't count.",
        _attendance_rate,
    ),
    "late_days": Metric(
        "Late days",
        "Attendance",
        "count",
        False,
        False,
        "Days marked Late in the month.",
        _days_with(m.AttendanceStatus.LATE),
    ),
    "absent_days": Metric(
        "Absent days",
        "Attendance",
        "count",
        False,
        False,
        "Days marked Absent in the month.",
        _days_with(m.AttendanceStatus.ABSENT),
    ),
}


async def company_metrics(session: AsyncSession, company: m.Business) -> dict[str, Metric]:
    """The KPIs the system counts plus the company's own (typed-in) ones."""
    custom = await session.scalars(
        select(m.KpiDefinition).where(m.KpiDefinition.business_id == company.id).order_by(m.KpiDefinition.label)
    )
    return {
        **METRICS,
        **{
            d.key: Metric(d.label, "Custom", d.unit, d.higher_is_better, False, d.description or "", None)
            for d in custom
        },
    }


# ---------- scoring ----------
def achievement(actual: float | None, target: float, higher_is_better: bool) -> float | None:
    """Share of the target reached (1.0 = on target), capped at CAP. None when there was nothing to measure."""
    if actual is None:
        return None
    if higher_is_better:
        value = 1.0 if target <= 0 else actual / target
    elif actual <= 0:
        value = CAP if target > 0 else 1.0
    else:
        value = target / actual
    return round(min(max(value, 0.0), CAP), 4)


def band(score: float | None) -> str | None:
    if score is None:
        return None
    return "Exceeds" if score >= 100 else "Meets" if score >= 80 else "Below"  # noqa: PLR2004


def weighted(lines: list[KpiLine]) -> float | None:
    measured = [line for line in lines if line.achievement is not None]
    total = sum(line.weight for line in measured)
    if not total:
        return None
    return round(sum(line.achievement * line.weight for line in measured) / total, 1)  # type: ignore[operator]


def _scorecard(employee: m.Employee, month: str, lines: list[KpiLine]) -> Scorecard:
    score = weighted(lines)
    measured = sum(line.weight for line in lines if line.achievement is not None)
    return Scorecard(
        employee=_ref(employee), month=month, lines=lines, score=score, band=band(score), measured_weight=measured
    )


def _metric(key: str, x: Metric) -> KpiMetric:
    return KpiMetric(
        key=key,
        label=x.label,
        group=x.group,
        unit=x.unit,
        higher_is_better=x.higher_is_better,
        needs_account=x.needs_account,
        description=x.description,
        custom=x.count is None,
    )


def _ref(e: m.Employee) -> EmployeeRef:
    return EmployeeRef(id=e.id, employee_no=e.employee_no, name=e.name, has_account=e.user_id is not None)


async def _team(session: AsyncSession, company: m.Business, own: UUID | None) -> list[m.Employee]:
    """Everyone who isn't inactive (HR), or just yourself."""
    condition = m.Employee.id == own if own else m.Employee.status != m.EmployeeStatus.INACTIVE
    rows = await session.scalars(
        select(m.Employee).where(m.Employee.business_id == company.id, condition).order_by(m.Employee.name)
    )
    return list(rows.unique())


async def scorecards(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], month: str
) -> dict[UUID, list[KpiLine]]:
    """Each employee's KPI lines for the month, with actuals counted now."""
    await mark_absences(session, company)
    p = _period(company, month)
    targets = list(
        await session.scalars(
            select(m.KpiTarget)
            .where(
                m.KpiTarget.employee_id.in_([e.id for e in employees]),
                m.KpiTarget.period_month == p.first,
            )
            .order_by(m.KpiTarget.weight.desc(), m.KpiTarget.metric)
        )
    )
    metrics = await company_metrics(session, company)
    # Count only what someone hasn't typed in by hand.
    counted = {t.metric for t in targets if t.manual_actual is None and (mt := metrics.get(t.metric)) and mt.count}
    actuals = {key: await metrics[key].count(session, company, employees, p) for key in counted}  # type: ignore[misc]
    lines: dict[UUID, list[KpiLine]] = {e.id: [] for e in employees}
    for t in targets:
        metric = metrics.get(t.metric)
        if metric is None:
            continue
        manual = t.manual_actual is not None
        actual = float(t.manual_actual) if manual else actuals.get(t.metric, {}).get(t.employee_id)
        lines[t.employee_id].append(
            KpiLine(
                metric=t.metric,
                label=metric.label,
                unit=metric.unit,
                higher_is_better=metric.higher_is_better,
                target=float(t.target),
                weight=t.weight,
                actual=actual,
                manual=manual,
                custom=metric.count is None,
                achievement=None
                if (a := achievement(actual, float(t.target), metric.higher_is_better)) is None
                else round(a * 100, 1),
            )
        )
    return lines


# ---------- quarters ----------
def _quarter(value: str) -> tuple[date, list[str]]:
    """First day of "2026-Q4" and its months ("2026-10", …)."""
    year, q = int(value[:4]), int(value[-1])
    first_month = 3 * (q - 1) + 1
    return date(year, first_month, 1), [f"{year}-{first_month + i:02d}" for i in range(3)]


def _manager_rating(ratings: dict[str, int]) -> float | None:
    values = [ratings[c] for c in COMPETENCIES if c in ratings]
    return round(sum(values) / len(values) / 5 * 100, 1) if values else None


def _final(kpi: float | None, manager: float | None) -> float | None:
    if manager is None:
        return None
    if kpi is None:
        return manager
    return round((kpi * KPI_WEIGHT + manager * (100 - KPI_WEIGHT)) / 100, 1)


async def _quarter_kpis(
    session: AsyncSession, company: m.Business, employees: list[m.Employee], quarter: str
) -> dict[UUID, list[ReviewMonth]]:
    _, months = _quarter(quarter)
    out: dict[UUID, list[ReviewMonth]] = {e.id: [] for e in employees}
    for month in months:
        lines = await scorecards(session, company, employees, month)
        for e in employees:
            score = weighted(lines[e.id])
            out[e.id].append(ReviewMonth(month=month, score=score, band=band(score)))
    return out


def _average(months: list[ReviewMonth]) -> float | None:
    scores = [mo.score for mo in months if mo.score is not None]
    return round(sum(scores) / len(scores), 1) if scores else None


def _summary(
    e: m.Employee, quarter: str, review: m.PerformanceReview | None, months: list[ReviewMonth]
) -> ReviewSummary:
    if review is not None and review.submitted_at is not None:
        kpi = float(review.kpi_score) if review.kpi_score is not None else None
        final = float(review.final_score) if review.final_score is not None else None
        status = SUBMITTED
    else:
        kpi = _average(months)
        final = _final(kpi, _manager_rating(review.ratings) if review else None)
        status = DRAFT if review else NOT_STARTED
    manager = _manager_rating(review.ratings) if review else None
    return ReviewSummary(
        employee=_ref(e),
        quarter=quarter,
        status=status,
        kpi_score=kpi,
        manager_rating=manager,
        final_score=final,
        band=band(final),
    )


class PerformanceController(Controller):
    path = "/hr/performance"
    tags = ["HR"]

    @get("/metrics", operation_id="ListKpiMetrics")
    async def list_metrics(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[KpiMetric]:
        """The KPIs the system can count, then the company's own (group "Custom")."""
        return [_metric(key, x) for key, x in (await company_metrics(db_session, company)).items()]

    @post("/metrics", operation_id="CreateKpiMetric", guards=[can_approve], status_code=201)
    async def create_metric(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[KpiMetricInput],
    ) -> KpiMetric:
        """A new KPI of the company's own (Super Admin and Manager). Its actuals are typed in each month."""
        _require_super_admin_or_manager(current_user, company)
        await self._check_label(db_session, company, data.label)
        row = m.KpiDefinition(
            business_id=company.id,
            key=f"{CUSTOM_PREFIX}{uuid4().hex[:10]}",
            label=data.label.strip(),
            unit=data.unit,
            higher_is_better=data.higher_is_better,
            description=(data.description or "").strip() or None,
        )
        db_session.add(row)
        await db_session.flush()
        return _metric(row.key, (await company_metrics(db_session, company))[row.key])

    @put("/metrics/{key:str}", operation_id="UpdateKpiMetric", guards=[can_approve])
    async def update_metric(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        key: FromPath[str],
        data: JSONBody[KpiMetricInput],
    ) -> KpiMetric:
        """Edit one of the company's own KPIs (the system's KPIs can't be changed)."""
        _require_super_admin_or_manager(current_user, company)
        row = await self._custom(db_session, company, key)
        await self._check_label(db_session, company, data.label, own=row.id)
        row.label, row.unit, row.higher_is_better = data.label.strip(), data.unit, data.higher_is_better
        row.description = (data.description or "").strip() or None
        await db_session.flush()
        return _metric(row.key, (await company_metrics(db_session, company))[row.key])

    @delete("/metrics/{key:str}", operation_id="DeleteKpiMetric", guards=[can_approve])
    async def delete_metric(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        key: FromPath[str],
    ) -> None:
        """Only while no employee has it as a target (past scorecards keep their history)."""
        _require_super_admin_or_manager(current_user, company)
        row = await self._custom(db_session, company, key)
        used = await db_session.scalar(select(func.count()).where(m.KpiTarget.metric == row.key)) or 0
        if used:
            raise ApplicationClientError(
                f"{row.label} is a target for {used} employee-month(s). Remove it from those targets first."
            )
        await db_session.delete(row)

    async def _custom(self, session: AsyncSession, company: m.Business, key: str) -> m.KpiDefinition:
        row = await session.scalar(
            select(m.KpiDefinition).where(m.KpiDefinition.business_id == company.id, m.KpiDefinition.key == key)
        )
        if row is None:
            raise NotFoundException(detail="Only the company's own KPIs can be changed")
        return row

    async def _check_label(
        self, session: AsyncSession, company: m.Business, label: str, own: UUID | None = None
    ) -> None:
        name = label.strip().lower()
        if any(x.label.lower() == name for x in METRICS.values()) or await session.scalar(
            select(m.KpiDefinition.id).where(
                m.KpiDefinition.business_id == company.id,
                func.lower(m.KpiDefinition.label) == name,
                m.KpiDefinition.id != own if own else True,
            )
        ):
            raise ApplicationClientError(f"There is already a KPI called {label.strip()}")

    @put("/actuals/{employee_id:uuid}", operation_id="SetKpiActual", guards=[can_approve])
    async def set_actual(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        month: FromQuery[Month],
        data: JSONBody[KpiActualInput],
    ) -> Scorecard:
        """Type in the actual for one of the employee's KPIs that month (Super Admin and Manager), or send none to
        go back to the system's count."""
        _require_super_admin_or_manager(current_user, company)
        employee = await _employee(db_session, company, employee_id)
        target = await db_session.scalar(
            select(m.KpiTarget).where(
                m.KpiTarget.employee_id == employee.id,
                m.KpiTarget.period_month == _month(month)[0],
                m.KpiTarget.metric == data.metric,
            )
        )
        if target is None:
            raise ApplicationClientError("Set this KPI as a target for the month first")
        target.manual_actual = None if data.actual is None else Decimal(str(data.actual))
        target.manual_by_id = None if data.actual is None else current_user.id
        await db_session.flush()
        lines = (await scorecards(db_session, company, [employee], month))[employee.id]
        return _scorecard(employee, month, lines)

    @get("/scorecards", operation_id="ListScorecards")
    async def list_scorecards(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        month: FromQuery[Month],
    ) -> list[ScorecardSummary]:
        """The month's score per employee (everyone for HR; only yours otherwise)."""
        own = await _viewer(db_session, current_user, company)
        employees = await _team(db_session, company, own)
        lines = await scorecards(db_session, company, employees, month)
        return [
            ScorecardSummary(
                employee=_ref(e),
                targets=len(lines[e.id]),
                score=(score := weighted(lines[e.id])),
                band=band(score),
            )
            for e in employees
        ]

    @get("/scorecards/{employee_id:uuid}", operation_id="GetScorecard")
    async def get_scorecard(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        month: FromQuery[Month],
    ) -> Scorecard:
        own = await _viewer(db_session, current_user, company)
        if own and own != employee_id:
            raise NotFoundException(detail="Employee not found")
        employee = await _employee(db_session, company, employee_id)
        lines = (await scorecards(db_session, company, [employee], month))[employee.id]
        return _scorecard(employee, month, lines)

    @get("/trend", operation_id="GetScoreTrend")
    async def score_trend(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        month: FromQuery[Month],
        months: Annotated[int, QueryParameter(ge=2, le=12)] = 6,
    ) -> ScoreTrend:
        """Scores for the `months` months ending with `month` (everyone for HR; only yours otherwise)."""
        own = await _viewer(db_session, current_user, company)
        employees = await _team(db_session, company, own)
        year, mo = (int(x) for x in month.split("-"))
        keys = []
        for back in range(months - 1, -1, -1):
            y, n = divmod(mo - 1 - back, 12)
            keys.append(f"{year + y}-{n + 1:02d}")
        scores: dict[UUID, list[float | None]] = {e.id: [] for e in employees}
        team: list[float | None] = []
        for key in keys:
            lines = await scorecards(db_session, company, employees, key)
            month_scores = []
            for e in employees:
                score = weighted(lines[e.id])
                scores[e.id].append(score)
                if score is not None:
                    month_scores.append(score)
            team.append(round(sum(month_scores) / len(month_scores), 1) if month_scores else None)
        return ScoreTrend(
            months=keys,
            team=team,
            employees=[
                ScoreSeries(employee=_ref(e), scores=scores[e.id])
                for e in employees
                if any(x is not None for x in scores[e.id])
            ],
        )

    @put("/targets/{employee_id:uuid}", operation_id="SetKpiTargets", guards=[can_approve])
    async def set_targets(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        month: FromQuery[Month],
        data: JSONBody[KpiTargetSet],
    ) -> Scorecard:
        """Replace the employee's KPIs for the month. Weights must add up to 100 (or send none to clear)."""
        employee = await _employee(db_session, company, employee_id)
        keys = [t.metric for t in data.targets]
        metrics = await company_metrics(db_session, company)
        if unknown := [k for k in keys if k not in metrics]:
            raise ApplicationClientError(f"Unknown KPI: {', '.join(unknown)}")
        if len(set(keys)) != len(keys):
            raise ApplicationClientError("Each KPI can be used once a month")
        if data.targets and sum(t.weight for t in data.targets) != 100:  # noqa: PLR2004
            raise ApplicationClientError("The weights must add up to 100%")
        first = _month(month)[0]
        # Typed-in actuals stay with their KPI when the targets are saved again.
        manual: dict[str, tuple[Decimal | None, UUID | None]] = {}
        for old in await db_session.scalars(
            select(m.KpiTarget).where(m.KpiTarget.employee_id == employee.id, m.KpiTarget.period_month == first)
        ):
            manual[old.metric] = (old.manual_actual, old.manual_by_id)
            await db_session.delete(old)
        await db_session.flush()
        db_session.add_all(
            m.KpiTarget(
                business_id=company.id,
                employee_id=employee.id,
                period_month=first,
                metric=t.metric,
                target=Decimal(str(t.target)),
                weight=t.weight,
                set_by_id=current_user.id,
                manual_actual=manual.get(t.metric, (None, None))[0],
                manual_by_id=manual.get(t.metric, (None, None))[1],
            )
            for t in data.targets
        )
        await db_session.flush()
        lines = (await scorecards(db_session, company, [employee], month))[employee.id]
        return _scorecard(employee, month, lines)

    @post("/targets/copy", operation_id="CopyKpiTargets", guards=[can_approve], status_code=200)
    async def copy_targets(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[KpiCopy],
    ) -> dict[str, int]:
        """Copy every employee's KPIs from one month to another, for employees with none in that month yet."""
        source, target = _month(data.from_month)[0], _month(data.to_month)[0]
        if source == target:
            raise ApplicationClientError("Pick two different months")
        rows = list(
            await db_session.scalars(
                select(m.KpiTarget).where(m.KpiTarget.business_id == company.id, m.KpiTarget.period_month == source)
            )
        )
        already = set(
            await db_session.scalars(
                select(m.KpiTarget.employee_id).where(
                    m.KpiTarget.business_id == company.id, m.KpiTarget.period_month == target
                )
            )
        )
        copied = {r.employee_id for r in rows if r.employee_id not in already}
        db_session.add_all(
            m.KpiTarget(
                business_id=company.id,
                employee_id=r.employee_id,
                period_month=target,
                metric=r.metric,
                target=r.target,
                weight=r.weight,
                set_by_id=current_user.id,
            )
            for r in rows
            if r.employee_id in copied
        )
        await db_session.flush()
        return {"employees": len(copied), "skipped": len({r.employee_id for r in rows} & already)}

    # ---------- quarterly reviews ----------
    @get("/reviews", operation_id="ListReviews")
    async def list_reviews(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        quarter: FromQuery[Quarter],
    ) -> list[ReviewSummary]:
        """Everyone's review for the quarter (HR), or only your own once it is submitted."""
        own = await _viewer(db_session, current_user, company)
        employees = await _team(db_session, company, own)
        start, _ = _quarter(quarter)
        reviews = {
            r.employee_id: r
            for r in (
                await db_session.scalars(
                    select(m.PerformanceReview).where(
                        m.PerformanceReview.employee_id.in_([e.id for e in employees]),
                        m.PerformanceReview.quarter_start == start,
                    )
                )
            ).unique()
        }
        if own:
            employees = [e for e in employees if e.id in reviews and reviews[e.id].submitted_at is not None]
        months = await _quarter_kpis(db_session, company, employees, quarter)
        return [_summary(e, quarter, reviews.get(e.id), months[e.id]) for e in employees]

    async def _review(
        self, session: AsyncSession, company: m.Business, employee: m.Employee, quarter: str
    ) -> m.PerformanceReview | None:
        return await session.scalar(
            select(m.PerformanceReview).where(
                m.PerformanceReview.employee_id == employee.id,
                m.PerformanceReview.quarter_start == _quarter(quarter)[0],
            )
        )

    async def _detail(
        self,
        session: AsyncSession,
        company: m.Business,
        employee: m.Employee,
        quarter: str,
        *,
        history: bool = True,
        editor: bool = False,
    ) -> Review:
        review = await self._review(session, company, employee, quarter)
        months = (await _quarter_kpis(session, company, [employee], quarter))[employee.id]
        summary = _summary(employee, quarter, review, months)
        versions = await _versions(session, review) if review and history else []
        return Review(
            **{f: getattr(summary, f) for f in summary.__struct_fields__},
            competencies=list(COMPETENCIES),
            ratings=dict(review.ratings) if review else {},
            comments=review.comments if review else None,
            months=months,
            reviewer=review.reviewer.name if review and review.reviewer else None,
            submitted_at=review.submitted_at if review else None,
            kpi_weight=KPI_WEIGHT,
            history=versions,
            can_edit_submitted=editor,
        )

    @get("/reviews/{employee_id:uuid}", operation_id="GetReview")
    async def get_review(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        quarter: FromQuery[Quarter],
    ) -> Review:
        """The quarter's review (a blank one to start from if there is none yet). Yours once submitted."""
        own = await _viewer(db_session, current_user, company)
        employee = await _employee(db_session, company, employee_id)
        if own:
            review = await self._review(db_session, company, employee, quarter)
            if own != employee_id or review is None or review.submitted_at is None:
                raise NotFoundException(detail="Review not found")
        return await self._detail(
            db_session,
            company,
            employee,
            quarter,
            history=own is None,
            editor=own is None and super_admin_or_manager(current_user, company),
        )

    @put("/reviews/{employee_id:uuid}", operation_id="SaveReview", guards=[can_approve])
    async def save_review(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        quarter: FromQuery[Quarter],
        data: JSONBody[ReviewInput],
    ) -> Review:
        """Save a draft: competency ratings (1-5) and comments.

        Saving a submitted review edits it: the submitted version is kept in its history, the scores are worked out
        again and the employee is told it was updated."""
        employee = await _employee(db_session, company, employee_id)
        if unknown := [c for c in data.ratings if c not in COMPETENCIES]:
            raise ApplicationClientError(f"Unknown competency: {', '.join(unknown)}")
        review = await self._review(db_session, company, employee, quarter)
        if review is not None and review.submitted_at is not None:
            if not super_admin_or_manager(current_user, company):
                raise PermissionDeniedException(detail="Only Super Admin and Manager can edit a submitted review")
            if missing := [c for c in COMPETENCIES if c not in data.ratings]:
                raise ApplicationClientError(f"Rate every competency: {', '.join(missing)}")
            await _keep_version(db_session, review)
            review.ratings, review.comments = dict(data.ratings), (data.comments or "").strip() or None
            await _submit(db_session, company, employee, quarter, review, current_user, edited=True)
            return await self._detail(db_session, company, employee, quarter, editor=True)
        if review is None:
            review = m.PerformanceReview(
                business_id=company.id, employee_id=employee.id, quarter_start=_quarter(quarter)[0]
            )
            db_session.add(review)
        review.ratings, review.comments = dict(data.ratings), (data.comments or "").strip() or None
        review.reviewer_id, review.reviewer = current_user.id, current_user
        await db_session.flush()
        return await self._detail(
            db_session, company, employee, quarter, editor=super_admin_or_manager(current_user, company)
        )

    @post("/reviews/{employee_id:uuid}/submit", operation_id="SubmitReview", guards=[can_approve], status_code=200)
    async def submit_review(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        employee_id: FromPath[UUID],
        quarter: FromQuery[Quarter],
    ) -> Review:
        """Submit the review with its scores. The employee can then see it (and is notified)."""
        employee = await _employee(db_session, company, employee_id)
        review = await self._review(db_session, company, employee, quarter)
        if review is None:
            raise ApplicationClientError("Rate every competency and save the review first")
        if review.submitted_at is not None:
            raise ApplicationClientError("This review is already submitted")
        if missing := [c for c in COMPETENCIES if c not in review.ratings]:
            raise ApplicationClientError(f"Rate every competency first: {', '.join(missing)}")
        await _submit(db_session, company, employee, quarter, review, current_user, edited=False)
        return await self._detail(
            db_session, company, employee, quarter, editor=super_admin_or_manager(current_user, company)
        )


async def _versions(session: AsyncSession, review: m.PerformanceReview) -> list[ReviewVersion]:
    rows = await session.scalars(
        select(m.PerformanceReviewVersion)
        .where(m.PerformanceReviewVersion.review_id == review.id)
        .order_by(m.PerformanceReviewVersion.version.desc())
    )
    out = []
    for v in rows.unique():
        final = float(v.final_score) if v.final_score is not None else None
        out.append(
            ReviewVersion(
                version=v.version,
                ratings=dict(v.ratings),
                comments=v.comments,
                kpi_score=float(v.kpi_score) if v.kpi_score is not None else None,
                manager_rating=_manager_rating(v.ratings),
                final_score=final,
                band=band(final),
                reviewer=v.reviewer.name if v.reviewer else None,
                submitted_at=v.submitted_at,
            )
        )
    return out


async def _keep_version(session: AsyncSession, review: m.PerformanceReview) -> None:
    """Copy the submitted review into its history before it is edited."""
    count = await session.scalar(select(func.count()).where(m.PerformanceReviewVersion.review_id == review.id))
    session.add(
        m.PerformanceReviewVersion(
            review_id=review.id,
            version=(count or 0) + 1,
            ratings=dict(review.ratings),
            comments=review.comments,
            kpi_score=review.kpi_score,
            final_score=review.final_score,
            reviewer_id=review.reviewer_id,
            submitted_at=review.submitted_at,
        )
    )


async def _submit(
    session: AsyncSession,
    company: m.Business,
    employee: m.Employee,
    quarter: str,
    review: m.PerformanceReview,
    reviewer: m.User,
    *,
    edited: bool,
) -> None:
    """Fix the scores, stamp the reviewer and time, and tell the employee (it is ready, or it was updated)."""
    months = (await _quarter_kpis(session, company, [employee], quarter))[employee.id]
    kpi = _average(months)
    final = _final(kpi, _manager_rating(review.ratings))
    review.kpi_score = None if kpi is None else Decimal(str(kpi))
    review.final_score = None if final is None else Decimal(str(final))
    review.reviewer_id, review.reviewer = reviewer.id, reviewer
    review.submitted_at = datetime.now(UTC)
    account = await session.get(m.User, employee.user_id) if employee.user_id else None
    label = quarter.replace("-", " ")
    notify(
        session,
        business_id=company.id,
        user=account,
        actor=reviewer,
        kind="review_updated" if edited else "review_submitted",
        title=f"Your {label} performance review was updated" if edited else f"Your {label} performance review is ready",
        body=f"Final score {final:g}% ({band(final)})" if final is not None else None,
        link="/hr/reviews",
    )
    await session.flush()


__all__ = ["METRICS", "PerformanceController", "achievement", "band", "weighted"]
