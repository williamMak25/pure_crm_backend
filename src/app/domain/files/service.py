"""Starting, finishing and cleaning up uploads."""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from litestar.exceptions import NotFoundException, PermissionDeniedException
from sqlalchemy import delete, exists, select

from app.db import models as m
from app.domain.files.schemas import FILE_TYPES
from app.domain.files.targets import TARGETS
from app.lib.exceptions import ApplicationClientError
from app.lib.settings import get_settings
from app.lib.storage import get_storage

if TYPE_CHECKING:
    from uuid import UUID

    from sqlalchemy.ext.asyncio import AsyncSession

UNFINISHED_AFTER = timedelta(days=1)
"""Uploads not completed within a day are dropped by the sweep."""
ORPHAN_AFTER = timedelta(hours=1)
"""Objects with no row are only deleted once this old, so uploads in flight are never touched."""


def content_type_for(name: str) -> str:
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension not in FILE_TYPES:
        allowed = ", ".join(sorted({e.upper() for e in FILE_TYPES}))
        raise ApplicationClientError(f"This file type can't be uploaded. Allowed: {allowed}")
    return FILE_TYPES[extension]


def disposition(name: str) -> str:
    """Always download (never render in the app's origin), under the original name."""
    fallback = name.encode("ascii", "ignore").decode().replace('"', "") or "file"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{urllib.parse.quote(name)}"


def max_bytes() -> int:
    return get_settings().storage.MAX_UPLOAD_MB * 1024 * 1024


def new_key(company: m.Business, entity_type: str, entity_id: UUID) -> str:
    return f"{company.id}/{entity_type}/{entity_id}/{uuid4().hex}"


async def get_file(session: AsyncSession, user: m.User, file_id: UUID, write: bool) -> m.StoredFile:
    """The file, if the user may see (or, with `write`, change) the record it is on."""
    stored = await session.get(m.StoredFile, file_id)
    if stored is None:
        raise NotFoundException(detail="File not found")
    # Downloads are plain links (no company header), so the company comes from the file itself.
    company = await session.get(m.Business, stored.business_id)
    if company is None or not (user.is_superuser or user.membership(company.id)):
        raise NotFoundException(detail="File not found")
    await TARGETS[stored.entity_type].check(session, user, company, stored.entity_id, write)
    return stored


async def complete(session: AsyncSession, user: m.User, stored: m.StoredFile) -> m.StoredFile:
    if stored.uploaded_at is not None:
        return stored
    if stored.uploaded_by != user.id and not user.is_superuser:
        raise PermissionDeniedException(detail="Only the person uploading can finish this upload")
    storage = get_storage()
    size = await storage.size(stored.key)
    if size is None:
        raise ApplicationClientError("The file didn't reach the file store. Try uploading it again.")
    if size > max_bytes():
        await storage.delete([stored.key])
        await session.delete(stored)
        await session.flush()
        raise ApplicationClientError(f"Files can be up to {get_settings().storage.MAX_UPLOAD_MB} MB")
    stored.size_bytes = size
    stored.uploaded_at = datetime.now(UTC)
    await session.flush()
    return stored


async def sweep(session: AsyncSession) -> dict[str, int]:
    """Remove unfinished uploads, files of deleted records and objects no row points to."""
    now = datetime.now(UTC)
    unfinished = await session.execute(
        delete(m.StoredFile).where(m.StoredFile.uploaded_at.is_(None), m.StoredFile.created_at < now - UNFINISHED_AFTER)
    )
    detached = 0
    for entity_type, target in TARGETS.items():
        result = await session.execute(
            delete(m.StoredFile).where(
                m.StoredFile.entity_type == entity_type,
                ~exists().where(target.model.id == m.StoredFile.entity_id),
            )
        )
        detached += result.rowcount or 0
    await session.flush()

    storage = get_storage()
    known = set((await session.scalars(select(m.StoredFile.key))).all())
    orphans = [key async for key, modified in storage.objects() if key not in known and modified < now - ORPHAN_AFTER]
    for start in range(0, len(orphans), 500):
        await storage.delete(orphans[start : start + 500])
    return {"unfinished": unfinished.rowcount or 0, "detached": detached, "objects_deleted": len(orphans)}
