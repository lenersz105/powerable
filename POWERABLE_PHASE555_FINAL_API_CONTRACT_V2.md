# PowerAble Phase 5.5.5 API Contract V2

**Date:** 2026-11-28  
**Applies to:** uncommitted working tree at HEAD `b88c8186bd114ba3b71ca14e6fc964b8348f3cb1`  
**Alembic head:** `d4e5f6a7b8c9` (unchanged)  
**Supersedes:** `POWERABLE_PHASE555_FINAL_API_CONTRACT.md` where the two differ.

This contract documents the targeted corrections to active-power derivation, effective-time ordering, unknown relay-state handling, and consistency checks. Unchanged endpoint ownership, authentication, command lifecycle, and metadata behavior from V1 remain in force.

---

## 1. Conventions

- All timestamps are ISO 8601. Stored values are naive UTC; JSON responses use `Z`.
- Browser endpoints require an authenticated Flask session and CSRF protection.
- Device endpoints require the `X-Device-Key` header and never rely on browser cookies.
- Ownership is enforced server-side. Unknown devices and other users' devices return `404`.
- No MQTT username, MQTT secret, device secret, or broker credential is sent to the browser.
- Missing telemetry values stay `null`; they are never replaced with fabricated zeros.
- Cumulative energy is never summed, derived from current, or substituted from another socket.
- `effective_observation_time(recorded_at, received_at)` is `min(recorded_at, received_at)` for ordering and freshness. The original observation is retained for audit.

---

## 2. Device telemetry ingestion

### `POST /api/device/telemetry`

Authenticated with `X-Device-Key`.

#### Request

| Field | Type | Required | Notes |
| --- | --- | --- | --- |
| `device_id` | string | yes | Must match the registered/key-bound device |
| `socket_number` | integer | yes | `1`, `2`, or `3` |
| `voltage` | number | no | `0–500 V` |
| `current` | number | no | `0–100 A` |
| `power_watts` | number | no | `0–50000 W`; explicit valid values are preserved |
| `energy_kwh` | number | no | Cumulative; must be non-negative |
| `frequency` | number | no | `0–500 Hz` |
| `power_factor` | number | no | `0–1`, including explicit `0.0` |
| `observed_at` | ISO 8601 string | no | Original device observation; `recorded_at` is accepted as a legacy alias |

At least one measurement field must be present and non-null. A missing body, an absent measurement field set, or an all-null payload is rejected with HTTP 400 and `error: "invalid_request"`.

#### Active-power rule

1. Validate every supplied field first, including `power_factor` range `0–1`.
2. If `power_watts` is present and valid, preserve it exactly, including `0.0`.
3. Only when `power_watts` is absent, derive `P = V × I × PF` using voltage, current, and an **explicit** power factor.
4. A missing power factor leaves `power_watts` as `null`; it is never treated as `1.0`.
5. `power_factor = 0.0` is valid and produces `power_watts = 0.0`.
6. The derived result is range checked before storage.
7. HTTP and MQTT apply the same rule through `energy_service.ingest_telemetry()`.

#### Timestamp and ordering rules

- `observed_at` may use `Z`, lowercase `z`, or an explicit UTC offset.
- A value more than `MQTT_OBSERVED_AT_MAX_SKEW_SECONDS` (default 60 s) ahead of the server receive instant is rejected with `future_timestamp`.
- Malformed or empty values are rejected with `invalid_timestamp`.
- Legacy requests without `observed_at` are accepted, but the stored row is `observation_trusted=false` and can only be shown as historical/`STALE` evidence.
- One server receive instant is used for validation, storage, and freshness capping.
- Newest-row selection uses `min(recorded_at, received_at)`, not raw `recorded_at`. A slightly future device clock cannot suppress a later correctly timestamped observation.
- An exact recorded-timestamp match is a replay/tie and returns the existing newest row; it does not overwrite it.
- Delayed observations may be accepted if their effective instant is newer, but they never bypass the current ON-cycle relay anchor.

#### Response `reading`

```json
{
  "outlet_id": 1,
  "socket_number": 1,
  "voltage": 230.5,
  "current": 0.52,
  "power_watts": 115.06,
  "energy_kwh": 0.125,
  "frequency": 50.0,
  "power_factor": 0.96,
  "recorded_at": "2026-11-27T11:53:47.949302Z",
  "effective_recorded_at": "2026-11-27T11:53:47.949302Z",
  "received_at": "2026-11-27T11:53:48.100000Z",
  "observation_trusted": true,
  "energy_reset_detected": false
}
```

Errors use the standard `{ok:false,error,message}` envelope with codes such as `invalid_timestamp`, `future_timestamp`, `invalid_socket`, `invalid_request`, `invalid_value`, and `out_of_range`.

---

## 3. Canonical telemetry view

