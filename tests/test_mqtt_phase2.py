"""Active MQTT Phase 2 lifecycle tests. No broker connection is made."""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.extensions import db
from app.models import (
    DeviceEvent,
    EnergyReading,
    MqttDeviceIdentity,
    MqttInboundMessage,
    RelayCommand,
    SmartOutlet,
)
from app.services import mqtt_service, relay_service
from app.services.device_service import apply_mqtt_availability
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C1D2E3F4A5B6"
MQTT_USERNAME = "powerable_outlet_001"


class FakeClient:
    """Minimal Paho-shaped client that records publishes without I/O."""

    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def publish(self, topic, payload, qos, retain, properties):
        if self.fail:
            raise RuntimeError("broker-unavailable")
        self.calls.append(
            {
                "topic": topic,
                "payload": payload,
                "qos": qos,
                "retain": retain,
                "properties": properties,
            }
        )
        return SimpleNamespace(mid=len(self.calls))


@pytest.fixture
def settings(app):
    values = mqtt_service.settings_from_mapping(app.config)
    values.update(
        {
            "MQTT_ENABLED": True,
            "MQTT_APPLY_INBOUND_ENABLED": True,
            "MQTT_COMMANDS_ENABLED": True,
            "MQTT_FIRMWARE_COMPATIBLE": True,
            "MQTT_BACKEND_USERNAME": "powerable_backend",
            "MQTT_PASSWORD": "test-only-placeholder",
            "MQTT_CLIENT_ID": "powerable-test-active",
            "MQTT_MAX_PUBLISH_ATTEMPTS": 3,
        }
    )
    return values


@pytest.fixture
def shadow_settings(settings):
    values = dict(settings)
    values["MQTT_COMMANDS_ENABLED"] = False
    values["MQTT_FIRMWARE_COMPATIBLE"] = False
    return values


@pytest.fixture
def device(app, client):
    info = provision(app, DEVICE_ID)
    create_user(app, username="phase2-user")
    sign_in(client, username="phase2-user")
    registered = api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    )
    assert registered.status_code == 201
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


def _enable_dispatch(identity_id):
    identity = db.session.get(MqttDeviceIdentity, identity_id)
    identity.active_dispatch_enabled = True
    db.session.commit()


def _make_command(outlet_id, command_id="rc-phase2-0001", state="on", **kwargs):
    command = RelayCommand.create(
        outlet_id=outlet_id,
        socket_number=kwargs.pop("socket_number", 1),
        desired_state=state,
        command_id=command_id,
        delivery_transport=kwargs.pop("delivery_transport", "mqtt"),
        mqtt_dispatch_status=kwargs.pop("mqtt_dispatch_status", "queued"),
        mqtt_command_topic=kwargs.pop(
            "mqtt_command_topic", f"powerable/devices/{DEVICE_ID}/command"
        ),
        **kwargs,
    )
    db.session.add(command)
    db.session.commit()
    return command


def _inbound(suffix, message_id, device, settings, *, retained=False, qos=1, **extra):
    payload = {
        "schema_version": 1,
        "message_id": message_id,
        "device_id": device["device_id"],
        "mqtt_username": MQTT_USERNAME,
    }
    payload.update(extra)
    return mqtt_service.process_inbound_message(
        f"powerable/devices/{device['device_id']}/{suffix}",
        json.dumps(payload).encode("utf-8"),
        username=MQTT_USERNAME,
        settings=settings,
        qos=qos,
        retained=retained,
    )


def test_prepare_dispatch_requires_firmware_flag_and_identity_opt_in(
    app, device, settings, shadow_settings
):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        command = RelayCommand.create(
            outlet_id=outlet.id,
            socket_number=1,
            desired_state="on",
            command_id="rc-prepare-001",
        )
        db.session.commit()

        assert (
            mqtt_service.prepare_command_dispatch(
                command, outlet, settings=shadow_settings
            )
            is False
        )
        db.session.refresh(command)
        assert command.delivery_transport == "http"
        assert command.mqtt_dispatch_status == "not_queued"

        assert (
            mqtt_service.prepare_command_dispatch(command, outlet, settings=settings)
            is False
        )

        _enable_dispatch(device["identity_id"])
        assert (
            mqtt_service.prepare_command_dispatch(
                command, outlet, settings=settings, commit=True
            )
            is True
        )
        db.session.refresh(command)
        assert command.delivery_transport == "mqtt"
        assert command.mqtt_dispatch_status == "queued"
        assert command.mqtt_command_topic == f"powerable/devices/{DEVICE_ID}/command"
        assert command.mqtt_retain is False


