"""Phase 5.5.5 telemetry freshness, availability, and command-expiry tests.

These tests use only authenticated application paths and the shared decision
helpers. They do not require EMQX or physical hardware.
"""

from __future__ import annotations

import re
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from flask import Flask
from sqlalchemy import func, inspect, text

from app import create_app
from app.extensions import db, migrate
from app.models import (
    DeviceEvent,
    EnergyReading,
    MqttInboundMessage,
    RelayCommand,
    SmartOutlet,
)
from app.services import (
    device_service,
    energy_service,
    mqtt_service,
    relay_service,
    telemetry_service,
)
from app.services.energy_service import EnergyError
from app.utils import to_iso, utcnow
from tests.support import api_post, create_user, provision, sign_in


ROOT = Path(__file__).resolve().parents[1]


def _provision_and_register(app, client, device_id):
    info = provision(app, device_id)
    response = api_post(
        client, "/api/pairing/register", {"payload": info["payload"]}
    )
    assert response.status_code == 201
    return info


def _make_trusted_outlet(app, outlet_id):
    """Give a registered outlet fresh network and hardware evidence."""

    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        now = utcnow()
        outlet.last_seen_at = now
        outlet.connection_status = "online"
        outlet.network_mode = "router"
        outlet.connection_type = "router"
        outlet.hardware_status_at = now
        outlet.hardware_connected = True
        outlet.ip_address = "192.168.1.50"
        db.session.commit()


def _set_relay(app, outlet_id, socket_number, state, observed_at):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        assert device_service.apply_reported_relay_state(
            outlet, socket_number, state, observed_at=observed_at, source="test"
        )
        db.session.commit()


def _add_reading(app, outlet_id, socket_number, observed_at, **overrides):
    values = {
        "voltage": 230.5,
        "current": 0.52,
        "power_watts": 115.06,
        "energy_kwh": 0.125,
        "frequency": 50.0,
        "power_factor": 0.96,
    }
    received_at = overrides.pop("received_at", None)
    observation_trusted = overrides.pop("observation_trusted", True)
    values.update(overrides)
    with app.app_context():
        reading = energy_service.ingest_telemetry(
            outlet_id,
            socket_number,
            values,
            recorded_at=observed_at,
            received_at=received_at,
            observation_trusted=observation_trusted,
        )
        db.session.commit()
        return reading.id


def _telemetry(app, outlet_id, socket_number, now=None):
    with app.app_context():
        outlet = db.session.get(SmartOutlet, outlet_id)
        reading = energy_service.get_latest_readings(
            outlet_id, socket_number, limit=1
        )
        cumulative = energy_service.get_latest_cumulative_energy([outlet_id])
        return telemetry_service.build_socket_telemetry(
            outlet,
            socket_number,
            reading[0] if reading else None,
            now=now,
            energy_reading=cumulative.get(outlet_id, {}).get(socket_number),
        )


