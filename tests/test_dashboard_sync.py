"""Phase 3 dashboard synchronization regression tests.

These tests cover the server-side contract that the browser relies on:
generation timestamps for stale-response rejection, identical connectivity
fields in snapshots and device responses, expiry-driven gating, no-cache HTML,
validated bulk commands, and dispatch-time revalidation of queued commands.
"""

import re
from datetime import timedelta
from pathlib import Path

from app.extensions import db
from app.models import MqttDeviceIdentity, RelayCommand, SmartOutlet
from app.services import dashboard_service, mqtt_service, relay_service
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in


class FakeClient:
    """Paho-shaped publisher that records calls without broker I/O."""

    def __init__(self):
        self.calls = []

    def publish(self, topic, payload, qos, retain, properties):
        self.calls.append((topic, payload, qos, retain))
        return type("Info", (), {"mid": len(self.calls)})()


def _provision_and_register(app, client, device_id):
    info = provision(app, device_id)
    response = api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    )
    assert response.status_code == 201
    return info


def _heartbeat(client, info, hardware_status="CONNECTED"):
    return client.post(
        "/api/device/heartbeat",
        json={
            "device_id": info["device_id"],
            "network_mode": "online",
            "connection_type": "router",
            "hardware_status": hardware_status,
        },
        headers={"X-Device-Key": info["device_secret"]},
    )


def _age_connectivity(app, outlet_id, seconds=600):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        stale = utcnow() - timedelta(seconds=seconds)
        outlet.last_seen_at = stale
        outlet.hardware_status_at = stale
        db.session.commit()


def _set_active_dispatch_flags(app):
    app.config.update(
        MQTT_ENABLED=True,
        MQTT_COMMANDS_ENABLED=True,
        MQTT_APPLY_INBOUND_ENABLED=True,
        MQTT_FIRMWARE_COMPATIBLE=True,
        MQTT_COMMAND_RETAIN=False,
    )


def test_snapshot_and_device_response_share_one_connectivity_decision(app, client):
    create_user(app, username="sync-user")
    sign_in(client, username="sync-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000011")
    assert _heartbeat(client, info).status_code == 200

    snapshot = client.get("/api/dashboard/snapshot").get_json()
    device_view = snapshot["devices"][info["device_id"]]
    api_view = client.get(
        "/api/devices/" + info["device_id"]
    ).get_json()["device"]

    for key in (
        "online",
        "hardware_status",
        "hardware_label",
        "hardware_tone",
        "relay_control_allowed",
        "relay_control_reason",
        "relay_control_reason_label",
        "last_seen_at",
        "last_seen_label",
        "connection_label",
        "connection_tone",
        "network_mode_label",
        "connectivity_deadlines",
    ):
        assert device_view[key] == api_view[key], key

    assert device_view["online"] is True
    assert device_view["network_mode_label"] == "Online"
    assert device_view["relay_control_allowed"] is True
    assert device_view["connectivity_deadlines"]["network_expires_at"]
    assert device_view["connectivity_deadlines"]["hardware_expires_at"]
    assert isinstance(snapshot["revision"], int)
    assert device_view["revision"] == snapshot["revision"]

    _age_connectivity(app, info["outlet_id"])

    stale_view = client.get("/api/dashboard/snapshot").get_json()["devices"][
        info["device_id"]
    ]
    assert stale_view["online"] is False
    # Raw network mode is retained as provenance, but the display label must
    # expire with the heartbeat that established it.
    assert stale_view["network_mode"] == "online"
    assert stale_view["network_mode_label"] == "Offline"
    assert stale_view["connection_label"] == "Offline"
    assert stale_view["hardware_status"] == "UNKNOWN"
    assert stale_view["hardware_label"] == "Unknown"
    assert stale_view["relay_control_allowed"] is False
    assert stale_view["relay_control_reason"] == "network_stale"


def test_dashboard_html_is_not_cached_and_disables_bulk_controls_when_stale(
    app, client
):
    create_user(app, username="stale-page-user")
    sign_in(client, username="stale-page-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000012")
    assert _heartbeat(client, info).status_code == 200
    _age_connectivity(app, info["outlet_id"])

    response = client.get("/dashboard/")
    assert response.status_code == 200
    assert "no-store" in response.headers.get("Cache-Control", "")
    html = response.get_data(as_text=True)

    for button_id in ("all-on-btn", "all-off-btn"):
        match = re.search(
            r'<button[^>]+id="' + button_id + r'"[^>]*>', html
        )
        assert match is not None
        assert "disabled" in match.group(0)

    assert 'data-last-communication' in html
    assert 'data-dashboard-revision=' in html
    assert re.search(
        r'data-network-display[^>]*>\s*Offline\s*<', html
    ) is not None
    assert re.search(
        r'data-network-display[^>]*>\s*Online\s*<', html
    ) is None