def test_unregistered_device_never_gets_active_dispatch(app, settings):
    info = provision(app, "PA-ESP32-EE1111111111")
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
                active_dispatch_enabled=True,
            )
        )
        command = RelayCommand.create(
            outlet_id=outlet.id,
            socket_number=1,
            desired_state="on",
            command_id="rc-unregistered-001",
        )
        db.session.commit()

        assert (
            mqtt_service.prepare_command_dispatch(
                command, outlet, settings=settings, commit=True
            )
            is False
        )
        db.session.refresh(command)
        assert command.delivery_transport == "http"
        assert command.mqtt_dispatch_status == "not_queued"


def test_publish_uses_exact_topic_qos1_and_puback_is_not_completion(
    app, device, settings
):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-publish-001")
        fake = FakeClient()
        pending = {}

        result = mqtt_service.publish_command(
            command, fake, settings=settings, pending_publishes=pending
        )
        assert result.mid == 1
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["topic"] == f"powerable/devices/{DEVICE_ID}/command"
        assert call["qos"] == 1
        assert call["retain"] is False
        assert call["properties"].MessageExpiryInterval >= 1
        assert pending == {1: "rc-publish-001"}

        payload = json.loads(call["payload"].decode("utf-8"))
        assert payload["schema_version"] == 1
        assert payload["command_id"] == "rc-publish-001"
        assert payload["device_id"] == DEVICE_ID
        assert payload["socket_number"] == 1
        assert payload["desired_state"] == "on"
        assert payload["created_at"] and payload["expires_at"]

        db.session.refresh(command)
        assert command.mqtt_broker_acked_at is None
        assert command.status == "pending"

        mqtt_service.record_broker_puback(
            command.command_id, success=True, settings=settings
        )
        db.session.refresh(command)
        assert command.status == "pending"
        assert command.acknowledged_at is None
        assert command.mqtt_dispatch_status == "published"
        assert command.mqtt_broker_acked_at is not None


def test_dispatch_claims_a_command_only_once(app, device, settings):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-dispatch-001")
        fake = FakeClient()

        assert mqtt_service.dispatch_pending_commands(
            fake, settings=settings, pending_publishes={}
        ) == 1
        assert mqtt_service.dispatch_pending_commands(
            fake, settings=settings, pending_publishes={}
        ) == 0
        assert len(fake.calls) == 1
        db.session.refresh(command)
        assert command.mqtt_dispatch_attempts == 1
        assert command.mqtt_dispatch_status == "in_flight"


def test_expired_command_is_never_published(app, device, settings):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-expired-001")
        command.expires_at = utcnow() - timedelta(seconds=1)
        db.session.commit()
        fake = FakeClient()

        with pytest.raises(mqtt_service.MqttMessageError, match="expired"):
            mqtt_service.publish_command(command, fake, settings=settings)

        assert fake.calls == []
        db.session.refresh(command)
        assert command.status == "expired"
        assert command.mqtt_dispatch_status == "expired"