def _parse_iso(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is not None:
        parsed = (parsed - parsed.utcoffset()).replace(tzinfo=None)
    return parsed


def _expired_command(app, outlet_id, socket_number=1, status="pending"):
    with app.app_context():
        cmd = RelayCommand.create(
            outlet_id=outlet_id,
            socket_number=socket_number,
            desired_state="on",
            command_id=f"phase55-expired-{socket_number}-{status}",
        )
        cmd.expires_at = utcnow() - timedelta(seconds=10)
        cmd.status = status
        db.session.commit()
        return cmd.command_id


# ---------------------------------------------------------------------------
# Configuration and observation timestamps
# ---------------------------------------------------------------------------


def test_01_default_freshness_and_initialization_grace(app):
    assert app.config["TELEMETRY_FRESHNESS_SECONDS"] == 45
    assert app.config["TELEMETRY_INITIALIZING_GRACE_SECONDS"] == 15
    assert app.config["ELECTRICITY_RATE_PHP_KWH"] == 14.0
    assert telemetry_service.telemetry_freshness_seconds() == 45
    assert telemetry_service.initializing_grace_seconds() == 15


def test_02_http_telemetry_preserves_original_observation_time(app, client):
    create_user(app, username="phase55-observation-user")
    sign_in(client, username="phase55-observation-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000201")
    observed_at = utcnow() - timedelta(seconds=8)

    response = client.post(
        "/api/device/telemetry",
        json={
            "device_id": info["device_id"],
            "socket_number": 1,
            "voltage": 230.5,
            "current": 0.52,
            "energy_kwh": 0.125,
            "frequency": 50.0,
            "power_factor": 0.96,
            "observed_at": to_iso(observed_at),
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200

    with app.app_context():
        reading = energy_service.get_latest_readings(info["outlet_id"], 1, limit=1)[0]
        assert (reading.recorded_at - observed_at).total_seconds() < 0.001


def test_03_http_telemetry_legacy_recorded_at_alias_is_accepted(app, client):
    create_user(app, username="phase55-alias-user")
    sign_in(client, username="phase55-alias-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000202")
    observed_at = utcnow() - timedelta(seconds=7)

    response = client.post(
        "/api/device/telemetry",
        json={
            "device_id": info["device_id"],
            "socket_number": 2,
            "voltage": 231.0,
            "recorded_at": to_iso(observed_at),
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200
    with app.app_context():
        reading = energy_service.get_latest_readings(info["outlet_id"], 2, limit=1)[0]
        assert (reading.recorded_at - observed_at).total_seconds() < 0.001


def test_04_http_telemetry_rejects_future_observation_time(app, client):
    create_user(app, username="phase55-future-user")
    sign_in(client, username="phase55-future-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000203")

    response = client.post(
        "/api/device/telemetry",
        json={
            "device_id": info["device_id"],
            "socket_number": 1,
            "voltage": 230.0,
            "observed_at": to_iso(utcnow() + timedelta(hours=2)),
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 400
    assert response.get_json()["error"] == "future_timestamp"
    with app.app_context():
        assert energy_service.get_latest_readings(info["outlet_id"], 1) == []


# ---------------------------------------------------------------------------
# Relay transition anchors and ON-cycle identity
# ---------------------------------------------------------------------------


def test_05_unchanged_relay_report_does_not_reset_transition_anchor(app, client):
    create_user(app, username="phase55-anchor-user")
    sign_in(client, username="phase55-anchor-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000204")
    first = utcnow() - timedelta(seconds=120)
    second = utcnow() - timedelta(seconds=10)
    _set_relay(app, info["outlet_id"], 1, "on", first)
    _set_relay(app, info["outlet_id"], 1, "on", second)

    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.relay_state_timestamp(1) == second
        assert outlet.relay_transition_timestamp(1) == first


def test_06_real_relay_change_advances_transition_anchor(app, client):
    create_user(app, username="phase55-change-user")
    sign_in(client, username="phase55-change-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000205")
    first = utcnow() - timedelta(seconds=120)
    second = utcnow() - timedelta(seconds=10)
    _set_relay(app, info["outlet_id"], 1, "off", first)
    _set_relay(app, info["outlet_id"], 1, "on", second)

    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.relay_transition_timestamp(1) == second


def test_07_previous_on_cycle_reading_is_not_presented_as_live(app, client):
    create_user(app, username="phase55-cycle-user")
    sign_in(client, username="phase55-cycle-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000206")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    old_observation = now - timedelta(seconds=44)
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=80))
    _add_reading(app, info["outlet_id"], 1, old_observation)
    _set_relay(app, info["outlet_id"], 1, "off", now - timedelta(seconds=20))
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=5))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "INITIALIZING"
    assert view["is_live"] is False
    assert view["display_values"]["voltage"] is None
    assert view["energy_kwh"] == 0.125


def test_08_fresh_current_cycle_reading_is_online(app, client):
    create_user(app, username="phase55-online-user")
    sign_in(client, username="phase55-online-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000207")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=5))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "ONLINE"
    assert view["is_live"] is True
    assert view["display_values"]["voltage"] == 230.5
    assert view["display_values"]["frequency"] == 50.0
    assert view["display_values"]["power_factor"] == 0.96


def test_09_genuine_fresh_zero_is_preserved(app, client):
    create_user(app, username="phase55-zero-user")
    sign_in(client, username="phase55-zero-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000208")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(
        app,
        info["outlet_id"],
        1,
        now - timedelta(seconds=2),
        current=0.0,
        power_watts=0.0,
        energy_kwh=0.0,
    )

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "ONLINE"
    assert view["display_values"]["current"] == 0.0
    assert view["display_values"]["power_watts"] == 0.0
    assert view["display_values"]["energy_kwh"] == 0.0
    assert view["est_cost"] == 0.0


def test_10_off_relay_hides_live_values_but_keeps_cumulative_energy(app, client):
    create_user(app, username="phase55-off-user")
    sign_in(client, username="phase55-off-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000209")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=100))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=90))
    _set_relay(app, info["outlet_id"], 1, "off", now - timedelta(seconds=80))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "STANDBY"
    assert view["is_historical"] is True
    assert view["display_values"]["voltage"] is None
    assert view["display_values"]["current"] is None
    assert view["energy_kwh"] == 0.125
    assert view["energy_label"] == "Historical cumulative"


def test_11_unknown_relay_state_is_unavailable(app, client):
    create_user(app, username="phase55-unknown-user")
    sign_in(client, username="phase55-unknown-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000210")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=30))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=5))
    _set_relay(app, info["outlet_id"], 1, "unknown", now - timedelta(seconds=1))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "UNAVAILABLE"
    assert view["display_values"]["voltage"] is None


def test_12_stale_reading_hides_live_values(app, client):
    create_user(app, username="phase55-stale-user")
    sign_in(client, username="phase55-stale-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000211")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=120))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=60))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "STALE"
    assert view["age_seconds"] >= 60
    assert view["display_values"]["voltage"] is None
    assert view["display_values"]["power_watts"] is None
    assert view["energy_kwh"] == 0.125