All dashboard surfaces use `telemetry_service.build_socket_telemetry()`. The same object is embedded in `/api/devices`, `/api/devices/<id>`, `/api/monitoring/latest`, `/api/monitoring/readings`, `/api/dashboard/snapshot`, SSE, and the initial server-rendered page.

| Field | Meaning |
| --- | --- |
| `socket_number` | Socket `1`, `2`, or `3` |
| `state` | `STANDBY`, `INITIALIZING`, `ONLINE`, `STALE`, `UNAVAILABLE`, or `AWAITING_DATA` |
| `state_label` / `title` | Human-readable explanation; never implies unproven hardware state |
| `is_live` / `is_historical` | Whether live electrical values may be displayed |
| `relay_state` | Stored relay state; anything other than explicit `on` is never promoted |
| `relay_transition_at` | Current ON-cycle anchor |
| `recorded_at` | Original device observation |
| `effective_recorded_at` | `min(recorded_at, received_at)`; used for freshness and ordering |
| `received_at` | Independent server receive time |
| `observation_trusted` | `true` only when the device supplied an original observation |
| `age_seconds` / `age_label` | Age from the effective timestamp |
| `energy_kwh` | Latest valid cumulative value for this socket |
| `est_cost` | `energy_kwh × ELECTRICITY_RATE_PHP_KWH`; a zero rate yields `0.0` |
| `energy_label` | `Live cumulative`, `Historical cumulative`, `Meter reset — new cumulative baseline`, or `No verified cumulative reading` |
| `energy_recorded_at` | Observation time of the cumulative row |
| `energy_age_seconds` / `energy_age_label` | Age of the cumulative evidence |
| `energy_reset_detected` | Explicit meter-reset marker |
| `display_values` | Values visible only when `state == "ONLINE"`; cumulative energy is retained as historical evidence |
| `available_live_fields` | Names of live electrical fields present on the displayed row |
| `live_measurements_available` | `true` when at least one live electrical field is present |
| `freshness_seconds` / `initializing_grace_seconds` / `electricity_rate_php_kwh` | Active policy values |

### State decision rules (V2 order)

1. Unregistered, offline, or stale hardware evidence → `UNAVAILABLE`.
2. Relay explicitly `off` → `STANDBY`.
3. Relay state anything other than explicit `on`, including unknown/ambiguous → `UNAVAILABLE`.
4. No reading and a recent ON transition → `INITIALIZING`; otherwise → `AWAITING_DATA`.
5. `observation_trusted=false` → `STALE`.
6. No transition anchor, or observation before the anchor → `INITIALIZING` within grace, otherwise `STALE`.
7. Effective age beyond freshness → `STALE`.
8. Otherwise → `ONLINE`.

Rules 4 and 8 are reachable only after an explicit confirmed `on` state. A genuine fresh numeric zero remains visible as `0.00`; only missing or non-current values are hidden.

### Energy-only telemetry

- `energy_kwh` is retained and displayed as `Historical cumulative` unless it belongs to the live row and the socket is `ONLINE`.
- `available_live_fields` is empty and `live_measurements_available` is `false` when only cumulative energy was reported.
- Voltage, current, active power, frequency, and power factor remain hidden instead of being inferred from energy.

### Cost

- A valid configured rate of `0.0` produces `est_cost = 0.0`.
- An invalid or non-positive configuration value is normalized to `0.0`.
- Browser fallback also accepts any finite configured rate, including `0`.

---

## 4. Owner-scoped read APIs

### `GET /api/devices`

Returns `devices[]`, each containing the serialized outlet plus a `telemetry` map, and top-level `generated_at`, `revision`, freshness/grace settings, and electricity rate.

### `GET /api/devices/<device_id>`

Returns one owner-scoped device with the same additive `telemetry` map and revision metadata. Non-owned/unknown devices return `404`.

### `GET /api/monitoring/latest`

Returns:

```json
{
  "ok": true,
  "outlets": {
    "PA-ESP32-...": {
      "sockets": {"1": {"voltage": 230.5, "telemetry": {}}},
      "telemetry": {},
      "socket_count": 3
    }
  },
  "electricity_rate_php_kwh": 14.0,
  "telemetry_freshness_seconds": 45,
  "telemetry_initializing_grace_seconds": 15
}
```

The raw `sockets` map is retained for compatibility. The additive `telemetry` map is authoritative for dashboard availability decisions.

### `GET /api/monitoring/readings`

Query parameters: `device_id` (required), `socket_number` (default `1`), `hours` (default `24`), `interval` (default `5`).

Returns `chart`, a compatibility `latest` reading, and the authoritative `telemetry` object.

### `GET /api/dashboard/snapshot`

Returns the owner-scoped snapshot used by the JSON polling fallback and SSE stream. Includes devices, `latest_commands`, command history, telemetry, revision metadata, and policy values.

### `GET /api/dashboard/events?once=1`

Server-sent event stream authenticated by the session cookie. `once=1` emits one `snapshot` event and closes. No device credential is included.

