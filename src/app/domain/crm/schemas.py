"""Request and response bodies for CRM. Response field names match the frontend's types."""

from __future__ import annotations

import datetime as dt
from typing import Annotated
from uuid import UUID

import msgspec

from app.db import models as m
from app.domain.accounts.schemas import UserSummary
from app.lib.schema import CamelizedBaseStruct

Name = Annotated[str, msgspec.Meta(min_length=1, max_length=200)]
Email = Annotated[str, msgspec.Meta(pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$", max_length=254)]
Phone = Annotated[str, msgspec.Meta(max_length=50)]
Country = Annotated[str, msgspec.Meta(max_length=100)]
Owner = Annotated[str, msgspec.Meta(min_length=1, description="User id or full name")]
Color = Annotated[str, msgspec.Meta(pattern=r"^#[0-9A-Fa-f]{6}$")]
Tag = Annotated[str, msgspec.Meta(min_length=1, max_length=50)]
Rating = Annotated[int, msgspec.Meta(ge=0, le=5)]
Amount = Annotated[float, msgspec.Meta(ge=0)]
SocialLink = Annotated[
    str,
    msgspec.Meta(
        pattern=r"^https?://[^\s/?#]+\.[^\s/?#]+[^\s]*$",
        max_length=300,
        description="Full http(s) URL of the lead's social media page, e.g. https://www.facebook.com/page",
    ),
]


# ---------- Contacts ----------
class ContactPipeline(CamelizedBaseStruct):
    """The contact's pipeline card (the newest, if there are several)."""

    deal_id: UUID
    stage: str


class Contact(CamelizedBaseStruct):
    id: UUID
    name: str
    company: str | None
    email: str | None
    phone: str | None
    business: str
    business_id: UUID
    owner: str | None
    owner_id: UUID | None
    follow_up_date: dt.date | None
    status: m.ContactStatus
    notes: str | None
    pipeline: ContactPipeline | None = None
    """Set when the contact is on the pipeline: the Contact List and the card share this one record."""

    @classmethod
    def from_model(cls, c: m.Contact, pipeline: ContactPipeline | None = None) -> Contact:
        return cls(
            pipeline=pipeline,
            id=c.id,
            name=c.name,
            company=c.company_name,
            email=c.email,
            phone=c.phone,
            business=c.business.name,
            business_id=c.business_id,
            owner=c.owner.name if c.owner else None,
            owner_id=c.owner_id,
            follow_up_date=c.follow_up_date,
            status=c.status,
            notes=c.notes,
        )


class ContactCreate(CamelizedBaseStruct):
    name: Name
    company: Name | None = None
    email: Email | None = None
    phone: Phone | None = None
    owner: Owner | None = None
    """Defaults to the signed-in user."""
    follow_up_date: dt.date | None = None
    status: m.ContactStatus = m.ContactStatus.ACTIVE
    notes: str | None = None


class ContactUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Name | msgspec.UnsetType = msgspec.UNSET
    company: Name | None | msgspec.UnsetType = msgspec.UNSET
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    owner: Owner | None | msgspec.UnsetType = msgspec.UNSET
    follow_up_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    status: m.ContactStatus | msgspec.UnsetType = msgspec.UNSET
    notes: str | None | msgspec.UnsetType = msgspec.UNSET


class ContactUsage(CamelizedBaseStruct):
    """What deleting a contact would remove, or what stops it (shown in the delete warning)."""

    cards: list[SearchHit]
    """Pipeline cards: deleted with the contact, with their notes and activities."""
    notes: int
    activities: int
    people: int
    """Parents / emergency contacts (deleted)."""
    files: int
    quotations: int
    sales_orders: int
    invoices: int
    """Sales records keep the contact: while there are any, it can't be deleted."""
    can_delete: bool


RELATIONS = ("Father", "Mother", "Guardian", "Sibling", "Spouse", "Other")
"""How a parent / emergency contact is related to the student."""
Relation = Annotated[str, msgspec.Meta(min_length=1, max_length=30)]


class ContactPersonData(CamelizedBaseStruct):
    """A parent, guardian or emergency contact."""

    name: Name
    relationship: Relation
    phone: Phone | None = None
    email: Email | None = None
    is_emergency: bool = False


class ContactProfile(CamelizedBaseStruct):
    """Student details and parent / emergency contacts, the same on the Contact List and the pipeline card."""

    id: UUID
    name: str
    email: str | None
    phone: str | None
    date_of_birth: dt.date | None
    gender: str | None
    nationality: str | None
    passport_no: str | None
    address: str | None
    education: str | None
    notes: str | None
    people: list[ContactPersonData]
    pipeline: ContactPipeline | None

    @classmethod
    def from_model(
        cls, c: m.Contact, people: list[m.ContactPerson], pipeline: ContactPipeline | None
    ) -> ContactProfile:
        return cls(
            id=c.id,
            name=c.name,
            email=c.email,
            phone=c.phone,
            date_of_birth=c.date_of_birth,
            gender=c.gender,
            nationality=c.nationality,
            passport_no=c.passport_no,
            address=c.address,
            education=c.education,
            notes=c.notes,
            people=[
                ContactPersonData(
                    name=p.name, relationship=p.relation, phone=p.phone, email=p.email, is_emergency=p.is_emergency
                )
                for p in people
            ],
            pipeline=pipeline,
        )


class ContactProfileUpdate(CamelizedBaseStruct):
    """Replaces the student details and the whole list of parent / emergency contacts."""

    date_of_birth: dt.date | None = None
    gender: Annotated[str, msgspec.Meta(max_length=20)] | None = None
    nationality: Annotated[str, msgspec.Meta(max_length=100)] | None = None
    passport_no: Annotated[str, msgspec.Meta(max_length=50)] | None = None
    address: Annotated[str, msgspec.Meta(max_length=1000)] | None = None
    education: Annotated[str, msgspec.Meta(max_length=200)] | None = None
    notes: Annotated[str, msgspec.Meta(max_length=5000)] | None = None
    people: Annotated[list[ContactPersonData], msgspec.Meta(max_length=20)] = []


# ---------- Leads ----------
LEAD_INPUT_STATUSES = (m.LeadStatus.OPEN, m.LeadStatus.QUALIFIED, m.LeadStatus.UNQUALIFIED, m.LeadStatus.LOST)
"""Statuses people pick on a lead. Qualified converts it to an opportunity; Won is set from the pipeline."""


class Lead(CamelizedBaseStruct):
    """A row in the Leads tab."""

    id: UUID
    name: str
    social_media_link: str | None
    email: str | None
    phone: str | None
    business: str
    business_id: UUID
    owner: str | None
    owner_id: UUID | None
    """Assigned Owner: the lead's consultant ("Consultant By" on its card)."""
    salesperson: Ref | None
    """The card's "Saleperson" once it is on the pipeline."""
    tags: list[str]
    follow_up_date: dt.date | None
    status: m.LeadStatus
    notes: str | None
    deal_id: UUID | None
    """The pipeline card, once the lead has been converted to an opportunity."""
    stage: str | None
    """Its pipeline stage."""
    first_university: Ref | None
    second_university: Ref | None
    third_university: Ref | None
    """Priority universities, shared with the pipeline card."""

    @classmethod
    def from_model(cls, c: m.Contact, deal: m.Deal | None = None) -> Lead:
        return cls(
            id=c.id,
            name=c.name,
            social_media_link=c.social_media_link,
            email=c.email,
            phone=c.phone,
            business=c.business.name,
            business_id=c.business_id,
            owner=c.owner.name if c.owner else None,
            owner_id=c.owner_id,
            salesperson=Ref(id=c.salesperson.id, name=c.salesperson.name) if c.salesperson else None,
            tags=list(c.tags or []),
            follow_up_date=c.follow_up_date,
            status=c.lead_status or m.LeadStatus.OPEN,
            notes=c.notes,
            deal_id=deal.id if deal else None,
            stage=deal.stage.name if deal else None,
            **priority_universities(c),
        )


class LeadCreate(CamelizedBaseStruct):
    """New lead. With status "Qualified" it goes straight into the pipeline's New stage."""

    name: Name
    social_media_link: SocialLink | None = None
    email: Email | None = None
    phone: Phone | None = None
    owner: Owner | None = None
    """Defaults to the signed-in user."""
    follow_up_date: dt.date | None = None
    status: m.LeadStatus = m.LeadStatus.OPEN
    notes: str | None = None
    salesperson_id: UUID | None = None
    tags: list[Tag] = msgspec.field(default_factory=list)
    first_university_id: UUID | None = None
    second_university_id: UUID | None = None
    third_university_id: UUID | None = None


class LeadUpdate(CamelizedBaseStruct, omit_defaults=True):
    """Setting `status` to "Qualified" converts the lead: its card goes into the pipeline's New stage."""

    name: Name | msgspec.UnsetType = msgspec.UNSET
    social_media_link: SocialLink | None | msgspec.UnsetType = msgspec.UNSET
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    owner: Owner | None | msgspec.UnsetType = msgspec.UNSET
    follow_up_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    status: m.LeadStatus | msgspec.UnsetType = msgspec.UNSET
    notes: str | None | msgspec.UnsetType = msgspec.UNSET
    salesperson_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    tags: list[Tag] | msgspec.UnsetType = msgspec.UNSET
    first_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    second_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    third_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET


# ---------- Universities ----------
class University(CamelizedBaseStruct):
    id: UUID
    name: str
    country: str | None
    email: str | None
    phone: str | None
    website: str | None
    business: str
    business_id: UUID
    status: m.RecordStatus

    @classmethod
    def from_model(cls, u: m.University) -> University:
        return cls(
            id=u.id,
            name=u.name,
            country=u.country,
            email=u.email,
            phone=u.phone,
            website=u.website,
            business=u.business.name,
            business_id=u.business_id,
            status=u.status,
        )


class UniversityCreate(CamelizedBaseStruct):
    name: Name
    country: Country | None = None
    email: Email | None = None
    phone: Phone | None = None
    website: Annotated[str, msgspec.Meta(max_length=300)] | None = None
    status: m.RecordStatus = m.RecordStatus.ACTIVE


class UniversityUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Name | msgspec.UnsetType = msgspec.UNSET
    country: Country | None | msgspec.UnsetType = msgspec.UNSET
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    website: Annotated[str, msgspec.Meta(max_length=300)] | None | msgspec.UnsetType = msgspec.UNSET
    status: m.RecordStatus | msgspec.UnsetType = msgspec.UNSET


# ---------- Consultants ----------
class Consultant(CamelizedBaseStruct):
    id: UUID
    name: str
    company: str | None
    country: str | None
    email: str | None
    phone: str | None
    business: str
    business_id: UUID
    status: m.RecordStatus
    user_id: UUID | None
    """The company member picked as "Consultant By"."""

    @classmethod
    def from_model(cls, c: m.Consultant) -> Consultant:
        return cls(
            id=c.id,
            name=c.name,
            company=c.company_name,
            country=c.country,
            email=c.email,
            phone=c.phone,
            business=c.business.name,
            business_id=c.business_id,
            status=c.status,
            user_id=c.user_id,
        )


class ConsultantCreate(CamelizedBaseStruct):
    name: Name
    company: Name | None = None
    country: Country | None = None
    email: Email | None = None
    phone: Phone | None = None
    status: m.RecordStatus = m.RecordStatus.ACTIVE


class ConsultantUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Name | msgspec.UnsetType = msgspec.UNSET
    company: Name | None | msgspec.UnsetType = msgspec.UNSET
    country: Country | None | msgspec.UnsetType = msgspec.UNSET
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    status: m.RecordStatus | msgspec.UnsetType = msgspec.UNSET


# ---------- Pipeline ----------
class Deal(CamelizedBaseStruct):
    id: UUID
    stage_id: UUID
    contact_id: UUID | None
    name: str
    social_media_link: str | None
    """The contact's, shown on the card in place of the company."""
    amount: float | None
    tags: list[str]
    rating: int
    date: dt.date | None
    """Expected closing."""
    follow_up_date: dt.date | None
    """The contact's follow-up date (shared with the Leads tab and the Follow-up tab)."""
    scheduled: bool
    position: int
    owner: UserSummary | None

    @classmethod
    def from_model(cls, d: m.Deal) -> Deal:
        return cls(
            id=d.id,
            stage_id=d.stage_id,
            contact_id=d.contact_id,
            name=d.name,
            social_media_link=d.contact.social_media_link if d.contact else None,
            amount=float(d.amount) if d.amount is not None else None,
            tags=list(d.tags or []),
            rating=d.rating,
            date=d.expected_date,
            follow_up_date=d.contact.follow_up_date if d.contact else None,
            scheduled=d.scheduled,
            position=d.position,
            owner=UserSummary.from_user(d.owner, d.business_id) if d.owner else None,
        )


class PipelineStage(CamelizedBaseStruct):
    id: UUID
    name: str
    color: str
    position: int
    count: int
    """Number of deals in the stage (the "New (12)" header)."""
    progress: float
    """Share of the business's deals that sit in this stage, 0 to 1."""
    total: float
    """Sum of the stage's deal amounts."""
    deals: list[Deal]


class StageCreate(CamelizedBaseStruct):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)]
    color: Color | None = None


