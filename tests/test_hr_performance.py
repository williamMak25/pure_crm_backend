"""HR performance: monthly KPI targets with automatic actuals, scores, and quarterly reviews."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.domain.hr.performance import achievement, band
from tests.conftest import ADMIN, MANAGER, SALES, use_company
from tests.test_auth import login
from tests.test_crm import unique
from tests.test_crm_pipeline_features import today

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


def test_achievement_and_bands() -> None:
    assert achievement(8, 10, True) == 0.8
    assert achievement(30, 10, True) == 1.2  # capped
    assert achievement(None, 10, True) is None  # nothing to measure
    assert achievement(1, 2, False) == 1.2  # fewer late days than allowed
    assert achievement(4, 2, False) == 0.5
    assert achievement(0, 0, False) == 1.0 and achievement(1, 0, False) == 0
    assert (band(100), band(85), band(50), band(None)) == ("Exceeds", "Meets", "Below", None)


async def test_kpis_scorecards_and_reviews(client: AsyncTestClient[Litestar]) -> None:
    now = today()
    month, day = now.strftime("%Y-%m"), now.date().isoformat()
    quarter = f"{now.year}-Q{(now.month - 1) // 3 + 1}"

    # An employee linked to the Sales user's account, and one without an account.
    me = await login(client, SALES)
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    seller = (await client.post("/api/hr/employees", json={"name": unique("Seller"), "userId": me["id"]})).json()
    other = (await client.post("/api/hr/employees", json={"name": unique("Other")})).json()
    await client.post("/api/hr/attendance", json={"employeeId": seller["id"], "date": day, "status": "Late"})

    # The Sales user converts two leads; one is won for 5,000,000 and the other lost.
    await login(client, SALES)
    deals = []
    for name in ("Won", "Lost"):
        lead = (await client.post("/api/crm/leads", json={"name": unique(name)})).json()
        deals.append(
            (await client.patch(f"/api/crm/leads/{lead['id']}", json={"status": "Qualified"})).json()["dealId"]
        )
    await client.patch(f"/api/crm/deals/{deals[0]}", json={"amount": 5000000})
    assert (await client.patch(f"/api/crm/deals/{deals[0]}", json={"status": "Won"})).status_code == 200
    assert (await client.patch(f"/api/crm/deals/{deals[1]}", json={"status": "Lost"})).status_code == 200
    # Marketing can't set targets.
    body = {"targets": [{"metric": "deals_won", "target": 2, "weight": 100}]}
    assert (
        await client.put(f"/api/hr/performance/targets/{seller['id']}", params={"month": month}, json=body)
    ).status_code == 403

    await login(client, ADMIN)
    metrics = {x["key"]: x for x in (await client.get("/api/hr/performance/metrics")).json()}
    assert metrics["late_days"]["higherIsBetter"] is False and metrics["deals_won"]["needsAccount"] is True
    url = f"/api/hr/performance/targets/{seller['id']}"
    bad = {"targets": [{"metric": "deals_won", "target": 2, "weight": 50}]}
    assert (await client.put(url, params={"month": month}, json=bad)).status_code == 400
    unknown = {"targets": [{"metric": "smiles", "target": 2, "weight": 100}]}
    assert (await client.put(url, params={"month": month}, json=unknown)).status_code == 400

    targets = {
        "targets": [
            {"metric": "deals_won", "target": 2, "weight": 40},  # 1 of 2 -> 50%
            {"metric": "won_amount", "target": 4000000, "weight": 30},  # 125% -> capped 120%
            {"metric": "win_rate", "target": 50, "weight": 20},  # 1 of 2 decided = 50% -> 100%
            {"metric": "late_days", "target": 2, "weight": 10},  # 1 late day -> 200% -> capped 120%
        ]
    }
    card = await client.put(url, params={"month": month}, json=targets)
    assert card.status_code == 200, card.text
    lines = {line["metric"]: line for line in card.json()["lines"]}
    assert (lines["deals_won"]["actual"], lines["deals_won"]["achievement"]) == (1, 50)
    assert (lines["won_amount"]["actual"], lines["won_amount"]["achievement"]) == (5000000, 120)
    assert (lines["win_rate"]["actual"], lines["win_rate"]["achievement"]) == (50, 100)
    assert (lines["late_days"]["actual"], lines["late_days"]["achievement"]) == (1, 120)
    score = 0.4 * 50 + 0.3 * 120 + 0.2 * 100 + 0.1 * 120
    assert card.json()["score"] == score == 88 and card.json()["band"] == "Meets"

    # A CRM KPI can't be measured without a Login Account: it doesn't count towards the score.
    other_url = f"/api/hr/performance/targets/{other['id']}"
    mixed = {
        "targets": [
            {"metric": "deals_won", "target": 2, "weight": 50},
            {"metric": "absent_days", "target": 0, "weight": 50},
        ]
    }
    other_card = (await client.put(other_url, params={"month": month}, json=mixed)).json()
    assert {line["metric"]: line["actual"] for line in other_card["lines"]} == {
        "deals_won": None,
        "absent_days": 0,
    } and other_card["score"] == 100

    summaries = {
        s["employee"]["id"]: s
        for s in (await client.get("/api/hr/performance/scorecards", params={"month": month})).json()
    }
    assert summaries[seller["id"]]["score"] == score and summaries[seller["id"]]["targets"] == 4

    trend = (await client.get("/api/hr/performance/trend", params={"month": month, "months": 3})).json()
    assert len(trend["months"]) == 3 and trend["months"][-1] == month
    seller_series = next(x for x in trend["employees"] if x["employee"]["id"] == seller["id"])
    assert seller_series["scores"][-1] == score and trend["team"][-1] is not None

    # Copy the month's targets forward.
    next_month = f"{now.year + now.month // 12}-{now.month % 12 + 1:02d}"
    copied = (
        await client.post("/api/hr/performance/targets/copy", json={"fromMonth": month, "toMonth": next_month})
    ).json()
    assert copied["employees"] >= 2
    nxt = (await client.get(f"/api/hr/performance/scorecards/{seller['id']}", params={"month": next_month})).json()
    assert len(nxt["lines"]) == 4

    # Quarterly review: 70% the quarter's KPI score (its months with targets) + 30% the manager's ratings.
    review_url = f"/api/hr/performance/reviews/{seller['id']}"
    ratings = dict.fromkeys(["Quality of work", "Teamwork", "Communication", "Reliability"], 4)
    draft = (
        await client.put(review_url, params={"quarter": quarter}, json={"ratings": ratings, "comments": "Good"})
    ).json()
    assert draft["status"] == "Draft" and draft["managerRating"] == 80
    incomplete = await client.post(f"{review_url}/submit", params={"quarter": quarter})
    assert incomplete.status_code == 400 and "Initiative" in incomplete.json()["message"]

    await login(client, SALES)
    use_company(client, "PURE Education")
    assert (await client.get(review_url, params={"quarter": quarter})).status_code == 404  # not submitted yet
    assert (await client.get("/api/hr/performance/reviews", params={"quarter": quarter})).json() == []

    await login(client, ADMIN)
    await client.put(
        review_url, params={"quarter": quarter}, json={"ratings": {**ratings, "Initiative": 4}, "comments": "Good"}
    )
    submitted = (await client.post(f"{review_url}/submit", params={"quarter": quarter})).json()
    kpi = submitted["kpiScore"]
    assert submitted["status"] == "Submitted" and kpi is not None
    assert submitted["finalScore"] == round(0.7 * kpi + 0.3 * 80, 1)
    again = await client.put(review_url, params={"quarter": quarter}, json={"ratings": ratings})
    assert again.status_code == 400  # an edit must still rate every competency

    # The employee sees their own scorecard and submitted review, and is notified; not anyone else's.
    await login(client, SALES)
    use_company(client, "PURE Education")
    own_trend = (await client.get("/api/hr/performance/trend", params={"month": month})).json()
    assert [x["employee"]["id"] for x in own_trend["employees"]] == [seller["id"]]
    mine = (await client.get("/api/hr/performance/scorecards", params={"month": month})).json()
    assert [s["employee"]["id"] for s in mine] == [seller["id"]]
    other_scorecard = await client.get(f"/api/hr/performance/scorecards/{other['id']}", params={"month": month})
    assert other_scorecard.status_code == 404
    own_review = (await client.get(review_url, params={"quarter": quarter})).json()
    assert own_review["finalScore"] == submitted["finalScore"] and own_review["comments"] == "Good"
    notes = (await client.get("/api/notifications")).json()["items"]
    assert any(n["title"].endswith("performance review is ready") for n in notes)
    assert own_review["history"] == []

    # HR edits the submitted review: the earlier version is kept, the scores are worked out again.
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    all_fives = dict.fromkeys([*ratings, "Initiative"], 5)
    edited = await client.put(review_url, params={"quarter": quarter}, json={"ratings": all_fives, "comments": "Great"})
    assert edited.status_code == 200, edited.text
    edited = edited.json()
    assert edited["status"] == "Submitted" and edited["managerRating"] == 100 and edited["comments"] == "Great"
    assert edited["finalScore"] == round(0.7 * kpi + 0.3 * 100, 1)
    [first] = edited["history"]
    assert (first["version"], first["finalScore"], first["comments"]) == (1, submitted["finalScore"], "Good")
    assert first["managerRating"] == 80 and first["reviewer"] == "Test Admin"
    twice = (
        await client.put(review_url, params={"quarter": quarter}, json={"ratings": {**all_fives, "Teamwork": 3}})
    ).json()
    assert [v["version"] for v in twice["history"]] == [2, 1] and twice["history"][0]["comments"] == "Great"
    assert twice["canEditSubmitted"] is True

    # Only Super Admin and Manager may edit a submitted review; the HR role (also an approver) may not.
    from app.cli.commands import _create_user
    from app.config import alchemy

    hr_user = (f"{unique('hrrole').replace(' ', '.').lower()}@test.local", "HrRole123!")
    async with alchemy.get_session() as session:
        await _create_user(session, hr_user[0], "Test HR", hr_user[1], "HR", ("pure-education",))
        await session.commit()
    await login(client, hr_user)
    use_company(client, "PURE Education")
    assert (await client.get(review_url, params={"quarter": quarter})).json()["canEditSubmitted"] is False
    refused = await client.put(review_url, params={"quarter": quarter}, json={"ratings": all_fives})
    assert refused.status_code == 403
    await login(client, MANAGER)
    use_company(client, "PURE Education")
    by_manager = await client.put(review_url, params={"quarter": quarter}, json={"ratings": all_fives})
    assert by_manager.status_code == 200 and by_manager.json()["canEditSubmitted"] is True

    await login(client, SALES)
    use_company(client, "PURE Education")
    notes = (await client.get("/api/notifications")).json()["items"]
    assert any(n["title"].endswith("performance review was updated") for n in notes)
    assert (await client.get(review_url, params={"quarter": quarter})).json()["history"] == []  # HR only


async def test_custom_kpis_and_manual_actuals(client: AsyncTestClient[Litestar]) -> None:
    from app.cli.commands import _create_user
    from app.config import alchemy

    month = today().strftime("%Y-%m")
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    worker = (await client.post("/api/hr/employees", json={"name": unique("Writer")})).json()

    # Super Admin and Manager add the company's own KPIs; the HR role (another approver) can't.
    hr_user = (f"{unique('hrkpi').replace(' ', '.').lower()}@test.local", "HrKpi123!")
    async with alchemy.get_session() as session:
        await _create_user(session, hr_user[0], "Test HR KPI", hr_user[1], "HR", ("pure-education",))
        await session.commit()
    await login(client, hr_user)
    use_company(client, "PURE Education")
    assert (await client.post("/api/hr/performance/metrics", json={"label": "Nope"})).status_code == 403
    await login(client, MANAGER)
    use_company(client, "PURE Education")
    label = unique("Articles written")
    made = await client.post("/api/hr/performance/metrics", json={"label": label, "unit": "count"})
    assert made.status_code == 201, made.text
    key = made.json()["key"]
    assert key.startswith("custom_") and made.json()["custom"] is True and made.json()["group"] == "Custom"
    assert (await client.post("/api/hr/performance/metrics", json={"label": label})).status_code == 400
    renamed = await client.put(f"/api/hr/performance/metrics/{key}", json={"label": f"{label} (blog)"})
    assert renamed.json()["label"] == f"{label} (blog)"
    assert key in {x["key"] for x in (await client.get("/api/hr/performance/metrics")).json()}

    targets = {
        "targets": [
            {"metric": key, "target": 10, "weight": 50},
            {"metric": "activities_on_time", "target": 95, "weight": 50},
        ]
    }
    url = f"/api/hr/performance/targets/{worker['id']}"
    card = (await client.put(url, params={"month": month}, json=targets)).json()
    # Nothing measured yet: no score, and none of the weight counts.
    assert card["score"] is None and card["measuredWeight"] == 0

    # A typed-in actual: 12 of 10 articles = 120%. The score rests on that half of the weight.
    actual_url = f"/api/hr/performance/actuals/{worker['id']}"
    card = (await client.put(actual_url, params={"month": month}, json={"metric": key, "actual": 12})).json()
    line = next(x for x in card["lines"] if x["metric"] == key)
    assert (line["actual"], line["achievement"], line["manual"], line["custom"]) == (12, 120, True, True)
    assert card["score"] == 120 and card["measuredWeight"] == 50
    # An automatic KPI can be overridden too, then handed back to the system.
    card = (
        await client.put(actual_url, params={"month": month}, json={"metric": "activities_on_time", "actual": 90})
    ).json()
    assert card["measuredWeight"] == 100 and next(x for x in card["lines"] if x["manual"] and not x["custom"])
    card = (await client.put(actual_url, params={"month": month}, json={"metric": "activities_on_time"})).json()
    assert card["measuredWeight"] == 50
    # Saving the targets again keeps the typed-in actual.
    card = (await client.put(url, params={"month": month}, json=targets)).json()
    assert next(x for x in card["lines"] if x["metric"] == key)["actual"] == 12
    missing = await client.put(actual_url, params={"month": month}, json={"metric": "late_days", "actual": 1})
    assert missing.status_code == 400

    await login(client, hr_user)
    use_company(client, "PURE Education")
    assert (await client.put(actual_url, params={"month": month}, json={"metric": key, "actual": 1})).status_code == 403

    await login(client, MANAGER)
    use_company(client, "PURE Education")
    assert (await client.delete(f"/api/hr/performance/metrics/{key}")).status_code == 400  # still a target
    await client.put(url, params={"month": month}, json={"targets": []})
    assert (await client.delete(f"/api/hr/performance/metrics/{key}")).status_code == 204
