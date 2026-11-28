"""JSON API: secure QR pairing, owner-scoped reads, heartbeats, and relay control.

Endpoints:
    POST /api/pairing/validate
    POST /api/pairing/register
    GET  /api/devices
    GET  /api/devices/<device_id>
    POST /api/device/heartbeat
    POST /api/device/<device_id>/relay        (owner issues relay command)
    GET  /api/device/commands                 (ESP32 polls for commands)
    POST /api/device/commands/<id>/ack        (ESP32 acknowledges command)
    POST /api/device/telemetry                (ESP32 sends energy readings)
    POST /api/mqtt/webhook                    (authenticated EMQX HTTP adapter)
    POST /api/device/<device_id>/wifi-setup   (owner configures Wi-Fi)
    GET  /api/dashboard/snapshot              (owner-scoped command states)
    GET  /api/dashboard/events                (authenticated SSE stream)
    POST /api/dashboard/bulk-relay            (validated All ON/OFF commands)

Browser pairing/read requests require an authenticated session and, for
mutations, a valid CSRF token in the X-CSRF-Token header. The heartbeat is
a machine-to-machine endpoint that requires the shared ``X-Device-Key``
header (see app/device_auth.py) and still refuses any device ID that has not
already been registered from the website.

Neither pairing codes nor the device API key are echoed in responses or logs.
"""

import hmac
import json
import time

from flask import Blueprint, Response, current_app, jsonify, request, session
from flask_login import current_user, login_required

from app.device_auth import require_device_key
from app.extensions import db
from app.services import (
    dashboard_service,
    device_service,
    mqtt_service,
    qr_service,
    telemetry_service,
)
from app.services.device_service import PairingError
from app.services.relay_service import RelayError, issue_relay_command, get_pending_commands, acknowledge_command, serialize_command
from app.services import energy_service
from app.services.energy_service import EnergyError
from app.services import wifi_service
from app.services.wifi_service import WifiError
from app.utils import generation_stamp, utcnow

api_bp = Blueprint("api", __name__)

ATTEMPT_WINDOW_SECONDS = 600
MAX_PAIRING_FAILURES = 12
ATTEMPTS_KEY = "pairing_failures"
MAX_PAYLOAD_LENGTH = 512
MAX_FIELD_LENGTH = 128


def _error(error, status=None):
    return (
        jsonify(ok=False, error=error.code, message=error.message),
        status or error.status,
    )


def _json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None
    return data


def _webhook_error(code, message, status):
    return jsonify(ok=False, error=code, message=message), status


def _credentials_from(data):
    """Pull payload or manual fields from a JSON object."""

    if data is None:
        raise PairingError(
            "Send a JSON body with a QR payload or device credentials.",
            status=400,
            code="invalid_request",
        )

    payload = data.get("payload")
    device_id = data.get("device_id")
    pairing_code = data.get("pairing_code")

    if payload is not None and not isinstance(payload, str):
        raise PairingError("The QR payload must be text.", status=400, code="invalid_request")
    if payload and len(payload) > MAX_PAYLOAD_LENGTH:
        raise PairingError("That QR payload is too long.", status=400, code="invalid_request")
    if device_id is not None and not isinstance(device_id, str):
        raise PairingError("The device ID must be text.", status=400, code="invalid_request")
    if pairing_code is not None and not isinstance(pairing_code, str):
        raise PairingError("The pairing code must be text.", status=400, code="invalid_request")
    if device_id and len(device_id) > MAX_FIELD_LENGTH:
        raise PairingError("That device ID is too long.", status=400, code="invalid_request")
    if pairing_code and len(pairing_code) > MAX_FIELD_LENGTH:
        raise PairingError("That pairing code is too long.", status=400, code="invalid_request")

    return {
        "payload": payload.strip() if payload else None,
        "device_id": device_id.strip() if device_id else None,
        "pairing_code": pairing_code.strip() if pairing_code else None,
    }


def _recent_failures():
    now = time.time()
    attempts = [
        stamp
        for stamp in session.get(ATTEMPTS_KEY, [])
        if isinstance(stamp, (int, float)) and now - stamp < ATTEMPT_WINDOW_SECONDS
    ]
    session[ATTEMPTS_KEY] = attempts
    return attempts


