"""Shared telemetry freshness and measurement-availability decisions.

Phase 5.5.5 rule: a live measurement is an authenticated PZEM-004T observation
whose original observation time is recent *and* belongs to the current ON
cycle of that socket. Reception time, requested relay state, cumulative
energy, and previous ON-cycle samples are never promoted to live evidence.

One helper in this module produces the socket view used by the initial render,
the dashboard snapshot, SSE, HTTP polling, ``/api/monitoring/latest``, and
``/api/monitoring/readings``. The browser receives the same fields and applies
the same deadlines locally so stale indicators expire without a new MQTT
message.
"""

from __future__ import annotations

from datetime import datetime, timezone

from flask import current_app, has_app_context

from app.services import energy_service
from app.utils import to_iso, utcnow

# Per-socket lifecycle used by every dashboard surface.
TELEMETRY_STATES = (
    "STANDBY",
    "INITIALIZING",
    "ONLINE",
    "STALE",
    "UNAVAILABLE",
    "AWAITING_DATA",
)

# These values are hidden whenever the socket is not ONLINE. A genuine fresh
# zero is still displayed as 0.00; only a missing/non-current value is None.
LIVE_MEASUREMENT_FIELDS = (
    "voltage",
    "current",
    "power_watts",
    "frequency",
    "power_factor",
)

STATE_LABELS = {
    "STANDBY": "Standby — relay is OFF",
    "INITIALIZING": "Initializing — waiting for the first ON-cycle reading",
    "ONLINE": "Live telemetry",
    "STALE": "Stale — last measurement is too old",
    "UNAVAILABLE": "Unavailable — no trusted device evidence",
    "AWAITING_DATA": "Awaiting first verified reading",
}

STATE_TITLES = {
    "STANDBY": "Relay is OFF. Live electrical values are hidden.",
    "INITIALIZING": "A fresh reading is required after the ON transition.",
    "ONLINE": "Fresh PZEM-004T observation from the current ON cycle.",
    "STALE": "The last observation is outside the freshness window.",
    "UNAVAILABLE": "Network or hardware evidence is missing, stale, or disconnected.",
    "AWAITING_DATA": "No authenticated measurement has been received for this socket.",
}


def _config_int(name, default):
    """Read an integer setting safely without requiring an app context."""

    if not has_app_context():
        return default
    try:
        return int(current_app.config.get(name, default))
    except (TypeError, ValueError):
        return default


def telemetry_freshness_seconds():
    return _config_int("TELEMETRY_FRESHNESS_SECONDS", 45)


def initializing_grace_seconds():
    return _config_int("TELEMETRY_INITIALIZING_GRACE_SECONDS", 15)


def electricity_rate():
    default = 14.0
    if not has_app_context():
        return default
    try:
        rate = float(current_app.config.get("ELECTRICITY_RATE_PHP_KWH", default))
    except (TypeError, ValueError):
        return 0.0
    return rate if rate > 0 else 0.0


def _as_naive_utc(value):
    """Normalize datetime/ISO inputs to naive UTC for safe comparisons."""

    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is not None:
        offset = parsed.utcoffset()
        if offset is None:
            return None
        parsed = (parsed - offset).replace(tzinfo=None)
    return parsed


def _reading_value(reading, key, default=None):
    """Read a field from an ORM row or serialized reading dict."""

    if reading is None:
        return default
    if isinstance(reading, dict):
        return reading.get(key, default)
    return getattr(reading, key, default)


def _effective_recorded_at(reading):
    """Cap a device observation at the independent server receive time.

    The original observation stays available as ``recorded_at``. When a device
    clock is slightly ahead, the conservative receive time is used for age and
    state decisions so it cannot extend telemetry freshness.
    """

    return energy_service.effective_observation_time(
        _reading_value(reading, "recorded_at"),
        _reading_value(reading, "received_at"),
    )


def _same_observation(first, second):
    """True when an energy baseline came from the displayed reading itself."""

    if first is None or second is None:
        return True
    first_id = _reading_value(first, "id")
    second_id = _reading_value(second, "id")
    if first_id is not None and second_id is not None:
        return first_id == second_id
    return _effective_recorded_at(first) == _effective_recorded_at(second)


