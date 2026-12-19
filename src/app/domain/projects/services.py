from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID  # noqa: TC003  (dataclass field)

from advanced_alchemy.extensions.litestar import repository, service
from advanced_alchemy.extensions.litestar.providers import create_service_provider
from litestar.exceptions import NotFoundException, PermissionDeniedException
from sqlalchemy import select

from app.db import models as m

ADMIN_ROLE = "Admin"


class BoardService(service.SQLAlchemyAsyncRepositoryService[m.Board]):
    class Repo(repository.SQLAlchemyAsyncRepository[m.Board]):
        model_type = m.Board

    repository_type = Repo


class TaskService(service.SQLAlchemyAsyncRepositoryService[m.Task]):
    class Repo(repository.SQLAlchemyAsyncRepository[m.Task]):
        model_type = m.Task

    repository_type = Repo


provide_board_service = create_service_provider(BoardService)
provide_task_service = create_service_provider(TaskService)


@dataclass
class BoardAccess:
    """What the signed-in user may do on one board."""

    board: m.Board
    member: m.BoardMember | None
    can_edit: bool
    can_manage: bool
    company_id: UUID
    """The main company, whose roles and members decide access (the board's project may differ)."""


def sees_every_board(user: m.User, company_id: UUID) -> bool:
    """Superusers and the company's Super Admin and Admin roles, who share boards with everyone else."""
    role = user.role_in(company_id)
    return user.is_superuser or (role is not None and (role.is_system or role.name == ADMIN_ROLE))


def access_for(user: m.User, board: m.Board, member: m.BoardMember | None, company_id: UUID) -> BoardAccess | None:
    """None when the board is invisible to the user.

    Boards belong to a project (`board.business_id`), but people and roles all belong to the main company
    (`company_id`), so membership and permissions are checked there.

    - Super Admins and Admins (`sees_every_board`) see and manage every board.
    - Everyone else sees a board only once it is shared with them (they are a member).
    - Editing needs the Projects "update" permission and Admin/Member access on the board (or being its creator).
    - Managing (share, member access, delete) needs Admin access on the board or being its creator.
    """
    if user.is_superuser:
        return BoardAccess(board, member, can_edit=True, can_manage=True, company_id=company_id)
    if sees_every_board(user, company_id):
        can_update = user.has_permission(m.AppModule.PROJECTS, m.PermissionAction.UPDATE, company_id)
        return BoardAccess(board, member, can_edit=can_update, can_manage=True, company_id=company_id)
    if member is None or not user.membership(company_id):
        return None
    is_creator = board.created_by == user.id
    is_admin = member is not None and member.access == m.BoardAccess.ADMIN
    can_write = is_creator or (member is not None and member.access != m.BoardAccess.VIEWER)
    return BoardAccess(
        board,
        member,
        can_edit=can_write and user.has_permission(m.AppModule.PROJECTS, m.PermissionAction.UPDATE, company_id),
        can_manage=is_creator or is_admin,
        company_id=company_id,
    )


async def load_access(boards: BoardService, user: m.User, board_id: UUID, company: m.Business) -> BoardAccess:
    """Board plus the user's rights on it, in any project. Invisible boards look missing."""
    session = boards.repository.session
    board = await session.get(m.Board, board_id)
    member = None
    if board is not None:
        member = await session.scalar(
            select(m.BoardMember).where(m.BoardMember.board_id == board.id, m.BoardMember.user_id == user.id)
        )
    access = access_for(user, board, member, company.id) if board is not None else None
    if access is None:
        raise NotFoundException(detail="Board not found")
    return access


def require(allowed: bool, detail: str) -> None:
    if not allowed:
        raise PermissionDeniedException(detail=detail)