def _record_failure():
    session[ATTEMPTS_KEY] = _recent_failures() + [time.time()]


def _clear_failures():
    session.pop(ATTEMPTS_KEY, None)


def _throttled():
    if len(_recent_failures()) >= MAX_PAIRING_FAILURES:
        return (
            jsonify(
                ok=False,
                error="too_many_attempts",
                message="Too many pairing attempts. Wait ten minutes and try again.",
            ),
            429,
        )
    return None


@api_bp.after_request
def _no_store(response):
    response.headers["Cache-Control"] = "no-store"
    return response


@api_bp.post("/pairing/validate")
@login_required
def validate_pairing_code():
    """Validate a QR payload without claiming the device."""

    throttled = _throttled()
    if throttled:
        return throttled

    try:
        credentials = _credentials_from(_json_body())
        outlet = device_service.validate_pairing(**credentials)
    except PairingError as error:
        _record_failure()
        return _error(error)

    _clear_failures()
    return jsonify(
        ok=True,
        can_register=True,
        device=device_service.serialize_outlet(outlet),
    )


@api_bp.post("/pairing/register")
@login_required
def register_outlet():
    """Claim the outlet for the signed-in account (single-use code)."""

    throttled = _throttled()
    if throttled:
        return throttled

    try:
        credentials = _credentials_from(_json_body())
        outlet = device_service.register_outlet(current_user, **credentials)
    except PairingError as error:
        _record_failure()
        return _error(error)

    _clear_failures()
    return (
        jsonify(
            ok=True,
            message="Smart outlet registered.",
            device=device_service.serialize_outlet(outlet),
        ),
        201,
    )


@api_bp.post("/device/heartbeat")
@require_device_key
def device_heartbeat():
    """Update a registered outlet from an authenticated ESP32 heartbeat.

    Hardware has no browser session, so this endpoint uses the shared
    ``X-Device-Key`` header instead of login/CSRF (exempted in
    app/security.py). The service layer still only updates devices that
    already exist and are registered; the key never bypasses ownership.
    """

    try:
        outlet = device_service.process_heartbeat(_json_body())
    except PairingError as error:
        return _error(error)

    return jsonify(
        ok=True,
        message="Heartbeat accepted.",
        device=device_service.serialize_outlet(outlet),
    )


@api_bp.get("/devices")
@login_required
def list_devices():
    outlets = device_service.get_user_outlets(current_user.id)
    telemetry_by_device = telemetry_service.build_all_socket_telemetry(outlets)
    generated_at, revision = generation_stamp()
    devices = []
    for outlet in outlets:
        device = device_service.serialize_outlet(outlet)
        device["telemetry"] = telemetry_by_device.get(outlet.device_uid)
        devices.append(device)
    return jsonify(
        ok=True,
        devices=devices,
        generated_at=generated_at,
        revision=revision,
        telemetry_freshness_seconds=telemetry_service.telemetry_freshness_seconds(),
        telemetry_initializing_grace_seconds=telemetry_service.initializing_grace_seconds(),
        electricity_rate_php_kwh=telemetry_service.electricity_rate(),
    )


@api_bp.get("/devices/<device_id>")
@login_required
def get_device(device_id):
    outlet = device_service.get_user_outlet(current_user.id, device_id)
    if outlet is None:
        # 404 for both "does not exist" and "belongs to someone else" so
        # ownership is not disclosed.
        return (
            jsonify(
                ok=False,
                error="not_found",
                message="That outlet is not registered to your account.",
            ),
            404,
        )
    generated_at, revision = generation_stamp()
    device = device_service.serialize_outlet(outlet)
    device["telemetry"] = telemetry_service.build_all_socket_telemetry([outlet]).get(
        outlet.device_uid
    )
    device["generated_at"] = generated_at
    device["revision"] = revision
    return jsonify(
        ok=True,
        device=device,
        generated_at=generated_at,
        revision=revision,
        telemetry_freshness_seconds=telemetry_service.telemetry_freshness_seconds(),
        telemetry_initializing_grace_seconds=telemetry_service.initializing_grace_seconds(),
        electricity_rate_php_kwh=telemetry_service.electricity_rate(),
    )


# ------------------------------------------------------------------
# Relay control
# ------------------------------------------------------------------


