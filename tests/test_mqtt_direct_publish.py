"""Workerless MQTT publish tests. No broker, network, or real credentials are used."""

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.extensions import db
from app.models import MqttDeviceIdentity, RelayCommand, SmartOutlet
from app.services import mqtt_publisher, mqtt_service, relay_service
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C83104D8CBB0"
OTHER_DEVICE_ID = "PA-ESP32-FFFFFFFFFFFF"
MQTT_USERNAME = "powerable_outlet_001"
WEBHOOK_SECRET = "test-only-direct-webhook-secret"


@pytest.fixture
def direct_app(app):
    app.config.update(
        MQTT_ENABLED=True,
        MQTT_COMMANDS_ENABLED=True,
        MQTT_APPLY_INBOUND_ENABLED=True,
        MQTT_FIRMWARE_COMPATIBLE=True,
        MQTT_DIRECT_PUBLISH_ENABLED=True,
        MQTT_BACKEND_USERNAME="powerable_backend",
        MQTT_PASSWORD="test-only-placeholder",
        MQTT_CLIENT_ID="powerable-test-direct",
        MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS=1,
        MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS=1,
        MQTT_WEBHOOK_ENABLED=True,
        MQTT_WEBHOOK_SECRET=WEBHOOK_SECRET,
    )
    return app


@pytest.fixture
def device(direct_app, client):
    info = provision(direct_app, DEVICE_ID)
    create_user(direct_app, username="direct-user")
    sign_in(client, username="direct-user")
    assert api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    ).status_code == 201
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

    with direct_app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=info["device_id"])
        )
        identity = MqttDeviceIdentity(
            outlet_id=outlet.id,
            device_id=outlet.device_uid,
            mqtt_username=MQTT_USERNAME,
            enabled=True,
            active_dispatch_enabled=True,
        )
        db.session.add(identity)
        db.session.commit()
        return {
            "outlet_id": outlet.id,
            "device_id": outlet.device_uid,
            "identity_id": identity.id,
            "device_secret": info["device_secret"],
            "user_id": 1,
        }


class FakeDirectClient:
    """Paho-shaped recorder with no sockets and no background I/O."""

    def __init__(self, puback=True, publish_error=None):
        self.puback = puback
        self.publish_error = publish_error
        self.calls = []
        self.wait_calls = []
        self.connect_args = None
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.settings = None
        self.callbacks = None

    def connect_async(self, host, port, keepalive):
        self.connect_args = (host, port, keepalive)
        if self.callbacks is not None:
            self.callbacks.on_connect(self, None, None, 0, None)

    def loop_start(self):
        self.loop_started = True

    def publish(self, topic, payload, qos, retain, properties):
        if self.publish_error:
            raise self.publish_error
        mid = len(self.calls) + 1
        self.calls.append(
            {
                "topic": topic,
                "payload": json.loads(payload.decode("utf-8")),
                "qos": qos,
                "retain": retain,
                "properties": properties,
                "mid": mid,
            }
        )
        return SimpleNamespace(mid=mid)

    def wait_for_publish(self, mid, timeout=None):
        self.wait_calls.append((mid, timeout))
        return self.puback

    def disconnect(self):
        self.disconnected = True

    def loop_stop(self):
        self.loop_stopped = True


def _factory(fake):
    def create(settings, callbacks=None):
        fake.settings = settings
        fake.callbacks = callbacks
        return fake

    return create


def _make_command(outlet_id, command_id, **fields):
    command = RelayCommand.create(
        outlet_id=outlet_id,
        socket_number=1,
        desired_state="on",
        command_id=command_id,
        delivery_transport=fields.pop("delivery_transport", "mqtt"),
        mqtt_dispatch_status=fields.pop("mqtt_dispatch_status", "queued"),
        mqtt_command_topic=fields.pop(
            "mqtt_command_topic", f"powerable/devices/{DEVICE_ID}/command"
        ),
        **fields,
    )
    for name, value in fields.items():
        setattr(command, name, value)
    db.session.add(command)
    db.session.commit()
    return command


