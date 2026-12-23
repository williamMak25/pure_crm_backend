"""Dec 16 rules: Super Admin-only user management, deleting users, My Profile, employee leave requests,
and deleting a payroll run."""

from __future__ import annotations

from typing import TYPE_CHECKING

from tests.conftest import ADMIN, MANAGER, SALES, use_company
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def test_only_super_admin_manages_users_and_roles(client: AsyncTestClient[Litestar]) -> None:
    await login(client, MANAGER)
    use_company(client, "PURE Education")
    for path in ("/api/settings/users", "/api/settings/roles"):
        assert (await client.get(path)).status_code == 403, path

    await login(client, ADMIN)
    email = f"{unique('del').replace(' ', '.').lower()}@test.local"
    created = (
        await client.post("/api/settings/users", json={"name": "To Delete", "email": email, "role": "Marketing"})
    ).json()
    user_id = created["user"]["id"]
    assert (await client.delete(f"/api/settings/users/{user_id}")).status_code == 204
    assert (await client.get(f"/api/settings/users/{user_id}")).status_code == 404
    me = (await client.get("/api/me")).json()
    assert (await client.delete(f"/api/settings/users/{me['id']}")).status_code == 400  # not yourself


async def test_my_profile(client: AsyncTestClient[Litestar]) -> None:
    await login(client, SALES)
    updated = await client.patch("/api/me", json={"name": "Test Sales", "phones": ["09 123 456", " "]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["phones"] == ["09 123 456"]
    assert (await client.patch("/api/me", json={"name": ""})).status_code == 400


async def test_employee_requests_own_leave(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    email = f"{unique('leave').replace(' ', '.').lower()}@test.local"
    added = (
        await client.post("/api/settings/users", json={"name": "Leave Taker", "email": email, "role": "Marketing"})
    ).json()
    mine = (await client.post("/api/hr/employees", json={"name": unique("Own"), "userId": added["user"]["id"]})).json()
    other = (await client.post("/api/hr/employees", json={"name": unique("Else")})).json()
    annual = next(t["id"] for t in (await client.get("/api/hr/leaves/types")).json() if t["name"] == "Annual Leave")

    await login(client, (email, added["temporaryPassword"]))
    body = {"leaveTypeId": annual, "startDate": "2026-08-03", "endDate": "2026-08-04", "reason": "Trip"}
    created = await client.post("/api/hr/leaves", json=body)
    assert created.status_code == 201, created.text
    assert created.json()["employeeId"] == mine["id"] and created.json()["status"] == "Pending"
    assert (await client.post("/api/hr/leaves", json={**body, "employeeId": other["id"]})).status_code == 403
    assert (await client.post(f"/api/hr/leaves/{created.json()['id']}/approve")).status_code == 403

    # The approvers are told; the employee can cancel while it's pending.
    await login(client, ADMIN)
    notes = (await client.get("/api/notifications")).json()["items"]
    assert any(n["title"].endswith("requested Annual Leave") for n in notes)
    await login(client, (email, added["temporaryPassword"]))
    assert (await client.delete(f"/api/hr/leaves/{created.json()['id']}")).status_code == 204


async def test_delete_payroll_run_and_undo_payment(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    use_company(client, "PURE Education")
    first = (
        await client.post("/api/hr/employees", json={"name": unique("Pay"), "salary": 100, "joinDate": "2025-01-01"})
    ).json()
    await client.post("/api/hr/employees", json={"name": unique("Pay"), "salary": 200, "joinDate": "2025-01-01"})
    await client.post("/api/hr/payroll/run", json={"month": "2025-06"})
    lines = (await client.get("/api/hr/payroll", params={"month": "2025-06", "pageSize": 100})).json()["items"]
    paid = next(p for p in lines if p["employeeId"] == first["id"])
    await client.post(
        "/api/hr/payroll/pay", json={"ids": [paid["id"]], "paymentDate": "2025-06-30", "paymentMethod": "Cash"}
    )

    result = (await client.delete("/api/hr/payroll/run", params={"month": "2025-06"})).json()
    assert result["deleted"] == len(lines) - 1 and result["paid"] == 1
    undone = (await client.post(f"/api/hr/payroll/{paid['id']}/unpay")).json()
    assert undone["status"] == "Pending" and undone["paymentDate"] is None
    assert (await client.delete("/api/hr/payroll/run", params={"month": "2025-06"})).json() == {"deleted": 1, "paid": 0}
