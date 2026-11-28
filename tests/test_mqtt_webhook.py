"""Authenticated EMQX HTTP webhook regression tests.

All broker traffic is faked through Flask's test client. No MQTT connection,
production database, or network access is used.
"""

from datetime import timedelta

import pytest

from app.extensions import db
from app.models import MqttDeviceIdentity, MqttInboundMessage, SmartOutlet
from app.utils import to_iso, utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C83104D8CBB0"
OTHER_DEVICE_ID = "PA-ESP32-FFFFFFFFFFFF"
MQTT_USERNAME = "powerable_outlet_001"
WEBHOOK_SECRET = "test-only-webhook-secret-do-not-use"


@pytest.fixture
def webhook_app(app):
    app.config.update(
        MQTT_WEBHOOK_ENABLED=True,
        MQTT_WEBHOOK_SECRET=WEBHOOK_SECRET,
    )
    return app


def _headers(secret=WEBHOOK_SECRET):
    return {"X-PowerAble-Webhook-Secret": secret}


def _register_outlet(app, client, device_id=DEVICE_ID, username="webhook-user"):
    info = provision(app, device_id)
    create_user(app, username=username)
    sign_in(client, username=username)
    response = api_post(client, "/api/pairing/register", {"payload": info["payload"]})
    assert response.status_code == 201
    return info


def _map_identity(app, username=MQTT_USERNAME):
    with app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=DEVICE_ID)
        )
        identity = MqttDeviceIdentity(
            outlet_id=outlet.id,
            device_id=outlet.device_uid,
            mqtt_username=username,
            enabled=True,
        )
        db.session.add(identity)
        db.session.commit()
        return identity.id


def _envelope(message_id, suffix="state", payload=None, device_id=DEVICE_ID, **extra):
    if payload is None:
        payload = {
            "schema_version": 1,
            "message_id": message_id,
            "device_id": device_id,
            "socket": 1,
            "state": "on",
        }
    envelope = {
        "topic": f"powerable/devices/{device_id}/{suffix}",
        "payload": payload,
        "username": MQTT_USERNAME,
        "clientid": "test-publisher",
        "qos": 1,
        "timestamp": 1700000000000,
        "flags": {"retain": False},
    }
    envelope.update(extra)
    return envelope


def _post(client, envelope, secret=WEBHOOK_SECRET):
    return client.post("/api/mqtt/webhook", json=envelope, headers=_headers(secret))


def _count(model):
    with db.session.no_autoflush:
        return db.session.scalar(db.select(db.func.count(model.id))) or 0


def test_webhook_is_disabled_by_default(app, client):
    response = client.post("/api/mqtt/webhook", json=_envelope("disabled"))

    assert response.status_code == 404
    assert response.get_json()["error"] == "not_found"


def test_webhook_requires_valid_secret_and_is_exempt_from_csrf(webhook_app, client):
    missing = client.post("/api/mqtt/webhook", json=_envelope("missing-secret"))
    assert missing.status_code == 401
    assert missing.get_json()["error"] == "invalid_webhook_secret"

    wrong = _post(client, _envelope("wrong-secret"), secret="wrong-secret")
    assert wrong.status_code == 401
    assert wrong.get_json()["error"] == "invalid_webhook_secret"

    # A valid secret reaches the view without a browser CSRF token.
    authenticated = _post(
        client,
        _envelope("unsupported", suffix="command"),
    )
    assert authenticated.status_code == 400
    authenticated_body = authenticated.get_json()
    assert authenticated_body.get("reason") == "unsupported_message_type"
    assert authenticated_body.get("error") != "invalid_csrf"


def test_webhook_rejects_malformed_and_oversize_bodies(webhook_app, client):
    malformed = client.post(
        "/api/mqtt/webhook",
        data="{not-json",
        content_type="application/json",
        headers=_headers(),
    )
    assert malformed.status_code == 400
    assert malformed.get_json()["error"] == "invalid_request"

    webhook_app.config["MAX_CONTENT_LENGTH"] = 128
    oversize = _post(
        client,
        _envelope(
            "oversize",
            payload={"blob": "x" * 1024, "device_id": DEVICE_ID, "socket": 1},
        ),
    )
    assert oversize.status_code == 413
    assert oversize.get_json()["error"] == "request_too_large"


def test_webhook_applies_state_and_deduplicates_retries(webhook_app, client):
    info = _register_outlet(webhook_app, client)
    _map_identity(webhook_app)
    envelope = _envelope("webhook-state-001")

    first = _post(client, envelope)
    assert first.status_code == 200
    body = first.get_json()
    assert body["ok"] is True
    assert body["status"] == "validated"
    assert body["applied"] is True
    assert body["duplicate"] is False
    assert body["device_id"] == DEVICE_ID

    with webhook_app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.get_relay_state(1) == "on"
        assert _count(MqttInboundMessage) == 1

    second = _post(client, envelope)
    assert second.status_code == 200
    repeat = second.get_json()
    assert repeat["status"] == "duplicate"
    assert repeat["duplicate"] is True
    assert repeat["applied"] is False

    with webhook_app.app_context():
        assert _count(MqttInboundMessage) == 1

    # Webhook transport must not turn on any global MQTT worker flag.
    assert webhook_app.config["MQTT_ENABLED"] is False
    assert webhook_app.config["MQTT_COMMANDS_ENABLED"] is False
    assert webhook_app.config["MQTT_APPLY_INBOUND_ENABLED"] is False
    assert webhook_app.config["MQTT_FIRMWARE_COMPATIBLE"] is False


