"""Authenticated dashboard snapshots for SSE and HTTP fallback.

The browser must never infer hardware completion from a requested state. This
module derives an explicit command view from database evidence:

* ``pending`` — queued or in flight, no broker PUBACK yet (including an MQTT
  dispatch attempt that failed and fell back to HTTPS polling);
* ``published`` — broker PUBACK recorded, hardware still unconfirmed;
* ``acknowledged`` — hardware ACK received, but not a completion report;
* ``completed`` — valid hardware completion ACK recorded;
* ``failed`` — terminal hardware failure or cancellation;
* ``expired`` — the absolute command deadline passed;
* ``offline`` — the device is not currently online.

All reads are owner-scoped by the caller's user ID.
"""

from __future__ import annotations

from flask import current_app

from app.extensions import db
from app.models import RelayCommand
from app.services import device_service, telemetry_service
from app.services.relay_service import serialize_command
from app.utils import generation_stamp


def command_display_status(command, outlet_online):
    """Return a conservative, UI-only status for one command."""

    # An expired deadline is authoritative even when the row has not yet been
    # terminalized by a POST path. GET requests never mutate the database.
    if command.status in ("pending", "acknowledged") and command.is_expired:
        return "expired"
    if command.status == "completed":
        return "completed"
    if command.status == "expired":
        return "expired"
    if command.status == "failed":
        return "failed"
    if getattr(command, "mqtt_ack_status", None) == "acknowledged" or (
        command.status == "acknowledged"
    ):
        return "acknowledged"
    # A failed MQTT/transport attempt is not a failed command. The row stays
    # pending on HTTPS polling with the same command ID, so displaying
    # "failed" here contradicted the duplicate-command guard and the reload
    # path. Only a terminal command status is reported as failed above.
    if not outlet_online:
        return "offline"
    if command.mqtt_broker_acked_at:
        return "published"
    return "pending"


def serialize_command_view(command, outlet_online):
    """Serialize command evidence without ever echoing desired state as fact."""

    view = serialize_command(command)
    view["display_status"] = command_display_status(command, outlet_online)
    view["confirmed"] = command.status == "completed"
    return view


def build_owner_snapshot(user_id):
    """Build the owner-scoped snapshot pushed over SSE or returned as JSON.

    The device portion is deliberately the same serializer used by
    ``GET /api/devices/<id>``. Initial HTML, SSE, polling, and the JSON fallback
    therefore apply one consistent connectivity and relay-control decision.
    """

    limit = max(1, int(current_app.config.get("DASHBOARD_COMMAND_HISTORY_LIMIT", 12)))
    outlets = device_service.get_user_outlets(user_id)
    telemetry_by_device = telemetry_service.build_all_socket_telemetry(outlets)
    devices = {}
    generated_at, revision = generation_stamp()

    for outlet in outlets:
        commands = db.session.scalars(
            db.select(RelayCommand)
            .filter_by(outlet_id=outlet.id)
            .order_by(RelayCommand.created_at.desc(), RelayCommand.id.desc())
            .limit(limit)
        ).all()

        outlet_online = bool(outlet.is_online)
        views = [serialize_command_view(cmd, outlet_online) for cmd in commands]
        latest_by_socket = {}
        for view in views:
            key = str(view["socket_number"])
            if key not in latest_by_socket:
                latest_by_socket[key] = view

        device = device_service.serialize_outlet(outlet)
        device.update(
            {
                "latest_commands": latest_by_socket,
                "commands": views,
                "telemetry": telemetry_by_device.get(outlet.device_uid),
                "revision": revision,
                "generated_at": generated_at,
            }
        )
        devices[outlet.device_uid] = device

    return {
        "ok": True,
        "devices": devices,
        "generated_at": generated_at,
        "revision": revision,
        "heartbeat_timeout_seconds": int(
            current_app.config.get("DEVICE_HEARTBEAT_TIMEOUT_SECONDS", 60)
        ),
        "hardware_freshness_seconds": int(
            current_app.config.get("HARDWARE_STATUS_FRESHNESS_SECONDS", 60)
        ),
        "telemetry_freshness_seconds": telemetry_service.telemetry_freshness_seconds(),
        "telemetry_initializing_grace_seconds": (
            telemetry_service.initializing_grace_seconds()
        ),
        "electricity_rate_php_kwh": telemetry_service.electricity_rate(),
        "telemetry_states": telemetry_service.TELEMETRY_STATES,
        "eligible_outlet_count": sum(
            1 for outlet in outlets if outlet.relay_controls_enabled
        ),
        "statuses": (
            "pending",
            "published",
            "acknowledged",
            "completed",
            "failed",
            "expired",
            "offline",
        ),
    }


__all__ = [
    "build_owner_snapshot",
    "command_display_status",
    "serialize_command_view",
]
