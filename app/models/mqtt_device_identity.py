"""MQTT device identity mapping.

Phase 1 never derives a PowerAble device identity from an MQTT topic alone.
Every inbound message must carry an MQTT username (either broker-injected in
MQTT v5 User Properties or in the payload) that maps to one registered outlet
through this table. EMQX ACLs remain the authority that prevents a device
from publishing on another device's topic.
"""

from app.extensions import db
from app.utils import utcnow


class MqttDeviceIdentity(db.Model):
    """Bind one MQTT username to one exact PowerAble device ID and outlet."""

    __tablename__ = "mqtt_device_identities"

    id = db.Column(db.Integer, primary_key=True)
    outlet_id = db.Column(
        db.Integer,
        db.ForeignKey("smart_outlets.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    device_id = db.Column(db.String(64), nullable=False, index=True)
    mqtt_username = db.Column(db.String(128), unique=True, nullable=False, index=True)
    enabled = db.Column(
        db.Boolean, nullable=False, default=True, server_default=db.text("1")
    )
    # Active dispatch is a separate, explicit opt-in. A device may use MQTT
    # for inbound telemetry/state while legacy HTTP polling remains the only
    # outbound command path.
    active_dispatch_enabled = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.text("0")
    )
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    outlet = db.relationship("SmartOutlet", back_populates="mqtt_identities")

    __table_args__ = (
        db.UniqueConstraint(
            "outlet_id", "device_id", name="uq_mqtt_identity_outlet_device"
        ),
        db.CheckConstraint(
            "length(mqtt_username) > 0", name="ck_mqtt_identity_username"
        ),
    )

    def __repr__(self):
        # The username is an identity, not a password, but omit it from reprs
        # that may end up in logs.
        return f"<MqttDeviceIdentity outlet={self.outlet_id} enabled={self.enabled}>"
