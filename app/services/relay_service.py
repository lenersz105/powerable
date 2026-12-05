"""Relay command service — queue, deliver, and acknowledge relay commands.

Responsibilities:
- Create relay commands with unique IDs and TTL
- Enforce ownership authorization
- Prevent duplicate commands for the same socket
- Expire stale commands
- Acknowledge commands from ESP32 hardware
- Update outlet relay state on confirmed commands
"""

import json
import logging
import secrets
import time

from datetime import timedelta

from flask import current_app
from sqlalchemy import update

from app.extensions import db
from app.models import DeviceEvent, MqttDeviceIdentity, RelayCommand, SmartOutlet
from app.models.relay_command import COMMAND_STATUSES
from app.utils import utcnow

logger = logging.getLogger(__name__)


def _notify_dashboard():
    """Wake open dashboard streams after a committed command-state change."""

    from app.services.dashboard_events import notify

    notify()


class RelayError(Exception):
    """A safe, user-presentable relay command failure."""

    def __init__(self, message, status=400, code="relay_error"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _command_ttl():
    """Return the command TTL in seconds from config, defaulting to 120 s."""
    return int(current_app.config.get("RELAY_COMMAND_TTL_SECONDS", 120))


def _max_pending_per_outlet():
    """Return the max pending commands per outlet, defaulting to 10."""
    return int(current_app.config.get("MAX_PENDING_COMMANDS", 10))


def command_transport_available(outlet):
    """Return True when a registered outlet has at least one command path.

    Authenticated HTTP polling is the universal compatibility path for
    registered ESP32 firmware. MQTT (worker or workerless) is additive and is
    never the only transport. This helper gives the API and dashboard one
    explicit decision point instead of assuming a transport exists.
    """

    return bool(outlet is not None and outlet.is_registered)


def _expire_command_rows(commands):
    """Atomically terminalize stale non-terminal rows, preserving audit.

    Each row is guarded by both its identity and its still-non-terminal status
    with an unexpired-or-equal deadline. A concurrent completion therefore
    cannot be overwritten by expiration. The original ``expires_at`` and the
    full command history are retained.
    """

    now = utcnow()
    expired = 0
    for cmd in commands:
        dispatch_status = cmd.mqtt_dispatch_status
        if dispatch_status in ("queued", "in_flight", "failed"):
            dispatch_status = "expired"
        result = db.session.execute(
            update(RelayCommand)
            .where(
                RelayCommand.id == cmd.id,
                RelayCommand.outlet_id == cmd.outlet_id,
                RelayCommand.status.in_(("pending", "acknowledged")),
                RelayCommand.expires_at <= now,
            )
            .values(
                status="expired",
                mqtt_dispatch_status=dispatch_status,
                mqtt_dispatch_next_attempt_at=None,
                mqtt_dispatch_lease_until=None,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            continue
        expired += 1
        db.session.add(
            DeviceEvent(
                outlet_id=cmd.outlet_id,
                event_type="relay_command",
                description=f"Relay command {cmd.command_id} expired.",
            )
        )
    if expired:
        db.session.commit()
        _notify_dashboard()
    return expired


def expire_stale_commands_for_outlet(outlet_id):
    """Expire non-terminal commands for one outlet past their absolute TTL."""

    now = utcnow()
    stale = db.session.scalars(
        db.select(RelayCommand)
        .filter_by(outlet_id=outlet_id)
        .filter(
            RelayCommand.status.in_(("pending", "acknowledged")),
            RelayCommand.expires_at <= now,
        )
    ).all()
    return _expire_command_rows(stale)


def fail_pending_command_for_connectivity(command, outlet=None, reason="connectivity_stale"):
    """Cancel a queued command whose network/hardware evidence went stale.

    Commands that were already published to a broker keep their delivery
    evidence and are left to their ACK/expiration lifecycle. Terminal IDs,
    expiration timestamps, and reported relay states are never rewritten.
    """

    if command is None or command.status != "pending":
        return False
    if getattr(command, "mqtt_published_at", None) or getattr(
        command, "mqtt_broker_acked_at", None
    ):
        # A publish was already attempted (or acknowledged). A PUBACK timeout
        # does not prove the broker never delivered the command, and the
        # firmware contract only deduplicates by command_id, not by cross-
        # command ordering. Keep the row until its TTL or a terminal ACK so a
        # delayed older command cannot execute after a newer command.
        return False

    _transition_terminal_once(
        command,
        "failed",
        mqtt_dispatch_status="failed",
        mqtt_dispatch_next_attempt_at=None,
        mqtt_dispatch_lease_until=None,
        mqtt_last_error=reason,
    )
    outlet = outlet or db.session.get(SmartOutlet, command.outlet_id)
    if outlet is not None:
        db.session.add(
            DeviceEvent(
                outlet_id=outlet.id,
                event_type="relay_command",
                description=(
                    f"Relay command {command.command_id} cancelled: {reason}."
                ),
            )
        )
    db.session.commit()
    _notify_dashboard()
    return True


def revalidate_pending_commands_for_outlet(outlet):
    """Cancel pending commands when current connectivity no longer permits them."""

    if outlet is None or outlet.relay_controls_enabled:
        return 0

    pending = db.session.scalars(
        db.select(RelayCommand).filter_by(outlet_id=outlet.id, status="pending")
    ).all()
    cancelled = 0
    for command in pending:
        if fail_pending_command_for_connectivity(command, outlet=outlet):
            cancelled += 1
    return cancelled


def _lock_outlet_for_command(outlet_id):
    """Serialize command issuance for one outlet where the DB supports it.

    PostgreSQL acquires a row lock until the surrounding transaction commits,
    so two concurrent requests cannot both pass the duplicate-pending check for
    the same socket. SQLite ignores ``FOR UPDATE``; its write serialization and
    the existing pending-row check remain the guard there.
    """

    db.session.execute(
        db.select(SmartOutlet.id)
        .where(SmartOutlet.id == outlet_id)
        .with_for_update()
    ).scalar()


def issue_relay_command(outlet, socket_number, desired_state, user_id=None):
    """Queue a relay command for an outlet socket.

    Args:
        outlet: The SmartOutlet instance.
        socket_number: 1, 2, or 3.
        desired_state: "on" or "off".
        user_id: The ID of the requesting user (for audit).

    Returns:
        The created RelayCommand instance.

    Raises:
        RelayError: If the outlet is offline, socket is invalid, or
            a pending command already exists for the same socket.
    """
    # Validate socket number
    if socket_number not in (1, 2, 3):
        raise RelayError(
            "Socket number must be 1, 2, or 3.",
            status=400,
            code="invalid_socket",
        )

    # Validate desired state
    if desired_state not in ("on", "off"):
        raise RelayError(
            "Desired state must be 'on' or 'off'.",
            status=400,
            code="invalid_state",
        )

    # A queued command must not survive a network or hardware timeout. Do this
    # before the gate below so even a rejected request cleans up stale rows.
    revalidate_pending_commands_for_outlet(outlet)

    # Check outlet is online
    if not outlet.is_online:
        raise RelayError(
            "The outlet is not online. Commands can only be sent to online devices.",
            status=409,
            code="outlet_offline",
        )

    if not command_transport_available(outlet):
        raise RelayError(
            "No compatible command transport is available for this outlet.",
            status=409,
            code="no_compatible_transport",
        )

    # MQTT availability alone is not hardware evidence. Once a device has an
    # MQTT identity or has reported hardware connectivity, a fresh explicit
    # CONNECTED report is required before any socket may be commanded.
    if not outlet.relay_controls_enabled:
        raise RelayError(
            "Relay controls are unavailable: " + outlet.relay_control_reason_label,
            status=409,
            code=outlet.relay_control_reason or "control_unavailable",
        )

    # Expire stale pending rows first. An expired-but-unpolled row must not
    # block a new command for the same socket forever.
    expire_stale_commands_for_outlet(outlet.id)

    # Serialize this outlet's command issuance so concurrent requests cannot
    # both pass the duplicate-pending check. A failed-but-unconfirmed older
    # command is deliberately NOT superseded: a PUBACK timeout does not prove
    # it was never delivered, and the firmware contract does not enforce
    # cross-command ordering. It must expire or reach a terminal hardware ACK.
    _lock_outlet_for_command(outlet.id)

    # Check for existing pending command for the same socket
    pending = db.session.scalar(
        db.select(RelayCommand).filter_by(
            outlet_id=outlet.id,
            socket_number=socket_number,
            status="pending",
        )
    )
    if pending is not None:
        raise RelayError(
            "A command for this socket is already pending. Wait for it to complete.",
            status=409,
            code="duplicate_command",
        )

    # Check max pending commands
    pending_count = db.session.scalar(
        db.select(db.func.count(RelayCommand.id)).filter_by(
            outlet_id=outlet.id,
            status="pending",
        )
    ) or 0
    if pending_count >= _max_pending_per_outlet():
        raise RelayError(
            "Too many pending commands for this outlet. Wait for some to complete.",
            status=429,
            code="too_many_commands",
        )

    # Create the command
    command_id = f"rc-{secrets.token_urlsafe(16)}"
    cmd = RelayCommand.create(
        outlet_id=outlet.id,
        socket_number=socket_number,
        desired_state=desired_state,
        requested_by=user_id,
        command_id=command_id,
        ttl_seconds=_command_ttl(),
    )

    # MQTT is preferred only when every explicit gate is satisfied. Any
    # configuration problem leaves the row on HTTP polling as a safe fallback
    # with the same command ID.
    try:
        from app.services.mqtt_service import prepare_command_dispatch

        prepare_command_dispatch(cmd, outlet, commit=False)
    except Exception as exc:  # pragma: no cover - fallback must never fail issue
        logger.warning("MQTT dispatch unavailable; using HTTP fallback: %s", exc)

    # Log the event
    db.session.add(
        DeviceEvent(
            outlet_id=outlet.id,
            event_type="relay_command",
            description=f"Relay command queued: socket {socket_number} -> {desired_state}",
        )
    )

    db.session.commit()
    _notify_dashboard()

    # Workerless outbound publishing happens after the command is committed,
    # using the same command ID. Any failure leaves the row on HTTP polling;
    # the browser never sees a requested state as completed without an ACK.
    try:
        from app.services.mqtt_publisher import publish_one_direct_command
        from app.services.mqtt_service import direct_publish_configured

        if cmd.delivery_transport == "mqtt" and direct_publish_configured():
            publish_one_direct_command(cmd.command_id)
            db.session.refresh(cmd)
    except Exception as exc:  # pragma: no cover - fallback must never fail issue
        logger.warning("Workerless MQTT publish unavailable; using HTTP fallback: %s", exc)

    return cmd


def _command_is_poll_actionable(command, outlet):
    """Return True only when a polled command may still be delivered safely."""

    if command.is_expired:
        return False
    if outlet is None:
        return False
    # Once the broker accepted a publish, the same committed command ID must
    # not also be handed to the ESP32 over HTTP polling. HTTP remains the
    # fallback for queued/failed rows with no broker evidence.
    if getattr(command, "mqtt_broker_acked_at", None):
        return False
    return bool(outlet.relay_controls_enabled)


def get_pending_commands(outlet_id):
    """Return deliverable pending commands without mutating the database.

    The ESP32 poll endpoint is a GET. Expired deadlines and stale connectivity
    are filtered here so no expired command can be delivered or actuated, but
    row terminalization is reserved for POST/dispatch paths. Terminal audit
    rows are never deleted or rewritten by a read.
    """

    outlet = db.session.get(SmartOutlet, outlet_id)
    commands = db.session.scalars(
        db.select(RelayCommand).filter_by(
            outlet_id=outlet_id,
            status="pending",
        ).order_by(RelayCommand.created_at)
    ).all()
    return [cmd for cmd in commands if _command_is_poll_actionable(cmd, outlet)]


def _device_has_active_dispatch(outlet_id):
    """Return True when this device is explicitly enabled for MQTT dispatch."""

    return (
        db.session.scalar(
            db.select(MqttDeviceIdentity.id).filter_by(
                outlet_id=outlet_id,
                enabled=True,
                active_dispatch_enabled=True,
            )
        )
        is not None
    )


def acknowledge_command(command_id, outlet_id, socket_state=None):
    """Acknowledge a relay command from ESP32 hardware over HTTP.

    Legacy HTTP-only commands keep the historical behavior: an optional
    ``socket_state`` updates the reported relay state. MQTT-compatible devices
    and commands must report the actual intended socket state, so an HTTP
    fallback ACK cannot confirm execution without hardware evidence.
    """

    # This lookup terminalizes expired rows before any ACK evidence is
    # accepted, so an expired command cannot actuate or overwrite a newer
    # successful command.
    cmd = _lookup_hardware_command(command_id, outlet_id)

    requires_state = (
        cmd.delivery_transport == "mqtt" or _device_has_active_dispatch(outlet_id)
    )
    if requires_state and socket_state != cmd.desired_state:
        raise RelayError(
            "Fallback ACK must report the actual socket state.",
            status=409,
            code="hardware_state_required",
        )

    _transition_terminal_once(cmd, "completed")

    # Update the outlet's relay state if provided. Use the same
    # newer-data-wins helper as MQTT so a delayed HTTP request cannot roll
    # back a newer MQTT state report.
    if socket_state and socket_state in ("on", "off"):
        outlet = db.session.get(SmartOutlet, outlet_id)
        if outlet:
            from app.services.device_service import apply_reported_relay_state

            apply_reported_relay_state(
                outlet,
                cmd.socket_number,
                socket_state,
                observed_at=utcnow(),
                source="http_ack",
            )
            outlet.updated_at = utcnow()

            db.session.add(
                DeviceEvent(
                    outlet_id=outlet_id,
                    event_type="relay_changed",
                    description=f"Socket {cmd.socket_number} changed to {socket_state} (command confirmed)",
                )
            )

    db.session.commit()
    db.session.refresh(cmd)
    _notify_dashboard()
    return cmd


def _raise_non_success_transition(cmd):
    """Translate a failed conditional transition into a safe RelayError."""

    db.session.rollback()
    fresh = db.session.get(RelayCommand, cmd.id if cmd is not None else -1)
    if fresh is None:
        raise RelayError("Command not found.", status=404, code="command_not_found")
    if fresh.status in ("completed", "expired", "failed"):
        raise RelayError(
            "Command has already been processed.", status=409, code="already_processed"
        )
    raise RelayError("Command has expired.", status=410, code="command_expired")


def _transition_terminal_once(cmd, target_status, **extra_values):
    """Atomically move a pending/acknowledged command to a terminal state.

    MQTT and HTTP acknowledgments can arrive concurrently. The conditional
    UPDATE is the authority: only one caller can change a non-terminal row.
    """

    now = utcnow()
    values = {"status": target_status}
    if target_status == "completed":
        values["acknowledged_at"] = cmd.acknowledged_at or now
    values.update(extra_values)
    values["mqtt_dispatch_lease_until"] = None

    result = db.session.execute(
        update(RelayCommand)
        .where(
            RelayCommand.id == cmd.id,
            RelayCommand.outlet_id == cmd.outlet_id,
            RelayCommand.status.in_(("pending", "acknowledged")),
            RelayCommand.expires_at > now,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        _raise_non_success_transition(cmd)
    return cmd


def _lookup_hardware_command(command_id, outlet_id):
    """Return a non-terminal command scoped to one outlet, or raise."""

    cmd = db.session.scalar(
        db.select(RelayCommand).filter_by(
            command_id=command_id,
            outlet_id=outlet_id,
        )
    )
    if cmd is None:
        raise RelayError("Command not found.", status=404, code="command_not_found")
    if cmd.is_terminal:
        raise RelayError(
            "Command has already been processed.", status=409, code="already_processed"
        )
    if cmd.is_expired:
        # Terminalize safely on a POST path. Never rewrite the original
        # expiration time or a newer terminal row.
        expire_stale_commands_for_outlet(cmd.outlet_id)
        raise RelayError("Command has expired.", status=410, code="command_expired")
    return cmd


def _validated_completion_states(cmd, reported_states):
    """Require one explicit hardware state for the intended socket."""

    if not isinstance(reported_states, dict) or len(reported_states) != 1:
        raise RelayError(
            "Completion requires exactly one reported socket state.",
            status=409,
            code="invalid_completion_evidence",
        )
    socket_number, state = next(iter(reported_states.items()))
    if not isinstance(socket_number, int) or socket_number != cmd.socket_number:
        raise RelayError(
            "Reported state is for the wrong socket.",
            status=409,
            code="wrong_completion_socket",
        )
    if state not in ("on", "off"):
        raise RelayError(
            "Reported state is invalid.",
            status=409,
            code="invalid_completion_evidence",
        )
    if state != cmd.desired_state:
        raise RelayError(
            "Reported state contradicts the command.",
            status=409,
            code="ack_state_mismatch",
        )
    return {socket_number: state}


def record_hardware_ack_received(cmd, ack_status, observed_at=None):
    """Store non-terminal hardware ACK evidence without completing execution."""

    now = utcnow()
    result = db.session.execute(
        update(RelayCommand)
        .where(
            RelayCommand.id == cmd.id,
            RelayCommand.outlet_id == cmd.outlet_id,
            RelayCommand.status.in_(("pending", "acknowledged")),
            RelayCommand.expires_at > now,
        )
        .values(
            mqtt_ack_status=ack_status,
            mqtt_acknowledged_at=observed_at or now,
            mqtt_hardware_ack_at=None,
            mqtt_last_error=None,
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        _raise_non_success_transition(cmd)
    db.session.commit()
    db.session.refresh(cmd)
    _notify_dashboard()
    return cmd


def complete_command_from_hardware(cmd, reported_states=None, observed_at=None):
    """Complete a command only after valid, explicit hardware evidence."""

    completion_started = time.perf_counter()
    cmd = _lookup_hardware_command(cmd.command_id, cmd.outlet_id)
    validated_states = _validated_completion_states(cmd, reported_states)
    hardware_ack_at = observed_at or utcnow()

    _transition_terminal_once(
        cmd,
        "completed",
        mqtt_hardware_ack_at=hardware_ack_at,
        mqtt_ack_status="completed",
        mqtt_last_error=None,
    )

    from app.services.device_service import apply_reported_relay_states

    apply_reported_relay_states(
        db.session.get(SmartOutlet, cmd.outlet_id),
        validated_states,
        observed_at=hardware_ack_at,
        source="mqtt_ack",
    )

    db.session.add(
        DeviceEvent(
            outlet_id=cmd.outlet_id,
            event_type="relay_changed",
            description=(
                f"Socket {cmd.socket_number} confirmed {cmd.desired_state} "
                "by hardware ACK"
            ),
        )
    )
    db.session.commit()
    db.session.refresh(cmd)
    database_duration_ms = (time.perf_counter() - completion_started) * 1000
    dashboard_started = time.perf_counter()
    _notify_dashboard()
    logger.info(
        "powerable_latency %s",
        json.dumps(
            {
                "event": "powerable_latency",
                "stage": "database_completion",
                "command_id": cmd.command_id,
                "duration_ms": round(database_duration_ms, 3),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    logger.info(
        "powerable_latency %s",
        json.dumps(
            {
                "event": "powerable_latency",
                "stage": "dashboard_wakeup",
                "command_id": cmd.command_id,
                "duration_ms": round(
                    (time.perf_counter() - dashboard_started) * 1000, 3
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    return cmd


def fail_command_from_hardware(cmd, reason=None):
    """Mark a command failed from a valid hardware failure ACK."""

    cmd = _lookup_hardware_command(cmd.command_id, cmd.outlet_id)
    _transition_terminal_once(
        cmd,
        "failed",
        mqtt_hardware_ack_at=utcnow(),
        mqtt_ack_status="failed",
        mqtt_last_error=_safe_error(reason),
    )
    db.session.commit()
    db.session.refresh(cmd)
    _notify_dashboard()
    return cmd


def _safe_error(value):
    """Return a short, non-secret error string for diagnostics."""

    text = str(value or "hardware reported failure").strip()
    return text[:200]


def expire_stale_commands(max_age_seconds=None):
    """Expire all non-terminal commands that have passed their TTL.

    ``max_age_seconds`` is retained for backward compatibility; the stored
    absolute ``expires_at`` remains authoritative. This is only called from
    mutating (POST/dispatch) paths, never from an HTTP GET.
    """

    now = utcnow()
    stale = db.session.scalars(
        db.select(RelayCommand).filter(
            RelayCommand.status.in_(("pending", "acknowledged")),
            RelayCommand.expires_at <= now,
        )
    ).all()
    return _expire_command_rows(stale)


def serialize_command(cmd):
    """Return a non-secret dict for JSON responses."""
    return {
        "command_id": cmd.command_id,
        "outlet_id": cmd.outlet_id,
        "socket_number": cmd.socket_number,
        "desired_state": cmd.desired_state,
        "status": cmd.status,
        "acknowledged_at": cmd.acknowledged_at.isoformat() if cmd.acknowledged_at else None,
        "expires_at": cmd.expires_at.isoformat() if cmd.expires_at else None,
        "created_at": cmd.created_at.isoformat() if cmd.created_at else None,
        "transport": cmd.delivery_transport,
        "dispatch_status": cmd.mqtt_dispatch_status,
        "published_at": (
            cmd.mqtt_published_at.isoformat() if cmd.mqtt_published_at else None
        ),
        "broker_acked_at": (
            cmd.mqtt_broker_acked_at.isoformat() if cmd.mqtt_broker_acked_at else None
        ),
        "ack_status": cmd.mqtt_ack_status,
        "hardware_ack_at": (
            cmd.mqtt_hardware_ack_at.isoformat() if cmd.mqtt_hardware_ack_at else None
        ),
    }
