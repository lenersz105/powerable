# PowerAble MQTT Relay Control Bug-Fix Report

**Phase:** 5.5.6 correction (post-`0e3bd69`)
**Date:** 2026-12-05
**Status:** fixes implemented and verified locally only. **Nothing committed, pushed, deployed, migrated, or enabled in production.**

---

## 1. Executive summary

Production relay control failed in three connected ways:

1. the workerless publisher called `client.wait_for_publish(...)`, but Paho's `Client` has no such method;
2. every failed publish left the command row `status="pending"` with `mqtt_dispatch_status="failed"`;
3. the dashboard rendered that combination as `FAILED`, while the relay service's duplicate guard correctly treated the same row as still pending.

The result was the reported state: all three sockets displayed `FAILED`, and clicking ON returned `"A command for this socket is already pending. Wait for it to complete."`

The fix uses the real `MQTTMessageInfo` returned by `publish()`, validates the broker PUBACK (including MQTT 5 negative reason codes), and treats a missing `on_publish()` callback record as **unconfirmed** rather than success. A command whose delivery is not provably confirmed is **not** superseded or connectivity-cancelled: it stays `pending` and HTTP-pollable with its original `command_id` until its TTL expires or a terminal hardware ACK arrives. This is deliberate. A PUBACK timeout does not prove the broker never delivered the command, and the firmware contract deduplicates only by `command_id`, not by cross-command ordering, so silently replacing an older ON with a newer OFF could let the older command execute later. Broker-acknowledged rows and hardware-ACK authority are unchanged.

No database migration is required. No firmware source change is required if
the deployed boards already emit the documented completion ACK; otherwise they
must be updated to match it. No topic/identity/webhook validation was weakened.

---

## 2. Root causes

### 2.1 Invalid Paho API call (primary outage cause)

`app/services/mqtt_publisher.py` called:

```python
client.wait_for_publish(mid, timeout=publish_timeout)
```

In Paho MQTT 2.2.0:

- `paho.mqtt.client.Client` has **no** `wait_for_publish` method (`hasattr(Client, "wait_for_publish") is False`);
- `client.publish()` returns an `MQTTMessageInfo`;
- `MQTTMessageInfo.wait_for_publish(timeout=...)` is the bounded wait;
- `MQTTMessageInfo.is_published()` is the reliable success/timeout check;
- Paho raises `RuntimeError` from `wait_for_publish()` when `info.rc` indicates a local publish failure.

Every direct publish therefore raised `AttributeError: 'Client' object has no attribute 'wait_for_publish'`, was logged as:

```text
Workerless MQTT publish failed; HTTP fallback remains: 'Client' object has no attribute 'wait_for_publish'
```

and `mark_publish_failure()` recorded `mqtt_dispatch_status="failed"`.

### 2.2 PUBACK reason codes were not checked

Fake clients in tests exposed `wait_for_publish`, so the invalid call was hidden. Even a corrected wait must not trust `is_published()` alone: Paho calls `on_publish()` with the MQTT 5 reason code **before** marking the message published, and marks the message published even for a negative PUBACK. A negative reason code (`Not authorized`, `Quota exceeded`, etc.) is a transport failure and must keep HTTPS fallback active. Missing callback evidence is also not proof of a broker PUBACK, so it is reported as `broker_puback_unconfirmed` (see Â§4.1) rather than inferred as success.

### 2.3 Dashboard and duplicate guard disagreed

- `dashboard_service.command_display_status()` returned `"failed"` whenever
  `mqtt_dispatch_status == "failed"` and there was no broker PUBACK.
- `relay_service.issue_relay_command()` blocks on any row with `status == "pending"`.

Both read the same row, but one said terminal and the other said still pending. The browser showed `FAILED`; the API refused the retry.

### 2.4 An uncertain-delivery row must not be replaced or cancelled

`issue_relay_command()` originally had no path to abandon a `pending` + `failed`-dispatch row, and `fail_pending_command_for_connectivity()` treated a `mqtt_published_at` timestamp as delivery evidence. That looked like a bug to "fix" by superseding or cancelling the row â€” but doing so is unsafe.