def _ack_envelope(command_id, message_id, **overrides):
    payload = {
        "schema_version": 1,
        "message_id": message_id,
        "device_id": DEVICE_ID,
        "mqtt_username": MQTT_USERNAME,
        "command_id": command_id,
        "status": "completed",
        "observed_at": utcnow().isoformat() + "Z",
        "reported_states": [{"socket": 1, "state": "on"}],
    }
    for key, value in overrides.items():
        if key in ("topic", "username", "clientid", "qos", "retain"):
            continue
        payload[key] = value
    envelope = {
        "topic": overrides.get("topic", f"powerable/devices/{DEVICE_ID}/ack"),
        "username": overrides.get("username", MQTT_USERNAME),
        "clientid": overrides.get("clientid", "esp32-direct-test"),
        "qos": overrides.get("qos", 1),
        "retain": overrides.get("retain", False),
        "payload": payload,
    }
    return envelope


def _webhook_settings(app):
    return mqtt_service.settings_from_mapping(app.config)


def test_direct_publish_success_uses_exact_topic_payload_and_bounded_client(
    direct_app, device, monkeypatch
):
    fake = FakeDirectClient(puback=True)
    monkeypatch.setattr(mqtt_service, "create_mqtt_client", _factory(fake))

    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        before_states = list(outlet.socket_states)
        command = relay_service.issue_relay_command(
            outlet, 1, "on", user_id=device["user_id"]
        )

        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["topic"] == f"powerable/devices/{DEVICE_ID}/command"
        assert call["payload"] == {
            "schema_version": 1,
            "command_id": command.command_id,
            "device_id": DEVICE_ID,
            "socket_number": 1,
            "desired_state": "on",
            "created_at": command.created_at.isoformat(),
            "expires_at": command.expires_at.isoformat(),
        }
        assert call["qos"] == 1
        assert call["retain"] is False
        assert call["properties"].MessageExpiryInterval >= 1
        assert fake.connect_args == (
            direct_app.config["MQTT_BROKER_HOST"],
            direct_app.config["MQTT_TLS_PORT"],
            direct_app.config["MQTT_KEEPALIVE_SECONDS"],
        )
        assert fake.wait_calls == [(1, 1)]
        assert fake.settings["MQTT_CLIENT_ID"].startswith("powerable-test-direct-")
        assert fake.settings["MQTT_CLIENT_ID"] != direct_app.config["MQTT_CLIENT_ID"]
        assert fake.loop_started is True
        assert fake.loop_stopped is True
        assert fake.disconnected is True

        db.session.refresh(command)
        assert command.delivery_transport == "mqtt"
        assert command.mqtt_dispatch_status == "published"
        assert command.mqtt_published_at is not None
        assert command.mqtt_broker_acked_at is not None
        assert command.mqtt_client_id == fake.settings["MQTT_CLIENT_ID"]
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None
        assert list(outlet.socket_states) == before_states
        assert [
            item.command_id for item in relay_service.get_pending_commands(outlet.id)
        ] == []


def test_direct_publish_failure_keeps_command_id_and_http_fallback(
    direct_app, device, monkeypatch
):
    fake = FakeDirectClient(publish_error=RuntimeError("broker-unavailable"))
    monkeypatch.setattr(mqtt_service, "create_mqtt_client", _factory(fake))

    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        command = relay_service.issue_relay_command(
            outlet, 1, "off", user_id=device["user_id"]
        )

        assert command.command_id.startswith("rc-")
        assert fake.calls == []
        assert fake.loop_stopped is True
        assert fake.disconnected is True
        db.session.refresh(command)
        assert command.mqtt_dispatch_status == "failed"
        assert command.mqtt_broker_acked_at is None
        assert command.status == "pending"
        assert [
            item.command_id for item in relay_service.get_pending_commands(outlet.id)
        ] == [command.command_id]


def test_direct_publish_timeout_never_claims_broker_delivery(
    direct_app, device, monkeypatch
):
    fake = FakeDirectClient(puback=False)
    monkeypatch.setattr(mqtt_service, "create_mqtt_client", _factory(fake))

    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        command = relay_service.issue_relay_command(
            outlet, 1, "on", user_id=device["user_id"]
        )

        db.session.refresh(command)
        assert len(fake.calls) == 1
        assert command.mqtt_dispatch_status == "failed"
        assert command.mqtt_broker_acked_at is None
        assert command.mqtt_last_error == "broker_puback_timeout"
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None
        assert [
            item.command_id for item in relay_service.get_pending_commands(outlet.id)
        ] == [command.command_id]


