"""lead form fields

Revision ID: 5e2b9d4a7c13
Revises: 3d8a6c1f0e57
Create Date: 2026-12-01 14:00:00.000000

- Leads get a sales person and tags (the Odoo-style lead form), plus 1st / 2nd / 3rd priority
  universities. All live on `contact`, so a lead and its pipeline card show the same values.
- Leads already on the pipeline take their sales person and tags from their card.
"""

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
revision = "5e2b9d4a7c13"
down_revision = "3d8a6c1f0e57"
branch_labels = None
depends_on = None

UNIVERSITY_COLUMNS = ("first_university_id", "second_university_id", "third_university_id")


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


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.add_column("contact", sa.Column("salesperson_id", sa.GUID(length=16), nullable=True))
    op.add_column("contact", sa.Column("tags", sa.ARRAY(sa.String(length=50)), server_default="{}", nullable=False))
    op.create_foreign_key(
        op.f("fk_contact_salesperson_id_user_account"),
        "contact",
        "user_account",
        ["salesperson_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_contact_salesperson_id"), "contact", ["salesperson_id"], unique=False)
    for column in UNIVERSITY_COLUMNS:
        op.add_column("contact", sa.Column(column, sa.GUID(length=16), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_contact_{column}_university"), "contact", "university", [column], ["id"], ondelete="SET NULL"
        )


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    for column in reversed(UNIVERSITY_COLUMNS):
        op.drop_constraint(op.f(f"fk_contact_{column}_university"), "contact", type_="foreignkey")
        op.drop_column("contact", column)
    op.drop_index(op.f("ix_contact_salesperson_id"), table_name="contact")
    op.drop_constraint(op.f("fk_contact_salesperson_id_user_account"), "contact", type_="foreignkey")
    op.drop_column("contact", "tags")
    op.drop_column("contact", "salesperson_id")


def data_upgrades() -> None:
    """Leads on the pipeline take the sales person and tags of their (oldest) card."""
    op.execute(
        """
        UPDATE contact c SET salesperson_id = d.owner_id, tags = d.tags
        FROM (
            SELECT DISTINCT ON (contact_id) contact_id, owner_id, tags
            FROM deal WHERE contact_id IS NOT NULL ORDER BY contact_id, created_at
        ) d
        WHERE d.contact_id = c.id AND c.kind = 'lead'
        """
    )


def data_downgrades() -> None:
    """Add any optional data downgrade migrations here!"""
