"""Import an Odoo CRM pipeline export (.xlsx) as pipeline cards.

Only the columns the client keeps are read: Opportunity (the card name), Contact, Contact Name, Email,
Phone, Salesperson, Selected University, Stage, Created on, Intake and Lost Reason. Everything else in
the export is ignored.

- Odoo stages are mapped onto the app's own stages (STAGE_MAP); the Odoo stage is kept in the card's log.
- A sales person who isn't a member yet is added by name only (no sign-in), like "New sales person".
- Contacts are matched by email, then phone, then name; a missing one becomes a Lead.
- Universities are matched by name; a missing one is added.
- A row whose contact already has a card with the same name is skipped, so importing twice is safe.
- Rows without an opportunity or contact (Odoo's extra tag lines) are skipped.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from openpyxl import load_workbook
from sqlalchemy import func, select

from app.db import models as m
from app.domain.accounts.members import add_member
from app.domain.crm import history
from app.domain.organization.setup import DEFAULT_MEMBER_ROLE
from app.lib.exceptions import ApplicationClientError
from app.lib.schema import CamelizedBaseStruct

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

STAGE_MAP = {
    "marketing qualified": "New",
    "consultation": "Contacted",
    "application submitted": "Qualified",
    "offer letter": "Qualified",
    "payment": "Won",
}
"""Odoo stage (lower case) → the app's stage. A stage named like an app stage (e.g. "Won") maps to it."""
DEFAULT_STAGE = "New"
ODOO_TIMEZONE = ZoneInfo("Asia/Yangon")
"""Odoo exports "Created on" in the exporting user's local time."""
SALES_ROLE = DEFAULT_MEMBER_ROLE
"""Role of salespeople the import adds (Marketing)."""
WON_STAGES = {"won", "closed won"}

# Field → accepted header names (lower case).
HEADERS: dict[str, tuple[str, ...]] = {
    "opportunity": ("opportunity",),
    "contact": ("contact",),
    "contact_name": ("contact name",),
    "email": ("email",),
    "phone": ("phone", "ph", "mobile"),
    "salesperson": ("salesperson", "sales person"),
    "university": ("selected university",),
    "stage": ("stage",),
    "created_on": ("created on",),
    "intake": ("intake",),
    "lost_reason": ("lost reason",),
}
REQUIRED = ("opportunity", "stage")


class OdooImportResult(CamelizedBaseStruct):
    """What an import did, or would do (`dryRun`)."""

    dry_run: bool
    rows: int
    """Opportunity rows read (blank tag lines not counted)."""
    created: int
    skipped: int
    """Already imported (same contact and card name)."""
    new_contacts: int
    new_universities: list[str]
    new_salespeople: list[str]
    """Added by name only; give them a sign-in later in Settings → Users."""
    stages: dict[str, int]
    """Cards per app stage."""
    warnings: list[str]


@dataclass
class _Row:
    line: int
    values: dict[str, Any]

    def text(self, key: str) -> str | None:
        value = self.values.get(key)
        if value is None:
            return None
        if isinstance(value, float) and value.is_integer():
            value = int(value)  # phone numbers read as numbers
        text = str(value).strip()
        return text or None


def read_rows(content: bytes) -> list[_Row]:
    """The opportunity rows of the first sheet. Raises a client error for a file that isn't an Odoo export."""
    try:
        sheet = load_workbook(io.BytesIO(content), read_only=True, data_only=True).worksheets[0]
    except Exception as error:  # noqa: BLE001  (any unreadable upload)
        raise ApplicationClientError("This isn't an Excel (.xlsx) file") from error
    rows = sheet.iter_rows(values_only=True)
    header = [str(h).strip().lower() if h is not None else "" for h in next(rows, ())]
    columns = {key: next((i for i, h in enumerate(header) if h in names), None) for key, names in HEADERS.items()}
    missing = [HEADERS[key][0].title() for key in REQUIRED if columns[key] is None]
    if missing:
        raise ApplicationClientError(f"Not an Odoo pipeline export: no {', '.join(missing)} column")
    found: list[_Row] = []
    for line, cells in enumerate(rows, start=2):
        row = _Row(line, {key: cells[i] if i is not None and i < len(cells) else None for key, i in columns.items()})
        if row.text("opportunity") or row.text("contact_name") or row.text("contact"):
            found.append(row)
    return found


@dataclass
class _Lookup:
    """Per-import caches, so a name seen twice resolves to the same record."""

    stages: dict[str, m.PipelineStage]
    first_stage: m.PipelineStage
    members: dict[str, m.User]
    universities: dict[str, m.University] = field(default_factory=dict)
    positions: dict[UUID, int] = field(default_factory=dict)


async def import_rows(
    session: AsyncSession, company: m.Business, actor: m.User, rows: list[_Row], *, dry_run: bool
) -> OdooImportResult:
    """Add the rows as cards. With `dry_run`, everything is rolled back and only the summary is kept."""
    savepoint = await session.begin_nested()
    try:
        result = await _import(session, company, actor, rows, dry_run=dry_run)
    except Exception:
        await savepoint.rollback()
        raise
    if dry_run:
        await savepoint.rollback()
    else:
        await savepoint.commit()
    return result


