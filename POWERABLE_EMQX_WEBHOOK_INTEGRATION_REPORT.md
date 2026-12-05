# PowerAble EMQX HTTP Webhook Integration Report

## 1. Summary

This change adds a secure EMQX HTTP webhook to the existing Flask backend so inbound MQTT monitoring can run on Render's free web service without a paid always-on worker. The endpoint is a thin authenticated adapter: it validates the HTTP envelope, takes the publisher username from trusted broker metadata, and delegates all message parsing, authorisation, deduplication, audit recording, retained-message safety, and service application to the existing `mqtt_service.process_inbound_message()` pipeline.

The webhook is independent of `MQTT_ENABLED`. It is disabled by default and requires both `MQTT_WEBHOOK_ENABLED=1` and a configured `MQTT_WEBHOOK_SECRET`. Inbound processing is enabled only in a per-request settings copy; outbound MQTT command dispatch remains forced off. All four original MQTT feature flags remain disabled by default.

The dashboard changes fix the two reported UI issues without changing data, APIs, MQTT validation, migration history, or the dark-blue visual identity:

- outlet cards now use an auto-fitting responsive grid instead of fixed four-up tracks, so one or two outlets no longer leave large empty columns;
- network status labels now expire with the heartbeat that established them. Raw `network_mode` is preserved as provenance, but stale devices display `Offline`, not `Online`.

No production database was accessed, no PostgreSQL restoration was performed, no migration revision IDs were changed, and no commit, push, or deployment was performed.

---

## 2. Modified files

### Backend and configuration

- `app/config.py`
  - Added `MQTT_WEBHOOK_ENABLED` and `MQTT_WEBHOOK_SECRET` to MQTT settings and Flask config.
  - Fail-closed validation: enabling the webhook without a non-empty secret raises `MqttConfigError`.
  - Redacted diagnostics report only `mqtt_webhook_enabled` and `mqtt_webhook_secret_set`; never the secret value.
  - Testing config forces the webhook off with an empty secret.

- `.env.example`
  - Added documented, commented placeholder variables and local secret-generation guidance. No real secret was added.

- `app/security.py`
  - Exempted `api.mqtt_webhook` from browser CSRF. The endpoint is authenticated by `X-PowerAble-Webhook-Secret` instead.

- `app/routes/api.py`
  - Added `POST /api/mqtt/webhook`.
  - Enforces enabled flag, secret presence, constant-time secret comparison, request-size limit, JSON object body, and safe error responses.
  - Maps `MqttProcessResult` to a small JSON response and never returns payload contents or secret material.

- `app/services/mqtt_service.py`
  - Added `process_webhook_envelope()` as the thin adapter over the existing pipeline.
  - Broker `username` is injected as an MQTT v5-style User Property so a payload-supplied `mqtt_username` cannot override it.
  - Accepts retained metadata from `retain`, `retained`, or `flags.retain`, rejects conflicting values, and validates `qos` and transport `timestamp`.
  - Forces inbound application on in a copied settings mapping while forcing `MQTT_COMMANDS_ENABLED`, `MQTT_FIRMWARE_COMPATIBLE`, and retained commands off.
  - Added `configure_device_mqtt_identity()` for idempotent, inbound-only identity mapping.

- `app/cli.py`
  - Added `configure-mqtt-identity` with required `--device-id` and `--mqtt-username`, plus confirmation/`--yes`.
  - Never creates an outlet, changes ownership, or enables active command dispatch.

### Dashboard and assets

- `app/models/smart_outlet.py`
  - `network_mode_label` now returns `Offline` when a stored `online` mode is no longer fresh.

- `app/static/js/dashboard.js`
  - Local expiry logic also expires `network_mode` / `network_mode_label`, preventing a stale label from being written back before the next server refresh.

- `app/static/css/dashboard.css`
  - `.monitor-grid` now uses `repeat(auto-fit, minmax(min(100%, 20rem), 1fr))`; fixed two/four-column overrides were removed.

### Tests

- `tests/test_mqtt_webhook.py` — new webhook and CLI identity tests.
- `tests/test_mqtt_config.py` — webhook config defaults, fail-closed secret validation, and redaction assertions.
- `tests/test_dashboard_sync.py` — stale network label assertions and static asset regressions.

---

## 3. Webhook contract

### Endpoint

```text
POST https://<your-render-service>.onrender.com/api/mqtt/webhook
Content-Type: application/json
X-PowerAble-Webhook-Secret: <same value as MQTT_WEBHOOK_SECRET>
```