class StageUpdate(CamelizedBaseStruct, omit_defaults=True):
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=100)] | msgspec.UnsetType = msgspec.UNSET
    color: Color | msgspec.UnsetType = msgspec.UNSET
    position: Annotated[int, msgspec.Meta(ge=0)] | msgspec.UnsetType = msgspec.UNSET


class Ref(CamelizedBaseStruct):
    """A picked record shown by name (consultant, university)."""

    id: UUID
    name: str


PRIORITY_UNIVERSITIES = ("first_university", "second_university", "third_university")
"""A lead's 1st, 2nd and 3rd priority universities (attributes on `Contact`)."""


def priority_universities(c: m.Contact) -> dict[str, Ref | None]:
    return {f: Ref(id=u.id, name=u.name) if (u := getattr(c, f)) is not None else None for f in PRIORITY_UNIVERSITIES}


class DealDetail(Deal):
    """The "Edit Pipeline" dialog. Email, phone, social link and follow-up date are the linked contact's."""

    business: str
    business_id: UUID
    stage_name: str
    email: str | None
    phone: str | None
    consultant: Ref | None
    """A company member."""
    opened_at: dt.datetime
    university: Ref | None
    """The selected university."""
    first_university: Ref | None
    second_university: Ref | None
    third_university: Ref | None
    """The lead's priority universities."""
    status: m.LeadStatus | None
    """The lead's status (Qualified, Won, Lost...). None when the card's contact is not a lead."""
    intake: str | None = None
    lost_reason: str | None = None

    @classmethod
    def from_model(cls, d: m.Deal) -> DealDetail:  # type: ignore[override]
        base = Deal.from_model(d)
        return cls(
            **{f: getattr(base, f) for f in Deal.__struct_fields__},
            business=d.business.name,
            business_id=d.business_id,
            stage_name=d.stage.name,
            email=d.contact.email if d.contact else None,
            phone=d.contact.phone if d.contact else None,
            consultant=Ref(id=d.consultant.id, name=d.consultant.name) if d.consultant else None,
            opened_at=d.opened_at,
            university=Ref(id=d.university.id, name=d.university.name) if d.university else None,
            **(priority_universities(d.contact) if d.contact else dict.fromkeys(PRIORITY_UNIVERSITIES)),
            status=d.contact.lead_status if d.contact and d.contact.kind == m.ContactKind.LEAD else None,
            intake=d.intake,
            lost_reason=d.lost_reason,
        )