def test_claim_lease_prevents_two_direct_publishes(direct_app, device):
    fake = FakeDirectClient(puback=True)
    with direct_app.app_context():
        command = _make_command(device["outlet_id"], "rc-direct-claim-001")
        assert (
            mqtt_publisher.publish_one_direct_command(
                command.command_id,
                settings=mqtt_service.settings_from_mapping(direct_app.config),
                client_factory=_factory(fake),
            )
            is True
        )
        assert (
            mqtt_publisher.publish_one_direct_command(
                command.command_id,
                settings=mqtt_service.settings_from_mapping(direct_app.config),
                client_factory=_factory(fake),
            )
            is False
        )
        assert len(fake.calls) == 1


def test_webhook_completes_direct_command_only_with_valid_hardware_evidence(
    direct_app, device
):
    with direct_app.app_context():
        command = _make_command(
            device["outlet_id"], "rc-direct-webhook-001", mqtt_dispatch_status="published"
        )
        command_id = command.command_id
        command_db_id = command.id

    settings = _webhook_settings(direct_app)
    with direct_app.app_context():
        result = mqtt_service.process_webhook_envelope(
            _ack_envelope(command_id, "ack-direct-001"), settings=settings
        )
    assert result.status == "validated"
    assert result.applied is True

    with direct_app.app_context():
        command = db.session.get(RelayCommand, command_db_id)
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        assert command.status == "completed"
        assert command.mqtt_hardware_ack_at is not None
        assert outlet.get_relay_state(1) == "on"

    with direct_app.app_context():
        duplicate = mqtt_service.process_webhook_envelope(
            _ack_envelope(command_id, "ack-direct-002"), settings=settings
        )
    assert duplicate.status == "rejected"
    assert duplicate.reason == "already_processed"


def test_webhook_rejects_mismatched_identity_state_and_expiry(direct_app, device):
    settings = _webhook_settings(direct_app)

    with direct_app.app_context():
        wrong_state = _make_command(
            device["outlet_id"], "rc-direct-wrong-state", mqtt_dispatch_status="published"
        )
        wrong_state_id = wrong_state.command_id
    with direct_app.app_context():
        wrong = mqtt_service.process_webhook_envelope(
            _ack_envelope(
                wrong_state_id,
                "ack-direct-wrong",
                reported_states=[{"socket": 1, "state": "off"}],
            ),
            settings=settings,
        )
    assert wrong.reason == "ack_state_mismatch"

    with direct_app.app_context():
        expired = _make_command(
            device["outlet_id"], "rc-direct-expired", mqtt_dispatch_status="published"
        )
        expired_id = expired.command_id
        expired.expires_at = utcnow() - timedelta(seconds=1)
        db.session.commit()

    with direct_app.app_context():
        late = mqtt_service.process_webhook_envelope(
            _ack_envelope(expired_id, "ack-direct-late"), settings=settings
        )
    assert late.reason == "command_expired"

    with direct_app.app_context():
        unauthorized = mqtt_service.process_webhook_envelope(
            _ack_envelope(expired_id, "ack-direct-unauthorized", username="intruder"),
            settings=settings,
        )
    assert unauthorized.reason == "unknown_identity"

    with direct_app.app_context():
        wrong_device = mqtt_service.process_webhook_envelope(
            _ack_envelope(
                expired_id,
                "ack-direct-wrong-device",
                topic=f"powerable/devices/{OTHER_DEVICE_ID}/ack",
                device_id=OTHER_DEVICE_ID,
            ),
            settings=settings,
        )
    assert wrong_device.reason == "identity_mismatch"

    with direct_app.app_context():
        wrong_command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id="rc-direct-wrong-state")
        )
        expired_command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id="rc-direct-expired")
        )
        assert wrong_command.status == "pending"
        assert expired_command.status == "expired"