def test_13_recent_on_transition_without_reading_is_initializing(app, client):
    create_user(app, username="phase55-init-user")
    sign_in(client, username="phase55-init-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000212")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=5))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "INITIALIZING"
    assert view["recorded_at"] is None
    assert view["display_values"]["voltage"] is None


def test_14_confirmed_on_without_reading_is_awaiting_data(app, client):
    create_user(app, username="phase55-await-user")
    sign_in(client, username="phase55-await-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000213")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=120))

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "AWAITING_DATA"
    assert view["age_label"] == "No measurement timestamp"


def test_15_disconnected_hardware_makes_telemetry_unavailable(app, client):
    create_user(app, username="phase55-hw-user")
    sign_in(client, username="phase55-hw-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000214")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        outlet.hardware_connected = False
        db.session.commit()

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "UNAVAILABLE"
    assert view["display_values"]["voltage"] is None


def test_16_stale_network_makes_telemetry_unavailable(app, client):
    create_user(app, username="phase55-net-user")
    sign_in(client, username="phase55-net-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000215")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        outlet.last_seen_at = now - timedelta(seconds=600)
        db.session.commit()

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "UNAVAILABLE"


# ---------------------------------------------------------------------------
# Energy, cost, and shared API surfaces
# ---------------------------------------------------------------------------


def test_17_cost_uses_last_cumulative_energy_and_configured_rate(app, client):
    create_user(app, username="phase55-cost-user")
    sign_in(client, username="phase55-cost-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000216")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2), energy_kwh=0.125)
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=1), energy_kwh=0.250)

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["energy_kwh"] == 0.250
    assert view["est_cost"] == 3.5
    assert view["energy_label"] == "Live cumulative"


def test_18_rate_defaults_to_php_14_when_config_is_missing(app, client):
    create_user(app, username="phase55-rate-user")
    sign_in(client, username="phase55-rate-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000217")
    app.config.pop("ELECTRICITY_RATE_PHP_KWH", None)

    assert telemetry_service.electricity_rate() == 14.0
    payload = client.get("/api/monitoring/latest").get_json()
    assert payload["electricity_rate_php_kwh"] == 14.0
    assert info["device_id"] in payload["outlets"]


def test_19_initial_dashboard_render_hides_values_with_em_dash(app, client):
    create_user(app, username="phase55-render-user")
    sign_in(client, username="phase55-render-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000218")
    _make_trusted_outlet(app, info["outlet_id"])

    html = client.get("/dashboard/").get_data(as_text=True)
    assert 'data-telemetry-state="UNAVAILABLE"' in html
    assert "Unavailable — no trusted device evidence" in html
    assert "—" in html
    assert "Not reported by device" in html
    assert "60 seconds" not in html


def test_20_dashboard_render_shows_only_fresh_current_cycle_values(app, client):
    create_user(app, username="phase55-live-render-user")
    sign_in(client, username="phase55-live-render-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000219")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))

    html = client.get("/dashboard/").get_data(as_text=True)
    assert 'data-telemetry-state="ONLINE"' in html
    assert "230.50" in html
    assert "50.00" in html
    assert "Live telemetry" in html
    assert "Live cumulative" in html


def test_21_snapshot_sse_and_polling_share_one_telemetry_decision(app, client):
    create_user(app, username="phase55-shared-user")
    sign_in(client, username="phase55-shared-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000220")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))

    snapshot = client.get("/api/dashboard/snapshot").get_json()
    sse_body = client.get("/api/dashboard/events?once=1").get_data(as_text=True)
    sse_data = next(
        line[len("data: ") :]
        for line in sse_body.splitlines()
        if line.startswith("data: ")
    )
    import json

    sse_snapshot = json.loads(sse_data)
    device_poll = client.get("/api/devices/" + info["device_id"]).get_json()
    device_list = client.get("/api/devices").get_json()

    telemetry = snapshot["devices"][info["device_id"]]["telemetry"]
    assert sse_snapshot["devices"][info["device_id"]]["telemetry"] == telemetry
    assert device_poll["device"]["telemetry"] == telemetry
    assert device_list["devices"][0]["telemetry"] == telemetry
    assert snapshot["telemetry_freshness_seconds"] == 45
    assert snapshot["telemetry_initializing_grace_seconds"] == 15
    assert device_poll["electricity_rate_php_kwh"] == 14.0


def test_22_monitoring_latest_keeps_raw_reading_and_adds_telemetry(app, client):
    create_user(app, username="phase55-latest-user")
    sign_in(client, username="phase55-latest-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000221")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))

    payload = client.get("/api/monitoring/latest").get_json()
    outlet = payload["outlets"][info["device_id"]]
    assert outlet["sockets"]["1"]["voltage"] == 230.5
    assert outlet["telemetry"]["sockets"]["1"]["state"] == "ONLINE"
    assert outlet["telemetry"]["sockets"]["2"]["state"] == "UNAVAILABLE"
    assert payload["telemetry_freshness_seconds"] == 45