---

## 5. Relay command contract

Unchanged from V1:

- `POST /api/device/<device_id>/relay` and `POST /api/dashboard/bulk-relay` queue commands.
- `GET /api/device/commands?device_id=...` returns deliverable pending commands.
- `POST /api/device/commands/<command_id>/ack` requires exact hardware completion evidence.
- `GET` paths never mutate command rows; expired commands are filtered from delivery.
- `expires_at` is immutable.
- PUBACK is delivery evidence only and never completes a command.
- Retained ACK messages cannot complete a command.
- Completion requires exactly one reported socket state matching the command socket and desired state.
- `display_status` is one of `pending`, `delivered`, `confirmed`, `failed`, `expired`, `offline`.

Backend expiry is not claimed to prove physical non-actuation of a command already delivered to a broker or device; broker/firmware-side enforcement was not changed or verified.

---

## 6. MQTT inbound contract

Supported inbound topics:

- `powerable/devices/<device_id>/telemetry`
- `powerable/devices/<device_id>/state`
- `powerable/devices/<device_id>/availability`
- `powerable/devices/<device_id>/ack`

There is no backend subscription to `powerable/devices/<device_id>/command`.

### Payload baseline

```json
{
  "schema_version": 1,
  "message_id": "...",
  "device_id": "PA-ESP32-...",
  "mqtt_username": "powerable_outlet_001",
  "observed_at": "2026-11-28T12:00:00Z"
}
```

- Topic device ID, payload device ID, MQTT username, outlet mapping, and per-device identity must agree.
- Per-device client-ID/secret and ACL enforcement remain delegated to EMQX identity configuration.
- `observed_at` uses the same skew gate as HTTP. The original value is retained in `MqttInboundMessage.observed_at`.
- Operational freshness, relay anchors, and network/hardware ordering use `min(observed_at, received_at)`. Accepted clock skew cannot extend them.
- Reception time is substituted only for authenticated live messages or a genuine LWT; it never promotes a retained online/state/telemetry replay.
- Retained ACK is refused. Other retained messages require an original `observed_at`, except a genuine LWT offline message.
- Empty telemetry is rejected. Telemetry without `observed_at` is accepted for compatibility but is not trusted for the current ON cycle.
- A retained or exact-duplicate telemetry observation that is not newer is recorded as `telemetry_not_newer`; it cannot become the newest reading.
- Relay reports use newer-data-wins ordering and only move the transition anchor on a real change or when establishing a missing legacy anchor.
- Repeated unchanged relay reports refresh the observation timestamp without moving the ON-cycle transition anchor.

### Command publication

- Published only by the MQTT worker when all global and per-device gates are enabled.
- QoS 1, retained `False`, bounded by `MessageExpiryInterval`.
- PUBACK is stored as delivery evidence only.
- Guarded claims honor retry and lease windows; an expired command is not marked published or acknowledged.

All MQTT/firmware compatibility flags remain disabled by default.

---

## 7. Known cycle-identity limitation

Current ON-cycle identity is inferred from the relay transition timestamp and the authenticated observation timestamp. Firmware does not currently send a monotonic relay-cycle identifier. Reboots, clock resets, or clock corrections can therefore leave cycle identity ambiguous; the backend stays conservative (`INITIALIZING`, `STALE`, or `UNAVAILABLE`) rather than claiming live values.

A future firmware enhancement could add an explicit `relay_cycle_id` to state and telemetry messages. No firmware change was made in this contract.

---

## 8. Metadata contract

- Outlet name is authoritative in the database (`display_name`). Heartbeat `name` / `device_name` is ignored for renaming.
- `Device IP` is the stored `outlet.ip_address`. The server/QR base URL is shown separately as `Server address`; it is never presented as a SmartOutlet IP.
- Uptime is reported as `Not reported by device`; the backend does not invent an uptime from heartbeats.
- The dashboard checks `/api/monitoring/latest` every 5 seconds. Firmware normally publishes a PZEM-004T sample about every 15 seconds while a socket is ON. These are different cadences and are described separately.
- The UI does not claim simulated data are absent and does not invent values when a sensor field is missing.

---

## 9. Compatibility summary

- Existing HTTP clients without `observed_at` continue to ingest; their observations are marked untrusted and shown as historical.
- Existing raw telemetry fields in monitoring APIs remain for compatibility; additive provenance fields are authoritative.
- Explicit valid `power_watts` is preserved; missing power factor no longer implies unity.
- Energy-only payloads remain ingestible but no longer imply live electrical measurements.
- A zero electricity rate is a valid configuration and produces zero cost.
- No response includes a device secret, MQTT secret, or broker credential.
- No remote MQTT dispatch is enabled by this contract.
- No firmware change is required by this backend contract.
- No new migration is required; the Alembic head remains `d4e5f6a7b8c9`.
