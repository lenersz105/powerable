"""Energy service — telemetry ingestion and reading aggregation.

Responsibilities:
- Validate and store energy readings from authenticated ESP32 hardware.
- Derive active power only from voltage, current, and an explicit power factor.
- Prepare time-windowed aggregates for the monitoring charts.

Rule: never generate fake electrical measurements. Only process
data received from real, authenticated hardware.
"""

import math
from datetime import datetime, timedelta

from sqlalchemy import case, func
from sqlalchemy.orm import aliased

from app.extensions import db
from app.models import DeviceEvent, EnergyReading
from app.utils import utcnow


# A decrease smaller than this is treated as float noise, not a meter reset.
ENERGY_RESET_TOLERANCE_KWH = 0.001


class EnergyError(Exception):
    """A safe, user-presentable energy service failure."""

    def __init__(self, message, status=400, code="energy_error"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def parse_observation_time(value, max_future_seconds=60, received_at=None):
    """Parse an ISO-8601 hardware observation time into naive UTC.

    Device clocks are not trusted. A missing value means the server receive
    time must be used; an implausibly future value is rejected so it cannot
    block legitimate later reports. The reference clock is the single receive
    time supplied by the caller when available, so boundary tests and request
    handling use the same instant. This is the HTTP counterpart of the MQTT
    ``observed_at`` gate.
    """

    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise EnergyError("Observation timestamp is invalid.", code="invalid_timestamp")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise EnergyError("Observation timestamp is not ISO 8601.", code="invalid_timestamp")
    if parsed.tzinfo is not None:
        offset = parsed.utcoffset()
        if offset is None:
            raise EnergyError("Observation timestamp has no UTC offset.", code="invalid_timestamp")
        parsed = (parsed - offset).replace(tzinfo=None)
    try:
        tolerance = int(max_future_seconds)
    except (TypeError, ValueError):
        tolerance = 60
    reference = received_at or utcnow()
    if parsed > reference + timedelta(seconds=tolerance):
        raise EnergyError("Observation timestamp is too far in the future.", status=400, code="future_timestamp")
    return parsed


def _as_naive_utc(value):
    """Normalize datetime/ISO inputs to naive UTC for safe comparison."""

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


def effective_observation_time(recorded_at, received_at=None):
    """Return the conservative instant used for ordering and freshness.

    The original device observation is preserved for audit. When a device clock
    is slightly ahead, the independent receive time caps the observation so it
    cannot extend freshness or suppress a later, correctly timestamped report.
    A delayed observation is always older than its receive time, so using the
    minimum never promotes delayed or replayed evidence.
    """

    observed = _as_naive_utc(recorded_at)
    received = _as_naive_utc(received_at)
    if observed is None:
        return received
    if received is None:
        return observed
    return min(observed, received)


def _effective_timestamp_sql():
    """SQL expression matching ``effective_observation_time`` for ORM rows."""

    return case(
        (EnergyReading.received_at.is_(None), EnergyReading.recorded_at),
        (
            EnergyReading.recorded_at <= EnergyReading.received_at,
            EnergyReading.recorded_at,
        ),
        else_=EnergyReading.received_at,
    )


def calculate_power(voltage, current, power_factor):
    """Calculate active power: P = V x I x PF.

    ``power_factor`` is required. A missing power factor must leave active power
    null; it must never silently become unity. An explicitly reported zero power
    factor is valid and produces zero active power.
    """

    if voltage is None or current is None or power_factor is None:
        return None
    return round(voltage * current * power_factor, 2)


def ingest_telemetry(
    outlet_id,
    socket_number,
    data,
    recorded_at=None,
    received_at=None,
    observation_trusted=None,
):
    """Ingest a telemetry reading from authenticated ESP32 hardware.

    Args:
        outlet_id: The SmartOutlet ID.
        socket_number: 1, 2, or 3.
        data: Dict with optional keys: voltage, current, power_watts,
            energy_kwh, frequency, power_factor.
        recorded_at: Original hardware-observed timestamp, when supplied.
        received_at: Server receive time. Stored separately so accepted clock
            skew cannot extend freshness or move a relay transition forward.
        observation_trusted: True only when the device supplied an original
            observation timestamp. Callers for legacy timestamp-less traffic
            must pass False explicitly.

    Returns:
        The created EnergyReading instance, or the existing newest reading
        when the conservative ordering instant is not newer. Original
        observation timestamps remain stored for audit.

    Raises:
        EnergyError: If validation fails.
    """
    if socket_number not in (1, 2, 3):
        raise EnergyError("socket_number must be 1, 2, or 3.", status=400, code="invalid_socket")

    received_dt = _as_naive_utc(received_at)
    if received_at is not None and received_dt is None:
        raise EnergyError("Receive timestamp is invalid.", code="invalid_timestamp")
    if received_dt is None:
        received_dt = utcnow()

    supplied_recorded_at = recorded_at
    recorded_dt = _as_naive_utc(supplied_recorded_at)
    if supplied_recorded_at is not None and recorded_dt is None:
        raise EnergyError("Observation timestamp is invalid.", code="invalid_timestamp")
    if recorded_dt is None:
        recorded_dt = received_dt
    recorded_at = recorded_dt
    received_at = received_dt

    if observation_trusted is None:
        # Direct service callers that supply an explicit observation keep the
        # historical behavior. Routes and MQTT callers pass this explicitly.
        observation_trusted = supplied_recorded_at is not None and recorded_at != received_at

    # Extract and validate numeric fields. Missing values stay None; they are
    # never converted to zero or one.
    def _float_or_none(key):
        val = data.get(key)
        if val is None:
            return None
        if isinstance(val, bool):
            raise EnergyError(
                f"{key} must be a number.", status=400, code="invalid_value"
            )
        try:
            val = float(val)
        except (TypeError, ValueError):
            raise EnergyError(
                f"{key} must be a number.", status=400, code="invalid_value"
            )
        if not math.isfinite(val):
            raise EnergyError(
                f"{key} must be finite.", status=400, code="invalid_value"
            )
        return val

    voltage = _float_or_none("voltage")
    current = _float_or_none("current")
    power_watts = _float_or_none("power_watts")
    energy_kwh = _float_or_none("energy_kwh")
    frequency = _float_or_none("frequency")
    power_factor = _float_or_none("power_factor")

    if not any(
        value is not None
        for value in (
            voltage,
            current,
            power_watts,
            energy_kwh,
            frequency,
            power_factor,
        )
    ):
        raise EnergyError(
            "At least one measurement field is required.",
            status=400,
            code="invalid_request",
        )

    # Validate every supplied field before deriving anything. A missing power
    # factor must never silently become unity; an explicit zero is preserved.
    if voltage is not None and (voltage < 0 or voltage > 500):
        raise EnergyError("voltage is out of range (0-500V).", status=400, code="out_of_range")
    if current is not None and (current < 0 or current > 100):
        raise EnergyError("current is out of range (0-100A).", status=400, code="out_of_range")
    if energy_kwh is not None and energy_kwh < 0:
        raise EnergyError("energy_kwh must not be negative.", status=400, code="out_of_range")
    if frequency is not None and not 0 <= frequency <= 500:
        raise EnergyError("frequency is out of range.", status=400, code="out_of_range")
    if power_factor is not None and not 0 <= power_factor <= 1:
        raise EnergyError(
            "power_factor is out of range.", status=400, code="out_of_range"
        )
    if power_watts is not None and (power_watts < 0 or power_watts > 50000):
        raise EnergyError("power_watts is out of range.", status=400, code="out_of_range")

    if power_watts is None:
        power_watts = calculate_power(voltage, current, power_factor)
        if power_watts is not None and not 0 <= power_watts <= 50000:
            raise EnergyError("power_watts is out of range.", status=400, code="out_of_range")

    # Order on the conservative effective instant, not the raw observation.
    # A slightly future device clock is capped by receive time, so a later,
    # correctly timestamped observation can still become the newest row. The
    # original observation stays in ``recorded_at`` for audit. An exact recorded
    # timestamp match is a replay/tie and never advances the newest row.
    candidate_effective_at = effective_observation_time(recorded_at, received_at)
    newest = get_latest_readings(outlet_id, socket_number, limit=1)
    if newest:
        newest_effective_at = effective_observation_time(
            newest[0].recorded_at, newest[0].received_at
        )
        replay = db.session.scalar(
            db.select(EnergyReading)
            .filter_by(
                outlet_id=outlet_id,
                socket_number=socket_number,
                recorded_at=recorded_dt,
            )
            .limit(1)
        )
        if replay is not None or candidate_effective_at <= newest_effective_at:
            return newest[0]

    previous_energy = (
        get_latest_cumulative_energy([outlet_id])
        .get(outlet_id, {})
        .get(socket_number)
    )
    energy_reset = bool(
        energy_kwh is not None
        and previous_energy is not None
        and energy_kwh < previous_energy.energy_kwh - ENERGY_RESET_TOLERANCE_KWH
    )
    if energy_reset:
        db.session.add(
            DeviceEvent(
                outlet_id=outlet_id,
                event_type="meter_reset",
                description=(
                    f"Socket {socket_number} cumulative energy decreased from "
                    f"{previous_energy.energy_kwh:.3f} to {energy_kwh:.3f} kWh; "
                    "new cumulative baseline retained."
                ),
            )
        )

    reading = EnergyReading.create(
        outlet_id=outlet_id,
        socket_number=socket_number,
        voltage=voltage,
        current=current,
        power_watts=power_watts,
        energy_kwh=energy_kwh,
        frequency=frequency,
        power_factor=power_factor,
        recorded_at=recorded_at,
        received_at=received_at,
        observation_trusted=observation_trusted,
        energy_reset_detected=energy_reset,
    )

    db.session.commit()
    return reading


def get_latest_readings(outlet_id, socket_number=None, limit=1):
    """Get the most recent readings for an outlet.

    Args:
        outlet_id: The SmartOutlet ID.
        socket_number: Optional specific socket (1, 2, or 3).
        limit: Number of readings to return.

    Returns:
        List of EnergyReading instances.
    """
    stmt = db.select(EnergyReading).filter_by(outlet_id=outlet_id)
    if socket_number is not None:
        stmt = stmt.filter_by(socket_number=socket_number)
    stmt = stmt.order_by(
        _effective_timestamp_sql().desc(), EnergyReading.id.desc()
    ).limit(limit)
    return list(db.session.scalars(stmt))


def _latest_rows_by_socket(outlet_ids, energy_only=False):
    """Return one newest row per outlet/socket with deterministic tie-breaks.

    Ranking by ``(effective_observation_time, id)`` is supported by both
    SQLite and PostgreSQL. The effective time caps accepted clock skew with
    receive time; the id tie-break makes equal ordering instants deterministic.
    """

    if not outlet_ids:
        return {}
    ranked = (
        db.select(
            EnergyReading,
            func.row_number()
            .over(
                partition_by=(
                    EnergyReading.outlet_id,
                    EnergyReading.socket_number,
                ),
                order_by=(
                    _effective_timestamp_sql().desc(),
                    EnergyReading.id.desc(),
                ),
            )
            .label("reading_rank"),
        )
        .filter(EnergyReading.outlet_id.in_(outlet_ids))
    )
    if energy_only:
        ranked = ranked.filter(EnergyReading.energy_kwh.is_not(None))
    subquery = ranked.subquery("ranked_energy_readings")
    reading = aliased(EnergyReading, subquery)
    rows = db.session.scalars(
        db.select(reading).select_from(subquery).where(subquery.c.reading_rank == 1)
    ).all()
    return {
        outlet_id: {
            row.socket_number: row
            for row in rows
            if row.outlet_id == outlet_id
        }
        for outlet_id in outlet_ids
    }


def get_latest_cumulative_energy(outlet_ids):
    """Return the latest valid cumulative energy row per outlet/socket."""

    return _latest_rows_by_socket(outlet_ids, energy_only=True)


def get_latest_all_sockets(outlet_ids):
    """Get the latest reading for every socket of every outlet in a list.

    Exactly one row per (outlet_id, socket_number) is selected using the
    conservative effective timestamp and ``id`` so accepted clock skew cannot
    hide a later observation and equal ordering instants cannot select an
    arbitrary duplicate row.

    Args:
        outlet_ids: List of SmartOutlet IDs belonging to the current user.

    Returns:
        Dict mapping outlet_id -> {socket_number -> serialized reading dict}.
        Missing sockets return no entry (no reading yet).
    """

    rows = _latest_rows_by_socket(outlet_ids)
    return {
        outlet_id: {
            socket_number: serialize_reading(reading)
            for socket_number, reading in socket_rows.items()
        }
        for outlet_id, socket_rows in rows.items()
    }


def get_readings_for_chart(outlet_id, socket_number, hours=24, interval_minutes=5):
    """Get aggregated readings for a chart.

    Args:
        outlet_id: The SmartOutlet ID.
        socket_number: 1, 2, or 3.
        hours: Number of hours to look back.
        interval_minutes: Aggregation interval.

    Returns:
        List of dicts with timestamp and averaged values.
    """
    from datetime import timedelta

    now = utcnow()
    start = now - timedelta(hours=hours)

    readings = (
        db.session.scalars(
            db.select(EnergyReading)
            .filter_by(outlet_id=outlet_id, socket_number=socket_number)
            .filter(EnergyReading.recorded_at >= start)
            .order_by(EnergyReading.recorded_at)
        )
    ).all()

    if not readings:
        return []

    # Simple aggregation: group by interval and average
    results = []
    current_interval = []
    interval_start = start.replace(minute=(start.minute // interval_minutes) * interval_minutes, second=0, microsecond=0)

    for r in readings:
        while interval_start < r.recorded_at - timedelta(minutes=interval_minutes):
            if current_interval:
                results.append(_aggregate_interval(interval_start, current_interval))
            current_interval = []
            interval_start += timedelta(minutes=interval_minutes)
        current_interval.append(r)

    # Add the last interval
    if current_interval:
        results.append(_aggregate_interval(interval_start, current_interval))

    return results


def _aggregate_interval(start, readings):
    """Average a list of readings into a single data point."""
    def _avg(values):
        non_none = [v for v in values if v is not None]
        if not non_none:
            return None
        return round(sum(non_none) / len(non_none), 2)

    energy_values = [r.energy_kwh for r in readings if r.energy_kwh is not None]
    return {
        "timestamp": start.isoformat(),
        "voltage": _avg(r.voltage for r in readings),
        "current": _avg(r.current for r in readings),
        "power_watts": _avg(r.power_watts for r in readings),
        "energy_kwh": energy_values[-1] if energy_values else None,
        "frequency": _avg(r.frequency for r in readings),
        "power_factor": _avg(r.power_factor for r in readings),
    }


def summarize_readings(outlet_id, start, end):
    """Aggregate readings for a time window.

    Returns a dict with min, max, avg for voltage, current, and power.
    """
    readings = (
        db.session.scalars(
            db.select(EnergyReading)
            .filter_by(outlet_id=outlet_id)
            .filter(
                EnergyReading.recorded_at >= start,
                EnergyReading.recorded_at <= end,
            )
        )
    ).all()

    if not readings:
        return {
            "count": 0,
            "voltage": None,
            "current": None,
            "power_watts": None,
            "energy_kwh": None,
        }

    def _stats(field):
        values = [getattr(r, field) for r in readings if getattr(r, field) is not None]
        if not values:
            return None
        return {
            "min": round(min(values), 2),
            "max": round(max(values), 2),
            "avg": round(sum(values) / len(values), 2),
        }

    energy_values = [r.energy_kwh for r in readings if r.energy_kwh is not None]
    return {
        "count": len(readings),
        "voltage": _stats("voltage"),
        "current": _stats("current"),
        "power_watts": _stats("power_watts"),
        "energy_kwh": energy_values[-1] if energy_values else None,
    }


def serialize_reading(reading):
    """Return a non-secret dict for JSON responses."""
    return {
        "outlet_id": reading.outlet_id,
        "socket_number": reading.socket_number,
        "voltage": reading.voltage,
        "current": reading.current,
        "power_watts": reading.power_watts,
        "energy_kwh": reading.energy_kwh,
        "frequency": reading.frequency,
        "power_factor": reading.power_factor,
        "recorded_at": reading.recorded_at.isoformat() if reading.recorded_at else None,
        "effective_recorded_at": (
            effective_observation_time(reading.recorded_at, reading.received_at).isoformat()
            if effective_observation_time(reading.recorded_at, reading.received_at)
            else None
        ),
        "received_at": reading.received_at.isoformat() if reading.received_at else None,
        "observation_trusted": bool(reading.observation_trusted),
        "energy_reset_detected": bool(reading.energy_reset_detected),
    }