def test_23_monitoring_readings_adds_shared_telemetry(app, client):
    create_user(app, username="phase55-readings-user")
    sign_in(client, username="phase55-readings-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000222")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2))

    payload = client.get(
        "/api/monitoring/readings?device_id="
        + info["device_id"]
        + "&socket_number=1"
    ).get_json()
    assert payload["ok"] is True
    assert payload["latest"]["voltage"] == 230.5
    assert payload["telemetry"]["state"] == "ONLINE"
    assert payload["telemetry"]["is_live"] is True


def test_24_home_cards_use_the_same_availability_rules(app, client):
    create_user(app, username="phase55-home-user")
    sign_in(client, username="phase55-home-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000223")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=120))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=70))

    html = client.get("/").get_data(as_text=True)
    assert 'data-telemetry-state="STALE"' in html
    assert "Stale — last measurement is too old" in html
    assert "Live telemetry" not in html
    assert "0.00" not in html.split('data-telemetry-state="STALE"', 1)[1][:2500]


def test_25_browser_mirrors_server_deadlines_and_expires_locally():
    source = (
        (ROOT / "app/static/js/dashboard.js").read_text(encoding="utf-8")
    )
    for marker in (
        "DEFAULT_TELEMETRY_FRESHNESS_SECONDS = 45",
        "DEFAULT_TELEMETRY_GRACE_SECONDS = 15",
        "function deriveTelemetryView",
        "function refreshTelemetryExpiry",
        "window.setInterval(refreshTelemetryExpiry, EXPIRY_CHECK_INTERVAL)",
        'data-telemetry-freshness-seconds',
        "Historical cumulative",
    ):
        assert marker in source, marker
    assert "ENERGY_STALE_SECONDS" not in source
    assert "ENERGY_STALE_SECONDS = 60" not in source


# ---------------------------------------------------------------------------
# Expired command safety
# ---------------------------------------------------------------------------


def test_26_expired_command_poll_is_filtered_without_get_mutation(app, client):
    create_user(app, username="phase55-expiry-user")
    sign_in(client, username="phase55-expiry-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000224")
    _make_trusted_outlet(app, info["outlet_id"])
    command_id = _expired_command(app, info["outlet_id"])

    with app.app_context():
        before_events = db.session.scalar(
            db.select(func.count(DeviceEvent.id))
        )
        before = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        before_expires_at = before.expires_at

    response = client.get(
        "/api/device/commands?device_id=" + info["device_id"],
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200
    assert response.get_json()["commands"] == []

    with app.app_context():
        after = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert after.status == "pending"
        assert after.expires_at == before_expires_at
        assert db.session.scalar(db.select(func.count(DeviceEvent.id))) == before_events


def test_27_expired_command_cannot_be_acked_or_actuate_relay(app, client):
    create_user(app, username="phase55-ack-expiry-user")
    sign_in(client, username="phase55-ack-expiry-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000225")
    _make_trusted_outlet(app, info["outlet_id"])
    command_id = _expired_command(app, info["outlet_id"])

    response = client.post(
        "/api/device/commands/" + command_id + "/ack",
        json={"device_id": info["device_id"], "socket_state": "on"},
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 410
    assert response.get_json()["error"] == "command_expired"

    with app.app_context():
        cmd = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert cmd.status == "expired"
        assert db.session.scalar(
            db.select(func.count(DeviceEvent.id)).filter_by(
                event_type="relay_changed"
            )
        ) == 0
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        assert outlet.get_relay_state(1) == "unknown"


def test_28_expiration_never_overwrites_newer_completed_command(app, client):
    create_user(app, username="phase55-race-user")
    sign_in(client, username="phase55-race-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000226")
    _expired_command(app, info["outlet_id"], status="completed")

    with app.app_context():
        assert relay_service.expire_stale_commands() == 0
        cmd = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id="phase55-expired-1-completed")
        )
        assert cmd.status == "completed"
        assert cmd.expires_at < utcnow()


def test_29_snapshot_marks_expired_without_mutating_audit_row(app, client):
    create_user(app, username="phase55-display-expiry-user")
    sign_in(client, username="phase55-display-expiry-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000227")
    _make_trusted_outlet(app, info["outlet_id"])
    command_id = _expired_command(app, info["outlet_id"])

    snapshot = client.get("/api/dashboard/snapshot").get_json()
    view = snapshot["devices"][info["device_id"]]["latest_commands"]["1"]
    assert view["display_status"] == "expired"
    assert view["command_id"] == command_id

    with app.app_context():
        cmd = db.session.scalar(
            db.select(RelayCommand).filter_by(command_id=command_id)
        )
        assert cmd.status == "pending"


# ---------------------------------------------------------------------------
# Migration and metadata contract
# ---------------------------------------------------------------------------