@api_bp.post("/device/<device_id>/relay")
@login_required
def relay_control(device_id):
    """Issue a relay command for a specific socket on an owned outlet."""

    outlet = device_service.get_user_outlet(current_user.id, device_id)
    if outlet is None:
        return (
            jsonify(
                ok=False,
                error="not_found",
                message="That outlet is not registered to your account.",
            ),
            404,
        )

    data = _json_body()
    if not data:
        return _error(PairingError("Send a JSON body.", status=400, code="invalid_request"))

    socket_number = data.get("socket_number")
    desired_state = data.get("desired_state")

    if not isinstance(socket_number, int) or socket_number not in (1, 2, 3):
        return _error(RelayError("socket_number must be 1, 2, or 3.", status=400, code="invalid_socket"))

    if desired_state not in ("on", "off"):
        return _error(RelayError("desired_state must be 'on' or 'off'.", status=400, code="invalid_state"))

    try:
        cmd = issue_relay_command(outlet, socket_number, desired_state, user_id=current_user.id)
    except RelayError as error:
        return _error(error)

    return jsonify(
        ok=True,
        message=f"Relay command queued for socket {socket_number}.",
        command=serialize_command(cmd),
    )


@api_bp.post("/dashboard/bulk-relay")
@login_required
def bulk_relay_control():
    """Queue one command per eligible socket without bypassing safety gates.

    The browser's All ON/OFF buttons call this endpoint. It resolves outlets
    from the signed-in owner only and re-checks ``relay_controls_enabled``
    immediately before every command. Ineligible outlets are skipped, never
    forced through a bulk-only path.
    """

    data = _json_body()
    if not data:
        return _error(PairingError("Send a JSON body.", status=400, code="invalid_request"))

    desired_state = data.get("desired_state")
    if desired_state not in ("on", "off"):
        return _error(
            RelayError("desired_state must be 'on' or 'off'.", status=400, code="invalid_state")
        )

    outlets = device_service.get_user_outlets(current_user.id)
    eligible_count = sum(1 for outlet in outlets if outlet.relay_controls_enabled)
    if eligible_count == 0:
        return _error(
            RelayError(
                "No outlet currently allows relay control.",
                status=409,
                code="no_eligible_outlets",
            )
        )

    queued = []
    skipped = []
    for outlet in outlets:
        # Re-evaluate per outlet: a TTL can expire between requests.
        if not outlet.relay_controls_enabled:
            skipped.append(
                {
                    "device_id": outlet.device_uid,
                    "code": outlet.relay_control_reason or "control_unavailable",
                    "message": outlet.relay_control_reason_label,
                }
            )
            continue

        socket_count = min(3, outlet.effective_socket_count or 0)
        for socket_number in range(1, socket_count + 1):
            # issue_relay_command repeats the ownership, network, hardware,
            # duplicate, and TTL checks for every individual command.
            try:
                cmd = issue_relay_command(
                    outlet, socket_number, desired_state, user_id=current_user.id
                )
            except RelayError as error:
                skipped.append(
                    {
                        "device_id": outlet.device_uid,
                        "socket_number": socket_number,
                        "code": error.code,
                        "message": error.message,
                    }
                )
            else:
                queued.append(
                    {
                        "device_id": outlet.device_uid,
                        "socket_number": socket_number,
                        "command_id": cmd.command_id,
                    }
                )

    generated_at, revision = generation_stamp()
    return jsonify(
        ok=True,
        message=(
            f"Queued {len(queued)} relay command(s); skipped {len(skipped)}."
        ),
        desired_state=desired_state,
        queued=queued,
        skipped=skipped,
        eligible_outlet_count=eligible_count,
        generated_at=generated_at,
        revision=revision,
    )


@api_bp.get("/device/commands")
@require_device_key
def poll_commands():
    """ESP32 polls for pending relay commands."""

    data = request.args
    device_id = data.get("device_id", "")

    if not device_id:
        return _error(PairingError("device_id query parameter is required.", status=400, code="invalid_request"))

    try:
        normalized = qr_service.normalize_esp32_device_id(device_id)
    except qr_service.QRFormatError as error:
        return _error(PairingError(str(error), status=400, code="invalid_device_id"))

    outlet = device_service.get_outlet_by_device_id(normalized)
    if outlet is None or not outlet.is_registered:
        return _error(PairingError("Device not registered.", status=404, code="unknown_device"))

    commands = get_pending_commands(outlet.id)
    return jsonify(
        ok=True,
        commands=[serialize_command(cmd) for cmd in commands],
        count=len(commands),
    )


