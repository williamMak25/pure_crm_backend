"""`/files`: attach files to records. Uploads go straight from the browser to the file store.

1. `POST /files` with the record and file name/size: checks the user may change that record and
   returns a signed upload link.
2. The browser `PUT`s the file to that link (with the returned headers).
3. `POST /files/{id}/complete`: checks the file arrived, then it is listed on the record.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from litestar import Controller, Response, delete, get, post
from litestar.background_tasks import BackgroundTask
from litestar.di import NamedDependency
from litestar.params import FromPath, JSONBody, QueryParameter
from litestar.response import Redirect
from litestar.status_codes import HTTP_204_NO_CONTENT
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import models as m
from app.domain.files import service
from app.domain.files.schemas import EntityType, StoredFile, UploadStart, UploadTicket
from app.domain.files.targets import TARGETS
from app.lib.exceptions import ApplicationClientError
from app.lib.storage import UPLOAD_LINK_LIFETIME, get_storage


class FileController(Controller):
    path = "/files"
    tags = ["Files"]

    @post(operation_id="StartUpload")
    async def start_upload(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        data: JSONBody[UploadStart],
    ) -> UploadTicket:
        await TARGETS[data.entity_type].check(db_session, current_user, company, data.entity_id, True)
        content_type = service.content_type_for(data.name)
        if data.size > service.max_bytes():
            raise ApplicationClientError(f"Files can be up to {service.max_bytes() // (1024 * 1024)} MB")
        stored = m.StoredFile(
            business_id=company.id,
            entity_type=data.entity_type,
            entity_id=data.entity_id,
            key=service.new_key(company, data.entity_type, data.entity_id),
            name=data.name,
            content_type=content_type,
            size_bytes=data.size,
            uploaded_by=current_user.id,
        )
        stored.uploader = current_user
        db_session.add(stored)
        await db_session.flush()
        return UploadTicket(
            file=StoredFile.from_model(stored),
            upload_url=await get_storage().upload_url(stored.key),
            headers={"Content-Type": content_type, "Content-Disposition": service.disposition(data.name)},
            expires_in=int(UPLOAD_LINK_LIFETIME.total_seconds()),
        )

    @post("/{file_id:uuid}/complete", operation_id="CompleteUpload", status_code=200)
    async def complete_upload(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        file_id: FromPath[UUID],
    ) -> StoredFile:
        stored = await service.get_file(db_session, current_user, file_id, write=True)
        return StoredFile.from_model(await service.complete(db_session, current_user, stored))

    @get(operation_id="ListFiles")
    async def list_files(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        company: NamedDependency[m.Business],
        entity_type: Annotated[EntityType, QueryParameter(query="entityType")],
        entity_id: Annotated[UUID, QueryParameter(query="entityId")],
    ) -> list[StoredFile]:
        """The record's files, newest first."""
        await TARGETS[entity_type].check(db_session, current_user, company, entity_id, False)
        rows = await db_session.scalars(
            select(m.StoredFile)
            .where(
                m.StoredFile.entity_type == entity_type,
                m.StoredFile.entity_id == entity_id,
                m.StoredFile.uploaded_at.is_not(None),
            )
            .order_by(m.StoredFile.uploaded_at.desc())
        )
        return [StoredFile.from_model(f) for f in rows.unique()]

    @get("/{file_id:uuid}/download", operation_id="DownloadFile")
    async def download(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        file_id: FromPath[UUID],
    ) -> Redirect:
        """Redirects to a link valid for a few minutes. Checked on every request, so revoked access applies at once."""
        stored = await service.get_file(db_session, current_user, file_id, write=False)
        if stored.uploaded_at is None:
            raise ApplicationClientError("This file is still uploading")
        return Redirect(path=await get_storage().download_url(stored.key))

    @delete("/{file_id:uuid}", operation_id="DeleteFile", status_code=HTTP_204_NO_CONTENT)
    async def delete_file(
        self,
        db_session: NamedDependency[AsyncSession],
        current_user: NamedDependency[m.User],
        file_id: FromPath[UUID],
    ) -> Response[None]:
        stored = await service.get_file(db_session, current_user, file_id, write=True)
        key = stored.key
        if stored.entity_type == "task":
            # A card whose cover was this picture ("Add cover photo" in its files, stored as "file:<id>") loses it.
            task = await db_session.get(m.Task, stored.entity_id)
            if task is not None and task.cover_url == f"file:{stored.id}":
                task.cover_url = None
        await db_session.delete(stored)
        # The stored bytes go once the response is sent, i.e. after the row's deletion is committed.
        return Response(None, status_code=HTTP_204_NO_CONTENT, background=BackgroundTask(get_storage().delete, [key]))
