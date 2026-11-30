"""The file store: one private bucket, reached through signed links.

Objects are only ever addressed by key; who may see which file is decided by the `stored_file`
table and the API, never by the bucket (it has no public access).
"""

from __future__ import annotations

from datetime import timedelta
from functools import lru_cache
from typing import TYPE_CHECKING

import obstore
from obstore.store import MemoryStore, S3Store

from app.lib.settings import get_settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable
    from datetime import datetime

    from app.lib.settings import StorageSettings

UPLOAD_LINK_LIFETIME = timedelta(minutes=15)
DOWNLOAD_LINK_LIFETIME = timedelta(minutes=5)


class Storage:
    def __init__(self, settings: StorageSettings) -> None:
        self.settings = settings
        self.memory = settings.BACKEND == "memory"
        if self.memory:
            self.store: MemoryStore | S3Store = MemoryStore()
            self.public: MemoryStore | S3Store = self.store
            return
        options = {
            "access_key_id": settings.ACCESS_KEY,
            "secret_access_key": settings.SECRET_KEY,
            "region": settings.REGION,
            "virtual_hosted_style_request": False,  # https://app/<bucket>/<key>, so one proxy path serves it
        }
        self.store = S3Store(
            settings.BUCKET,
            endpoint=settings.ENDPOINT,
            client_options={"allow_http": settings.ENDPOINT.startswith("http://")},
            **options,
        )
        # Signing needs no network call; links carry the address browsers use.
        self.public = S3Store(
            settings.BUCKET,
            endpoint=settings.PUBLIC_URL.rstrip("/"),
            client_options={"allow_http": settings.PUBLIC_URL.startswith("http://")},
            **options,
        )

    async def upload_url(self, key: str) -> str:
        if self.memory:
            return f"memory://{key}"
        return await obstore.sign_async(self.public, "PUT", key, UPLOAD_LINK_LIFETIME)

    async def download_url(self, key: str) -> str:
        if self.memory:
            return f"memory://{key}"
        return await obstore.sign_async(self.public, "GET", key, DOWNLOAD_LINK_LIFETIME)

    async def size(self, key: str) -> int | None:
        """Size of a stored object, or None when nothing was uploaded under the key."""
        try:
            return (await obstore.head_async(self.store, key))["size"]
        except FileNotFoundError:
            return None

    async def put(self, key: str, data: bytes) -> None:
        await obstore.put_async(self.store, key, data)

    async def delete(self, keys: Iterable[str]) -> None:
        keys = list(keys)
        if keys:
            await obstore.delete_async(self.store, keys)

    async def objects(self) -> AsyncIterator[tuple[str, datetime]]:
        async for batch in obstore.list(self.store):
            for meta in batch:
                yield meta["path"], meta["last_modified"]


@lru_cache(maxsize=1)
def get_storage() -> Storage:
    return Storage(get_settings().storage)
