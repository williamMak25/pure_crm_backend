"""CRM: contacts, universities, consultants and the deal pipeline."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from datetime import date as dt_date
from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import quote
from uuid import UUID

from advanced_alchemy.filters import LimitOffset, OrderBy
from litestar import Controller, Request, delete, get, patch, post, put
from litestar.datastructures import UploadFile
from litestar.di import NamedDependency, Provide
from litestar.enums import RequestEncodingType
from litestar.exceptions import ClientException, NotFoundException
from litestar.params import Body, FromPath, FromQuery, JSONBody, QueryParameter
from litestar.status_codes import HTTP_409_CONFLICT
from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy import delete as sql_delete

from app.db import models as m
from app.domain.accounts.guards import is_company_super_admin, requires_company_super_admin, requires_permission
from app.domain.accounts.members import add_member, has_placeholder_email
from app.domain.accounts.schemas import UserSummary
from app.domain.crm import history, odoo_import
from app.domain.crm.filters import (
    MEASURES,
    NONE,
    PLATFORMS,
    DealFilters,
    company_today,
    on_board,
    platform_condition,
    platform_of,
    totals,
)
from app.domain.crm.schemas import (
    LEAD_INPUT_STATUSES,
    RELATIONS,
    Consultant,
    ConsultantCreate,
    ConsultantUpdate,
    Contact,
    ContactCreate,
    ContactPipeline,
    ContactProfile,
    ContactProfileUpdate,
    ContactUpdate,
    ContactUsage,
    CrmPerson,
    Deal,
    DealActivity,
    DealActivityCreate,
    DealActivityUpdate,
    DealChange,
    DealCreate,
    DealDetail,
    DealMessage,
    DealMessageCreate,
    DealStats,
    DealUpdate,
    FacetValue,
    FollowUp,
    FollowUps,
    Lead,
    LeadCreate,
    LeadFacets,
    LeadUpdate,
    PipelineStage,
    SalespersonCreate,
    SavedFilter,
    SavedFilterCreate,
    SearchHit,
    SearchResults,
    StageCreate,
    StageUpdate,
    StatGroup,
    StatSeries,
    University,
    UniversityCreate,
    UniversityUpdate,
)
from app.domain.crm.services import (
    ConsultantService,
    ContactService,
    DealActivityService,
    DealMessageService,
    DealService,
    PipelineStageService,
    UniversityService,
    provide_consultant_service,
    provide_contact_service,
    provide_deal_activity_service,
    provide_deal_message_service,
    provide_deal_service,
    provide_stage_service,
    provide_university_service,
)
from app.domain.notifications.controllers import notify
from app.domain.organization.scope import (
    ListQuery,
    company_members,
    get_scoped,
    list_scoped,
    provide_list_query,
    resolve_user,
)
from app.domain.organization.setup import DEFAULT_MEMBER_ROLE
from app.lib.email import Email, send_email
from app.lib.exceptions import ApplicationClientError, ApplicationConflictError
from app.lib.schema import Paginated

can_read = requires_permission(m.AppModule.CRM, m.PermissionAction.READ)
can_create = requires_permission(m.AppModule.CRM, m.PermissionAction.CREATE)
can_update = requires_permission(m.AppModule.CRM, m.PermissionAction.UPDATE)
can_delete = requires_permission(m.AppModule.CRM, m.PermissionAction.DELETE)
can_manage_stages = requires_company_super_admin
"""Adding, renaming, reordering and removing pipeline stages is for the company's Super Admin only."""

STAGE_COLORS = ("#22C55E", "#F97316", "#D51F2E", "#3B82F6", "#8B5CF6", "#EAB308")
"""Colors given to new stages in turn: the four from the Figma pipeline, then two more."""

list_query_dependency = Provide(provide_list_query, sync_to_thread=False)


async def apply_changes(
    item: Any, changes: dict[str, Any], service: Any, renames: dict[str, str] | None = None
) -> None:
    """Copy a PATCH body onto a company row. `owner` arrives as a name and is resolved here."""
    session = service.repository.session
    if "owner" in changes:
        ref = changes.pop("owner")
        owner = await resolve_user(session, ref, item.business_id) if ref else None
        item.owner_id, item.owner = (owner.id if owner else None), owner
    for key, value in changes.items():
        setattr(item, (renames or {}).get(key, key), value)


def page_of[T](items: list[T], total: int, query: ListQuery) -> Paginated[T]:
    return Paginated(items=items, total=total, page=query.page, page_size=query.page_size)


async def find_duplicates(
    session: Any, company: m.Business, name: str, exclude_contact: UUID | None = None
) -> list[SearchHit]:
    """Pipeline cards and leads (not yet on the pipeline) whose name matches `name`, ignoring case and spaces."""
    key = " ".join(name.split()).lower()
    same = lambda column: func.lower(func.regexp_replace(func.trim(column), r"\s+", " ", "g")) == key  # noqa: E731
    cards = await session.execute(
        select(m.Deal.id, m.Deal.name, m.Deal.contact_id, m.PipelineStage.name)
        .join(m.PipelineStage, m.PipelineStage.id == m.Deal.stage_id)
        .where(m.Deal.business_id == company.id, same(m.Deal.name))
        .limit(10)
    )
    hits = [
        SearchHit(kind="deal", id=deal_id, name=deal_name, detail=f"Pipeline · {stage}", deal_id=deal_id)
        for deal_id, deal_name, contact_id, stage in cards
        if contact_id is None or contact_id != exclude_contact
    ]
    leads = await session.scalars(
        select(m.Contact)
        .where(
            m.Contact.business_id == company.id,
            m.Contact.kind == m.ContactKind.LEAD,
            same(m.Contact.name),
            ~_has_card(),
            m.Contact.id != exclude_contact if exclude_contact else True,
        )
        .limit(10)
    )
    hits += [
        SearchHit(
            kind="lead", id=c.id, name=c.name, detail=f"Lead · {c.lead_status.value if c.lead_status else 'Open'}"
        )
        for c in leads.unique()
    ]
    return hits


async def alert_duplicates(
    session: Any, company: m.Business, actor: m.User, name: str, link: str, new_contact: UUID
) -> None:
    """Someone added a lead or card whose name already exists: tell the company's Super Admins to review it."""
    matches = await find_duplicates(session, company, name, exclude_contact=new_contact)
    if not matches:
        return
    where = ", ".join(sorted({m_.detail.split(" · ")[0] for m_ in matches if m_.detail}))
    for admin in await company_members(session, company.id):
        if is_company_super_admin(admin, company.id):
            notify(
                session,
                business_id=company.id,
                user=admin,
                actor=actor,
                kind="crm_duplicate",
                title=f"Possible duplicate: {name}",
                body=f"{actor.name} added {name}, which already exists ({where}). Open it to check.",
                link=link,
            )


def _has_card() -> Any:
    return exists().where(m.Deal.contact_id == m.Contact.id)


def in_contact_list() -> Any:
    """Students, plus every lead that is on the pipeline: the card and the Contact List share that record."""
    return or_(m.Contact.kind == m.ContactKind.STUDENT, _has_card())


async def _pipelines(session: Any, contact_ids: list[UUID]) -> dict[UUID, ContactPipeline]:
    """Each contact's newest pipeline card."""
    rows = await session.execute(
        select(m.Deal.contact_id, m.Deal.id, m.PipelineStage.name)
        .join(m.PipelineStage, m.PipelineStage.id == m.Deal.stage_id)
        .where(m.Deal.contact_id.in_(contact_ids))
        .order_by(m.Deal.created_at)
    )
    return {contact_id: ContactPipeline(deal_id=deal_id, stage=stage) for contact_id, deal_id, stage in rows}