A publish that timed out waiting for a PUBACK, or whose PUBACK evidence was lost, may still have reached the broker and the device. The firmware contract deduplicates only by `command_id`; it does **not** guarantee that commands with different IDs are ordered. If an older ON were superseded by a newer OFF, the delayed ON could still execute after the OFF. The conservative rule is therefore: **a command whose delivery is uncertain is never superseded and never cancelled for connectivity.** It remains `pending` and HTTP-pollable until its TTL expires or a terminal hardware ACK arrives. Command-ID deduplication alone is not sufficient cross-command ordering protection.

### 2.5 Tenant-prefixed inbound topic

EMQX Cloud Serverless exposed the rule-engine `topic` as:

```text
$tenants/t619e1a3/powerable/devices/PA-ESP32-C83104D8CBB0/availability
```

The backend's strict parser correctly expected:

```text
powerable/devices/PA-ESP32-C83104D8CBB0/availability
```

and rejected the prefixed form with `mqtt_reason: invalid_topic`. This is a broker-side projection problem, not an application validation bug, and was **not** fixed by loosening the parser. The rule SQL must strip the namespace.

`mqtt_reason: invalid_payload` is a separate payload-schema rejection and is not caused by the tenant prefix; see Â§7.

---

## 3. Files modified

| File | Change |
| --- | --- |
| `app/services/mqtt_publisher.py` | Real `MQTTMessageInfo` wait, PUBACK reason-code capture, `broker_puback_unconfirmed` for missing callback evidence, bounded outcome, clean failure handling. |
| `app/services/mqtt_service.py` | Thread `pending_publish_infos` through `publish_command()` / `dispatch_pending_commands()`; static `MqttProcessResult.detail` for validation diagnostics. |
| `app/routes/api.py` | Sanitized webhook diagnostics: `mqtt_detail` and, for `invalid_payload` only, value-free `payload_field_types`. |
| `app/services/relay_service.py` | Outlet-scoped issuance lock; uncertain-delivery rows are neither superseded nor connectivity-cancelled. |
| `app/services/dashboard_service.py` | Failed transport no longer displays as terminal `failed`. |
| `tests/test_mqtt_direct_publish.py` | Paho-accurate fake client plus new regression tests. |
| `tests/test_mqtt_service.py` | Strict tenant-prefix rejection test. |
| `tests/test_mqtt_webhook.py` | `invalid_payload` diagnostic redaction test. |
| `POWERABLE_EMQX_WEBHOOK_INTEGRATION_REPORT.md` | Exact tenant-prefix rule SQL and diagnosis. |
| `POWERABLE_MQTT_RELAY_CONTROL_FIX_REPORT.md` | This report. |

---

## 4. Code changes

### 4.1 `app/services/mqtt_publisher.py`

**Callback outcome capture.** `_DirectCallbacks` now stores `(success, reason)` per `mid` in a lock-protected map from `on_publish()`. Paho invokes `on_publish()` before `MQTTMessageInfo._set_as_published()`, so the reason code is visible when the waiter returns.

**Bounded PUBACK helper.**

```python
def _wait_for_broker_puback(info, callbacks, mid, timeout):
    if info is None:
        return False, "broker_puback_unconfirmed"

    rc = getattr(info, "rc", None)
    if rc is not None and not _DirectCallbacks._is_success(rc):
        return False, f"broker_publish_rejected:{rc}"

    try:
        info.wait_for_publish(timeout=timeout)   # MQTTMessageInfo, not Client
    except ValueError:
        return False, "broker_publish_queue_full"
    except RuntimeError:
        return False, "broker_publish_failed"
    except Exception:
        return False, "broker_publish_failed"

    if not info.is_published():
        return False, "broker_puback_timeout"

    result = callbacks.publish_result(mid)
    if result is None:
        # Missing on_publish() evidence is NOT success.
        return False, "broker_puback_unconfirmed"
    success, reason = result
    if not success:
        return False, reason or "broker_puback_rejected"
    return True, None
```

**Publisher flow.** `publish_one_direct_command()` now:

