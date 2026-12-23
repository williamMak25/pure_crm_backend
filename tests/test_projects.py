from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from tests.conftest import ADMIN, MANAGER, SALES
from tests.test_auth import login
from tests.test_crm import unique

if TYPE_CHECKING:
    from litestar import Litestar
    from litestar.testing import AsyncTestClient


async def make_board(client: AsyncTestClient[Litestar], **extra: str) -> dict:
    created = await client.post("/api/projects/boards", json={"title": unique("Website Redesign"), **extra})
    assert created.status_code == 201, created.text
    return (await client.get(f"/api/projects/boards/{created.json()['id']}")).json()


async def test_board_lists_cards_and_status(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    assert [lst["title"] for lst in board["lists"]] == ["To Do", "In Progress", "Review", "Pending Tasks"]
    assert board["status"] == "Planning" and board["canEdit"] and board["canManage"]
    assert board["members"][0]["access"] == "Admin"
    todo, doing = board["lists"][0], board["lists"][1]

    extra = await client.post(f"/api/projects/boards/{board['id']}/lists", json={"title": "My Projects"})
    assert extra.status_code == 201 and extra.json()["position"] == 4

    first = (await client.post(f"/api/projects/lists/{todo['id']}/tasks", json={"title": "Design homepage"})).json()
    second = (await client.post(f"/api/projects/lists/{todo['id']}/tasks", json={"title": "Write copy"})).json()
    me = board["members"][0]["id"]
    edited = await client.patch(
        f"/api/projects/tasks/{first['id']}",
        json={
            "labels": ["Design", "Urgent", "Design"],
            "dueDate": "2026-10-29",
            "memberIds": [me],
            "description": "Hero, nav and footer",
            "cover": "/images/task-cover.png",
            "completed": True,
        },
    )
    assert edited.status_code == 200, edited.text
    detail = edited.json()
    assert detail["labels"] == ["Design", "Urgent"]
    assert detail["assignee"]["id"] == me
    assert detail["completed"] and detail["hasDescription"] and detail["listTitle"] == "To Do"

    listed = (await client.get("/api/projects/boards", params={"search": board["title"].split()[-1]})).json()
    row = listed["items"][0]
    assert row["taskCount"] == 2 and row["status"] == "In Progress" and row["dueDate"] == "2026-10-29"
    in_progress = (await client.get("/api/projects/boards", params={"status": "In Progress"})).json()
    assert board["id"] in {b["id"] for b in in_progress["items"]}

    item = (await client.post(f"/api/projects/tasks/{second['id']}/checklist", json={"text": "Draft"})).json()
    await client.post(f"/api/projects/tasks/{second['id']}/checklist", json={"text": "Review"})
    await client.patch(f"/api/projects/checklist-items/{item['id']}", json={"done": True})
    card = (await client.get(f"/api/projects/tasks/{second['id']}")).json()
    assert (card["checklistDone"], card["checklistTotal"]) == (1, 2)
    assert (await client.delete(f"/api/projects/checklist-items/{item['id']}")).status_code == 204

    comment = await client.post(f"/api/projects/tasks/{second['id']}/comments", json={"body": "Looks good"})
    assert comment.status_code == 201
    assert (await client.get(f"/api/projects/tasks/{second['id']}/comments")).json()[0]["body"] == "Looks good"

    moved = await client.post(
        f"/api/projects/tasks/{second['id']}/move", json={"listId": doing["id"], "position": "top"}
    )
    assert moved.json()["listTitle"] == "In Progress"
    third = (await client.post(f"/api/projects/lists/{doing['id']}/tasks", json={"title": "Review copy"})).json()
    dropped = await client.post(f"/api/projects/tasks/{third['id']}/move", json={"listId": doing["id"], "position": 0})
    assert dropped.status_code == 201, dropped.text
    order = [t["title"] for t in (await client.get(f"/api/projects/boards/{board['id']}")).json()["lists"][1]["tasks"]]
    assert order == ["Review copy", "Write copy"]
    await client.post(f"/api/projects/tasks/{third['id']}/move", json={"listId": doing["id"], "position": 5})
    order = [t["title"] for t in (await client.get(f"/api/projects/boards/{board['id']}")).json()["lists"][1]["tasks"]]
    assert order == ["Write copy", "Review copy"]
    await client.post(f"/api/projects/tasks/{third['id']}/archive")
    copied = await client.post(f"/api/projects/tasks/{first['id']}/copy")
    assert copied.status_code == 201 and copied.json()["labels"] == ["Design", "Urgent"]
    assert (await client.post(f"/api/projects/tasks/{copied.json()['id']}/archive")).status_code == 204

    other = await make_board(client)
    across = await client.post(f"/api/projects/tasks/{first['id']}/move", json={"listId": other["lists"][2]["id"]})
    assert across.json()["boardId"] == other["id"]

    final = (await client.get(f"/api/projects/boards/{board['id']}")).json()
    titles = {lst["title"]: [t["title"] for t in lst["tasks"]] for lst in final["lists"]}
    assert titles["To Do"] == [] and titles["In Progress"] == ["Write copy"]

    renamed = await client.patch(f"/api/projects/lists/{extra.json()['id']}", json={"title": "Backlog"})
    assert renamed.json()["title"] == "Backlog"
    assert (await client.delete(f"/api/projects/lists/{extra.json()['id']}")).status_code == 204
    assert (await client.delete(f"/api/projects/boards/{other['id']}")).status_code == 204


async def test_board_sharing_and_access(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    secret = await make_board(client)  # never shared
    card = (await client.post(f"/api/projects/lists/{board['lists'][0]['id']}/tasks", json={"title": "Plan"})).json()

    candidates = (await client.get(f"/api/projects/boards/{board['id']}/candidates")).json()
    assert "Test Sales" in {c["name"] for c in candidates}
    shared = await client.post(
        f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Viewer"}
    )
    assert shared.status_code == 201, shared.text
    member_id = shared.json()["memberId"]
    duplicate = await client.post(f"/api/projects/boards/{board['id']}/members", json={"user": "Test Sales"})
    assert duplicate.status_code == 400
    admin_member = board["members"][0]["memberId"]
    assert (
        await client.patch(f"/api/projects/board-members/{admin_member}", json={"access": "Member"})
    ).status_code == 400
    await client.post("/api/auth/logout")

    await login(client, SALES)
    assert (await client.post("/api/projects/boards", json={"title": "X"})).status_code == 403
    assert (await client.get(f"/api/projects/boards/{secret['id']}")).status_code == 404
    view = (await client.get(f"/api/projects/boards/{board['id']}")).json()
    assert view["canEdit"] is False and view["canManage"] is False
    assert (await client.patch(f"/api/projects/tasks/{card['id']}", json={"title": "Nope"})).status_code == 403
    assert (
        await client.post(f"/api/projects/tasks/{card['id']}/comments", json={"body": "Viewer note"})
    ).status_code == 201
    visible = {b["id"] for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert board["id"] in visible and secret["id"] not in visible
    await client.post("/api/auth/logout")

    await login(client, ADMIN)
    assert (
        await client.patch(f"/api/projects/board-members/{member_id}", json={"access": "Member"})
    ).status_code == 200
    await client.post("/api/auth/logout")

    await login(client, SALES)
    edited = await client.patch(f"/api/projects/tasks/{card['id']}", json={"title": "Plan v2"})
    assert edited.status_code == 200 and edited.json()["title"] == "Plan v2"
    assert (await client.delete(f"/api/projects/boards/{board['id']}")).status_code == 403  # members can't delete


async def test_boards_are_share_only(client: AsyncTestClient[Litestar]) -> None:
    """A board is visible only once it is shared, except to Super Admins and Admins, who see every board."""
    from app.cli.commands import _create_user
    from app.config import alchemy

    admin_role = (f"{unique('boardadmin').replace(' ', '.').lower()}@test.local", "Admin123!")
    async with alchemy.get_session() as session:
        await _create_user(session, admin_role[0], "Board Admin", admin_role[1], "Admin", ("pure-education",))
        await session.commit()

    await login(client, MANAGER)
    board = await make_board(client)
    await client.post("/api/auth/logout")

    # Another role sees nothing until the board is shared with them.
    await login(client, SALES)
    listed = {b["id"] for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert board["id"] not in listed
    assert (await client.get(f"/api/projects/boards/{board['id']}")).status_code == 404
    await client.post("/api/auth/logout")

    # The Admin role sees and manages every board, so they can share it.
    await login(client, admin_role)
    listed = {b["id"] for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert board["id"] in listed
    view = (await client.get(f"/api/projects/boards/{board['id']}")).json()
    assert view["canManage"] is True
    shared = await client.post(
        f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Member"}
    )
    assert shared.status_code == 201, shared.text
    await client.post("/api/auth/logout")

    await login(client, SALES)
    listed = {b["id"] for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert board["id"] in listed
    assert (await client.get(f"/api/projects/boards/{board['id']}")).json()["canEdit"] is True


async def test_boards_are_listed_per_project(client: AsyncTestClient[Litestar]) -> None:
    """The Projects dropdown: boards are grouped by project, but people and roles are PURE Education's."""
    await login(client, ADMIN)
    spaces = {s["name"]: s["id"] for s in (await client.get("/api/projects/spaces")).json()}
    assert {"PURE Education", "Anime House", "GPM"} <= set(spaces)

    board = await make_board(client)  # no X-Project: the main company
    assert board["business"] == "PURE Education"
    gpm = {"X-Project": spaces["GPM"]}
    gpm_board = (await client.post("/api/projects/boards", json={"title": "GPM launch"}, headers=gpm)).json()
    assert gpm_board["business"] == "GPM" and gpm_board["businessId"] == spaces["GPM"]

    def ids(response: Any) -> set[str]:
        return {b["id"] for b in response.json()["items"]}

    listed_gpm = ids(await client.get("/api/projects/boards", params={"pageSize": 100}, headers=gpm))
    assert gpm_board["id"] in listed_gpm and board["id"] not in listed_gpm
    listed_pure = ids(await client.get("/api/projects/boards", params={"pageSize": 100}))
    assert board["id"] in listed_pure and gpm_board["id"] not in listed_pure
    assert (await client.get("/api/projects/boards", headers={"X-Project": str(uuid4())})).status_code == 404

    # A PURE Education member can be shared on, and works in, a GPM board without joining GPM.
    added = await client.post(
        f"/api/projects/boards/{gpm_board['id']}/members", json={"user": SALES[0], "access": "Member"}
    )
    assert added.status_code == 201, added.text
    await client.post("/api/auth/logout")
    await login(client, SALES)
    listed = ids(await client.get("/api/projects/boards", params={"pageSize": 100}, headers=gpm))
    assert gpm_board["id"] in listed
    detail = (await client.get(f"/api/projects/boards/{gpm_board['id']}")).json()
    card = await client.post(f"/api/projects/lists/{detail['lists'][0]['id']}/tasks", json={"title": "Brief"})
    assert card.status_code == 201
    # Only a Super Admin adds projects.
    assert (await client.post("/api/projects/spaces", json={"name": "New Shop"})).status_code == 403


async def test_super_admin_adds_a_project(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    created = await client.post("/api/projects/spaces", json={"name": "Summer Camp"})
    assert created.status_code == 201 and created.json()["name"] == "Summer Camp"
    assert (await client.post("/api/projects/spaces", json={"name": "summer camp"})).status_code == 400
    assert "Summer Camp" in {s["name"] for s in (await client.get("/api/projects/spaces")).json()}


async def test_rename_and_delete_boards_and_cards(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    listed = {b["id"]: b for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert listed[board["id"]]["canEdit"] is True and listed[board["id"]]["canManage"] is True

    renamed = await client.patch(f"/api/projects/boards/{board['id']}", json={"title": "Renamed board"})
    assert renamed.status_code == 200 and renamed.json()["title"] == "Renamed board"
    blank = await client.patch(f"/api/projects/boards/{board['id']}", json={"title": ""})
    assert blank.status_code == 400

    list_id = board["lists"][0]["id"]
    card = (await client.post(f"/api/projects/lists/{list_id}/tasks", json={"title": "Throwaway"})).json()
    await client.post(f"/api/projects/tasks/{card['id']}/checklist", json={"text": "Step"})
    await client.post(f"/api/projects/tasks/{card['id']}/comments", json={"body": "Note"})
    other = (await client.post(f"/api/projects/lists/{list_id}/tasks", json={"title": "Kept"})).json()
    await client.post(f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Member"})
    await client.post("/api/auth/logout")

    # A board Member with only Projects read/update (Marketing) can edit cards but not delete them or the board.
    await login(client, SALES)
    assert (await client.delete(f"/api/projects/tasks/{other['id']}")).status_code == 403
    assert (await client.delete(f"/api/projects/boards/{board['id']}")).status_code == 403
    listed = {b["id"]: b for b in (await client.get("/api/projects/boards", params={"pageSize": 100})).json()["items"]}
    assert listed[board["id"]]["canEdit"] is True and listed[board["id"]]["canManage"] is False
    await client.post("/api/auth/logout")

    await login(client, ADMIN)
    assert (await client.delete(f"/api/projects/tasks/{card['id']}")).status_code == 204
    assert (await client.get(f"/api/projects/tasks/{card['id']}")).status_code == 404
    titles = [t["title"] for t in (await client.get(f"/api/projects/boards/{board['id']}")).json()["lists"][0]["tasks"]]
    assert titles == ["Kept"]

    assert (await client.delete(f"/api/projects/boards/{board['id']}")).status_code == 204
    assert (await client.get(f"/api/projects/boards/{board['id']}")).status_code == 404
    assert (await client.get(f"/api/projects/tasks/{other['id']}")).status_code == 404


async def test_archived_cards_can_be_restored_or_deleted(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    list_id = board["lists"][1]["id"]
    first = (await client.post(f"/api/projects/lists/{list_id}/tasks", json={"title": "First"})).json()
    second = (await client.post(f"/api/projects/lists/{list_id}/tasks", json={"title": "Second"})).json()
    await client.post(f"/api/projects/lists/{list_id}/tasks", json={"title": "Third"})
    for card in (first, second):
        assert (await client.post(f"/api/projects/tasks/{card['id']}/archive")).status_code == 204

    archived = (await client.get(f"/api/projects/boards/{board['id']}/archived")).json()
    assert [c["title"] for c in archived] == ["Second", "First"]  # most recently archived first
    assert archived[0]["listTitle"] == board["lists"][1]["title"] and archived[0]["archivedAt"]
    assert (await client.get(f"/api/projects/tasks/{first['id']}")).json()["archived"] is True

    # Restored at the bottom of its list; the other is deleted for good.
    assert (await client.post(f"/api/projects/tasks/{first['id']}/restore")).status_code == 204
    assert (await client.delete(f"/api/projects/tasks/{second['id']}")).status_code == 204
    view = (await client.get(f"/api/projects/boards/{board['id']}")).json()
    assert [t["title"] for t in view["lists"][1]["tasks"]] == ["Third", "First"]
    assert view["taskCount"] == 2
    assert (await client.get(f"/api/projects/boards/{board['id']}/archived")).json() == []
    assert (await client.get(f"/api/projects/tasks/{first['id']}")).json()["archived"] is False
    await client.post("/api/auth/logout")

    # Viewers see the archive but can't restore.
    await login(client, ADMIN)
    await client.post(f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Viewer"})
    await client.post(f"/api/projects/tasks/{first['id']}/archive")
    await client.post("/api/auth/logout")
    await login(client, SALES)
    assert len((await client.get(f"/api/projects/boards/{board['id']}/archived")).json()) == 1
    assert (await client.post(f"/api/projects/tasks/{first['id']}/restore")).status_code == 403


async def test_sharing_notifies_and_emails(client: AsyncTestClient[Litestar]) -> None:
    from app.lib.email import outbox

    await login(client, MANAGER)
    board = await make_board(client)
    outbox.clear()
    shared = await client.post(
        f"/api/projects/boards/{board['id']}/members", json={"user": SALES[0], "access": "Viewer"}
    )
    assert shared.status_code == 201, shared.text
    [email] = outbox
    assert email.to == SALES[0] and board["title"] in email.subject
    assert f"/projects/{board['id']}" in email.text and "Viewer" in email.text
    assert (
        await client.patch(f"/api/projects/board-members/{shared.json()['memberId']}", json={"access": "Member"})
    ).status_code == 200
    await client.post("/api/auth/logout")

    await login(client, SALES)
    items = (await client.get("/api/notifications")).json()["items"]
    mine = [n for n in items if n["link"] == f"/projects/{board['id']}"]
    assert [n["title"] for n in mine] == [
        f"Your access to “{board['title']}” is now Member",
        f"Test Manager shared “{board['title']}” with you",
    ]
    assert len(outbox) == 1  # access changes notify in the app only


async def test_several_checklists_per_card(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    card = (await client.post(f"/api/projects/lists/{board['lists'][0]['id']}/tasks", json={"title": "Visa"})).json()
    base = f"/api/projects/tasks/{card['id']}"

    # An item without a checklist goes into a "Checklist" made for it; more checklists can be added.
    await client.post(f"{base}/checklist", json={"text": "Passport copy"})
    docs = (await client.post(f"{base}/checklists", json={"title": "Documents"})).json()
    assert docs["title"] == "Documents" and docs["items"] == []
    fees = (await client.post(f"{base}/checklists", json={"title": "Fees"})).json()
    paid = (await client.post(f"{base}/checklist", json={"text": "Visa fee", "checklistId": fees["id"]})).json()
    await client.post(f"{base}/checklist", json={"text": "Bank statement", "checklistId": docs["id"]})
    await client.patch(f"/api/projects/checklist-items/{paid['id']}", json={"done": True})

    detail = (await client.get(base)).json()
    assert [(c["title"], [i["text"] for i in c["items"]]) for c in detail["checklists"]] == [
        ("Checklist", ["Passport copy"]),
        ("Documents", ["Bank statement"]),
        ("Fees", ["Visa fee"]),
    ]
    assert (detail["checklistDone"], detail["checklistTotal"]) == (1, 3)

    assert (await client.patch(f"/api/projects/checklists/{docs['id']}", json={"title": "Docs"})).status_code == 200
    copied = (await client.post(f"{base}/copy")).json()
    copy = (await client.get(f"/api/projects/tasks/{copied['id']}")).json()
    assert [c["title"] for c in copy["checklists"]] == ["Checklist", "Docs", "Fees"]
    assert copy["checklistTotal"] == 3 and copy["checklistDone"] == 1

    assert (await client.delete(f"/api/projects/checklists/{fees['id']}")).status_code == 204
    after = (await client.get(base)).json()
    assert [c["title"] for c in after["checklists"]] == ["Checklist", "Docs"] and after["checklistTotal"] == 2
    other = await client.post(f"{base}/checklist", json={"text": "x", "checklistId": copy["checklists"][0]["id"]})
    assert other.status_code == 404  # another card's checklist


async def test_board_color(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client, color="purple")
    assert board["color"] == "purple"
    listed = (await client.get("/api/projects/boards", params={"search": board["title"].split()[-1]})).json()
    assert listed["items"][0]["color"] == "purple"
    changed = await client.patch(f"/api/projects/boards/{board['id']}", json={"color": "sky"})
    assert changed.status_code == 200 and changed.json()["color"] == "sky"
    cleared = await client.patch(f"/api/projects/boards/{board['id']}", json={"color": None})
    assert cleared.json()["color"] is None
    assert (await client.patch(f"/api/projects/boards/{board['id']}", json={"color": "brown"})).status_code == 400


async def test_change_a_label_on_every_card(client: AsyncTestClient[Litestar]) -> None:
    await login(client, ADMIN)
    board = await make_board(client)
    todo = board["lists"][0]["id"]
    one = (await client.post(f"/api/projects/lists/{todo}/tasks", json={"title": "One"})).json()
    two = (await client.post(f"/api/projects/lists/{todo}/tasks", json={"title": "Two"})).json()
    await client.patch(f"/api/projects/tasks/{one['id']}", json={"labels": ["red:Urgent", "green"]})
    await client.patch(f"/api/projects/tasks/{two['id']}", json={"labels": ["blue", "red:Urgent", "orange:Urgent"]})

    changed = await client.post(
        f"/api/projects/boards/{board['id']}/labels", json={"label": "red:Urgent", "to": "orange:Urgent"}
    )
    assert changed.status_code == 200 and changed.json() == 2
    assert (await client.get(f"/api/projects/tasks/{one['id']}")).json()["labels"] == ["orange:Urgent", "green"]
    assert (await client.get(f"/api/projects/tasks/{two['id']}")).json()["labels"] == ["blue", "orange:Urgent"]
