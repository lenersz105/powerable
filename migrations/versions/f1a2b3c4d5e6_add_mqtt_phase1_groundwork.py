"""add MQTT Phase 1 groundwork

Additive schema only. No existing HTTP command, device, identity, or
telemetry row is modified in place except backfilled defaults on new
delivery-tracking columns.

- mqtt_device_identities maps one MQTT username to one registered outlet.
- mqtt_inbound_messages records redacted validation/deduplication outcomes.
- relay_commands gains nullable/defaulted transport tracking columns.
  MQTT PUBACK is never treated as hardware execution.

Revision ID: f1a2b3c4d5e6
Revises: d1e2f3a4b5c6
Create Date: 2026-11-27 00:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "f1a2b3c4d5e6"
down_revision = "d1e2f3a4b5c6"
branch_labels = None
depends_on = None


def upgrade():
    # ------------------------------------------------------------------
    # 1. MQTT username -> exact device/outlet identity mapping
    # ------------------------------------------------------------------
    op.create_table(
        "mqtt_device_identities",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("outlet_id", sa.Integer(), nullable=False, index=True),
        sa.Column("device_id", sa.String(length=64), nullable=False, index=True),
        sa.Column(
            "mqtt_username",
            sa.String(length=128),
            unique=True,
            nullable=False,
            index=True,
        ),
        sa.Column(
            "enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["smart_outlets.id"], ondelete="CASCADE"
        ),
        sa.UniqueConstraint(
            "outlet_id", "device_id", name="uq_mqtt_identity_outlet_device"
        ),
        sa.CheckConstraint(
            "length(mqtt_username) > 0", name="ck_mqtt_identity_username"
        ),
    )

    # ------------------------------------------------------------------
    # 2. Redacted inbound audit/dedupe records
    # ------------------------------------------------------------------
    op.create_table(
        "mqtt_inbound_messages",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("outlet_id", sa.Integer(), nullable=True, index=True),
        sa.Column("identity_id", sa.Integer(), nullable=True, index=True),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False, index=True),
        sa.Column("message_id", sa.String(length=128), nullable=True, index=True),
        sa.Column("topic", sa.String(length=255), nullable=False),
        sa.Column("message_type", sa.String(length=20), nullable=False, index=True),
        sa.Column("device_id", sa.String(length=64), nullable=True, index=True),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "qos", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "retained", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="validated",
            index=True,
        ),
        sa.Column("reason", sa.String(length=120), nullable=True),
        sa.Column(
            "duplicate_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("received_at", sa.DateTime(), nullable=False, index=True),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False, index=True),
        sa.ForeignKeyConstraint(
            ["outlet_id"], ["smart_outlets.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["identity_id"],
            ["mqtt_device_identities.id"],
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "outlet_id", "dedupe_key", name="uq_mqtt_inbound_outlet_dedupe"
        ),
        sa.UniqueConstraint(
            "identity_id", "dedupe_key", name="uq_mqtt_inbound_identity_dedupe"
        ),
        sa.CheckConstraint(
            "status IN ('validated', 'rejected', 'duplicate')",
            name="ck_mqtt_inbound_status",
        ),
    )

    # ------------------------------------------------------------------
    # 3. Additive delivery tracking on existing relay_commands
    # ------------------------------------------------------------------
    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "delivery_transport",
                sa.String(length=16),
                nullable=False,
                server_default="http",
            )
        )
        batch_op.add_column(
            sa.Column("mqtt_client_id", sa.String(length=128), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "mqtt_publish_attempts",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch_op.add_column(sa.Column("mqtt_published_at", sa.DateTime(), nullable=True))
        batch_op.add_column(
            sa.Column("mqtt_broker_acked_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_hardware_ack_at", sa.DateTime(), nullable=True)
        )
        batch_op.add_column(
            sa.Column("mqtt_last_error", sa.String(length=200), nullable=True)
        )
        batch_op.add_column(
            sa.Column(
                "mqtt_retain",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )
        batch_op.create_check_constraint(
            "ck_command_transport", "delivery_transport IN ('http', 'mqtt')"
        )


def downgrade():
    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.drop_constraint("ck_command_transport", type_="check")
        batch_op.drop_column("mqtt_retain")
        batch_op.drop_column("mqtt_last_error")
        batch_op.drop_column("mqtt_hardware_ack_at")
        batch_op.drop_column("mqtt_broker_acked_at")
        batch_op.drop_column("mqtt_published_at")
        batch_op.drop_column("mqtt_publish_attempts")
        batch_op.drop_column("mqtt_client_id")
        batch_op.drop_column("delivery_transport")

    op.drop_table("mqtt_inbound_messages")
    op.drop_table("mqtt_device_identities")
