"""crm improvements

Revision ID: 7c3e5a1d9b42
Revises: 41e9ce8e6f6f
Create Date: 2026-11-29 20:45:00.000000

- The social media link moves from the deal to its contact, so a lead and its pipeline card share it
  (like email, phone and the follow-up date). Leads and cards show it in place of the company.
- "Consultant By" on a deal is now a company member (user_account), not a Consultants tab record.
  No deal had a consultant yet; any that did lose it (the Consultants tab itself is unchanged).
- activity_log gets an index for a deal's change history.
- Roles: Manager can delete in CRM; every company gets a read-only "Consultant" role.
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
revision = "7c3e5a1d9b42"
down_revision = "41e9ce8e6f6f"
branch_labels = None
depends_on = None

CONSULTANT_ROLE = "Consultant"
CONSULTANT_DESCRIPTION = "Views leads, the pipeline and follow-ups without changing them."
CONSULTANT_MATRIX = (("overview", "read"), ("crm", "read"))


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        # One transaction: a failure leaves nothing half-applied.
        schema_upgrades()
        data_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        data_downgrades()
        schema_downgrades()


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.add_column("contact", sa.Column("social_media_link", sa.String(length=300), nullable=True))
    op.execute(
        """
        UPDATE contact SET social_media_link = deal.social_media_link
        FROM deal
        WHERE deal.contact_id = contact.id AND deal.social_media_link IS NOT NULL AND contact.social_media_link IS NULL
        """
    )
    op.drop_column("deal", "social_media_link")

    op.execute("UPDATE deal SET consultant_id = NULL")
    op.drop_constraint("fk_deal_consultant_id_consultant", "deal", type_="foreignkey")
    op.create_foreign_key(
        "fk_deal_consultant_id_user_account", "deal", "user_account", ["consultant_id"], ["id"], ondelete="SET NULL"
    )

    op.create_index("ix_activity_log_entity", "activity_log", ["entity_type", "entity_id", "created_at"], unique=False)


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index("ix_activity_log_entity", table_name="activity_log")

    op.execute("UPDATE deal SET consultant_id = NULL")
    op.drop_constraint("fk_deal_consultant_id_user_account", "deal", type_="foreignkey")
    op.create_foreign_key(
        "fk_deal_consultant_id_consultant", "deal", "consultant", ["consultant_id"], ["id"], ondelete="SET NULL"
    )

    op.add_column("deal", sa.Column("social_media_link", sa.String(length=300), nullable=True))
    op.execute(
        "UPDATE deal SET social_media_link = contact.social_media_link FROM contact WHERE contact.id = deal.contact_id"
    )
    op.drop_column("contact", "social_media_link")


def data_upgrades() -> None:
    """Add any optional data upgrade migrations here!"""
    conn = op.get_bind()
    # Manager: create, read, update and now delete in CRM.
    conn.execute(
        sa.text(
            "INSERT INTO role_permission (id, role_id, module, action, created_at, updated_at) "
            "SELECT gen_random_uuid(), r.id, 'crm', 'delete', now(), now() FROM role r "
            "WHERE r.name = 'Manager' AND NOT EXISTS ("
            "  SELECT 1 FROM role_permission p WHERE p.role_id = r.id AND p.module = 'crm' AND p.action = 'delete')"
        )
    )
    # A read-only Consultant role in every company that doesn't have one.
    businesses = conn.execute(
        sa.text(
            "SELECT b.id FROM business b WHERE NOT EXISTS (SELECT 1 FROM role r WHERE r.business_id = b.id AND r.name = :n)"
        ),
        {"n": CONSULTANT_ROLE},
    ).scalars()
    for business_id in list(businesses):
        role_id = uuid.uuid4()
        conn.execute(
            sa.text(
                "INSERT INTO role (id, business_id, name, description, is_system, created_at, updated_at) "
                "VALUES (:id, :b, :n, :d, false, now(), now())"
            ),
            {"id": role_id, "b": business_id, "n": CONSULTANT_ROLE, "d": CONSULTANT_DESCRIPTION},
        )
        for module, action in CONSULTANT_MATRIX:
            conn.execute(
                sa.text(
                    "INSERT INTO role_permission (id, role_id, module, action, created_at, updated_at) "
                    "VALUES (:id, :role, CAST(:module AS app_module), CAST(:action AS permission_action), now(), now())"
                ),
                {"id": uuid.uuid4(), "role": role_id, "module": module, "action": action},
            )


def data_downgrades() -> None:
    """Add any optional data downgrade migrations here!"""
    conn = op.get_bind()
    # Members on the Consultant role lose it (user_business.role_id is ON DELETE SET NULL).
    conn.execute(sa.text("DELETE FROM role WHERE name = :n AND NOT is_system"), {"n": CONSULTANT_ROLE})
    conn.execute(
        sa.text(
            "DELETE FROM role_permission p USING role r "
            "WHERE p.role_id = r.id AND r.name = 'Manager' AND p.module = 'crm' AND p.action = 'delete'"
        )
    )