class ContactController(Controller):
    path = "/crm/contacts"
    tags = ["CRM"]
    dependencies = {"contacts_service": Provide(provide_contact_service), "list_query": list_query_dependency}

    @get(operation_id="ListContacts", guards=[can_read])
    async def list_contacts(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
    ) -> Paginated[Contact]:
        """The Contact List: students and everyone on the pipeline (leads not yet converted are under /crm/leads).
        Filter with `status` and `search`."""
        items, total = await list_scoped(
            contacts_service,
            company,
            list_query,
            search=[m.Contact.name, m.Contact.company_name, m.Contact.email, m.Contact.phone],
            status_enum=m.ContactStatus,
            where=[in_contact_list()],
        )
        cards = await _pipelines(contacts_service.repository.session, [c.id for c in items])
        return page_of([Contact.from_model(c, cards.get(c.id)) for c in items], total, list_query)

    @post(operation_id="CreateContact", guards=[can_create])
    async def create_contact(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[ContactCreate],
    ) -> Contact:
        session = contacts_service.repository.session
        business = company
        owner = await resolve_user(session, data.owner, business.id) if data.owner else current_user
        contact = m.Contact(
            business_id=business.id,
            owner_id=owner.id,
            name=data.name,
            company_name=data.company,
            email=data.email,
            phone=data.phone,
            follow_up_date=data.follow_up_date,
            status=data.status,
            notes=data.notes,
        )
        contact.business, contact.owner = business, owner
        return Contact.from_model(await contacts_service.create(contact))

    @get("/{contact_id:uuid}", operation_id="GetContact", guards=[can_read])
    async def get_contact(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
    ) -> Contact:
        contact = await get_scoped(contacts_service, company, contact_id, in_contact_list())
        cards = await _pipelines(contacts_service.repository.session, [contact.id])
        return Contact.from_model(contact, cards.get(contact.id))

    @patch("/{contact_id:uuid}", operation_id="UpdateContact", guards=[can_update])
    async def update_contact(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
        data: JSONBody[ContactUpdate],
    ) -> Contact:
        contact = await get_scoped(contacts_service, company, contact_id, in_contact_list())
        await apply_changes(contact, data.to_dict(), contacts_service, {"company": "company_name"})
        contact = await contacts_service.update(contact)
        cards = await _pipelines(contacts_service.repository.session, [contact.id])
        return Contact.from_model(contact, cards.get(contact.id))

    @delete("/{contact_id:uuid}", operation_id="DeleteContact", guards=[can_delete])
    async def delete_contact(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
    ) -> None:
        """Deletes the contact with its pipeline cards (and their notes and activities), parents / emergency
        contacts and files. Refused while quotations, sales orders or invoices use it. See /usage first."""
        contact = await get_scoped(contacts_service, company, contact_id, in_contact_list())
        session = contacts_service.repository.session
        usage = await _usage(session, contact)
        if not usage.can_delete:
            raise ApplicationConflictError(f"{contact.name} {_blockers(usage)}. Delete or reassign those first.")
        for deal in await session.scalars(select(m.Deal).where(m.Deal.contact_id == contact.id)):
            await session.delete(deal)
        # The stored files' bytes go with the next sweep, once their rows are gone.
        await session.execute(
            sql_delete(m.StoredFile).where(m.StoredFile.entity_type == "contact", m.StoredFile.entity_id == contact.id)
        )
        await session.flush()
        await contacts_service.delete(contact.id)

    @get("/{contact_id:uuid}/usage", operation_id="GetContactUsage", guards=[can_read])
    async def contact_usage(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
    ) -> ContactUsage:
        """What deleting this contact would remove, and whether sales records stop it."""
        contact = await get_scoped(contacts_service, company, contact_id, in_contact_list())
        return await _usage(contacts_service.repository.session, contact)

    @get("/{contact_id:uuid}/profile", operation_id="GetContactProfile", guards=[can_read])
    async def get_profile(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
    ) -> ContactProfile:
        """Student details and parent / emergency contacts (any contact: student, lead or pipeline card)."""
        contact = await get_scoped(contacts_service, company, contact_id)
        return await _profile(contacts_service.repository.session, contact)

    @put("/{contact_id:uuid}/profile", operation_id="SaveContactProfile", guards=[can_update])
    async def save_profile(
        self,
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        contact_id: FromPath[UUID],
        data: JSONBody[ContactProfileUpdate],
    ) -> ContactProfile:
        session = contacts_service.repository.session
        contact = await get_scoped(contacts_service, company, contact_id)
        if unknown := sorted({p.relationship for p in data.people} - set(RELATIONS)):
            raise ApplicationClientError(f"Unknown relationship: {', '.join(unknown)}. Use {', '.join(RELATIONS)}")
        for field in ("date_of_birth", "gender", "nationality", "passport_no", "address", "education", "notes"):
            value = getattr(data, field)
            setattr(contact, field, value.strip() or None if isinstance(value, str) else value)
        for old in await session.scalars(select(m.ContactPerson).where(m.ContactPerson.contact_id == contact.id)):
            await session.delete(old)
        session.add_all(
            m.ContactPerson(
                contact_id=contact.id,
                name=p.name.strip(),
                relation=p.relationship,
                phone=(p.phone or "").strip() or None,
                email=p.email,
                is_emergency=p.is_emergency,
                position=i,
            )
            for i, p in enumerate(data.people)
        )
        await session.flush()
        return await _profile(session, contact)


async def _usage(session: Any, contact: m.Contact) -> ContactUsage:
    async def count(model: Any, *where: Any) -> int:
        return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0

    cards = list(
        await session.execute(
            select(m.Deal.id, m.Deal.name, m.PipelineStage.name)
            .join(m.PipelineStage, m.PipelineStage.id == m.Deal.stage_id)
            .where(m.Deal.contact_id == contact.id)
        )
    )
    deal_ids = [deal_id for deal_id, _, _ in cards]
    quotations = await count(m.Quotation, m.Quotation.contact_id == contact.id)
    orders = await count(m.SalesOrder, m.SalesOrder.contact_id == contact.id)
    invoices = await count(m.Invoice, m.Invoice.contact_id == contact.id)
    return ContactUsage(
        cards=[
            SearchHit(kind="deal", id=deal_id, name=name, detail=f"Pipeline · {stage}", deal_id=deal_id)
            for deal_id, name, stage in cards
        ],
        notes=await count(m.DealMessage, m.DealMessage.deal_id.in_(deal_ids)) if deal_ids else 0,
        activities=await count(m.DealActivity, m.DealActivity.deal_id.in_(deal_ids)) if deal_ids else 0,
        people=await count(m.ContactPerson, m.ContactPerson.contact_id == contact.id),
        files=await count(m.StoredFile, m.StoredFile.entity_type == "contact", m.StoredFile.entity_id == contact.id),
        quotations=quotations,
        sales_orders=orders,
        invoices=invoices,
        can_delete=not (quotations or orders or invoices),
    )


def _blockers(usage: ContactUsage) -> str:
    parts = [
        f"{n} {label}{'' if n == 1 else 's'}"
        for n, label in (
            (usage.quotations, "quotation"),
            (usage.sales_orders, "sales order"),
            (usage.invoices, "invoice"),
        )
        if n
    ]
    return "is on " + ", ".join(parts)


async def _profile(session: Any, contact: m.Contact) -> ContactProfile:
    people = await session.scalars(
        select(m.ContactPerson).where(m.ContactPerson.contact_id == contact.id).order_by(m.ContactPerson.position)
    )
    cards = await _pipelines(session, [contact.id])
    return ContactProfile.from_model(contact, list(people), cards.get(contact.id))


