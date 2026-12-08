"""Lead statuses and Won / Lost, Consultants tab members, name-only sales people, activity notifications,
the Follow-up tab's overdue items and the Leads table's column filters."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from app.lib.email import outbox
from tests.conftest import ADMIN, SALES, use_company
from tests.test_auth import login
from tests.test_crm import unique
from tests.test_crm_pipeline_features import today

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


STATUS_ORDER = ["Qualified", "Unqualified", "Open", "Won", "Lost"]


async def _board_ids(client: AsyncTestClient[Litestar]) -> set[str]:
    return {d["id"] for s in (await client.get("/api/crm/pipeline")).json() for d in s["deals"]}


async def test_won_lost_and_unqualified(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    stages = {s["name"]: s for s in (await client.get("/api/crm/pipeline")).json()}
    lead = (await client.post("/api/crm/leads", json={"name": unique("Status")})).json()
    assert lead["status"] == "Open"

    converted = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()
    deal_id = converted["dealId"]
    assert converted["status"] == "Qualified" and deal_id in await _board_ids(client)
    assert (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Open"})).status_code == 400

    # Unqualified leads leave the pipeline (and its chart); Qualified brings them back.
    await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Unqualified"})
    assert deal_id not in await _board_ids(client)
    await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})
    assert deal_id in await _board_ids(client)

    # Mark Won on the card: it moves to the Won stage and the lead reads Won.
    won = await client.patch(f"/api/crm/deals/{deal_id}", json={"status": "Won"})
    assert won.status_code == 200, won.text
    assert won.json()["status"] == "Won" and won.json()["stageName"] == "Won"
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["status"] == "Won"
    # Dragging it out of Won reopens it; dragging it back in wins it again.
    await client.patch(f"/api/crm/deals/{deal_id}", json={"stageId": stages["Qualified"]["id"]})
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["status"] == "Qualified"
    await client.patch(f"/api/crm/deals/{deal_id}", json={"stageId": stages["Won"]["id"]})
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["status"] == "Won"

    # Mark Lost: the lead is Lost and the card leaves the board. Restoring from the lead brings it back as Won
    # (it still sits in the Won stage).
    lost = (await client.patch(f"/api/crm/deals/{deal_id}", json={"status": "Lost"})).json()
    assert lost["status"] == "Lost" and deal_id not in await _board_ids(client)
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["status"] == "Lost"
    restored = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()
    assert restored["status"] == "Won" and deal_id in await _board_ids(client)

    history = (await client.get(f"/api/crm/deals/{deal_id}/history")).json()
    statuses = [c["newValue"] for c in reversed(history) if c.get("field") == "status"]
    assert statuses == ["Unqualified", "Qualified", "Won", "Qualified", "Won", "Lost", "Won"]
    await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_consultants_tab_records_are_pickable(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    record = (await client.post("/api/crm/consultants", json={"name": unique("Daw Hla"), "phone": "0911"})).json()
    assert record["userId"]
    people = {p["id"]: p for p in (await client.get("/api/crm/people")).json()}
    person = people[record["userId"]]
    assert person["consultant"] is True and person["canSignIn"] is False and person["name"] == record["name"]
    assert person["role"] == "Consultant"
    # Staff members aren't consultants.
    assert next(p for p in people.values() if p["name"] == "Test Sales")["consultant"] is False

    stages = (await client.get("/api/crm/pipeline")).json()
    card = await client.post(
        f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": unique("Picked"), "consultantId": record["userId"]}
    )
    assert card.status_code == 201, card.text
    lead = (await client.post("/api/crm/leads", json={"name": unique("Owned"), "owner": record["userId"]})).json()
    assert lead["ownerId"] == record["userId"]

    # Renaming the record renames its member; an Inactive record can't be picked any more.
    renamed = unique("Daw Hla Hla")
    await client.patch(f"/api/crm/consultants/{record['id']}", json={"name": renamed, "status": "Inactive"})
    people = {p["id"]: p for p in (await client.get("/api/crm/people")).json()}
    assert people[record["userId"]]["name"] == renamed and people[record["userId"]]["consultant"] is False
    refused = await client.post("/api/crm/leads", json={"name": unique("Nope"), "owner": record["userId"]})
    assert refused.status_code == 400

    # Deleting the record removes its sign-in-less member from the company.
    assert (await client.delete(f"/api/crm/consultants/{record['id']}")).status_code == 204
    assert record["userId"] not in {p["id"] for p in (await client.get("/api/crm/people")).json()}
    await client.delete(f"/api/crm/deals/{card.json()['id']}")
    await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_new_salesperson_by_name_only(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    created = await client.post("/api/crm/people", json={"name": unique("Ko Sales")})
    assert created.status_code == 201, created.text
    person = created.json()
    assert person["role"] == "Staff" and person["canSignIn"] is False and person["consultant"] is False
    assert person["email"].endswith("@no-login.invalid")
    lead = (await client.post("/api/crm/leads", json={"name": unique("Sold"), "salespersonId": person["id"]})).json()
    assert lead["salesperson"] == {"id": person["id"], "name": person["name"]}
    # Nobody can sign in as them.
    assert (await client.post("/api/auth/login", json={"email": person["email"], "password": "x"})).status_code == 401
    await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_activities_are_logged_and_notify_the_assignee(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    stages = (await client.get("/api/crm/pipeline")).json()
    card = (await client.post(f"/api/crm/pipeline/{stages[0]['id']}/deals", json={"name": unique("Act")})).json()
    due = (today().date() - timedelta(days=2)).isoformat()
    activity = await client.post(
        f"/api/crm/deals/{card['id']}/activities",
        json={"kind": "Call", "summary": "Call back", "dueDate": due, "assignedTo": people["Test Sales"]["id"]},
    )
    assert activity.status_code == 201, activity.text
    mine = (
        await client.post(f"/api/crm/deals/{card['id']}/activities", json={"kind": "To Do", "summary": "Mine"})
    ).json()

    history = (await client.get(f"/api/crm/deals/{card['id']}/history")).json()
    planned = next(c for c in history if c["action"] == "activity")
    assert planned["label"] == "To Do planned"
    call = next(c for c in history if c["label"] == "Call planned")
    assert call["newValue"].startswith("Call back · due") and call["newValue"].endswith("Test Sales")

    # Overdue in the Follow-up tab until done.
    follow_ups = (await client.get("/api/crm/follow-ups")).json()
    overdue = [f for f in follow_ups["overdue"] if f["kind"] == "activity" and f["id"] == card["id"]]
    assert len(overdue) == 1 and overdue[0]["dueDate"] == due and overdue[0]["activity"]["summary"] == "Call back"

    # The sales person is notified; nobody is notified about their own activity.
    await client.post("/api/auth/logout")
    await login(client, SALES)
    use_company(client, "PURE Education")
    inbox = (await client.get("/api/notifications")).json()
    note = next(n for n in inbox["items"] if card["name"] in (n["body"] or ""))
    assert note["title"] == "Test Admin assigned you a Call" and not note["read"] and inbox["unread"] >= 1
    assert note["link"] == f"/crm/pipeline?deal={card['id']}&tab=activity"
    assert (await client.post(f"/api/notifications/{note['id']}/read")).status_code == 204
    assert (await client.post("/api/notifications/read-all")).status_code == 204
    assert (await client.get("/api/notifications")).json()["unread"] == 0
    await client.post("/api/auth/logout")

    await login(client, ADMIN)
    use_company(client, "PURE Education")
    assert not [n for n in (await client.get("/api/notifications")).json()["items"] if "Mine" in (n["body"] or "")]
    await client.patch(f"/api/crm/deal-activities/{activity.json()['id']}", json={"done": True})
    follow_ups = (await client.get("/api/crm/follow-ups")).json()
    assert not [f for f in follow_ups["overdue"] if f["kind"] == "activity" and f["id"] == card["id"]]
    assert any(c["label"] == "Call done" for c in (await client.get(f"/api/crm/deals/{card['id']}/history")).json())
    await client.delete(f"/api/crm/deal-activities/{mine['id']}")
    await client.delete(f"/api/crm/deals/{card['id']}")


async def test_leads_column_filters(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    tag = unique("CMP").replace(" ", "")
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    yesterday = (today().date() - timedelta(days=1)).isoformat()
    a = (
        await client.post(
            "/api/crm/leads",
            json={
                "name": f"Aaa {tag}",
                "tags": [tag],
                "salespersonId": people["Test Sales"]["id"],
                "followUpDate": yesterday,
                "socialMediaLink": "https://www.facebook.com/aaa",
            },
        )
    ).json()
    b = (await client.post("/api/crm/leads", json={"name": f"Bbb {tag}", "status": "Unqualified"})).json()

    def ids(response: dict) -> list[str]:
        return [row["id"] for row in response["items"]]

    async def leads(**params: object) -> dict:
        response = await client.get("/api/crm/leads", params={"search": tag, **params})
        assert response.status_code == 200, response.text
        return response.json()

    assert ids(await leads(campaign=tag)) == [a["id"]]
    assert ids(await leads(campaign="none")) == [b["id"]]
    assert ids(await leads(status=["Open", "Unqualified"], sort="name")) == [a["id"], b["id"]]
    assert ids(await leads(sort="-name")) == [b["id"], a["id"]]
    assert ids(await leads(salesperson=people["Test Sales"]["id"])) == [a["id"]]
    assert ids(await leads(salesperson="none")) == [b["id"]]
    assert ids(await leads(followUp="overdue")) == [a["id"]]
    assert ids(await leads(followUp=["today", "none"])) == [b["id"]]
    assert ids(await leads(platform="facebook")) == [a["id"]]
    assert (await client.get("/api/crm/leads", params={"followUp": "soon"})).status_code == 400
    assert (await client.get("/api/crm/leads", params={"sort": "email"})).status_code == 400

    facets = (await client.get("/api/crm/leads/facets")).json()
    assert {"value": tag, "label": tag, "count": 1} in facets["campaign"]
    statuses = [f["value"] for f in facets["status"]]
    assert {"Open", "Unqualified"} <= set(statuses) and statuses == sorted(statuses, key=STATUS_ORDER.index)
    assert any(f["value"] == "overdue" for f in facets["followUp"])
    assert any(f["label"] == "Test Sales" for f in facets["salesperson"])
    for lead in (a, b):
        await client.delete(f"/api/crm/leads/{lead['id']}")


async def test_follow_up_done_is_logged_as_done(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    lead = (await client.post("/api/crm/leads", json={"name": unique("Done")})).json()
    deal_id = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()["dealId"]
    await client.patch(f"/api/crm/deals/{deal_id}", json={"followUpDate": today().date().isoformat()})

    done = (await client.patch(f"/api/crm/deals/{deal_id}", json={"followUpDone": True})).json()
    assert done["followUpDate"] is None
    changes = [
        c for c in (await client.get(f"/api/crm/deals/{deal_id}/history")).json() if c.get("field") == "follow_up_date"
    ]
    assert changes[0]["oldValue"] == today().date().isoformat() and changes[0]["newValue"] == "Done"


async def test_send_message_emails_the_contact(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    lead = (await client.post("/api/crm/leads", json={"name": unique("Mail"), "email": "student@example.com"})).json()
    deal_id = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()["dealId"]
    url = f"/api/crm/deals/{deal_id}/messages"
    outbox.clear()

    sent = await client.post(url, json={"subject": "Your application", "body": "Hello,\nSee you soon."})
    assert sent.status_code == 201, sent.text
    assert sent.json()["recipient"] == "student@example.com"
    [email] = outbox
    assert (email.to, email.subject, email.sender_name) == ("student@example.com", "Your application", "PURE Education")
    assert email.reply_to == ADMIN[0]

    # Nothing is sent (or kept) without a subject or a valid address.
    assert (await client.post(url, json={"body": "Hi"})).status_code == 400
    assert (await client.post(url, json={"subject": "Hi", "body": "Hi", "to": "not-an-email"})).status_code == 400
    assert len(outbox) == 1