def test_acknowledgement_lifecycle_only_completes_on_hardware_completion(
    app, device, settings
):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-ack-001")
        outlet = db.session.get(SmartOutlet, device["outlet_id"])

        received = _inbound(
            "ack",
            "ack-received-001",
            device,
            settings,
            command_id=command.command_id,
            status="acknowledged",
            reported_states=[],
        )
        assert received.status == "validated"
        assert received.applied is True
        db.session.refresh(command)
        assert command.status == "pending"
        assert command.mqtt_ack_status == "acknowledged"
        assert command.mqtt_hardware_ack_at is None

        completed = _inbound(
            "ack",
            "ack-completed-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        assert completed.status == "validated"
        assert completed.applied is True
        db.session.refresh(command)
        db.session.refresh(outlet)
        assert command.status == "completed"
        assert command.mqtt_hardware_ack_at is not None
        assert outlet.get_relay_state(1) == "on"


def test_completed_ack_with_contradictory_state_is_rejected(app, device, settings):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-ack-bad-001")
        result = _inbound(
            "ack",
            "ack-completed-bad-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "off"}],
        )

        assert result.status == "rejected"
        assert result.reason == "ack_state_mismatch"
        db.session.refresh(command)
        assert command.status == "pending"


def test_ack_is_ignored_when_command_dispatch_is_disabled(
    app, device, settings, shadow_settings
):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-ack-off-001")
        result = _inbound(
            "ack",
            "ack-disabled-001",
            device,
            shadow_settings,
            command_id=command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )

        assert result.reason == "commands_disabled"
        db.session.refresh(command)
        assert command.status == "pending"


def test_failed_ack_marks_command_failed(app, device, settings):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-ack-fail-001")
        result = _inbound(
            "ack",
            "ack-failed-001",
            device,
            settings,
            command_id=command.command_id,
            status="failed",
            reason="relay jammed",
            reported_states=[],
        )

        assert result.applied is True
        db.session.refresh(command)
        assert command.status == "failed"
        assert command.mqtt_ack_status == "failed"


def test_telemetry_keeps_missing_fields_null(app, device, settings):
    with app.app_context():
        result = _inbound(
            "telemetry",
            "telemetry-001",
            device,
            settings,
            socket=2,
            voltage=230.5,
            frequency=60.0,
            power_factor=0.92,
        )

        assert result.applied is True
        reading = db.session.scalar(
            db.select(EnergyReading).filter_by(
                outlet_id=device["outlet_id"], socket_number=2
            )
        )
        assert reading is not None
        assert reading.voltage == 230.5
        assert reading.current is None
        assert reading.power_watts is None
        assert reading.energy_kwh is None
        assert reading.frequency == 60.0
        assert reading.power_factor == 0.92


def test_stale_telemetry_does_not_overwrite_newer_reading(app, device, settings):
    with app.app_context():
        now = utcnow()
        _inbound(
            "telemetry",
            "telemetry-new-001",
            device,
            settings,
            socket=3,
            voltage=240,
            observed_at=now.isoformat() + "Z",
        )
        stale = _inbound(
            "telemetry",
            "telemetry-old-001",
            device,
            settings,
            socket=3,
            voltage=100,
            observed_at=(now - timedelta(minutes=5)).isoformat() + "Z",
        )

        assert stale.status == "validated"
        assert db.session.scalar(
            db.select(db.func.count(EnergyReading.id)).filter_by(
                outlet_id=device["outlet_id"], socket_number=3
            )
        ) == 1
        reading = db.session.scalar(
            db.select(EnergyReading).filter_by(
                outlet_id=device["outlet_id"], socket_number=3
            )
        )
        assert reading.voltage == 240


def test_availability_uses_newer_data_wins_and_rejects_old_boot_lwt(
    app, device, settings
):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        now = utcnow()
        first = _inbound(
            "availability",
            "availability-online-001",
            device,
            settings,
            status="online",
            boot_id="boot-2",
            observed_at=now.isoformat() + "Z",
        )
        assert first.applied is True

        old_lwt = _inbound(
            "availability",
            "availability-old-lwt-001",
            device,
            settings,
            status="offline",
            boot_id="boot-1",
            observed_at=(now + timedelta(seconds=20)).isoformat() + "Z",
        )
        assert old_lwt.applied is False
        db.session.refresh(outlet)
        assert outlet.mqtt_availability_status == "online"
        assert outlet.is_online is True

        newer_offline = _inbound(
            "availability",
            "availability-offline-001",
            device,
            settings,
            status="offline",
            boot_id="boot-2",
            observed_at=(now + timedelta(seconds=40)).isoformat() + "Z",
        )
        assert newer_offline.applied is True
        db.session.refresh(outlet)
        assert outlet.is_online is False
        assert outlet.mqtt_last_seen_at is not None


def test_http_heartbeat_does_not_roll_back_newer_mqtt_availability(
    app, device, settings
):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        future = utcnow() + timedelta(seconds=30)
        apply_mqtt_availability(
            outlet, "online", future, boot_id="boot-future"
        )
        db.session.refresh(outlet)
        mqtt_seen = outlet.last_seen_at

        response = db.session  # keep session alive across helper call
        response.flush()
        with app.test_client() as client:
            # The shared device key is valid; this heartbeat is older than the
            # MQTT evidence already stored for this outlet.
            result = client.post(
                "/api/device/heartbeat",
                json={
                    "device_id": device["device_id"],
                    "network_mode": "online",
                },
                headers={"X-Device-Key": device["device_secret"]},
            )
            assert result.status_code == 200

        db.session.refresh(outlet)
        assert outlet.last_seen_at == mqtt_seen
        assert outlet.last_seen_source == "mqtt"


def test_http_fallback_reuses_the_same_command_id_after_publish_failure(
    app, device, settings
):
    with app.app_context():
        command = RelayCommand.create(
            outlet_id=device["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-fallback-001",
            delivery_transport="mqtt",
            mqtt_dispatch_status="queued",
            mqtt_command_topic=f"powerable/devices/{DEVICE_ID}/command",
        )
        db.session.commit()

        assert mqtt_service.dispatch_pending_commands(
            FakeClient(fail=True), settings=settings, pending_publishes={}
        ) == 0
        db.session.refresh(command)
        assert command.mqtt_dispatch_status == "failed"

        pending = relay_service.get_pending_commands(device["outlet_id"])
        assert [item.command_id for item in pending] == ["rc-fallback-001"]


def test_command_issue_uses_mqtt_only_with_all_gates(app, device, monkeypatch):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        monkeypatch.setitem(app.config, "MQTT_ENABLED", True)
        monkeypatch.setitem(app.config, "MQTT_COMMANDS_ENABLED", True)
        monkeypatch.setitem(app.config, "MQTT_APPLY_INBOUND_ENABLED", True)
        monkeypatch.setitem(app.config, "MQTT_FIRMWARE_COMPATIBLE", True)
        monkeypatch.setitem(app.config, "MQTT_BACKEND_USERNAME", "powerable_backend")
        monkeypatch.setitem(app.config, "MQTT_PASSWORD", "test-only-placeholder")

        command = relay_service.issue_relay_command(outlet, 1, "on", user_id=1)
        db.session.refresh(command)
        assert command.delivery_transport == "mqtt"
        assert command.mqtt_dispatch_status == "queued"
        assert command.mqtt_command_topic == f"powerable/devices/{DEVICE_ID}/command"


@pytest.mark.parametrize(
    ("states", "expected_reason"),
    [
        (None, "missing_completion_evidence"),
        ([], "missing_completion_evidence"),
        (
            [{"socket": 1, "state": "on"}, {"socket": 1, "state": "on"}],
            "invalid_completion_evidence",
        ),
        ([{"socket": 2, "state": "on"}], "wrong_completion_socket"),
        (
            [{"socket": 1, "state": "on"}, {"socket": 2, "state": "off"}],
            "invalid_completion_evidence",
        ),
    ],
)
def test_completed_ack_requires_exact_hardware_evidence(
    app, device, settings, states, expected_reason
):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(
            device["outlet_id"], command_id="rc-strict-completion-001"
        )
        extra = {} if states is None else {"reported_states": states}
        result = _inbound(
            "ack",
            "ack-strict-completion-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            **extra,
        )

        assert result.status == "rejected"
        assert result.reason == expected_reason
        db.session.refresh(command)
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None


def test_ack_requires_per_device_active_dispatch(app, device, settings):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-identity-gate-001")
        rejected = _inbound(
            "ack",
            "ack-identity-off-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        assert rejected.status == "rejected"
        assert rejected.reason == "active_dispatch_disabled"

        _enable_dispatch(device["identity_id"])
        accepted = _inbound(
            "ack",
            "ack-identity-on-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        assert accepted.status == "validated"
        assert accepted.applied is True
        db.session.refresh(command)
        assert command.status == "completed"


def test_ack_rejects_command_without_mqtt_transport_history(app, device, settings):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        http_command = RelayCommand.create(
            outlet_id=device["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-http-history-001",
        )
        db.session.commit()
        wrong_topic = _make_command(
            device["outlet_id"],
            command_id="rc-topic-history-001",
            mqtt_command_topic="powerable/devices/PA-ESP32-999999999999/command",
        )

        http_result = _inbound(
            "ack",
            "ack-http-history-001",
            device,
            settings,
            command_id=http_command.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        topic_result = _inbound(
            "ack",
            "ack-topic-history-001",
            device,
            settings,
            command_id=wrong_topic.command_id,
            status="completed",
            reported_states=[{"socket": 1, "state": "on"}],
        )

        assert http_result.reason == "transport_mismatch"
        assert topic_result.reason == "topic_mismatch"
        db.session.refresh(http_command)
        db.session.refresh(wrong_topic)
        assert http_command.status == "pending"
        assert wrong_topic.status == "pending"


def test_shadow_mode_audits_without_operational_changes(app, device, settings):
    shadow_settings = dict(settings)
    shadow_settings["MQTT_APPLY_INBOUND_ENABLED"] = False
    shadow_settings["MQTT_COMMANDS_ENABLED"] = False
    shadow_settings["MQTT_FIRMWARE_COMPATIBLE"] = False

    with app.app_context():
        _enable_dispatch(device["identity_id"])
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        outlet.set_relay_state(1, "off")
        db.session.commit()
        command = _make_command(device["outlet_id"], command_id="rc-shadow-001")
        before_energy = db.session.scalar(db.select(db.func.count(EnergyReading.id))) or 0

        results = [
            _inbound(
                "state",
                "shadow-state-001",
                device,
                shadow_settings,
                socket=1,
                state="on",
            ),
            _inbound(
                "telemetry",
                "shadow-telemetry-001",
                device,
                shadow_settings,
                socket=1,
                voltage=230,
            ),
            _inbound(
                "availability",
                "shadow-availability-001",
                device,
                shadow_settings,
                status="offline",
            ),
            _inbound(
                "ack",
                "shadow-ack-001",
                device,
                shadow_settings,
                command_id=command.command_id,
                status="completed",
                reported_states=[{"socket": 1, "state": "on"}],
            ),
        ]

        assert all(result.status == "validated" for result in results)
        assert all(result.applied is False for result in results)
        assert (
            db.session.scalar(db.select(db.func.count(MqttInboundMessage.id))) or 0
        ) == 4
        assert (
            db.session.scalar(db.select(db.func.count(EnergyReading.id))) or 0
        ) == before_energy

        db.session.refresh(outlet)
        db.session.refresh(command)
        assert outlet.get_relay_state(1) == "off"
        assert outlet.mqtt_availability_at is None
        assert outlet.last_seen_source == "http"
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None


def test_transient_apply_failure_releases_dedupe_claim(app, device, settings, monkeypatch):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        outlet.set_relay_state(1, "off")
        db.session.commit()

        original = mqtt_service.apply_normalized_message
        attempts = []

        def fail_once(*args, **kwargs):
            attempts.append(1)
            raise mqtt_service.MqttMessageError(
                "apply_failed", "temporary processing failure"
            )

        monkeypatch.setattr(mqtt_service, "apply_normalized_message", fail_once)
        first = _inbound(
            "state",
            "retry-state-001",
            device,
            settings,
            socket=1,
            state="on",
        )
        assert first.status == "rejected"
        assert first.reason == "apply_failed"
        assert len(attempts) == 1

        monkeypatch.setattr(mqtt_service, "apply_normalized_message", original)
        second = _inbound(
            "state",
            "retry-state-001",
            device,
            settings,
            socket=1,
            state="on",
        )
        assert second.status == "validated"
        assert second.applied is True
        db.session.refresh(outlet)
        assert outlet.get_relay_state(1) == "on"


def test_terminal_transition_is_atomic_and_idempotent(app, device):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-atomic-001")
        first_view = db.session.get(RelayCommand, command.id)
        second_view = db.session.get(RelayCommand, command.id)
        before_events = (
            db.session.scalar(db.select(db.func.count(DeviceEvent.id))) or 0
        )

        relay_service.complete_command_from_hardware(
            first_view, {1: "on"}, observed_at=utcnow()
        )
        with pytest.raises(relay_service.RelayError) as error:
            relay_service.complete_command_from_hardware(
                second_view, {1: "on"}, observed_at=utcnow()
            )
        assert error.value.code == "already_processed"

        after_events = (
            db.session.scalar(db.select(db.func.count(DeviceEvent.id))) or 0
        )
        assert after_events == before_events + 1


def test_future_observed_at_is_rejected_without_blocking_later_state(
    app, device, settings
):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        outlet.set_relay_state(1, "off")
        db.session.commit()

        future = (utcnow() + timedelta(minutes=10)).isoformat() + "Z"
        invalid = _inbound(
            "state",
            "future-state-001",
            device,
            settings,
            socket=1,
            state="on",
            observed_at=future,
        )
        valid = _inbound(
            "state",
            "future-state-002",
            device,
            settings,
            socket=1,
            state="on",
            observed_at=utcnow().isoformat() + "Z",
        )

        assert invalid.status == "rejected"
        assert invalid.reason == "future_observed_at"
        assert valid.status == "validated"
        assert valid.applied is True
        db.session.refresh(outlet)
        assert outlet.get_relay_state(1) == "on"


def test_http_fallback_ack_requires_actual_socket_state(app, device):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-http-fallback-001")
        command_id = command.command_id

    headers = {"X-Device-Key": device["device_secret"]}
    url = f"/api/device/commands/{command_id}/ack"
    with app.test_client() as client:
        missing = client.post(
            url, json={"device_id": device["device_id"]}, headers=headers
        )
        wrong = client.post(
            url,
            json={"device_id": device["device_id"], "socket_state": "off"},
            headers=headers,
        )
        correct = client.post(
            url,
            json={"device_id": device["device_id"], "socket_state": "on"},
            headers=headers,
        )

    assert missing.status_code == 409
    assert missing.get_json()["error"] == "hardware_state_required"
    assert wrong.status_code == 409
    assert correct.status_code == 200

    with app.app_context():
        command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        assert command.status == "completed"
        assert outlet.get_relay_state(1) == "on"


def test_legacy_http_ack_without_socket_state_still_completes(app, device):
    with app.app_context():
        command = RelayCommand.create(
            outlet_id=device["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-legacy-ack-001",
        )
        db.session.commit()
        command_id = command.command_id

    with app.test_client() as client:
        response = client.post(
            f"/api/device/commands/{command_id}/ack",
            json={"device_id": device["device_id"]},
            headers={"X-Device-Key": device["device_secret"]},
        )
    assert response.status_code == 200
    with app.app_context():
        command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert command.status == "completed"


def test_retained_ack_cannot_complete_even_with_perfect_evidence(app, device, settings):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        command = _make_command(device["outlet_id"], command_id="rc-retained-ack-001")
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        before_states = outlet.socket_states

        result = _inbound(
            "ack",
            "ack-retained-001",
            device,
            settings,
            retained=True,
            command_id=command.command_id,
            status="completed",
            observed_at=utcnow().isoformat() + "Z",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        assert result.status == "validated"
        assert result.applied is False
        assert result.reason == mqtt_service.RETAINED_ACK_NOT_ALLOWED

        audit = db.session.scalar(
            db.select(MqttInboundMessage).filter_by(message_id="ack-retained-001")
        )
        assert audit.retained is True
        assert audit.observed_at is not None
        assert audit.reason == mqtt_service.RETAINED_ACK_NOT_ALLOWED

        db.session.refresh(command)
        db.session.refresh(outlet)
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None
        assert outlet.socket_states == before_states


def test_broker_puback_after_expiry_is_ignored(app, device, settings):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-puback-expired-001")
        command.expires_at = utcnow() - timedelta(seconds=1)
        db.session.commit()
        original_expires_at = command.expires_at

        assert (
            mqtt_service.mark_publish_attempt(
                command.command_id, client_id=settings["MQTT_CLIENT_ID"]
            )
            is False
        )
        assert (
            mqtt_service.record_broker_puback(
                command.command_id, success=True, settings=settings
            )
            is False
        )

        db.session.refresh(command)
        assert command.mqtt_broker_acked_at is None
        assert command.mqtt_dispatch_status == "queued"
        assert command.expires_at == original_expires_at
        assert command.status == "pending"


def test_dispatch_claim_honours_retry_and_lease_windows(app, device, settings):
    with app.app_context():
        command = _make_command(device["outlet_id"], command_id="rc-claim-window-001")
        future = utcnow() + timedelta(seconds=60)
        command.mqtt_dispatch_next_attempt_at = future
        command.mqtt_dispatch_lease_until = future
        db.session.commit()

        client = FakeClient()
        assert (
            mqtt_service.dispatch_pending_commands(
                client, settings=settings, pending_publishes={}
            )
            == 0
        )
        assert client.calls == []

        db.session.refresh(command)
        assert command.mqtt_dispatch_attempts == 0
        assert command.mqtt_dispatch_status == "queued"
