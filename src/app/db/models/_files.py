from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from advanced_alchemy.base import UUIDv7AuditBase
from advanced_alchemy.types import DateTimeUTC
from sqlalchemy import BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.models._base import BusinessScopedMixin

if TYPE_CHECKING:
    from app.db.models._accounts import User


class StoredFile(BusinessScopedMixin, UUIDv7AuditBase):
    """An uploaded file, attached to one record (a CRM contact, a project card…).

    The bytes live in the object store under `key`; this row is what decides who may see them.
    `entity_type` names the record kind (see `app.domain.files.targets`); there is no foreign key,
    so files of deleted records are cleaned up by `app storage sweep`.
    """

    __tablename__ = "stored_file"
    __table_args__ = (Index("ix_stored_file_entity", "entity_type", "entity_id"),)

    entity_type: Mapped[str] = mapped_column(String(30))
    entity_id: Mapped[UUID]
    key: Mapped[str] = mapped_column(String(300), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(150))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTimeUTC(timezone=True), default=None)
    """Set once the upload has arrived in the store. Until then the file is not listed."""
    uploaded_by: Mapped[UUID | None] = mapped_column(ForeignKey("user_account.id", ondelete="SET NULL"), default=None)
    uploader: Mapped[User | None] = relationship(lazy="joined")