def test_30_transition_anchor_migration_upgrades_and_downgrades_isolated():
    """Run only the chain up to the new revision against a temporary SQLite DB."""

    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = Path(temp_dir) / "phase55_migration.db"
        app = Flask(__name__)
        app.config.update(
            TESTING=True,
            SECRET_KEY="phase55-migration-test-key",
            SQLALCHEMY_DATABASE_URI="sqlite:///" + str(db_path),
            SQLALCHEMY_TRACK_MODIFICATIONS=False,
        )
        db.init_app(app)
        migrate.init_app(app, db, directory=str(ROOT / "migrations"))

        alembic_config = Config(str(ROOT / "migrations/alembic.ini"))
        alembic_config.set_main_option("script_location", str(ROOT / "migrations"))

        try:
            with app.app_context():
                command.upgrade(alembic_config, "a7b8c9d0e1f2")
                observed = utcnow() - timedelta(minutes=5)
                db.session.execute(
                    text(
                        """
                        INSERT INTO smart_outlets
                            (device_uid, device_type, pairing_state,
                             connection_status, relay_state, created_at, updated_at,
                             relay_state_1, relay_state_2, relay_state_3,
                             relay_state_1_at)
                        VALUES
                            (:uid, 'SmartOutlet', 'registered', 'online', 'on',
                             :now, :now, 'on', 'unknown', 'unknown', :observed)
                        """
                    ),
                    {
                        "uid": "PA-ESP32-MIGRATION",
                        "now": utcnow(),
                        "observed": observed,
                    },
                )
                db.session.commit()

                command.upgrade(alembic_config, "b2c3d4e5f6a7")
                columns = {col["name"] for col in inspect(db.engine).get_columns("smart_outlets")}
                assert "relay_state_1_transition_at" in columns
                assert "relay_state_2_transition_at" in columns
                assert "relay_state_3_transition_at" in columns
                stored = db.session.execute(
                    text(
                        "SELECT relay_state_1_transition_at, relay_state_2_transition_at "
                        "FROM smart_outlets WHERE device_uid = :uid"
                    ),
                    {"uid": "PA-ESP32-MIGRATION"},
                ).one()
                stored_observed = (
                    datetime.fromisoformat(stored[0])
                    if isinstance(stored[0], str)
                    else stored[0]
                )
                assert stored_observed == observed
                assert stored[1] is None

                outlet_id = db.session.scalar(
                    text(
                        "SELECT id FROM smart_outlets WHERE device_uid = :uid"
                    ),
                    {"uid": "PA-ESP32-MIGRATION"},
                )
                db.session.execute(
                    text(
                        """
                        INSERT INTO energy_readings
                            (outlet_id, socket_number, voltage, energy_kwh, recorded_at)
                        VALUES (:outlet_id, 1, 230.5, 0.125, :recorded_at)
                        """
                    ),
                    {"outlet_id": outlet_id, "recorded_at": observed},
                )
                db.session.execute(
                    text(
                        """
                        INSERT INTO mqtt_inbound_messages
                            (dedupe_key, topic, message_type, device_id,
                             payload_sha256, qos, retained, status,
                             received_at, expires_at)
                        VALUES
                            (:dedupe_key, :topic, 'telemetry', :device_id,
                             :sha256, 1, 0, 'validated', :now, :expires_at)
                        """
                    ),
                    {
                        "dedupe_key": "phase55-migration-audit",
                        "topic": "powerable/devices/PA-ESP32-MIGRATION/telemetry",
                        "device_id": "PA-ESP32-MIGRATION",
                        "sha256": "0" * 64,
                        "now": utcnow(),
                        "expires_at": utcnow() + timedelta(days=1),
                    },
                )
                db.session.commit()

                command.upgrade(alembic_config, "d4e5f6a7b8c9")
                energy_columns = {
                    col["name"]
                    for col in inspect(db.engine).get_columns("energy_readings")
                }
                assert {"received_at", "observation_trusted", "energy_reset_detected"} <= energy_columns
                assert "observed_at" in {
                    col["name"]
                    for col in inspect(db.engine).get_columns("mqtt_inbound_messages")
                }
                migrated = db.session.execute(
                    text(
                        "SELECT received_at, observation_trusted, energy_reset_detected "
                        "FROM energy_readings WHERE outlet_id = :outlet_id"
                    ),
                    {"outlet_id": outlet_id},
                ).one()
                migrated_received = (
                    datetime.fromisoformat(migrated[0])
                    if isinstance(migrated[0], str)
                    else migrated[0]
                )
                assert migrated_received == observed
                assert bool(migrated[1]) is False
                assert bool(migrated[2]) is False
                audit_time = db.session.execute(
                    text(
                        "SELECT observed_at FROM mqtt_inbound_messages "
                        "WHERE dedupe_key = :dedupe_key"
                    ),
                    {"dedupe_key": "phase55-migration-audit"},
                ).scalar_one()
                assert audit_time is None

                model_energy_columns = set(
                    db.Model.metadata.tables["energy_readings"].columns.keys()
                )
                model_audit_columns = set(
                    db.Model.metadata.tables["mqtt_inbound_messages"].columns.keys()
                )
                assert energy_columns == model_energy_columns
                assert {
                    col["name"]
                    for col in inspect(db.engine).get_columns("mqtt_inbound_messages")
                } == model_audit_columns

                command.downgrade(alembic_config, "b2c3d4e5f6a7")
                energy_columns = {
                    col["name"]
                    for col in inspect(db.engine).get_columns("energy_readings")
                }
                assert "received_at" not in energy_columns
                assert "observation_trusted" not in energy_columns
                assert "energy_reset_detected" not in energy_columns
                assert "observed_at" not in {
                    col["name"]
                    for col in inspect(db.engine).get_columns("mqtt_inbound_messages")
                }
                assert db.session.scalar(
                    text("SELECT COUNT(*) FROM energy_readings")
                ) == 1
                assert db.session.scalar(
                    text("SELECT COUNT(*) FROM mqtt_inbound_messages")
                ) == 1

                command.downgrade(alembic_config, "a7b8c9d0e1f2")
                columns = {col["name"] for col in inspect(db.engine).get_columns("smart_outlets")}
                assert "relay_state_1_transition_at" not in columns
                assert "relay_state_2_transition_at" not in columns
                assert "relay_state_3_transition_at" not in columns
        finally:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()