class LeadController(Controller):
    """The Leads tab. Converting a lead (status Qualified) puts it on the pipeline's New stage."""

    path = "/crm/leads"
    tags = ["CRM"]
    dependencies = {
        "contacts_service": Provide(provide_contact_service),
        "deals_service": Provide(provide_deal_service),
        "stages_service": Provide(provide_stage_service),
        "list_query": list_query_dependency,
    }

    @get(operation_id="ListLeads", guards=[can_read])
    async def list_leads(
        self,
        contacts_service: NamedDependency[ContactService],
        deals_service: NamedDependency[DealService],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
        request: Request[m.User, Any, Any],
    ) -> Paginated[Lead]:
        """The company's leads. `search` matches name, email, phone and social link.

        Column filters (repeat a parameter for several values, as in Excel): `status`, `salesperson`
        (user ids or `none`), `campaign` (Campaign IDs or `none`), `followUp` (`overdue`, `today`,
        `upcoming`, `none`) and `platform`. `sort` is `name`, `followUpDate`, `status`, `salesperson` or
        `created`, with a leading `-` for descending (default `-created`).
        """
        params = request.query_params
        filters = [m.Contact.business_id == company.id, *_lead_conditions(params, company)]
        if list_query.search:
            like = "%" + list_query.search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            columns = (m.Contact.name, m.Contact.email, m.Contact.phone, m.Contact.social_media_link)
            filters.append(or_(*(c.ilike(like, escape="\\") for c in columns)))
        items, total = await contacts_service.get_many_and_count(
            *filters,
            LimitOffset(limit=list_query.page_size, offset=list_query.offset),
            statement=select(m.Contact).order_by(*_lead_order(params.get("sort") or "-created")),
        )
        deals = await _deals_by_contact(deals_service, [c.id for c in items])
        return page_of([Lead.from_model(c, deals.get(c.id)) for c in items], total, list_query)

    @get("/facets", operation_id="ListLeadFacets", guards=[can_read])
    async def lead_facets(
        self,
        contacts_service: NamedDependency[ContactService],
        company: NamedDependency[m.Business],
    ) -> LeadFacets:
        """The values the Leads table's column filters offer, each with its number of leads."""
        session = contacts_service.repository.session
        rows = (
            await session.execute(
                select(
                    m.Contact.lead_status,
                    m.Contact.salesperson_id,
                    m.Contact.tags,
                    m.Contact.follow_up_date,
                    m.Contact.social_media_link,
                ).where(m.Contact.business_id == company.id, m.Contact.kind == m.ContactKind.LEAD)
            )
        ).all()
        today, _ = company_today(company)
        status: dict[str, int] = defaultdict(int)
        people: dict[str, int] = defaultdict(int)
        campaigns: dict[str, int] = defaultdict(int)
        due: dict[str, int] = defaultdict(int)
        platforms: dict[str, int] = defaultdict(int)
        for lead_status, salesperson_id, tags, follow_up, link in rows:
            status[str(lead_status or m.LeadStatus.OPEN)] += 1
            people[str(salesperson_id) if salesperson_id else NONE] += 1
            for tag in tags or [NONE]:
                campaigns[tag] += 1
            due[_follow_up_bucket(follow_up, today)] += 1
            platforms[platform_of(link)] += 1
        ids = [UUID(k) for k in people if k != NONE]
        names = (
            {str(u.id): u.name for u in (await session.scalars(select(m.User).where(m.User.id.in_(ids)))).unique()}
            if ids
            else {}
        )

        def facet(counts: dict[str, int], labels: dict[str, str], order: list[str] | None = None) -> list[FacetValue]:
            keys = order if order is not None else sorted(counts, key=lambda k: (k == NONE, labels.get(k, k).lower()))
            return [FacetValue(value=k, label=labels.get(k, k), count=counts[k]) for k in keys if counts.get(k)]

        return LeadFacets(
            status=facet(status, {}, [s.value for s in m.LeadStatus]),
            salesperson=facet(people, {**names, NONE: "No salesperson"}),
            campaign=facet(campaigns, {NONE: "No Campaign ID"}),
            follow_up=facet(due, FOLLOW_UP_LABELS, list(FOLLOW_UP_LABELS)),
            platform=facet(
                platforms,
                {**{k: v[0] for k, v in PLATFORMS.items()}, "other": "Other site", NONE: "No link"},
                [*PLATFORMS, "other", NONE],
            ),
        )

    @post(operation_id="CreateLead", guards=[can_create])
    async def create_lead(
        self,
        contacts_service: NamedDependency[ContactService],
        deals_service: NamedDependency[DealService],
        stages_service: NamedDependency[PipelineStageService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[LeadCreate],
    ) -> Lead:
        _check_lead_status(data.status)
        session = contacts_service.repository.session
        owner = await _lead_owner(session, data.owner, company.id)
        lead = m.Contact(
            business_id=company.id,
            owner_id=owner.id if owner else None,
            kind=m.ContactKind.LEAD,
            lead_status=m.LeadStatus.OPEN if data.status == m.LeadStatus.QUALIFIED else data.status,
            name=data.name,
            social_media_link=data.social_media_link,
            email=data.email,
            phone=data.phone,
            follow_up_date=data.follow_up_date,
            notes=data.notes,
            tags=list(dict.fromkeys(data.tags)),
        )
        lead.business, lead.owner = company, owner
        lead.salesperson = await _salesperson(session, data.salesperson_id, company.id)
        lead.salesperson_id = lead.salesperson.id if lead.salesperson else None
        await _set_priority_universities(session, lead, data.to_dict(), company.id)
        lead = await contacts_service.create(lead)
        deal = None
        if data.status == m.LeadStatus.QUALIFIED:
            deal = await _send_to_pipeline(lead, company, current_user, deals_service, stages_service)
        await alert_duplicates(session, company, current_user, lead.name, f"/crm/leads?q={quote(lead.name)}", lead.id)
        return Lead.from_model(lead, deal)

    @get("/{lead_id:uuid}", operation_id="GetLead", guards=[can_read])
    async def get_lead(
        self,
        contacts_service: NamedDependency[ContactService],
        deals_service: NamedDependency[DealService],
        company: NamedDependency[m.Business],
        lead_id: FromPath[UUID],
    ) -> Lead:
        lead = await get_scoped(contacts_service, company, lead_id, m.Contact.kind == m.ContactKind.LEAD)
        return Lead.from_model(lead, (await _deals_by_contact(deals_service, [lead.id])).get(lead.id))

    @patch("/{lead_id:uuid}", operation_id="UpdateLead", guards=[can_update])
    async def update_lead(
        self,
        contacts_service: NamedDependency[ContactService],
        deals_service: NamedDependency[DealService],
        stages_service: NamedDependency[PipelineStageService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        lead_id: FromPath[UUID],
        data: JSONBody[LeadUpdate],
    ) -> Lead:
        """Edit a lead. "Qualified" (Convert to Opportunity) puts it on the pipeline (once).

        Unqualified and Lost take its card off the pipeline; Qualified brings it back. Name, email, phone,
        social link, follow-up date and status are shared with the card, so changes show in its history too.
        """
        lead = await get_scoped(contacts_service, company, lead_id, m.Contact.kind == m.ContactKind.LEAD)
        changes = data.to_dict()
        status = changes.pop("status", None)
        session = contacts_service.repository.session
        cards = list(await deals_service.get_many(m.Deal.contact_id == lead.id))
        if status is not None:
            _check_lead_status(status, has_card=bool(cards))
        before = {card.id: history.snapshot(card) for card in cards}
        if "owner" in changes:
            ref = changes.pop("owner")
            owner = await _lead_owner(session, ref, company.id, keep=lead.owner)
            lead.owner_id, lead.owner = (owner.id if owner else None), owner
            for card in cards:  # the lead's Assigned Owner is its card's "Consultant By"
                card.consultant_id, card.consultant = lead.owner_id, owner
        # Sales person and tags are the card's too.
        if "salesperson_id" in changes:
            lead.salesperson = await _salesperson(session, changes.pop("salesperson_id"), company.id)
            lead.salesperson_id = lead.salesperson.id if lead.salesperson else None
            for card in cards:
                card.owner_id, card.owner = lead.salesperson_id, lead.salesperson
        if "tags" in changes:
            lead.tags = list(dict.fromkeys(changes.pop("tags")))
            for card in cards:
                card.tags = list(lead.tags)
        await _set_priority_universities(session, lead, changes, company.id)
        await apply_changes(lead, changes, contacts_service)
        deal = (await _deals_by_contact(deals_service, [lead.id])).get(lead.id)
        if status is not None and deal is not None:
            lead.lead_status = _reopened(deal) if status == m.LeadStatus.QUALIFIED else status
        elif status is not None and status != m.LeadStatus.QUALIFIED:
            lead.lead_status = status
        for card in cards:
            card.name = lead.name  # the card is named after its lead
            history.record_changes(session, card, current_user, before[card.id], history.snapshot(card))
        if status == m.LeadStatus.QUALIFIED and deal is None:
            deal = await _send_to_pipeline(lead, company, current_user, deals_service, stages_service)
        lead = await contacts_service.update(lead)
        return Lead.from_model(lead, deal)

    @delete("/{lead_id:uuid}", operation_id="DeleteLead", guards=[can_delete])
    async def delete_lead(
        self,
        contacts_service: NamedDependency[ContactService],
        deals_service: NamedDependency[DealService],
        company: NamedDependency[m.Business],
        lead_id: FromPath[UUID],
    ) -> None:
        """Delete the lead and its pipeline card."""
        lead = await get_scoped(contacts_service, company, lead_id, m.Contact.kind == m.ContactKind.LEAD)
        for deal in await deals_service.get_many(m.Deal.contact_id == lead.id):
            await deals_service.delete(deal.id)
        await contacts_service.delete(lead.id)


class UniversityController(Controller):
    path = "/crm/universities"
    tags = ["CRM"]
    dependencies = {"universities_service": Provide(provide_university_service), "list_query": list_query_dependency}

    @get(operation_id="ListUniversities", guards=[can_read])
    async def list_universities(
        self,
        universities_service: NamedDependency[UniversityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
    ) -> Paginated[University]:
        items, total = await list_scoped(
            universities_service,
            company,
            list_query,
            search=[m.University.name, m.University.country, m.University.email],
            status_enum=m.RecordStatus,
        )
        return page_of([University.from_model(u) for u in items], total, list_query)

    @post(operation_id="CreateUniversity", guards=[can_create])
    async def create_university(
        self,
        universities_service: NamedDependency[UniversityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[UniversityCreate],
    ) -> University:
        business = company
        university = m.University(
            business_id=business.id,
            name=data.name,
            country=data.country,
            email=data.email,
            phone=data.phone,
            website=data.website,
            status=data.status,
        )
        university.business = business
        return University.from_model(await universities_service.create(university))

    @get("/{university_id:uuid}", operation_id="GetUniversity", guards=[can_read])
    async def get_university(
        self,
        universities_service: NamedDependency[UniversityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        university_id: FromPath[UUID],
    ) -> University:
        return University.from_model(await get_scoped(universities_service, company, university_id))

    @patch("/{university_id:uuid}", operation_id="UpdateUniversity", guards=[can_update])
    async def update_university(
        self,
        universities_service: NamedDependency[UniversityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        university_id: FromPath[UUID],
        data: JSONBody[UniversityUpdate],
    ) -> University:
        university = await get_scoped(universities_service, company, university_id)
        await apply_changes(university, data.to_dict(), universities_service)
        return University.from_model(await universities_service.update(university))

    @delete("/{university_id:uuid}", operation_id="DeleteUniversity", guards=[can_delete, requires_company_super_admin])
    async def delete_university(
        self,
        universities_service: NamedDependency[UniversityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        university_id: FromPath[UUID],
    ) -> None:
        university = await get_scoped(universities_service, company, university_id)
        await universities_service.delete(university.id)


class ConsultantController(Controller):
    path = "/crm/consultants"
    tags = ["CRM"]
    dependencies = {"consultants_service": Provide(provide_consultant_service), "list_query": list_query_dependency}

    @get(operation_id="ListConsultants", guards=[can_read])
    async def list_consultants(
        self,
        consultants_service: NamedDependency[ConsultantService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        list_query: NamedDependency[ListQuery],
    ) -> Paginated[Consultant]:
        items, total = await list_scoped(
            consultants_service,
            company,
            list_query,
            search=[m.Consultant.name, m.Consultant.company_name, m.Consultant.country, m.Consultant.email],
            status_enum=m.RecordStatus,
        )
        return page_of([Consultant.from_model(c) for c in items], total, list_query)

    @post(operation_id="CreateConsultant", guards=[can_create])
    async def create_consultant(
        self,
        consultants_service: NamedDependency[ConsultantService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[ConsultantCreate],
    ) -> Consultant:
        """Also adds them to the company with the Consultant role (or links the account with that email),
        so they can be picked as a lead's Assigned Owner and a card's "Consultant By"."""
        business = company
        consultant = m.Consultant(
            business_id=business.id,
            name=data.name,
            company_name=data.company,
            country=data.country,
            email=data.email,
            phone=data.phone,
            status=data.status,
        )
        consultant.business = business
        user = await add_member(
            consultants_service.repository.session,
            company,
            name=data.name,
            role_name=CONSULTANT_ROLE,
            email=data.email,
            phone=data.phone,
            prefix="consultant",
        )
        consultant.user_id, consultant.user = user.id, user
        return Consultant.from_model(await consultants_service.create(consultant))

    @get("/{consultant_id:uuid}", operation_id="GetConsultant", guards=[can_read])
    async def get_consultant(
        self,
        consultants_service: NamedDependency[ConsultantService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        consultant_id: FromPath[UUID],
    ) -> Consultant:
        return Consultant.from_model(await get_scoped(consultants_service, company, consultant_id))

    @patch("/{consultant_id:uuid}", operation_id="UpdateConsultant", guards=[can_update])
    async def update_consultant(
        self,
        consultants_service: NamedDependency[ConsultantService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        consultant_id: FromPath[UUID],
        data: JSONBody[ConsultantUpdate],
    ) -> Consultant:
        consultant = await get_scoped(consultants_service, company, consultant_id)
        changes = data.to_dict()
        await apply_changes(consultant, dict(changes), consultants_service, {"company": "company_name"})
        await _sync_consultant_member(consultants_service.repository.session, company, consultant, changes)
        return Consultant.from_model(await consultants_service.update(consultant))

    @delete("/{consultant_id:uuid}", operation_id="DeleteConsultant", guards=[can_delete, requires_company_super_admin])
    async def delete_consultant(
        self,
        consultants_service: NamedDependency[ConsultantService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        consultant_id: FromPath[UUID],
    ) -> None:
        """Their member stays on cards they were picked on; one added here without sign-in leaves the company."""
        consultant = await get_scoped(consultants_service, company, consultant_id)
        session = consultants_service.repository.session
        user = consultant.user
        await consultants_service.delete(consultant.id)
        if user is not None and not await _can_sign_in(session, user.id):
            membership = user.membership(company.id)
            if membership is not None:
                user.memberships.remove(membership)
                await session.flush()


class PipelineController(Controller):
    """The CRM kanban: stages (columns) and deals (cards), one board per business."""

    path = "/crm"
    tags = ["CRM"]
    dependencies = {
        "stages_service": Provide(provide_stage_service),
        "deals_service": Provide(provide_deal_service),
        "contacts_service": Provide(provide_contact_service),
        "messages_service": Provide(provide_deal_message_service),
        "activities_service": Provide(provide_deal_activity_service),
    }

    @get("/people", operation_id="ListCrmPeople", guards=[can_read])
    async def list_people(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> list[CrmPerson]:
        """Active members of the company: the Saleperson / Consultant By / Assigned to pickers.

        `consultant` marks who can be "Consultant By"; `canSignIn` is false for people added by name only.
        """
        session = deals_service.repository.session
        members = await company_members(session, company.id)
        consultants = await _consultant_rows(session, company.id)
        no_sign_in = set(
            await session.scalars(
                select(m.User.id).where(m.User.id.in_([u.id for u in members]), m.User.hashed_password.is_(None))
            )
        )
        return [_person(u, company.id, consultants, no_sign_in) for u in members]

    @post("/people", operation_id="CreateSalesperson", guards=[can_create])
    async def create_salesperson(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[SalespersonCreate],
    ) -> CrmPerson:
        """ "New sales person": a member (Marketing role) known by name only, who can't sign in.
        Give them an account later in Settings → Users."""
        name = data.name.strip()
        if not name:
            raise ApplicationClientError("Give the sales person a name")
        session = deals_service.repository.session
        user = await add_member(session, company, name=name, role_name=SALES_ROLE, prefix="sales")
        user = await session.get_one(m.User, user.id, populate_existing=True)
        return _person(user, company.id, {}, {user.id})

    @post("/pipeline/import", operation_id="ImportOdooPipeline", guards=[can_create], status_code=200)
    async def import_odoo(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: Annotated[UploadFile, Body(media_type=RequestEncodingType.MULTI_PART)],
        dry_run: Annotated[bool, QueryParameter(query="dryRun")] = True,
    ) -> odoo_import.OdooImportResult:
        """ "Import from Odoo": cards from an Odoo pipeline export (.xlsx). `dryRun` (default) only previews."""
        rows = odoo_import.read_rows(await data.read())
        if not rows:
            raise ApplicationClientError("The file has no opportunities")
        session = deals_service.repository.session
        return await odoo_import.import_rows(session, company, current_user, rows, dry_run=dry_run)

    @get("/pipeline", operation_id="GetPipeline", guards=[can_read])
    async def get_pipeline(
        self,
        stages_service: NamedDependency[PipelineStageService],
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request: Request[m.User, Any, Any],
    ) -> list[PipelineStage]:
        """Every stage of the company's pipeline, in order, with its deals.

        Takes the pipeline filters (see `crm.filters`): only matching cards are listed, and with
        `stage=` only those stages.
        """
        found = company
        filters = DealFilters.from_query(request.query_params)
        order = (OrderBy("position", "asc"), OrderBy("created_at", "asc"))
        stage_filter = [m.PipelineStage.id.in_(filters.stage)] if filters.stage else []
        stages = await stages_service.get_many(m.PipelineStage.business_id == found.id, *stage_filter, *order)
        deals = await deals_service.get_many(*filters.conditions(found, current_user), *order)

        by_stage: dict[UUID, list[m.Deal]] = defaultdict(list)
        for deal in deals:
            by_stage[deal.stage_id].append(deal)
        return [_stage_out(stage, by_stage[stage.id], len(deals)) for stage in stages]

    @get("/deals/stats", operation_id="GetDealStats", guards=[can_read])
    async def deal_stats(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        request: Request[m.User, Any, Any],
        measure: Annotated[str, QueryParameter(query="measure")] = "count",
    ) -> DealStats:
        """The pipeline chart: a measure per group (`groupBy`, up to two), over the board's filters.

        `groupBy=stage&groupBy=owner` gives one series per sales person. Dates group by `day`, `week`,
        `month` or `year` (`groupBy=created:month`). Measures: `count`, `amount` (sum), `priority` (average stars).
        """
        if measure not in MEASURES:
            raise ApplicationClientError(f"Unknown measure. Use {', '.join(MEASURES)}")
        group_by = request.query_params.getall("groupBy", []) or ["stage"]
        if len(group_by) > 2:
            raise ApplicationClientError("Group by at most two fields")
        filters = DealFilters.from_query(request.query_params)
        deals = list(await deals_service.get_many(*filters.conditions(company, current_user)))
        _, zone = company_today(company)
        groups, series, values = totals(deals, group_by, measure, zone)
        return DealStats(
            measure=measure,
            group_by=group_by,
            groups=[StatGroup(key=k, label=label) for k, label, _ in groups],
            series=[
                StatSeries(key=s, label=label, values=[values.get((g, s), 0) for g, _, _ in groups])
                for s, label, _ in series
            ],
            deals=len(deals),
        )

    # ---------- saved searches ("Favorites") ----------
    @get("/saved-filters", operation_id="ListSavedFilters", guards=[can_read])
    async def list_saved_filters(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        page: Annotated[str, QueryParameter(query="page")],
    ) -> list[SavedFilter]:
        """The signed-in user's saved searches on one page, by name."""
        rows = await deals_service.repository.session.scalars(
            select(m.SavedFilter)
            .where(
                m.SavedFilter.user_id == current_user.id,
                m.SavedFilter.business_id == company.id,
                m.SavedFilter.page == page,
            )
            .order_by(func.lower(m.SavedFilter.name))
        )
        return [SavedFilter(id=r.id, page=r.page, name=r.name, query=r.query) for r in rows]

    @post("/saved-filters", operation_id="SaveFilter", guards=[can_read])
    async def save_filter(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[SavedFilterCreate],
    ) -> SavedFilter:
        """Save the current search. Saving under an existing name replaces it."""
        session = deals_service.repository.session
        name = data.name.strip()
        if not name:
            raise ApplicationClientError("Give the search a name")
        row = await session.scalar(
            select(m.SavedFilter).where(
                m.SavedFilter.user_id == current_user.id,
                m.SavedFilter.business_id == company.id,
                m.SavedFilter.page == data.page,
                func.lower(m.SavedFilter.name) == name.lower(),
            )
        )
        if row is None:
            row = m.SavedFilter(business_id=company.id, user_id=current_user.id, page=data.page, name=name, query="")
            session.add(row)
        row.name, row.query = name, data.query.lstrip("?")
        await session.flush()
        return SavedFilter(id=row.id, page=row.page, name=row.name, query=row.query)

    @delete("/saved-filters/{filter_id:uuid}", operation_id="DeleteSavedFilter", guards=[can_read])
    async def delete_saved_filter(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        filter_id: FromPath[UUID],
    ) -> None:
        session = deals_service.repository.session
        row = await session.get(m.SavedFilter, filter_id)
        if row is None or row.user_id != current_user.id:
            raise NotFoundException(detail="Saved search not found")
        await session.delete(row)

    @post("/pipeline", operation_id="CreatePipelineStage", guards=[can_manage_stages])
    async def create_stage(
        self,
        stages_service: NamedDependency[PipelineStageService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[StageCreate],
    ) -> PipelineStage:
        business = company
        name = data.name.strip()
        if not name:
            raise ApplicationClientError("Give the stage a name")
        await _check_stage_name(stages_service, business, name)
        count = await stages_service.count(m.PipelineStage.business_id == business.id)
        stage = await stages_service.create(
            m.PipelineStage(
                business_id=business.id,
                name=name,
                color=data.color or STAGE_COLORS[count % len(STAGE_COLORS)],
                position=count,
            )
        )
        return _stage_out(stage, [], 0)

    @patch("/pipeline/{stage_id:uuid}", operation_id="UpdatePipelineStage", guards=[can_manage_stages])
    async def update_stage(
        self,
        stages_service: NamedDependency[PipelineStageService],
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        stage_id: FromPath[UUID],
        data: JSONBody[StageUpdate],
    ) -> PipelineStage:
        """Rename, recolor or reorder a stage. Cards keep their stage (they point at its id, not its name).

        `position` moves the stage to that index and renumbers the others.
        """
        stage = await get_scoped(stages_service, company, stage_id)
        changes = data.to_dict()
        if "name" in changes:
            name = changes["name"].strip()
            if not name:
                raise ApplicationClientError("Give the stage a name")
            await _check_stage_name(stages_service, company, name, stage.id)
            changes["name"] = name
        if "position" in changes:
            siblings = list(
                await stages_service.get_many(
                    m.PipelineStage.business_id == company.id,
                    m.PipelineStage.id != stage.id,
                    OrderBy("position", "asc"),
                    OrderBy("created_at", "asc"),
                )
            )
            siblings.insert(min(changes.pop("position"), len(siblings)), stage)
            for index, sibling in enumerate(siblings):
                sibling.position = index
        for key, value in changes.items():
            setattr(stage, key, value)
        stage = await stages_service.update(stage)
        deals = await deals_service.get_many(
            m.Deal.stage_id == stage.id, OrderBy("position", "asc"), OrderBy("created_at", "asc")
        )
        all_deals = await deals_service.count(m.Deal.business_id == stage.business_id)
        return _stage_out(stage, list(deals), all_deals)

    @delete("/pipeline/{stage_id:uuid}", operation_id="DeletePipelineStage", guards=[can_manage_stages])
    async def delete_stage(
        self,
        stages_service: NamedDependency[PipelineStageService],
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        stage_id: FromPath[UUID],
        move_to: Annotated[UUID | None, QueryParameter(name="moveTo")] = None,
    ) -> None:
        """Remove a stage. If it still has cards, pass `moveTo` (another stage's id) to move them there first;
        without it the request is refused (409) so no card is ever left without a stage."""
        stage = await get_scoped(stages_service, company, stage_id)
        cards = list(
            await deals_service.get_many(
                m.Deal.stage_id == stage.id, OrderBy("position", "asc"), OrderBy("created_at", "asc")
            )
        )
        if cards and move_to is None:
            raise ClientException(
                detail=f"{stage.name} still has {len(cards)} lead(s). Move them to another stage first.",
                status_code=HTTP_409_CONFLICT,
            )
        if cards:
            if move_to == stage.id:
                raise ApplicationClientError("Pick a different stage to move the leads to")
            target = await get_scoped(stages_service, company, move_to)  # type: ignore[arg-type]
            session = deals_service.repository.session
            position = await _next_position(deals_service, target.id)
            for offset, card in enumerate(cards):
                before = history.snapshot(card)
                card.stage_id, card.stage, card.position = target.id, target, position + offset
                history.record_changes(session, card, current_user, before, history.snapshot(card))
            await session.flush()
        await stages_service.delete(stage.id)
        # Close the gap so positions stay 0..n-1.
        remaining = await stages_service.get_many(
            m.PipelineStage.business_id == company.id, OrderBy("position", "asc"), OrderBy("created_at", "asc")
        )
        for index, other in enumerate(remaining):
            other.position = index
        await stages_service.repository.session.flush()

    @post("/pipeline/{stage_id:uuid}/deals", operation_id="CreateDeal", guards=[can_create])
    async def create_deal(
        self,
        stages_service: NamedDependency[PipelineStageService],
        deals_service: NamedDependency[DealService],
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        stage_id: FromPath[UUID],
        data: JSONBody[DealCreate],
    ) -> Deal:
        """Add a card to a stage, linked to an existing contact or to a new Lead."""
        stage = await get_scoped(stages_service, company, stage_id)
        session = deals_service.repository.session
        owner = await resolve_user(session, data.owner, stage.business_id) if data.owner else current_user

        consultant = await _consultant(session, data.consultant_id, stage.business_id)
        tags = list(dict.fromkeys(data.tags))
        if data.contact_id:
            contact = await get_scoped(contacts_service, company, data.contact_id)
            if contact.kind == m.ContactKind.LEAD:
                contact.lead_status = m.LeadStatus.WON if _is_won_stage(stage) else m.LeadStatus.QUALIFIED
                # Sales person and tags are shared with the lead.
                if not data.owner and contact.salesperson is not None:
                    owner = contact.salesperson
                contact.salesperson_id, contact.salesperson = owner.id, owner
                tags = tags or list(contact.tags or [])
                contact.tags = tags
                # "Consultant By" and the lead's Assigned Owner are the same person.
                if consultant is not None:
                    contact.owner_id, contact.owner = consultant.id, consultant
                elif contact.owner is not None and await _is_consultant(session, contact.owner, stage.business_id):
                    consultant = contact.owner
            if contact.business_id != stage.business_id:
                raise ApplicationClientError("The contact belongs to a different business than the pipeline")
            if data.social_media_link is not None:
                contact.social_media_link = data.social_media_link
            if data.follow_up_date is not None:
                contact.follow_up_date = data.follow_up_date
        else:
            contact = m.Contact(
                business_id=stage.business_id,
                owner_id=consultant.id if consultant else None,
                name=data.name,
                email=data.email,
                phone=data.phone,
                social_media_link=data.social_media_link,
                follow_up_date=data.follow_up_date,
                kind=m.ContactKind.LEAD,
                lead_status=m.LeadStatus.WON if _is_won_stage(stage) else m.LeadStatus.QUALIFIED,
                salesperson_id=owner.id,
                tags=tags,
            )
            contact.business, contact.owner, contact.salesperson = stage.business, consultant, owner
            contact = await contacts_service.create(contact)

        deal = m.Deal(
            business_id=stage.business_id,
            stage_id=stage.id,
            contact_id=contact.id,
            owner_id=owner.id,
            name=data.name,
            amount=Decimal(str(data.amount)) if data.amount is not None else None,
            tags=tags,
            rating=data.rating,
            expected_date=data.date,
            scheduled=data.scheduled,
            position=await _next_position(deals_service, stage.id),
        )
        deal.business, deal.contact, deal.owner, deal.stage = stage.business, contact, owner, stage
        deal.consultant, deal.consultant_id = consultant, consultant.id if consultant else None
        deal.university = await _university(session, data.university_id, stage.business_id)
        deal.university_id = deal.university.id if deal.university else None
        await _set_priority_universities(session, contact, data.to_dict(), stage.business_id)
        deal = await deals_service.create(deal)
        history.record_created(session, deal, current_user, f"Added to {stage.name}")
        if not data.contact_id:
            await alert_duplicates(
                session, company, current_user, deal.name, f"/crm/pipeline?deal={deal.id}", contact.id
            )
        await session.flush()
        return Deal.from_model(deal)

    @get("/deals/{deal_id:uuid}", operation_id="GetDeal", guards=[can_read])
    async def get_deal(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
    ) -> DealDetail:
        """Everything the "Edit Pipeline" dialog shows on its left side."""
        return DealDetail.from_model(await get_scoped(deals_service, company, deal_id))

    @patch("/deals/{deal_id:uuid}", operation_id="UpdateDeal", guards=[can_update])
    async def update_deal(
        self,
        stages_service: NamedDependency[PipelineStageService],
        deals_service: NamedDependency[DealService],
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
        data: JSONBody[DealUpdate],
    ) -> DealDetail:
        """Edit a card from the "Edit Pipeline" dialog, or move it with `stageId` / `position`.

        `status` marks it Won (and moves it to the Won stage, if the pipeline has one) or Lost (it leaves the
        board), or Qualified to reopen it; the lead follows. Dragging a card into the Won stage also marks it Won.
        """
        deal = await get_scoped(deals_service, company, deal_id)
        session = deals_service.repository.session
        changes = data.to_dict()
        before = history.snapshot(deal)
        lead = deal.contact if deal.contact is not None and deal.contact.kind == m.ContactKind.LEAD else None
        status = changes.pop("status", None)
        follow_up_done = changes.pop("follow_up_done", False)
        if follow_up_done:
            changes["follow_up_date"] = None
        if status is not None:
            if lead is None:
                raise ApplicationClientError("Only a lead's card can be marked Won or Lost")
            if status not in (m.LeadStatus.WON, m.LeadStatus.LOST, m.LeadStatus.QUALIFIED):
                raise ApplicationClientError("Mark the card Won or Lost, or Qualified to reopen it")
            if status == m.LeadStatus.WON and "stage_id" not in changes:
                won = await _won_stage(stages_service, company)
                if won is not None and won.id != deal.stage_id:
                    changes["stage_id"] = won.id
        moved = "stage_id" in changes and changes["stage_id"] != deal.stage_id

        if moved:
            target = await get_scoped(stages_service, company, changes["stage_id"])
            if target.business_id != deal.business_id:
                raise ApplicationClientError("A deal can only move to a stage in the same business")
            changes.setdefault("position", await _next_position(deals_service, target.id))
            deal.stage = target
        if "amount" in changes and changes["amount"] is not None:
            changes["amount"] = Decimal(str(changes["amount"]))
        if "position" in changes:
            # Drag and drop: renumber the target stage with the deal at the requested index.
            target_stage = changes.get("stage_id", deal.stage_id)
            siblings = list(
                await deals_service.get_many(
                    m.Deal.stage_id == target_stage,
                    m.Deal.id != deal.id,
                    OrderBy("position", "asc"),
                    OrderBy("created_at", "asc"),
                )
            )
            siblings.insert(min(changes.pop("position"), len(siblings)), deal)
            for index, sibling in enumerate(siblings):
                sibling.position = index

        # Contact name, email, phone, social link and follow-up date live on the linked contact (shared with Leads).
        contact_keys = ("contact", "email", "phone", "social_media_link", "follow_up_date")
        contact_fields = {k: changes.pop(k) for k in contact_keys if k in changes}
        universities = {k: changes.pop(k) for k in PRIORITY_UNIVERSITY_IDS if k in changes}
        if contact_fields or universities:
            if deal.contact is None:
                deal.contact = await contacts_service.create(
                    m.Contact(
                        business_id=deal.business_id,
                        owner_id=deal.consultant_id,
                        name=deal.name,
                        kind=m.ContactKind.LEAD,
                        lead_status=m.LeadStatus.QUALIFIED,
                    )
                )
                deal.contact_id = deal.contact.id
            if "contact" in contact_fields:
                deal.name = deal.contact.name = contact_fields.pop("contact")
            for key, value in contact_fields.items():
                setattr(deal.contact, key, value)
        if "consultant_id" in changes:
            consultant_id = changes.pop("consultant_id")
            if consultant_id != deal.consultant_id:  # a former consultant stays until someone else is picked
                deal.consultant = await _consultant(session, consultant_id, deal.business_id)
                deal.consultant_id = deal.consultant.id if deal.consultant else None
                if deal.contact is not None and deal.contact.kind == m.ContactKind.LEAD:
                    deal.contact.owner_id, deal.contact.owner = deal.consultant_id, deal.consultant
        if "university_id" in changes:
            deal.university = await _university(session, changes.pop("university_id"), deal.business_id)
            deal.university_id = deal.university.id if deal.university else None

        await _set_priority_universities(session, deal.contact, universities, deal.business_id)
        await apply_changes(deal, changes, deals_service, {"date": "expected_date"})
        if lead is not None:
            if status is not None:
                lead.lead_status = _reopened(deal) if status == m.LeadStatus.QUALIFIED else status
            elif moved and _is_won_stage(deal.stage):
                lead.lead_status = m.LeadStatus.WON
            elif moved and lead.lead_status == m.LeadStatus.WON:
                lead.lead_status = m.LeadStatus.QUALIFIED
        if deal.contact is not None and deal.contact.kind == m.ContactKind.LEAD:
            # The lead shows the same sales person and tags as its card.
            deal.contact.salesperson_id, deal.contact.salesperson = deal.owner_id, deal.owner
            deal.contact.tags = list(deal.tags or [])
        after = history.snapshot(deal)
        if follow_up_done and before.get("follow_up_date"):
            after["follow_up_date"] = history.DONE
        history.record_changes(session, deal, current_user, before, after)
        return DealDetail.from_model(await deals_service.update(deal))

    @get("/deals/{deal_id:uuid}/history", operation_id="ListDealHistory", guards=[can_read])
    async def list_history(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
    ) -> list[DealChange]:
        """The card's change history, newest first. Written by the system on every edit; read-only."""
        deal = await get_scoped(deals_service, company, deal_id)
        session = deals_service.repository.session
        rows = list(
            (
                await session.execute(
                    select(m.ActivityLog)
                    .where(*history.history_filter(deal.id))
                    .order_by(m.ActivityLog.created_at.desc(), m.ActivityLog.id.desc())
                    .limit(500)
                )
            ).scalars()
        )
        actor_ids = {r.actor_id for r in rows if r.actor_id}
        actors = (
            {u.id: u for u in (await session.execute(select(m.User).where(m.User.id.in_(actor_ids)))).scalars()}
            if actor_ids
            else {}
        )
        return [DealChange.from_model(r, actors.get(r.actor_id)) for r in rows]  # type: ignore[arg-type]

    @get("/follow-ups", operation_id="ListFollowUps", guards=[can_read])
    async def list_follow_ups(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> FollowUps:
        """The Follow-up tab: cards' follow-up dates and open planned activities, by due date in the company's
        timezone: Overdue (before today), Today and Upcoming.

        A view of the pipeline, not a copy: each item is a card (`id` = deal id) and stays in its stage.
        Cards off the board (Unqualified or Lost leads) are left out; done activities drop off.
        """
        today, zone = company_today(company)
        session = deals_service.repository.session
        deals = await deals_service.get_many(
            m.Deal.business_id == company.id, on_board(), m.Deal.contact.has(m.Contact.follow_up_date.is_not(None))
        )
        items = [FollowUp.from_model(d) for d in deals]
        planned = (
            await session.execute(
                select(m.DealActivity, m.Deal)
                .join(m.Deal, m.Deal.id == m.DealActivity.deal_id)
                .where(
                    m.Deal.business_id == company.id,
                    on_board(),
                    m.DealActivity.done_at.is_(None),
                    m.DealActivity.due_date.is_not(None),
                )
            )
        ).unique()
        items += [FollowUp.from_model(deal, activity) for activity, deal in planned]
        items.sort(key=lambda f: (f.due_date, f.name.lower(), f.kind))
        return FollowUps(
            today=today,
            timezone=str(zone),
            overdue=[f for f in items if f.due_date < today],
            due_today=[f for f in items if f.due_date == today],
            upcoming=[f for f in items if f.due_date > today],
        )

    @get("/duplicates", operation_id="FindCrmDuplicates", guards=[can_read])
    async def duplicates(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        name: Annotated[str, QueryParameter(min_length=1, max_length=200)],
    ) -> list[SearchHit]:
        """Leads and pipeline cards with exactly this name (case and spaces aside), checked before adding one."""
        return await find_duplicates(deals_service.repository.session, company, name)

    @get("/search", operation_id="SearchCrm", guards=[can_read])
    async def search(
        self,
        deals_service: NamedDependency[DealService],
        contacts_service: NamedDependency[ContactService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        q: Annotated[str, QueryParameter(min_length=1, max_length=100)],
    ) -> SearchResults:
        """The navbar search: pipeline cards, leads not yet in the pipeline, and students.

        Matches name, email, phone and social link. A few results of each kind, best (prefix) matches first.
        """
        term = q.strip()
        if len(term) < 2:
            return SearchResults(query=term, hits=[])
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        prefix = term.lower() + "%"

        def matches(*columns: Any) -> Any:
            return or_(*(column.ilike(like, escape="\\") for column in columns))

        contact_columns = (m.Contact.email, m.Contact.phone, m.Contact.social_media_link)
        deals = await deals_service.get_many(
            m.Deal.business_id == company.id,
            or_(m.Deal.name.ilike(like, escape="\\"), m.Deal.contact.has(matches(*contact_columns))),
            statement=select(m.Deal).order_by(func.lower(m.Deal.name).like(prefix).desc(), m.Deal.name).limit(6),
        )
        has_card = exists().where(m.Deal.contact_id == m.Contact.id)
        contacts = await contacts_service.get_many(
            m.Contact.business_id == company.id,
            matches(m.Contact.name, *contact_columns),
            or_(m.Contact.kind == m.ContactKind.STUDENT, ~has_card),
            statement=select(m.Contact)
            .order_by(func.lower(m.Contact.name).like(prefix).desc(), m.Contact.name)
            .limit(8),
        )
        hits = [
            SearchHit(
                kind="deal",
                id=d.id,
                name=d.name,
                detail=" · ".join(filter(None, [d.stage.name, d.contact.email if d.contact else None])),
                deal_id=d.id,
            )
            for d in deals
        ]
        hits += [
            SearchHit(
                kind="lead" if c.kind == m.ContactKind.LEAD else "contact",
                id=c.id,
                name=c.name,
                detail=c.email or c.phone or c.social_media_link,
            )
            for c in contacts
        ]
        return SearchResults(query=term, hits=hits)

    @get("/deals/{deal_id:uuid}/messages", operation_id="ListDealMessages", guards=[can_read])
    async def list_messages(
        self,
        deals_service: NamedDependency[DealService],
        messages_service: NamedDependency[DealMessageService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
        kind: FromQuery[m.DealMessageKind | None] = None,
        search: Annotated[str | None, QueryParameter(max_length=100)] = None,
    ) -> list[DealMessage]:
        """The deal's timeline, newest first. `kind=message` for Send Message, `kind=note` for Long Note."""
        deal = await get_scoped(deals_service, company, deal_id)
        filters: list[Any] = [m.DealMessage.deal_id == deal.id]
        if kind:
            filters.append(m.DealMessage.kind == kind)
        if search and search.strip():
            like = "%" + search.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            filters.append(
                or_(m.DealMessage.body.ilike(like, escape="\\"), m.DealMessage.subject.ilike(like, escape="\\"))
            )
        messages = await messages_service.get_many(*filters, OrderBy("created_at", "desc"))
        return [DealMessage.from_model(msg) for msg in messages]

    @post("/deals/{deal_id:uuid}/messages", operation_id="CreateDealMessage", guards=[can_create])
    async def create_message(
        self,
        deals_service: NamedDependency[DealService],
        messages_service: NamedDependency[DealMessageService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
        data: JSONBody[DealMessageCreate],
    ) -> DealMessage:
        """Email the contact (via Resend) or log an internal note.

        An email comes from EMAIL_FROM_NAME (or the company's name) and EMAIL_USER; replies go to the sender's own
        inbox (Reply-To). It is kept on the timeline only once Resend has accepted it.
        """
        deal = await get_scoped(deals_service, company, deal_id)
        recipient = subject = None
        if data.kind == m.DealMessageKind.MESSAGE:
            recipient = data.to or (deal.contact.email if deal.contact else None)
            subject = (data.subject or "").strip()
            if not recipient:
                raise ApplicationClientError("Add the contact's email, or type an address in To")
            if not subject:
                raise ApplicationClientError("Add a subject")
            await send_email(
                Email(
                    to=recipient,
                    subject=subject,
                    text=data.body,
                    sender_name=company.name,
                    reply_to=None if has_placeholder_email(current_user) else current_user.email,
                )
            )
        message = m.DealMessage(
            deal_id=deal.id,
            author_id=current_user.id,
            kind=data.kind,
            recipient=recipient,
            subject=subject or data.subject,
            body=data.body,
            stage_name=deal.stage.name,
        )
        message.author = current_user
        return DealMessage.from_model(await messages_service.create(message))

    @get("/deals/{deal_id:uuid}/activities", operation_id="ListDealActivities", guards=[can_read])
    async def list_activities(
        self,
        deals_service: NamedDependency[DealService],
        activities_service: NamedDependency[DealActivityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
    ) -> list[DealActivity]:
        """Open activities first (by due date), then done ones."""
        deal = await get_scoped(deals_service, company, deal_id)
        activities = await activities_service.get_many(m.DealActivity.deal_id == deal.id)
        ordered = sorted(activities, key=lambda a: (a.done_at is not None, a.due_date or dt_date.max, a.created_at))
        return [DealActivity.from_model(a) for a in ordered]

    @post("/deals/{deal_id:uuid}/activities", operation_id="CreateDealActivity", guards=[can_create])
    async def create_activity(
        self,
        deals_service: NamedDependency[DealService],
        activities_service: NamedDependency[DealActivityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
        data: JSONBody[DealActivityCreate],
    ) -> DealActivity:
        deal = await get_scoped(deals_service, company, deal_id)
        session = deals_service.repository.session
        assignee = await resolve_user(session, data.assigned_to, deal.business_id) if data.assigned_to else current_user
        activity = m.DealActivity(
            deal_id=deal.id,
            kind=data.kind,
            summary=data.summary or data.kind.value,
            due_date=data.due_date,
            assigned_to_id=assignee.id,
            created_by_id=current_user.id,
        )
        activity.assigned_to = assignee
        activity = await activities_service.create(activity)
        history.record_activity(session, deal, current_user, f"{activity.kind} planned", _activity_detail(activity))
        _notify_assignee(session, deal, activity, current_user)
        return DealActivity.from_model(activity)

    @patch("/deal-activities/{activity_id:uuid}", operation_id="UpdateDealActivity", guards=[can_update])
    async def update_activity(
        self,
        deals_service: NamedDependency[DealService],
        activities_service: NamedDependency[DealActivityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        activity_id: FromPath[UUID],
        data: JSONBody[DealActivityUpdate],
    ) -> DealActivity:
        """Edit an activity or mark it done with `{"done": true}`."""
        activity, deal = await _scoped_activity(activities_service, deals_service, company, activity_id)
        session = deals_service.repository.session
        changes = data.to_dict()
        if "done" in changes:
            done = changes.pop("done")
            if done != (activity.done_at is not None):
                activity.done_at = datetime.now(UTC) if done else None
                label = f"{activity.kind} done" if done else f"{activity.kind} reopened"
                history.record_activity(session, deal, current_user, label, activity.summary)
        reassigned = False
        if "assigned_to" in changes:
            ref = changes.pop("assigned_to")
            assignee = await resolve_user(session, ref, deal.business_id) if ref else None
            reassigned = (assignee.id if assignee else None) != activity.assigned_to_id
            activity.assigned_to, activity.assigned_to_id = assignee, assignee.id if assignee else None
        for key, value in changes.items():
            setattr(activity, key, value)
        if reassigned:
            _notify_assignee(session, deal, activity, current_user)
        return DealActivity.from_model(await activities_service.update(activity))

    @delete("/deal-activities/{activity_id:uuid}", operation_id="DeleteDealActivity", guards=[can_update])
    async def delete_activity(
        self,
        deals_service: NamedDependency[DealService],
        activities_service: NamedDependency[DealActivityService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        activity_id: FromPath[UUID],
    ) -> None:
        activity, _ = await _scoped_activity(activities_service, deals_service, company, activity_id)
        await activities_service.delete(activity.id)

    @delete("/deals/{deal_id:uuid}", operation_id="DeleteDeal", guards=[can_delete])
    async def delete_deal(
        self,
        deals_service: NamedDependency[DealService],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        deal_id: FromPath[UUID],
    ) -> None:
        """Remove the card. Its lead stays in Leads and goes back to "Open" if it has no other card."""
        deal = await get_scoped(deals_service, company, deal_id)
        lead = deal.contact if deal.contact and deal.contact.kind == m.ContactKind.LEAD else None
        await deals_service.delete(deal.id)
        if lead is not None and not await deals_service.count(m.Deal.contact_id == lead.id):
            lead.lead_status = m.LeadStatus.OPEN  # no longer an opportunity
            await deals_service.repository.session.flush()


async def _next_position(deals_service: DealService, stage_id: UUID) -> int:
    statement = select(func.coalesce(func.max(m.Deal.position) + 1, 0)).where(m.Deal.stage_id == stage_id)
    return (await deals_service.repository.session.execute(statement)).scalar_one()


def _stage_out(stage: m.PipelineStage, deals: list[m.Deal], all_deals: int) -> PipelineStage:
    return PipelineStage(
        id=stage.id,
        name=stage.name,
        color=stage.color,
        position=stage.position,
        count=len(deals),
        progress=len(deals) / all_deals if all_deals else 0,
        total=float(sum((d.amount or Decimal(0) for d in deals), Decimal(0))),
        deals=[Deal.from_model(d) for d in deals],
    )


async def _check_stage_name(
    stages_service: PipelineStageService, company: m.Business, name: str, exclude: UUID | None = None
) -> None:
    """Stage names are unique per company (case-insensitive), so the board never shows two "New" columns."""
    filters: list[Any] = [
        m.PipelineStage.business_id == company.id,
        func.lower(m.PipelineStage.name) == name.lower(),
    ]
    if exclude is not None:
        filters.append(m.PipelineStage.id != exclude)
    if await stages_service.exists(*filters):
        raise ClientException(detail=f"There is already a stage called {name}", status_code=HTTP_409_CONFLICT)


CONSULTANT_ROLE = "Consultant"
SALES_ROLE = DEFAULT_MEMBER_ROLE
"""Role given to a "New sales person" (Marketing)."""
WON_STAGES = ("won", "win")
"""A stage with one of these names is where Won cards go."""
FOLLOW_UP_LABELS = {"overdue": "Overdue", "today": "Today", "upcoming": "Upcoming", NONE: "No follow-up date"}
LEAD_SORTS = {
    "name": m.Contact.name,
    "followUpDate": m.Contact.follow_up_date,
    "status": cast(m.Contact.lead_status, String),  # alphabetical, like the column filter's A → Z
    "salesperson": select(m.User.name).where(m.User.id == m.Contact.salesperson_id).scalar_subquery(),
    "created": m.Contact.created_at,
}


async def _consultant_rows(session: Any, business_id: UUID) -> dict[UUID, bool]:
    """Members linked to the company's Consultants tab records: True if one of their records is Active."""
    rows = await session.execute(
        select(m.Consultant.user_id, m.Consultant.status).where(
            m.Consultant.business_id == business_id, m.Consultant.user_id.is_not(None)
        )
    )
    linked: dict[UUID, bool] = {}
    for user_id, status in rows:
        linked[user_id] = linked.get(user_id, False) or status == m.RecordStatus.ACTIVE
    return linked


def _can_be_consultant(user: m.User, business_id: UUID, consultants: dict[UUID, bool]) -> bool:
    """Super Admin and Admin always; anyone on the Consultants tab while Active; else the Consultant role."""
    role = user.role_in(business_id)
    if user.is_superuser or (role is not None and (role.is_system or role.name == "Admin")):
        return True
    if user.id in consultants:
        return consultants[user.id]
    return role is not None and role.name == CONSULTANT_ROLE


async def _is_consultant(session: Any, user: m.User, business_id: UUID) -> bool:
    return _can_be_consultant(user, business_id, await _consultant_rows(session, business_id))


def _person(user: m.User, business_id: UUID, consultants: dict[UUID, bool], no_sign_in: set[UUID]) -> CrmPerson:
    base = UserSummary.from_user(user, business_id)
    return CrmPerson(
        **{f: getattr(base, f) for f in UserSummary.__struct_fields__},
        consultant=_can_be_consultant(user, business_id, consultants),
        can_sign_in=user.id not in no_sign_in,
    )


async def _can_sign_in(session: Any, user_id: UUID) -> bool:
    return bool(await session.scalar(select(m.User.hashed_password.is_not(None)).where(m.User.id == user_id)))


async def _sync_consultant_member(
    session: Any, company: m.Business, consultant: m.Consultant, changes: dict[str, Any]
) -> None:
    """Keep a Consultants tab record's member in step: a new email that is someone's account links that account;
    a member added without sign-in takes the record's name, email and phone."""
    user = consultant.user
    email = changes.get("email")
    if email and (user is None or user.email.lower() != email.lower()):
        account = await session.scalar(select(m.User).where(m.User.email == email))
        if account is not None:
            user = await add_member(session, company, name=account.name, role_name=CONSULTANT_ROLE, email=email)
    if user is None:
        user = await add_member(
            session,
            company,
            name=consultant.name,
            role_name=CONSULTANT_ROLE,
            email=consultant.email,
            phone=consultant.phone,
            prefix="consultant",
        )
    elif not await _can_sign_in(session, user.id):
        user.name = consultant.name
        user.phones = [consultant.phone] if consultant.phone else []
        if email and user.email.lower() != email.lower():
            user.email = email
    consultant.user_id, consultant.user = user.id, user


async def _consultant(session: Any, consultant_id: UUID | None, business_id: UUID) -> m.User | None:
    """ "Consultant By": an active consultant (Consultants tab or role), Admin or Super Admin of the company."""
    if consultant_id is None:
        return None
    user = await session.get(m.User, consultant_id)
    if user is None or not user.is_active or not (user.is_superuser or user.membership(business_id)):
        raise ApplicationClientError("Pick the consultant from this company's active users")
    if not await _is_consultant(session, user, business_id):
        raise ApplicationClientError(f"{user.name} is not a consultant in this company")
    return user


async def _lead_owner(session: Any, ref: str | None, business_id: UUID, keep: m.User | None = None) -> m.User | None:
    """A lead's Assigned Owner (sent as a user id or name). Blank leaves the lead unassigned.

    `keep` is the current owner: saving the form unchanged keeps them even if their role changed since.
    """
    if not ref:
        return None
    user = await resolve_user(session, ref, business_id)
    if keep is not None and user.id == keep.id:
        return user
    return await _consultant(session, user.id, business_id)


PRIORITY_UNIVERSITY_IDS = ("first_university_id", "second_university_id", "third_university_id")


async def _set_priority_universities(
    session: Any, contact: m.Contact | None, changes: dict[str, Any], business_id: UUID
) -> None:
    """Take the 1st / 2nd / 3rd priority university ids out of `changes` and set them on the lead.

    Each must be one of the company's universities, and one university can't hold two priorities.
    """
    picked = {f: changes.pop(f) for f in PRIORITY_UNIVERSITY_IDS if f in changes}
    if not picked or contact is None:
        return
    final = [picked.get(f, getattr(contact, f)) for f in PRIORITY_UNIVERSITY_IDS]
    chosen = [u for u in final if u is not None]
    if len(chosen) != len(set(chosen)):
        raise ApplicationClientError("Pick a different university for each priority")
    for field_name, university_id in picked.items():
        university = await _university(session, university_id, business_id)
        setattr(contact, field_name, university.id if university else None)
        setattr(contact, field_name.removesuffix("_id"), university)


async def _salesperson(session: Any, user_id: UUID | None, business_id: UUID) -> m.User | None:
    """A lead's sales person: any active member of the company."""
    return await resolve_user(session, str(user_id), business_id) if user_id else None


async def _university(session: Any, university_id: UUID | None, business_id: UUID) -> m.University | None:
    """The one university picked for a lead; it must belong to the deal's company."""
    if university_id is None:
        return None
    university = await session.get(m.University, university_id)
    if university is None or university.business_id != business_id:
        raise ApplicationClientError("Pick a university from this company")
    return university


async def _scoped_activity(
    activities_service: DealActivityService, deals_service: DealService, company: m.Business, activity_id: UUID
) -> tuple[m.DealActivity, m.Deal]:
    activity = await activities_service.get_one_or_none(m.DealActivity.id == activity_id)
    if activity is None:
        raise NotFoundException(detail="Activity not found")
    deal = await get_scoped(deals_service, company, activity.deal_id)
    return activity, deal


def _check_lead_status(status: m.LeadStatus, has_card: bool = False) -> None:
    if status not in LEAD_INPUT_STATUSES:
        raise ApplicationClientError(
            "Pick Open, Qualified, Unqualified or Lost. Won is set by marking the opportunity Won on the pipeline."
        )
    if status == m.LeadStatus.OPEN and has_card:
        raise ApplicationClientError("This lead is already an opportunity. Mark it Qualified, Unqualified or Lost.")


def _is_won_stage(stage: m.PipelineStage | None) -> bool:
    return stage is not None and stage.name.strip().lower() in WON_STAGES


async def _won_stage(stages_service: PipelineStageService, company: m.Business) -> m.PipelineStage | None:
    stages = await stages_service.get_many(m.PipelineStage.business_id == company.id, OrderBy("position", "asc"))
    return next((st for st in stages if _is_won_stage(st)), None)


def _reopened(deal: m.Deal) -> m.LeadStatus:
    """The status a reopened (restored) opportunity gets: Won while its card sits in the Won stage."""
    return m.LeadStatus.WON if _is_won_stage(deal.stage) else m.LeadStatus.QUALIFIED


def _follow_up_bucket(follow_up: dt_date | None, today: dt_date) -> str:
    if follow_up is None:
        return NONE
    return "overdue" if follow_up < today else "today" if follow_up == today else "upcoming"


def _lead_conditions(params: Any, company: m.Business) -> list[Any]:
    """The Leads table's column filters (see `list_leads`)."""
    where: list[Any] = [m.Contact.kind == m.ContactKind.LEAD]
    if statuses := params.getall("status", []):
        try:
            where.append(m.Contact.lead_status.in_([m.LeadStatus(v) for v in statuses]))
        except ValueError:
            allowed = ", ".join(s.value for s in m.LeadStatus)
            raise ApplicationClientError(f"Unknown status. Use one of: {allowed}") from None
    if people := params.getall("salesperson", []):
        ids = [UUID(v) for v in people if v != NONE] if all(_is_uuid(v) for v in people if v != NONE) else None
        if ids is None:
            raise ApplicationClientError("'salesperson' must be user ids or 'none'")
        parts = [m.Contact.salesperson_id.in_(ids)] if ids else []
        if NONE in people:
            parts.append(m.Contact.salesperson_id.is_(None))
        where.append(or_(*parts))
    if campaigns := params.getall("campaign", []):
        named = [c for c in campaigns if c != NONE]
        parts = [m.Contact.tags.overlap(named)] if named else []
        if NONE in campaigns:
            parts.append(m.Contact.tags == [])
        where.append(or_(*parts))
    if buckets := params.getall("followUp", []):
        if bad := [b for b in buckets if b not in FOLLOW_UP_LABELS]:
            raise ApplicationClientError(f"Unknown followUp: {', '.join(bad)}. Use {', '.join(FOLLOW_UP_LABELS)}")
        today, _ = company_today(company)
        due = m.Contact.follow_up_date
        options = {"overdue": due < today, "today": due == today, "upcoming": due > today, NONE: due.is_(None)}
        where.append(or_(*(options[b] for b in buckets)))
    if platforms := params.getall("platform", []):
        if bad := [p for p in platforms if p not in (*PLATFORMS, "other", NONE)]:
            raise ApplicationClientError(f"Unknown platform: {', '.join(bad)}")
        where.append(platform_condition(m.Contact.social_media_link, platforms))
    return where


def _is_uuid(value: str) -> bool:
    try:
        UUID(value)
    except ValueError:
        return False
    return True


def _lead_order(sort: str) -> list[Any]:
    key = sort.removeprefix("-")
    if key not in LEAD_SORTS:
        raise ApplicationClientError(f"Can't sort by '{key}'. Use {', '.join(LEAD_SORTS)}")
    column = LEAD_SORTS[key]
    primary = column.desc().nulls_last() if sort.startswith("-") else column.asc().nulls_last()
    return [primary, m.Contact.created_at.desc(), m.Contact.id]


def _activity_detail(activity: m.DealActivity) -> str:
    parts = [activity.summary]
    if activity.due_date:
        parts.append(f"due {activity.due_date:%-d %b %Y}")
    if activity.assigned_to:
        parts.append(activity.assigned_to.name)
    return " · ".join(parts)


def _notify_assignee(session: Any, deal: m.Deal, activity: m.DealActivity, actor: m.User) -> None:
    due = f" · due {activity.due_date:%-d %b %Y}" if activity.due_date else ""
    notify(
        session,
        business_id=deal.business_id,
        user=activity.assigned_to,
        actor=actor,
        kind="activity_assigned",
        title=f"{actor.name} assigned you a {activity.kind}",
        body=f"{activity.summary} · {deal.name}{due}",
        link=f"/crm/pipeline?deal={deal.id}&tab=activity",
    )


async def _deals_by_contact(deals_service: DealService, contact_ids: list[UUID]) -> dict[UUID, m.Deal]:
    """The (oldest) pipeline card of each contact."""
    if not contact_ids:
        return {}
    deals = await deals_service.get_many(m.Deal.contact_id.in_(contact_ids), OrderBy("created_at", "asc"))
    found: dict[UUID, m.Deal] = {}
    for deal in deals:
        found.setdefault(deal.contact_id, deal)  # type: ignore[arg-type]
    return found


async def _send_to_pipeline(
    lead: m.Contact,
    company: m.Business,
    user: m.User,
    deals_service: DealService,
    stages_service: PipelineStageService,
) -> m.Deal:
    """Put the lead on the pipeline's "New" stage (or the first stage) and mark it Qualified."""
    stages = await stages_service.get_many(
        m.PipelineStage.business_id == company.id, OrderBy("position", "asc"), OrderBy("created_at", "asc")
    )
    if not stages:
        raise ApplicationClientError("This company's pipeline has no stages yet. Add one on the Pipeline tab first.")
    stage = next((st for st in stages if st.name.strip().lower() == "new"), stages[0])
    deal = m.Deal(
        business_id=company.id,
        stage_id=stage.id,
        contact_id=lead.id,
        owner_id=(lead.salesperson or user).id,
        name=lead.name,
        tags=list(lead.tags or []),
        position=await _next_position(deals_service, stage.id),
    )
    # The lead's sales person (else whoever moves it) is the card's; its Assigned Owner becomes "Consultant By".
    session = deals_service.repository.session
    consultant = lead.owner if lead.owner and await _is_consultant(session, lead.owner, company.id) else None
    lead.salesperson = lead.salesperson or user
    lead.salesperson_id = lead.salesperson.id
    deal.business, deal.stage, deal.contact, deal.owner = company, stage, lead, lead.salesperson
    deal.consultant, deal.consultant_id = consultant, consultant.id if consultant else None
    deal = await deals_service.create(deal)
    history.record_created(session, deal, user, "Moved here from Leads")
    lead.lead_status = m.LeadStatus.QUALIFIED
    await session.flush()
    return deal