- passes a `pending_publish_infos` map to dispatch;
- waits on the actual `MQTTMessageInfo` for each `mid`;
- treats local `rc` failure, timeout, missing callback evidence (`broker_puback_unconfirmed`), and negative PUBACK as failures;
- calls `record_broker_puback(success=False, reason=...)` for failures and keeps the row `pending`;
- calls `record_broker_puback(success=True)` only when the PUBACK is confirmed;
- never touches relay state or command completion;
- still uses QoS 1, `retain=False`, MQTT 5 message expiry, verified TLS, and a unique client ID;
- always disconnects and stops the loop in `finally`.

### 4.2 `app/services/mqtt_service.py`

`publish_command()` accepts an optional `pending_publish_infos` map and stores the real `MQTTMessageInfo` object by `mid` alongside the existing `pending_publishes[mid] = command_id`. `dispatch_pending_commands()` forwards the map. The worker call site is unchanged because the new argument defaults to `None`.

`MqttProcessResult` gained an optional `detail` field carrying **static** validation text (for example `"status must be 'online' or 'offline'."`). It never carries payload values.

### 4.3 `app/services/relay_service.py`

**Outlet-scoped issuance lock.** `_lock_outlet_for_command()` issues `SELECT ... FOR UPDATE` on the outlet row before the duplicate-pending check. On PostgreSQL two concurrent requests can no longer both pass the check for the same socket. SQLite ignores `FOR UPDATE`; its write serialization plus the existing pending-row check remain the guard there.

**No supersede of uncertain delivery.** A deliberately omitted supersede step would have replaced a `pending` / `mqtt_dispatch_status="failed"` / `mqtt_broker_acked_at IS NULL` row with a new command. That is unsafe because a PUBACK timeout or lost callback evidence does not prove the command was never delivered, and the firmware contract has no cross-command ordering guarantee. Such a row is therefore retained and blocks a new command for that socket until it expires or reaches a terminal hardware ACK.

**Connectivity cancellation.** `fail_pending_command_for_connectivity()` now refuses to cancel **any** row whose `mqtt_published_at` or `mqtt_broker_acked_at` is set. An attempted-but-unconfirmed publish is not proof of non-delivery, so the row survives connectivity cleanup and remains eligible for HTTPS polling or a late broker PUBACK until TTL expiry.

### 4.4 `app/services/dashboard_service.py`

`command_display_status()` no longer maps `mqtt_dispatch_status == "failed"` to terminal `failed`. A failed transport attempt that is still HTTPS-pollable is reported as `pending` (or `offline` when the device is offline). Only a terminal `command.status == "failed"` (or cancellation/expiry) renders as failed. This makes the UI agree with the duplicate guard and the reload path.

### 4.5 `app/routes/api.py` â€” `invalid_payload` diagnostics

The webhook log now includes `mqtt_detail` (bounded static validation text from `MqttProcessResult.detail`) for every outcome. For `invalid_payload` only it also includes `payload_field_types`: sorted payload key names and Python type names (`str`, `int`, `dict`, â€¦). Values are never logged, keys are length-bounded and restricted to alphanumeric/`_.-`, at most 32 keys, and the existing secret/credential redaction still applies. This lets operators tell a missing or renamed `status` from a wrong value type **without** relaxing the availability schema.

---

## 5. Resulting behavior matrix

| Situation | DB row | Display | New command allowed? | HTTPS fallback? |
| --- | --- | --- | --- | --- |
| Publish + PUBACK confirmed | `pending`, `published`, broker-acked | `published` | No (wait for hardware) | No (broker has it) |
| Publish failed / timeout / negative PUBACK / unconfirmed | `pending`, `failed`, no broker ack | `pending` | No, until TTL expiry or terminal ACK | Yes |
| Hardware ACK | `acknowledged` / `completed` | matching | Yes (not pending) | No |
| Expired | `expired` | `expired` | Yes | No |
| Broker-acked, not hardware-acked | `pending`, `published`, broker-acked | `published`/`acknowledged` | No until TTL | No |

PUBACK remains transport evidence only. Only a valid hardware ACK completes a command. An uncertain-delivery row deliberately blocks a new command for the same socket until its TTL expires (or a terminal hardware ACK arrives) so an older command cannot execute after a newer one.