class DealCreate(CamelizedBaseStruct):
    """A card in a stage. Without `contactId`, a new Lead contact is created from name/email/phone/social link."""

    name: Name
    contact_id: UUID | None = None
    email: Email | None = None
    phone: Phone | None = None
    amount: Amount | None = None
    tags: list[Tag] = msgspec.field(default_factory=list)
    rating: Rating = 0
    date: dt.date | None = None
    follow_up_date: dt.date | None = None
    scheduled: bool = False
    owner: Owner | None = None
    """Defaults to the signed-in user."""
    social_media_link: SocialLink | None = None
    consultant_id: UUID | None = None
    """A company member's user id."""
    university_id: UUID | None = None
    first_university_id: UUID | None = None
    second_university_id: UUID | None = None
    third_university_id: UUID | None = None


class DealUpdate(CamelizedBaseStruct, omit_defaults=True):
    """Also used to move a card: send `stageId` and/or `position` (the index in the stage, without this deal)."""

    name: Name | msgspec.UnsetType = msgspec.UNSET
    stage_id: UUID | msgspec.UnsetType = msgspec.UNSET
    position: Annotated[int, msgspec.Meta(ge=0)] | msgspec.UnsetType = msgspec.UNSET
    amount: Amount | None | msgspec.UnsetType = msgspec.UNSET
    tags: list[Tag] | msgspec.UnsetType = msgspec.UNSET
    rating: Rating | msgspec.UnsetType = msgspec.UNSET
    date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    scheduled: bool | msgspec.UnsetType = msgspec.UNSET
    owner: Owner | None | msgspec.UnsetType = msgspec.UNSET
    contact: Name | msgspec.UnsetType = msgspec.UNSET
    """Renames the deal and its linked contact."""
    email: Email | None | msgspec.UnsetType = msgspec.UNSET
    phone: Phone | None | msgspec.UnsetType = msgspec.UNSET
    social_media_link: SocialLink | None | msgspec.UnsetType = msgspec.UNSET
    follow_up_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    follow_up_done: bool | msgspec.UnsetType = msgspec.UNSET
    """The follow-up is done: clears the date and logs it as "Done" (not "empty")."""
    consultant_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    opened_at: dt.datetime | msgspec.UnsetType = msgspec.UNSET
    intake: Annotated[str, msgspec.Meta(max_length=100)] | None | msgspec.UnsetType = msgspec.UNSET
    lost_reason: Annotated[str, msgspec.Meta(max_length=300)] | None | msgspec.UnsetType = msgspec.UNSET
    university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    first_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    second_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    third_university_id: UUID | None | msgspec.UnsetType = msgspec.UNSET
    """The lead's priority universities (saved on the lead)."""
    status: m.LeadStatus | msgspec.UnsetType = msgspec.UNSET
    """"Mark Won" / "Mark Lost" (the lead follows), or Qualified to reopen. Won moves the card to the Won stage."""