@api_bp.post("/device/commands/<command_id>/ack")
@require_device_key
def ack_command(command_id):
    """ESP32 acknowledges a relay command after execution."""

    data = _json_body()
    if not data:
        return _error(PairingError("Send a JSON body with device_id.", status=400, code="invalid_request"))

    device_id = data.get("device_id", "")
    if not device_id:
        return _error(PairingError("device_id is required.", status=400, code="invalid_request"))

    try:
        normalized = qr_service.normalize_esp32_device_id(device_id)
    except qr_service.QRFormatError as error:
        return _error(PairingError(str(error), status=400, code="invalid_device_id"))

    outlet = device_service.get_outlet_by_device_id(normalized)
    if outlet is None or not outlet.is_registered:
        return _error(PairingError("Device not registered.", status=404, code="unknown_device"))

    socket_state = data.get("socket_state")
    if socket_state is not None and socket_state not in ("on", "off"):
        return _error(PairingError("socket_state must be 'on' or 'off'.", status=400, code="invalid_request"))

    try:
        cmd = acknowledge_command(command_id, outlet.id, socket_state=socket_state)
    except RelayError as error:
        return _error(error)

    return jsonify(
        ok=True,
        message="Command acknowledged.",
        command=serialize_command(cmd),
    )


# ------------------------------------------------------------------
# Telemetry
# ------------------------------------------------------------------


@api_bp.post("/device/telemetry")
@require_device_key
def device_telemetry():
    """ESP32 sends energy readings from PZEM-004T sensors."""

    data = _json_body()
    if not data:
        return _error(PairingError("Send a JSON body with device_id.", status=400, code="invalid_request"))

    device_id = data.get("device_id", "")
    if not device_id:
        return _error(PairingError("device_id is required.", status=400, code="invalid_request"))

    try:
        normalized = qr_service.normalize_esp32_device_id(device_id)
    except qr_service.QRFormatError as error:
        return _error(PairingError(str(error), status=400, code="invalid_device_id"))

    outlet = device_service.get_outlet_by_device_id(normalized)
    if outlet is None or not outlet.is_registered:
        return _error(PairingError("Device not registered.", status=404, code="unknown_device"))

    socket_number = data.get("socket_number", 1)
    if not isinstance(socket_number, int) or socket_number not in (1, 2, 3):
        return _error(EnergyError("socket_number must be 1, 2, or 3.", status=400, code="invalid_socket"))

    # Extract telemetry data (all optional)
    telemetry_data = {}
    for key in ("voltage", "current", "power_watts", "energy_kwh", "frequency", "power_factor"):
        if key in data:
            telemetry_data[key] = data[key]

    if not telemetry_data or not any(value is not None for value in telemetry_data.values()):
        return _error(EnergyError("At least one measurement field is required.", status=400, code="invalid_request"))

    # Prefer the firmware observation time. Older clients omit it and keep the
    # legacy server-receive-time behavior; a future timestamp is rejected.
    # One receive instant is used for validation, storage, and freshness caps.
    received_at = utcnow()
    observed_at = data.get("observed_at", data.get("recorded_at"))
    try:
        recorded_at = energy_service.parse_observation_time(
            observed_at,
            max_future_seconds=current_app.config.get(
                "MQTT_OBSERVED_AT_MAX_SKEW_SECONDS", 60
            ),
            received_at=received_at,
        )
    except EnergyError as error:
        return _error(error)

    try:
        reading = energy_service.ingest_telemetry(
            outlet.id,
            socket_number,
            telemetry_data,
            recorded_at=recorded_at,
            received_at=received_at,
            observation_trusted=observed_at is not None,
        )
    except EnergyError as error:
        return _error(error)

    return jsonify(
        ok=True,
        message="Telemetry received.",
        reading=energy_service.serialize_reading(reading),
    )


# ------------------------------------------------------------------
# EMQX HTTP webhook
# ------------------------------------------------------------------