---

## 6. Regression tests

`tests/test_mqtt_direct_publish.py` now uses a fake client that:

- **has no** `wait_for_publish` method, matching real Paho `Client`;
- returns a real `paho.mqtt.client.MQTTMessageInfo`;
- invokes `on_publish()` before `_set_as_published()`, matching Paho ordering;
- can simulate success, timeout, negative PUBACK, and local publish `rc` failure.

New/updated coverage:

- success waits on `MQTTMessageInfo`, asserts `is_published()`, QoS 1, retain false, expiry, unique client ID, cleanup;
- PUBACK timeout leaves `mqtt_dispatch_status="failed"`, no broker ack, row `pending` and HTTP-pollable;
- published flag set but **no `on_publish()` callback evidence** is treated as unconfirmed (`broker_puback_unconfirmed`) and keeps HTTPS fallback;
- MQTT 5 negative PUBACK is marked published by Paho but treated as transport failure;
- local publish queue rejection keeps HTTP fallback;
- a failed/unconfirmed dispatch row stays `pending`, blocks a new command until TTL expiry, refuses connectivity cancellation, and is released only at expiry;
- broker-acknowledged pending row still blocks a new command (`duplicate_command`);
- expired pending row does not block a new command;
- tenant-prefixed topic is still rejected as `invalid_topic`;
- `invalid_payload` webhook diagnostics log static detail and payload key/type names but never payload values or credentials.

Targeted results:

```text
py -m pytest tests/test_mqtt_direct_publish.py -q
23 passed

py -m pytest tests/test_mqtt_service.py tests/test_mqtt_direct_publish.py \
  tests/test_mqtt_webhook.py tests/test_mqtt_phase2.py -q
85 passed
```

Full suite (final run after all corrections):

```text
py -m pytest -q
380 passed, 16 warnings in 528.33s (0:08:48)
```

The 16 warnings are pre-existing Flask-Migrate/Flask-SQLAlchemy and SQLite datetime deprecations from the isolated migration test. No local PostgreSQL restoration was performed and no production database was contacted.

Static checks:

```text
py -m compileall -q app tests      # OK
git diff --check                   # no whitespace errors; LF/CRLF notices only
```

No test connects to a broker or performs a real MQTT publish.

---

## 7. EMQX changes required (broker-side, not yet applied)

### 7.1 Tenant-prefix topic projection

In the EMQX Cloud Console, open **Data Integration â†’ Rules**, select rule **`powerable_webhook_inbound`**, open the SQL editor, and replace the `SELECT` list with:

```sql
SELECT
  regex_replace(topic, '^[$]tenants/[^/]+/', '') AS topic,
  payload,
  username,
  clientid,
  qos,
  flags.retain AS retain,
  timestamp
FROM
  "powerable/devices/+/availability",
  "powerable/devices/+/state",
  "powerable/devices/+/telemetry",
  "powerable/devices/+/ack"
```

`[$]` is a character class for a literal `$`, avoiding backslash-escaping differences. `regex_replace` returns the topic unchanged when the prefix is absent, so the same SQL is safe for non-tenant deployments.

If the console rejects `regex_replace` for this deployment, use the single-tenant equivalent (this tenant only):

```sql
rm_prefix(topic, '$tenants/t619e1a3/') AS topic
```

Do **not** accept `$tenants/...` in the backend parser. Stripping belongs in the broker rule; application validation stays strict.

**Confirm the function is accepted on the actual Serverless deployment.** The SQL editor validates the statement when saved; if `regex_replace` is not available the save fails and you must switch to `rm_prefix`. After saving, use the rule's SQL test (or publish a real availability message) and confirm the projected `topic` contains no `$tenants/...` prefix before the HTTP action fires.

### 7.2 HTTP action body (unchanged)

```json
{
  "topic": "${topic}",
  "payload": ${payload},
  "username": "${username}",
  "clientid": "${clientid}",
  "qos": ${qos},
  "retain": ${retain},
  "timestamp": ${timestamp}
}
```