The secret is compared with `hmac.compare_digest`. Missing, wrong, or misconfigured secrets are rejected. Secrets are never logged or echoed.

### Envelope fields

| Field | Required | Type | Notes |
| --- | --- | --- | --- |
| `topic` | yes | string | Must match one of the four supported exact topic patterns. |
| `payload` | yes | JSON object or JSON text | Delegated to the existing bounded MQTT payload parser. A payload-supplied `mqtt_username` is ignored for authorisation. |
| `username` | yes | string | Broker-authenticated publisher username. `"undefined"`/empty values are rejected. |
| `clientid` | no | string | Accepted for completeness; not used for identity. |
| `timestamp` | no | number or string | Validated only as transport metadata. Never promoted to observation time. |
| `qos` | no | integer `0`, `1`, or `2` | Defaults to `0`. |
| `retain` / `retained` / `flags.retain` | no | boolean | Conflicting values are rejected. Retained safety gates remain authoritative. |

Supported topics only:

```text
powerable/devices/+/availability
powerable/devices/+/state
powerable/devices/+/telemetry
powerable/devices/+/ack
```

### Response

Successful validation returns HTTP 200:

```json
{
  "ok": true,
  "status": "validated",
  "accepted": true,
  "applied": true,
  "duplicate": false,
  "reason": null,
  "message_type": "state",
  "device_id": "PA-ESP32-C83104D8CBB0",
  "record_id": 123
}
```

Duplicates also return HTTP 200 with `status: "duplicate"` and `duplicate: true`, so broker retries do not create duplicate side effects.

Failure mapping:

| Condition | HTTP |
| --- | --- |
| Webhook disabled | 404 |
| Secret not configured on the server | 503 |
| Missing or wrong secret | 401 |
| Body too large | 413 |
| Malformed or non-object JSON | 400 |
| Invalid envelope field | 400 |
| Unsupported topic or unauthorised device | 400 |
| Rejected message payload | 400 |
| Application failure | 503 |

---

## 4. EMQX rule and HTTP action

Field names below are verified against current EMQX documentation: `clientid`, `username`, `payload`, `topic`, `qos`, `flags.retain`, and `timestamp` (milliseconds) are rule-engine fields for MQTT messages. Multiple comma-separated topic filters in `FROM` are supported.

References:

- <https://docs.emqx.com/en/emqx/latest/develop/data-integration/rule-sql-events-and-fields.html>
- <https://docs.emqx.com/en/emqx/latest/develop/data-integration/rule-sql-syntax.html>
- <https://docs.emqx.com/en/emqx/latest/develop/data-integration/data-bridge-webhook.html>
- <https://docs.emqx.com/en/cloud/latest/data_integration/http_server.html>

### Rule SQL

Create an EMQX rule named, for example, `powerable_webhook_inbound` with:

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

The `+` wildcard matches exactly one level, so `powerable/devices/PA-ESP32-.../command` is not selected. The backend repeats the topic/type check before any database write.

The `regex_replace` projection is required on EMQX Cloud Serverless deployments that expose the internal tenant namespace in the rule-engine `topic` field, for example `$tenants/t619e1a3/powerable/devices/PA-ESP32-C83104D8CBB0/availability`. The backend deliberately still rejects the prefixed form with `invalid_topic`; stripping belongs in the broker rule, not in application validation. `[$]` is a character class for a literal `$`, which avoids backslash-escaping differences between EMQX SQL and the regular expression engine. `regex_replace` returns the original topic unchanged when the prefix is absent, so this SQL is safe for non-tenant deployments too.

If your Serverless console cannot use `regex_replace`, the equivalent for this one tenant is:

```sql
rm_prefix(topic, '$tenants/t619e1a3/') AS topic
```

Do not add a backend rule that ignores `$tenants/...`; that would weaken exact topic validation and permit a mismatched publisher.

### Applying the projection in the console

1. Open **Data Integration → Rules**, select `powerable_webhook_inbound`, and open the SQL editor.
2. Replace the `SELECT` list with the SQL above and save. The editor validates the statement on save; if it rejects `regex_replace` on your Serverless deployment, use the `rm_prefix` form for this tenant.
3. Use the rule's SQL test (or publish one real availability message) and confirm the projected `topic` has **no** `$tenants/...` prefix before the HTTP action fires.
4. Confirm the webhook log shows `mqtt_reason` other than `invalid_topic` and the `topic` value starts with `powerable/devices/`.

### Webhook rejection diagnosis

