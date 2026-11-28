"""MQTT inbound shadow-mode audit and deduplication records.

Phase 1 stores validation outcomes only. It never stores message payloads and
never calls relay, telemetry, or heartbeat services. The unique dedupe keys
make redelivered QoS 1 messages harmless.
"""

from datetime import timedelta

from flask import current_app, has_app_context

from app.extensions import db
from app.utils import utcnow

MQTT_INBOUND_STATUSES = ("validated", "rejected", "duplicate")


def _retention_seconds():
    """Return the audit retention window without requiring an app context."""

    if has_app_context():
        try:
            return int(
                current_app.config.get("MQTT_AUDIT_RETENTION_SECONDS", 604800)
            )
        except (TypeError, ValueError):
            return 604800
    return 604800


def _default_expires_at():
    return utcnow() + timedelta(seconds=_retention_seconds())


class MqttInboundMessage(db.Model):
    """A redacted, bounded-lifetime record of one validated MQTT event."""

    __tablename__ = "mqtt_inbound_messages"

    id = db.Column(db.Integer, primary_key=True)
    outlet_id = db.Column(
        db.Integer,
        db.ForeignKey("smart_outlets.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    identity_id = db.Column(
        db.Integer,
        db.ForeignKey("mqtt_device_identities.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    dedupe_key = db.Column(db.String(128), nullable=False, index=True)
    message_id = db.Column(db.String(128), nullable=True, index=True)
    topic = db.Column(db.String(255), nullable=False)
    message_type = db.Column(db.String(20), nullable=False, index=True)
    device_id = db.Column(db.String(64), nullable=True, index=True)
    # Original device observation time, normalized to naive UTC. Reception time
    # remains separate so a replayed retained message cannot gain freshness.
    observed_at = db.Column(db.DateTime, nullable=True)
    payload_sha256 = db.Column(db.String(64), nullable=False)
    qos = db.Column(db.Integer, nullable=False, default=0, server_default=db.text("0"))
    retained = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.text("0")
    )
    status = db.Column(
        db.String(20),
        nullable=False,
        default="validated",
        server_default="validated",
        index=True,
    )
    reason = db.Column(db.String(120), nullable=True)
    duplicate_count = db.Column(
        db.Integer, nullable=False, default=0, server_default=db.text("0")
    )
    received_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    processed_at = db.Column(db.DateTime, nullable=True, default=utcnow)
    expires_at = db.Column(
        db.DateTime, nullable=False, default=_default_expires_at, index=True
    )

    outlet = db.relationship("SmartOutlet")
    identity = db.relationship("MqttDeviceIdentity")

    __table_args__ = (
        db.UniqueConstraint(
            "outlet_id", "dedupe_key", name="uq_mqtt_inbound_outlet_dedupe"
        ),
        db.UniqueConstraint(
            "identity_id", "dedupe_key", name="uq_mqtt_inbound_identity_dedupe"
        ),
        db.CheckConstraint(
            "status IN ('validated', 'rejected', 'duplicate')",
            name="ck_mqtt_inbound_status",
        ),
    )

    @property
    def is_duplicate(self):
        return self.duplicate_count > 0

    def __repr__(self):
        return (
            f"<MqttInboundMessage {self.message_type} outlet={self.outlet_id} "
            f"status={self.status}>"
        )