Header: `X-PowerAble-Webhook-Secret: <MQTT_WEBHOOK_SECRET>`; URL `https://powerable.onrender.com/api/mqtt/webhook`; TLS verification enabled; secret never placed in SQL or URL.

### 7.3 Diagnosing the two reported rejections

- `mqtt_reason: invalid_topic` with `$tenants/...` â†’ apply Â§7.1. The sanitized webhook log already prints the exact `topic`.
- `mqtt_reason: invalid_payload` â†’ the envelope `payload` parsed but failed schema validation. After this fix the log also includes:
  - `mqtt_detail`: static validation text, e.g. `status must be 'online' or 'offline'.`;
  - `payload_field_types`: payload key names mapped to type names, e.g. `{"status": "str", "nested": "dict"}` (no values).

  Use these to distinguish the exact mismatch:
  - a missing/renamed required key (the key is absent from `payload_field_types`);
  - a wrong type (`"status": "int"` instead of `str`);
  - a non-object payload (`{"<payload>": "<type>"}`);
  - an unsupported `status` value (key present as `str` but `mqtt_detail` still rejects it).

  Fix the producer (broker rule payload, firmware, or legacy test message) or the topic projection. **Do not** relax the availability schema. The schema still requires a JSON object with `status` in `("online", "offline")` and optional `boot_id`/`reason`/`hardware_status`/`network_mode`/`connection_type` (schema version 1).

The actual production `invalid_payload` payload shape remains unconfirmed until these new diagnostics appear in production logs; no live broker or production database was accessed. Common causes remain a non-object payload, missing required keys, wrong value types, or a legacy test message. It is independent of the tenant prefix.

No ACL, identity mapping, or webhook authentication may be weakened to make either error disappear.

---

## 8. HTTPS fallback verification

Verified through tests and code paths:

- `GET /api/device/commands?device_id=PA-ESP32-C83104D8CBB0` returns only commands where `_command_is_poll_actionable()` is true: not expired, outlet scoped, and no `mqtt_broker_acked_at`.
- A failed/timed-out/negative-PUBACK/unconfirmed direct publish leaves the row `pending` with the original `command_id`, so the next poll can deliver it.
- Expiry is enforced before delivery; an expired command is not returned and is terminalized on the dispatch/ACK paths.
- Once a broker PUBACK is confirmed, the same command is not also handed to HTTP polling.
- An uncertain-delivery row blocks a **new** command for the same socket until TTL expiry, so an older command cannot race a newer one. This is intentional (see Â§2.4).
- If both MQTT and HTTP could conceivably deliver, the ESP32 must deduplicate by `command_id`; the wire contract already requires this, and the backend ACK path rejects duplicate/terminal ACKs.
- ACK handling still requires the exact command ID, socket, desired/reported state, expiry, and broker-authenticated identity.

No hardware ACK was fabricated and no firmware was modified.

---

## 9. Deployment instructions (after approval only)

Nothing below has been executed. These are the exact commands to run **after** explicit approval.

### 9.1 Review the working tree

```powershell
git status --short
git diff --stat
git diff
```

Confirm only the intended source/test/report files are staged-to-be-changed. The worktree contains unrelated untracked artifacts (old reports, zips, scratch files); they must **not** be added.

### 9.2 Stage only the intended files

```powershell
git add app/routes/api.py `
        app/services/dashboard_service.py `
        app/services/mqtt_publisher.py `
        app/services/mqtt_service.py `
        app/services/relay_service.py `
        tests/test_mqtt_direct_publish.py `
        tests/test_mqtt_service.py `
        tests/test_mqtt_webhook.py `
        POWERABLE_EMQX_WEBHOOK_INTEGRATION_REPORT.md `
        POWERABLE_MQTT_RELAY_CONTROL_FIX_REPORT.md