- `mqtt_reason: invalid_topic` with a `$tenants/<id>/...` topic means the rule projection above is missing. The sanitized webhook log includes the exact `topic` field, so no guessing is needed.
- `mqtt_reason: invalid_payload` means the envelope's `payload` parsed as JSON but failed schema validation. The sanitized log includes `message_type`, `envelope_field_types`, `body_length`, and now `mqtt_detail` (static validation text) plus, for `invalid_payload` only, `payload_field_types` (payload key names → type names, never values). Use these to distinguish a missing/renamed key, a wrong type, a non-object payload, or an unsupported `status` value. Typical causes are a non-object payload, missing required keys, wrong value types, or a legacy/test message that does not match the firmware contract. It is not caused by the `$tenants` prefix; fix the topic projection and payload schema separately. Do not relax the backend schema.
- `mqtt_reason: unknown_identity` means the broker `username` is not mapped to the topic's `device_id` in `MqttDeviceIdentity`. Namespace stripping must not change the username.
- If the HTTP action body uses `"payload": ${payload}` and the published payload is not valid JSON, the whole envelope becomes malformed (`invalid_request`). The firmware contract requires a JSON object payload.

### HTTP Server connector

- URL: `https://<your-render-service>.onrender.com`
- Content-Type: `application/json`
- Add header: `X-PowerAble-Webhook-Secret: <MQTT_WEBHOOK_SECRET value>`
- TLS verification: enabled
- Use the public HTTPS Render URL. Do not send the secret in the URL or SQL rule.

### HTTP action

- Type: `HTTP Server`
- Method: `POST`
- URL path: `/api/mqtt/webhook`
- Body:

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

`${payload}` is intentionally unquoted: EMQX substitutes the selected payload field as JSON when the published payload is a JSON object. The backend also accepts JSON text in `payload` for firmware or EMQX versions that preserve it as a string.

### EMQX ACL requirement

The broker remains the first authorisation layer. Each device user must be allowed to publish only to:

```text
powerable/devices/<its-own-device-id>/availability
powerable/devices/<its-own-device-id>/state
powerable/devices/<its-own-device-id>/telemetry
powerable/devices/<its-own-device-id>/ack
```

The backend still requires a registered, enabled `MqttDeviceIdentity` whose `device_id` exactly matches the topic device ID. A broker/user mismatch is rejected even if the webhook secret is valid.

---

## 5. Render environment variables

Set these in the Render web service dashboard:

```text
MQTT_WEBHOOK_ENABLED=1
MQTT_WEBHOOK_SECRET=<generated secret>
```

Keep the original MQTT worker flags disabled unless you deliberately run the separate worker:

```text
MQTT_ENABLED=0
MQTT_COMMANDS_ENABLED=0
MQTT_APPLY_INBOUND_ENABLED=0
MQTT_FIRMWARE_COMPATIBLE=0
```

Do **not** set `MQTT_BACKEND_PASSWORD` for the webhook path. The webhook does not create an MQTT client and does not need broker credentials.

Generate the secret locally:

```powershell
py -c "import secrets; print(secrets.token_urlsafe(48))"
```

Paste that value into both Render (`MQTT_WEBHOOK_SECRET`) and the EMQX HTTP connector header `X-PowerAble-Webhook-Secret`. Never put it in `.env`, git, the rule SQL, screenshots, or the report. Rotate it if it is ever exposed.

---

## 6. Production MQTT identity

The identity mapping must exist before the webhook will accept messages from a device. The secure, idempotent CLI command is:

```powershell
py -m flask --app run.py configure-mqtt-identity --device-id PA-ESP32-C83104D8CBB0 --mqtt-username powerable_outlet_001
```

The command prompts for confirmation. Use `--yes` only in deliberate automation.

Behaviour:

- requires the outlet to already exist and be registered;
- creates the mapping on first run and confirms it on later runs with the same arguments;
- sets `enabled = True`;
- always sets `active_dispatch_enabled = False`;
- refuses conflicting device/username mappings instead of silently reassigning them;
- never creates an outlet, changes ownership, enables command dispatch, or modifies firmware.

This assistant did **not** run the command against production. Run it only against the database you intend to change.

---

## 7. Tests performed

Targeted tests:

```text
py -m pytest tests/test_mqtt_webhook.py tests/test_mqtt_config.py tests/test_dashboard_sync.py -q
37 passed in 8.44s
```

Full suite:

```text
py -m pytest -q
347 passed, 16 warnings in 183.74s
```