def _age_label(seconds):
    if seconds is None:
        return "No measurement timestamp"
    seconds = max(0, int(seconds))
    if seconds < 5:
        return "Measured just now"
    if seconds < 60:
        return f"Measured {seconds} s ago"
    if seconds < 3600:
        return f"Measured {seconds // 60} min ago"
    return f"Measured {seconds // 3600} h ago"


def _outlet_unavailable(outlet):
    """True when network or hardware evidence cannot support live telemetry."""

    if outlet is None or not outlet.is_registered:
        return True
    if not outlet.is_online:
        return True
    if outlet.requires_explicit_hardware_status:
        if not outlet.hardware_status_is_fresh:
            return True
        if outlet.hardware_connected is not True:
            return True
    return False


def _resolve_state(
    outlet, socket_number, recorded_at, age_seconds, now, observation_trusted=True
):
    """Return one of ``TELEMETRY_STATES`` using only stored evidence."""

    if _outlet_unavailable(outlet):
        return "UNAVAILABLE"

    relay_state = outlet.get_relay_state(socket_number)
    if relay_state == "off":
        return "STANDBY"
    if relay_state != "on":
        # An unknown or ambiguous relay state cannot support any live claim,
        # including INITIALIZING or AWAITING_DATA. Only an explicitly confirmed
        # ON state can reach the measurement-dependent decisions below.
        return "UNAVAILABLE"

    transition_at = _as_naive_utc(outlet.relay_transition_timestamp(socket_number))
    freshness = telemetry_freshness_seconds()
    grace = initializing_grace_seconds()

    if recorded_at is None:
        # A just-energized socket is initializing even before the first sample.
        if transition_at is not None and 0 <= (now - transition_at).total_seconds() <= grace:
            return "INITIALIZING"
        # A confirmed ON socket with no sample is simply awaiting its first
        # verified reading. This is not used for unknown relay states.
        return "AWAITING_DATA"

    if observation_trusted is not True:
        # Legacy traffic without an original observation time is retained for
        # HTTP compatibility, but it cannot prove that the sample belongs to
        # the current ON cycle. It is shown as stale historical evidence.
        return "STALE"

    if transition_at is None:
        # Backward-compatible conservatism: without a transition anchor we
        # cannot prove which ON cycle the sample belongs to.
        return "INITIALIZING" if age_seconds <= grace else "STALE"

    if recorded_at < transition_at:
        since_transition = max(0.0, (now - transition_at).total_seconds())
        return "INITIALIZING" if since_transition <= grace else "STALE"

    if age_seconds > freshness:
        return "STALE"
    return "ONLINE"


