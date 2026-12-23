"""The Contact List and the pipeline share one contact, with student details and parent / emergency contacts."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.conftest import ADMIN, SALES
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def _contact_list(client: AsyncTestClient[Litestar], search: str) -> list[dict]:
    return (await client.get("/api/crm/contacts", params={"search": search, "pageSize": 100})).json()["items"]


async def test_pipeline_contacts_are_in_the_contact_list(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    name = unique("Piper")
    lead = (await client.post("/api/crm/leads", json={"name": name, "phone": "09 111 222"})).json()
    assert await _contact_list(client, name) == []  # an open lead isn't a contact yet

    converted = (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()
    [row] = await _contact_list(client, name)
    assert row["id"] == lead["id"] and row["pipeline"]["dealId"] == converted["dealId"]
    assert row["pipeline"]["stage"]
    assert (await _contact_list(client, "09 111 222"))[0]["id"] == lead["id"]  # search by phone

    # One record: editing it in the Contact List changes the lead and its card.
    renamed = await client.patch(f"/api/crm/contacts/{lead['id']}", json={"name": f"{name} Jr", "email": "p@x.io"})
    assert renamed.status_code == 200, renamed.text
    assert (await client.get(f"/api/crm/leads/{lead['id']}")).json()["email"] == "p@x.io"
    assert (await client.get(f"/api/crm/deals/{converted['dealId']}")).json()["contactId"] == lead["id"]

    # The delete warning lists what goes with the contact; deleting takes the card along.
    await client.post(f"/api/crm/deals/{converted['dealId']}/messages", json={"kind": "note", "body": "Called"})
    await client.put(
        f"/api/crm/contacts/{lead['id']}/profile", json={"people": [{"name": "Mum", "relationship": "Mother"}]}
    )
    usage = (await client.get(f"/api/crm/contacts/{lead['id']}/usage")).json()
    assert [c["dealId"] for c in usage["cards"]] == [converted["dealId"]]
    assert (usage["notes"], usage["people"], usage["invoices"], usage["canDelete"]) == (1, 1, 0, True)
    assert (await client.delete(f"/api/crm/contacts/{lead['id']}")).status_code == 204
    assert (await client.get(f"/api/crm/deals/{converted['dealId']}")).status_code == 404
    assert await _contact_list(client, name) == []


async def test_contacts_on_sales_records_cant_be_deleted(client: AsyncTestClient[Litestar]) -> None:
    from datetime import date
    from decimal import Decimal

    from app.config import alchemy
    from app.db import models as m

    await login(client, ADMIN)
    student = (await client.post("/api/crm/contacts", json={"name": unique("Customer")})).json()
    async with alchemy.get_session() as session:
        contact = await session.get(m.Contact, student["id"])
        session.add(
            m.Quotation(
                business_id=contact.business_id,
                contact_id=contact.id,
                quotation_no=unique("Q"),
                quote_date=date(2026, 12, 1),
                total=Decimal("100"),
            )
        )
        await session.commit()
    usage = (await client.get(f"/api/crm/contacts/{student['id']}/usage")).json()
    assert usage["quotations"] == 1 and usage["canDelete"] is False
    refused = await client.delete(f"/api/crm/contacts/{student['id']}")
    assert refused.status_code == 409 and "1 quotation" in refused.json()["message"]


async def test_student_details_and_parents(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    student = (await client.post("/api/crm/contacts", json={"name": unique("Student")})).json()
    url = f"/api/crm/contacts/{student['id']}/profile"
    blank = (await client.get(url)).json()
    assert blank["people"] == [] and blank["dateOfBirth"] is None and blank["pipeline"] is None

    body = {
        "dateOfBirth": "2006-04-12",
        "gender": "Female",
        "nationality": "Myanmar",
        "passportNo": " MA123456 ",
        "address": "Yangon",
        "education": "Grade 12, BEHS 1",
        "notes": "Prefers Australia",
        "people": [
            {"name": "U Mya", "relationship": "Father", "phone": "09 555", "isEmergency": True},
            {"name": "Daw Hla", "relationship": "Mother", "email": "hla@example.com"},
        ],
    }
    saved = await client.put(url, json=body)
    assert saved.status_code == 200, saved.text
    profile = saved.json()
    assert profile["passportNo"] == "MA123456" and profile["education"] == "Grade 12, BEHS 1"
    assert [(p["name"], p["relationship"], p["isEmergency"]) for p in profile["people"]] == [
        ("U Mya", "Father", True),
        ("Daw Hla", "Mother", False),
    ]
    # Saving again replaces the list.
    again = (await client.put(url, json={**body, "people": body["people"][1:]})).json()
    assert [p["name"] for p in again["people"]] == ["Daw Hla"]
    bad = await client.put(url, json={"people": [{"name": "X", "relationship": "Boss"}]})
    assert bad.status_code == 400 and "Boss" in bad.json()["message"]

    # Read-only CRM roles can see it but not change it.
    await login(client, SALES)
    assert (await client.get(url)).status_code == 200
