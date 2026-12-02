"""Pipeline filters and chart totals, shared by the board (GET /crm/pipeline) and the chart (GET /crm/deals/stats).

Filters come as query parameters. Repeating a parameter widens it (`owner=me&owner=none`: mine OR
unassigned); different parameters narrow each other (owner AND follow-up), as in Odoo's search panel.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import and_, or_

from app.db import models as m
from app.lib.exceptions import ApplicationClientError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from litestar.datastructures import MultiDict

PLATFORMS: dict[str, tuple[str, tuple[str, ...]]] = {
    "facebook": ("Facebook", ("facebook.com", "fb.com", "fb.me")),
    "instagram": ("Instagram", ("instagram.com",)),
    "messenger": ("Messenger", ("messenger.com", "m.me")),
    "whatsapp": ("WhatsApp", ("wa.me", "whatsapp.com")),
    "tiktok": ("TikTok", ("tiktok.com",)),
    "linkedin": ("LinkedIn", ("linkedin.com",)),
    "x": ("X", ("x.com", "twitter.com")),
    "youtube": ("YouTube", ("youtube.com", "youtu.be")),
    "telegram": ("Telegram", ("t.me", "telegram.me")),
}
"""Social platforms by link host; the same list as the frontend's `social.ts`."""

FOLLOW_UP = ("today", "overdue", "week", "none")
PERIODS = ("month", "last30", "year")
DIMENSIONS = ("stage", "owner", "consultant", "university", "platform", "tag", "created", "closing", "followup")
INTERVALS = ("day", "week", "month", "year")
MEASURES = ("count", "amount", "priority")
NONE = "none"


HIDDEN_LEAD_STATUSES = (m.LeadStatus.UNQUALIFIED, m.LeadStatus.LOST)


def on_board() -> Any:
    """Cards of Unqualified or Lost leads are kept off the pipeline, its chart and the Follow-up tab."""
    return ~m.Deal.contact.has(m.Contact.lead_status.in_(HIDDEN_LEAD_STATUSES))


