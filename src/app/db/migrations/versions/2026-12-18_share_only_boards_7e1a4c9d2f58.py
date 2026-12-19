"""projects: boards are share-only

Revision ID: 7e1a4c9d2f58
Revises: 5b8d2f7a3c91
Create Date: 2026-12-18 23:30:00.000000

A board is visible only to the people it is shared with (its members), plus Super Admins and Admins.
Every board becomes private and new boards start private; Workspace/Public are no longer offered.
Downgrading restores the default but not which boards were Workspace/Public.
"""

import warnings

from alembic import op

__all__ = ("downgrade", "upgrade", "schema_upgrades", "schema_downgrades")


# revision identifiers, used by Alembic.
revision = "7e1a4c9d2f58"
down_revision = "5b8d2f7a3c91"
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
    op.execute("UPDATE board SET visibility = 'private' WHERE visibility <> 'private'")
    op.alter_column("board", "visibility", server_default="private")


def schema_downgrades() -> None:
    """schema downgrade migrations go here."""
    op.alter_column("board", "visibility", server_default="workspace")
