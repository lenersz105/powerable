"""Authenticated dashboard snapshot/SSE tests."""

import json
from datetime import timedelta

from app.extensions import db
from app.models import RelayCommand, SmartOutlet
from app.services import dashboard_service
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in


def _register_outlet(app, client, device_id, username):
    info = provision(app, device_id)
    create_user(app, username=username)
    # Use an isolated client so registering a second owner cannot leave the
    # original test session signed in as a different account.
    with app.test_client() as owner_client:
        sign_in(owner_client, username=username)
        response = api_post(
            owner_client, "/api/pairing/register", {"payload": info["payload"]}
        )
        assert response.status_code == 201
        heartbeat = owner_client.post(
            "/api/device/heartbeat",
            json={"device_id": info["device_id"], "network_mode": "online"},
            headers={"X-Device-Key": info["device_secret"]},
        )
        assert heartbeat.status_code == 200
    return info


def _command(app, outlet_id, command_id, **fields):
    command = RelayCommand.create(
        outlet_id=outlet_id,
        socket_number=1,
        desired_state="on",
        command_id=command_id,
    )
    for name, value in fields.items():
        setattr(command, name, value)
    db.session.add(command)
    db.session.commit()
    return command


def test_snapshot_is_owner_scoped_and_requires_login(app, client):
    own = _register_outlet(app, client, "PA-ESP32-DA0000000001", "dash-owner")
    other = _register_outlet(app, client, "PA-ESP32-DB0000000002", "dash-other")
    sign_in(client, username="dash-owner")

    response = client.get("/api/dashboard/snapshot")
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert own["device_id"] in data["devices"]
    assert other["device_id"] not in data["devices"]
    assert data["statuses"] == [
        "pending",
        "published",
        "acknowledged",
        "completed",
        "failed",
        "expired",
        "offline",
    ]

    client.application.testing = True
    with client.session_transaction() as session:
        session.clear()
    anonymous = client.get("/api/dashboard/snapshot")
    assert anonymous.status_code in (302, 401)


def test_sse_once_stream_emits_snapshot_without_mqtt_credentials(app, client):
    info = _register_outlet(app, client, "PA-ESP32-DC0000000003", "sse-owner")
    with app.app_context():
        _command(app, info["outlet_id"], "rc-sse-001")
    sign_in(client, username="sse-owner")

    response = client.get("/api/dashboard/events?once=1")
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert "event: snapshot" in response.get_data(as_text=True)
    assert "rc-sse-001" in response.get_data(as_text=True)
    assert "MQTT_BACKEND_PASSWORD" not in response.get_data(as_text=True)


def test_display_status_distinguishes_publish_ack_and_completion(app, client):
    info = _register_outlet(app, client, "PA-ESP32-DD0000000004", "status-owner")

    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        pending = _command(app, outlet.id, "rc-status-pending")
        published = _command(
            app,
            outlet.id,
            "rc-status-published",
            mqtt_broker_acked_at=utcnow(),
        )
        acknowledged = _command(
            app,
            outlet.id,
            "rc-status-acknowledged",
            mqtt_ack_status="acknowledged",
            mqtt_acknowledged_at=utcnow(),
        )
        completed = _command(
            app,
            outlet.id,
            "rc-status-completed",
            status="completed",
            mqtt_hardware_ack_at=utcnow(),
            acknowledged_at=utcnow(),
        )
        failed = _command(app, outlet.id, "rc-status-failed", status="failed")

        assert dashboard_service.command_display_status(pending, True) == "pending"
        assert dashboard_service.command_display_status(published, True) == "published"
        assert (
            dashboard_service.command_display_status(acknowledged, True)
            == "acknowledged"
        )
        assert dashboard_service.command_display_status(completed, True) == "completed"
        assert dashboard_service.command_display_status(failed, True) == "failed"
        assert dashboard_service.command_display_status(pending, False) == "offline"

        pending_view = dashboard_service.serialize_command_view(pending, True)
        assert pending_view["desired_state"] == "on"
        assert pending_view["confirmed"] is False
        assert pending_view["display_status"] == "pending"


def test_snapshot_latest_command_uses_newer_data_first(app, client):
    info = _register_outlet(app, client, "PA-ESP32-DE0000000005", "latest-owner")
    with app.app_context():
        older = _command(app, info["outlet_id"], "rc-latest-old")
        newer = _command(app, info["outlet_id"], "rc-latest-new")
        older.created_at = utcnow() - timedelta(minutes=1)
        newer.created_at = utcnow()
        db.session.commit()

    sign_in(client, username="latest-owner")
    data = client.get("/api/dashboard/snapshot").get_json()
    device = data["devices"][info["device_id"]]
    assert device["latest_commands"]["1"]["command_id"] == "rc-latest-new"
    assert len(device["commands"]) == 2