# ---------- Deal timeline ----------
class DealMessage(CamelizedBaseStruct):
    id: UUID
    kind: m.DealMessageKind
    author: UserSummary | None
    recipient: str | None
    subject: str | None
    body: str
    stage_name: str | None
    created_at: dt.datetime

    @classmethod
    def from_model(cls, msg: m.DealMessage) -> DealMessage:
        return cls(
            id=msg.id,
            kind=msg.kind,
            author=UserSummary.from_user(msg.author) if msg.author else None,
            recipient=msg.recipient,
            subject=msg.subject,
            body=msg.body,
            stage_name=msg.stage_name,
            created_at=msg.created_at,
        )


class DealMessageCreate(CamelizedBaseStruct):
    """ "Send Message" (kind=message: emailed To/Subject) or "Long Note" (kind=note)."""

    body: Annotated[str, msgspec.Meta(min_length=1, max_length=10000)]
    kind: m.DealMessageKind = m.DealMessageKind.MESSAGE
    to: Email | None = None
    """Defaults to the contact's email."""
    subject: Annotated[str, msgspec.Meta(max_length=200)] | None = None


class DealActivity(CamelizedBaseStruct):
    id: UUID
    kind: m.ActivityKind
    summary: str
    due_date: dt.date | None
    assigned_to: UserSummary | None
    done: bool
    created_at: dt.datetime

    @classmethod
    def from_model(cls, a: m.DealActivity) -> DealActivity:
        return cls(
            id=a.id,
            kind=a.kind,
            summary=a.summary,
            due_date=a.due_date,
            assigned_to=UserSummary.from_user(a.assigned_to) if a.assigned_to else None,
            done=a.done_at is not None,
            created_at=a.created_at,
        )


