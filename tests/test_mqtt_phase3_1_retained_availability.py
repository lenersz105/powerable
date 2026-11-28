"""Phase 3.1 regression tests for retained MQTT availability safety.

All broker activity is faked. These tests exercise the real service path:
validation, authorization, audit/deduplication, the pre-application safety
gate, and the existing device/relay services.

No live EMQX broker or physical relay hardware is used.
"""

import json
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import (
    MqttDeviceIdentity,
    MqttInboundMessage,
    RelayCommand,
    SmartOutlet,
)
from app.services import dashboard_service, device_service, mqtt_service, relay_service
from app.services.device_service import serialize_outlet
from app.utils import utcnow
from tests.support import api_post, create_user, provision, sign_in

DEVICE_ID = "PA-ESP32-C93104D8CBB0"
MQTT_USERNAME = "powerable_outlet_001"


class FakeClient:
    """Paho-shaped publisher that records calls without broker I/O."""

    def __init__(self):
        self.calls = []

    def publish(self, topic, payload, qos, retain, properties):
        self.calls.append((topic, payload, qos, retain))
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
            "MQTT_PASSWORD": "test-only-placeholder",
            "MQTT_CLIENT_ID": "powerable-phase3-1-test",
        }
    )
    return values


@pytest.fixture
def device(app, client):
    info = provision(app, DEVICE_ID)
    user_id = create_user(app, username="retained-safety-user")
    sign_in(client, username="retained-safety-user")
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


def _inbound(suffix, message_id, device, settings, *, retained=False, **extra):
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
        retained=retained,
    )


def _outlet(app, device):
    return db.session.get(SmartOutlet, device["outlet_id"])


def _clear_connectivity(app, device):
    outlet = _outlet(app, device)
    outlet.last_seen_at = None
    outlet.hardware_connected = None
    outlet.hardware_status_at = None
    outlet.hardware_status_source = None
    outlet.network_mode = None
    outlet.connection_type = None
    outlet.network_connectivity_at = None
    outlet.network_connectivity_source = None
    outlet.connection_status = "unknown"
    outlet.mqtt_availability_at = None
    outlet.mqtt_availability_status = None
    outlet.mqtt_last_seen_at = None
    outlet.mqtt_last_boot_id = None
    db.session.commit()


def _age_connectivity(app, device, seconds=600):
    stale = utcnow() - timedelta(seconds=seconds)
    outlet = _outlet(app, device)
    outlet.last_seen_at = stale
    outlet.hardware_status_at = stale
    outlet.network_connectivity_at = stale
    db.session.commit()


def _connectivity_snapshot(outlet):
    fields = (
        "last_seen_at",
        "last_seen_source",
        "mqtt_last_seen_at",
        "mqtt_availability_at",
        "mqtt_availability_status",
        "mqtt_last_boot_id",
        "hardware_connected",
        "hardware_status_at",
        "hardware_status_source",
        "network_connectivity_at",
        "network_connectivity_source",
        "connection_status",
        "network_mode",
        "connection_type",
        "relay_state_1",
        "relay_state_2",
        "relay_state_3",
        "relay_state_1_at",
        "relay_state_2_at",
        "relay_state_3_at",
    )
    return {field: getattr(outlet, field) for field in fields}


def _assert_unchanged(before, outlet, expected_controls=False):
    db.session.refresh(outlet)
    after = _connectivity_snapshot(outlet)
    assert after == before, {
        key: (before[key], after[key])
        for key in before
        if before[key] != after[key]
    }
    assert outlet.relay_controls_enabled is expected_controls


def _audit(message_id):
    return db.session.scalar(
        db.select(MqttInboundMessage).filter_by(message_id=message_id)
    )


def _enable_dispatch(app, device):
    with app.app_context():
        identity = db.session.get(MqttDeviceIdentity, device["identity_id"])
        identity.active_dispatch_enabled = True
        db.session.commit()


