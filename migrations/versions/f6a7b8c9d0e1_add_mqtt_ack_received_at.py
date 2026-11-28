"""add MQTT non-terminal ACK receipt timestamp

Safety correction: a completed ACK now requires explicit hardware evidence.
The time an `acknowledged` message was received is tracked separately so a
later completion ACK older than that evidence is rejected. No existing row is
rewritten; the new column is nullable and defaults to NULL.

Revision ID: f6a7b8c9d0e1
Revises: e3f4a5b6c7d8
Create Date: 2026-11-27 19:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "f6a7b8c9d0e1"
down_revision = "e3f4a5b6c7d8"
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("mqtt_acknowledged_at", sa.DateTime(), nullable=True)
        )


def downgrade():
    with op.batch_alter_table("relay_commands", schema=None) as batch_op:
        batch_op.drop_column("mqtt_acknowledged_at")
