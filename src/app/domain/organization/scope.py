"""Company scoping and list parameters shared by every module.

The app works in one company, PURE Education (`MAIN_COMPANY`): every module, role and member belongs to
it. The other `business` rows (Anime House, GPM, …) are projects: only the Projects module uses them,
and the frontend sends the project picked there in the `X-Project` header.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any
from uuid import UUID

from advanced_alchemy.filters import LimitOffset, OrderBy
from litestar.di import NamedDependency
from litestar.exceptions import NotFoundException, PermissionDeniedException
from litestar.params import FromQuery, QueryParameter
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models as m
from app.lib.exceptions import ApplicationClientError

if TYPE_CHECKING:
    from advanced_alchemy.service import SQLAlchemyAsyncRepositoryService
    from litestar import Request
    from sqlalchemy import ColumnElement
    from sqlalchemy.orm import InstrumentedAttribute

COMPANY_HEADER = "x-company"
"""Former navbar switcher header. Ignored now: every request works in the main company."""
PROJECT_HEADER = "x-project"
"""Project (`business` row) id chosen in the Projects dropdown."""


def main_company_slug() -> str:
    from app.lib.settings import get_settings

    return get_settings().app.MAIN_COMPANY.strip().lower()


@dataclass
class ListQuery:
    """`ListParams` sent by the frontend's tables."""

    page: int
    page_size: int
    search: str | None
    status: str | None

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.page_size


def provide_list_query(
    page: Annotated[int, QueryParameter(ge=1)] = 1,
    page_size: Annotated[int, QueryParameter(name="pageSize", ge=1, le=100)] = 10,
    search: Annotated[str | None, QueryParameter(max_length=100)] = None,
    status: FromQuery[str | None] = None,
) -> ListQuery:
    return ListQuery(page=page, page_size=page_size, search=(search or "").strip() or None, status=status or None)


def member_company(user: m.User, ref: str | None = None) -> m.Business | None:  # noqa: ARG001
    """The main company when the user belongs to it. `ref` (the old switcher header) is ignored."""
    slug = main_company_slug()
    return next((b for b in user.businesses if b.slug == slug), None)


async def find_company(db_session: AsyncSession, user: m.User, ref: str | None = None) -> m.Business:  # noqa: ARG001
    """The main company, checking the user belongs to it (super admins always reach it)."""
    company = member_company(user)
    if company is not None:
        return company
    if user.is_superuser:
        statement = select(m.Business).where(m.Business.slug == main_company_slug())
        if (found := (await db_session.execute(statement)).scalar_one_or_none()) is not None:
            return found
    raise PermissionDeniedException(
        detail="You are not a member of PURE Education yet. Ask an administrator to add you."
    )


async def find_project(db_session: AsyncSession, company: m.Business, ref: str | None) -> m.Business:
    """The project picked in the Projects dropdown (any `business` row), else the main company itself."""
    if not ref or not ref.strip():
        return company
    try:
        condition: ColumnElement[bool] = m.Business.id == UUID(ref.strip())
    except ValueError:
        condition = or_(func.lower(m.Business.name) == ref.strip().lower(), m.Business.slug == ref.strip().lower())
    project = (await db_session.execute(select(m.Business).where(condition))).scalar_one_or_none()
    if project is None:
        raise NotFoundException(detail=f"Project '{ref}' not found")
    return project


async def provide_company(request: Request[m.User, Any, Any], db_session: NamedDependency[AsyncSession]) -> m.Business:
    """The company of this request (`company` dependency)."""
    return await find_company(db_session, request.user)


async def provide_project(
    request: Request[m.User, Any, Any], db_session: NamedDependency[AsyncSession], company: NamedDependency[m.Business]
) -> m.Business:
    """The project of this request (`project` dependency), from the `X-Project` header."""
    return await find_project(db_session, company, request.headers.get(PROJECT_HEADER))


async def resolve_user(db_session: AsyncSession, ref: str, business_id: UUID) -> m.User:
    """Find an active member of the company by id or name (case-insensitive).

    Used for "Assigned Owner", which the forms send as a name.
    """
    try:
        condition: ColumnElement[bool] = m.User.id == UUID(ref)
    except ValueError:
        condition = func.lower(m.User.name) == ref.strip().lower()
    candidates = (await db_session.execute(select(m.User).where(condition))).scalars().unique()
    for user in candidates:
        if user.is_active and (user.is_superuser or user.membership(business_id)):
            return user
    raise ApplicationClientError(f"No active member named '{ref}' in this company")


async def company_members(db_session: AsyncSession, business_id: UUID) -> list[m.User]:
    """Active members of a company, by name."""
    statement = (
        select(m.User)
        .join(m.Membership, m.Membership.user_id == m.User.id)
        .where(m.Membership.business_id == business_id, m.User.status == m.RecordStatus.ACTIVE)
        .order_by(m.User.name)
    )
    return list((await db_session.execute(statement)).scalars().unique())


async def list_scoped[ModelT: Any](
    service: SQLAlchemyAsyncRepositoryService[ModelT],
    company: m.Business,
    query: ListQuery,
    *,
    search: list[InstrumentedAttribute[Any]],
    status_enum: type[StrEnum] | None = None,
    status_column: InstrumentedAttribute[Any] | None = None,
    where: list[Any] | None = None,
) -> tuple[list[ModelT], int]:
    """One page of the company's rows, newest first, with the table's search and filters.

    `where` adds fixed conditions (e.g. only leads); `status_column` defaults to the model's `status`.
    """
    model = service.repository.model_type
    filters: list[Any] = [model.business_id == company.id, *(where or [])]
    if query.status and status_enum is not None:
        try:
            filters.append((status_column if status_column is not None else model.status) == status_enum(query.status))
        except ValueError:
            allowed = ", ".join(s.value for s in status_enum)
            raise ApplicationClientError(f"Unknown status '{query.status}'. Use one of: {allowed}") from None
    if query.search:
        escaped = query.search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        filters.append(or_(*(column.ilike(f"%{escaped}%", escape="\\") for column in search)))
    items, total = await service.get_many_and_count(
        *filters, LimitOffset(limit=query.page_size, offset=query.offset), OrderBy("created_at", "desc")
    )
    return list(items), total


async def get_scoped[ModelT: Any](
    service: SQLAlchemyAsyncRepositoryService[ModelT], company: m.Business, item_id: UUID, *where: Any
) -> ModelT:
    """Fetch a row by id. Rows of other companies (or not matching `where`) look missing rather than forbidden."""
    model = service.repository.model_type
    item = await service.get_one_or_none(model.id == item_id, *where)
    if item is None or item.business_id != company.id:
        raise NotFoundException(detail=f"{model.__name__} not found")
    return item
