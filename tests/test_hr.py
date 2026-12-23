"""HR & Payroll: employees and salary history, attendance, leave, the monthly payroll run and own-records access."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.domain.hr.controllers import EMPLOYEE_PREFIX
from tests.conftest import ADMIN, CONSULTANT, MANAGER, SALES, use_company
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def _employee(client: AsyncTestClient[Litestar], **body: object) -> dict:
    response = await client.post("/api/hr/employees", json={"name": unique("Emp"), **body})
    assert response.status_code == 201, response.text
    return response.json()


async def test_employees_and_salary_history(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    first = await _employee(client, salary=500000, joinDate="2026-01-05")
    second = await _employee(client)
    auto_id = rf"{EMPLOYEE_PREFIX} - (\d{{3,}})"  # "PE - 001": the next number after the company's highest
    assert re.fullmatch(auto_id, first["employeeNo"]) and first["userId"] is None
    first_no = int(re.fullmatch(auto_id, first["employeeNo"])[1])
    assert second["employeeNo"] == f"PE - {first_no + 1:03d}"
    taken = await client.post("/api/hr/employees", json={"name": "Dup", "employeeNo": first["employeeNo"]})
    assert taken.status_code == 409
    # Typed IDs are put in the format; anything else is refused.
    typed = await _employee(client, employeeNo="pe-9001")
    assert typed["employeeNo"] == "PE - 9001"
    assert (await _employee(client))["employeeNo"] == "PE - 9002"
    renamed = await client.patch(f"/api/hr/employees/{typed['id']}", json={"employeeNo": " 9003 "})
    assert renamed.json()["employeeNo"] == "PE - 9003"
    bad = await client.post("/api/hr/employees", json={"name": "Bad", "employeeNo": "EMP-12"})
    assert bad.status_code == 400 and "PE - 001" in bad.json()["message"]
    assert (await client.get("/api/hr/departments")).status_code == 404  # departments were removed

    # The starting salary and each change are in Salary History; the employee's salary follows.
    raised = await client.post(
        f"/api/hr/employees/{first['id']}/salary",
        json={"newSalary": 600000, "effectiveDate": "2026-07-01", "reason": "Promotion"},
    )
    assert raised.status_code == 201, raised.text
    assert (await client.get(f"/api/hr/employees/{first['id']}")).json()["salary"] == 600000
    history = (await client.get("/api/hr/salary-history", params={"employee": first["id"]})).json()["items"]
    assert [(h["previousSalary"], h["newSalary"], h["reason"]) for h in history] == [
        (500000, 600000, "Promotion"),
        (None, 500000, "Starting salary"),
    ]
    assert history[0]["approvedBy"] == "Test Admin"

    # Roles without HR access are refused; the Manager role may change salaries (HR approve).
    await login(client, SALES)
    assert (await client.get("/api/hr/employees")).status_code == 403
    await login(client, MANAGER)
    same = await client.post(
        f"/api/hr/employees/{first['id']}/salary",
        json={"newSalary": 600000, "effectiveDate": "2026-08-01", "reason": "Adjustment"},
    )
    assert same.status_code == 400

    await login(client, ADMIN)
    assert (await client.delete(f"/api/hr/employees/{second['id']}")).status_code == 204


async def test_leave_requests_balance_and_attendance(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    employee = await _employee(client)
    types = {t["name"]: t for t in (await client.get("/api/hr/leaves/types")).json()}
    assert types["Annual Leave"]["daysPerYear"] == 10 and types["Unpaid Leave"]["isPaid"] is False
    annual = types["Annual Leave"]["id"]

    body = {"employeeId": employee["id"], "leaveTypeId": annual, "startDate": "2026-03-02", "endDate": "2026-03-04"}
    request = (await client.post("/api/hr/leaves", json=body)).json()
    assert request["days"] == 3 and request["status"] == "Pending"
    overlapping = await client.post("/api/hr/leaves", json={**body, "startDate": "2026-03-04", "endDate": "2026-03-05"})
    assert overlapping.status_code == 409

    approved = await client.post(f"/api/hr/leaves/{request['id']}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "Approved" and approved.json()["decidedBy"] == "Test Admin"
    marked = (await client.get("/api/hr/attendance", params={"employee": employee["id"]})).json()["items"]
    assert sorted(a["date"] for a in marked) == ["2026-03-02", "2026-03-03", "2026-03-04"]
    assert {a["status"] for a in marked} == {"On Leave"}
    assert (await client.delete(f"/api/hr/leaves/{request['id']}")).status_code == 400

    balance = {
        b["leaveType"]: b
        for b in (await client.get("/api/hr/leaves/balance", params={"employee": employee["id"], "year": 2026})).json()
    }
    assert (balance["Annual Leave"]["used"], balance["Annual Leave"]["remaining"]) == (3, 7)

    # More than the yearly allowance can't be approved.
    too_long = (
        await client.post("/api/hr/leaves", json={**body, "startDate": "2026-05-04", "endDate": "2026-05-11"})
    ).json()
    refused = await client.post(f"/api/hr/leaves/{too_long['id']}/approve")
    assert refused.status_code == 400 and "7 of 10 days" in refused.json()["message"]
    rejected = await client.post(f"/api/hr/leaves/{too_long['id']}/reject")
    assert rejected.json()["status"] == "Rejected"
    assert (await client.post(f"/api/hr/leaves/{too_long['id']}/approve")).status_code == 400

    half = await client.post(
        "/api/hr/leaves", json={**body, "startDate": "2026-06-01", "endDate": "2026-06-01", "days": 0.5}
    )
    assert half.json()["days"] == 0.5


async def test_attendance_sheet(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    employee = await _employee(client, joinDate="2026-01-01")
    day = "2026-04-06"
    sheet = (await client.get("/api/hr/attendance/sheet", params={"day": day})).json()
    row = next(r for r in sheet if r["employeeId"] == employee["id"])
    assert row["attendance"] is None and row["onLeave"] is None

    saved = await client.post(
        "/api/hr/attendance/sheet",
        json={
            "date": day,
            "entries": [{"employeeId": employee["id"], "status": "Late", "checkIn": "09:40", "checkOut": "17:10"}],
        },
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()[0]["hours"] == 7.5
    # Saving the sheet again replaces the day's row.
    await client.post(
        "/api/hr/attendance/sheet", json={"date": day, "entries": [{"employeeId": employee["id"], "status": "Absent"}]}
    )
    listed = (await client.get("/api/hr/attendance", params={"day": day, "employee": employee["id"]})).json()
    assert listed["total"] == 1 and listed["items"][0]["status"] == "Absent"

    duplicate = await client.post("/api/hr/attendance", json={"employeeId": employee["id"], "date": day})
    assert duplicate.status_code == 409
    backwards = await client.post(
        "/api/hr/attendance",
        json={"employeeId": employee["id"], "date": "2026-04-07", "checkIn": "17:00", "checkOut": "09:00"},
    )
    assert backwards.status_code == 400


async def test_monthly_payroll_run(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "GPM")
    employee = await _employee(client, salary=3100, joinDate="2025-06-01")
    later = await _employee(client, salary=1000, joinDate="2026-02-01")  # joins after January
    unpaid = next(t["id"] for t in (await client.get("/api/hr/leaves/types")).json() if t["name"] == "Unpaid Leave")

    # January 2026 has 31 days: 1 absent day + 2 days of unpaid leave = 3 unpaid days, 100 each.
    await client.post(
        "/api/hr/attendance", json={"employeeId": employee["id"], "date": "2026-01-12", "status": "Absent"}
    )
    leave = (
        await client.post(
            "/api/hr/leaves",
            json={
                "employeeId": employee["id"],
                "leaveTypeId": unpaid,
                "startDate": "2026-01-20",
                "endDate": "2026-01-21",
            },
        )
    ).json()
    await client.post(f"/api/hr/leaves/{leave['id']}/approve")

    run = (await client.post("/api/hr/payroll/run", json={"month": "2026-01"})).json()
    assert run["created"] >= 1
    lines = (await client.get("/api/hr/payroll", params={"month": "2026-01", "pageSize": 100})).json()["items"]
    line = next(p for p in lines if p["employeeId"] == employee["id"])
    assert not any(p["employeeId"] == later["id"] for p in lines)
    assert (line["basic"], line["unpaidDays"], line["deduction"], line["netPay"]) == (3100, 3, 300, 2800)
    assert line["status"] == "Pending" and line["month"] == "2026-01"
    assert (await client.post("/api/hr/payroll/run", json={"month": "2026-01"})).json()["created"] == 0

    edited = await client.patch(f"/api/hr/payroll/{line['id']}", json={"bonus": 500, "overtime": 50})
    assert edited.json()["netPay"] == 3350
    assert (await client.patch(f"/api/hr/payroll/{line['id']}", json={"deduction": 99999})).status_code == 400

    paid = await client.post(
        "/api/hr/payroll/pay", json={"ids": [line["id"]], "paymentDate": "2026-01-31", "paymentMethod": "KBZ Pay"}
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()[0]["status"] == "Paid" and paid.json()[0]["paymentMethod"] == "KBZ Pay"
    assert (await client.patch(f"/api/hr/payroll/{line['id']}", json={"bonus": 1})).status_code == 400
    summary_before = (await client.get("/api/hr/payroll/summary", params={"month": "2026-01"})).json()

    assert summary_before["paid"] >= 3350 and summary_before["paidCount"] >= 1
    assert (await client.delete(f"/api/hr/employees/{employee['id']}")).status_code == 409
    # A paid line can be deleted too.
    assert (await client.delete(f"/api/hr/payroll/{line['id']}")).status_code == 204
    after = (await client.get("/api/hr/payroll/summary", params={"month": "2026-01"})).json()
    assert after["paidCount"] == summary_before["paidCount"] - 1


async def test_excel_exports(client: AsyncTestClient[Litestar]) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    await login(client, ADMIN)
    use_company(client, "Anime House")
    employee = await _employee(client, salary=1000, joinDate="2025-01-01")
    await client.post(
        f"/api/hr/employees/{employee['id']}/salary",
        json={"newSalary": 1200, "effectiveDate": "2026-02-01", "reason": "Promotion"},
    )
    await client.post("/api/hr/payroll/run", json={"month": "2026-02"})

    response = await client.get("/api/hr/payroll/export", params={"month": "2026-02", "search": employee["name"]})
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/vnd.openxmlformats")
    assert "payroll-pure-education-2026-02.xlsx" in response.headers["content-disposition"]
    sheet = load_workbook(BytesIO(response.content)).active
    rows = [[c.value for c in row] for row in sheet.iter_rows()]
    assert rows[0][0] == "PURE Education · Payroll · February 2026"
    assert rows[2][:4] == ["Employee ID", "Employee", "Month", "Basic Salary (MMK)"]
    assert rows[3][1] == employee["name"] and rows[3][3] == 1200 and rows[3][10] == "Pending"
    assert rows[4][0] == "Total" and rows[4][9] == "=SUM(J4:J4)"

    history = await client.get("/api/hr/salary-history/export", params={"employee": employee["id"]})
    assert history.status_code == 200
    sheet = load_workbook(BytesIO(history.content)).active
    entries = [[c.value for c in row] for row in sheet.iter_rows(min_row=4)]
    assert [(e[2], e[3], e[4], e[6]) for e in entries] == [
        (1000, 1200, 200, "Promotion"),
        (None, 1000, None, "Starting salary"),
    ]

    await login(client, SALES)
    assert (await client.get("/api/hr/payroll/export")).status_code == 403


async def test_employees_see_only_their_own_records(client: AsyncTestClient[Litestar]) -> None:
    """A role without HR access sees nothing until HR links their account; then only their own records."""
    me = await login(client, CONSULTANT)
    use_company(client, "PURE Education")
    assert (await client.get("/api/hr/employees/me")).json() == {"manage": False, "employee": None}
    assert (await client.get("/api/hr/payroll")).status_code == 403

    await login(client, ADMIN)
    accounts = {a["email"]: a for a in (await client.get("/api/hr/employees/accounts")).json()}
    assert accounts[CONSULTANT[0]]["employeeId"] is None
    # Adding an employee with a member's email links that account.
    mine = await _employee(client, email=CONSULTANT[0], salary=900, joinDate="2025-01-01")
    other = await _employee(client, salary=800, joinDate="2025-01-01")
    assert mine["userId"] == me["id"] and mine["account"] == CONSULTANT[0]
    linked_twice = await client.patch(f"/api/hr/employees/{other['id']}", json={"userId": me["id"]})
    assert linked_twice.status_code == 409
    # Linked accounts are still listed (with who has them), so every email shows in "Login Account".
    listed = {a["email"]: a for a in (await client.get("/api/hr/employees/accounts")).json()}
    assert (listed[CONSULTANT[0]]["employeeId"], listed[CONSULTANT[0]]["employee"]) == (mine["id"], mine["name"])
    await client.post("/api/hr/payroll/run", json={"month": "2026-03"})
    unpaid = next(t["id"] for t in (await client.get("/api/hr/leaves/types")).json() if t["name"] == "Unpaid Leave")
    for employee in (mine, other):
        await client.post(
            "/api/hr/leaves",
            json={
                "employeeId": employee["id"],
                "leaveTypeId": unpaid,
                "startDate": "2026-04-06",
                "endDate": "2026-04-06",
            },
        )

    await login(client, CONSULTANT)
    viewer = (await client.get("/api/hr/employees/me")).json()
    assert viewer["manage"] is False and viewer["employee"]["id"] == mine["id"]
    for path in ("/api/hr/employees", "/api/hr/payroll", "/api/hr/salary-history", "/api/hr/leaves"):
        items = (await client.get(path, params={"pageSize": 100})).json()["items"]
        ids = {i.get("employeeId", i["id"]) for i in items}
        assert ids == {mine["id"]}, path
    # Asking for someone else's records still returns only your own (or nothing).
    others = await client.get("/api/hr/payroll", params={"employee": other["id"]})
    assert {p["employeeId"] for p in others.json()["items"]} == {mine["id"]}
    assert (await client.get(f"/api/hr/employees/{other['id']}")).status_code == 404
    assert (await client.get("/api/hr/leaves/balance", params={"employee": other["id"]})).status_code == 404
    summary = (await client.get("/api/hr/payroll/summary", params={"month": "2026-03"})).json()
    assert summary["employees"] == 1 and summary["total"] == 900
    # Read-only: HR screens for everyone, and every change, are still refused.
    assert (await client.get("/api/hr/employees/options")).status_code == 403
    assert (await client.get("/api/hr/attendance/sheet", params={"day": "2026-04-06"})).status_code == 403
    assert (await client.post("/api/hr/employees", json={"name": "Nope"})).status_code == 403
    assert (await client.post("/api/hr/payroll/run", json={"month": "2026-03"})).status_code == 403

    await login(client, ADMIN)
    await client.patch(f"/api/hr/employees/{mine['id']}", json={"userId": None})
    await login(client, CONSULTANT)
    assert (await client.get("/api/hr/employees")).status_code == 403


async def test_create_login_for_employee(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "GPM")
    email = f"{unique('login').replace(' ', '.').lower()}@test.local"
    no_email = await _employee(client)
    assert (await client.post(f"/api/hr/employees/{no_email['id']}/login")).status_code == 400

    employee = await _employee(client, email=email, phone="09 111")
    created = await client.post(f"/api/hr/employees/{employee['id']}/login")
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["email"] == email and body["temporaryPassword"] and body["existingAccount"] is False
    assert body["employee"]["account"] == email
    assert (await client.post(f"/api/hr/employees/{employee['id']}/login")).status_code == 409

    # The new login signs in as Marketing and sees only their own HR records.
    member = next(u for u in (await client.get("/api/settings/users", params={"search": email})).json()["items"])
    assert member["role"] == "Marketing"
    await login(client, (email, body["temporaryPassword"]))
    use_company(client, "GPM")
    mine = (await client.get("/api/hr/employees")).json()["items"]
    assert [e["id"] for e in mine] == [employee["id"]]

    # A member who already has the employee's email is linked when the employee is added.
    await login(client, ADMIN)
    twin_email = f"{unique('twin').replace(' ', '.').lower()}@test.local"
    roles = {r["name"]: r["id"] for r in (await client.get("/api/settings/roles")).json()}
    added = await client.post("/api/settings/users", json={"name": "Twin", "email": twin_email, "role": roles["HR"]})
    twin = await _employee(client, email=twin_email)
    assert twin["userId"] == added.json()["user"]["id"]
    assert (await client.post(f"/api/hr/employees/{twin['id']}/login")).status_code == 409


async def test_create_login_with_a_role(client: AsyncTestClient[Litestar]) -> None:
    """ "Create a new login" can pick the role; other than Marketing that needs User Management rights."""
    await login(client, ADMIN)
    roles = {r["name"]: r["id"] for r in (await client.get("/api/settings/roles")).json()}
    email = f"{unique('acct').replace(' ', '.').lower()}@test.local"
    employee = await _employee(client, email=email)
    made = await client.post(f"/api/hr/employees/{employee['id']}/login", json={"roleId": roles["Accountant"]})
    assert made.status_code == 200, made.text
    member = (await client.get("/api/settings/users", params={"search": email})).json()["items"][0]
    assert member["role"] == "Accountant"
    await client.post("/api/auth/logout")

    await login(client, MANAGER)  # HR create, Setting read-only: Marketing only
    other = await _employee(client, email=f"m{email}")
    denied = await client.post(f"/api/hr/employees/{other['id']}/login", json={"roleId": roles["Accountant"]})
    assert denied.status_code == 403
    staff = await client.post(f"/api/hr/employees/{other['id']}/login", json={"roleId": roles["Marketing"]})
    assert staff.status_code == 200