```

Verify the staged set before committing:

```powershell
git diff --cached --stat
git status --short
```

### 9.3 Commit and push

```powershell
git commit -m "Fix MQTT relay publish confirmation and ordering safety"
git push origin main
```

### 9.4 Render and EMQX (after the push)

1. **No migration.** Reuse the existing `RelayCommand` dispatch/ACK columns. Do not run `flask db upgrade`.
2. **Render environment** (only if enabling workerless direct publish):
   ```text
   MQTT_DIRECT_PUBLISH_ENABLED=1
   MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS=5
   MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS=5
   ```
   Keep the standalone worker disabled; worker and direct publisher are mutually exclusive, and per-device `active_dispatch_enabled` remains an explicit opt-in.
3. **Deploy** the Render web service (auto-deploy on push, or manual deploy of the new commit).
4. **EMQX:** apply the Â§7.1 rule SQL and confirm the Â§7.2 HTTP action body/header.

### 9.5 Verify with one supervised command

- dashboard shows `pending` â†’ `published` â†’ `acknowledged`/`completed` only on a real hardware ACK;
- logs show no `wait_for_publish` warning and no `broker_puback_unconfirmed` on a successful publish;
- a forced publish failure still leaves the command pollable over HTTPS with the same `command_id`;
- a new command for the same socket is blocked until that row expires or a terminal ACK arrives (expected, not a bug);
- the webhook log shows the unprefixed `powerable/devices/...` topic and, for any `invalid_payload`, the new `mqtt_detail`/`payload_field_types` fields with no values.

### 9.6 Rollback

Set `MQTT_DIRECT_PUBLISH_ENABLED=0`; commands remain on HTTP polling. Code rollback needs no data cleanup: there are no superseded rows and no schema change, and any pending row simply follows normal TTL expiry or ACK. Revert the commit if needed:

```powershell
git revert --no-edit <commit-sha>
git push origin main
```

---

## 10. Safety guarantees preserved

- No relay state is changed from a publish result or PUBACK.
- Only valid hardware ACK evidence completes a command.
- Retained ACKs, duplicate message IDs, and terminal commands remain rejected.
- Worker and direct publisher remain mutually exclusive.
- The inbound webhook still cannot enable outbound dispatch.
- Exact topic, device-ID, username/identity, payload, expiry, and webhook-secret validation remain strict.
- TLS verification, QoS 1, `retain=False`, schema version 1, and unique client IDs are unchanged.
- No account, pairing, ownership, energy, telemetry, or registration behavior changed.
- No DB migration, DB reset, history deletion, credential change, identity regeneration, firmware edit, or production enablement occurred.

---

## 11. Approval requested

The fixes are present in the working tree but **not committed, pushed, or deployed**. Approval is requested to:

1. commit the eight source/test files and two reports listed in Â§9.2;
2. apply the EMQX rule projection in Â§7.1;
3. deploy the web service (no migration);
4. perform one supervised hardware ON/OFF verification.

Until that approval, production behavior is unchanged except for whatever already-running code exists at the deployed commit.

---

## 12. Addendum: ACK completion and dashboard event delivery

### 12.1 Confirmed root causes

Two independent code defects made a genuine `status=completed` hardware ACK leave
the command `pending` while the broker PUBACK had already set
`mqtt_broker_acked_at` (dashboard `PUBLISHED`):

1. **Worker-mode ACKs were always rejected as `commands_disabled`.**
   `process_webhook_envelope()` forces `MQTT_COMMANDS_ENABLED=False` in its
   copied settings so the webhook cannot publish. `acknowledgement_configured()`
   then required `MQTT_COMMANDS_ENABLED` or `MQTT_DIRECT_PUBLISH_ENABLED`. On a
   deployment using the standalone worker (`MQTT_COMMANDS_ENABLED=1`,
   `MQTT_DIRECT_PUBLISH_ENABLED=0`), the copied settings had neither flag, so
   `_apply_ack()` raised `commands_disabled` for every ACK. Direct-publish
   deployments were unaffected, which explains why the defect depended on the
   deployment's command mode.
2. **Device-clock skew rejected valid ACKs.**
   `_apply_ack()` compared the device-supplied `observed_at` with the
   server-side `command.created_at`/previous ACK and raised `stale_ack`; the ACK
   schema path also raised `future_observed_at`. A device without a synced RTC
   (or reporting local time as naive UTC) therefore had a valid completion ACK
   rejected. The module already documents that device clocks are not trusted.

The dashboard also polled the DB every 2 s inside the SSE route, so confirmation
could wait for the next poll after the ACK committed.

### 12.2 Corrections

| File | Correction |
| --- | --- |
| `app/services/mqtt_service.py` | Preserve ACK-completion authority in the webhook copy via `MQTT_ACK_COMPLETION_ENABLED` (derived from the real worker/direct mode before outbound flags are zeroed). ACKs still cannot enable publishing. |
| `app/services/mqtt_service.py` | ACK `observed_at` is clamped/ignored, not rejected: future skew is discarded and a timestamp before `created_at` falls back to the broker receive instant. Expiry and exact evidence checks remain authoritative. |
| `app/services/mqtt_service.py` | `record_broker_puback()` still filters `status == "pending"`, so a late PUBACK cannot overwrite `completed`; it now wakes dashboard streams. |
| `app/services/relay_service.py` | Command issuance, acknowledgement, completion, failure, expiry, and connectivity cancellation wake dashboard streams after commit. |
| `app/services/dashboard_events.py` (new) | Small process-wide condition/generation bus for SSE wakeups; no Flask or DB imports. |
| `app/routes/api.py` | SSE waits on the event bus, with a 1 s convergence fallback. Webhook logs `processing_ms` and notifies on applied messages. |
| `app/config.py` | `DASHBOARD_EVENT_POLL_SECONDS` fallback default is 1 s. |
| `app/static/js/dashboard.js` | Pending-ACK fallback poll is 1 s; SSE remains the primary path. |
| `tests/test_mqtt_ack_lifecycle.py` (new) | Worker-mode ACK, early ACK + late PUBACK, immediate ON→OFF lock release, past/future clock skew, duplicate ACK, wrong state, expired command, shadow-mode rejection, and event wake. |

### 12.3 Local measured latency (SQLite, fake broker, no network)

Measured with `py` on the development machine, 60 completed ACKs and 200 event
wakeups. These are **not** production PostgreSQL/EMQX numbers.

| Stage | p50 | p95 |
| --- | --- | --- |
| Webhook validate + dedupe + DB completion (`process_webhook_envelope`) | 21.79 ms | 50.09 ms |
| Dashboard event wake (`notify` → `wait_for_change`) | 0.001 ms | 0.002 ms |
| Owner snapshot build for the SSE payload | 15.23 ms | 32.82 ms |

### 12.4 Historical production click-to-confirmed estimate (not a measurement)

The earlier **250–500 ms** estimate combined the reported hardware execution
times (191 ms ON, 32 ms OFF), local SQLite/fake-broker timings, and an estimated
50–200 ms Render/EMQX HTTPS round trip. It was never a live end-to-end
measurement and is not evidence that production meets the one-second target.
The persistent connection and current dashboard changes below require a fresh
measurement against the deployed service and both boards.

### 12.5 Connection reuse decision (updated)

The workerless web path now lazily creates and reuses one TLS-verified MQTT 5
publisher connection per WSGI process. A process-local lock serializes command
dispatch and the bounded PUBACK wait; no Paho client or network thread is
created by `create_app()`. Each process gets a random client identity, Paho's
network loop handles reconnection, a PID check prevents use of an inherited
pre-fork socket, and a settings change closes the old connection. Shutdown
cleanup is registered with `atexit`. This remains workerless and does not share
a client across processes or require a paid Render worker.

### 12.6 Additional staging list for this addendum

```powershell
git add app/services/dashboard_events.py `
        app/services/mqtt_service.py `
        app/services/mqtt_publisher.py `
        app/services/relay_service.py `
        app/services/dashboard_service.py `
        app/routes/api.py `
        app/config.py `
        app/static/js/dashboard.js `
        tests/test_mqtt_ack_lifecycle.py `
        tests/test_mqtt_direct_publish.py `
        POWERABLE_MQTT_RELAY_CONTROL_FIX_REPORT.md `
        POWERABLE_MQTT_FIRMWARE_CONTRACT_UPDATED.md
```

