"""Phase 3 connectivity and relay-control safety tests (no broker I/O)."""

import json
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import MqttDeviceIdentity, MqttInboundMessage, RelayCommand, SmartOutlet
from app.services import dashboard_service, device_service, mqtt_service, relay_service
from app.services.device_service import serialize_outlet
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C83104D8CBB0"
MQTT_USERNAME = "powerable_outlet_001"
PLACEHOLDER = "test-only-placeholder"


class FakeClient:
    """Paho-shaped publish recorder; never touches a broker."""

    def __init__(self):
        self.calls = []

    def publish(self, topic, payload, qos, retain, properties):
        self.calls.append(
            {
                "topic": topic,
                "payload": payload,
                "qos": qos,
                "retain": retain,
                "properties": properties,
            }
        )
        return type("Info", (), {"mid": len(self.calls)})()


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
            "MQTT_PASSWORD": PLACEHOLDER,
            "MQTT_CLIENT_ID": "powerable-phase3-test",
        }
    )
    return values


@pytest.fixture
def device(app, client):
    info = provision(app, DEVICE_ID)
    user_id = create_user(app, username="phase3-user")
    sign_in(client, username="phase3-user")
    registered = api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    )
    assert registered.status_code == 201
    heartbeat = client.post(
        "/api/device/heartbeat",
        json={
            "device_id": info["device_id"],
            "network_mode": "online",
            "connection_type": "router",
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
            active_dispatch_enabled=False,
        )
        db.session.add(identity)
        db.session.commit()
        return {
            "outlet_id": outlet.id,
            "device_id": outlet.device_uid,
            "identity_id": identity.id,
            "device_secret": info["device_secret"],
            "user_id": user_id,
        }


def _inbound(suffix, message_id, device, settings, **extra):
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
        qos=1,
    )


def _outlet(app, device):
    return db.session.get(SmartOutlet, device["outlet_id"])


def _clear_connectivity(app, device):
    outlet = _outlet(app, device)
    outlet.hardware_connected = None
    outlet.hardware_status_at = None
    outlet.hardware_status_source = None
    outlet.network_mode = None
    outlet.connection_type = None
    outlet.network_connectivity_at = None
    outlet.network_connectivity_source = None
    db.session.commit()


def _enable_dispatch(identity_id):
    identity = db.session.get(MqttDeviceIdentity, identity_id)
    identity.active_dispatch_enabled = True
    db.session.commit()


def _set_app_flags(app, **updates):
    defaults = {
        "MQTT_ENABLED": True,
        "MQTT_COMMANDS_ENABLED": True,
        "MQTT_APPLY_INBOUND_ENABLED": True,
        "MQTT_FIRMWARE_COMPATIBLE": True,
    }
    defaults.update(updates)
    for key, value in defaults.items():
        app.config[key] = value


