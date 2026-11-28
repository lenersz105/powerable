"""final hardening: observation provenance and meter reset audit

Phase 5.5.5 final audit found three backend gaps that cannot be closed safely
with the existing columns:

* an accepted small future clock deviation could extend telemetry freshness;
* a newer partial telemetry row hid a previously valid cumulative energy row;
* a cumulative meter reset was stored but had no explicit audit marker.

``energy_readings.recorded_at`` remains the original device observation.
``received_at`` is the independent server receive time used only as a
conservative freshness ceiling. ``observation_trusted`` records whether the
device actually supplied an original observation time. No telemetry, command,
or audit row is deleted.

Revision ID: d4e5f6a7b8c9
Revises: b2c3d4e5f6a7
Create Date: 2026-11-28 11:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "d4e5f6a7b8c9"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("energy_readings", schema=None) as batch_op:
        batch_op.add_column(sa.Column("received_at", sa.DateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("observation_trusted", sa.Boolean(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("energy_reset_detected", sa.Boolean(), nullable=True)
        )

    # Existing rows predate receive-time capture. Treat their recorded_at as
    # the best available receive anchor, but do not promote legacy receive-time
    # rows to trusted hardware observations.
    op.execute(
        """
        UPDATE energy_readings
        SET received_at = recorded_at
        WHERE received_at IS NULL
        """
    )
    op.execute(
        """
        UPDATE energy_readings
        SET observation_trusted = FALSE
        WHERE observation_trusted IS NULL
        """
    )
    op.execute(
        """
        UPDATE energy_readings
        SET energy_reset_detected = FALSE
        WHERE energy_reset_detected IS NULL
        """
    )

    # Preserve the original MQTT observation time in the redacted audit trail.
    with op.batch_alter_table("mqtt_inbound_messages", schema=None) as batch_op:
        batch_op.add_column(sa.Column("observed_at", sa.DateTime(), nullable=True))


def downgrade():
    with op.batch_alter_table("mqtt_inbound_messages", schema=None) as batch_op:
        batch_op.drop_column("observed_at")

    with op.batch_alter_table("energy_readings", schema=None) as batch_op:
        batch_op.drop_column("energy_reset_detected")
        batch_op.drop_column("observation_trusted")
        batch_op.drop_column("received_at")