@api_bp.post("/mqtt/webhook")
def mqtt_webhook():
    """Authenticated EMQX HTTP adapter for validated inbound MQTT messages.

    This endpoint is independent of MQTT_ENABLED. It authenticates the broker
    with a dedicated shared secret, injects the broker username as trusted
    identity metadata, and delegates all validation and application to the
    existing MQTT service pipeline.
    """

    settings = mqtt_service.settings_from_mapping(current_app.config)
    if not settings.get("MQTT_WEBHOOK_ENABLED"):
        return _webhook_error("not_found", "Not found.", 404)

    expected = str(settings.get("MQTT_WEBHOOK_SECRET") or "")
    if not expected.strip():
        return _webhook_error(
            "webhook_not_configured", "MQTT webhook secret is not configured.", 503
        )

    supplied = request.headers.get(mqtt_service.WEBHOOK_HEADER, "")
    if not hmac.compare_digest(expected, supplied):
        return _webhook_error(
            "invalid_webhook_secret", "Invalid webhook secret.", 401
        )

    max_body = int(current_app.config.get("MAX_CONTENT_LENGTH") or 256 * 1024)
    if request.content_length is not None and request.content_length > max_body:
        return _webhook_error(
            "request_too_large", "Webhook request body is too large.", 413
        )

    envelope = _json_body()
    if envelope is None:
        return _webhook_error(
            "invalid_request", "Webhook body must be a JSON object.", 400
        )

    try:
        result = mqtt_service.process_webhook_envelope(envelope, settings=settings)
    except mqtt_service.MqttWebhookError as error:
        return _webhook_error(error.code, error.message, error.status)
    except Exception:
        # Never echo broker payloads, secrets, or database error text.
        current_app.logger.error("MQTT webhook processing failed")
        return _webhook_error(
            "webhook_processing_failed", "Webhook could not be processed.", 500
        )

    if result.status == "disabled":
        return _webhook_error("webhook_disabled", "MQTT webhook is disabled.", 503)

    status_code = 200
    if result.status == "rejected":
        status_code = 503 if result.reason == "apply_failed" else 400

    return (
        jsonify(
            ok=result.status in ("validated", "duplicate"),
            status=result.status,
            accepted=result.accepted,
            applied=result.applied,
            duplicate=result.duplicate,
            reason=result.reason,
            message_type=result.message_type,
            device_id=result.device_id,
            record_id=result.record_id,
        ),
        status_code,
    )


@api_bp.get("/monitoring/latest")
@login_required
def monitoring_latest():
    """Dashboard fetches the latest energy readings for all owned outlets.

    Returns one reading per socket per outlet so the dashboard can display
    real-time measurements without reloading the page.
    """
    outlets = device_service.get_user_outlets(current_user.id)
    telemetry_by_device = telemetry_service.build_all_socket_telemetry(outlets)
    rate = telemetry_service.electricity_rate()
    if not outlets:
        return jsonify(
            ok=True,
            outlets={},
            electricity_rate_php_kwh=rate,
            telemetry_freshness_seconds=telemetry_service.telemetry_freshness_seconds(),
            telemetry_initializing_grace_seconds=telemetry_service.initializing_grace_seconds(),
        )

    outlet_ids = [o.id for o in outlets]
    all_readings = energy_service.get_latest_all_sockets(outlet_ids)

    # Build outlet map: device_uid -> {sockets: {1: reading, 2: reading, ...}}
    # The legacy ``sockets`` keys remain raw readings for compatibility; the
    # additive ``telemetry`` map applies Phase 5.5.5 availability to every
    # configured socket, including sockets that have never reported.
    outlet_map = {}
    for outlet in outlets:
        sockets = all_readings.get(outlet.id, {})
        telemetry = telemetry_by_device.get(outlet.device_uid, {})
        enriched = {}
        for socket_number, reading in sorted(sockets.items()):
            enriched_reading = dict(reading)
            socket_telemetry = telemetry.get("sockets", {}).get(str(socket_number))
            if socket_telemetry is not None:
                enriched_reading["telemetry"] = socket_telemetry
            enriched[str(socket_number)] = enriched_reading
        outlet_map[outlet.device_uid] = {
            "sockets": enriched,
            "telemetry": telemetry,
            "socket_count": outlet.effective_socket_count,
        }

    return jsonify(
        ok=True,
        outlets=outlet_map,
        electricity_rate_php_kwh=rate,
        telemetry_freshness_seconds=telemetry_service.telemetry_freshness_seconds(),
        telemetry_initializing_grace_seconds=telemetry_service.initializing_grace_seconds(),
    )


