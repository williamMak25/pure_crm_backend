from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal
from uuid import UUID

import msgspec

from app.db import models as m
from app.domain.accounts.schemas import UserSummary
from app.lib.schema import CamelizedBaseStruct
from app.lib.settings import get_settings

EntityType = Literal["contact", "task"]

FILE_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "heic": "image/heic",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xls": "application/vnd.ms-excel",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain",
    "csv": "text/csv",
    "zip": "application/zip",
}
"""Accepted uploads by extension. The stored type comes from here, never from the browser."""


class StoredFile(CamelizedBaseStruct):
    id: UUID
    name: str
    content_type: str
    size: int
    uploaded_at: dt.datetime | None
    uploaded_by: UserSummary | None
    download_url: str
    """API path that redirects to a short-lived link; usable as a plain <a href>."""

    @classmethod
    def from_model(cls, f: m.StoredFile) -> StoredFile:
        return cls(
            id=f.id,
            name=f.name,
            content_type=f.content_type,
            size=f.size_bytes,
            uploaded_at=f.uploaded_at,
            uploaded_by=UserSummary.from_user(f.uploader, f.business_id) if f.uploader else None,
            download_url=f"{get_settings().app.API_PREFIX}/files/{f.id}/download",
        )


class UploadStart(CamelizedBaseStruct):
    entity_type: EntityType
    entity_id: UUID
    name: Annotated[str, msgspec.Meta(min_length=1, max_length=255)]
    size: Annotated[int, msgspec.Meta(ge=1)]


class UploadTicket(CamelizedBaseStruct):
    """Send the file with `PUT uploadUrl` and exactly these headers, then call `complete`."""

    file: StoredFile
    upload_url: str
    headers: dict[str, str]
    expires_in: int
    """Seconds the upload link stays valid."""