def company_today(company: m.Business) -> tuple[date, ZoneInfo]:
    try:
        zone = ZoneInfo(company.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    return datetime.now(zone).date(), zone


def platform_condition(link: Any, platforms: list[str]) -> Any:
    """`link` (a social media link column) is on one of `platforms` (keys of PLATFORMS, "other" or "none")."""
    known = [or_(*(link.ilike(f"%://{h}%") | link.ilike(f"%.{h}%") for h in hosts)) for _, hosts in PLATFORMS.values()]
    parts = [known[list(PLATFORMS).index(p)] for p in platforms if p in PLATFORMS]
    if "other" in platforms:
        parts.append(and_(link.is_not(None), *(~k for k in known)))
    if NONE in platforms:
        parts.append(link.is_(None))
    return or_(*parts)


def platform_of(link: str | None) -> str:
    if not link:
        return NONE
    host = re.sub(r"^https?://", "", link.lower()).split("/", 1)[0].split("?", 1)[0].removeprefix("www.")
    for key, (_, hosts) in PLATFORMS.items():
        if any(host == h or host.endswith(f".{h}") for h in hosts):
            return key
    return "other"


def _uuids(values: list[str], name: str) -> list[UUID]:
    try:
        return [UUID(v) for v in values]
    except ValueError:
        raise ApplicationClientError(f"'{name}' must be ids") from None


def _choices(values: list[str], allowed: Iterable[str], name: str) -> list[str]:
    allowed = tuple(allowed)
    if bad := [v for v in values if v not in allowed]:
        raise ApplicationClientError(f"Unknown {name}: {', '.join(bad)}. Use {', '.join(allowed)}")
    return values


@dataclass
class DealFilters:
    q: str = ""
    owner: list[str] = field(default_factory=list)
    """User ids, `me` or `none`."""
    consultant: list[str] = field(default_factory=list)
    university: list[str] = field(default_factory=list)
    stage: list[UUID] = field(default_factory=list)
    tag: list[str] = field(default_factory=list)
    platform: list[str] = field(default_factory=list)
    priority: int = 0
    """At least this many stars."""
    follow_up: list[str] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    closing: list[str] = field(default_factory=list)

    @classmethod
    def from_query(cls, params: MultiDict[str]) -> DealFilters:
        def people(name: str) -> list[str]:
            values = params.getall(name, [])
            _uuids([v for v in values if v not in ("me", NONE)], name)
            return values

        priority = params.get("priority") or "0"
        if not priority.isdigit() or not 0 <= int(priority) <= 5:
            raise ApplicationClientError("'priority' is a number of stars, 0 to 5")
        university = params.getall("university", [])
        _uuids([v for v in university if v != NONE], "university")
        return cls(
            q=(params.get("q") or "").strip(),
            owner=people("owner"),
            consultant=people("consultant"),
            university=university,
            stage=_uuids(params.getall("stage", []), "stage"),
            tag=[t for t in params.getall("tag", []) if t],
            platform=_choices(params.getall("platform", []), [*PLATFORMS, "other", NONE], "platform"),
            priority=int(priority),
            follow_up=_choices(params.getall("followUp", []), FOLLOW_UP, "followUp"),
            created=_choices(params.getall("created", []), PERIODS, "created"),
            closing=_choices(params.getall("closing", []), ("month", "next_month", "overdue"), "closing"),
        )

    def conditions(self, company: m.Business, user: m.User) -> list[Any]:
        today, zone = company_today(company)
        where: list[Any] = [m.Deal.business_id == company.id, on_board()]

        def person(column: Any, values: list[str]) -> Any:
            ids = [user.id if v == "me" else UUID(v) for v in values if v != NONE]
            parts = [column.in_(ids)] if ids else []
            if NONE in values:
                parts.append(column.is_(None))
            return or_(*parts)

        def contact(condition: Any) -> Any:
            return m.Deal.contact.has(condition)

        if self.q:
            like = f"%{self.q}%"
            where.append(
                or_(
                    m.Deal.name.ilike(like),
                    contact(
                        or_(
                            m.Contact.email.ilike(like),
                            m.Contact.phone.ilike(like),
                            m.Contact.social_media_link.ilike(like),
                        )
                    ),
                )
            )
        if self.owner:
            where.append(person(m.Deal.owner_id, self.owner))
        if self.consultant:
            where.append(person(m.Deal.consultant_id, self.consultant))
        if self.university:
            where.append(person(m.Deal.university_id, self.university))
        if self.stage:
            where.append(m.Deal.stage_id.in_(self.stage))
        if self.tag:
            where.append(m.Deal.tags.overlap(self.tag))
        if self.priority:
            where.append(m.Deal.rating >= self.priority)
        if self.platform:
            on_platform = contact(platform_condition(m.Contact.social_media_link, self.platform))
            where.append(or_(on_platform, m.Deal.contact_id.is_(None)) if NONE in self.platform else on_platform)
        if self.follow_up:
            due = m.Contact.follow_up_date
            options = {
                "today": contact(due == today),
                "overdue": contact(due < today),
                "week": contact(due.between(today, today + timedelta(days=6))),
                "none": or_(m.Deal.contact_id.is_(None), contact(due.is_(None))),
            }
            where.append(or_(*(options[f] for f in self.follow_up)))
        if self.created:
            start_of = lambda d: datetime.combine(d, time.min, zone).astimezone(UTC)  # noqa: E731
            options = {
                "month": m.Deal.opened_at >= start_of(today.replace(day=1)),
                "last30": m.Deal.opened_at >= start_of(today - timedelta(days=29)),
                "year": m.Deal.opened_at >= start_of(today.replace(month=1, day=1)),
            }
            where.append(or_(*(options[c] for c in self.created)))
        if self.closing:
            first = today.replace(day=1)
            next_first = (first + timedelta(days=32)).replace(day=1)
            after_next = (next_first + timedelta(days=32)).replace(day=1)
            closing = m.Deal.expected_date
            options = {
                "month": and_(closing >= first, closing < next_first),
                "next_month": and_(closing >= next_first, closing < after_next),
                "overdue": closing < today,
            }
            where.append(or_(*(options[c] for c in self.closing)))
        return where


# ---------- chart totals ----------
Key = tuple[str, str, Any]
"""(key, label, sort value) of one group."""


def _date_key(value: date | None, interval: str) -> Key:
    if value is None:
        return (NONE, "No date", (1, date.max))
    if interval == "day":
        return (value.isoformat(), value.strftime("%-d %b %Y"), (0, value))
    if interval == "week":
        year, week, _ = value.isocalendar()
        monday = value - timedelta(days=value.weekday())
        return (f"{year}-W{week:02d}", f"W{week} {year}", (0, monday))
    if interval == "month":
        return (value.strftime("%Y-%m"), value.strftime("%b %Y"), (0, value.replace(day=1)))
    return (str(value.year), str(value.year), (0, date(value.year, 1, 1)))


def _person(user: m.User | None, empty: str) -> Key:
    return (str(user.id), user.name, (0, user.name.lower())) if user else (NONE, empty, (1, ""))


def key_function(dimension: str, interval: str, zone: ZoneInfo) -> Callable[[m.Deal], list[Key]]:
    """Group keys of a deal on one dimension. Tags give one key per tag (a deal counts under each)."""
    if dimension == "stage":
        return lambda d: [(str(d.stage_id), d.stage.name, (0, d.stage.position))]
    if dimension == "owner":
        return lambda d: [_person(d.owner, "No sales person")]
    if dimension == "consultant":
        return lambda d: [_person(d.consultant, "No consultant")]
    if dimension == "university":
        return lambda d: [
            (str(d.university.id), d.university.name, (0, d.university.name.lower()))
            if d.university
            else (NONE, "No university", (1, ""))
        ]
    if dimension == "platform":

        def platform(d: m.Deal) -> list[Key]:
            key = platform_of(d.contact.social_media_link if d.contact else None)
            order = [*PLATFORMS, "other", NONE]
            label = PLATFORMS[key][0] if key in PLATFORMS else {"other": "Other site", NONE: "No link"}[key]
            return [(key, label, (0, order.index(key)))]

        return platform
    if dimension == "tag":
        return lambda d: [(t, t, (0, t.lower())) for t in d.tags] or [(NONE, "No tag", (1, ""))]
    if dimension == "created":
        return lambda d: [_date_key(d.opened_at.astimezone(zone).date() if d.opened_at else None, interval)]
    if dimension == "closing":
        return lambda d: [_date_key(d.expected_date, interval)]
    return lambda d: [_date_key(d.contact.follow_up_date if d.contact else None, interval)]


def parse_group(value: str) -> tuple[str, str]:
    """`stage`, or a date dimension with an interval: `created:month`."""
    dimension, _, interval = value.partition(":")
    if dimension not in DIMENSIONS:
        raise ApplicationClientError(f"Can't group by '{dimension}'. Use {', '.join(DIMENSIONS)}")
    if dimension in ("created", "closing", "followup"):
        interval = interval or "month"
        if interval not in INTERVALS:
            raise ApplicationClientError(f"Group dates by {', '.join(INTERVALS)}")
    return dimension, interval


def measure_value(deal: m.Deal, measure: str) -> float:
    if measure == "amount":
        return float(deal.amount or 0)
    if measure == "priority":
        return float(deal.rating)
    return 1.0


def totals(
    deals: Iterable[m.Deal], group_by: list[str], measure: str, zone: ZoneInfo
) -> tuple[list[Key], list[Key], dict[tuple[str, str], float]]:
    """Groups on the x axis, series (second grouping, or one), and the measure per (group, series).

    Priority is an average; count and amount are sums.
    """
    first = key_function(*parse_group(group_by[0]), zone)
    second = key_function(*parse_group(group_by[1]), zone) if len(group_by) > 1 else (lambda _d: [("all", "", (0, 0))])
    groups: dict[str, Key] = {}
    series: dict[str, Key] = {}
    sums: dict[tuple[str, str], float] = defaultdict(float)
    counts: dict[tuple[str, str], int] = defaultdict(int)
    for deal in deals:
        value = measure_value(deal, measure)
        for g in first(deal):
            groups.setdefault(g[0], g)
            for s in second(deal):
                series.setdefault(s[0], s)
                sums[(g[0], s[0])] += value
                counts[(g[0], s[0])] += 1
    if measure == "priority":
        sums = defaultdict(float, {k: round(v / counts[k], 2) for k, v in sums.items()})
    order = lambda keys: sorted(keys.values(), key=lambda k: k[2])  # noqa: E731
    return order(groups), order(series), sums
