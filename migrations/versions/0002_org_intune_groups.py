"""Org Intune groups: the Entra ID groups whose devices belong to each org.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-03 21:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    op.create_table(
        "org_intune_groups",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("org_id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_id"], ["orgs.id"], name=op.f("fk_org_intune_groups_org_id_orgs")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_org_intune_groups")),
        sa.UniqueConstraint("group_id", name=op.f("uq_org_intune_groups_group_id")),
    )
    with op.batch_alter_table("org_intune_groups", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_org_intune_groups_org_id"), ["org_id"], unique=False
        )


def downgrade() -> None:
    """Revert this revision."""
    with op.batch_alter_table("org_intune_groups", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_org_intune_groups_org_id"))

    op.drop_table("org_intune_groups")
