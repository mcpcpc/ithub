"""Intune device details: network, security, enrollment, hardware and users.

Adds the managed-device properties the sync now reads, the cached Graph beta
details read when a device's page is opened, and a log of those reads for the
daily request budget. Every device's details are re-read on the next sync so
the new columns fill in straight away rather than over the following week.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-18 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TEXT_COLUMNS = (
    ("primary_user_id", 36),
    ("primary_user_name", 256),
    ("primary_user_email", 254),
    ("wifi_mac", 17),
    ("ethernet_mac", 17),
    ("imei", 32),
    ("meid", 32),
    ("phone_number", 32),
    ("carrier", 64),
    ("jailbroken", 16),
    ("threat_state", 32),
    ("enrollment_type", 64),
    ("ownership", 16),
    ("management_agent", 64),
    ("category", 128),
)
_OTHER_COLUMNS = (
    ("storage_total_bytes", sa.BigInteger()),
    ("storage_free_bytes", sa.BigInteger()),
    ("is_encrypted", sa.Boolean()),
    ("is_supervised", sa.Boolean()),
    ("cert_expires_at", sa.DateTime()),
    ("grace_period_ends_at", sa.DateTime()),
    ("enrolled_at", sa.DateTime()),
    ("hardware", sa.JSON()),
    ("hardware_checked_at", sa.DateTime()),
)


def upgrade() -> None:
    """Apply this revision."""
    with op.batch_alter_table("intune_devices", schema=None) as batch_op:
        for name, length in _TEXT_COLUMNS:
            batch_op.add_column(
                sa.Column(
                    name, sa.String(length=length), server_default="", nullable=False
                )
            )
        for name, column_type in _OTHER_COLUMNS:
            batch_op.add_column(sa.Column(name, column_type, nullable=True))
    op.execute("UPDATE intune_devices SET details_checked_at = NULL")

    op.create_table(
        "intune_device_lookups",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("device_id", sa.Integer(), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("requests", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_intune_device_lookups_actor_id_users"),
        ),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["intune_devices.id"],
            name=op.f("fk_intune_device_lookups_device_id_intune_devices"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_intune_device_lookups")),
    )
    with op.batch_alter_table("intune_device_lookups", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_intune_device_lookups_started_at"),
            ["started_at"],
            unique=False,
        )


def downgrade() -> None:
    """Revert this revision."""
    with op.batch_alter_table("intune_device_lookups", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_intune_device_lookups_started_at"))
    op.drop_table("intune_device_lookups")
    with op.batch_alter_table("intune_devices", schema=None) as batch_op:
        for name, _ in reversed(_OTHER_COLUMNS):
            batch_op.drop_column(name)
        for name, _ in reversed(_TEXT_COLUMNS):
            batch_op.drop_column(name)
