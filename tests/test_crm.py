from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

from tests.conftest import ADMIN, MANAGER, SALES
from tests.test_auth import login

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


def unique(prefix: str) -> str:
    return f"{prefix} {uuid4().hex[:8]}"


async def test_contact_crud(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    name = unique("Aung Myint")
    created = await client.post(
        "/api/crm/contacts",
        json={
            "name": name,
            "company": "ABC Education",
            "email": "aung@example.com",
            "followUpDate": "2026-10-15",
            "status": "Active",
        },
    )
    assert created.status_code == 201, created.text
    contact = created.json()
    assert contact["business"] == "PURE Education"  # the selected company
    assert contact["owner"] == "Test Admin"  # defaults to the signed-in user
    assert contact["followUpDate"] == "2026-10-15"

    listed = (await client.get("/api/crm/contacts", params={"search": name.split()[-1]})).json()
    assert listed["total"] == 1
    assert listed["items"][0]["id"] == contact["id"]
    assert set(listed) == {"items", "total", "page", "pageSize"}

    updated = await client.patch(
        f"/api/crm/contacts/{contact['id']}", json={"status": "Archived", "owner": "Test Admin"}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "Archived"

    assert (await client.delete(f"/api/crm/contacts/{contact['id']}")).status_code == 204
    assert (await client.get(f"/api/crm/contacts/{contact['id']}")).status_code == 404


async def test_contact_validation(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    bad_email = await client.post("/api/crm/contacts", json={"name": "X", "email": "nope"})
    assert bad_email.status_code == 400
    assert "message" in bad_email.json()

    unknown_owner = await client.post("/api/crm/contacts", json={"name": "X", "owner": "Nobody"})
    assert unknown_owner.status_code == 400

    bad_status = await client.get("/api/crm/contacts", params={"status": "Sleeping"})
    assert bad_status.status_code == 400


async def test_staff_crm_rights(client: AsyncTestClient[Litestar]) -> None:
    await login(client, SALES)  # Marketing at PURE Education
    mine = await client.post("/api/crm/contacts", json={"name": unique("Pure lead")})
    assert mine.status_code == 201
    assert mine.json()["owner"] == "Test Sales"
    companies = {row["business"] for row in (await client.get("/api/crm/contacts")).json()["items"]}
    assert companies == {"PURE Education"}

    # The Marketing role can create and update in CRM but not delete.
    assert (await client.delete(f"/api/crm/contacts/{mine.json()['id']}")).status_code == 403


async def test_universities_and_consultants(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    uni = await client.post("/api/crm/universities", json={"name": unique("Pacific Business"), "country": "Australia"})
    assert uni.status_code == 201, uni.text
    assert uni.json()["status"] == "Active"
    assert (await client.patch(f"/api/crm/universities/{uni.json()['id']}", json={"status": "Pending"})).json()[
        "status"
    ] == "Pending"

    consultant = await client.post(
        "/api/crm/consultants", json={"name": unique("Min Aye"), "company": "XYZ Group", "country": "Japan"}
    )
    assert consultant.status_code == 201, consultant.text
    assert consultant.json()["company"] == "XYZ Group" and consultant.json()["business"] == "PURE Education"
    listed = (await client.get("/api/crm/consultants", params={"status": "Active"})).json()
    assert consultant.json()["id"] in {row["id"] for row in listed["items"]}

    # Only a Super Admin deletes universities and consultants (the Manager role has CRM delete, but isn't one).
    await login(client, MANAGER)
    assert (await client.delete(f"/api/crm/universities/{uni.json()['id']}")).status_code == 403
    assert (await client.delete(f"/api/crm/consultants/{consultant.json()['id']}")).status_code == 403
    await login(client, ADMIN)
    assert (await client.delete(f"/api/crm/universities/{uni.json()['id']}")).status_code == 204
    assert (await client.delete(f"/api/crm/consultants/{consultant.json()['id']}")).status_code == 204


async def test_duplicate_names_are_flagged(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    name = unique("Aung Twin")
    lead = (await client.post("/api/crm/leads", json={"name": name})).json()
    stages = (await client.get("/api/crm/pipeline")).json()
    card = (await client.post(f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": unique("Other")})).json()

    # Case and extra spaces don't hide a duplicate; leads and pipeline cards are both checked.
    found = (await client.get("/api/crm/duplicates", params={"name": f"  {name.upper()} "})).json()
    assert [(h["kind"], h["id"]) for h in found] == [("lead", lead["id"])]
    found = (await client.get("/api/crm/duplicates", params={"name": card["name"]})).json()
    assert [(h["kind"], h["dealId"]) for h in found] == [("deal", card["id"])]

    # Someone else adds the same name anyway: the Super Admin is told.
    await login(client, SALES)
    again = await client.post("/api/crm/leads", json={"name": name})
    assert again.status_code == 201
    await login(client, ADMIN)
    notes = (await client.get("/api/notifications")).json()["items"]
    assert any(n["title"] == f"Possible duplicate: {name}" for n in notes)
    unique_name = unique("Nobody Else")
    await client.post("/api/crm/leads", json={"name": unique_name})
    notes = (await client.get("/api/notifications")).json()["items"]
    assert not any(n["title"] == f"Possible duplicate: {unique_name}" for n in notes)


async def test_pipeline(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    stages = (await client.get("/api/crm/pipeline")).json()
    assert [s["name"] for s in stages][:4] == ["New", "Contacted", "Qualified", "Won"]
    new, contacted = stages[0], stages[1]

    deal = await client.post(
        f"/api/crm/pipeline/{new['id']}/deals",
        json={
            "name": unique("Aung Myint"),
            "socialMediaLink": "https://www.facebook.com/aung.myint",
            "amount": 40000,
            "tags": ["Tiktok"],
        },
    )
    assert deal.status_code == 201, deal.text
    card = deal.json()
    assert card["socialMediaLink"] == "https://www.facebook.com/aung.myint"
    assert "company" not in card
    assert card["owner"]["name"] == "Test Admin" and card["owner"]["role"] == "Super Admin"
    lead = (await client.get(f"/api/crm/leads/{card['contactId']}")).json()
    assert lead["status"] == "Qualified" and lead["dealId"] == card["id"]
    in_list = (await client.get(f"/api/crm/contacts/{card['contactId']}")).json()  # on the pipeline = a contact
    assert in_list["pipeline"]["dealId"] == card["id"]

    moved = await client.patch(f"/api/crm/deals/{card['id']}", json={"stageId": contacted["id"], "rating": 2})
    assert moved.status_code == 200, moved.text
    assert moved.json()["stageId"] == contacted["id"]

    second = (await client.post(f"/api/crm/pipeline/{contacted['id']}/deals", json={"name": unique("Min Thu")})).json()
    dropped = await client.patch(f"/api/crm/deals/{second['id']}", json={"position": 0})
    assert dropped.status_code == 200, dropped.text
    stage = next(s for s in (await client.get("/api/crm/pipeline")).json() if s["id"] == contacted["id"])
    assert stage["deals"][0]["id"] == second["id"]
    assert (await client.delete(f"/api/crm/deals/{second['id']}")).status_code == 204

    board = {s["id"]: s for s in (await client.get("/api/crm/pipeline")).json()}
    assert board[contacted["id"]]["total"] >= 40000
    assert sum(s["progress"] for s in board.values()) == 1
    assert all(s["count"] == len(s["deals"]) for s in board.values())

    added = await client.post("/api/crm/pipeline", json={"name": "Proposal"})
    assert added.status_code == 201
    assert added.json()["position"] == len(stages)

    blocked = await client.delete(f"/api/crm/pipeline/{contacted['id']}")
    assert blocked.status_code == 409
    assert (await client.delete(f"/api/crm/deals/{card['id']}")).status_code == 204
    assert (await client.delete(f"/api/crm/pipeline/{added.json()['id']}")).status_code == 204


async def test_deal_detail_timeline_and_activities(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    stages = (await client.get("/api/crm/pipeline")).json()
    new, contacted = stages[0], stages[1]
    uni = (await client.post("/api/crm/universities", json={"name": unique("KMD College")})).json()
    people = (await client.get("/api/crm/people")).json()
    assert "Test Admin" in {p["name"] for p in people}
    consultant = next(p for p in people if p["name"] == "Test Admin")  # "Consultant By" is a company member

    card = (
        await client.post(
            f"/api/crm/pipeline/{new['id']}/deals",
            json={"name": unique("Aung Myint"), "email": "aung@example.com", "universityId": uni["id"]},
        )
    ).json()
    detail = (await client.get(f"/api/crm/deals/{card['id']}")).json()
    assert detail["email"] == "aung@example.com"
    assert detail["stageName"] == "New"
    assert detail["university"] == {"id": uni["id"], "name": uni["name"]}

    # One university per lead: picking another replaces it.
    second = (await client.post("/api/crm/universities", json={"name": unique("SPU")})).json()
    swapped = (await client.patch(f"/api/crm/deals/{card['id']}", json={"universityId": second["id"]})).json()
    assert swapped["university"]["id"] == second["id"]

    edited = await client.patch(
        f"/api/crm/deals/{card['id']}",
        json={
            "contact": "Aung Myint Updated",
            "phone": "+959 954382221",
            "socialMediaLink": "https://www.facebook.com/aung",
            "consultantId": consultant["id"],
            "universityId": None,
            "tags": ["Airline Business", "SPU"],
            "stageId": contacted["id"],
        },
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert body["name"] == "Aung Myint Updated"
    assert body["phone"] == "+959 954382221"
    assert body["consultant"]["id"] == consultant["id"]
    assert body["university"] is None
    assert body["stageName"] == "Contacted"
    contact = (await client.get(f"/api/crm/leads/{card['contactId']}")).json()
    assert contact["name"] == "Aung Myint Updated"

    sent = await client.post(
        f"/api/crm/deals/{card['id']}/messages", json={"subject": "Greeting", "body": "Hello, how are you?"}
    )
    assert sent.status_code == 201, sent.text
    assert sent.json()["recipient"] == "aung@example.com"
    assert sent.json()["stageName"] == "Contacted"
    note = await client.post(f"/api/crm/deals/{card['id']}/messages", json={"kind": "note", "body": "Called back"})
    assert note.status_code == 201

    notes = (await client.get(f"/api/crm/deals/{card['id']}/messages", params={"kind": "note"})).json()
    assert [n["body"] for n in notes] == ["Called back"]  # stage moves go to the change history, not notes
    changes = (await client.get(f"/api/crm/deals/{card['id']}/history")).json()
    stage_change = next(c for c in changes if c["field"] == "stage")
    assert (stage_change["oldValue"], stage_change["newValue"]) == ("New", "Contacted")
    found = (await client.get(f"/api/crm/deals/{card['id']}/messages", params={"search": "greet"})).json()
    assert [m["subject"] for m in found] == ["Greeting"]

    activity = await client.post(
        f"/api/crm/deals/{card['id']}/activities", json={"kind": "Call", "dueDate": "2026-10-21"}
    )
    assert activity.status_code == 201, activity.text
    assert activity.json()["summary"] == "Call"
    assert activity.json()["assignedTo"]["name"] == "Test Admin"
    done = await client.patch(f"/api/crm/deal-activities/{activity.json()['id']}", json={"done": True})
    assert done.json()["done"] is True
    assert len((await client.get(f"/api/crm/deals/{card['id']}/activities")).json()) == 1
    assert (await client.delete(f"/api/crm/deal-activities/{activity.json()['id']}")).status_code == 204


async def test_leads_move_into_the_pipeline(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    created = await client.post(
        "/api/crm/leads",
        json={"name": unique("Su Su"), "socialMediaLink": "https://www.instagram.com/susu", "email": "su@example.com"},
    )
    assert created.status_code == 201, created.text
    lead = created.json()
    assert lead["status"] == "Open" and lead["dealId"] is None and lead["business"] == "PURE Education"

    # Leads and students are separate lists.
    listed = (await client.get("/api/crm/leads", params={"search": lead["name"].split()[-1]})).json()
    assert [row["id"] for row in listed["items"]] == [lead["id"]]
    students = (await client.get("/api/crm/contacts", params={"search": lead["name"].split()[-1]})).json()
    assert students["total"] == 0

    assert (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Unqualified"})).json()[
        "status"
    ] == "Unqualified"
    refused = await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Won"})
    assert refused.status_code == 400  # Won comes from the pipeline

    # Convert to Opportunity (Qualified) puts it on the pipeline's New stage, once.
    moved = await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})
    assert moved.status_code == 200, moved.text
    body = moved.json()
    assert body["status"] == "Qualified" and body["stage"] == "New" and body["dealId"]
    again = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()
    assert again["dealId"] == body["dealId"]
    stages = (await client.get("/api/crm/pipeline")).json()
    new_stage = next(st for st in stages if st["name"] == "New")
    cards = [d for d in new_stage["deals"] if d["contactId"] == lead["id"]]
    assert len(cards) == 1 and cards[0]["name"] == lead["name"]
    assert cards[0]["socialMediaLink"] == "https://www.instagram.com/susu"
    changes = (await client.get(f"/api/crm/deals/{body['dealId']}/history")).json()
    assert changes[-1]["action"] == "create" and changes[-1]["label"] == "Moved here from Leads"
    in_pipeline = (await client.get("/api/crm/leads", params={"status": "Qualified"})).json()
    assert lead["id"] in {row["id"] for row in in_pipeline["items"]}

    # Removing the card puts the lead back to Open.
    assert (await client.delete(f"/api/crm/deals/{body['dealId']}")).status_code == 204
    back = (await client.get(f"/api/crm/leads/{lead['id']}")).json()
    assert back["status"] == "Open" and back["dealId"] is None

    # Created straight as Qualified: goes to the pipeline right away. Deleting the lead removes its card.
    direct = (await client.post("/api/crm/leads", json={"name": unique("Ko Ko"), "status": "Qualified"})).json()
    assert direct["status"] == "Qualified" and direct["dealId"]
    assert (await client.delete(f"/api/crm/leads/{direct['id']}")).status_code == 204
    assert (await client.get(f"/api/crm/deals/{direct['dealId']}")).status_code == 404


async def test_contact_list_is_students(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    student = (await client.post("/api/crm/contacts", json={"name": unique("Student")})).json()
    assert student["status"] == "Active"
    assert (await client.post("/api/crm/contacts", json={"name": "X", "status": "Lead"})).status_code == 400
    assert (await client.get(f"/api/crm/leads/{student['id']}")).status_code == 404