def test_worker_and_direct_publish_paths_are_mutually_exclusive(direct_app, device):
    settings = mqtt_service.settings_from_mapping(direct_app.config)
    assert mqtt_service.direct_publish_configured(settings) is True
    assert mqtt_service.active_dispatch_configured(settings) is False

    with direct_app.app_context():
        command = _make_command(device["outlet_id"], "rc-direct-worker-conflict")
        conflict_command_id = command.command_id
        fake = FakeDirectClient()
        assert (
            mqtt_service.dispatch_pending_commands(
                fake, settings=settings, pending_publishes={}
            )
            == 0
        )
        assert fake.calls == []

    legacy = dict(settings)
    legacy["MQTT_DIRECT_PUBLISH_ENABLED"] = False
    assert mqtt_service.direct_publish_configured(legacy) is False
    assert mqtt_service.active_dispatch_configured(legacy) is True
    assert (
        mqtt_publisher.publish_one_direct_command(
            conflict_command_id,
            settings=legacy,
            client_factory=_factory(FakeDirectClient()),
        )
        is False
    )


def test_disabled_direct_publish_leaves_command_on_http_fallback(
    direct_app, device, monkeypatch
):
    direct_app.config["MQTT_DIRECT_PUBLISH_ENABLED"] = False
    direct_app.config["MQTT_COMMANDS_ENABLED"] = False
    fake = FakeDirectClient()
    monkeypatch.setattr(mqtt_service, "create_mqtt_client", _factory(fake))

    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        command = relay_service.issue_relay_command(
            outlet, 1, "on", user_id=device["user_id"]
        )
        db.session.refresh(command)
        assert command.delivery_transport == "http"
        assert command.mqtt_dispatch_status == "not_queued"
        assert fake.calls == []
        assert [
            item.command_id for item in relay_service.get_pending_commands(outlet.id)
        ] == [command.command_id]


def test_webhook_never_enables_outbound_dispatch(direct_app, device, monkeypatch):
    direct_app.config["MQTT_WEBHOOK_ENABLED"] = True
    direct_app.config["MQTT_WEBHOOK_SECRET"] = WEBHOOK_SECRET
    settings = mqtt_service.settings_from_mapping(direct_app.config)
    envelope = {
        "topic": f"powerable/devices/{DEVICE_ID}/state",
        "username": MQTT_USERNAME,
        "clientid": "esp32-webhook-test",
        "qos": 1,
        "retain": False,
        "payload": {
            "schema_version": 1,
            "message_id": "webhook-state-direct-001",
            "device_id": DEVICE_ID,
            "mqtt_username": MQTT_USERNAME,
            "socket": 1,
            "state": "off",
            "observed_at": utcnow().isoformat() + "Z",
        },
    }
    with direct_app.app_context():
        result = mqtt_service.process_webhook_envelope(envelope, settings=settings)
    assert result.applied is True
    assert direct_app.config["MQTT_COMMANDS_ENABLED"] is True
    assert direct_app.config["MQTT_DIRECT_PUBLISH_ENABLED"] is True

    with direct_app.app_context():
        assert mqtt_service.direct_publish_configured() is True
        # The webhook itself never calls publish; outbound state is unchanged.
        assert mqtt_service.active_dispatch_configured() is False


def test_no_compatible_transport_blocks_commands(direct_app, device, monkeypatch):
    monkeypatch.setattr(relay_service, "command_transport_available", lambda outlet: False)
    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        with pytest.raises(relay_service.RelayError) as error:
            relay_service.issue_relay_command(outlet, 1, "on", user_id=1)
        assert error.value.code == "no_compatible_transport"


def test_command_dispatch_opt_in_is_explicit_and_idempotent(direct_app, device):
    with direct_app.app_context():
        identity = db.session.get(MqttDeviceIdentity, device["identity_id"])
        identity.active_dispatch_enabled = False
        db.session.commit()

        updated, changed = mqtt_service.enable_device_command_dispatch(
            DEVICE_ID, MQTT_USERNAME
        )
        assert changed is True
        assert updated.active_dispatch_enabled is True

        updated, changed = mqtt_service.enable_device_command_dispatch(
            DEVICE_ID, MQTT_USERNAME
        )
        assert changed is False
        assert updated.active_dispatch_enabled is True


def test_dashboard_uses_new_status_vocabulary_and_safe_timeout_text():
    js = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "static"
        / "js"
        / "dashboard.js"
    ).read_text(encoding="utf-8")
    css = (
        Path(__file__).resolve().parents[1]
        / "app"
        / "static"
        / "css"
        / "dashboard.css"
    ).read_text(encoding="utf-8")

    for status in ("published", "acknowledged", "completed"):
        assert f'{status}: "' in js
        assert f'data-state="{status}"' in css
    assert "Device may be offline" not in js
    assert "has no hardware confirmation yet" in js
    assert "button.disabled = !allowed || pending" in js
    assert "relay_control_allowed" in js


