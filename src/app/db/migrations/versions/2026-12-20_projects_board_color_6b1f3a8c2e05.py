"""projects: board colour

Revision ID: 6b1f3a8c2e05
Revises: 4e8b2d6f0a19
Create Date: 2026-12-20 20:00:00.000000

board.color: the board's colour on the Project & Board page (the card label palette), or none.
"""

import warnings

import sqlalchemy as sa
from alembic import op

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")


# revision identifiers, used by Alembic.
revision = "6b1f3a8c2e05"
down_revision = "4e8b2d6f0a19"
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


def schema_upgrades() -> None:
    """schema upgrade migrations go here."""
    op.add_column("board", sa.Column("color", sa.String(length=20), nullable=True))


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.drop_column("board", "color")