def test_31_metadata_paths_do_not_hardcode_names_or_invent_uptime():
    project_files = [
        ROOT / "app/templates/dashboard/index.html",
        ROOT / "app/templates/main/index.html",
        ROOT / "app/services/device_service.py",
        ROOT / "docs/firmware-integration-contract.md",
    ]
    for path in project_files:
        assert "Dining room" not in path.read_text(encoding="utf-8")

    dashboard = (ROOT / "app/templates/dashboard/index.html").read_text(
        encoding="utf-8"
    )
    assert "Not reported by device" in dashboard
    assert "Uptime" in dashboard

    contract = (ROOT / "docs/firmware-integration-contract.md").read_text(
        encoding="utf-8"
    )
    assert "uptime_seconds" in contract
    assert "does not hardcode room names" in contract

    service = (ROOT / "app/services/device_service.py").read_text(encoding="utf-8")
    assert '"name": outlet.display_name' in service
    assert '"ip_address": outlet.ip_address' in service


# ---------------------------------------------------------------------------
# Phase 5.5.5 final-hardening regressions
# ---------------------------------------------------------------------------


def test_32_observation_time_boundaries_and_invalid_values():
    received = datetime(2026, 11, 28, 12, 0, 0)
    tolerance = 60

    assert energy_service.parse_observation_time(None, tolerance, received) is None
    for offset in (-1, 0, tolerance):
        value = (received + timedelta(seconds=offset)).isoformat() + "Z"
        assert energy_service.parse_observation_time(value, tolerance, received) == (
            received + timedelta(seconds=offset)
        )

    with pytest.raises(EnergyError) as future_error:
        energy_service.parse_observation_time(
            (received + timedelta(seconds=tolerance + 1)).isoformat() + "Z",
            tolerance,
            received,
        )
    assert future_error.value.code == "future_timestamp"

    with pytest.raises(EnergyError) as invalid_error:
        energy_service.parse_observation_time("not-a-date", tolerance, received)
    assert invalid_error.value.code == "invalid_timestamp"

    assert energy_service.parse_observation_time(
        "2026-11-28T13:00:00+01:00", tolerance, received
    ) == received


def test_33_mqtt_observation_time_uses_the_same_skew_boundary():
    settings = {"MQTT_OBSERVED_AT_MAX_SKEW_SECONDS": 60}
    received = datetime(2026, 11, 28, 12, 0, 0)

    assert mqtt_service._observed_at(
        {"observed_at": (received + timedelta(seconds=60)).isoformat() + "Z"},
        settings,
        received_at=received,
    ) == received + timedelta(seconds=60)

    with pytest.raises(mqtt_service.MqttMessageError) as error:
        mqtt_service._observed_at(
            {"observed_at": (received + timedelta(seconds=61)).isoformat() + "Z"},
            settings,
            received_at=received,
        )
    assert error.value.code == "future_observed_at"


def test_34_accepted_clock_skew_does_not_extend_telemetry_freshness(app, client):
    create_user(app, username="phase55-skew-user")
    sign_in(client, username="phase55-skew-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000301")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    received = now - timedelta(seconds=60)
    observed = now + timedelta(seconds=40)
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=120))
    _add_reading(
        app,
        info["outlet_id"],
        1,
        observed,
        received_at=received,
    )

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "STALE"
    assert view["observation_trusted"] is True
    assert _parse_iso(view["recorded_at"]) == observed
    assert _parse_iso(view["effective_recorded_at"]) == received
    assert view["age_seconds"] >= 60
    assert view["display_values"]["voltage"] is None