def test_payload_username_cannot_override_broker_username(webhook_app, client):
    _register_outlet(webhook_app, client)
    _map_identity(webhook_app)
    payload = {
        "schema_version": 1,
        "message_id": "webhook-spoof-001",
        "device_id": DEVICE_ID,
        "mqtt_username": "unauthorized_claim",
        "socket": 1,
        "state": "on",
    }

    response = _post(client, _envelope("spoof", payload=payload))
    assert response.status_code == 200
    assert response.get_json()["applied"] is True


def test_unauthorized_device_and_unsupported_topic_are_rejected(webhook_app, client):
    _register_outlet(webhook_app, client)
    _map_identity(webhook_app)

    other = _post(
        client,
        _envelope(
            "other-device",
            payload={
                "schema_version": 1,
                "message_id": "webhook-other-001",
                "device_id": OTHER_DEVICE_ID,
                "socket": 1,
                "state": "on",
            },
            device_id=OTHER_DEVICE_ID,
        ),
    )
    assert other.status_code == 400
    assert other.get_json()["reason"] == "identity_mismatch"

    unsupported = _post(client, _envelope("unsupported", suffix="command"))
    assert unsupported.status_code == 400
    assert unsupported.get_json()["reason"] == "unsupported_message_type"


def test_retained_ack_is_audited_but_not_applied(webhook_app, client):
    _register_outlet(webhook_app, client)
    _map_identity(webhook_app)
    ack = {
        "schema_version": 1,
        "message_id": "webhook-ack-001",
        "device_id": DEVICE_ID,
        "command_id": "rc-webhookack001",
        "status": "acknowledged",
    }

    response = _post(
        client,
        _envelope(
            "ack",
            suffix="ack",
            payload=ack,
            flags={"retain": True},
        ),
    )

    assert response.status_code == 200
    body = response.get_json()
    assert body["accepted"] is True
    assert body["applied"] is False
    assert body["reason"] == "retained_ack_not_allowed"


def test_out_of_order_telemetry_is_not_promoted_to_live(webhook_app, client):
    _register_outlet(webhook_app, client)
    _map_identity(webhook_app)

    newer = _post(
        client,
        _envelope(
            "telemetry-new",
            suffix="telemetry",
            payload={
                "schema_version": 1,
                "message_id": "webhook-telemetry-new",
                "device_id": DEVICE_ID,
                "socket": 1,
                "observed_at": to_iso(utcnow() - timedelta(seconds=5)),
                "voltage": 220,
            },
        ),
    )
    assert newer.status_code == 200
    assert newer.get_json()["applied"] is True

    older = _post(
        client,
        _envelope(
            "telemetry-old",
            suffix="telemetry",
            payload={
                "schema_version": 1,
                "message_id": "webhook-telemetry-old",
                "device_id": DEVICE_ID,
                "socket": 1,
                "observed_at": to_iso(utcnow() - timedelta(seconds=120)),
                "voltage": 230,
            },
        ),
    )
    assert older.status_code == 200
    assert older.get_json()["applied"] is False
    assert older.get_json()["reason"] == "telemetry_not_newer"


def test_mqtt_identity_cli_is_idempotent_and_inbound_only(webhook_app, client):
    info = _register_outlet(webhook_app, client)
    runner = webhook_app.test_cli_runner()
    args = [
        "configure-mqtt-identity",
        "--device-id",
        DEVICE_ID,
        "--mqtt-username",
        MQTT_USERNAME,
        "--yes",
    ]

    first = runner.invoke(args=args)
    assert first.exit_code == 0, first.output
    assert "Created" in first.output

    second = runner.invoke(args=args)
    assert second.exit_code == 0, second.output
    assert "Confirmed" in second.output

    with webhook_app.app_context():
        identities = db.session.scalars(
            db.select(MqttDeviceIdentity).filter_by(mqtt_username=MQTT_USERNAME)
        ).all()
        assert len(identities) == 1
        identity = identities[0]
        assert identity.device_id == DEVICE_ID
        assert identity.outlet_id == info["outlet_id"]
        assert identity.enabled is True
        assert identity.active_dispatch_enabled is False

    conflicting = runner.invoke(
        args=[
            "configure-mqtt-identity",
            "--device-id",
            DEVICE_ID,
            "--mqtt-username",
            "powerable_other_001",
            "--yes",
        ]
    )
    assert conflicting.exit_code != 0


def test_webhook_secret_is_not_required_when_transport_is_disabled(app, client):
    app.config.update(MQTT_WEBHOOK_ENABLED=True, MQTT_WEBHOOK_SECRET="")
    response = client.post("/api/mqtt/webhook", json=_envelope("no-secret"))

    assert response.status_code == 503
    assert response.get_json()["error"] == "webhook_not_configured"