No migration, database reset, firmware change, credential change, commit, push,
or deploy was performed.

### 12.7 Performance and ACK correction update

**Confirmed lifecycle cause and safeguards:** the webhook must disable outbound
command publication, but ACK authorization cannot depend on that same flag.
The webhook now derives a separate `MQTT_ACK_COMPLETION_ENABLED` value from the
real worker/direct-publisher mode before disabling outbound dispatch in its
request-local settings. Without that separation, a valid worker-mode completion
ACK was rejected as `commands_disabled`, leaving the command pending. The
existing timestamp correction keeps server expiry authoritative while falling
back to the broker receive time when a device clock is outside the command
window. A valid completion still requires the exact identity, command,
non-retained ACK, and exactly one matching socket/state report. PUBACK remains
transport evidence only; conditional database updates prevent a late PUBACK
from replacing a completed command.

The EMQX integration contract and rule SQL include
`powerable/devices/+/ack`. The repository documents the required rule; the
deployed EMQX console/rule was not remotely inspected in this task, so confirm
that the active rule/action includes this filter and uses the configured secret.

**Corrections in this working tree:**

- `app/services/mqtt_publisher.py`: per-process persistent TLS connection,
  serialized publishing, unique client IDs, bounded reconnect waits, and
  process-shutdown cleanup; PUBACK remains distinct from hardware completion.
