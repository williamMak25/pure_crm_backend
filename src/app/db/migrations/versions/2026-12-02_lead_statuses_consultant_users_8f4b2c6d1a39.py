"""lead statuses, consultant users, notifications

Revision ID: 8f4b2c6d1a39
Revises: 5e2b9d4a7c13
Create Date: 2026-12-02 12:00:00.000000

- Lead statuses become Qualified / Unqualified / Open / Won / Lost. Contacted → Open,
  New and In Pipeline → Qualified (converted to an opportunity).
- Consultants tab records get a `user_id`: each becomes (or is linked to) a member of its company with
  the Consultant role, so it can be picked as "Consultant By". New members have no sign-in.
- `notification`: the navbar bell (e.g. a planned activity assigned to you).
"""

import uuid
import warnings
from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op
from advanced_alchemy.types import (
    EncryptedString,
    EncryptedText,
    GUID,
    ORA_JSONB,
    DateTimeUTC,
    StoredObject,
    PasswordHash,
)
from sqlalchemy import Text  # pyright: ignore  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Sequence  # pyright: ignore

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades", "data_upgrades", "data_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore
sa.ORA_JSONB = ORA_JSONB  # pyright: ignore
sa.EncryptedString = EncryptedString  # pyright: ignore
sa.EncryptedText = EncryptedText  # pyright: ignore
sa.StoredObject = StoredObject  # pyright: ignore
sa.PasswordHash = PasswordHash  # pyright: ignore

# revision identifiers, used by Alembic.
revision = "8f4b2c6d1a39"
down_revision = "5e2b9d4a7c13"
branch_labels = None
depends_on = None

NEW_STATUSES = ("Qualified", "Unqualified", "Open", "Won", "Lost")
OLD_STATUSES = ("Open", "Contacted", "New", "In Pipeline", "Lost")
NO_LOGIN_DOMAIN = "no-login.invalid"


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_upgrades()
        data_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        data_downgrades()
        schema_downgrades()


def _swap_lead_status(values: tuple[str, ...], mapping: str) -> None:
    """Replace the lead_status type with one holding `values`; `mapping` turns an old value (text) into a new one."""
    op.execute("ALTER TABLE contact ALTER COLUMN lead_status TYPE text")
    op.execute("DROP TYPE lead_status")
    op.execute(f"UPDATE contact SET lead_status = ({mapping}) WHERE lead_status IS NOT NULL")
    sa.Enum(*values, name="lead_status").create(op.get_bind())
    op.execute("ALTER TABLE contact ALTER COLUMN lead_status TYPE lead_status USING lead_status::lead_status")


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    _swap_lead_status(
        NEW_STATUSES,
        "CASE lead_status WHEN 'Contacted' THEN 'Open' WHEN 'New' THEN 'Qualified' "
        "WHEN 'In Pipeline' THEN 'Qualified' ELSE lead_status END",
    )
    op.add_column("consultant", sa.Column("user_id", sa.GUID(length=16), nullable=True))
    op.create_foreign_key(
        op.f("fk_consultant_user_id_user_account"),
        "consultant",
        "user_account",
        ["user_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_consultant_user_id"), "consultant", ["user_id"], unique=False)
    op.create_table(
        "notification",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("business_id", sa.GUID(length=16), nullable=False),
        sa.Column("user_id", sa.GUID(length=16), nullable=False),
        sa.Column("actor_id", sa.GUID(length=16), nullable=True),
        sa.Column("kind", sa.String(length=50), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("body", sa.String(length=500), nullable=True),
        sa.Column("link", sa.String(length=300), nullable=True),
        sa.Column("read_at", sa.DateTimeUTC(timezone=True), nullable=True),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["business_id"], ["business.id"], name=op.f("fk_notification_business_id_business"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["user_account.id"], name=op.f("fk_notification_user_id_user_account"), ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["user_account.id"], name=op.f("fk_notification_actor_id_user_account"), ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notification")),
    )
    op.create_index(
        "ix_notification_user_business", "notification", ["user_id", "business_id", "created_at"], unique=False
    )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index("ix_notification_user_business", table_name="notification")
    op.drop_table("notification")
    op.drop_index(op.f("ix_consultant_user_id"), table_name="consultant")
    op.drop_constraint(op.f("fk_consultant_user_id_user_account"), "consultant", type_="foreignkey")
    op.drop_column("consultant", "user_id")
    _swap_lead_status(
        OLD_STATUSES,
        "CASE WHEN lead_status IN ('Qualified', 'Won') THEN "
        "(CASE WHEN EXISTS (SELECT 1 FROM deal d WHERE d.contact_id = contact.id) THEN 'In Pipeline' ELSE 'Open' END) "
        "WHEN lead_status = 'Unqualified' THEN 'Open' ELSE lead_status END",
    )


def data_upgrades() -> None:
    """Link every Consultants tab record to a member of its company with the Consultant role."""
    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, business_id, name, email, phone FROM consultant WHERE user_id IS NULL")
    ).all()
    for consultant_id, business_id, name, email, phone in rows:
        role_id = conn.execute(
            sa.text("SELECT id FROM role WHERE business_id = :b AND name = 'Consultant'"), {"b": business_id}
        ).scalar()
        user_id = (
            conn.execute(sa.text("SELECT id FROM user_account WHERE email = :e"), {"e": email}).scalar()
            if email
            else None
        )
        if user_id is None:
            user_id = uuid.uuid4()
            conn.execute(
                sa.text(
                    "INSERT INTO user_account (id, email, name, hashed_password, phones, status, is_superuser, "
                    "default_business_id, created_at, updated_at) VALUES (:id, :email, :name, NULL, :phones, "
                    "'Active', false, :b, now(), now())"
                ),
                {
                    "id": user_id,
                    "email": email or f"consultant-{uuid.uuid4().hex[:12]}@{NO_LOGIN_DOMAIN}",
                    "name": name,
                    "phones": [phone] if phone else [],
                    "b": business_id,
                },
            )
        conn.execute(
            sa.text(
                "INSERT INTO user_business (user_id, business_id, role_id) VALUES (:u, :b, :r) "
                "ON CONFLICT (user_id, business_id) DO NOTHING"
            ),
            {"u": user_id, "b": business_id, "r": role_id},
        )
        conn.execute(sa.text("UPDATE consultant SET user_id = :u WHERE id = :id"), {"u": user_id, "id": consultant_id})


def data_downgrades() -> None:
    """Members created for consultants stay (deals may point at them)."""
