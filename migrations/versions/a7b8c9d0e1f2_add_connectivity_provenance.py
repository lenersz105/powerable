"""add connectivity provenance for independent network and hardware status

Phase 3 keeps the existing shared connectivity values but records when each
category was last accepted and from which source. This lets HTTP heartbeats
and MQTT availability reconcile by freshness instead of arrival order, and
prevents a stale hardware report from enabling relay controls.

Revision ID: a7b8c9d0e1f2
Revises: f6a7b8c9d0e1
Create Date: 2026-11-27 20:30:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "a7b8c9d0e1f2"
down_revision = "f6a7b8c9d0e1"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        batch_op.add_column(sa.Column("hardware_status_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("hardware_status_source", sa.String(16), nullable=True))
        batch_op.add_column(
            sa.Column("network_connectivity_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("network_connectivity_source", sa.String(16), nullable=True)
        )

    # Existing rows already carry reported values but no provenance. Treat the
    # last communication time as the observation time so freshness checks apply
    # immediately without changing any reported value.
    op.execute(
        """
        UPDATE smart_outlets
        SET hardware_status_at = COALESCE(last_seen_at, updated_at),
            hardware_status_source = 'http'
        WHERE hardware_connected IS NOT NULL
          AND hardware_status_at IS NULL
        """
    )
    op.execute(
        """
        UPDATE smart_outlets
        SET network_connectivity_at = COALESCE(last_seen_at, updated_at),
            network_connectivity_source = 'http'
        WHERE (network_mode IS NOT NULL OR connection_type IS NOT NULL)
          AND network_connectivity_at IS NULL
        """
    )


def downgrade():
    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        batch_op.drop_column("network_connectivity_source")
        batch_op.drop_column("network_connectivity_at")
        batch_op.drop_column("hardware_status_source")
        batch_op.drop_column("hardware_status_at")
