from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from advanced_alchemy.base import UUIDv7AuditBase
from advanced_alchemy.types import DateTimeUTC
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, CITEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.models._base import BusinessScopedMixin, Money
from app.db.models._enums import (
    ActivityKind,
    ContactKind,
    ContactStatus,
    DealMessageKind,
    LeadStatus,
    RecordStatus,
    pg_enum,
)

if TYPE_CHECKING:
    from app.db.models._accounts import User


class Contact(BusinessScopedMixin, UUIDv7AuditBase):
    """Students (Contact List) and leads (Leads tab). Also the customer on quotations, orders and invoices."""

    __tablename__ = "contact"
    __table_args__ = (
        Index("ix_contact_business_status", "business_id", "status"),
        Index("ix_contact_business_kind", "business_id", "kind"),
        Index("ix_contact_name_trgm", "name", postgresql_using="gin", postgresql_ops={"name": "gin_trgm_ops"}),
    )

    owner_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    name: Mapped[str] = mapped_column(String(200))
    company_name: Mapped[str | None] = mapped_column(String(200), default=None)
    email: Mapped[str | None] = mapped_column(CITEXT, default=None)
    phone: Mapped[str | None] = mapped_column(String(50), default=None)
    social_media_link: Mapped[str | None] = mapped_column(String(300), default=None)
    """Leads and pipeline cards show this in place of the company (kept in `company_name` for old records)."""
    customer_type: Mapped[str | None] = mapped_column(String(50), default=None)
    follow_up_date: Mapped[date | None] = mapped_column(Date, default=None)
    """Shared by the lead and its pipeline card; the Follow-up tab reads it from here."""
    notes: Mapped[str | None] = mapped_column(Text, default=None)
    status: Mapped[ContactStatus] = mapped_column(
        pg_enum(ContactStatus, "contact_status"),
        default=ContactStatus.ACTIVE,
        server_default=ContactStatus.ACTIVE.value,
    )
    """Student status (Contact List)."""
    kind: Mapped[ContactKind] = mapped_column(
        pg_enum(ContactKind, "contact_kind"), default=ContactKind.STUDENT, server_default=ContactKind.STUDENT.value
    )
    lead_status: Mapped[LeadStatus | None] = mapped_column(pg_enum(LeadStatus, "lead_status"), default=None)
    """Leads only. Qualified once converted to an opportunity, then Won / Lost from the pipeline."""
    salesperson_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    """Leads: the sales person, which becomes (and stays in sync with) the card's "Saleperson"."""
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(50)), default=list, server_default="{}")
    """Leads: tags, shared with the pipeline card."""
    first_university_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("university.id", ondelete="SET NULL"), default=None
    )
    second_university_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("university.id", ondelete="SET NULL"), default=None
    )
    third_university_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("university.id", ondelete="SET NULL"), default=None
    )
    """The student's 1st, 2nd and 3rd priority universities, shared by the lead and its pipeline card.
    The card's own `university` is the one finally selected."""
    # Student details ("extra data"), shared by the Contact List and the pipeline card. `notes` is "Other notes".
    date_of_birth: Mapped[date | None] = mapped_column(Date, default=None)
    gender: Mapped[str | None] = mapped_column(String(20), default=None)
    nationality: Mapped[str | None] = mapped_column(String(100), default=None)
    passport_no: Mapped[str | None] = mapped_column(String(50), default=None)
    address: Mapped[str | None] = mapped_column(Text, default=None)
    education: Mapped[str | None] = mapped_column(String(200), default=None)
    """Current education or school."""

    owner: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[owner_id])
    salesperson: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[salesperson_id])
    first_university: Mapped[University | None] = relationship(lazy="joined", foreign_keys=[first_university_id])
    second_university: Mapped[University | None] = relationship(lazy="joined", foreign_keys=[second_university_id])
    third_university: Mapped[University | None] = relationship(lazy="joined", foreign_keys=[third_university_id])


class ContactPerson(UUIDv7AuditBase):
    """A parent, guardian or emergency contact of a student (contact), listed in `position` order."""

    __tablename__ = "contact_person"

    contact_id: Mapped[UUID] = mapped_column(ForeignKey("contact.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    relation: Mapped[str] = mapped_column(String(30))
    """Father, Mother, Guardian, Sibling, Spouse or Other."""
    phone: Mapped[str | None] = mapped_column(String(50), default=None)
    email: Mapped[str | None] = mapped_column(CITEXT, default=None)
    is_emergency: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    """Call this person in an emergency."""
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class PipelineStage(BusinessScopedMixin, UUIDv7AuditBase):
    __tablename__ = "pipeline_stage"

    name: Mapped[str] = mapped_column(String(100))
    color: Mapped[str] = mapped_column(String(20), default="#737373")
    position: Mapped[int] = mapped_column(Integer, default=0)


class Deal(BusinessScopedMixin, UUIDv7AuditBase):
    """A card on the CRM pipeline kanban."""

    __tablename__ = "deal"
    __table_args__ = (
        CheckConstraint("rating BETWEEN 0 AND 5", name="rating_range"),
        CheckConstraint("amount IS NULL OR amount >= 0", name="amount_positive"),
        Index("ix_deal_stage_position", "stage_id", "position"),
    )

    stage_id: Mapped[UUID] = mapped_column(ForeignKey("pipeline_stage.id", ondelete="RESTRICT"))
    contact_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("contact.id", ondelete="SET NULL"), index=True, default=None
    )
    owner_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    name: Mapped[str] = mapped_column(String(200))
    amount: Mapped[Decimal | None] = mapped_column(Money, default=None)
    tags: Mapped[list[str]] = mapped_column(ARRAY(String(50)), default=list, server_default="{}")
    rating: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")
    expected_date: Mapped[date | None] = mapped_column(Date, default=None)
    scheduled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    position: Mapped[int] = mapped_column(Integer, default=0)
    intake: Mapped[str | None] = mapped_column(String(100), default=None)
    """The study intake the student aims for, e.g. "Jan 2027"."""
    lost_reason: Mapped[str | None] = mapped_column(String(300), default=None)
    consultant_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    """"Consultant By": a member of the company (not a Consultants tab record)."""
    university_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("university.id", ondelete="SET NULL"), index=True, default=None
    )
    opened_at: Mapped[datetime] = mapped_column(
        DateTimeUTC(timezone=True), default=func.now(), server_default=func.now()
    )
    """"Created On": when the opportunity started. Editable, unlike created_at."""

    contact: Mapped[Contact | None] = relationship(lazy="joined")
    owner: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[owner_id])
    """The "Saleperson"."""
    consultant: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[consultant_id])
    stage: Mapped[PipelineStage] = relationship(lazy="joined", innerjoin=True)
    university: Mapped[University | None] = relationship(lazy="joined")
    """The one university picked for this lead (pipeline detail → University)."""


