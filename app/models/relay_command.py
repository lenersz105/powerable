"""RelayCommand model — queued relay commands with acknowledgment tracking.

Each command carries a unique ``command_id`` so the ESP32 can detect and
skip duplicates.  Commands expire after a configurable TTL so stale
entries do not accumulate.

Status lifecycle:
    pending → acknowledged → completed
    pending → expired
    pending → failed
"""

from datetime import timedelta

from flask import current_app, has_app_context

from app.extensions import db
from app.utils import utcnow


COMMAND_STATUSES = ("pending", "acknowledged", "completed", "expired", "failed")

# Transport-level dispatch state. This is deliberately separate from the
# hardware command status: a broker PUBACK is delivery evidence, not proof
# that a relay changed state.
COMMAND_DISPATCH_STATUSES = (
    "not_queued",
    "queued",
    "in_flight",
    "published",
    "failed",
    "expired",
)


def _default_ttl():
    """Return the command TTL in seconds from config, defaulting to 120 s."""
    if has_app_context():
        return int(current_app.config.get("RELAY_COMMAND_TTL_SECONDS", 120))
    return 120


class RelayCommand(db.Model):
    __tablename__ = "relay_commands"

    id = db.Column(db.Integer, primary_key=True)

    outlet_id = db.Column(
        db.Integer,
        db.ForeignKey("smart_outlets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    socket_number = db.Column(db.Integer, nullable=False)
    desired_state = db.Column(db.String(10), nullable=False)
    status = db.Column(
        db.String(20), nullable=False, default="pending", index=True
    )
    requested_by = db.Column(
        db.Integer,
        db.ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    command_id = db.Column(
        db.String(64), unique=True, nullable=False, index=True
    )
    acknowledged_at = db.Column(db.DateTime, nullable=True)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    # --- Additive transport tracking (Phase 1 groundwork) ---
    # Existing HTTP rows remain "http" and keep their current lifecycle.
    # MQTT PUBACK is delivery evidence only, never hardware acknowledgment.
    delivery_transport = db.Column(
        db.String(16),
        nullable=False,
        default="http",
        server_default="http",
    )
    mqtt_client_id = db.Column(db.String(128), nullable=True)
    mqtt_publish_attempts = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )
    mqtt_published_at = db.Column(db.DateTime, nullable=True)
    mqtt_broker_acked_at = db.Column(db.DateTime, nullable=True)
    # Non-terminal ACK receipt time; distinct from completion evidence below.
    mqtt_acknowledged_at = db.Column(db.DateTime, nullable=True)
    mqtt_hardware_ack_at = db.Column(db.DateTime, nullable=True)
    mqtt_last_error = db.Column(db.String(200), nullable=True)
    mqtt_retain = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.text("0")
    )

    # --- Phase 2 active dispatch (additive) ---
    mqtt_dispatch_status = db.Column(
        db.String(20),
        nullable=False,
        default="not_queued",
        server_default="not_queued",
        index=True,
    )
    mqtt_dispatch_attempts = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )
    mqtt_dispatch_next_attempt_at = db.Column(db.DateTime, nullable=True)
    mqtt_dispatch_lease_until = db.Column(db.DateTime, nullable=True)
    mqtt_command_topic = db.Column(db.String(255), nullable=True)
    mqtt_ack_status = db.Column(db.String(20), nullable=True)

    outlet = db.relationship("SmartOutlet", back_populates="relay_commands")

    __table_args__ = (
        db.CheckConstraint("socket_number IN (1, 2, 3)", name="ck_socket_number_range"),
        db.CheckConstraint("desired_state IN ('on', 'off')", name="ck_desired_state"),
        db.CheckConstraint(
            f"status IN ({', '.join(repr(s) for s in COMMAND_STATUSES)})",
            name="ck_command_status",
        ),
        db.CheckConstraint(
            "delivery_transport IN ('http', 'mqtt')",
            name="ck_command_transport",
        ),
        db.CheckConstraint(
            f"mqtt_dispatch_status IN ({', '.join(repr(s) for s in COMMAND_DISPATCH_STATUSES)})",
            name="ck_command_dispatch_status",
        ),
    )

    @classmethod
    def create(
        cls,
        outlet_id,
        socket_number,
        desired_state,
        requested_by=None,
        command_id=None,
        ttl_seconds=None,
        delivery_transport="http",
        mqtt_dispatch_status="not_queued",
        mqtt_command_topic=None,
        mqtt_client_id=None,
    ):
        """Create a new relay command and return it."""
        import secrets

        if command_id is None:
            command_id = f"rc-{secrets.token_urlsafe(16)}"
        if ttl_seconds is None:
            ttl_seconds = _default_ttl()
        expires_at = utcnow() + timedelta(seconds=ttl_seconds)

        cmd = cls(
            outlet_id=outlet_id,
            socket_number=socket_number,
            desired_state=desired_state,
            status="pending",
            requested_by=requested_by,
            command_id=command_id,
            expires_at=expires_at,
            delivery_transport=delivery_transport,
            mqtt_dispatch_status=mqtt_dispatch_status,
            mqtt_command_topic=mqtt_command_topic,
            mqtt_client_id=mqtt_client_id,
        )
        db.session.add(cmd)
        return cmd

    @property
    def is_expired(self):
        """True when the command has passed its expiration time."""
        return utcnow() > self.expires_at

    @property
    def is_terminal(self):
        """True when the command reached a final state."""
        return self.status in ("completed", "expired", "failed")

    @property
    def mqtt_delivered(self):
        """True when the broker accepted delivery; never implies execution."""

        return bool(self.mqtt_broker_acked_at or self.mqtt_published_at)

    def acknowledge(self):
        """Mark the command as acknowledged by the hardware."""
        self.status = "acknowledged"
        self.acknowledged_at = utcnow()

    def complete(self):
        """Mark the command as completed (hardware confirmed the state)."""
        self.status = "completed"
        self.acknowledged_at = self.acknowledged_at or utcnow()

    def fail(self):
        """Mark the command as failed."""
        self.status = "failed"

    def expire(self):
        """Mark the command as expired."""
        self.status = "expired"

    def __repr__(self):
        return f"<RelayCommand {self.command_id} socket={self.socket_number} {self.status}>"
