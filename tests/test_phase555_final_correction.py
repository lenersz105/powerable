"""Phase 5.5.5 targeted final-correction regressions.

These tests exercise the real HTTP and MQTT service paths with an in-memory
database and a fake Paho-shaped inbound call. No broker, firmware, physical
relay, or production database is used.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest

from app.extensions import db
from app.models import EnergyReading, MqttDeviceIdentity, MqttInboundMessage, SmartOutlet
from app.routes import api as api_routes
from app.services import device_service, energy_service, mqtt_service, telemetry_service
from app.services.energy_service import EnergyError
from app.utils import to_iso, utcnow
from tests.support import api_post, create_user, provision, sign_in


MQTT_USERNAME = "powerable_outlet_001"


@pytest.fixture
def mqtt_settings(app):
    values = mqtt_service.settings_from_mapping(app.config)
    values.update(
        {
            "MQTT_ENABLED": True,
            "MQTT_APPLY_INBOUND_ENABLED": True,
            "MQTT_BACKEND_USERNAME": "powerable_backend",
            "MQTT_PASSWORD": "test-only-placeholder",
            "MQTT_CLIENT_ID": "phase555-correction-test",
        }
    )
    return values


def _provision(app, client, device_id, username):
    username = username.lower()
    create_user(app, username=username)
    sign_in(client, username=username)
    info = provision(app, device_id)
    response = api_post(client, "/api/pairing/register", {"payload": info["payload"]})
    assert response.status_code == 201
    return info


def _enable_mqtt_identity(app, info):
    with app.app_context():
        identity = MqttDeviceIdentity(
            outlet_id=info["outlet_id"],
            device_id=info["device_id"],
            mqtt_username=MQTT_USERNAME,
            enabled=True,
        )
        db.session.add(identity)
        db.session.commit()


def _make_trusted(app, outlet_id):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        now = utcnow()
        outlet.last_seen_at = now
        outlet.connection_status = "online"
        outlet.network_mode = "router"
        outlet.connection_type = "router"
        outlet.hardware_status_at = now
        outlet.hardware_connected = True
        db.session.commit()


def _set_relay(app, outlet_id, socket_number, state, observed_at):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        assert device_service.apply_reported_relay_state(
            outlet, socket_number, state, observed_at=observed_at, source="test"
        )
        db.session.commit()


def _ingest(
    app,
    outlet_id,
    socket_number,
    observed_at,
    received_at=None,
    observation_trusted=True,
    **values,
):
    payload = {"voltage": 230.5, "current": 0.5, "power_factor": 0.8}
    payload.update(values)
    with app.app_context():
        reading = energy_service.ingest_telemetry(
            outlet_id,
            socket_number,
            payload,
            recorded_at=observed_at,
            received_at=received_at,
            observation_trusted=observation_trusted,
        )
        db.session.commit()
        return reading.id


def _latest(app, outlet_id, socket_number=1):
    with app.app_context():
        rows = energy_service.get_latest_readings(outlet_id, socket_number, limit=1)
        return rows[0] if rows else None


def _mqtt(
    app,
    info,
    settings,
    suffix,
    message_id,
    clock,
    *,
    retained=False,
    **extra,
):
    """Send one fake MQTT inbound message with a controllable receive clock."""

    monkeypatch_target = mqtt_service
    original = monkeypatch_target.utcnow
    monkeypatch_target.utcnow = lambda: clock["now"]
    payload = {
        "schema_version": 1,
        "message_id": message_id,
        "device_id": info["device_id"],
        "mqtt_username": MQTT_USERNAME,
    }
    payload.update(extra)
    try:
        with app.app_context():
            return mqtt_service.process_inbound_message(
                f"powerable/devices/{info['device_id']}/{suffix}",
                json.dumps(payload).encode("utf-8"),
                username=MQTT_USERNAME,
                settings=settings,
                qos=1,
                retained=retained,
            )
    finally:
        monkeypatch_target.utcnow = original


def _http_telemetry(client, info, payload, clock=None):
    original = api_routes.utcnow
    if clock is not None:
        api_routes.utcnow = lambda: clock["now"]
    try:
        return client.post(
            "/api/device/telemetry",
            json={"device_id": info["device_id"], **payload},
            headers={"X-Device-Key": info["device_secret"]},
        )
    finally:
        api_routes.utcnow = original


def _view(app, outlet_id, socket_number=1, now=None):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        reading = energy_service.get_latest_readings(outlet_id, socket_number, limit=1)
        cumulative = energy_service.get_latest_cumulative_energy([outlet_id])
        return telemetry_service.build_socket_telemetry(
            outlet,
            socket_number,
            reading[0] if reading else None,
            now=now,
            energy_reading=cumulative.get(outlet_id, {}).get(socket_number),
        )


# ---------------------------------------------------------------------------
# 1. Active power derivation
# ---------------------------------------------------------------------------


def test_active_power_requires_explicit_power_factor():
    assert energy_service.calculate_power(230.0, 2.0, 0.5) == 230.0
    assert energy_service.calculate_power(230.0, 2.0, 0.0) == 0.0
    assert energy_service.calculate_power(230.0, 2.0, None) is None


@pytest.mark.parametrize(
    "values, expected, suffix",
    [
        ({"voltage": 230.0, "current": 2.0}, None, "A0000001"),
        ({"voltage": 230.0, "current": 2.0, "power_factor": 0.0}, 0.0, "A0000002"),
        ({"voltage": 230.0, "current": 2.0, "power_factor": 0.25}, 115.0, "A0000003"),
        ({"voltage": 230.0, "current": 2.0, "power_watts": 0.0}, 0.0, "A0000004"),
        ({"voltage": 230.0, "power_factor": 0.9, "energy_kwh": 1.5}, None, "A0000005"),
        ({"energy_kwh": 1.5}, None, "A0000006"),
    ],
)
def test_ingest_power_derivation(app, values, expected, suffix):
    info = _provision(app, app.test_client(), f"PA-ESP32-DF55{suffix}", f"power-user-{suffix}")
    with app.app_context():
        reading = energy_service.ingest_telemetry(info["outlet_id"], 1, values)
        assert reading.power_watts == expected


@pytest.mark.parametrize(
    "values, code, suffix",
    [
        ({"voltage": -1}, "out_of_range", "B0000001"),
        ({"current": 101}, "out_of_range", "B0000002"),
        ({"power_factor": 1.2}, "out_of_range", "B0000003"),
        ({"power_watts": 50001}, "out_of_range", "B0000004"),
        ({"voltage": "bad"}, "invalid_value", "B0000005"),
        ({"voltage": float("nan")}, "invalid_value", "B0000006"),
    ],
)
def test_ingest_rejects_invalid_values_before_derivation(app, values, code, suffix):
    info = _provision(app, app.test_client(), f"PA-ESP32-DF55{suffix}", f"invalid-user-{suffix}")
    with app.app_context():
        with pytest.raises(EnergyError) as error:
            energy_service.ingest_telemetry(info["outlet_id"], 1, values)
        assert error.value.code == code


def test_http_and_mqtt_agree_on_missing_power_factor(app, client, mqtt_settings):
    http_info = _provision(app, client, "PA-ESP32-DF55C0000001", "http-power-user")
    mqtt_info = _provision(app, client, "PA-ESP32-DF55C0000002", "mqtt-power-user")
    _enable_mqtt_identity(app, mqtt_info)
    clock = {"now": utcnow()}

    response = _http_telemetry(
        client,
        http_info,
        {"socket_number": 1, "voltage": 230.0, "current": 2.0},
        clock,
    )
    assert response.status_code == 200
    assert response.get_json()["reading"]["power_watts"] is None

    result = _mqtt(
        app,
        mqtt_info,
        mqtt_settings,
        "telemetry",
        "power-missing-pf",
        clock,
        socket=1,
        voltage=230.0,
        current=2.0,
    )
    assert result.applied is True
    assert _latest(app, mqtt_info["outlet_id"]).power_watts is None


# ---------------------------------------------------------------------------
# 2. Future observation ordering
# ---------------------------------------------------------------------------


def test_future_observation_does_not_suppress_later_correct_observation(app):
    info = _provision(app, app.test_client(), "PA-ESP32-DF55D0000001", "future-order-user")
    base = datetime(2026, 11, 28, 12, 0, 0)
    future_observed = base + timedelta(seconds=10)
    correct_observed = base + timedelta(seconds=1)

    _ingest(
        app,
        info["outlet_id"],
        1,
        future_observed,
        received_at=base,
        voltage=230.1,
        energy_kwh=1.0,
    )
    _ingest(
        app,
        info["outlet_id"],
        1,
        correct_observed,
        received_at=correct_observed,
        voltage=231.2,
        energy_kwh=2.0,
    )

    newest = _latest(app, info["outlet_id"])
    assert newest.recorded_at == correct_observed
    assert newest.voltage == 231.2
    with app.app_context():
        rows = energy_service.get_latest_readings(info["outlet_id"], 1, limit=5)
        assert [row.recorded_at for row in rows] == [correct_observed, future_observed]
        assert rows[1].recorded_at == future_observed  # original retained for audit


def test_delayed_correct_observation_is_accepted_by_effective_order(app):
    info = _provision(app, app.test_client(), "PA-ESP32-DF55D0000002", "delayed-order-user")
    base = datetime(2026, 11, 28, 12, 0, 0)
    _ingest(
        app, info["outlet_id"], 1, base + timedelta(seconds=10),
        received_at=base, voltage=230.1,
    )
    delayed_observed = base + timedelta(seconds=2)
    _ingest(
        app, info["outlet_id"], 1, delayed_observed,
        received_at=base + timedelta(seconds=30), voltage=232.2,
    )
    newest = _latest(app, info["outlet_id"])
    assert newest.recorded_at == delayed_observed
    assert newest.voltage == 232.2


def test_exact_observation_replay_does_not_advance_newest_row(app):
    info = _provision(app, app.test_client(), "PA-ESP32-DF55D0000003", "replay-order-user")
    base = datetime(2026, 11, 28, 12, 0, 0)
    future = base + timedelta(seconds=10)
    first_id = _ingest(app, info["outlet_id"], 1, future, received_at=base, voltage=230.1)
    later_id = _ingest(
        app, info["outlet_id"], 1, base + timedelta(seconds=2),
        received_at=base + timedelta(seconds=2), voltage=231.2,
    )
    replay = _ingest(
        app, info["outlet_id"], 1, future,
        received_at=base + timedelta(seconds=40), voltage=230.1,
    )
    assert replay == later_id
    assert replay != first_id
    assert _latest(app, info["outlet_id"]).voltage == 231.2
    with app.app_context():
        rows = energy_service.get_latest_readings(info["outlet_id"], 1, limit=10)
        assert len(rows) == 2


def test_latest_cumulative_energy_uses_effective_order(app):
    info = _provision(app, app.test_client(), "PA-ESP32-DF55D0000004", "cumulative-order-user")
    _make_trusted(app, info["outlet_id"])
    base = utcnow().replace(microsecond=0)
    _set_relay(app, info["outlet_id"], 1, "on", base)
    _ingest(
        app, info["outlet_id"], 1, base + timedelta(seconds=10),
        received_at=base, voltage=230.0, energy_kwh=1.0,
    )
    _ingest(
        app, info["outlet_id"], 1, base + timedelta(seconds=2),
        received_at=base + timedelta(seconds=2), energy_kwh=2.0,
    )
    partial_id = _ingest(
        app, info["outlet_id"], 1, base + timedelta(seconds=3),
        received_at=base + timedelta(seconds=3), voltage=231.0,
        current=None, power_factor=None,
    )
    view = _view(app, info["outlet_id"])
    assert view["state"] == "ONLINE"
    assert view["recorded_at"].startswith((base + timedelta(seconds=3)).isoformat())
    assert view["energy_kwh"] == 2.0
    assert view["energy_label"] == "Historical cumulative"
    assert view["display_values"]["voltage"] == 231.0
    assert view["display_values"]["energy_kwh"] == 2.0
    assert view["available_live_fields"] == ["voltage"]
    assert view["live_measurements_available"] is True
    assert partial_id is not None


def test_cross_transport_http_future_then_mqtt_correct(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF55E0000001", "cross-http-mqtt-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow()}
    future = clock["now"] + timedelta(seconds=10)

    response = _http_telemetry(
        client,
        info,
        {
            "socket_number": 1,
            "voltage": 230.0,
            "observed_at": to_iso(future),
        },
        clock,
    )
    assert response.status_code == 200

    correct_received = clock["now"] + timedelta(seconds=2)
    clock["now"] = correct_received
    result = _mqtt(
        app, info, mqtt_settings, "telemetry", "cross-http-mqtt-correct", clock,
        socket=1, voltage=231.0, observed_at=to_iso(correct_received),
    )
    assert result.applied is True
    newest = _latest(app, info["outlet_id"])
    assert newest.voltage == 231.0
    assert (newest.recorded_at - correct_received).total_seconds() < 0.001


def test_cross_transport_mqtt_future_then_http_correct(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF55E0000002", "cross-mqtt-http-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow()}
    future = clock["now"] + timedelta(seconds=10)

    result = _mqtt(
        app, info, mqtt_settings, "telemetry", "cross-mqtt-http-future", clock,
        socket=2, voltage=230.0, observed_at=to_iso(future),
    )
    assert result.applied is True

    correct = clock["now"] + timedelta(seconds=2)
    response = _http_telemetry(
        client,
        info,
        {
            "socket_number": 2,
            "voltage": 232.0,
            "observed_at": to_iso(correct),
        },
        {"now": correct},
    )
    assert response.status_code == 200
    newest = _latest(app, info["outlet_id"], socket_number=2)
    assert newest.voltage == 232.0
    assert (newest.recorded_at - correct).total_seconds() < 0.001


def test_retained_replay_cannot_become_newest_or_current_cycle(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF55F0000001", "retained-replay-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow()}
    future_observed = clock["now"] + timedelta(seconds=10)

    first = _mqtt(
        app, info, mqtt_settings, "telemetry", "retained-replay-first", clock,
        retained=True, socket=1, voltage=230.0,
        observed_at=to_iso(future_observed),
    )
    assert first.applied is True
    clock["now"] = clock["now"] + timedelta(seconds=2)
    correct = clock["now"]
    second = _mqtt(
        app, info, mqtt_settings, "telemetry", "retained-replay-correct", clock,
        socket=1, voltage=231.0, observed_at=to_iso(correct),
    )
    assert second.applied is True

    clock["now"] = clock["now"] + timedelta(seconds=30)
    replay = _mqtt(
        app, info, mqtt_settings, "telemetry", "retained-replay-again", clock,
        retained=True, socket=1, voltage=230.0,
        observed_at=to_iso(future_observed),
    )
    assert replay.applied is False
    assert replay.reason == "telemetry_not_newer"
    newest = _latest(app, info["outlet_id"])
    assert newest.voltage == 231.0
    assert (newest.recorded_at - correct).total_seconds() < 0.001
    with app.app_context():
        audit = db.session.scalar(
            db.select(MqttInboundMessage).filter_by(message_id="retained-replay-first")
        )
        assert audit is not None
        assert (audit.observed_at - future_observed).total_seconds() < 0.001


def test_relay_transition_anchor_caps_future_mqtt_observation(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF5510000001", "transition-anchor-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow()}
    future = clock["now"] + timedelta(seconds=10)

    result = _mqtt(
        app, info, mqtt_settings, "state", "transition-future", clock,
        socket=1, state="on", observed_at=to_iso(future),
    )
    assert result.applied is True
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert (outlet.relay_state_1_at - clock["now"]).total_seconds() < 0.001
        assert (outlet.relay_state_1_transition_at - clock["now"]).total_seconds() < 0.001

    clock["now"] = clock["now"] + timedelta(seconds=2)
    result = _mqtt(
        app, info, mqtt_settings, "state", "transition-correct", clock,
        socket=1, state="off", observed_at=to_iso(clock["now"]),
    )
    assert result.applied is True
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert (outlet.relay_state_1_at - clock["now"]).total_seconds() < 0.001
        assert (outlet.relay_state_1_transition_at - clock["now"]).total_seconds() < 0.001


def test_network_and_hardware_ordering_caps_future_mqtt_evidence(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF5520000001", "connectivity-order-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow().replace(microsecond=0)}
    future = clock["now"] + timedelta(seconds=10)

    result = _mqtt(
        app, info, mqtt_settings, "availability", "connectivity-future", clock,
        status="online", network_mode="offline", connection_type="access_point",
        hardware_status="DISCONNECTED", observed_at=to_iso(future),
    )
    assert result.applied is True
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.network_mode == "offline"
        assert outlet.hardware_connected is False
        assert (outlet.network_connectivity_at - clock["now"]).total_seconds() < 0.001
        assert (outlet.hardware_status_at - clock["now"]).total_seconds() < 0.001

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
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.network_mode == "online"
        assert outlet.hardware_connected is True
        assert outlet.network_connectivity_source == "http"
        assert outlet.hardware_status_source == "http"


# ---------------------------------------------------------------------------
# 3. Unknown relay state handling
# ---------------------------------------------------------------------------


def test_delayed_pretransition_sample_does_not_become_current_cycle_live(app):
    info = _provision(app, app.test_client(), "PA-ESP32-DF5530000001", "delayed-cycle-user")
    _make_trusted(app, info["outlet_id"])
    now = utcnow().replace(microsecond=0)
    _set_relay(app, info["outlet_id"], 1, "off", now - timedelta(seconds=100))
    _ingest(
        app, info["outlet_id"], 1, now - timedelta(seconds=90),
        received_at=now - timedelta(seconds=5), voltage=230.0,
    )
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=5))

    view = _view(app, info["outlet_id"], now=now)
    assert view["relay_state"] == "on"
    assert view["state"] in ("INITIALIZING", "STALE")
    assert view["state"] != "ONLINE"
    assert view["is_live"] is False
    assert view["display_values"]["voltage"] is None


def test_browser_derivation_preserves_unknown_relay_state_and_on_cycle_anchor():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    assert 'view.state === "UNAVAILABLE"' in js
    assert 'view.relay_state !== "on"' in js
    assert "recorded < transition" in js
    assert '"INITIALIZING"' in js


@pytest.mark.parametrize(
    "reading_age, transition_age, suffix",
    [
        (None, None, "30000001"),
        (5, None, "30000002"),
        (70, None, "30000003"),
        (5, 2, "30000004"),
    ],
)
def test_unknown_relay_state_is_unavailable_on_every_surface(
    app, client, reading_age, transition_age, suffix
):
    info = _provision(
        app,
        client,
        f"PA-ESP32-DF55{suffix}",
        f"unknown-relay-{suffix}",
    )
    _make_trusted(app, info["outlet_id"])
    now = utcnow()
    if transition_age is not None:
        _set_relay(
            app, info["outlet_id"], 1, "on", now - timedelta(seconds=transition_age)
        )
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        outlet.relay_state_1 = "unknown"
        db.session.commit()
    if reading_age is not None:
        _ingest(
            app, info["outlet_id"], 1, now - timedelta(seconds=reading_age),
            received_at=now - timedelta(seconds=reading_age), voltage=230.0,
        )

    view = _view(app, info["outlet_id"], now=now)
    assert view["state"] == "UNAVAILABLE"
    assert view["relay_state"] == "unknown"
    assert view["is_live"] is False

    html = client.get("/").get_data(as_text=True)
    dashboard = client.get("/dashboard/").get_data(as_text=True)
    latest = client.get("/api/monitoring/latest").get_json()
    snapshot = client.get("/api/dashboard/snapshot").get_json()
    sse = client.get("/api/dashboard/events?once=1").get_data(as_text=True)
    sse_payload = next(
        line[len("data: ") :] for line in sse.splitlines() if line.startswith("data: ")
    )
    sse_state = json.loads(sse_payload)["devices"][info["device_id"]]["telemetry"][
        "sockets"
    ]["1"]["state"]
    assert 'data-telemetry-state="UNAVAILABLE"' in html
    assert 'data-telemetry-state="UNAVAILABLE"' in dashboard
    assert latest["outlets"][info["device_id"]]["telemetry"]["sockets"]["1"]["state"] == "UNAVAILABLE"
    assert snapshot["devices"][info["device_id"]]["telemetry"]["sockets"]["1"]["state"] == "UNAVAILABLE"
    assert sse_state == "UNAVAILABLE"


def test_zero_rate_produces_zero_cost(app, client):
    info = _provision(app, client, "PA-ESP32-DF5540000001", "zero-rate-user")
    _make_trusted(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _ingest(
        app, info["outlet_id"], 1, now - timedelta(seconds=2),
        received_at=now - timedelta(seconds=2), voltage=230.0, energy_kwh=4.0,
    )
    app.config["ELECTRICITY_RATE_PHP_KWH"] = 0.0
    view = _view(app, info["outlet_id"], now=now)
    assert view["electricity_rate_php_kwh"] == 0.0
    assert view["est_cost"] == 0.0
    assert view["display_values"]["est_cost"] == 0.0


def test_browser_cost_logic_handles_zero_rate():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    js = (root / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    assert "electricityRate !== null" in js
    assert "electricityRate !== undefined" in js
    assert "isFinite(electricityRate)" in js


def test_empty_http_payload_is_rejected(app, client):
    info = _provision(app, client, "PA-ESP32-DF5550000001", "empty-http-user")
    for payload in (
        {"socket_number": 1},
        {"socket_number": 1, "voltage": None, "energy_kwh": None},
    ):
        response = client.post(
            "/api/device/telemetry",
            json={"device_id": info["device_id"], **payload},
            headers={"X-Device-Key": info["device_secret"]},
        )
        assert response.status_code == 400
        assert response.get_json()["error"] == "invalid_request"


def test_empty_mqtt_telemetry_is_rejected(app, client, mqtt_settings):
    info = _provision(app, client, "PA-ESP32-DF5550000002", "empty-mqtt-user")
    _enable_mqtt_identity(app, info)
    clock = {"now": utcnow()}
    result = _mqtt(
        app, info, mqtt_settings, "telemetry", "empty-mqtt-telemetry", clock,
        socket=1, voltage=None, energy_kwh=None,
    )
    assert result.applied is False
    assert result.reason == "invalid_payload"


def test_energy_only_telemetry_does_not_claim_live_electrical_fields(app, client):
    info = _provision(app, client, "PA-ESP32-DF5560000001", "energy-only-user")
    _make_trusted(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    response = _http_telemetry(
        client,
        info,
        {
            "socket_number": 1,
            "energy_kwh": 3.25,
            "observed_at": to_iso(now - timedelta(seconds=2)),
        },
    )
    assert response.status_code == 200
    view = _view(app, info["outlet_id"], now=now)
    assert view["state"] == "ONLINE"
    assert view["available_live_fields"] == []
    assert view["live_measurements_available"] is False
    for field in ("voltage", "current", "power_watts", "frequency", "power_factor"):
        assert view["display_values"][field] is None
    assert view["display_values"]["energy_kwh"] == 3.25
    assert view["energy_kwh"] == 3.25


def test_missing_provenance_is_stale_but_history_is_available(app, client):
    info = _provision(app, client, "PA-ESP32-DF5570000001", "missing-provenance-user")
    _make_trusted(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _ingest(
        app, info["outlet_id"], 1, now - timedelta(seconds=2),
        received_at=now - timedelta(seconds=2), observation_trusted=False,
        voltage=230.0, energy_kwh=6.5,
    )
    view = _view(app, info["outlet_id"], now=now)
    assert view["observation_trusted"] is False
    assert view["state"] == "STALE"
    assert view["display_values"]["voltage"] is None
    assert view["energy_kwh"] == 6.5
    assert view["energy_label"] == "Historical cumulative"


def test_no_schema_change_keeps_current_head_and_observation_columns(app):
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    migration = root / "migrations/versions/d4e5f6a7b8c9_final_hardening_observation_audit.py"
    assert migration.exists()
    source = migration.read_text(encoding="utf-8")
    assert "revision = \"d4e5f6a7b8c9\"" in source
    assert "received_at" in source
    assert "observed_at" in source
    from sqlalchemy import inspect

    with app.app_context():
        columns = {
            column["name"] for column in inspect(db.engine).get_columns("energy_readings")
        }
        assert {"received_at", "observation_trusted", "energy_reset_detected"} <= columns