class DealMessage(UUIDv7AuditBase):
    """A message sent to the contact, or an internal note, on a deal's timeline."""

    __tablename__ = "deal_message"
    __table_args__ = (Index("ix_deal_message_deal_created", "deal_id", "created_at"),)

    deal_id: Mapped[UUID] = mapped_column(ForeignKey("deal.id", ondelete="CASCADE"))
    author_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    kind: Mapped[DealMessageKind] = mapped_column(pg_enum(DealMessageKind, "deal_message_kind"))
    recipient: Mapped[str | None] = mapped_column(String(254), default=None)
    """The "To:" line of a sent message."""
    subject: Mapped[str | None] = mapped_column(String(200), default=None)
    body: Mapped[str] = mapped_column(Text)
    stage_name: Mapped[str | None] = mapped_column(String(100), default=None)
    """Stage the deal was in when this was written ("› Consultation (Stage)")."""

    author: Mapped[User | None] = relationship(lazy="joined")


class DealActivity(UUIDv7AuditBase):
    """A planned follow-up (to-do, call, meeting...) on a deal."""

    __tablename__ = "deal_activity"
    __table_args__ = (Index("ix_deal_activity_deal_due", "deal_id", "due_date"),)

    deal_id: Mapped[UUID] = mapped_column(ForeignKey("deal.id", ondelete="CASCADE"))
    kind: Mapped[ActivityKind] = mapped_column(pg_enum(ActivityKind, "activity_kind"))
    summary: Mapped[str] = mapped_column(String(200))
    due_date: Mapped[date | None] = mapped_column(Date, default=None)
    assigned_to_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    created_by_id: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    done_at: Mapped[datetime | None] = mapped_column(DateTimeUTC(timezone=True), default=None)

    assigned_to: Mapped[User | None] = relationship(lazy="joined", foreign_keys=[assigned_to_id])


class University(BusinessScopedMixin, UUIDv7AuditBase):
    __tablename__ = "university"
    __table_args__ = (Index("ix_university_business_status", "business_id", "status"),)

    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str | None] = mapped_column(String(100), default=None)
    email: Mapped[str | None] = mapped_column(CITEXT, default=None)
    phone: Mapped[str | None] = mapped_column(String(50), default=None)
    website: Mapped[str | None] = mapped_column(String(300), default=None)
    status: Mapped[RecordStatus] = mapped_column(
        pg_enum(RecordStatus, "record_status"), default=RecordStatus.ACTIVE, server_default=RecordStatus.ACTIVE.value
    )


class Consultant(BusinessScopedMixin, UUIDv7AuditBase):
    __tablename__ = "consultant"
    __table_args__ = (Index("ix_consultant_business_status", "business_id", "status"),)

    name: Mapped[str] = mapped_column(String(200))
    country: Mapped[str | None] = mapped_column(String(100), default=None)
    email: Mapped[str | None] = mapped_column(CITEXT, default=None)
    company_name: Mapped[str | None] = mapped_column(String(200), default=None)
    phone: Mapped[str | None] = mapped_column(String(50), default=None)
    status: Mapped[RecordStatus] = mapped_column(
        pg_enum(RecordStatus, "record_status"), default=RecordStatus.ACTIVE, server_default=RecordStatus.ACTIVE.value
    )
    user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("user_account.id", ondelete="SET NULL"), index=True, default=None
    )
    """The company member this consultant is, so they can be a lead's Assigned Owner / a card's "Consultant By"
    and get notifications. Created with the record (a member without sign-in unless the email is an account's)."""

    user: Mapped[User | None] = relationship(lazy="joined")


class SavedFilter(BusinessScopedMixin, UUIDv7AuditBase):
    """A user's saved search ("Favorites") on a list page, e.g. the pipeline. Private to that user."""

    __tablename__ = "saved_filter"
    __table_args__ = (UniqueConstraint("user_id", "business_id", "page", "name", name="uq_saved_filter_name"),)

    user_id: Mapped[UUID] = mapped_column(ForeignKey("user_account.id", ondelete="CASCADE"), index=True)
    page: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(80))
    query: Mapped[str] = mapped_column(String(2000))
    """The page's URL query string (filters, grouping, view), applied as is."""