Summary = Annotated[str, msgspec.Meta(min_length=1, max_length=200)]


class DealActivityCreate(CamelizedBaseStruct):
    kind: m.ActivityKind = m.ActivityKind.TODO
    summary: Summary | None = None
    """Defaults to the activity type ("To Do", "Call"...)."""
    due_date: dt.date | None = None
    assigned_to: Owner | None = None
    """User id or full name. Defaults to the signed-in user."""


class DealActivityUpdate(CamelizedBaseStruct, omit_defaults=True):
    kind: m.ActivityKind | msgspec.UnsetType = msgspec.UNSET
    summary: Summary | msgspec.UnsetType = msgspec.UNSET
    due_date: dt.date | None | msgspec.UnsetType = msgspec.UNSET
    assigned_to: Owner | None | msgspec.UnsetType = msgspec.UNSET
    done: bool | msgspec.UnsetType = msgspec.UNSET


class DealChange(CamelizedBaseStruct):
    """One system-written entry of a card's change history ("Stage changed from New to Contacted")."""

    id: UUID
    action: str
    """"create" or "update"."""
    field: str | None
    label: str
    """What changed, e.g. "Stage" or "Follow-up date"."""
    old_value: str | None
    new_value: str | None
    author: UserSummary | None
    created_at: dt.datetime

    @classmethod
    def from_model(cls, log: m.ActivityLog, author: m.User | None) -> DealChange:
        data = log.data or {}
        return cls(
            id=log.id,
            action=log.action,
            field=data.get("field"),
            label=data.get("label") or log.title,
            old_value=data.get("from"),
            new_value=data.get("to"),
            author=UserSummary.from_user(author) if author else None,
            created_at=log.created_at,
        )


