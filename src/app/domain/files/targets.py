"""What files can be attached to, and who may see or change them.

Each target reuses its module's own rules, so a file is exactly as visible as the record it is on.
To let another module take uploads, add a check here (and its model, for the sweep).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from litestar.exceptions import NotFoundException, PermissionDeniedException

from app.db import models as m
from app.domain.projects.services import BoardService, load_access

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession


def _allow(user: m.User, module: m.AppModule, write: bool, company: m.Business) -> None:
    action = m.PermissionAction.UPDATE if write else m.PermissionAction.READ
    if not user.has_permission(module, action, company.id):
        raise PermissionDeniedException(detail="Your role can't do this")


async def _contact(session: AsyncSession, user: m.User, company: m.Business, entity_id: UUID, write: bool) -> None:
    """A lead or student, shared by its Leads row and its pipeline card. CRM read / update."""
    contact = await session.get(m.Contact, entity_id)
    if contact is None or contact.business_id != company.id:
        raise NotFoundException(detail="Record not found")
    _allow(user, m.AppModule.CRM, write, company)


async def _task(session: AsyncSession, user: m.User, company: m.Business, entity_id: UUID, write: bool) -> None:
    """A project card: whoever sees the board sees its files; board editors add and remove them."""
    task = await session.get(m.Task, entity_id)
    if task is None:
        raise NotFoundException(detail="Card not found")
    access = await load_access(BoardService(session=session), user, task.board_id, company)
    _allow(user, m.AppModule.PROJECTS, False, company)
    if write and not access.can_edit:
        raise PermissionDeniedException(detail="You can only view this board")


@dataclass(frozen=True)
class Target:
    model: type[Any]
    check: Callable[[AsyncSession, m.User, m.Business, UUID, bool], Awaitable[None]]


TARGETS: dict[str, Target] = {
    "contact": Target(m.Contact, _contact),
    "task": Target(m.Task, _task),
}