async def _import(
    session: AsyncSession, company: m.Business, actor: m.User, rows: list[_Row], *, dry_run: bool
) -> OdooImportResult:
    stages = list(
        await session.scalars(
            select(m.PipelineStage).where(m.PipelineStage.business_id == company.id).order_by(m.PipelineStage.position)
        )
    )
    if not stages:
        raise ApplicationClientError("Add a pipeline stage first")
    members = await session.scalars(
        select(m.User)
        .join(m.Membership, m.Membership.user_id == m.User.id)
        .where(m.Membership.business_id == company.id)
    )
    lookup = _Lookup(
        stages={s.name.strip().lower(): s for s in stages},
        first_stage=stages[0],
        members={u.name.strip().lower(): u for u in members.unique()},
    )
    result = OdooImportResult(
        dry_run=dry_run,
        rows=len(rows),
        created=0,
        skipped=0,
        new_contacts=0,
        new_universities=[],
        new_salespeople=[],
        stages={},
        warnings=[],
    )
    for row in rows:
        await _import_row(session, company, actor, row, lookup, result)
    return result


async def _import_row(  # noqa: C901, PLR0912
    session: AsyncSession,
    company: m.Business,
    actor: m.User,
    row: _Row,
    lookup: _Lookup,
    result: OdooImportResult,
) -> None:
    name = row.text("opportunity") or row.text("contact_name") or row.text("contact") or ""
    person = row.text("contact_name") or row.text("contact") or name
    email, phone = row.text("email"), row.text("phone")

    # Stage: mapped onto the app's stages.
    odoo_stage = row.text("stage")
    target = STAGE_MAP.get((odoo_stage or "").lower(), odoo_stage if odoo_stage else DEFAULT_STAGE)
    stage = lookup.stages.get(target.lower()) if target else None
    if stage is None:
        stage = lookup.stages.get(DEFAULT_STAGE.lower(), lookup.first_stage)
        result.warnings.append(f"Row {row.line}: stage '{odoo_stage or '(blank)'}' isn't mapped, put in {stage.name}")

    # Sales person: a member by name, else added by name only.
    owner = None
    if salesperson := row.text("salesperson"):
        owner = lookup.members.get(salesperson.lower())
        if owner is None:
            owner = await add_member(session, company, name=salesperson, role_name=SALES_ROLE, prefix="sales")
            lookup.members[salesperson.lower()] = owner
            result.new_salespeople.append(salesperson)

    # Contact: by email, then phone, then name.
    contact = await _find_contact(session, company, email, phone, person)
    if contact is not None and await session.scalar(
        select(m.Deal.id).where(m.Deal.contact_id == contact.id, func.lower(m.Deal.name) == name.lower())
    ):
        result.skipped += 1
        return
    won = stage.name.strip().lower() in WON_STAGES
    if contact is None:
        contact = m.Contact(
            business_id=company.id,
            name=person[:200],
            email=email,
            phone=phone[:50] if phone else None,
            kind=m.ContactKind.LEAD,
            lead_status=m.LeadStatus.WON if won else m.LeadStatus.QUALIFIED,
            salesperson_id=owner.id if owner else None,
        )
        session.add(contact)
        result.new_contacts += 1
    odoo_contact = row.text("contact")
    if odoo_contact and odoo_contact.lower() != person.lower() and not contact.company_name:
        contact.company_name = odoo_contact[:200]  # Odoo's "Contact" when it differs from "Contact Name"

    # University: by name, else added.
    university = None
    if university_name := row.text("university"):
        key = university_name.lower()
        university = lookup.universities.get(key) or await session.scalar(
            select(m.University).where(m.University.business_id == company.id, func.lower(m.University.name) == key)
        )
        if university is None:
            university = m.University(business_id=company.id, name=university_name[:200])
            session.add(university)
            result.new_universities.append(university_name)
        lookup.universities[key] = university

    await session.flush()
    if stage.id not in lookup.positions:
        lookup.positions[stage.id] = await session.scalar(
            select(func.coalesce(func.max(m.Deal.position) + 1, 0)).where(m.Deal.stage_id == stage.id)
        )
    deal = m.Deal(
        business_id=company.id,
        stage_id=stage.id,
        contact_id=contact.id,
        owner_id=owner.id if owner else None,
        name=name[:200],
        tags=[],
        position=lookup.positions[stage.id],
        university_id=university.id if university else None,
        intake=_clip(row.text("intake"), 100),
        lost_reason=_clip(row.text("lost_reason"), 300),
    )
    lookup.positions[stage.id] += 1
    if (opened := _datetime(row.values.get("created_on"))) is not None:
        deal.opened_at = opened
    deal.stage, deal.contact, deal.owner, deal.university = stage, contact, owner, university
    session.add(deal)
    await session.flush()
    label = f"Imported from Odoo (stage: {odoo_stage})" if odoo_stage else "Imported from Odoo"
    history.record_created(session, deal, actor, label)
    result.created += 1
    result.stages[stage.name] = result.stages.get(stage.name, 0) + 1


async def _find_contact(
    session: AsyncSession, company: m.Business, email: str | None, phone: str | None, name: str
) -> m.Contact | None:
    scope = m.Contact.business_id == company.id
    if email and (found := await session.scalar(select(m.Contact).where(scope, m.Contact.email == email).limit(1))):
        return found
    if phone and (found := await session.scalar(select(m.Contact).where(scope, m.Contact.phone == phone).limit(1))):
        return found
    return await session.scalar(
        select(m.Contact)
        .where(scope, func.lower(m.Contact.name) == name.lower())
        .order_by(m.Contact.created_at)
        .limit(1)
    )


def _clip(text: str | None, size: int) -> str | None:
    return text[:size] if text else None


def _datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=ODOO_TIMEZONE) if value.tzinfo is None else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=ODOO_TIMEZONE)
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip()).replace(tzinfo=ODOO_TIMEZONE)
        except ValueError:
            return None
    return None


__all__ = ("STAGE_MAP", "OdooImportResult", "import_rows", "read_rows")
