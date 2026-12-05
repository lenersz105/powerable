"""MQTT Phase 2 service tests. All broker activity is faked; no live writes."""

import json
import ssl
from types import SimpleNamespace

import pytest
from paho.mqtt import client as mqtt_client
from paho.mqtt.client import CallbackAPIVersion

from app.extensions import db
from app.models import (
    EnergyReading,
    MqttDeviceIdentity,
    MqttInboundMessage,
    RelayCommand,
    SmartOutlet,
)
from app.services import mqtt_service
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-A1B2C3D4E5F6"
OTHER_DEVICE_ID = "PA-ESP32-FFFFFFFFFFFF"
MQTT_USERNAME = "powerable_outlet_001"


@pytest.fixture
def enabled_settings(app):
    settings = mqtt_service.settings_from_mapping(app.config)
    settings.update(
        {
            "MQTT_ENABLED": True,
            "MQTT_APPLY_INBOUND_ENABLED": True,
            "MQTT_COMMANDS_ENABLED": False,
            "MQTT_FIRMWARE_COMPATIBLE": False,
            "MQTT_BACKEND_USERNAME": "powerable_backend",
            "MQTT_PASSWORD": "test-only-placeholder",
        }
    )
    return settings


@pytest.fixture
def active_settings(enabled_settings):
    settings = dict(enabled_settings)
    settings.update(
        {
            "MQTT_COMMANDS_ENABLED": True,
            "MQTT_FIRMWARE_COMPATIBLE": True,
            "MQTT_CLIENT_ID": "powerable-test-active",
        }
    )
    return settings


@pytest.fixture
def registered_outlet(app, client):
    info = provision(app, DEVICE_ID)
    create_user(app, username="mqtt-tester")
    sign_in(client, username="mqtt-tester")
    response = api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    )
    assert response.status_code == 201
    heartbeat = client.post(
        "/api/device/heartbeat",
        json={
            "device_id": info["device_id"],
            "network_mode": "online",
            "hardware_status": "CONNECTED",
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert heartbeat.status_code == 200

    with app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=info["device_id"])
        )
        assert outlet is not None
        identity = MqttDeviceIdentity(
            outlet_id=outlet.id,
            device_id=outlet.device_uid,
            mqtt_username=MQTT_USERNAME,
            enabled=True,
        )
        db.session.add(identity)
        db.session.commit()
        return {
            "outlet_id": outlet.id,
            "device_id": outlet.device_uid,
            "identity_id": identity.id,
            "device_secret": info["device_secret"],
        }


def _enable_active_dispatch(app, identity_id):
    with app.app_context():
        identity = db.session.get(MqttDeviceIdentity, identity_id)
        identity.active_dispatch_enabled = True
        db.session.commit()


def _payload(message_id=None, device_id=DEVICE_ID, username=MQTT_USERNAME, **extra):
    data = {
        "mqtt_username": username,
        "device_id": device_id,
        "socket": 1,
        "state": "on",
    }
    if message_id:
        data["message_id"] = message_id
    data.update(extra)
    return json.dumps(data).encode("utf-8")


def _topic(device_id=DEVICE_ID, suffix="state"):
    return f"powerable/devices/{device_id}/{suffix}"


def _count(model):
    return db.session.scalar(db.select(db.func.count(model.id))) or 0


def test_disabled_flag_prevents_processing_and_persistence(app, registered_outlet):
    with app.app_context():
        result = mqtt_service.process_inbound_message(
            _topic(), _payload(), username=MQTT_USERNAME
        )

        assert result.status == "disabled"
        assert result.accepted is False
        assert result.reason == "mqtt_disabled"
        assert _count(MqttInboundMessage) == 0