def test_direct_client_callback_surface_is_compatible_with_paho_factory(direct_app):
    callbacks = mqtt_publisher._DirectCallbacks()
    settings = mqtt_service.settings_from_mapping(direct_app.config)

    client = mqtt_service.create_mqtt_client(settings, callbacks=callbacks)
    assert client.on_connect == callbacks.on_connect
    assert client.on_connect_fail == callbacks.on_connect_fail
    assert client.on_disconnect == callbacks.on_disconnect
    assert client.on_subscribe == callbacks.on_subscribe
    assert client.on_publish == callbacks.on_publish
    assert client.on_message == callbacks.on_message


def test_connect_timeout_marks_failure_without_publishing(direct_app, device):
    class SilentConnectClient(FakeDirectClient):
        def connect_async(self, host, port, keepalive):
            self.connect_args = (host, port, keepalive)

    fake = SilentConnectClient()
    with direct_app.app_context():
        command = _make_command(device["outlet_id"], "rc-direct-connect-timeout")
        assert (
            mqtt_publisher.publish_one_direct_command(
                command.command_id,
                settings=mqtt_service.settings_from_mapping(direct_app.config),
                client_factory=_factory(fake),
            )
            is False
        )
        db.session.refresh(command)
        assert fake.calls == []
        assert fake.loop_started is True
        assert fake.loop_stopped is True
        assert fake.disconnected is True
        assert command.mqtt_dispatch_status == "failed"
        assert command.mqtt_last_error == "broker_connect_timeout"
        assert command.mqtt_broker_acked_at is None
        assert command.status == "pending"


def test_active_lease_blocks_overlapping_publish_claim(direct_app, device):
    settings = mqtt_service.settings_from_mapping(direct_app.config)
    first = FakeDirectClient()
    second = FakeDirectClient()

    with direct_app.app_context():
        command = _make_command(device["outlet_id"], "rc-direct-overlap-lease")
        first_pending = {}
        assert (
            mqtt_service.dispatch_pending_commands(
                first,
                settings=settings,
                pending_publishes=first_pending,
                limit=1,
                command_ids=[command.command_id],
                allow_direct=True,
            )
            == 1
        )
        db.session.refresh(command)
        assert command.mqtt_dispatch_status == "in_flight"
        assert command.mqtt_dispatch_lease_until is not None

        assert (
            mqtt_service.dispatch_pending_commands(
                second,
                settings=settings,
                pending_publishes={},
                limit=1,
                command_ids=[command.command_id],
                allow_direct=True,
            )
            == 0
        )
        assert len(first.calls) == 1
        assert second.calls == []


def test_disconnected_hardware_blocks_direct_publish(direct_app, device, monkeypatch):
    fake = FakeDirectClient()
    monkeypatch.setattr(mqtt_service, "create_mqtt_client", _factory(fake))

    with direct_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        outlet.hardware_connected = False
        outlet.hardware_status_at = utcnow()
        outlet.hardware_status_source = "http"
        db.session.commit()

        with pytest.raises(relay_service.RelayError) as error:
            relay_service.issue_relay_command(outlet, 1, "on", user_id=device["user_id"])
        assert error.value.code == "hardware_disconnected"
        assert fake.calls == []


def test_publish_failures_never_log_or_store_credentials(direct_app, device, caplog):
    import logging

    secret = direct_app.config["MQTT_PASSWORD"]
    fake = FakeDirectClient(
        publish_error=RuntimeError(f"broker rejected password={secret} for test")
    )
    with caplog.at_level(logging.WARNING, logger="app.services.mqtt_publisher"):
        with direct_app.app_context():
            command = _make_command(device["outlet_id"], "rc-direct-redaction")
            assert (
                mqtt_publisher.publish_one_direct_command(
                    command.command_id,
                    settings=mqtt_service.settings_from_mapping(direct_app.config),
                    client_factory=_factory(fake),
                )
                is False
            )
            db.session.refresh(command)
            assert secret not in (command.mqtt_last_error or "")
            assert "[REDACTED]" in (command.mqtt_last_error or "")

    assert secret not in caplog.text
    assert "[REDACTED]" in caplog.text
