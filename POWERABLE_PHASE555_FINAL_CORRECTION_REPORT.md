# PowerAble Phase 5.5.5 Final Correction Report

**Date:** 2026-11-28  
**Git HEAD:** `b88c8186bd114ba3b71ca14e6fc964b8348f3cb1` (unchanged)  
**Status:** complete; all work remains uncommitted and unpushed  
**Alembic head:** `d4e5f6a7b8c9` (unchanged; no new migration required)  
**Scope:** targeted post-audit corrections to active-power derivation, effective-time ordering, unknown relay-state handling, and consistency checks.

---

## 1. Objective and preserved invariants

This pass corrects specific issues found after the final hardening pass without changing the Flask/MQTT architecture or any user-verified physical behavior.

Preserved throughout:

- Flask web application, Flask-SQLAlchemy, Flask-Migrate, and the standalone MQTT worker model.
- `create_app()` creates **no** MQTT client; only `scripts/mqtt_worker.py` is an MQTT client.
- MQTT/firmware compatibility flags remain **disabled by default**.
- No remote MQTT command dispatch was enabled; no command-topic subscription was added.
- Neither ESP32 firmware was modified.
- No commands, users, devices, identities, telemetry rows, audit rows, or simulator records were deleted or rewritten.
- The known simulator record (`energy_readings` ID 1, outlet 1, socket 1, `230.5 V`, `0.52 A`, `115.06 W`, `0.125 kWh`, observed `2026-11-27T11:53:47.949302Z`) was not filtered, hardcoded, or invented.
- Local and production databases were not migrated, reset, or opened for writes.
- Nothing was deployed to Render; no credential, certificate, `.env`, or database file was exposed or exported.
- No commit or push was made.

---

## 2. Corrections applied

### 2.1 Active-power derivation

**Finding:** `power_factor or 1.0` silently treated a missing power factor as unity, and active power was derived before all fields were validated. Explicit `0.0` PF and explicit valid `power_watts` needed unambiguous handling across HTTP and MQTT.

**Correction:**

- `energy_service.calculate_power(voltage, current, power_factor)` now requires all three inputs and returns `None` if any is missing.
- An explicit valid `power_watts` value is always preserved, including `0.0`.
- Derivation occurs only when `power_watts` is absent **and** voltage, current, and power factor are all present.
- An explicit `power_factor` of `0.0` is valid and produces `power_watts = 0.0`; it is never replaced by `1.0`.
- Every supplied numeric field is range/type checked **before** derivation; the derived result is range checked as well.
- HTTP and MQTT both ingest through `energy_service.ingest_telemetry()`, so they apply the same rule.

### 2.2 Effective-time ordering

**Finding:** Raw `recorded_at` ordering allowed an accepted slightly-future device clock to suppress a later correctly timestamped observation, and equal timestamps could make replay behavior ambiguous.

**Correction:**

- Added `energy_service.effective_observation_time()` returning `min(recorded_at, received_at)` after normalization to naive UTC.
- Added `_effective_timestamp_sql()` and used it for `get_latest_readings()` and `get_latest_cumulative_energy()`.
- `ingest_telemetry()` compares the candidate's effective instant with the current newest effective instant.
- An exact recorded-timestamp match is treated as a replay/tie and returns the existing newest row.
- A retained future-skewed MQTT telemetry replay is no longer reported as applied; `mqtt_service` compares the stored row id before and after ingestion.
- Original observations remain unchanged in `EnergyReading.recorded_at`; `received_at` remains independent receive evidence.
- `MqttInboundMessage.observed_at` retains the original MQTT observation for audit.

Applies consistently to ingestion, latest readings, latest cumulative energy, HTTP telemetry, MQTT telemetry, relay anchors, availability/network/hardware ordering, and deterministic tie-breaks.

### 2.3 Future skew and current ON-cycle protection

**Finding:** Accepted clock skew was audit evidence only, but operational paths still needed to prove that delayed or replayed measurements cannot bypass current ON-cycle protection.

**Correction:**

- `mqtt_service._effective_observation()` caps accepted observations at broker receive time.
- Reception time is substituted only for authenticated live messages (or a genuine LWT); it never promotes retained online/state/telemetry replays.
- Relay transition anchors and network/hardware evidence use the capped operational timestamp.
- A delayed sample whose observation predates the current relay ON transition is never `ONLINE`; its live electrical values remain hidden.
- Backend expiry and PUBACK semantics were left unchanged: PUBACK is delivery evidence only, and backend expiry is not claimed to prove physical non-actuation of already delivered commands.

### 2.4 Unknown relay state

**Finding:** A fresh numeric sample, recent transition, or no-reading condition could still produce `INITIALIZING`, `AWAITING_DATA`, or `ONLINE` when the relay state was unknown or ambiguous.

**Correction:**

- `telemetry_service._resolve_state()` now rejects any relay state other than explicit `on` before the no-reading, freshness, and ON-cycle branches.
- `off` remains `STANDBY`.
- Unknown/ambiguous relay state is always `UNAVAILABLE`, regardless of reading age or transition age.
- Only a confirmed `on` state can reach `INITIALIZING`, `AWAITING_DATA`, or `ONLINE`.
- The same decision object is used by server-rendered pages, dashboard snapshot, SSE, HTTP polling, `/api/monitoring/latest`, `/api/monitoring/readings`, and the browser's `deriveTelemetryView()`.
- The browser derivation also preserves a server-side `UNAVAILABLE` decision and never promotes it to live on a later energy poll.