def test_valid_state_message_is_applied_not_merely_audited(
    app, registered_outlet, enabled_settings
):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, registered_outlet["outlet_id"])
        before_energy = _count(EnergyReading)

        result = mqtt_service.process_inbound_message(
            _topic(),
            _payload(message_id="msg-valid-001"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )

        assert result.status == "validated"
        assert result.applied is True
        assert result.outlet_id == outlet.id
        assert _count(MqttInboundMessage) == 1
        db.session.refresh(outlet)
        assert outlet.get_relay_state(1) == "on"
        assert outlet.relay_state_1_at is not None
        assert _count(EnergyReading) == before_energy


def test_duplicate_message_is_not_reapplied(app, registered_outlet, enabled_settings):
    with app.app_context():
        first = mqtt_service.process_inbound_message(
            _topic(),
            _payload(message_id="msg-duplicate-001"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        outlet = db.session.get(SmartOutlet, registered_outlet["outlet_id"])
        outlet.set_relay_state(1, "off")
        db.session.commit()

        second = mqtt_service.process_inbound_message(
            _topic(),
            _payload(message_id="msg-duplicate-001"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )

        assert first.applied is True
        assert second.status == "duplicate"
        assert second.applied is False
        db.session.refresh(outlet)
        assert outlet.get_relay_state(1) == "off"
        assert _count(MqttInboundMessage) == 1
        record = db.session.scalar(db.select(MqttInboundMessage))
        assert record.duplicate_count == 1


def test_same_message_id_on_another_device_is_not_a_duplicate(
    app, client, registered_outlet, enabled_settings
):
    second = provision(app, "PA-ESP32-CCCCCCCCCCCC")
    response = api_post(
        client, "/api/pairing/register", {"payload": second["payload"]}
    )
    assert response.status_code == 201
    heartbeat = client.post(
        "/api/device/heartbeat",
        json={
            "device_id": second["device_id"],
            "network_mode": "online",
            "hardware_status": "CONNECTED",
        },
        headers={"X-Device-Key": second["device_secret"]},
    )
    assert heartbeat.status_code == 200

    with app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=second["device_id"])
        )
        db.session.add(
            MqttDeviceIdentity(
                outlet_id=outlet.id,
                device_id=outlet.device_uid,
                mqtt_username="powerable_outlet_002",
                enabled=True,
            )
        )
        db.session.commit()

    with app.app_context():
        first = mqtt_service.process_inbound_message(
            _topic(),
            _payload(message_id="shared-message-id"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        second_result = mqtt_service.process_inbound_message(
            _topic(second["device_id"]),
            _payload(
                message_id="shared-message-id",
                device_id=second["device_id"],
                username="powerable_outlet_002",
            ),
            username="powerable_outlet_002",
            settings=enabled_settings,
        )

        assert first.status == "validated"
        assert first.applied is True
        assert second_result.status == "validated"
        assert second_result.applied is True
        assert _count(MqttInboundMessage) == 2


def test_authorization_rejects_unknown_username_and_wrong_topic_device(
    app, registered_outlet, enabled_settings
):
    with app.app_context():
        unknown = mqtt_service.process_inbound_message(
            _topic(),
            _payload(username="intruder"),
            username="intruder",
            settings=enabled_settings,
        )
        wrong_topic = mqtt_service.process_inbound_message(
            _topic(OTHER_DEVICE_ID),
            _payload(device_id=OTHER_DEVICE_ID),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )

        assert unknown.reason == "unknown_identity"
        assert wrong_topic.reason == "identity_mismatch"
        assert unknown.accepted is False
        assert wrong_topic.accepted is False


def test_unregistered_device_is_rejected(app, enabled_settings):
    info = provision(app, "PA-ESP32-BBBBBBBBBBBB")
    with app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=info["device_id"])
        )
        db.session.add(
            MqttDeviceIdentity(
                outlet_id=outlet.id,
                device_id=outlet.device_uid,
                mqtt_username="powerable_unregistered",
                enabled=True,
            )
        )
        db.session.commit()

        result = mqtt_service.process_inbound_message(
            _topic(outlet.device_uid),
            _payload(
                device_id=outlet.device_uid, username="powerable_unregistered"
            ),
            username="powerable_unregistered",
            settings=enabled_settings,
        )

        assert result.reason == "not_registered"
        assert result.accepted is False


def test_topic_payload_size_and_schema_validation(app, registered_outlet, enabled_settings):
    with app.app_context():
        wildcard = mqtt_service.process_inbound_message(
            _topic("+"),
            _payload(device_id="+"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        oversized = mqtt_service.process_inbound_message(
            _topic(),
            json.dumps({"blob": "x" * 400}).encode("utf-8"),
            username=MQTT_USERNAME,
            settings={**enabled_settings, "MQTT_MAX_PAYLOAD_BYTES": 256},
        )
        bad_schema = mqtt_service.process_inbound_message(
            _topic(),
            json.dumps({"mqtt_username": MQTT_USERNAME}).encode("utf-8"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        non_finite = mqtt_service.process_inbound_message(
            _topic(DEVICE_ID, "telemetry"),
            (
                '{"mqtt_username":"powerable_outlet_001",'
                f'"device_id":"{DEVICE_ID}","socket":1,'
                '"voltage":NaN}'
            ).encode("utf-8"),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )

        assert wildcard.reason == "invalid_topic"
        assert oversized.reason == "payload_too_large"
        assert bad_schema.reason == "invalid_socket"
        assert non_finite.reason == "invalid_payload"


def test_payload_device_id_must_match_topic(app, registered_outlet, enabled_settings):
    with app.app_context():
        result = mqtt_service.process_inbound_message(
            _topic(),
            _payload(device_id=OTHER_DEVICE_ID),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        assert result.reason == "device_id_mismatch"


def test_tenant_prefixed_topic_is_rejected_until_rule_strips_prefix(
    app, registered_outlet, enabled_settings
):
    # EMQX Cloud may expose the internal ``$tenants/<id>/`` namespace prefix in
    # rule-engine ``topic``. The backend must not silently accept it (that would
    # weaken exact topic/identity validation); the rule SQL must strip it.
    prefixed = f"$tenants/t619e1a3/{_topic(DEVICE_ID, 'availability')}"
    with app.app_context():
        result = mqtt_service.process_inbound_message(
            prefixed,
            _payload(),
            username=MQTT_USERNAME,
            settings=enabled_settings,
        )
        assert result.status == "rejected"
        assert result.reason == "invalid_topic"

    assert (
        mqtt_service.parse_inbound_topic(_topic(DEVICE_ID, "availability"), enabled_settings)[1]
        == "availability"
    )


def test_broker_user_property_is_used_as_claimed_identity(
    app, registered_outlet, enabled_settings
):
    class Properties:
        UserProperty = [("mqtt_username", MQTT_USERNAME)]

    with app.app_context():
        result = mqtt_service.process_inbound_message(
            _topic(),
            json.dumps({"device_id": DEVICE_ID, "socket": 1, "state": "off"}).encode(),
            properties=Properties(),
            settings=enabled_settings,
        )
        assert result.status == "validated"
        assert result.applied is True


def test_command_topic_uses_exact_device_id_and_no_command_subscription(
    enabled_settings,
):
    topic = mqtt_service.build_command_topic(DEVICE_ID, enabled_settings)
    assert topic == f"powerable/devices/{DEVICE_ID}/command"

    with pytest.raises(mqtt_service.MqttMessageError):
        mqtt_service.build_command_topic("+", enabled_settings)

    filters = mqtt_service.build_subscription_filters(settings=enabled_settings)
    assert "powerable/devices/+/ack" in filters
    assert "powerable/devices/+/state" in filters
    assert "powerable/devices/+/telemetry" in filters
    assert "powerable/devices/+/availability" in filters
    assert not any(filter_name.endswith("/command") for filter_name in filters)


def test_publish_requires_all_explicit_gates(app, registered_outlet, enabled_settings):
    with app.app_context():
        command = RelayCommand.create(
            outlet_id=registered_outlet["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-gate-test-001",
        )
        db.session.commit()
        called = []

        class FakeClient:
            def publish(self, *args, **kwargs):
                called.append((args, kwargs))
                return SimpleNamespace(mid=1)

        with pytest.raises(mqtt_service.MqttError, match="disabled"):
            mqtt_service.publish_command(
                command, FakeClient(), settings=enabled_settings
            )
        assert called == []


def test_puback_is_delivery_evidence_not_hardware_acknowledgment(
    app, registered_outlet, enabled_settings
):
    with app.app_context():
        command = RelayCommand.create(
            outlet_id=registered_outlet["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-phase2-puback-001",
        )
        db.session.commit()
        outlet = db.session.get(SmartOutlet, registered_outlet["outlet_id"])
        before_states = outlet.socket_states

        assert mqtt_service.mark_publish_attempt(
            command.command_id, client_id=enabled_settings["MQTT_CLIENT_ID"]
        )
        assert mqtt_service.record_broker_puback(
            command.command_id, success=True, reason="Success", settings=enabled_settings
        )

        db.session.refresh(command)
        assert command.mqtt_broker_acked_at is not None
        assert command.mqtt_dispatch_status == "published"
        assert command.acknowledged_at is None
        assert command.status == "pending"
        assert command.mqtt_retain is False
        assert outlet.socket_states == before_states


def test_client_uses_v2_callback_api_and_requires_tls(enabled_settings, monkeypatch):
    captured = {}
    real_tls_set = mqtt_client.Client.tls_set

    def recording_tls_set(self, **kwargs):
        captured.update(kwargs)
        return real_tls_set(self, **kwargs)

    monkeypatch.setattr(mqtt_client.Client, "tls_set", recording_tls_set)
    client = mqtt_service.create_mqtt_client(enabled_settings)

    assert client._callback_api_version is CallbackAPIVersion.VERSION2
    assert captured["cert_reqs"] == ssl.CERT_REQUIRED
    assert captured["ca_certs"] == enabled_settings["MQTT_CA_CERT_PATH"]
    assert client._tls_insecure is False
