"""Change history of pipeline cards (the "Log Note" tab of "Edit Pipeline").

Every edit of a card, or of the lead behind it, writes one `activity_log` row per changed field.
Values are stored as display strings (dates as ISO) so old entries still read correctly after
the user, stage or university they name is renamed or deleted.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.db import models as m

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

ENTITY = "deal"

FIELDS = {
    "name": "Lead name",
    "email": "Email",
    "phone": "Phone",
    "social_media_link": "Social media link",
    "follow_up_date": "Follow-up date",
    "expected_date": "Expected closing",
    "stage": "Stage",
    "status": "Status",
    "owner": "Sales person",
    "consultant": "Consultant",
    "university": "Selected university",
    "first_university": "1st priority university",
    "second_university": "2nd priority university",
    "third_university": "3rd priority university",
    "tags": "Campaign ID",
    "rating": "Priority",
    "amount": "Amount",
    "opened_at": "Created on",
    "intake": "Intake",
    "lost_reason": "Lost reason",
}
"""Tracked fields and the label shown in the log. Card position (drag order) is not tracked."""

Snapshot = dict[str, str | None]


DONE = "Done"
"""Logged as a follow-up date's new value when the follow-up was marked done (the date is cleared)."""


def snapshot(deal: m.Deal) -> Snapshot:
    """The card's tracked fields as display strings."""
    contact = deal.contact
    return {
        "name": deal.name,
        "email": contact.email if contact else None,
        "phone": contact.phone if contact else None,
        "social_media_link": contact.social_media_link if contact else None,
        "follow_up_date": contact.follow_up_date.isoformat() if contact and contact.follow_up_date else None,
        "expected_date": deal.expected_date.isoformat() if deal.expected_date else None,
        "stage": deal.stage.name if deal.stage else None,
        "status": _lead_status(contact),
        "owner": deal.owner.name if deal.owner else None,
        "consultant": deal.consultant.name if deal.consultant else None,
        "university": deal.university.name if deal.university else None,
        **{
            f: u.name if contact and (u := getattr(contact, f)) is not None else None
            for f in ("first_university", "second_university", "third_university")
        },
        "tags": ", ".join(deal.tags or []) or None,
        "rating": str(deal.rating) if deal.rating else None,
        "amount": f"{deal.amount:f}".rstrip("0").rstrip(".") if deal.amount is not None else None,
        # Minutes: the form edits "Created On" to the minute.
        "opened_at": deal.opened_at.replace(second=0, microsecond=0).isoformat() if deal.opened_at else None,
        "intake": deal.intake,
        "lost_reason": deal.lost_reason,
    }


def _lead_status(contact: m.Contact | None) -> str | None:
    if contact is None or contact.kind != m.ContactKind.LEAD or contact.lead_status is None:
        return None
    return contact.lead_status.value


def record_changes(
    session: AsyncSession, deal: m.Deal, actor: m.User, before: Snapshot, after: Snapshot
) -> list[m.ActivityLog]:
    """Add one log row per field whose value differs."""
    rows = [
        m.ActivityLog(
            business_id=deal.business_id,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=deal.id,
            action="update",
            title=f"{FIELDS[field]} changed",
            data={"field": field, "label": FIELDS[field], "from": before.get(field), "to": after.get(field)},
        )
        for field in FIELDS
        if field in after and before.get(field) != after.get(field)
    ]
    session.add_all(rows)
    return rows


def record_created(session: AsyncSession, deal: m.Deal, actor: m.User, label: str) -> None:
    """The card's first entry, e.g. "Added to New" or "Moved here from Leads"."""
    session.add(
        m.ActivityLog(
            business_id=deal.business_id,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=deal.id,
            action="create",
            title=label,
            data={"label": label, "to": deal.stage.name if deal.stage else None},
        )
    )


def record_activity(session: AsyncSession, deal: m.Deal, actor: m.User, label: str, detail: str) -> None:
    """A planned activity in the Log Note tab, e.g. "Call planned" / "Follow up · due 30 Nov · Aye Aye"."""
    session.add(
        m.ActivityLog(
            business_id=deal.business_id,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=deal.id,
            action="activity",
            title=label,
            data={"label": label, "to": detail},
        )
    )


def history_filter(deal_id: UUID) -> list[object]:
    return [m.ActivityLog.entity_type == ENTITY, m.ActivityLog.entity_id == deal_id]
