"""add MQTT Phase 2 active dispatch groundwork

Additive schema only. No existing command, telemetry, identity, or outlet row
is deleted or rewritten in place. New columns are nullable or defaulted, so
existing HTTP-only deployments keep their current behaviour.

- relay_commands gains a transport dispatch state machine separate from the
  hardware command status. A broker PUBACK still never means execution.
- smart_outlets gains optional state/availability timestamps so MQTT and HTTP
  heartbeats can use newer-data-wins ordering.
- mqtt_device_identities gains an explicit active-dispatch opt-in flag. Legacy
  firmware remains on HTTP polling unless the flag is deliberately enabled.

Revision ID: e3f4a5b6c7d8
Revises: f1a2b3c4d5e6
Create Date: 2026-11-27 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "e3f4a5b6c7d8"
down_revision = "f1a2b3c4d5e6"
branch_labels = None
depends_on = None


DISPATCH_STATUSES = (
    "not_queued",
    "queued",
    "in_flight",
    "published",
    "failed",
    "expired",
)


def upgrade():
    # ------------------------------------------------------------------
    # 1. Outbox/dispatch state on relay_commands
    # ------------------------------------------------------------------
    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "mqtt_dispatch_status",
                sa.String(length=20),
                nullable=False,
                server_default="not_queued",
            )
        )
        batch_op.add_column(
            sa.Column(
                "mqtt_dispatch_attempts",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch_op.add_column(
            sa.Column("mqtt_dispatch_next_attempt_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_dispatch_lease_until", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_command_topic", sa.String(length=255), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_ack_status", sa.String(length=20), nullable=True)
        )
        batch_op.create_check_constraint(
            "ck_command_dispatch_status",
            "mqtt_dispatch_status IN ("
            + ", ".join(repr(value) for value in DISPATCH_STATUSES)
            + ")",
        )
        batch_op.create_index(
            "ix_relay_commands_mqtt_dispatch_status",
            ["mqtt_dispatch_status"],
            unique=False,
        )

    # ------------------------------------------------------------------
    # 2. Newer-data-wins ordering on smart_outlets
    # ------------------------------------------------------------------
    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("relay_state_1_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("relay_state_2_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("relay_state_3_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_last_seen_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_availability_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_availability_status", sa.String(length=16), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_last_boot_id", sa.String(length=64), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "last_seen_source",
                sa.String(length=16),
                nullable=False,
                server_default="http",
            )
        )
        batch_op.create_index(
            "ix_smart_outlets_mqtt_last_seen_at",
            ["mqtt_last_seen_at"],
            unique=False,
        )

    # ------------------------------------------------------------------
    # 3. Explicit per-device active-dispatch opt-in
    # ------------------------------------------------------------------
    with op.batch_alter_table("mqtt_device_identities", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "active_dispatch_enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade():
    with op.batch_alter_table("mqtt_device_identities", schema=None) as batch_op:
        batch_op.drop_column("active_dispatch_enabled")

    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        batch_op.drop_index("ix_smart_outlets_mqtt_last_seen_at")
        batch_op.drop_column("last_seen_source")
        batch_op.drop_column("mqtt_last_boot_id")
        batch_op.drop_column("mqtt_availability_status")
        batch_op.drop_column("mqtt_availability_at")
        batch_op.drop_column("mqtt_last_seen_at")
        batch_op.drop_column("relay_state_3_at")
        batch_op.drop_column("relay_state_2_at")
        batch_op.drop_column("relay_state_1_at")

    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.drop_index("ix_relay_commands_mqtt_dispatch_status")
        batch_op.drop_constraint("ck_command_dispatch_status", type_="check")
        batch_op.drop_column("mqtt_ack_status")
        batch_op.drop_column("mqtt_command_topic")
        batch_op.drop_column("mqtt_dispatch_lease_until")
        batch_op.drop_column("mqtt_dispatch_next_attempt_at")
        batch_op.drop_column("mqtt_dispatch_attempts")
        batch_op.drop_column("mqtt_dispatch_status")
