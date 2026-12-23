"""roles: Staff becomes Marketing; add Content Writer and Graphic Designer

Revision ID: 8c4e1b7d3f62
Revises: 6b1f3a8c2e05
Create Date: 2026-12-23 10:00:00.000000

In every company the Staff role is renamed Marketing, so its members and permissions carry over (if a company
already has Marketing, Staff's members move there and Staff is removed). Content Writer and Graphic Designer are
added: Overview read, CRM read, Projects create/read/update.
"""

import uuid
import warnings

import sqlalchemy as sa
from alembic import op

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")


# revision identifiers, used by Alembic.
revision = "8c4e1b7d3f62"
down_revision = "6b1f3a8c2e05"
branch_labels = None
depends_on = None

NEW_ROLES = {
    "Content Writer": "Writes content on project boards; can look up leads.",
    "Graphic Designer": "Designs on project boards; can look up leads.",
}
NEW_MATRIX = {"overview": ("read",), "crm": ("read",), "projects": ("create", "read", "update")}


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_downgrades()


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    conn = op.get_bind()
    for (business_id,) in conn.execute(sa.text("SELECT id FROM business")):
        roles = dict(
            conn.execute(sa.text("SELECT name, id FROM role WHERE business_id = :b"), {"b": business_id}).all()
        )
        if not roles:
            continue  # a company without roles gets them from `app seed`
        if "Staff" in roles and "Marketing" not in roles:
            conn.execute(
                sa.text("UPDATE role SET name = 'Marketing', updated_at = now() WHERE id = :id"), {"id": roles["Staff"]}
            )
        elif "Staff" in roles:
            conn.execute(
                sa.text("UPDATE user_business SET role_id = :to WHERE role_id = :staff"),
                {"to": roles["Marketing"], "staff": roles["Staff"]},
            )
            conn.execute(sa.text("DELETE FROM role WHERE id = :id"), {"id": roles["Staff"]})
        for name, description in NEW_ROLES.items():
            if name in roles:
                continue
            role_id = uuid.uuid4()
            conn.execute(
                sa.text(
                    "INSERT INTO role (id, business_id, name, description, is_system, created_at, updated_at) "
                    "VALUES (:id, :b, :name, :d, false, now(), now())"
                ),
                {"id": role_id, "b": business_id, "name": name, "d": description},
            )
            for module, actions in NEW_MATRIX.items():
                for action in actions:
                    conn.execute(
                        sa.text(
                            "INSERT INTO role_permission (id, role_id, module, action, created_at, updated_at) VALUES "
                            "(:id, :role, CAST(:module AS app_module), CAST(:action AS permission_action), now(), now())"
                        ),
                        {"id": uuid.uuid4(), "role": role_id, "module": module, "action": action},
                    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    conn = op.get_bind()
    # Members of the two new roles move back to Staff (Marketing renamed back), so nobody is left without a role.
    for (business_id,) in conn.execute(sa.text("SELECT id FROM business")):
        roles = dict(
            conn.execute(sa.text("SELECT name, id FROM role WHERE business_id = :b"), {"b": business_id}).all()
        )
        if "Marketing" not in roles:
            continue
        for name in NEW_ROLES:
            if name in roles:
                conn.execute(
                    sa.text("UPDATE user_business SET role_id = :to WHERE role_id = :old"),
                    {"to": roles["Marketing"], "old": roles[name]},
                )
                conn.execute(sa.text("DELETE FROM role WHERE id = :id"), {"id": roles[name]})
        if "Staff" not in roles:
            conn.execute(sa.text("UPDATE role SET name = 'Staff' WHERE id = :id"), {"id": roles["Marketing"]})