- `app/services/mqtt_service.py`, `app/routes/api.py`, and
  `app/services/relay_service.py`: structured timings for publish, PUBACK,
  webhook ACK processing, database completion, server wakeup, and HTTP request.
- `app/services/dashboard_service.py` and `app/routes/api.py`: one ranked
  command-history query replaces per-outlet history queries; SSE performs
  telemetry calculation once per stream, then serves cached telemetry with
  relay-focused snapshots; 500 ms fallback converges across web processes.
- `app/static/js/dashboard.js`: SSE is the primary immediate update path,
  snapshot polling is fallback-only, click-to-response and click-to-confirmed
  timings are logged, and a timed-out command remains locally locked until
  terminal server evidence prevents a duplicate-command rejection.
- `tests/test_mqtt_direct_publish.py` and
  `tests/test_mqtt_ack_lifecycle.py`: persistent reuse/reconnect, concurrent
  calls, early ACK/late PUBACK, duplicate ACK, strict state matching, and
  rapid ON-to-OFF coverage.

**Verification and measured performance:** the complete local suite passed:
`397 passed` in `187.29 s`, with 16 existing deprecation warnings. The focused
SSE/dashboard tests passed `45 passed`; the focused ACK/publisher tests passed
`40 passed`. Existing local SQLite/fake-broker measurements in §12.3 are
21.79 ms p50 / 50.09 ms p95 for webhook validation through DB completion,
0.001 ms p50 / 0.002 ms p95 for event-bus wakeup, and 15.23 ms p50 / 32.82 ms
p95 for the former snapshot implementation. The user-provided 191 ms ON and
32 ms OFF figures are hardware execution measurements, not measurements of the
new end-to-end path. No live EMQX, Render/PostgreSQL, browser, or physical relay
round trip was run; therefore sub-second production performance is not yet
verified. Structured `powerable_latency` events expose the relevant stages for
that deployment measurement.

**Render and firmware:** no new Render environment variable or paid worker is
required. The existing direct-publish deployment still needs its current
`MQTT_ENABLED`, `MQTT_COMMANDS_ENABLED`, `MQTT_DIRECT_PUBLISH_ENABLED`,
`MQTT_APPLY_INBOUND_ENABLED`, and `MQTT_FIRMWARE_COMPATIBLE` gates enabled,
plus broker credentials and `MQTT_WEBHOOK_ENABLED=1` with
`MQTT_WEBHOOK_SECRET` matching the EMQX action header. `DASHBOARD_EVENT_POLL_SECONDS`
defaults to `0.5`; set it explicitly only if Render already overrides it.
No firmware code was changed. A board needs no change if it publishes a
non-retained ACK to the ACK topic with the same `command_id`,
`status="completed"`, and exactly one matching `reported_states` entry; if it
only reports `acknowledged` or omits/mismatches that evidence, firmware must be
updated to the documented contract. No database reset, deployment, or migration
was performed.
