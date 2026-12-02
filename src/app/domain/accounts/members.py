"""Company members added from CRM: a "New sales person" (name only) and Consultants tab records.

They are ordinary users with a membership, so they appear in pickers and get notifications. Without an
email they get a placeholder address and no password: they can't sign in until someone gives them a real
account in Settings → Users.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import func, select

from app.db import models as m
from app.lib.exceptions import ApplicationClientError

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

NO_LOGIN_DOMAIN = "no-login.invalid"
"""Placeholder emails end with this (".invalid" is reserved, so it can never reach a real mailbox)."""


def placeholder_email(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}@{NO_LOGIN_DOMAIN}"


def has_placeholder_email(user: m.User) -> bool:
    return user.email.lower().endswith(f"@{NO_LOGIN_DOMAIN}")


async def company_role(session: AsyncSession, business_id: object, name: str) -> m.Role:
    role = await session.scalar(
        select(m.Role).where(m.Role.business_id == business_id, func.lower(m.Role.name) == name.lower())
    )
    if role is None:
        raise ApplicationClientError(f"This company has no '{name}' role. Add it in Settings → Roles first.")
    return role


async def add_member(
    session: AsyncSession,
    company: m.Business,
    *,
    name: str,
    role_name: str,
    email: str | None = None,
    phone: str | None = None,
    prefix: str = "member",
) -> m.User:
    """The account with `email` (joining the company if it isn't a member yet), or a new member without sign-in.

    An existing member keeps their role.
    """
    user = await session.scalar(select(m.User).where(m.User.email == email)) if email else None
    if user is None:
        role = await company_role(session, company.id, role_name)
        user = m.User(
            email=email or placeholder_email(prefix),
            name=name,
            hashed_password=None,
            phones=[phone] if phone else [],
            default_business_id=company.id,
        )
        user.memberships = [m.Membership(business_id=company.id, role_id=role.id)]
        session.add(user)
    elif user.membership(company.id) is None:
        role = await company_role(session, company.id, role_name)
        user.memberships.append(m.Membership(business_id=company.id, role_id=role.id))
    await session.flush()
    return user