def test_mqtt_availability_sets_network_and_hardware_independently(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        result = _inbound(
            "availability",
            "phase3-connectivity-001",
            device,
            settings,
            status="online",
            boot_id="phase3-simulator-001",
            hardware_status="CONNECTED",
            network_mode="online",
            connection_type="router",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.status == "validated"
        assert result.applied is True

        outlet = _outlet(app, device)
        assert outlet.hardware_connected is True
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.hardware_status_source == "mqtt"
        assert outlet.network_mode == "online"
        assert outlet.connection_type == "router"
        assert outlet.network_connectivity_source == "mqtt"

        view = serialize_outlet(outlet)
        assert view["relay_control_allowed"] is True
        assert view["hardware_status"] == "CONNECTED"
        assert view["network_mode"] == "online"
        assert view["connection_type"] == "router"


def test_mqtt_online_never_infers_hardware_connectivity(app, device, settings):
    with app.app_context():
        _clear_connectivity(app, device)
        result = _inbound(
            "availability",
            "phase3-online-only-001",
            device,
            settings,
            status="online",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.mqtt_availability_status == "online"
        assert outlet.is_online is True
        assert outlet.hardware_connected is None
        assert outlet.hardware_status == "UNKNOWN"
        assert outlet.relay_controls_enabled is False
        assert outlet.relay_control_reason == "hardware_unknown"


def test_hardware_disconnected_disables_controls_and_blocks_commands(
    app, device, settings
):
    with app.app_context():
        result = _inbound(
            "availability",
            "phase3-hardware-off-001",
            device,
            settings,
            status="online",
            hardware_status="DISCONNECTED",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.hardware_status == "DISCONNECTED"
        assert outlet.relay_controls_enabled is False

        with pytest.raises(relay_service.RelayError) as error:
            relay_service.issue_relay_command(outlet, 1, "on", user_id=device["user_id"])
        assert error.value.code == "hardware_disconnected"


def test_unknown_hardware_status_disables_controls(app, device, settings):
    with app.app_context():
        result = _inbound(
            "availability",
            "phase3-hardware-unknown-001",
            device,
            settings,
            status="online",
            hardware_status="UNKNOWN",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.hardware_connected is None
        assert outlet.relay_controls_enabled is False
        assert outlet.relay_control_reason == "hardware_unknown"


def test_stale_hardware_status_is_replaced_by_a_fresh_report(app, device, settings):
    with app.app_context():
        outlet = _outlet(app, device)
        outlet.hardware_status_at = utcnow() - timedelta(seconds=300)
        outlet.hardware_status_source = "mqtt"
        db.session.commit()
        assert outlet.relay_controls_enabled is False
        assert outlet.relay_control_reason == "hardware_stale"

        result = _inbound(
            "availability",
            "phase3-hardware-refresh-001",
            device,
            settings,
            status="online",
            hardware_status="CONNECTED",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        db.session.refresh(outlet)
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.relay_controls_enabled is True


def test_offline_new_boot_and_reconnection_are_handled_safely(app, device, settings):
    with app.app_context():
        now = utcnow()
        _inbound(
            "availability",
            "phase3-boot-a-001",
            device,
            settings,
            status="online",
            boot_id="boot-a",
            hardware_status="CONNECTED",
            observed_at=now.isoformat() + "Z",
        )
        outlet = _outlet(app, device)
        assert outlet.relay_controls_enabled is True

        _inbound(
            "availability",
            "phase3-boot-a-offline-001",
            device,
            settings,
            status="offline",
            boot_id="boot-a",
            observed_at=(now + timedelta(seconds=5)).isoformat() + "Z",
        )
        db.session.refresh(outlet)
        assert outlet.is_online is False
        assert outlet.relay_controls_enabled is False

        # A new boot with no hardware report must not inherit the old boot's
        # CONNECTED evidence.
        _inbound(
            "availability",
            "phase3-boot-b-001",
            device,
            settings,
            status="online",
            boot_id="boot-b",
            observed_at=(now + timedelta(seconds=10)).isoformat() + "Z",
        )
        db.session.refresh(outlet)
        assert outlet.mqtt_availability_status == "online"
        assert outlet.is_online is True
        assert outlet.hardware_connected is None
        assert outlet.relay_control_reason == "hardware_unknown"

        _inbound(
            "availability",
            "phase3-boot-b-hardware-001",
            device,
            settings,
            status="online",
            boot_id="boot-b",
            hardware_status="CONNECTED",
            observed_at=(now + timedelta(seconds=15)).isoformat() + "Z",
        )
        db.session.refresh(outlet)
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.relay_controls_enabled is True


def test_backward_compatible_availability_does_not_change_connectivity(
    app, device, settings
):
    with app.app_context():
        result = _inbound(
            "availability",
            "phase3-compat-001",
            device,
            settings,
            status="online",
            boot_id="compat-boot",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.mqtt_availability_status == "online"
        assert outlet.network_mode == "online"
        assert outlet.connection_type == "router"
        assert outlet.hardware_connected is True
        assert outlet.hardware_status_source == "http"


@pytest.mark.parametrize(
    ("extra", "reason"),
    [
        ({"hardware_status": "MAYBE"}, "invalid_connectivity"),
        ({"hardware_status": 1}, "invalid_connectivity"),
        ({"network_mode": "mesh"}, "invalid_connectivity"),
        ({"connection_type": "bluetooth"}, "invalid_connectivity"),
        (
            {"hardware_status": "CONNECTED", "hardware_connected": False},
            "invalid_connectivity",
        ),
        ({"hardware_connected": "yes"}, "invalid_connectivity"),
    ],
)
def test_invalid_connectivity_payloads_are_rejected(
    app, device, settings, extra, reason
):
    with app.app_context():
        outlet = _outlet(app, device)
        before = (
            outlet.hardware_connected,
            outlet.network_mode,
            outlet.connection_type,
        )
        result = _inbound(
            "availability",
            "phase3-invalid-" + str(abs(hash(str(extra)))),
            device,
            settings,
            status="online",
            **extra,
        )
        assert result.status == "rejected"
        assert result.reason == reason
        db.session.refresh(outlet)
        assert (
            outlet.hardware_connected,
            outlet.network_mode,
            outlet.connection_type,
        ) == before


def test_mqtt_and_http_connectivity_reconcile_by_freshness_and_source(
    app, client, device, settings
):
    with app.app_context():
        future = utcnow() + timedelta(seconds=15)
        result = _inbound(
            "availability",
            "phase3-reconcile-mqtt-001",
            device,
            settings,
            status="online",
            network_mode="offline",
            connection_type="access_point",
            hardware_status="DISCONNECTED",
            observed_at=future.isoformat() + "Z",
        )
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.network_mode == "offline"
        assert outlet.hardware_connected is False
        assert outlet.hardware_status_source == "mqtt"

        response = client.post(
            "/api/device/heartbeat",
            json={
                "device_id": device["device_id"],
                "network_mode": "online",
                "connection_type": "router",
                "hardware_status": "CONNECTED",
            },
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert response.status_code == 200
        db.session.refresh(outlet)
        # Accepted device clock skew is audit evidence only. Operational
        # freshness is capped by the MQTT receive time, which preceded this
        # heartbeat, so the newer HTTP evidence wins.
        assert outlet.network_mode == "online"
        assert outlet.hardware_connected is True
        assert outlet.hardware_status_source == "http"
        audit = db.session.scalar(
            db.select(MqttInboundMessage).filter_by(
                message_id="phase3-reconcile-mqtt-001"
            )
        )
        assert (audit.observed_at - future).total_seconds() < 0.001

        outlet.hardware_status_at = utcnow() - timedelta(seconds=120)
        outlet.network_connectivity_at = utcnow() - timedelta(seconds=120)
        outlet.last_seen_at = utcnow() - timedelta(seconds=120)
        db.session.commit()
        response = client.post(
            "/api/device/heartbeat",
            json={
                "device_id": device["device_id"],
                "network_mode": "online",
                "connection_type": "router",
                "hardware_status": "CONNECTED",
            },
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert response.status_code == 200
        db.session.refresh(outlet)
        assert outlet.network_mode == "online"
        assert outlet.hardware_connected is True
        assert outlet.network_connectivity_source == "http"
        assert outlet.hardware_status_source == "http"


def test_authorized_dispatch_keeps_one_command_id_until_hardware_confirmation(
    app, device, settings, monkeypatch
):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        _set_app_flags(app)
        outlet = _outlet(app, device)
        command = relay_service.issue_relay_command(
            outlet, 2, "on", user_id=device["user_id"]
        )
        assert command.delivery_transport == "mqtt"
        assert command.status == "pending"

        client = FakeClient()
        published = mqtt_service.dispatch_pending_commands(
            client,
            settings=mqtt_service.settings_from_mapping(app.config),
        )
        assert published == 1
        assert len(client.calls) == 1
        assert client.calls[0]["topic"] == (
            f"powerable/devices/{DEVICE_ID}/command"
        )
        assert client.calls[0]["retain"] is False
        assert client.calls[0]["qos"] == 1
        payload = json.loads(client.calls[0]["payload"])
        assert payload["command_id"] == command.command_id

        db.session.refresh(command)
        assert command.status == "pending"
        assert command.mqtt_broker_acked_at is None

        mqtt_service.record_broker_puback(
            command.command_id, success=True, settings=settings
        )
        db.session.refresh(command)
        assert command.mqtt_dispatch_status == "published"
        assert command.mqtt_broker_acked_at is not None
        assert command.status == "pending"

        ack = _inbound(
            "ack",
            "phase3-ack-complete-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            observed_at=utcnow().isoformat() + "Z",
            reported_states=[{"socket": 2, "state": "on"}],
        )
        assert ack.applied is True
        db.session.refresh(command)
        assert command.status == "completed"
        assert command.command_id == payload["command_id"]
        assert command.mqtt_hardware_ack_at is not None
        db.session.refresh(outlet)
        assert outlet.get_relay_state(2) == "on"


def test_unauthorized_dispatch_falls_back_to_http_and_disconnected_hardware_is_blocked(
    app, device, settings, monkeypatch
):
    with app.app_context():
        _set_app_flags(app)
        outlet = _outlet(app, device)

        # Identity exists but has no active_dispatch_enabled opt-in.
        command = relay_service.issue_relay_command(
            outlet, 1, "off", user_id=device["user_id"]
        )
        assert command.delivery_transport == "http"
        assert command.mqtt_dispatch_status == "not_queued"

        assert mqtt_service.active_dispatch_configured(
            mqtt_service.settings_from_mapping(app.config)
        ) is True
        assert not mqtt_service.resolve_active_dispatch_identity(outlet)

        result = _inbound(
            "availability",
            "phase3-unauthorized-disconnect-001",
            device,
            settings,
            status="online",
            hardware_status="DISCONNECTED",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.applied is True
        db.session.refresh(outlet)
        with pytest.raises(relay_service.RelayError) as error:
            relay_service.issue_relay_command(
                outlet, 3, "on", user_id=device["user_id"]
            )
        assert error.value.code == "hardware_disconnected"


def test_incorrect_duplicate_and_expired_acks_cannot_complete_commands(
    app, device, settings, monkeypatch
):
    with app.app_context():
        _enable_dispatch(device["identity_id"])
        _set_app_flags(app)
        outlet = _outlet(app, device)
        command = relay_service.issue_relay_command(
            outlet, 3, "off", user_id=device["user_id"]
        )
        observed = utcnow().isoformat() + "Z"

        wrong_socket = _inbound(
            "ack",
            "phase3-wrong-socket-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            observed_at=observed,
            reported_states=[{"socket": 1, "state": "off"}],
        )
        assert wrong_socket.status == "rejected"

        wrong_state = _inbound(
            "ack",
            "phase3-wrong-state-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            observed_at=observed,
            reported_states=[{"socket": 3, "state": "on"}],
        )
        assert wrong_state.status == "rejected"

        db.session.refresh(command)
        assert command.status == "pending"

        correct = _inbound(
            "ack",
            "phase3-correct-ack-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            observed_at=observed,
            reported_states=[{"socket": 3, "state": "off"}],
        )
        assert correct.applied is True
        duplicate = _inbound(
            "ack",
            "phase3-correct-ack-001",
            device,
            settings,
            command_id=command.command_id,
            status="completed",
            observed_at=observed,
            reported_states=[{"socket": 3, "state": "off"}],
        )
        assert duplicate.status == "duplicate"
        db.session.refresh(command)
        assert command.status == "completed"

        expired = RelayCommand.create(
            outlet_id=device["outlet_id"],
            socket_number=1,
            desired_state="on",
            command_id="rc-phase3-expired-001",
            delivery_transport="mqtt",
            mqtt_dispatch_status="queued",
            mqtt_command_topic=f"powerable/devices/{DEVICE_ID}/command",
        )
        expired.expires_at = utcnow() - timedelta(seconds=1)
        db.session.add(expired)
        db.session.commit()
        expired_ack = _inbound(
            "ack",
            "phase3-expired-ack-001",
            device,
            settings,
            command_id=expired.command_id,
            status="completed",
            observed_at=utcnow().isoformat() + "Z",
            reported_states=[{"socket": 1, "state": "on"}],
        )
        assert expired_ack.status == "rejected"
        assert expired_ack.reason == "command_expired"
        db.session.refresh(expired)
        assert expired.status == "expired"


def test_http_fallback_and_legacy_heartbeat_remain_compatible(
    app, client, device, settings, monkeypatch
):
    with app.app_context():
        _set_app_flags(app, MQTT_COMMANDS_ENABLED=False, MQTT_FIRMWARE_COMPATIBLE=False)
        outlet = _outlet(app, device)
        command = relay_service.issue_relay_command(
            outlet, 1, "off", user_id=device["user_id"]
        )
        command_id = command.command_id

        poll = client.get(
            f"/api/device/commands?device_id={DEVICE_ID}",
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert poll.status_code == 200
        assert any(item["command_id"] == command_id for item in poll.json["commands"])

        denied = client.post(
            f"/api/device/commands/{command_id}/ack",
            json={"device_id": DEVICE_ID},
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert denied.status_code == 200

        legacy_heartbeat = client.post(
            "/api/device/heartbeat",
            json={
                "device_id": DEVICE_ID,
                "hardware_connected": True,
                "relay_state": "ON",
            },
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert legacy_heartbeat.status_code == 200
        assert legacy_heartbeat.json["device"]["hardware_status"] == "CONNECTED"
        assert legacy_heartbeat.json["device"]["hardware_status_source"] == "http"
        assert legacy_heartbeat.json["device"]["sockets"]["1"]["relay_state"] == "on"


def test_shadow_mode_still_disables_all_operational_apply(app, device, settings):
    with app.app_context():
        shadow = dict(settings)
        shadow["MQTT_APPLY_INBOUND_ENABLED"] = False
        shadow["MQTT_COMMANDS_ENABLED"] = False
        shadow["MQTT_FIRMWARE_COMPATIBLE"] = False
        outlet = _outlet(app, device)
        before = (
            outlet.hardware_connected,
            outlet.network_mode,
            outlet.mqtt_availability_status,
        )
        result = _inbound(
            "availability",
            "phase3-shadow-001",
            device,
            shadow,
            status="offline",
            hardware_status="DISCONNECTED",
            network_mode="offline",
            observed_at=utcnow().isoformat() + "Z",
        )
        assert result.status == "validated"
        assert result.applied is False
        db.session.refresh(outlet)
        assert (
            outlet.hardware_connected,
            outlet.network_mode,
            outlet.mqtt_availability_status,
        ) == before
        assert mqtt_service.active_dispatch_configured(shadow) is False


def test_dashboard_reports_connectivity_independently(app, client, device):
    with app.app_context():
        snapshot = dashboard_service.build_owner_snapshot(device["user_id"])
        entry = snapshot["devices"][DEVICE_ID]
        assert entry["hardware_status"] == "CONNECTED"
        assert entry["network_mode"] == "online"
        assert entry["connection_type"] == "router"
        assert entry["relay_control_allowed"] is True
        assert "expired" in snapshot["statuses"]

        page = client.get("/dashboard/")
        assert page.status_code == 200
        html = page.get_data(as_text=True)
        button_fragment = html.split('data-device-id="' + DEVICE_ID + '"', 1)[1]
        button_fragment = button_fragment.split("</article>", 1)[0]
        assert "disabled" not in button_fragment.split("data-relay-toggle", 1)[1][:120]


def test_provisioning_clears_connectivity_provenance(app):
    with app.app_context():
        outlet, _code, _payload, _secret = device_service.provision_device(
            "PA-ESP32-FEEDFACE0001"
        )
        now = utcnow()
        outlet.hardware_connected = True
        outlet.hardware_status_at = now
        outlet.hardware_status_source = "mqtt"
        outlet.network_mode = "online"
        outlet.connection_type = "router"
        outlet.network_connectivity_at = now
        outlet.network_connectivity_source = "mqtt"
        db.session.commit()

        reprovisioned, _code, _payload, _secret = device_service.provision_device(
            "PA-ESP32-FEEDFACE0001"
        )
        assert reprovisioned.id == outlet.id
        assert reprovisioned.hardware_connected is None
        assert reprovisioned.hardware_status_at is None
        assert reprovisioned.hardware_status_source is None
        assert reprovisioned.network_mode is None
        assert reprovisioned.connection_type is None
        assert reprovisioned.network_connectivity_at is None
        assert reprovisioned.network_connectivity_source is None


def test_stale_network_disables_controls_even_with_fresh_hardware(app, device):
    with app.app_context():
        outlet = _outlet(app, device)
        outlet.hardware_connected = True
        outlet.hardware_status_at = utcnow()
        outlet.hardware_status_source = "mqtt"
        outlet.last_seen_at = utcnow() - timedelta(seconds=300)
        db.session.commit()
        assert outlet.hardware_status_is_fresh is True
        assert outlet.relay_controls_enabled is False
        assert outlet.relay_control_reason == "network_stale"