def test_35_older_or_equal_observation_cannot_overwrite_newest_reading(app, client):
    create_user(app, username="phase55-order-user")
    sign_in(client, username="phase55-order-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000302")
    newest_at = utcnow() - timedelta(seconds=10)
    newest_id = _add_reading(app, info["outlet_id"], 1, newest_at, voltage=230.5)

    with app.app_context():
        older = energy_service.ingest_telemetry(
            info["outlet_id"],
            1,
            {"voltage": 230.7, "energy_kwh": 9.9},
            recorded_at=newest_at - timedelta(seconds=10),
        )
        duplicate = energy_service.ingest_telemetry(
            info["outlet_id"],
            1,
            {"voltage": 230.8, "energy_kwh": 8.8},
            recorded_at=newest_at,
        )
        assert older.id == newest_id
        assert duplicate.id == newest_id
        assert db.session.scalar(
            db.select(func.count(EnergyReading.id)).filter_by(
                outlet_id=info["outlet_id"], socket_number=1
            )
        ) == 1
        assert db.session.get(EnergyReading, newest_id).voltage == 230.5


def test_36_partial_telemetry_keeps_live_values_and_previous_cumulative_energy(
    app, client
):
    create_user(app, username="phase55-partial-user")
    sign_in(client, username="phase55-partial-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000303")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    full_at = now - timedelta(seconds=10)
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, full_at, energy_kwh=0.5)
    _add_reading(
        app,
        info["outlet_id"],
        1,
        now - timedelta(seconds=2),
        energy_kwh=None,
        voltage=241.2,
        current=0.31,
        power_watts=74.8,
        frequency=49.9,
        power_factor=0.99,
    )

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["state"] == "ONLINE"
    assert view["display_values"]["voltage"] == 241.2
    assert view["display_values"]["current"] == 0.31
    assert view["display_values"]["power_watts"] == 74.8
    assert view["energy_kwh"] == 0.5
    assert view["est_cost"] == 7.0
    assert view["energy_label"] == "Historical cumulative"
    assert _parse_iso(view["energy_recorded_at"]) == full_at


def test_37_zero_cumulative_energy_is_not_replaced_by_a_later_partial_row(
    app, client
):
    create_user(app, username="phase55-zero-cumulative-user")
    sign_in(client, username="phase55-zero-cumulative-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000304")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=10), energy_kwh=0.0)
    _add_reading(
        app,
        info["outlet_id"],
        1,
        now - timedelta(seconds=2),
        energy_kwh=None,
    )

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["energy_kwh"] == 0.0
    assert view["est_cost"] == 0.0
    assert view["display_values"]["energy_kwh"] == 0.0
    assert view["energy_label"] == "Historical cumulative"


def test_38_meter_reset_keeps_raw_history_and_adds_an_audit_event(app, client):
    create_user(app, username="phase55-reset-user")
    sign_in(client, username="phase55-reset-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000305")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=30))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=20), energy_kwh=1.5)
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2), energy_kwh=0.2)

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["energy_kwh"] == 0.2
    assert view["energy_reset_detected"] is True
    assert view["energy_label"] == "Meter reset — new cumulative baseline"

    with app.app_context():
        assert db.session.scalar(
            db.select(func.count(EnergyReading.id)).filter_by(
                outlet_id=info["outlet_id"], socket_number=1
            )
        ) == 2
        events = db.session.scalars(
            db.select(DeviceEvent).filter_by(
                outlet_id=info["outlet_id"], event_type="meter_reset"
            )
        ).all()
        assert len(events) == 1
        assert "1.500" in events[0].description
        assert "0.200" in events[0].description
        assert "new cumulative baseline" in events[0].description


def test_39_small_energy_decrease_is_float_noise_not_a_reset(app, client):
    create_user(app, username="phase55-noise-user")
    sign_in(client, username="phase55-noise-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000306")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=20))
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=10), energy_kwh=1.0)
    _add_reading(app, info["outlet_id"], 1, now - timedelta(seconds=2), energy_kwh=0.9995)

    view = _telemetry(app, info["outlet_id"], 1, now=now)
    assert view["energy_kwh"] == 0.9995
    assert view["energy_reset_detected"] is False
    assert "Meter reset" not in view["energy_label"]
    with app.app_context():
        assert db.session.scalar(
            db.select(func.count(DeviceEvent.id)).filter_by(
                outlet_id=info["outlet_id"], event_type="meter_reset"
            )
        ) == 0


