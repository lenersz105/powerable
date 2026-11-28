"""add per-socket relay transition anchors for telemetry freshness

Phase 5.5.5 separates "when a state was last observed" from "when the relay
actually changed". Repeated unchanged ON reports must not make an old ON-cycle
measurement look live. Existing ``relay_state_*_at`` values are preserved and
used as conservative fallback anchors; no measurement rows are changed.

Revision ID: b2c3d4e5f6a7
Revises: a7b8c9d0e1f2
Create Date: 2026-11-28 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = "b2c3d4e5f6a7"
down_revision = "a7b8c9d0e1f2"
branch_labels = None
depends_on = None


COLUMNS = (
    "relay_state_1_transition_at",
    "relay_state_2_transition_at",
    "relay_state_3_transition_at",
)


def upgrade():
    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        for name in COLUMNS:
            batch_op.add_column(sa.Column(name, sa.DateTime(), nullable=True))

    # Backfill only from evidence already stored on the row. Rows without an
    # accepted observation keep a NULL anchor and are treated conservatively
    # by the freshness calculation until the next real state change.
    for socket_number in (1, 2, 3):
        op.execute(
            f"""
            UPDATE smart_outlets
            SET relay_state_{socket_number}_transition_at =
                relay_state_{socket_number}_at
            WHERE relay_state_{socket_number}_transition_at IS NULL
              AND relay_state_{socket_number} IN ('on', 'off')
              AND relay_state_{socket_number}_at IS NOT NULL
            """
        )

    # Legacy socket 1 may have only the single shared relay_state column.
    op.execute(
        """
        UPDATE smart_outlets
        SET relay_state_1_transition_at = relay_state_1_at
        WHERE relay_state_1_transition_at IS NULL
          AND relay_state_1 IN ('unknown', 'on', 'off')
          AND relay_state_1 NOT IN ('on', 'off')
          AND relay_state IN ('on', 'off')
          AND relay_state_1_at IS NOT NULL
        """
    )


def downgrade():
    with op.batch_alter_table("smart_outlets", schema=None) as batch_op:
        for name in reversed(COLUMNS):
            batch_op.drop_column(name)
