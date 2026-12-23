"""Uploads: start, send to the store, complete; access follows the record; clean-up of leftovers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.lib.storage import get_storage
from tests.conftest import ADMIN, CONSULTANT, SALES
from tests.test_auth import login
from tests.test_crm import unique
from tests.test_projects import make_board

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def upload(client: AsyncTestClient[Litestar], entity_type: str, entity_id: str, name: str, data: bytes) -> dict:
    ticket = await client.post(
        "/api/files", json={"entityType": entity_type, "entityId": entity_id, "name": name, "size": len(data)}
    )
    assert ticket.status_code == 201, ticket.text
    body = ticket.json()
    await get_storage().put(body["uploadUrl"].removeprefix("memory://"), data)
    done = await client.post(f"/api/files/{body['file']['id']}/complete")
    assert done.status_code == 200, done.text
    return done.json() | {"key": body["uploadUrl"].removeprefix("memory://"), "headers": body["headers"]}


async def test_lead_files(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    lead = (await client.post("/api/crm/leads", json={"name": unique("Files lead")})).json()
    start = {"entityType": "contact", "entityId": lead["id"], "size": 10}

    assert (await client.post("/api/files", json=start | {"name": "run.exe"})).status_code == 400
    too_big = await client.post("/api/files", json=start | {"name": "a.pdf", "size": 2 * 1024 * 1024})
    assert too_big.status_code == 400 and "1 MB" in too_big.text
    pending = (await client.post("/api/files", json=start | {"name": "a.pdf"})).json()
    not_sent = await client.post(f"/api/files/{pending['file']['id']}/complete")
    assert not_sent.status_code == 400  # nothing arrived in the store
    listed = (await client.get("/api/files", params={"entityType": "contact", "entityId": lead["id"]})).json()
    assert listed == []  # unfinished uploads are not listed

    passport = await upload(client, "contact", lead["id"], "Passport scan.pdf", b"%PDF-1.4 test")
    assert passport["contentType"] == "application/pdf" and passport["size"] == 13
    assert passport["uploadedBy"]["name"] == "Test Admin"
    assert passport["headers"]["Content-Disposition"].startswith("attachment;")
    assert "Passport%20scan.pdf" in passport["headers"]["Content-Disposition"]
    download = await client.get(passport["downloadUrl"], follow_redirects=False)
    assert download.status_code in {302, 307} and download.headers["location"] == f"memory://{passport['key']}"
    await client.post("/api/auth/logout")

    # Read-only CRM role: sees and downloads, can't add or remove.
    await login(client, CONSULTANT)
    listed = (await client.get("/api/files", params={"entityType": "contact", "entityId": lead["id"]})).json()
    assert [f["name"] for f in listed] == ["Passport scan.pdf"]
    assert (await client.get(passport["downloadUrl"], follow_redirects=False)).status_code in {302, 307}
    assert (await client.post("/api/files", json=start | {"name": "b.pdf"})).status_code == 403
    assert (await client.delete(f"/api/files/{passport['id']}")).status_code == 403
    await client.post("/api/auth/logout")

    await login(client, ADMIN)

    assert (await client.delete(f"/api/files/{passport['id']}")).status_code == 204
    assert await get_storage().size(passport["key"]) is None
    assert (await client.get(passport["downloadUrl"], follow_redirects=False)).status_code == 404
    await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_card_files_and_sweep(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    card = (await client.post(f"/api/projects/lists/{board['lists'][0]['id']}/tasks", json={"title": "Doc"})).json()
    first = await upload(client, "task", card["id"], "brief.docx", b"PK..")
    await upload(client, "task", card["id"], "photo.jpg", b"\xff\xd8\xff")
    view = (await client.get(f"/api/projects/boards/{board['id']}")).json()
    assert view["lists"][0]["tasks"][0]["attachments"] == 2
    await client.post(f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Viewer"})
    await client.post("/api/auth/logout")

    await login(client, SALES)  # board Viewer
    assert len((await client.get("/api/files", params={"entityType": "task", "entityId": card["id"]})).json()) == 2
    refused = await client.post(
        "/api/files", json={"entityType": "task", "entityId": card["id"], "name": "x.pdf", "size": 3}
    )
    assert refused.status_code == 403
    await client.post("/api/auth/logout")

    # Deleting the card leaves its files to the sweep, which removes rows and stored bytes.
    await login(client, ADMIN)
    await client.delete(f"/api/projects/tasks/{card['id']}")
    from app.config import alchemy
    from app.domain.files.service import sweep

    async with alchemy.get_session() as session:
        result = await sweep(session)
        await session.commit()
    assert result["detached"] >= 2
    assert await get_storage().size(first["key"]) is not None  # objects wait an hour before removal
    await client.delete(f"/api/projects/boards/{board['id']}")


async def test_a_card_cover_from_its_files(client: AsyncTestClient[Litestar]) -> None:

    await login(client, ADMIN)
    board = await make_board(client)
    card = (await client.post(f"/api/projects/lists/{board['lists'][0]['id']}/tasks", json={"title": "Poster"})).json()
    photo = await upload(client, "task", card["id"], "poster.png", b"\x89PNG....")
    long_text = "Line one of the brief.\n\n" + "word " * 60
    await client.patch(
        f"/api/projects/tasks/{card['id']}", json={"cover": f"file:{photo['id']}", "description": long_text}
    )
    listed = (await client.get(f"/api/projects/boards/{board['id']}")).json()["lists"][0]["tasks"][0]
    assert listed["cover"] == f"file:{photo['id']}"
    assert (
        listed["descriptionPreview"].startswith("Line one of the brief. word")
        and listed["descriptionPreview"][-1] == "…"
    )

    # Deleting the picture also removes it as the cover.
    assert (await client.delete(f"/api/files/{photo['id']}")).status_code == 204
    assert (await client.get(f"/api/projects/tasks/{card['id']}")).json()["cover"] is None