def build_socket_telemetry(
    outlet, socket_number, reading=None, now=None, energy_reading=None
):
    """Build the single owner-safe telemetry view for one socket.

    ``reading`` may be an ``EnergyReading`` or the serialized dict returned by
    ``energy_service``. ``energy_reading`` is the latest valid cumulative row
    for the same outlet/socket; a newer partial row can hide live values
    without erasing historical cumulative energy. Missing measurement fields
    stay ``None`` and are rendered as an em dash; a fresh numeric zero is
    preserved.
    """

    now = now or utcnow()
    rate = electricity_rate()

    values = {
        key: _reading_value(reading, key)
        for key in (*LIVE_MEASUREMENT_FIELDS, "energy_kwh", "recorded_at", "received_at")
    }
    observation_trusted = _reading_value(reading, "observation_trusted", True)

    recorded_at = _effective_recorded_at(reading)
    age_seconds = None
    if recorded_at is not None:
        age_seconds = max(0.0, (now - recorded_at).total_seconds())

    state = _resolve_state(
        outlet,
        socket_number,
        recorded_at,
        age_seconds,
        now,
        observation_trusted=observation_trusted,
    )
    is_live = state == "ONLINE"
    title = STATE_TITLES[state]
    if state == "STALE" and observation_trusted is not True:
        title = (
            "This reading has no trustworthy observation timestamp, so its "
            "current ON-cycle identity cannot be proven."
        )

    display_values = {
        field: (values.get(field) if is_live and values.get(field) is not None else None)
        for field in LIVE_MEASUREMENT_FIELDS
    }
    available_live_fields = [
        field for field in LIVE_MEASUREMENT_FIELDS if values.get(field) is not None
    ]

    # Cumulative energy is never summed and never replaced by ACS712 or a
    # derived value. It comes from the newest valid cumulative row for this
    # socket and remains visible as historical evidence when not live.
    energy_source = energy_reading if energy_reading is not None else reading
    energy_kwh = _reading_value(energy_source, "energy_kwh")
    energy_recorded_at = _as_naive_utc(_reading_value(energy_source, "recorded_at"))
    energy_effective_at = _effective_recorded_at(energy_source)
    energy_age_seconds = None
    if energy_effective_at is not None:
        energy_age_seconds = max(0.0, (now - energy_effective_at).total_seconds())
    energy_reset = bool(_reading_value(energy_source, "energy_reset_detected", False))
    est_cost = round(energy_kwh * rate, 2) if energy_kwh is not None else None
    display_values["energy_kwh"] = energy_kwh
    display_values["est_cost"] = est_cost

    if energy_kwh is None:
        energy_label = "No verified cumulative reading"
    elif energy_reset:
        energy_label = "Meter reset — new cumulative baseline"
    elif is_live and _same_observation(reading, energy_reading):
        energy_label = "Live cumulative"
    else:
        energy_label = "Historical cumulative"

    transition_at = _as_naive_utc(outlet.relay_transition_timestamp(socket_number))
    return {
        "socket_number": socket_number,
        "state": state,
        "state_label": STATE_LABELS[state],
        "title": title,
        "is_live": is_live,
        "is_historical": not is_live,
        "relay_state": outlet.get_relay_state(socket_number),
        "relay_transition_at": to_iso(transition_at),
        "recorded_at": to_iso(_as_naive_utc(values.get("recorded_at"))),
        "effective_recorded_at": to_iso(recorded_at),
        "received_at": to_iso(_as_naive_utc(values.get("received_at"))),
        "observation_trusted": bool(observation_trusted),
        "age_seconds": None if age_seconds is None else int(age_seconds),
        "age_label": _age_label(age_seconds),
        "energy_kwh": energy_kwh,
        "est_cost": est_cost,
        "energy_label": energy_label,
        "energy_recorded_at": to_iso(energy_recorded_at),
        "energy_age_seconds": (
            None if energy_age_seconds is None else int(energy_age_seconds)
        ),
        "energy_age_label": _age_label(energy_age_seconds),
        "energy_reset_detected": energy_reset,
        "display_values": display_values,
        "available_live_fields": available_live_fields,
        "live_measurements_available": bool(available_live_fields),
        "freshness_seconds": telemetry_freshness_seconds(),
        "initializing_grace_seconds": initializing_grace_seconds(),
        "electricity_rate_php_kwh": rate,
    }


def build_all_socket_telemetry(outlets):
    """Return ``{device_uid: telemetry map}`` for a collection of outlets."""

    if not outlets:
        return {}
    outlet_ids = [outlet.id for outlet in outlets]
    readings = energy_service.get_latest_all_sockets(outlet_ids)
    energy_readings = energy_service.get_latest_cumulative_energy(outlet_ids)
    now = utcnow()
    result = {}
    for outlet in outlets:
        socket_readings = readings.get(outlet.id, {})
        socket_energy = energy_readings.get(outlet.id, {})
        result[outlet.device_uid] = {
            "socket_count": outlet.effective_socket_count,
            "freshness_seconds": telemetry_freshness_seconds(),
            "initializing_grace_seconds": initializing_grace_seconds(),
            "electricity_rate_php_kwh": electricity_rate(),
            "sockets": {
                str(socket_number): build_socket_telemetry(
                    outlet,
                    socket_number,
                    socket_readings.get(socket_number),
                    now=now,
                    energy_reading=socket_energy.get(socket_number),
                )
                for socket_number in range(1, outlet.effective_socket_count + 1)
            },
        }
    return result


__all__ = [
    "TELEMETRY_STATES",
    "LIVE_MEASUREMENT_FIELDS",
    "build_all_socket_telemetry",
    "build_socket_telemetry",
    "electricity_rate",
    "initializing_grace_seconds",
    "telemetry_freshness_seconds",
]
