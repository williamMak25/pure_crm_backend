"""Lead permissions, social links, stage management, change history, follow-ups and the navbar search."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from tests.conftest import ADMIN, CONSULTANT, MANAGER, SALES, use_company
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


def today() -> datetime:
    return datetime.now(ZoneInfo("Asia/Yangon"))  # the seeded companies' timezone


async def test_lead_permissions_by_role(client: AsyncTestClient[Litestar]) -> None:
    # Manager: create, view, edit and delete leads.
    await login(client, MANAGER)
    lead = (await client.post("/api/crm/leads", json={"name": unique("Manager lead")})).json()
    assert (await client.patch(f"/api/crm/leads/{lead['id']}", json={"name": unique("Renamed")})).status_code == 200
    second = (await client.post("/api/crm/leads", json={"name": unique("Second")})).json()
    assert (await client.delete(f"/api/crm/leads/{second['id']}")).status_code == 204
    me = (await client.get("/api/me")).json()
    assert set(me["permissions"]["crm"]) == {"create", "read", "update", "delete"}
    assert me["isCompanySuperAdmin"] is False
    await client.post("/api/auth/logout")

    # Consultant: view only, refused by the API (not just hidden in the UI).
    await login(client, CONSULTANT)
    me = (await client.get("/api/me")).json()
    assert me["role"] == "Consultant" and me["permissions"]["crm"] == ["read"]
    assert (await client.get("/api/crm/leads")).status_code == 200
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).status_code == 200
    assert (await client.post("/api/crm/leads", json={"name": "Nope"})).status_code == 403
    assert (await client.patch(f"/api/crm/leads/{lead['id']}", json={"name": "Nope"})).status_code == 403
    assert (await client.delete(f"/api/crm/leads/{lead['id']}")).status_code == 403
    assert (await client.get("/api/crm/pipeline")).status_code == 200
    assert (await client.get("/api/crm/follow-ups")).status_code == 200
    await client.post("/api/auth/logout")

    # Super Admin can delete it.
    await login(client, ADMIN)
    assert (await client.delete(f"/api/crm/leads/{lead['id']}")).status_code == 204


async def test_social_media_link_is_validated_and_shared(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    for bad in ("facebook.com/page", "javascript:alert(1)", "https://", "https://exa mple.com", "ftp://x.com"):
        refused = await client.post("/api/crm/leads", json={"name": "X", "socialMediaLink": bad})
        assert refused.status_code == 400, bad

    link = "https://www.facebook.com/profile.php?id=100012345"
    lead = (await client.post("/api/crm/leads", json={"name": unique("Linked"), "socialMediaLink": link})).json()
    assert lead["socialMediaLink"] == link
    moved = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()

    # The card reads the lead's link; editing it on the card updates the lead.
    detail = (await client.get(f"/api/crm/deals/{moved['dealId']}")).json()
    assert detail["socialMediaLink"] == link
    new_link = "https://www.instagram.com/linked"
    await client.patch(f"/api/crm/deals/{moved['dealId']}", json={"socialMediaLink": new_link})
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["socialMediaLink"] == new_link
    found = (await client.get("/api/crm/leads", params={"search": "instagram.com/linked"})).json()
    assert [row["id"] for row in found["items"]] == [lead["id"]]
    await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_only_super_admin_manages_stages(client: AsyncTestClient[Litestar]) -> None:
    await login(client, MANAGER)
    stages = (await client.get("/api/crm/pipeline")).json()
    assert (await client.post("/api/crm/pipeline", json={"name": "Hack"})).status_code == 403
    assert (await client.patch(f"/api/crm/pipeline/{stages[0]['id']}", json={"name": "Hack"})).status_code == 403
    assert (await client.delete(f"/api/crm/pipeline/{stages[0]['id']}")).status_code == 403
    await client.post("/api/auth/logout")
    await login(client, SALES)
    assert (await client.post("/api/crm/pipeline", json={"name": "Hack"})).status_code == 403
    await client.post("/api/auth/logout")

    await login(client, ADMIN)
    use_company(client, "GPM")
    lost = (await client.post("/api/crm/pipeline", json={"name": "Lost"})).json()
    assert (await client.post("/api/crm/pipeline", json={"name": " lost "})).status_code == 409  # no duplicates
    card = (await client.post(f"/api/crm/pipeline/{lost['id']}/deals", json={"name": unique("Kept")})).json()

    # Renaming keeps the cards in the stage.
    renamed = await client.patch(f"/api/crm/pipeline/{lost['id']}", json={"name": "Closed Lost"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == "Closed Lost" and [d["id"] for d in renamed.json()["deals"]] == [card["id"]]
    assert (await client.get(f"/api/crm/deals/{card['id']}")).json()["stageName"] == "Closed Lost"

    # Reorder: move it to the front.
    assert (await client.patch(f"/api/crm/pipeline/{lost['id']}", json={"position": 0})).status_code == 200
    board = (await client.get("/api/crm/pipeline")).json()
    assert board[0]["id"] == lost["id"] and [s["position"] for s in board] == list(range(len(board)))

    # A stage with cards can't be removed unless they are moved somewhere else.
    assert (await client.delete(f"/api/crm/pipeline/{lost['id']}")).status_code == 409
    target = board[1]
    same = await client.delete(f"/api/crm/pipeline/{lost['id']}", params={"moveTo": lost["id"]})
    assert same.status_code == 400
    moved = await client.delete(f"/api/crm/pipeline/{lost['id']}", params={"moveTo": target["id"]})
    assert moved.status_code == 204, moved.text
    detail = (await client.get(f"/api/crm/deals/{card['id']}")).json()
    assert detail["stageId"] == target["id"]
    board = (await client.get("/api/crm/pipeline")).json()
    assert lost["id"] not in {s["id"] for s in board}
    assert [s["position"] for s in board] == list(range(len(board)))
    history = (await client.get(f"/api/crm/deals/{card['id']}/history")).json()
    assert history[0]["field"] == "stage" and history[0]["newValue"] == target["name"]
    await client.delete(f"/api/crm/deals/{card['id']}")


async def test_change_history(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    stages = (await client.get("/api/crm/pipeline")).json()
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    card = (await client.post(f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": "Lead A"})).json()
    follow_up = (today() + timedelta(days=3)).date().isoformat()

    await client.patch(
        f"/api/crm/deals/{card['id']}",
        json={
            "contact": "Lead B",
            "followUpDate": follow_up,
            "owner": people["Test Sales"]["id"],
            "consultantId": people["Test Consultant"]["id"],
            "stageId": stages[1]["id"],
        },
    )
    # Saving the same values again records nothing.
    await client.patch(f"/api/crm/deals/{card['id']}", json={"contact": "Lead B", "followUpDate": follow_up})
    # Edits made from the Leads tab show up on the card too.
    await client.patch(f"/api/crm/leads/{card['contactId']}", json={"phone": "+959 111"})

    history = (await client.get(f"/api/crm/deals/{card['id']}/history")).json()
    assert history[-1]["action"] == "create" and history[-1]["label"] == f"Added to {stages[0]['name']}"
    changes = {c["field"]: c for c in history if c["action"] == "update"}
    assert len(changes) == len(history) - 1  # one entry per field, no duplicates
    assert (changes["name"]["oldValue"], changes["name"]["newValue"]) == ("Lead A", "Lead B")
    assert changes["name"]["label"] == "Lead name"
    assert changes["follow_up_date"]["newValue"] == follow_up and changes["follow_up_date"]["oldValue"] is None
    assert (changes["owner"]["oldValue"], changes["owner"]["newValue"]) == ("Test Admin", "Test Sales")
    assert changes["consultant"]["newValue"] == "Test Consultant"
    assert changes["stage"]["newValue"] == stages[1]["name"]
    assert changes["phone"]["newValue"] == "+959 111"
    assert history[0]["field"] == "phone"  # newest first
    assert all(c["author"]["name"] == "Test Admin" for c in history)

    # The history is read-only: there is no route to change or remove it.
    entry = history[0]["id"]
    assert (await client.delete(f"/api/crm/deals/{card['id']}/history")).status_code == 405
    assert (await client.patch(f"/api/crm/deals/{card['id']}/history", json={})).status_code == 405
    assert (await client.delete(f"/api/crm/deals/{card['id']}/history/{entry}")).status_code == 404
    await client.delete(f"/api/crm/deals/{card['id']}")


async def test_consultant_must_be_a_company_member(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "GPM")
    stages = (await client.get("/api/crm/pipeline")).json()
    use_company(client, "PURE Education")
    outsider = next(p for p in (await client.get("/api/crm/people")).json() if p["name"] == "Test Consultant")
    old_record = (await client.post("/api/crm/consultants", json={"name": unique("Partner")})).json()

    use_company(client, "GPM")
    refused = await client.post(
        f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": "X", "consultantId": outsider["id"]}
    )
    assert refused.status_code == 400  # Test Consultant is not a member of GPM
    card = (await client.post(f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": unique("Y")})).json()
    not_a_user = await client.patch(f"/api/crm/deals/{card['id']}", json={"consultantId": old_record["id"]})
    assert not_a_user.status_code == 400  # a Consultants tab record's id is not a user id
    await client.delete(f"/api/crm/deals/{card['id']}")


async def test_lead_owner_is_the_cards_consultant(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    consultant, admin, manager = people["Test Consultant"], people["Test Admin"], people["Test Manager"]

    # Only Consultants, Admins and the Super Admin can own a lead; blank leaves it unassigned.
    refused = await client.post("/api/crm/leads", json={"name": "X", "owner": manager["id"]})
    assert refused.status_code == 400 and "not a consultant" in refused.text
    unassigned = (await client.post("/api/crm/leads", json={"name": unique("Unassigned")})).json()
    assert unassigned["owner"] is None
    lead = (await client.post("/api/crm/leads", json={"name": unique("Owned"), "owner": consultant["id"]})).json()
    assert lead["owner"] == "Test Consultant"

    # Sent to the pipeline: the owner is "Consultant By", the person moving it the sales person.
    moved = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()
    card = (await client.get(f"/api/crm/deals/{moved['dealId']}")).json()
    assert card["consultant"]["name"] == "Test Consultant" and card["owner"]["name"] == "Test Admin"

    # Kept in sync both ways, and logged on the card.
    await client.patch(f"/api/crm/leads/{lead['id']}", json={"owner": admin["id"]})
    assert (await client.get(f"/api/crm/deals/{card['id']}")).json()["consultant"]["name"] == "Test Admin"
    await client.patch(f"/api/crm/deals/{card['id']}", json={"consultantId": consultant["id"]})
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["owner"] == "Test Consultant"
    bad = await client.patch(f"/api/crm/deals/{card['id']}", json={"consultantId": manager["id"]})
    assert bad.status_code == 400
    history = (await client.get(f"/api/crm/deals/{card['id']}/history")).json()
    assert [c["newValue"] for c in history if c.get("field") == "consultant"] == ["Test Consultant", "Test Admin"]

    await client.delete(f"/api/crm/leads/{lead['id']}")
    await client.delete(f"/api/crm/leads/{unassigned['id']}")


async def test_follow_ups_are_a_view_of_the_pipeline(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "Anime House")
    stages = (await client.get("/api/crm/pipeline")).json()
    day = today().date()
    dates = {
        "today": day.isoformat(),
        "later": (day + timedelta(days=5)).isoformat(),
        "past": (day - timedelta(days=1)).isoformat(),
        "none": None,
    }
    cards = {}
    for label, date in dates.items():
        body = {"name": unique(f"FU {label}"), "followUpDate": date}
        cards[label] = (await client.post(f"/api/crm/pipeline/{stages[0]['id']}/deals", json=body)).json()

    follow_ups = (await client.get("/api/crm/follow-ups")).json()
    assert follow_ups["today"] == day.isoformat() and follow_ups["timezone"] == "Asia/Yangon"
    today_ids = {f["id"] for f in follow_ups["dueToday"]}
    upcoming_ids = {f["id"] for f in follow_ups["upcoming"]}
    overdue_ids = {f["id"] for f in follow_ups["overdue"]}
    assert cards["today"]["id"] in today_ids and cards["today"]["id"] not in upcoming_ids
    assert cards["later"]["id"] in upcoming_ids
    assert cards["past"]["id"] in overdue_ids and cards["past"]["id"] not in today_ids | upcoming_ids
    assert cards["none"]["id"] not in today_ids | upcoming_ids | overdue_ids
    item = next(f for f in follow_ups["upcoming"] if f["id"] == cards["later"]["id"])
    assert item["stageId"] == stages[0]["id"] and item["followUpDate"] == dates["later"]
    assert item["kind"] == "follow-up" and item["dueDate"] == dates["later"]

    # Moving the card keeps its follow-up; it is still one card, now in the new stage.
    await client.patch(f"/api/crm/deals/{cards['later']['id']}", json={"stageId": stages[1]["id"], "position": 0})
    follow_ups = (await client.get("/api/crm/follow-ups")).json()
    matching = [f for f in follow_ups["upcoming"] if f["id"] == cards["later"]["id"]]
    assert len(matching) == 1 and matching[0]["stageId"] == stages[1]["id"]
    board = (await client.get("/api/crm/pipeline")).json()
    on_board = [d for s in board for d in s["deals"] if d["id"] == cards["later"]["id"]]
    assert len(on_board) == 1 and on_board[0]["followUpDate"] == dates["later"]

    # Rescheduling updates the same card (and its lead), never a copy.
    await client.patch(f"/api/crm/deals/{cards['later']['id']}", json={"followUpDate": dates["today"]})
    follow_ups = (await client.get("/api/crm/follow-ups")).json()
    assert cards["later"]["id"] in {f["id"] for f in follow_ups["dueToday"]}
    assert cards["later"]["id"] not in {f["id"] for f in follow_ups["upcoming"]}
    lead = (await client.get(f"/api/crm/leads/{cards['later']['contactId']}")).json()
    assert lead["followUpDate"] == dates["today"]

    bad = await client.patch(f"/api/crm/deals/{cards['later']['id']}", json={"followUpDate": "2026-02-30"})
    assert bad.status_code == 400
    for card in cards.values():
        await client.delete(f"/api/crm/deals/{card['id']}")


async def test_navbar_search(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    tag = unique("Zarni").split()[-1]
    lead = (await client.post("/api/crm/leads", json={"name": f"Open {tag}", "email": f"{tag}@example.com"})).json()
    in_pipeline = (await client.post("/api/crm/leads", json={"name": f"Piped {tag}", "status": "Qualified"})).json()
    student = (await client.post("/api/crm/contacts", json={"name": f"Student {tag}"})).json()

    results = (await client.get("/api/crm/search", params={"q": tag})).json()
    hits = {(h["kind"], h["id"]) for h in results["hits"]}
    assert ("lead", lead["id"]) in hits
    assert ("deal", in_pipeline["dealId"]) in hits
    assert ("lead", in_pipeline["id"]) not in hits  # shown once, as its pipeline card
    assert ("contact", student["id"]) in hits
    by_email = (await client.get("/api/crm/search", params={"q": f"{tag}@example"})).json()
    assert [h["id"] for h in by_email["hits"]] == [lead["id"]]
    assert (await client.get("/api/crm/search", params={"q": "x"})).json()["hits"] == []
    assert (await client.get("/api/crm/search", params={"q": "no-such-thing-anywhere"})).json()["hits"] == []

    use_company(client, "GPM")  # other companies don't see them
    assert (await client.get("/api/crm/search", params={"q": tag})).json()["hits"] == []


async def test_lead_form_fields_follow_the_card(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    unis = [
        (await client.post("/api/crm/universities", json={"name": unique(f"Uni {n}"), "country": "UK"})).json()
        for n in range(4)
    ]
    use_company(client, "GPM")
    elsewhere = (await client.post("/api/crm/universities", json={"name": unique("GPM Uni"), "country": "UK"})).json()
    use_company(client, "PURE Education")

    lead = await client.post(
        "/api/crm/leads",
        json={
            "name": unique("Form lead"),
            "salespersonId": people["Test Sales"]["id"],
            "tags": ["Ads", "Ads", "KS2711"],
            "firstUniversityId": unis[0]["id"],
            "secondUniversityId": unis[1]["id"],
        },
    )
    assert lead.status_code == 201, lead.text
    body = lead.json()
    assert body["salesperson"]["name"] == "Test Sales" and body["tags"] == ["Ads", "KS2711"]
    assert body["firstUniversity"]["id"] == unis[0]["id"] and body["thirdUniversity"] is None
    twice = await client.patch(f"/api/crm/leads/{body['id']}", json={"thirdUniversityId": unis[0]["id"]})
    assert twice.status_code == 400 and "different university" in twice.text
    other = await client.patch(f"/api/crm/leads/{body['id']}", json={"thirdUniversityId": elsewhere["id"]})
    assert other.status_code == 400

    # Convert to opportunity: the card gets the lead's sales person, tags and priorities.
    moved = (await client.patch(f"/api/crm/leads/{body['id']}", json={"status": "Qualified"})).json()
    card = (await client.get(f"/api/crm/deals/{moved['dealId']}")).json()
    assert card["owner"]["name"] == "Test Sales" and card["tags"] == ["Ads", "KS2711"]
    assert card["secondUniversity"]["id"] == unis[1]["id"]

    # Edited on either side, both show the same.
    await client.patch(
        f"/api/crm/deals/{card['id']}",
        json={"owner": people["Test Admin"]["id"], "tags": ["Walk-in"], "thirdUniversityId": unis[3]["id"]},
    )
    after = (await client.get(f"/api/crm/leads/{body['id']}")).json()
    assert after["salesperson"]["name"] == "Test Admin" and after["tags"] == ["Walk-in"]
    assert after["thirdUniversity"]["id"] == unis[3]["id"]
    await client.patch(f"/api/crm/leads/{body['id']}", json={"tags": ["Event"], "firstUniversityId": None})
    card = (await client.get(f"/api/crm/deals/{card['id']}")).json()
    assert card["tags"] == ["Event"] and card["firstUniversity"] is None
    labels = {c["label"] for c in (await client.get(f"/api/crm/deals/{card['id']}/history")).json()}
    assert {"3rd priority university", "1st priority university", "Sales person", "Campaign ID"} <= labels

    lost = (await client.patch(f"/api/crm/leads/{body['id']}", json={"status": "Lost"})).json()
    assert lost["status"] == "Lost"
    await client.delete(f"/api/crm/leads/{body['id']}")