def _set_active_flags(app):
    app.config.update(
        MQTT_ENABLED=True,
        MQTT_COMMANDS_ENABLED=True,
        MQTT_APPLY_INBOUND_ENABLED=True,
        MQTT_FIRMWARE_COMPATIBLE=True,
    )


def _availability(**overrides):
    payload = {
        "status": "online",
        "boot_id": "retained-boot-001",
        "hardware_status": "CONNECTED",
        "network_mode": "online",
        "connection_type": "router",
        "reason": "retained-simulator",
    }
    payload.update(overrides)
    return payload


def test_01_unseen_retained_online_without_observed_at_is_not_applied(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        result = _inbound(
            "availability",
            "phase31-retained-no-observed-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )

        assert result.status == "validated"
        assert result.applied is False
        assert result.reason == "retained_missing_observed_at"
        record = _audit("phase31-retained-no-observed-001")
        assert record.status == "validated"
        assert record.reason == "retained_missing_observed_at"
        assert record.retained is True
        assert record.duplicate_count == 0
        assert (
            device_service.apply_mqtt_availability(
                outlet, "online", None, retained=True
            )
            is False
        )
        _assert_unchanged(before, outlet)


def test_02_retained_online_with_expired_observed_at_is_not_applied(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)
        stale = (utcnow() - timedelta(minutes=10)).isoformat() + "Z"

        result = _inbound(
            "availability",
            "phase31-retained-expired-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at=stale),
        )

        assert result.status == "validated"
        assert result.applied is False
        assert result.reason == "retained_network_observation_expired"
        assert _audit("phase31-retained-expired-001").reason == (
            "retained_network_observation_expired"
        )
        _assert_unchanged(before, outlet)


def test_03_retained_online_with_malformed_observed_at_is_rejected(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        result = _inbound(
            "availability",
            "phase31-retained-malformed-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at="not-a-timestamp"),
        )

        assert result.status == "rejected"
        assert result.reason == "invalid_payload"
        assert _audit("phase31-retained-malformed-001").reason == "invalid_payload"
        _assert_unchanged(before, outlet)


def test_04_retained_online_with_excessive_future_observed_at_is_rejected(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)
        excessive = (utcnow() + timedelta(minutes=10)).isoformat() + "Z"

        result = _inbound(
            "availability",
            "phase31-retained-future-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at=excessive),
        )

        assert result.status == "rejected"
        assert result.reason == "future_observed_at"
        assert _audit("phase31-retained-future-001").reason == "future_observed_at"
        _assert_unchanged(before, outlet)


def test_05_fresh_retained_online_uses_observation_time_not_reception_time(
    app, device, settings, monkeypatch
):
    with app.app_context():
        _clear_connectivity(app, device)
        outlet = _outlet(app, device)
        observed_at = utcnow().replace(microsecond=0)
        reception_time = observed_at + timedelta(seconds=30)
        monkeypatch.setattr(mqtt_service, "utcnow", lambda: reception_time)

        result = _inbound(
            "availability",
            "phase31-retained-fresh-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at=observed_at.isoformat() + "Z"),
        )

        assert result.status == "validated"
        assert result.applied is True
        db.session.refresh(outlet)
        for field in (
            "last_seen_at",
            "mqtt_last_seen_at",
            "mqtt_availability_at",
            "network_connectivity_at",
            "hardware_status_at",
        ):
            assert getattr(outlet, field) == observed_at, field
        assert getattr(outlet, "last_seen_at") != reception_time
        assert outlet.relay_controls_enabled is True


def test_06_duplicate_retained_online_replay_after_worker_restart(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        observed_at = utcnow().isoformat() + "Z"
        first = _inbound(
            "availability",
            "phase31-retained-duplicate-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at=observed_at),
        )
        assert first.applied is True

        outlet = _outlet(app, device)
        outlet.hardware_connected = False
        outlet.hardware_status_at = utcnow()
        outlet.hardware_status_source = "http"
        db.session.commit()
        before = _connectivity_snapshot(outlet)

        replay = _inbound(
            "availability",
            "phase31-retained-duplicate-001",
            device,
            settings,
            retained=True,
            **_availability(observed_at=observed_at),
        )

        assert replay.status == "duplicate"
        assert replay.applied is False
        assert replay.reason == "duplicate_message"
        record = _audit("phase31-retained-duplicate-001")
        assert record.duplicate_count == 1
        assert record.status == "duplicate"
        _assert_unchanged(before, outlet)


def test_07_previously_unseen_retained_online_replay_after_worker_restart(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        first = _inbound(
            "availability",
            "phase31-retained-unseen-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )
        second = _inbound(
            "availability",
            "phase31-retained-unseen-002",
            device,
            settings,
            retained=True,
            **_availability(),
        )

        for result in (first, second):
            assert result.status == "validated"
            assert result.applied is False
            assert result.reason == "retained_missing_observed_at"
        assert _audit("phase31-retained-unseen-001").duplicate_count == 0
        assert _audit("phase31-retained-unseen-002").duplicate_count == 0
        _assert_unchanged(before, outlet)


def test_08_retained_message_after_deduplication_record_expiration(
    app, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        first = _inbound(
            "availability",
            "phase31-retained-expired-dedupe-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )
        assert first.reason == "retained_missing_observed_at"
        record = _audit("phase31-retained-expired-dedupe-001")
        record.expires_at = utcnow() - timedelta(seconds=1)
        db.session.commit()

        repeated = _inbound(
            "availability",
            "phase31-retained-expired-dedupe-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )
        assert repeated.status == "duplicate"
        assert repeated.applied is False

        db.session.delete(record)
        db.session.commit()
        unseen = _inbound(
            "availability",
            "phase31-retained-expired-dedupe-002",
            device,
            settings,
            retained=True,
            **_availability(),
        )
        assert unseen.status == "validated"
        assert unseen.applied is False
        assert unseen.reason == "retained_missing_observed_at"
        _assert_unchanged(before, outlet)


def test_09_live_online_availability_with_valid_hardware_evidence(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        result = _inbound(
            "availability",
            "phase31-live-online-001",
            device,
            settings,
            retained=False,
            **_availability(observed_at=utcnow().isoformat() + "Z"),
        )

        assert result.status == "validated"
        assert result.applied is True
        outlet = _outlet(app, device)
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.network_mode == "online"
        assert outlet.relay_controls_enabled is True


def test_10_live_lwt_with_matching_boot_session_applies_immediately(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        online = _inbound(
            "availability",
            "phase31-lwt-online-001",
            device,
            settings,
            **_availability(
                boot_id="lwt-boot-match", observed_at=utcnow().isoformat() + "Z"
            ),
        )
        assert online.applied is True

        # A genuine LWT cannot carry the unexpected disconnect time. It omits
        # observed_at and hardware status. The broker may deliver it with the
        # retain bit set; reception time is still the offline evidence once
        # the boot/session and ordering checks pass.
        lwt = _inbound(
            "availability",
            "phase31-lwt-offline-001",
            device,
            settings,
            retained=True,
            status="offline",
            boot_id="lwt-boot-match",
            reason="lwt",
        )

        assert lwt.status == "validated"
        assert lwt.applied is True
        assert lwt.reason is None
        record = _audit("phase31-lwt-offline-001")
        assert record.retained is True
        assert record.reason is None
        outlet = _outlet(app, device)
        assert outlet.is_online is False
        assert outlet.connection_status == "offline"
        assert outlet.mqtt_availability_status == "offline"
        assert outlet.hardware_status == "UNKNOWN"
        assert outlet.relay_controls_enabled is False


def test_11_lwt_from_obsolete_boot_session_is_not_applied(app, device, settings):
    with app.app_context():
        _clear_connectivity(app, device)
        _inbound(
            "availability",
            "phase31-lwt-current-001",
            device,
            settings,
            **_availability(
                boot_id="boot-current", observed_at=utcnow().isoformat() + "Z"
            ),
        )
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        obsolete = _inbound(
            "availability",
            "phase31-lwt-obsolete-001",
            device,
            settings,
            status="offline",
            boot_id="boot-old",
            reason="lwt",
        )

        assert obsolete.status == "validated"
        assert obsolete.applied is False
        assert obsolete.reason == "obsolete_boot_lwt"
        assert _audit("phase31-lwt-obsolete-001").reason == "obsolete_boot_lwt"
        _assert_unchanged(before, outlet, expected_controls=True)
        db.session.refresh(outlet)
        assert outlet.is_online is True


def test_12_old_retained_offline_does_not_override_newer_online_evidence(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        now = utcnow()
        _inbound(
            "availability",
            "phase31-newer-online-001",
            device,
            settings,
            **_availability(observed_at=now.isoformat() + "Z"),
        )
        outlet = _outlet(app, device)
        before = _connectivity_snapshot(outlet)

        old_lwt = _inbound(
            "availability",
            "phase31-old-retained-offline-001",
            device,
            settings,
            retained=True,
            status="offline",
            boot_id="retained-boot-001",
            reason="lwt",
            observed_at=(now - timedelta(seconds=20)).isoformat() + "Z",
        )

        assert old_lwt.status == "validated"
        assert old_lwt.applied is False
        assert old_lwt.reason == "availability_older_than_evidence"
        db.session.refresh(outlet)
        assert _connectivity_snapshot(outlet) == before
        assert outlet.mqtt_availability_status == "online"
        assert outlet.is_online is True


def test_13_reconnection_using_the_same_boot_id(app, device, settings):
    with app.app_context():
        _clear_connectivity(app, device)
        observed = utcnow()
        _inbound(
            "availability",
            "phase31-same-boot-online-001",
            device,
            settings,
            **_availability(
                boot_id="same-boot", observed_at=observed.isoformat() + "Z"
            ),
        )
        _inbound(
            "availability",
            "phase31-same-boot-lwt-001",
            device,
            settings,
            status="offline",
            boot_id="same-boot",
            reason="lwt",
        )
        outlet = _outlet(app, device)
        assert outlet.is_online is False

        reconnect = _inbound(
            "availability",
            "phase31-same-boot-reconnect-001",
            device,
            settings,
            **_availability(
                boot_id="same-boot",
                observed_at=(observed + timedelta(seconds=3)).isoformat() + "Z",
            ),
        )

        assert reconnect.applied is True
        db.session.refresh(outlet)
        assert outlet.mqtt_last_boot_id == "same-boot"
        assert outlet.mqtt_availability_status == "online"
        assert outlet.is_online is True
        assert outlet.relay_controls_enabled is True


def test_14_reconnection_using_a_new_boot_id(app, device, settings):
    with app.app_context():
        _clear_connectivity(app, device)
        observed = utcnow()
        _inbound(
            "availability",
            "phase31-new-boot-old-001",
            device,
            settings,
            **_availability(
                boot_id="boot-a", observed_at=observed.isoformat() + "Z"
            ),
        )
        outlet = _outlet(app, device)
        assert outlet.hardware_status == "CONNECTED"

        # A new boot announces network connectivity but does not inherit the
        # old boot's hardware evidence. Relays stay disabled until this boot
        # explicitly reports a fresh hardware state.
        new_boot_payload = _availability(
            boot_id="boot-b",
            observed_at=(observed + timedelta(seconds=2)).isoformat() + "Z",
        )
        del new_boot_payload["hardware_status"]
        new_boot = _inbound(
            "availability",
            "phase31-new-boot-online-001",
            device,
            settings,
            **new_boot_payload,
        )

        assert new_boot.applied is True
        db.session.refresh(outlet)
        assert outlet.mqtt_last_boot_id == "boot-b"
        assert outlet.hardware_status == "UNKNOWN"
        assert outlet.relay_controls_enabled is False

        hardware = _inbound(
            "availability",
            "phase31-new-boot-hardware-001",
            device,
            settings,
            **_availability(
                boot_id="boot-b",
                observed_at=(observed + timedelta(seconds=4)).isoformat() + "Z",
            ),
        )
        assert hardware.applied is True
        db.session.refresh(outlet)
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.relay_controls_enabled is True


def test_15_network_and_hardware_freshness_expire_independently(
    app, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        outlet = _outlet(app, device)
        stale = (utcnow() - timedelta(seconds=90)).isoformat() + "Z"

        monkeypatch = pytest.MonkeyPatch()
        try:
            monkeypatch.setitem(app.config, "DEVICE_HEARTBEAT_TIMEOUT_SECONDS", 300)
            monkeypatch.setitem(app.config, "HARDWARE_STATUS_FRESHNESS_SECONDS", 60)
            hardware_stale = _inbound(
                "availability",
                "phase31-hardware-ttl-001",
                device,
                settings,
                retained=True,
                **_availability(observed_at=stale),
            )
            assert hardware_stale.reason == "retained_hardware_observation_expired"

            monkeypatch.setitem(app.config, "DEVICE_HEARTBEAT_TIMEOUT_SECONDS", 60)
            monkeypatch.setitem(app.config, "HARDWARE_STATUS_FRESHNESS_SECONDS", 300)
            network_stale = _inbound(
                "availability",
                "phase31-network-ttl-001",
                device,
                settings,
                retained=True,
                **_availability(observed_at=stale),
            )
            assert network_stale.reason == "retained_network_observation_expired"
        finally:
            monkeypatch.undo()

        before = _connectivity_snapshot(outlet)
        assert before["mqtt_availability_at"] is None
        assert before["hardware_status_at"] is None
        assert before["network_connectivity_at"] is None


def test_16_relay_api_rejects_after_unsafe_retained_replay(app, client, device, settings):
    with app.app_context():
        _age_connectivity(app, device)
        result = _inbound(
            "availability",
            "phase31-unsafe-relay-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )
        assert result.applied is False

        response = api_post(
            client,
            f"/api/device/{device['device_id']}/relay",
            {"socket_number": 1, "desired_state": "on"},
        )
        assert response.status_code == 409
        assert response.get_json()["error"] in (
            "outlet_offline",
            "network_stale",
            "hardware_stale",
        )
        count = db.session.scalar(
            db.select(db.func.count(RelayCommand.id)).filter_by(
                outlet_id=device["outlet_id"]
            )
        )
        assert count == 0


def test_17_dashboard_and_sse_controls_stay_disabled_after_unsafe_replay(
    app, client, device, settings
):
    with app.app_context():
        _age_connectivity(app, device)
        _inbound(
            "availability",
            "phase31-unsafe-dashboard-001",
            device,
            settings,
            retained=True,
            **_availability(),
        )

        snapshot = client.get("/api/dashboard/snapshot").get_json()
        snapshot_view = snapshot["devices"][device["device_id"]]
        assert snapshot_view["relay_control_allowed"] is False
        assert snapshot_view["relay_control_reason"] == "network_stale"
        assert snapshot_view["hardware_status"] == "UNKNOWN"

        stream = client.get("/api/dashboard/events?once=1")
        body = stream.get_data(as_text=True)
        data_line = next(line[6:] for line in body.splitlines() if line.startswith("data: "))
        sse_payload = json.loads(data_line)
        sse_view = sse_payload["devices"][device["device_id"]]
        assert sse_view["relay_control_allowed"] is False
        assert sse_view["relay_control_reason"] == "network_stale"
        assert sse_view["hardware_status"] == "UNKNOWN"


def test_18_http_only_legacy_device_remains_compatible(app, client, device):
    legacy_device = provision(app, "PA-ESP32-C93104D8CBB1")
    registered = api_post(
        client, "/api/pairing/register", {"payload": legacy_device["payload"]}
    )
    assert registered.status_code == 201
    response = client.post(
        "/api/device/heartbeat",
        json={
            "device_id": legacy_device["device_id"],
            "hardware_connected": True,
            "relay_state": "OFF",
        },
        headers={"X-Device-Key": legacy_device["device_secret"]},
    )
    assert response.status_code == 200

    with app.app_context():
        outlet = db.session.scalar(
            db.select(SmartOutlet).filter_by(device_uid=legacy_device["device_id"])
        )
        assert outlet.has_hardware_status_report is True
        assert outlet.relay_controls_enabled is True
        command = relay_service.issue_relay_command(
            outlet, 1, "on", user_id=device["user_id"]
        )
        assert command.delivery_transport == "http"
        assert command.mqtt_dispatch_status == "not_queued"
        assert db.session.scalar(db.select(db.func.count(MqttInboundMessage.id))) == 0


def test_19_mqtt_and_http_connectivity_reconcile_by_source_and_freshness(
    app, client, device, settings
):
    with app.app_context():
        _clear_connectivity(app, device)
        observed = utcnow() + timedelta(seconds=10)
        mqtt_result = _inbound(
            "availability",
            "phase31-reconcile-mqtt-001",
            device,
            settings,
            **_availability(
                status="online",
                boot_id="reconcile-boot",
                hardware_status="DISCONNECTED",
                network_mode="offline",
                connection_type="access_point",
                observed_at=observed.isoformat() + "Z",
            ),
        )
        assert mqtt_result.applied is True
        outlet = _outlet(app, device)
        assert outlet.network_mode == "offline"
        assert outlet.network_connectivity_source == "mqtt"
        assert outlet.hardware_status_source == "mqtt"

        heartbeat = client.post(
            "/api/device/heartbeat",
            json={
                "device_id": device["device_id"],
                "network_mode": "online",
                "connection_type": "router",
                "hardware_status": "CONNECTED",
            },
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert heartbeat.status_code == 200
        db.session.refresh(outlet)
        # The future device clock is retained in the audit row, but it cannot
        # outrank the later HTTP receive time as operational evidence.
        assert outlet.network_mode == "online"
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.network_connectivity_source == "http"
        assert outlet.hardware_status_source == "http"
        audit = db.session.scalar(
            db.select(MqttInboundMessage).filter_by(
                message_id="phase31-reconcile-mqtt-001"
            )
        )
        assert (audit.observed_at - observed).total_seconds() < 0.001

        stale = utcnow() - timedelta(seconds=120)
        outlet.last_seen_at = stale
        outlet.network_connectivity_at = stale
        outlet.hardware_status_at = stale
        db.session.commit()
        heartbeat = client.post(
            "/api/device/heartbeat",
            json={
                "device_id": device["device_id"],
                "network_mode": "online",
                "connection_type": "router",
                "hardware_status": "CONNECTED",
            },
            headers={"X-Device-Key": device["device_secret"]},
        )
        assert heartbeat.status_code == 200
        db.session.refresh(outlet)
        assert outlet.network_mode == "online"
        assert outlet.hardware_status == "CONNECTED"
        assert outlet.network_connectivity_source == "http"
        assert outlet.hardware_status_source == "http"


def test_20_queued_command_is_not_dispatched_after_connectivity_expires(
    app, device, settings
):
    with app.app_context():
        _enable_dispatch(app, device)
        _set_active_flags(app)
        outlet = _outlet(app, device)
        command = relay_service.issue_relay_command(
            outlet, 2, "on", user_id=device["user_id"]
        )
        assert command.delivery_transport == "mqtt"
        command_id = command.command_id

        _age_connectivity(app, device)
        publisher = FakeClient()
        published = mqtt_service.dispatch_pending_commands(
            publisher, settings=settings
        )

        assert published == 0
        assert publisher.calls == []
        db.session.refresh(command)
        assert command.status == "failed"
        assert command.mqtt_last_error == "connectivity_stale"
        assert command.command_id == command_id
