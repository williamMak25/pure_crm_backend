"""Import an Odoo pipeline export (.xlsx) into the pipeline."""

from __future__ import annotations

import io
from datetime import datetime
from typing import TYPE_CHECKING, Any

from openpyxl import Workbook

from tests.conftest import ADMIN, CONSULTANT
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient

HEADER = [
    "Company", "Created on", "Opportunity", "Contact", "Contact Name", "Email", "Phone", "Salesperson",
    "Consulted by", "Priority", "Stage", "Selected University", "Probability", "Lost Reason", "Intake", "Tags",
]  # fmt: skip


def xlsx(rows: list[dict[str, Any]], header: list[str] = HEADER) -> bytes:
    book = Workbook()
    sheet = book.active
    sheet.append(header)
    for row in rows:
        sheet.append([row.get(h) for h in header])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


async def upload(client: AsyncTestClient[Litestar], content: bytes, *, dry_run: bool) -> Any:
    return await client.post(
        "/api/crm/pipeline/import",
        params={"dryRun": str(dry_run).lower()},
        files={"data": ("odoo.xlsx", content, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )


async def test_odoo_import_maps_stages_people_and_universities(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    tag = unique("odoo").replace(" ", "")
    seller, uni = f"Seller {tag}", f"Uni {tag}"
    rows = [
        {"Opportunity": f"A {tag}", "Contact Name": f"A {tag}", "Contact": f"A {tag}", "Email": f"a{tag}@x.test",
         "Salesperson": seller, "Stage": "Marketing Qualified", "Created on": datetime(2026, 11, 30, 14, 23),
         "Selected University": uni, "Intake": "Jan 2027", "Tags": "Ads", "Probability": 0.03},
        {"Tags": f"KS{tag}"},  # Odoo's extra tag line: skipped
        {"Opportunity": f"B {tag}", "Contact Name": f"B {tag}", "Contact": f"Parent {tag}", "Phone": 959123,
         "Salesperson": seller, "Stage": "Offer Letter", "Selected University": uni.upper()},
        {"Opportunity": f"C {tag}", "Contact Name": f"C {tag}", "Salesperson": "test sales", "Stage": "Payment",
         "Lost Reason": "Chose another agent"},
        {"Opportunity": f"D {tag}", "Contact Name": f"D {tag}", "Stage": "Something Odd"},
    ]  # fmt: skip
    content = xlsx(rows)

    preview = await upload(client, content, dry_run=True)
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["dryRun"] and body["rows"] == 4 and body["created"] == 4 and body["newContacts"] == 4
    assert body["stages"] == {"New": 2, "Qualified": 1, "Won": 1}
    assert body["newSalespeople"] == [seller] and body["newUniversities"] == [uni]
    assert len(body["warnings"]) == 1 and "Something Odd" in body["warnings"][0]
    # The preview saved nothing.
    search = await client.get("/api/crm/search", params={"q": tag})
    assert search.json()["hits"] == []

    done = (await upload(client, content, dry_run=False)).json()
    assert not done["dryRun"] and done["created"] == 4
    stages = {s["name"]: s for s in (await client.get("/api/crm/pipeline")).json()}
    deal_a = next(d for d in stages["New"]["deals"] if d["name"] == f"A {tag}")
    a = (await client.get(f"/api/crm/deals/{deal_a['id']}")).json()
    assert a["owner"]["name"] == seller and a["university"]["name"] == uni and a["intake"] == "Jan 2027"
    assert a["email"] == f"a{tag}@x.test" and a["tags"] == []  # only the client's columns
    assert a["openedAt"].startswith("2026-11-30T07:53")  # 14:23 in Yangon (UTC+6:30)
    log = (await client.get(f"/api/crm/deals/{a['id']}/history")).json()
    assert any("Imported from Odoo (stage: Marketing Qualified)" in str(e) for e in log)
    deal_c = next(d for d in stages["Won"]["deals"] if d["name"] == f"C {tag}")
    c = (await client.get(f"/api/crm/deals/{deal_c['id']}")).json()
    assert c["owner"]["name"] == "Test Sales" and c["lostReason"] == "Chose another agent"
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    assert seller in people  # added by name only

    # Importing the same file again adds nothing.
    again = (await upload(client, content, dry_run=False)).json()
    assert again["created"] == 0 and again["skipped"] == 4 and again["newSalespeople"] == []


async def test_odoo_import_rejects_other_files(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    assert (await upload(client, b"not excel", dry_run=True)).status_code == 400
    wrong = await upload(client, xlsx([{"Name": "x"}], header=["Name"]), dry_run=True)
    assert wrong.status_code == 400 and "Opportunity" in wrong.json()["message"]
    assert (await upload(client, xlsx([]), dry_run=True)).status_code == 400  # no rows


async def test_intake_and_lost_reason_are_editable(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    stage = (await client.get("/api/crm/pipeline")).json()[0]
    deal = (await client.post(f"/api/crm/pipeline/{stage['id']}/deals", json={"name": unique("Edit")})).json()
    updated = await client.patch(f"/api/crm/deals/{deal['id']}", json={"intake": "Sep 2027", "lostReason": "Budget"})
    assert updated.status_code == 200 and updated.json()["intake"] == "Sep 2027"
    assert updated.json()["lostReason"] == "Budget"
    log = (await client.get(f"/api/crm/deals/{deal['id']}/history")).json()
    assert any("Intake" in str(e) for e in log)


async def test_odoo_import_needs_crm_create(client: AsyncTestClient[Litestar]) -> None:
    await login(client, CONSULTANT)
    denied = await upload(client, xlsx([{"Opportunity": "X", "Stage": "Payment"}]), dry_run=True)
    assert denied.status_code == 403
