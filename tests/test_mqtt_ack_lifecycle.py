"""MQTT hardware ACK lifecycle regression tests.

These tests reproduce the production symptom where a genuine ``completed``
ACK left a broker-acknowledged command ``pending`` and kept the duplicate
guard blocking the next command. They also pin strict evidence validation and
late-PUBACK ordering.
"""

import json
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import MqttDeviceIdentity, RelayCommand, SmartOutlet
from app.services import dashboard_events, mqtt_service, relay_service
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C83104D8CBB0"
MQTT_USERNAME = "powerable_outlet_001"
WEBHOOK_SECRET = "test-only-ack-lifecycle-secret"


@pytest.fixture
def worker_app(app):
    """Deployment using the standalone worker (not workerless direct publish)."""

    app.config.update(
        MQTT_ENABLED=True,
        MQTT_COMMANDS_ENABLED=True,
        MQTT_APPLY_INBOUND_ENABLED=True,
        MQTT_FIRMWARE_COMPATIBLE=True,
        MQTT_DIRECT_PUBLISH_ENABLED=False,
        MQTT_BACKEND_USERNAME="powerable_backend",
        MQTT_PASSWORD="test-only-placeholder",
        MQTT_CLIENT_ID="powerable-test-worker-ack",
        MQTT_WEBHOOK_ENABLED=True,
        MQTT_WEBHOOK_SECRET=WEBHOOK_SECRET,
    )
    return app


@pytest.fixture
def device(worker_app, client):
    info = provision(worker_app, DEVICE_ID)
    create_user(worker_app, username="ack-lifecycle-user")
    sign_in(client, username="ack-lifecycle-user")
    assert (
        api_post(
            client, "/api/pairing/register", {"payload": info["payload"]}
        ).status_code
        == 201
    )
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

    with worker_app.app_context():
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
        }


def _make_command(
    outlet_id,
    command_id,
    *,
    state="on",
    socket_number=1,
    dispatch_status="published",
    ttl_seconds=None,
):
    command = RelayCommand.create(
        outlet_id=outlet_id,
        socket_number=socket_number,
        desired_state=state,
        command_id=command_id,
        ttl_seconds=ttl_seconds,
        delivery_transport="mqtt",
        mqtt_dispatch_status=dispatch_status,
        mqtt_command_topic=f"powerable/devices/{DEVICE_ID}/command",
    )
    db.session.add(command)
    db.session.commit()
    return command


def _ack_envelope(
    command_id,
    message_id,
    *,
    observed_at=None,
    status="completed",
    reported_states=None,
    socket_number=1,
    state="on",
):
    payload = {
        "schema_version": 1,
        "message_id": message_id,
        "device_id": DEVICE_ID,
        "mqtt_username": MQTT_USERNAME,
        "command_id": command_id,
        "status": status,
        "reported_states": (
            reported_states
            if reported_states is not None
            else [{"socket": socket_number, "state": state}]
        ),
    }
    if observed_at is not None:
        payload["observed_at"] = observed_at
    return {
        "topic": f"powerable/devices/{DEVICE_ID}/ack",
        "payload": payload,
        "username": MQTT_USERNAME,
        "clientid": "esp32-ack-lifecycle",
        "qos": 1,
        "retain": False,
    }


def _process(worker_app, envelope):
    settings = mqtt_service.settings_from_mapping(worker_app.config)
    with worker_app.app_context():
        return mqtt_service.process_webhook_envelope(envelope, settings=settings)


def _load(command_id):
    return db.session.scalar(
        db.select(RelayCommand).filter_by(command_id=command_id)
    )


def test_webhook_completed_ack_completes_worker_mode_command(worker_app, device):
    """The webhook must authorize ACKs on worker deployments too.

    ``process_webhook_envelope`` deliberately disables outbound dispatch, but
    it must not discard the fact that the real deployment has a command
    publisher enabled. Otherwise every worker-mode ACK is rejected as
    ``commands_disabled`` and the command stays pending forever.
    """

    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-worker-001")
        command_id = command.command_id

    result = _process(worker_app, _ack_envelope(command_id, "ack-worker-001"))

    assert result.status == "validated", (result.status, result.reason)
    assert result.applied is True, result.reason
    with worker_app.app_context():
        command = _load(command_id)
        assert command.status == "completed"
        assert command.mqtt_ack_status == "completed"
        assert command.mqtt_hardware_ack_at is not None


def test_completed_ack_releases_pending_lock_for_immediate_off(worker_app, device):
    """An ON completion must allow the immediate OFF command in production."""

    with worker_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        on_command = relay_service.issue_relay_command(
            outlet, 1, "on", user_id=1
        )
        on_command_id = on_command.command_id

    result = _process(
        worker_app,
        _ack_envelope(on_command_id, "ack-immediate-off-on"),
    )
    assert result.applied is True, result.reason

    with worker_app.app_context():
        outlet = db.session.get(SmartOutlet, device["outlet_id"])
        off_command = relay_service.issue_relay_command(
            outlet, 1, "off", user_id=1
        )
        assert off_command.command_id != on_command_id
        assert off_command.status == "pending"
        assert off_command.desired_state == "off"