def test_40_legacy_http_telemetry_without_observation_is_not_live(app, client):
    create_user(app, username="phase55-legacy-user")
    sign_in(client, username="phase55-legacy-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000307")
    _make_trusted_outlet(app, info["outlet_id"])
    now = utcnow()
    _set_relay(app, info["outlet_id"], 1, "on", now - timedelta(seconds=10))

    response = client.post(
        "/api/device/telemetry",
        json={
            "device_id": info["device_id"],
            "socket_number": 1,
            "voltage": 230.5,
            "current": 0.52,
            "energy_kwh": 0.125,
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200

    view = _telemetry(app, info["outlet_id"], 1, now=utcnow())
    assert view["state"] == "STALE"
    assert view["observation_trusted"] is False
    assert view["display_values"]["voltage"] is None
    assert view["energy_kwh"] == 0.125
    assert view["energy_label"] == "Historical cumulative"
    with app.app_context():
        reading = energy_service.get_latest_readings(info["outlet_id"], 1, limit=1)[0]
        assert reading.recorded_at == reading.received_at
        assert reading.observation_trusted is False


def test_41_http_observation_keeps_receive_time_as_an_independent_ceiling(
    app, client
):
    create_user(app, username="phase55-provenance-user")
    sign_in(client, username="phase55-provenance-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000308")
    observed = utcnow() - timedelta(seconds=8)

    response = client.post(
        "/api/device/telemetry",
        json={
            "device_id": info["device_id"],
            "socket_number": 1,
            "voltage": 230.5,
            "observed_at": to_iso(observed),
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200
    with app.app_context():
        reading = energy_service.get_latest_readings(info["outlet_id"], 1, limit=1)[0]
        assert reading.recorded_at == observed
        assert reading.received_at > observed
        assert reading.observation_trusted is True
        assert telemetry_service._effective_recorded_at(reading) == observed


def test_42_dashboard_separates_server_address_from_device_ip(app, client, monkeypatch):
    server_url = "http://192.168.50.10:5000"
    monkeypatch.setitem(app.config, "PUBLIC_BASE_URL", server_url)
    create_user(app, username="phase55-metadata-user")
    sign_in(client, username="phase55-metadata-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000309")
    _make_trusted_outlet(app, info["outlet_id"])

    html = client.get("/dashboard/").get_data(as_text=True)
    assert "Server address" in html
    assert server_url in html
    assert "Local address" not in html
    assert "Device IP" in html
    assert "192.168.1.50" in html
    assert "Not reported by device" in html


def test_43_dashboard_wording_separates_browser_polling_from_firmware_publication():
    dashboard = (ROOT / "app/templates/dashboard/index.html").read_text(
        encoding="utf-8"
    )
    dashboard_text = " ".join(dashboard.split())
    javascript = (ROOT / "app/static/js/dashboard.js").read_text(encoding="utf-8")

    assert "update every 5 seconds" not in dashboard.lower()
    assert "checks for new readings every 5 seconds" in dashboard_text
    assert "about every 15 seconds" in dashboard
    assert "/api/monitoring/latest" in dashboard
    assert "No simulated data" not in dashboard
    assert "no values are invented by the dashboard" in dashboard_text.lower()
    assert "POLL_INTERVAL = 15000" in javascript
    assert "ENERGY_POLL_INTERVAL = 5000" in javascript


def test_44_device_name_is_database_owned_and_uptime_is_never_fabricated(
    app, client
):
    create_user(app, username="phase55-name-user")
    sign_in(client, username="phase55-name-user")
    info = _provision_and_register(app, client, "PA-ESP32-DF0000000310")
    with app.app_context():
        outlet = db.session.get(SmartOutlet, info["outlet_id"])
        outlet.outlet_name = "Verified Kitchen Outlet"
        db.session.commit()

    response = client.post(
        "/api/device/heartbeat",
        json={
            "device_id": info["device_id"],
            "name": "Payload Renamed Outlet",
            "device_name": "Payload Renamed Outlet",
            "uptime_seconds": 987654,
            "network_mode": "online",
            "connection_type": "router",
            "hardware_status": "CONNECTED",
        },
        headers={"X-Device-Key": info["device_secret"]},
    )
    assert response.status_code == 200
    assert "uptime" not in response.get_json()

    devices = client.get("/api/devices").get_json()["devices"]
    assert devices[0]["name"] == "Verified Kitchen Outlet"

    html = client.get("/dashboard/").get_data(as_text=True)
    assert "Verified Kitchen Outlet" in html
    assert "Payload Renamed Outlet" not in html
    assert "Dining room" not in html
    assert "Refrigerator" not in html
    assert "Computer" not in html
    assert "Not reported by device" in html


def test_45_seed_script_supports_the_current_alembic_head():
    revisions = set()
    down_revisions = set()
    for path in (ROOT / "migrations/versions").glob("*.py"):
        source = path.read_text(encoding="utf-8")
        revision = re.search(r'^revision\s*=\s*"([^"]+)"', source, re.MULTILINE)
        down_revision = re.search(
            r'^down_revision\s*=\s*"([^"]+)"', source, re.MULTILINE
        )
        if revision:
            revisions.add(revision.group(1))
        if down_revision:
            down_revisions.add(down_revision.group(1))

    assert revisions - down_revisions == {"d4e5f6a7b8c9"}
    seed = (ROOT / "scripts/seed_mqtt_test_device.py").read_text(encoding="utf-8")
    assert "SUPPORTED_MIGRATION_REVISIONS" in seed
    assert "d4e5f6a7b8c9" in seed