# ---------- Follow-up tab ----------
class FollowUp(CamelizedBaseStruct):
    """A pipeline card's follow-up date, or one of its open planned activities, with its due date.

    Not a separate record: `id` is the deal's. `kind` is "follow-up" or "activity" (then `activity` is set).
    """

    kind: str
    id: UUID
    name: str
    stage_id: UUID
    stage_name: str
    stage_color: str
    due_date: dt.date
    follow_up_date: dt.date | None
    email: str | None
    phone: str | None
    social_media_link: str | None
    owner: UserSummary | None
    consultant: Ref | None
    activity: DealActivity | None = None

    @classmethod
    def from_model(cls, d: m.Deal, activity: m.DealActivity | None = None) -> FollowUp:
        contact = d.contact
        follow_up_date = contact.follow_up_date if contact else None
        return cls(
            kind="activity" if activity else "follow-up",
            id=d.id,
            name=d.name,
            stage_id=d.stage_id,
            stage_name=d.stage.name,
            stage_color=d.stage.color,
            due_date=activity.due_date if activity else follow_up_date,  # type: ignore[arg-type]
            follow_up_date=follow_up_date,
            email=contact.email if contact else None,
            phone=contact.phone if contact else None,
            social_media_link=contact.social_media_link if contact else None,
            owner=UserSummary.from_user(d.owner, d.business_id) if d.owner else None,
            consultant=Ref(id=d.consultant.id, name=d.consultant.name) if d.consultant else None,
            activity=DealActivity.from_model(activity) if activity else None,
        )


class FollowUps(CamelizedBaseStruct):
    today: dt.date
    """Today in the company's timezone."""
    timezone: str
    overdue: list[FollowUp]
    """Due before today and not done."""
    due_today: list[FollowUp]
    upcoming: list[FollowUp]


# ---------- CRM people ----------
class CrmPerson(UserSummary):
    """A company member in the CRM pickers."""

    consultant: bool = False
    """Can be a lead's Assigned Owner / a card's "Consultant By"."""
    can_sign_in: bool = True
    """False for sales people and consultants added by name only (CRM), until they get a real account."""


class SalespersonCreate(CamelizedBaseStruct):
    """ "New sales person": just a name. They join the company (Marketing role) without sign-in."""

    name: Name


# ---------- Leads list filters ----------
class FacetValue(CamelizedBaseStruct):
    value: str
    """An id, a status, a Campaign ID, a follow-up bucket, or "none"."""
    label: str
    count: int


class LeadFacets(CamelizedBaseStruct):
    """The values offered by the Leads table's column filters, with how many leads have each."""

    status: list[FacetValue]
    salesperson: list[FacetValue]
    campaign: list[FacetValue]
    follow_up: list[FacetValue]
    platform: list[FacetValue]


# ---------- Navbar search ----------
class SearchHit(CamelizedBaseStruct):
    """`kind` is "deal" (pipeline card), "lead" or "contact" (student). `dealId` opens the card."""

    kind: str
    id: UUID
    name: str
    detail: str | None
    """Email, phone or stage, whichever helps tell results apart."""
    deal_id: UUID | None = None


class SearchResults(CamelizedBaseStruct):
    query: str
    hits: list[SearchHit]


# ---------- Pipeline chart and saved searches ----------
class StatGroup(CamelizedBaseStruct):
    key: str
    """An id, `none`, or a date bucket such as `2026-11`."""
    label: str


class StatSeries(StatGroup):
    values: list[float]
    """One value per group, in the order of `groups`."""


class DealStats(CamelizedBaseStruct):
    """Totals for the pipeline chart, over the same filters as the board."""

    measure: str
    group_by: list[str]
    groups: list[StatGroup]
    series: list[StatSeries]
    """One series without a second grouping (its label is empty)."""
    deals: int
    """Cards matching the filters."""


class SavedFilter(CamelizedBaseStruct):
    id: UUID
    page: str
    name: str
    query: str


class SavedFilterCreate(CamelizedBaseStruct):
    page: Annotated[str, msgspec.Meta(pattern=r"^[a-z-]{1,30}$")]
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=80)]
    query: Annotated[str, msgspec.Meta(max_length=2000)]