def test_dashboard_assets_use_responsive_grid_and_expire_network_label():
    root = Path(__file__).resolve().parents[1]
    css = (root / "app" / "static" / "css" / "dashboard.css").read_text(
        encoding="utf-8"
    )
    js = (root / "app" / "static" / "js" / "dashboard.js").read_text(
        encoding="utf-8"
    )

    assert "repeat(auto-fit, minmax(min(100%, 20rem), 1fr))" in css
    assert 'derived.network_mode_label = "Offline";' in js


def test_bulk_relay_uses_per_outlet_connectivity_validation(app, client):
    create_user(app, username="bulk-user")
    sign_in(client, username="bulk-user")

    fresh = _provision_and_register(app, client, "PA-ESP32-DF0000000013")
    stale = _provision_and_register(app, client, "PA-ESP32-DF0000000014")
    assert _heartbeat(client, fresh).status_code == 200
    assert _heartbeat(client, stale).status_code == 200
    _age_connectivity(app, stale["outlet_id"])

    response = api_post(
        client, "/api/dashboard/bulk-relay", {"desired_state": "on"}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert len(data["queued"]) == 3
    assert all(
        item["device_id"] == fresh["device_id"] for item in data["queued"]
    )
    assert any(
        item["device_id"] == stale["device_id"]
        and item["code"] == "network_stale"
        for item in data["skipped"]
    )

    with app.app_context():
        stale_commands = db.session.scalar(
            db.select(db.func.count(RelayCommand.id)).filter_by(
                outlet_id=stale["outlet_id"]
            )
        )
        assert stale_commands == 0


def test_bulk_relay_rejects_when_no_outlet_is_eligible(app, client):
    create_user(app, username="bulk-stale-user")
    sign_in(client, username="bulk-stale-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000015")
    assert _heartbeat(client, info).status_code == 200
    _age_connectivity(app, info["outlet_id"])

    response = api_post(
        client, "/api/dashboard/bulk-relay", {"desired_state": "off"}
    )
    assert response.status_code == 409
    assert response.get_json()["error"] == "no_eligible_outlets"

    with app.app_context():
        count = db.session.scalar(
            db.select(db.func.count(RelayCommand.id)).filter_by(
                outlet_id=info["outlet_id"]
            )
        )
        assert count == 0


def test_http_command_poll_filters_expired_connectivity_without_db_mutation(
    app, client
):
    create_user(app, username="revalidate-user")
    sign_in(client, username="revalidate-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000016")
    assert _heartbeat(client, info).status_code == 200

    response = api_post(
        client,
        "/api/device/" + info["device_id"] + "/relay",
        {"socket_number": 1, "desired_state": "on"},
    )
    assert response.status_code == 200
    command_id = response.get_json()["command"]["command_id"]

    _age_connectivity(app, info["outlet_id"])

    with app.app_context():
        # A device poll is an HTTP GET. It must filter the command but never
        # terminalize it or change relay state as a side effect of reading.
        assert relay_service.get_pending_commands(info["outlet_id"]) == []
        command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert command.status == "pending"
        assert command.mqtt_last_error is None
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.get_relay_state(1) == "unknown"


def test_mqtt_dispatch_revalidates_connectivity_before_publish(app, client):
    _set_active_dispatch_flags(app)
    create_user(app, username="dispatch-revalidate-user")
    sign_in(client, username="dispatch-revalidate-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000017")
    assert _heartbeat(client, info).status_code == 200

    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        db.session.add(
            MqttDeviceIdentity(
                outlet_id=outlet.id,
                device_id=outlet.device_uid,
                mqtt_username="powerable_outlet_001",
                enabled=True,
                active_dispatch_enabled=True,
            )
        )
        db.session.commit()

    response = api_post(
        client,
        "/api/device/" + info["device_id"] + "/relay",
        {"socket_number": 2, "desired_state": "on"},
    )
    assert response.status_code == 200
    command_id = response.get_json()["command"]["command_id"]

    _age_connectivity(app, info["outlet_id"])

    with app.app_context():
        settings = mqtt_service.settings_from_mapping(app.config)
        publisher = FakeClient()
        assert mqtt_service.dispatch_pending_commands(publisher, settings=settings) == 0
        assert publisher.calls == []
        command = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert command.status == "failed"
        assert command.mqtt_last_error == "connectivity_stale"


def test_browser_script_has_revision_and_expiry_guards():
    """Static guard: these behaviours are exercised manually in the browser."""

    script = Path(__file__).resolve().parents[1] / "app/static/js/dashboard.js"
    source = script.read_text(encoding="utf-8")
    for marker in (
        "function acceptRevision",
        "function responseRevision",
        "function checkConnectivityExpiry",
        "function applyDevicePayload",
        "data-bulk-relay",
        "function applySnapshot",
    ):
        assert marker in source, marker

    poll_section = source.split("function pollDeviceStatus", 1)[1].split(
        "function startDashboardUpdates", 1
    )[0]
    assert "applyDevicePayload(" in poll_section

    sse_section = source.split("function startDashboardUpdates", 1)[1].split(
        "function checkConnectivityExpiry", 1
    )[0]
    assert "applySnapshot(" in sse_section
