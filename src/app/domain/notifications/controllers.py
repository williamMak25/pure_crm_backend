"""The navbar bell: the signed-in user's notifications in the selected company."""

from __future__ import annotations

import datetime as dt
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from litestar import Controller, get, post
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException
from litestar.params import FromPath
from sqlalchemy import func, select, update

from app.db import models as m
from app.domain.accounts.schemas import UserSummary
from app.lib.schema import CamelizedBaseStruct

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

LIST_LIMIT = 30


class Notification(CamelizedBaseStruct):
    id: UUID
    kind: str
    title: str
    body: str | None
    link: str | None
    actor: UserSummary | None
    read: bool
    created_at: dt.datetime

    @classmethod
    def from_model(cls, n: m.Notification) -> Notification:
        return cls(
            id=n.id,
            kind=n.kind,
            title=n.title,
            body=n.body,
            link=n.link,
            actor=UserSummary.from_user(n.actor, n.business_id) if n.actor else None,
            read=n.read_at is not None,
            created_at=n.created_at,
        )


class NotificationList(CamelizedBaseStruct):
    items: list[Notification]
    """The latest ones, newest first."""
    unread: int


def notify(
    session: AsyncSession,
    *,
    business_id: UUID,
    user: m.User | None,
    actor: m.User,
    kind: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
) -> None:
    """Queue a notification for `user`. Nobody is notified about their own actions."""
    if user is None or user.id == actor.id:
        return
    session.add(
        m.Notification(
            business_id=business_id, user_id=user.id, actor_id=actor.id, kind=kind, title=title, body=body, link=link
        )
    )


class NotificationController(Controller):
    path = "/notifications"
    tags = ["Notifications"]

    @get(operation_id="ListNotifications")
    async def list_notifications(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> NotificationList:
        mine = (m.Notification.user_id == current_user.id, m.Notification.business_id == company.id)
        rows = (
            await db_session.scalars(
                select(m.Notification).where(*mine).order_by(m.Notification.created_at.desc()).limit(LIST_LIMIT)
            )
        ).unique()
        unread = await db_session.scalar(
            select(func.count()).select_from(m.Notification).where(*mine, m.Notification.read_at.is_(None))
        )
        return NotificationList(items=[Notification.from_model(n) for n in rows], unread=unread or 0)

    @post("/{notification_id:uuid}/read", operation_id="ReadNotification", status_code=204)
    async def mark_read(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        notification_id: FromPath[UUID],
    ) -> None:
        row = await db_session.get(m.Notification, notification_id)
        if row is None or row.user_id != current_user.id:
            raise NotFoundException(detail="Notification not found")
        row.read_at = row.read_at or datetime.now(UTC)

    @post("/read-all", operation_id="ReadAllNotifications", status_code=204)
    async def mark_all_read(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
    ) -> None:
        await db_session.execute(
            update(m.Notification)
            .where(
                m.Notification.user_id == current_user.id,
                m.Notification.business_id == company.id,
                m.Notification.read_at.is_(None),
            )
            .values(read_at=datetime.now(UTC))
        )
