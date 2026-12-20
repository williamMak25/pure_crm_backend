"""crm: student details and parent / emergency contacts

Revision ID: 9a3d5e7b1c46
Revises: 2c6f8a1e4d37
Create Date: 2026-12-20 12:00:00.000000

- contact: date of birth, gender, nationality, passport no., address, current education.
- contact_person: a contact's parents, guardians and emergency contacts.
"""

import warnings

import sqlalchemy as sa
from advanced_alchemy.types import GUID, DateTimeUTC
from alembic import op
from sqlalchemy.dialects import postgresql

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")

sa.GUID = GUID  # pyright: ignore
sa.DateTimeUTC = DateTimeUTC  # pyright: ignore


# revision identifiers, used by Alembic.
revision = "9a3d5e7b1c46"
down_revision = "2c6f8a1e4d37"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_upgrades()


def downgrade() -> None:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning)
        schema_downgrades()


DETAILS = ("date_of_birth", "gender", "nationality", "passport_no", "address", "education")


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.add_column("contact", sa.Column("date_of_birth", sa.Date(), nullable=True))
    op.add_column("contact", sa.Column("gender", sa.String(length=20), nullable=True))
    op.add_column("contact", sa.Column("nationality", sa.String(length=100), nullable=True))
    op.add_column("contact", sa.Column("passport_no", sa.String(length=50), nullable=True))
    op.add_column("contact", sa.Column("address", sa.Text(), nullable=True))
    op.add_column("contact", sa.Column("education", sa.String(length=200), nullable=True))
    op.create_table(
        "contact_person",
        sa.Column("id", sa.GUID(length=16), nullable=False),
        sa.Column("contact_id", sa.GUID(length=16), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("relation", sa.String(length=30), nullable=False),
        sa.Column("phone", sa.String(length=50), nullable=True),
        sa.Column("email", postgresql.CITEXT(), nullable=True),
        sa.Column("is_emergency", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("position", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sa_orm_sentinel", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTimeUTC(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["contact_id"], ["contact.id"], name=op.f("fk_contact_person_contact_id_contact"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_contact_person")),
    )
    op.create_index(op.f("ix_contact_person_contact_id"), "contact_person", ["contact_id"], unique=False)


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_index(op.f("ix_contact_person_contact_id"), table_name="contact_person")
    op.drop_table("contact_person")
    for column in DETAILS:
        op.drop_column("contact", column)