### 2.5 Cost, empty payloads, and provenance consistency

**Finding:** A configured zero electricity rate suppressed cost display, empty telemetry payloads could be treated as successful, and energy-only rows could be misread as live electrical measurements.

**Correction:**

- `telemetry_service.electricity_rate()` returns `0.0` for a valid zero rate and for an invalid/non-positive configuration value.
- `est_cost` is calculated whenever cumulative energy exists, so a zero rate yields `0.0` rather than `null`.
- Browser cost fallback no longer requires `electricityRate > 0`; it accepts any finite configured rate, including `0`.
- `POST /api/device/telemetry` rejects an absent or all-null measurement payload with HTTP 400 and `error: "invalid_request"`.
- `energy_service.ingest_telemetry()` applies the same all-null rejection to direct service callers.
- Empty MQTT telemetry is rejected before ingestion by schema validation; invalid values are rejected before derivation.
- Energy-only telemetry remains ingestible, but `available_live_fields` and `live_measurements_available` make the absence of live electrical measurements explicit. Voltage, current, active power, frequency, and power factor remain hidden; cumulative energy remains visible.
- Legacy telemetry without an original observation is untrusted and conservative (`STALE`) rather than promoted to current live evidence.
- Historical cumulative energy is selected independently from the newest valid cumulative row and remains visible when a newer partial row lacks `energy_kwh`.

---

## 3. Data model and migration

No schema change was required. The Alembic head remains **`d4e5f6a7b8c9`**.

Existing columns already carry the required evidence:

| Table | Column | Use after correction |
| --- | --- | --- |
| `energy_readings` | `recorded_at` | Original device observation, preserved for audit |
| `energy_readings` | `received_at` | Independent receive time and effective-order cap |
| `energy_readings` | `observation_trusted` | Whether an original observation was supplied |
| `energy_readings` | `energy_reset_detected` | Explicit cumulative meter-reset marker |
| `mqtt_inbound_messages` | `observed_at` | Original MQTT observation retained in redacted audit |

The disposable migration check verified `base → d4e5f6a7b8c9 → base`, head `d4e5f6a7b8c9`, and `schema_parity=ok`. The local database was not migrated or modified.

---

## 4. Known limitation

Current ON-cycle identity is inferred from two timestamps: the relay transition anchor and the authenticated observation time. The firmware does not currently send a monotonic relay-cycle identifier, so a device reboot, clock reset, or unusual clock correction can leave cycle identity ambiguous. In those cases the backend stays conservative (`INITIALIZING`, `STALE`, or `UNAVAILABLE`) instead of claiming live values.

A future firmware enhancement could add an explicit relay-cycle ID (for example `relay_cycle_id`) to state and telemetry messages. No firmware change was made in this pass.

---

## 5. Verification evidence

| Check | Result |
| --- | --- |
| Focused correction regressions (`tests/test_phase555_final_correction.py`) | `36 passed` |
| Existing Phase 5.5.5 + MQTT + dashboard regressions | `142 passed`, 16 pre-existing warnings |
| Full test suite | `335 passed`, 16 pre-existing warnings |
| `python -m compileall -q app scripts tests` | clean |
| `git diff --check` | no whitespace errors; only LF→CRLF working-copy advisories |
| Disposable DB migration check | `upgraded_to=d4e5f6a7b8c9`, `schema_parity=ok`, `downgraded_to=base` |
| Git HEAD | `b88c8186bd114ba3b71ca14e6fc964b8348f3cb1` |

Warnings are pre-existing Flask-SQLAlchemy `get_engine()` and Python 3.14 SQLite datetime-adapter deprecations.

Focused regressions cover:

- missing, zero, explicit, and invalid power factors;
- explicit valid `power_watts` preservation and validation-before-derivation;
- future observation followed by a later correct observation;
- delayed correct observation acceptance;
- exact observation replay rejection;
- cross-transport HTTP→MQTT and MQTT→HTTP ordering;
- retained telemetry replay rejection and audit preservation;
- future relay transition anchoring;
- future network/hardware evidence capping;
- delayed pre-transition sample not becoming current-cycle live;
- unknown relay state across backend, SSR, snapshot, SSE, polling, and browser derivation markers;
- zero-rate cost backend and browser fallback;
- empty HTTP and MQTT telemetry rejection;
- energy-only telemetry metadata;
- missing provenance and historical cumulative energy;
- unchanged migration head and provenance columns.

Not verified in this pass: physical relay actuation, live EMQX behavior, firmware changes, Render deployment, and production database state.

---

## 6. Deliverables

- `POWERABLE_PHASE555_FINAL_CORRECTION_REPORT.md` — this report.
- `POWERABLE_PHASE555_FINAL_API_CONTRACT_V2.md` — corrected API contract; supersedes V1 where it differs.
- `POWERABLE_PHASE555_FINAL_CORRECTION.zip` — clean source archive containing application code, migrations, scripts, tests, docs, and the two new deliverables.

The ZIP excludes local databases, certificates, `.env`, bytecode, caches, unrelated reports, old archives, malformed PowerShell artifacts, `.junie/`, and all untracked junk paths.
