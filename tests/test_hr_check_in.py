"""Employee self check-in / check-out, Late after start + grace, and automatic Absent for days without check-in."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import update

from tests.conftest import ADMIN, use_company
from tests.test_auth import login
from tests.test_crm import unique
from tests.test_crm_pipeline_features import today

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient

EVERY_DAY = [1, 2, 3, 4, 5, 6, 7]


async def _staff_employee(client: AsyncTestClient[Litestar], **body: object) -> tuple[dict, tuple[str, str]]:
    """An employee with a new Marketing login (HR's "Create new login")."""
    email = f"{unique('chk').replace(' ', '.').lower()}@test.local"
    employee = (await client.post("/api/hr/employees", json={"name": unique("Checker"), "email": email, **body})).json()
    created = (await client.post(f"/api/hr/employees/{employee['id']}/login")).json()
    return employee, (email, created["temporaryPassword"])


async def _settings(client: AsyncTestClient[Litestar], **changes: object) -> dict:
    body = {"workStart": "09:00", "graceMinutes": 10, "workDays": EVERY_DAY, "selfCheckIn": True, "autoAbsent": True}
    response = await client.put("/api/hr/attendance/settings", json={**body, **changes})
    assert response.status_code == 200, response.text
    return response.json()


async def test_check_in_and_out(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    defaults = (await client.get("/api/hr/attendance/settings")).json()
    assert (defaults["workStart"], defaults["graceMinutes"]) == ("09:00", 10)
    employee, account = await _staff_employee(client, joinDate="2025-01-01")
    # Start at 23:59 so checking in now (before 23:59) is on time.
    await _settings(client, workStart="23:59", graceMinutes=0)

    await login(client, account)
    card = (await client.get("/api/hr/attendance/today")).json()
    assert card["employee"]["id"] == employee["id"] and card["attendance"] is None and card["lateAfter"] == "23:59"
    assert (await client.put("/api/hr/attendance/settings", json={**card["settings"]})).status_code == 403
    assert (await client.post("/api/hr/attendance/check-out")).status_code == 400  # not checked in yet

    checked = (await client.post("/api/hr/attendance/check-in")).json()
    assert checked["attendance"]["status"] == "Present" and checked["attendance"]["source"] == "Self"
    assert checked["attendance"]["checkIn"] == checked["now"]
    assert (await client.post("/api/hr/attendance/check-in")).status_code == 409
    out = (await client.post("/api/hr/attendance/check-out")).json()
    assert out["attendance"]["checkOut"] is not None
    assert (await client.post("/api/hr/attendance/check-out")).status_code == 409
    mine = (await client.get("/api/hr/attendance")).json()["items"]
    assert [a["source"] for a in mine] == ["Self"]


async def test_late_after_start_and_grace(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    _, account = await _staff_employee(client, joinDate="2025-01-01")
    await _settings(client, workStart="00:00", graceMinutes=0)  # any time after midnight is late
    await login(client, account)
    late = (await client.post("/api/hr/attendance/check-in")).json()
    assert late["attendance"]["status"] == ("Present" if late["now"] == "00:00" else "Late")


async def test_automatic_absent(client: AsyncTestClient[Litestar]) -> None:
    from app.config import alchemy
    from app.db import models as m

    await login(client, ADMIN)
    use_company(client, "PURE Education")
    await _settings(client)
    linked, _ = await _staff_employee(client, joinDate="2025-01-01")
    no_login = (
        await client.post("/api/hr/employees", json={"name": unique("NoLogin"), "joinDate": "2025-01-01"})
    ).json()
    day = today().date()
    # Automatic Absent has been on for five days; the linked employee was on approved leave two days ago.
    async with alchemy.get_session() as session:
        await session.execute(update(m.AttendanceSettings).values(auto_absent_since=day - timedelta(days=5)))
        await session.commit()
    annual = next(t["id"] for t in (await client.get("/api/hr/leaves/types")).json() if t["name"] == "Annual Leave")
    two_days_ago = (day - timedelta(days=2)).isoformat()
    leave = (
        await client.post(
            "/api/hr/leaves",
            json={
                "employeeId": linked["id"],
                "leaveTypeId": annual,
                "startDate": two_days_ago,
                "endDate": two_days_ago,
            },
        )
    ).json()
    approved = await client.post(f"/api/hr/leaves/{leave['id']}/approve")
    assert approved.status_code == 200, approved.text

    rows = (await client.get("/api/hr/attendance", params={"employee": linked["id"], "pageSize": 100})).json()["items"]
    by_day = {r["date"]: (r["status"], r["source"]) for r in rows}
    expected_absent = {(day - timedelta(days=n)).isoformat() for n in (1, 3, 4, 5)}
    assert {d for d, (status, source) in by_day.items() if (status, source) == ("Absent", "Auto")} == expected_absent
    assert by_day[two_days_ago] == ("On Leave", "Leave")
    assert day.isoformat() not in by_day  # today isn't over yet
    # Employees without a login are HR's to mark.
    none = (await client.get("/api/hr/attendance", params={"employee": no_login["id"]})).json()
    assert none["total"] == 0
    # Reading again adds nothing twice.
    again = (await client.get("/api/hr/attendance", params={"employee": linked["id"], "pageSize": 100})).json()
    assert again["total"] == len(rows)

    # HR corrects an automatic Absent: the row becomes HR's.
    absent = next(r for r in rows if r["source"] == "Auto")
    fixed = (await client.patch(f"/api/hr/attendance/{absent['id']}", json={"status": "Present"})).json()
    assert (fixed["status"], fixed["source"]) == ("Present", "HR")
    await _settings(client, autoAbsent=False)


async def test_monthly_register(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    await _settings(client, workDays=[1, 2, 3, 4, 5])
    employee, account = await _staff_employee(client, joinDate="2025-01-01")
    other = (await client.post("/api/hr/employees", json={"name": unique("Other"), "joinDate": "2025-01-01"})).json()
    for day, status in (("2025-03-03", "Present"), ("2025-03-04", "Late"), ("2025-03-05", "Absent")):
        body = {"employeeId": employee["id"], "date": day, "status": status, "checkIn": "09:00", "checkOut": "17:30"}
        assert (await client.post("/api/hr/attendance", json=body)).status_code == 201

    register = (
        await client.get("/api/hr/attendance/register", params={"month": "2025-03", "search": employee["name"]})
    ).json()
    assert register["month"] == "2025-03" and len(register["days"]) == 31
    assert register["days"][0] == {"date": "2025-03-01", "workDay": False}  # a Saturday
    assert register["days"][2]["workDay"] is True
    [row] = register["rows"]
    assert row["employeeId"] == employee["id"]
    assert [d["status"] if d else None for d in row["days"][2:6]] == ["Present", "Late", "Absent", None]
    assert row["days"][2]["hours"] == 8.5
    assert (row["present"], row["late"], row["absent"], row["onLeave"]) == (1, 1, 1, 0)
    assert (await client.get("/api/hr/attendance/register", params={"month": "2025-13"})).status_code == 400

    # An employee sees only their own row.
    await login(client, account)
    mine = (await client.get("/api/hr/attendance/register", params={"month": "2025-03"})).json()
    assert [r["employeeId"] for r in mine["rows"]] == [employee["id"]]
    assert other["id"] not in {r["employeeId"] for r in mine["rows"]}
