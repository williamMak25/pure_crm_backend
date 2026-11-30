"""Pipeline filters, chart totals and saved searches."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from tests.conftest import ADMIN, SALES
from tests.test_auth import login
from tests.test_crm import unique
from tests.test_crm_pipeline_features import today

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def test_filters_and_chart(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    stages = (await client.get("/api/crm/pipeline")).json()
    people = {p["name"]: p for p in (await client.get("/api/crm/people")).json()}
    tag = unique("tag")
    day = today().date()

    async def card(stage: int, **body: object) -> dict:
        created = await client.post(
            f"/api/crm/pipeline/{stages[stage]['id']}/deals", json={"name": unique("Filter"), "tags": [tag], **body}
        )
        assert created.status_code == 201, created.text
        return created.json()

    mine = await card(0, socialMediaLink="https://www.facebook.com/a", followUpDate=day.isoformat(), amount=100)
    sales = await card(
        1,
        owner=people["Test Sales"]["id"],
        socialMediaLink="https://instagram.com/b",
        followUpDate=(day - timedelta(days=3)).isoformat(),
        amount=50,
        rating=3,
    )
    plain = await card(1, amount=25)
    ours = {mine["id"], sales["id"], plain["id"]}

    async def ids(**params: object) -> set[str]:
        board = await client.get("/api/crm/pipeline", params={"tag": tag, **params})
        assert board.status_code == 200, board.text
        return {d["id"] for s in board.json() for d in s["deals"]} & ours

    assert await ids() == ours
    assert await ids(owner="me") == {mine["id"], plain["id"]}
    assert await ids(owner=[people["Test Sales"]["id"]]) == {sales["id"]}
    assert await ids(followUp="today") == {mine["id"]}
    assert await ids(followUp=["today", "overdue"]) == {mine["id"], sales["id"]}  # same field: OR
    assert await ids(followUp="none") == {plain["id"]}
    assert await ids(platform="instagram") == {sales["id"]}
    assert await ids(platform="none") == {plain["id"]}
    assert await ids(priority=3) == {sales["id"]}
    assert await ids(owner="me", followUp="today") == {mine["id"]}  # different fields: AND
    assert await ids(q=mine["name"]) == {mine["id"]}
    only_second = (await client.get("/api/crm/pipeline", params={"tag": tag, "stage": stages[1]["id"]})).json()
    assert [s["id"] for s in only_second] == [stages[1]["id"]]
    bad = await client.get("/api/crm/pipeline", params={"followUp": "someday"})
    assert bad.status_code == 400

    # Chart: same filters; stage on x, one series per sales person.
    stats = (
        await client.get(
            "/api/crm/deals/stats", params={"tag": tag, "groupBy": ["stage", "owner"], "measure": "amount"}
        )
    ).json()
    assert stats["deals"] == 3
    assert [g["label"] for g in stats["groups"]] == [stages[0]["name"], stages[1]["name"]]
    by_series = {s["label"]: s["values"] for s in stats["series"]}
    assert by_series == {"Test Admin": [100, 25], "Test Sales": [0, 50]}
    count = (await client.get("/api/crm/deals/stats", params={"tag": tag, "groupBy": "platform"})).json()
    assert {g["label"]: v for g, v in zip(count["groups"], count["series"][0]["values"], strict=True)} == {
        "Facebook": 1,
        "Instagram": 1,
        "No link": 1,
    }
    monthly = (await client.get("/api/crm/deals/stats", params={"tag": tag, "groupBy": "followup:month"})).json()
    assert monthly["groups"][-1]["label"] == "No date"
    assert (await client.get("/api/crm/deals/stats", params={"measure": "volume"})).status_code == 400

    for c in (mine, sales, plain):
        await client.delete(f"/api/crm/deals/{c['id']}")


async def test_saved_searches_are_private(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    saved = await client.post(
        "/api/crm/saved-filters",
        json={"page": "pipeline", "name": "My follow-ups", "query": "?owner=me&followUp=today"},
    )
    assert saved.status_code == 201, saved.text
    again = await client.post(
        "/api/crm/saved-filters", json={"page": "pipeline", "name": "my follow-ups", "query": "owner=me"}
    )
    assert again.json()["id"] == saved.json()["id"] and again.json()["query"] == "owner=me"  # same name: replaced
    mine = (await client.get("/api/crm/saved-filters", params={"page": "pipeline"})).json()
    assert [f["name"] for f in mine] == ["my follow-ups"]
    await client.post("/api/auth/logout")

    await login(client, SALES)
    assert (await client.get("/api/crm/saved-filters", params={"page": "pipeline"})).json() == []
    assert (await client.delete(f"/api/crm/saved-filters/{saved.json()['id']}")).status_code == 404
    await client.post("/api/auth/logout")

    await login(client, ADMIN)
    assert (await client.delete(f"/api/crm/saved-filters/{saved.json()['id']}")).status_code == 204