def test_completed_ack_tolerates_device_clock_behind_created_at(
    worker_app, device
):
    """A device without a synced clock must not have its ACK rejected as stale."""

    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-behind-001")
        command_id = command.command_id
        behind = (command.created_at - timedelta(minutes=10)).isoformat()

    result = _process(
        worker_app,
        _ack_envelope(command_id, "ack-behind-001", observed_at=behind),
    )

    assert result.applied is True, result.reason
    with worker_app.app_context():
        command = _load(command_id)
        assert command.status == "completed"
        # The server receive instant replaces the untrusted skewed clock.
        assert command.mqtt_hardware_ack_at >= command.created_at


def test_completed_ack_tolerates_device_clock_in_future(worker_app, device):
    """A future device timestamp is discarded, not allowed to void the ACK."""

    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-future-001")
        command_id = command.command_id
        ahead = (utcnow() + timedelta(minutes=10)).isoformat()

    result = _process(
        worker_app,
        _ack_envelope(command_id, "ack-future-001", observed_at=ahead),
    )

    assert result.applied is True, result.reason
    with worker_app.app_context():
        command = _load(command_id)
        assert command.status == "completed"
        assert command.mqtt_hardware_ack_at <= utcnow()


def test_completed_ack_before_puback_completes_then_late_puback_is_ignored(
    worker_app, device
):
    """An early hardware ACK wins; a late publisher update cannot undo it."""

    with worker_app.app_context():
        command = _make_command(
            device["outlet_id"],
            "rc-ack-early-001",
            dispatch_status="queued",
        )
        command_id = command.command_id

    result = _process(worker_app, _ack_envelope(command_id, "ack-early-001"))
    assert result.applied is True, result.reason

    with worker_app.app_context():
        settings = mqtt_service.settings_from_mapping(worker_app.config)
        assert mqtt_service.record_broker_puback(command_id, settings=settings) is False
        command = _load(command_id)
        assert command.status == "completed"
        assert command.mqtt_dispatch_status != "published"


def test_duplicate_completed_ack_is_rejected_without_changing_state(
    worker_app, device
):
    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-duplicate-001")
        command_id = command.command_id

    first = _process(worker_app, _ack_envelope(command_id, "ack-duplicate-001"))
    second = _process(worker_app, _ack_envelope(command_id, "ack-duplicate-002"))

    assert first.applied is True, first.reason
    assert second.status == "rejected"
    assert second.reason == "already_processed"
    with worker_app.app_context():
        assert _load(command_id).status == "completed"


def test_completed_ack_still_requires_matching_reported_state(worker_app, device):
    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-wrong-state-001")
        command_id = command.command_id

    result = _process(
        worker_app,
        _ack_envelope(
            command_id,
            "ack-wrong-state-001",
            reported_states=[{"socket": 1, "state": "off"}],
        ),
    )

    assert result.status == "rejected"
    assert result.reason == "ack_state_mismatch"
    with worker_app.app_context():
        command = _load(command_id)
        assert command.status == "pending"
        assert command.mqtt_hardware_ack_at is None


def test_completed_ack_for_expired_command_is_rejected(worker_app, device):
    with worker_app.app_context():
        command = _make_command(
            device["outlet_id"],
            "rc-ack-expired-001",
            ttl_seconds=-5,
        )
        command_id = command.command_id

    result = _process(worker_app, _ack_envelope(command_id, "ack-expired-001"))

    assert result.status == "rejected"
    assert result.reason == "command_expired"
    with worker_app.app_context():
        assert _load(command_id).status == "expired"


def test_completed_ack_is_rejected_when_no_command_publisher_is_enabled(
    worker_app, device
):
    """Shadow mode must still refuse ACK completion."""

    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-shadow-001")
        command_id = command.command_id

    settings = mqtt_service.settings_from_mapping(worker_app.config)
    settings["MQTT_COMMANDS_ENABLED"] = False
    settings["MQTT_DIRECT_PUBLISH_ENABLED"] = False
    settings["MQTT_FIRMWARE_COMPATIBLE"] = False
    with worker_app.app_context():
        result = mqtt_service.process_webhook_envelope(
            _ack_envelope(command_id, "ack-shadow-001"), settings=settings
        )

    assert result.status == "rejected"
    assert result.reason == "commands_disabled"
    with worker_app.app_context():
        assert _load(command_id).status == "pending"


def test_completed_ack_wakes_dashboard_stream(worker_app, device):
    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-notify-001")
        command_id = command.command_id

    before = dashboard_events.current_generation()
    result = _process(worker_app, _ack_envelope(command_id, "ack-notify-001"))
    after = dashboard_events.current_generation()

    assert result.applied is True, result.reason
    assert after > before


def test_dashboard_wait_for_change_returns_without_poll_interval():
    generation = dashboard_events.current_generation()
    dashboard_events.notify()

    assert dashboard_events.wait_for_change(generation, 5.0) > generation


def test_ack_payload_remains_json_serializable_for_broker_rule(worker_app, device):
    """Sanity: the webhook adapter accepts a JSON object payload unchanged."""

    with worker_app.app_context():
        command = _make_command(device["outlet_id"], "rc-ack-serializable-001")
        command_id = command.command_id

    envelope = _ack_envelope(command_id, "ack-serializable-001")
    # EMQX may send the payload as JSON text instead of an object.
    envelope["payload"] = json.dumps(envelope["payload"])
    result = _process(worker_app, envelope)

    assert result.applied is True, result.reason