@api_bp.get("/dashboard/snapshot")
@login_required
def dashboard_snapshot():
    """Owner-scoped JSON fallback for authenticated dashboard updates."""

    return jsonify(dashboard_service.build_owner_snapshot(current_user.id))


@api_bp.get("/dashboard/events")
@login_required
def dashboard_events():
    """Server-sent events for dashboard command state.

    The session cookie authenticates the stream; no device secret or MQTT
    credential is sent to the browser. ``?once=1`` emits a single event for
    tests and clients that cannot hold a stream open.
    """

    user_id = current_user.id
    app = current_app._get_current_object()
    interval = max(1, int(current_app.config.get("DASHBOARD_EVENT_POLL_SECONDS", 2)))
    once = request.args.get("once") == "1"

    def generate():
        while True:
            with app.app_context():
                try:
                    snapshot = dashboard_service.build_owner_snapshot(user_id)
                except Exception:
                    db.session.rollback()
                    snapshot = {"ok": False, "devices": {}}
                finally:
                    db.session.remove()
            yield "event: snapshot\ndata: " + json.dumps(
                snapshot, separators=(",", ":")
            ) + "\n\n"
            if once:
                break
            time.sleep(interval)

    return Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@api_bp.get("/monitoring/readings")
@login_required
def monitoring_readings():
    """Dashboard fetches energy readings for charts."""

    device_id = request.args.get("device_id", "")
    if not device_id:
        return _error(PairingError("device_id query parameter is required.", status=400, code="invalid_request"))

    outlet = device_service.get_user_outlet(current_user.id, device_id)
    if outlet is None:
        return (
            jsonify(
                ok=False,
                error="not_found",
                message="That outlet is not registered to your account.",
            ),
            404,
        )

    socket_number = request.args.get("socket_number", 1, type=int)
    hours = request.args.get("hours", 24, type=int)
    interval = request.args.get("interval", 5, type=int)

    if socket_number not in (1, 2, 3):
        socket_number = 1

    chart_data = energy_service.get_readings_for_chart(
        outlet.id, socket_number, hours=hours, interval_minutes=interval
    )

    # Also get the latest reading for live display. The raw reading is kept for
    # chart compatibility; ``telemetry`` applies the shared freshness rules.
    latest = energy_service.get_latest_readings(outlet.id, socket_number, limit=1)
    latest_reading = energy_service.serialize_reading(latest[0]) if latest else None
    cumulative = energy_service.get_latest_cumulative_energy([outlet.id])
    telemetry = telemetry_service.build_socket_telemetry(
        outlet,
        socket_number,
        latest[0] if latest else None,
        energy_reading=cumulative.get(outlet.id, {}).get(socket_number),
    )

    return jsonify(
        ok=True,
        chart=chart_data,
        latest=latest_reading,
        telemetry=telemetry,
        socket_number=socket_number,
    )


# ------------------------------------------------------------------
# Wi-Fi setup
# ------------------------------------------------------------------


@api_bp.post("/device/<device_id>/wifi-setup")
@login_required
def wifi_setup(device_id):
    """Customer configures Wi-Fi credentials for their owned outlet."""

    outlet = device_service.get_user_outlet(current_user.id, device_id)
    if outlet is None:
        return (
            jsonify(
                ok=False,
                error="not_found",
                message="That outlet is not registered to your account.",
            ),
            404,
        )

    data = _json_body()
    if not data:
        return _error(PairingError("Send a JSON body.", status=400, code="invalid_request"))

    ssid = data.get("ssid", "")
    password = data.get("password", "")

    try:
        credential = wifi_service.setup_wifi(outlet.id, ssid, password)
    except WifiError as error:
        return _error(error)

    # Update the outlet's wifi_ssid field for quick reference
    outlet.wifi_ssid = credential.ssid
    from app.extensions import db as db_ext
    db_ext.session.commit()

    return jsonify(
        ok=True,
        message="Wi-Fi credentials saved.",
        wifi=wifi_service.serialize_wifi_status(credential),
    )