The warnings are pre-existing Alembic/Flask-SQLAlchemy and SQLite datetime deprecations from an isolated migration test. No local PostgreSQL restoration was performed and no production database was contacted.

Coverage includes:

- default-disabled webhook;
- missing, wrong, and misconfigured secrets;
- CSRF exemption;
- malformed and oversized bodies;
- supported and unsupported topics;
- registered-identity enforcement and exact device matching;
- payload username spoofing resistance;
- shared deduplication and audit path;
- retained ACK safety;
- out-of-order telemetry safety;
- inbound-only CLI idempotency and conflict refusal;
- fresh versus stale network labels;
- responsive grid asset markers.

No migration files were changed. The Alembic head remains `d4e5f6a7b8c9`; revision IDs and `down_revision` links are untouched.

---

## 8. Git and deployment instructions

No commit, push, or deploy was performed. Review only the intended files:

```powershell
git status --short
git diff --check
git diff -- app/config.py .env.example app/routes/api.py app/security.py app/services/mqtt_service.py app/cli.py app/models/smart_outlet.py app/static/css/dashboard.css app/static/js/dashboard.js tests/test_mqtt_webhook.py tests/test_mqtt_config.py tests/test_dashboard_sync.py POWERABLE_EMQX_WEBHOOK_INTEGRATION_REPORT.md
```

The working tree contains unrelated untracked artifacts from earlier work. Stage only the files listed above; do not use a blanket `git add -A`.

Deployment order:

1. Review and commit locally when ready.
2. Push only after the review passes.
3. Set `MQTT_WEBHOOK_ENABLED` and `MQTT_WEBHOOK_SECRET` in Render.
4. Leave the four legacy MQTT flags at `0`.
5. Redeploy the Render web service. Build and start commands remain:
   - build: `pip install -r requirements.txt`
   - start: `bash scripts/render_start.sh`
6. Create or confirm the production MQTT identity with the CLI command in section 6.
7. Configure the EMQX rule, connector header, and HTTP action from section 4.
8. Publish one test state/telemetry message from the mapped device and confirm the dashboard updates.
9. Confirm `mqtt_inbound_messages` receives redacted audit rows and that duplicate retries do not reapply a message.

The optional standalone worker in `scripts/mqtt_worker.py` remains available. It is not required for webhook-only deployments.

---

## 9. Risks and limitations

- **No continuous availability claim.** A free Render web service can sleep and cold-start. The first EMQX delivery after idle time may be delayed or fail; EMQX retries and QoS 1 are expected. This design does not provide subsecond latency or continuous broker-side delivery guarantees.
- **Duplicates are expected.** QoS 1 redelivery, EMQX retries, and cold-start retries are deduplicated by the existing `mqtt_inbound_messages` audit keys. A duplicate returns HTTP 200 without reapplying the message.
- **Out-of-order messages remain conservatively handled.** Existing observation-time freshness, telemetry-newer checks, relay transition evidence, retained-message gates, and LWT rules continue to decide applicability. The broker `timestamp` field is not trusted as measurement evidence.
- **Invalid messages can appear as failed EMQX actions.** Non-2xx responses for malformed, unauthorised, or invalid payloads are deliberate. Fix the identity/topic/payload rather than configuring endless retry storms.
- **ACK completion remains disabled.** Because the webhook forces outbound MQTT dispatch off, an inbound ACK is validated and audited but cannot complete an MQTT-dispatched command while `MQTT_COMMANDS_ENABLED`, `MQTT_FIRMWARE_COMPATIBLE`, and `MQTT_APPLY_INBOUND_ENABLED` remain `0` and `active_dispatch_enabled` is false. This preserves the relay safety contract.
- **Secret handling is operational.** The shared secret protects the endpoint but is only as safe as the Render and EMQX dashboards, environment variable access, and HTTPS transport. Use a long random value, restrict dashboard access, and rotate after exposure.
- **Request-size ceiling.** Flask's global `MAX_CONTENT_LENGTH` is 256 KiB and the MQTT payload limit defaults to 16 KiB. Larger envelopes are rejected before processing.
- **EMQX version differences.** The rule SQL and field names are for current EMQX 5.x / EMQX Cloud rule-engine syntax. Older installations should verify field names in their own documentation before applying the rule.
- **Network label is a display decision.** Raw `network_mode` is intentionally retained in storage and serialized as provenance. Freshness remains authoritative in `is_online`, relay gating, and telemetry availability.
- **CSS feature support.** `min()` inside `minmax()` is supported by modern browsers; very old browsers will not get the improved auto-fit behaviour.
