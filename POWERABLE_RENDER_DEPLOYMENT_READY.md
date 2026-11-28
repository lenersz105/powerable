# PowerAble Render Deployment Ready

**Date:** 2026-11-28  
**Baseline:** Phase 5.5.5 Final Correction working tree  
**Git HEAD:** `b88c8186bd114ba3b71ca14e6fc964b8348f3cb1` (unchanged)  
**Branch / remote:** `master` → `https://github.com/lenersz105/powerable.git`  
**Alembic head:** `d4e5f6a7b8c9` (unchanged; no new migration required)  
**Action status:** audit and report only. No commit, push, deploy, production database change, firmware change, or website design change was performed.

---

## 1. Executive verdict

The application code and migration chain are **ready for a Render deployment after the exact files listed in §7 are committed and pushed**.

The current checked-out commit is **not yet deployable** because most Phase 5.5.5 / MQTT implementation files are modified or untracked. A Render build from the current HEAD would omit required models, migrations, services, dependencies, and the MQTT worker entrypoint.

### Conditional readiness

| Area | Status | Condition |
| --- | --- | --- |
| Website layout, CSS, dashboard, navigation, UI | Preserved | Commit the existing UI files as a set; do not deploy a partial working tree. |
| PostgreSQL data / users / devices / identities / API keys / readings | Preserved by design | Back up first; run additive migrations only; never reset. |
| HTTP endpoints, registration, QR pairing | Preserved | Keep `DEVICE_API_KEY` and `PUBLIC_BASE_URL` configured as below. |
| Migration to `d4e5f6a7b8c9` | Safe by static, disposable, and PostgreSQL offline checks | Confirm the live database’s current Alembic version and take a backup before deployment. |
| Gunicorn / production config | Ready | Use the existing `wsgi.py` and `scripts/render_start.sh`. |
| MQTT worker | Ready as standalone worker | Add a separate Render background worker; keep dispatch gates off. |
| Credentials | No credentials were exposed or hardcoded | Set all secrets in Render only. |

---

## 2. Baseline and preserved behavior

This review used the existing Phase 5.5.5 Final Correction implementation as-is.

Preserved:

- Flask / Flask-SQLAlchemy / Flask-Migrate architecture.
- `create_app()` creates **no** MQTT client.
- Only `scripts/mqtt_worker.py` creates an MQTT client.
- MQTT remote command dispatch remains disabled by default.
- Existing HTTP endpoints, device registration, QR pairing, dashboard, SSE, polling, navigation, CSS, and templates.
- Existing users, registered devices, device identities, API keys, commands, and energy readings.
- Local and production databases were not opened for writes, reset, migrated, or replaced.
- No `.env`, certificate private key, broker credential, device secret, or database file was exported.

The working tree contains intentional Phase 5.5.5 UI/service changes. They must be committed together; if only some files are committed, the deployed app can have mismatched JavaScript, templates, services, and models.

---

## 3. Verification performed

### 3.1 Automated tests

```text
335 passed, 16 warnings in 257.89s (0:04:17)
```

The 16 warnings are pre-existing deprecations:

- Flask-SQLAlchemy `get_engine()` deprecation from `migrations/env.py`.
- Python 3.12+ SQLite datetime-adapter deprecation in SQLAlchemy/SQLite test migrations.

No test failures occurred.

### 3.2 Migration verification

Three independent checks passed:

1. **Static migration audit**
   - 13 revisions form one linear chain.
   - Single head: `d4e5f6a7b8c9`.
   - No branches, no type changes, no table recreation on PostgreSQL, no row deletion, and no `UPDATE` of pre-existing columns.
   - All `NOT NULL` additions to populated tables have constant defaults.
   - All generated backfills write only newly added columns.
   - No new migration is required for the Phase 5.5.5 correction code; all provenance columns exist at head.

2. **Disposable database check**
   ```text
   upgraded_to=d4e5f6a7b8c9
   schema_parity=ok
   downgraded_to=base
   ```
   This used a temporary SQLite database outside the repository. No project or production database was touched.

3. **PostgreSQL offline DDL generation**
   ```text
   flask --app wsgi:app db upgrade --sql
   exit_code=0
   dialect=PostgresqlImpl
   sql_bytes=33192
   CREATE TABLE statements=10
   ALTER TABLE statements=54
   ```
   This proves the full chain compiles into PostgreSQL SQL without connecting to a database.

### 3.3 MQTT worker configuration check

```bash
python scripts/mqtt_worker.py --config-check
```

Result: exit code `0`, with redacted diagnostics showing:

```text
apply_inbound_enabled=false
mqtt_commands_enabled=false
firmware_compatible=false
command_retain=false
command_qos=1
tls_verify=true
```

This verifies the worker can validate a monitoring-safe configuration without connecting to a broker.

---

## 4. Migration safety to `d4e5f6a7b8c9`

### 4.1 Revision chain

```text
5fcf2e0fd4ae
  → 986f5edc3ab3
  → 605cdba02237
  → a7d4c1e9b2f6
  → b7c2e5f1a9d4
  → c8f4b2d6a1e3
  → d1e2f3a4b5c6
  → f1a2b3c4d5e6
  → e3f4a5b6c7d8
  → f6a7b8c9d0e1
  → a7b8c9d0e1f2
  → b2c3d4e5f6a7
  → d4e5f6a7b8c9   ← head
```

### 4.2 Data-preservation findings

- Twelve of thirteen upgrades are additive or backfill new columns only.
- No migration deletes rows or truncates tables.
- No existing measurement, command, identity, or user value is rewritten.
- `energy_readings.recorded_at` remains the original device observation.
- `energy_readings.received_at`, `observation_trusted`, and `energy_reset_detected` are additive provenance columns.
- `mqtt_inbound_messages.observed_at` is additive and preserves original MQTT observation evidence.
- PostgreSQL uses native `ALTER TABLE` statements through `op.batch_alter_table`; no SQLite-style table recreation occurs.
- Downgrades are destructive and must not be run on production.

### 4.3 One historical caveat

Revision `a7d4c1e9b2f6` drops the obsolete `pairing_expires_at` column. This is the only destructive upgrade operation in the chain. It is functionally unused by the application, but if the live database is still before that revision and you need historical pairing-expiry data, archive that column before upgrading.

### 4.4 Non-blocking index drift

A few model `index=True` declarations do not have standalone indexes in the migration chain, including `energy_readings.received_at`. This is performance-only, not a correctness or data-preservation issue. Do **not** add a migration for this during deployment.

---

## 5. Render web service settings

The current `render.yaml` already defines the web service and Postgres database. It does **not** define an MQTT worker, and it uses free plans that are suitable only for evaluation.

### 5.1 Exact web build and start commands

| Setting | Exact value |
| --- | --- |
| Build command | `pip install -r requirements.txt` |
| Start command | `bash scripts/render_start.sh` |
| WSGI target | `wsgi:app` |
| Health check | `/` |
| Python version | `3.14` from `.python-version`; set `PYTHON_VERSION=3.14` explicitly for certainty |

`scripts/render_start.sh` runs:

```bash
unset GUNICORN_CMD_ARGS
flask --app wsgi:app db upgrade
flask --app wsgi:app bootstrap-admin
gunicorn \
  --bind "0.0.0.0:${PORT:-10000}" \
  --workers "${WEB_CONCURRENCY:-1}" \
  --worker-class gthread \
  --threads "${GUNICORN_THREADS:-4}" \
  --timeout "${GUNICORN_TIMEOUT:-120}" \
  --access-logfile - \
  --error-logfile - \
  wsgi:app
```

`wsgi.py` explicitly calls `create_app("production")`, so production validation applies to migrations, bootstrap, and Gunicorn.

### 5.2 Exact web environment variables

Set these in Render, not in source code.

| Variable | Source / value | Purpose |
| --- | --- | --- |
| `FLASK_ENV` | `production` | Informational; `wsgi.py` already hardcodes production. |
| `PYTHON_VERSION` | `3.14` | Recommended explicit pin; current `.python-version` is `3.14`. |
| `SECRET_KEY` | Render `generateValue: true` or a fresh random 32+ character value | Flask session signing. Production refuses the development fallback. |
| `DATABASE_URL` | `fromDatabase: powerable-db.connectionString` | Managed Postgres. Config rewrites `postgres://` / `postgresql://` to `postgresql+psycopg://`. |
| `DEVICE_API_KEY` | Secret value from Render; use the **existing production key** to avoid changing firmware | Shared `X-Device-Key`. Production fails closed with HTTP 503 if unset. |
| `PUBLIC_BASE_URL` | `fromService: powerable.RENDER_EXTERNAL_URL` | QR links. Override with the HTTPS custom domain when one is attached. |
| `SESSION_COOKIE_SECURE` | `1` | Required behind Render HTTPS. |
| `ADMIN_USERNAME` | Secret value, optional | First-admin bootstrap only. |
| `ADMIN_PASSWORD` | Secret value, optional | First-admin bootstrap only; remove after the first admin exists. |

Do **not** set `ALLOW_SQLITE_IN_PRODUCTION=1` for Render Postgres.

Recommended policy variables and defaults:

| Variable | Safe default | Notes |
| --- | --- | --- |
| `WEB_CONCURRENCY` | `1` | Avoid multiple web workers racing Alembic at startup. |
| `GUNICORN_THREADS` | `4` | Read from `scripts/render_start.sh`. |
| `GUNICORN_TIMEOUT` | `120` | Read from `scripts/render_start.sh`. |
| `WIFI_ENCRYPTION_KEY` | Separate random secret | Recommended; otherwise Wi-Fi encryption falls back toward `SECRET_KEY`. |
| `MAX_OUTLETS_PER_USER` | `16` | Existing default. |
| `DEVICE_HEARTBEAT_TIMEOUT_SECONDS` | `60` | Existing default. |
| `HARDWARE_STATUS_FRESHNESS_SECONDS` | `60` | Existing default. |
| `RELAY_COMMAND_TTL_SECONDS` | `120` | Existing default. |
| `MAX_PENDING_COMMANDS` | `10` | Existing default. |
| `ELECTRICITY_RATE_PHP_KWH` | `14.0` | A zero rate is valid and produces zero cost. |
| `TELEMETRY_FRESHNESS_SECONDS` | `45` | Phase 5.5.5 policy. |
| `TELEMETRY_INITIALIZING_GRACE_SECONDS` | `15` | Phase 5.5.5 policy. |
| `DASHBOARD_EVENT_POLL_SECONDS` | `2` | Existing default. |
| `DASHBOARD_COMMAND_HISTORY_LIMIT` | `12` | Existing default. |

Do not place real values for any secret in `render.yaml`, `.env`, the repository, or this report.

### 5.3 Current blueprint gaps

Not changed in this pass:

- `render.yaml` has only the web service and database; no MQTT worker service.
- `render.yaml` uses `plan: free` for both web and database.
- No `PYTHON_VERSION` variable is declared.
- The start script runs migrations on every boot; keep one web instance during deployment to avoid concurrent Alembic races.
- `docs/render-deployment.md` still says the project has no Git remote, but `origin` is configured.

---

## 6. Exact production migration procedure

Do not reset or replace the database.

1. **Take a verified backup / logical export** of the existing Render Postgres database before deploying. Confirm you can restore it.
2. **Record the current revision** with Render Shell or a one-off read-only command:
   ```bash
   flask --app wsgi:app db current
   ```
   Expected pre-deploy value is normally `d1e2f3a4b5c6` or a later revision in the chain.
3. **Record row counts** before deployment:
   ```sql
   SELECT
     (SELECT COUNT(*) FROM users) AS users,
     (SELECT COUNT(*) FROM smart_outlets) AS outlets,
     (SELECT COUNT(*) FROM mqtt_device_identities) AS mqtt_identities,
     (SELECT COUNT(*) FROM relay_commands) AS relay_commands,
     (SELECT COUNT(*) FROM energy_readings) AS energy_readings;
   ```
4. **Commit and push the exact files in §7.** Do not deploy from the current uncommitted tree.
5. **Deploy the web service once.** `scripts/render_start.sh` automatically runs:
   ```bash
   flask --app wsgi:app db upgrade
   flask --app wsgi:app bootstrap-admin
   ```
6. **Verify the new revision**:
   ```bash
   flask --app wsgi:app db current
   ```
   Expected:
   ```text
   d4e5f6a7b8c9 (head)
   ```
7. **Re-run the row-count query** and confirm no counts decreased.
8. **Do not run** `db downgrade`, `db reset`, `drop_all`, `create_all`, or any manual table recreation.
9. If a historical `pairing_expires_at` archive is required, capture it before upgrading a database that is still before `a7d4c1e9b2f6`.

The bootstrap command is create-once: it skips when an active admin already exists and never resets an existing password.

---

## 7. Git status and exact files to commit

Current state:

```text
branch: master
HEAD: b88c8186bd114ba3b71ca14e6fc964b8348f3cb1
remote: origin https://github.com/lenersz105/powerable.git
working tree: dirty; critical implementation files are modified or untracked
committed/pushed in this pass: no
```

### 7.1 Mandatory runtime, configuration, and migration files

These must be committed for a Render build to contain the Phase 5.5.5 final implementation:

```text
.env.example
app/config.py
app/models/__init__.py
app/models/energy_reading.py
app/models/mqtt_device_identity.py
app/models/mqtt_inbound_message.py
app/models/relay_command.py
app/models/smart_outlet.py
app/routes/api.py
app/routes/dashboard.py
app/routes/main.py
app/services/__init__.py
app/services/dashboard_service.py
app/services/device_service.py
app/services/energy_service.py
app/services/mqtt_service.py
app/services/relay_service.py
app/services/telemetry_service.py
app/static/css/dashboard.css
app/static/js/dashboard.js
app/templates/dashboard/index.html
app/templates/main/about.html
app/templates/main/index.html
app/templates/main/manual.html
app/templates/partials/outlet_card.html
app/templates/partials/outlet_monitor_card.html
app/utils.py
requirements.txt
migrations/versions/a7b8c9d0e1f2_add_connectivity_provenance.py
migrations/versions/b2c3d4e5f6a7_add_telemetry_transition_anchors.py
migrations/versions/d4e5f6a7b8c9_final_hardening_observation_audit.py
migrations/versions/e3f4a5b6c7d8_add_mqtt_phase2_active_dispatch.py
migrations/versions/f1a2b3c4d5e6_add_mqtt_phase1_groundwork.py
migrations/versions/f6a7b8c9d0e1_add_mqtt_ack_received_at.py
scripts/mqtt_worker.py
```

The public CA file is required only if the documented default MQTT path is used:

```text
certs/emqxsl-ca.crt
```

It contains trust material, not a credential or private key. If you prefer not to commit it, mount it as a Render secret file and set `MQTT_CA_CERT_PATH` to that mounted path.

Already committed and unchanged in HEAD; no action needed:

```text
.python-version
render.yaml
wsgi.py
scripts/render_start.sh
alembic.ini
migrations/env.py
app/__init__.py
app/extensions.py
```

### 7.2 Tests, documentation, and this report

Commit these for reproducibility and operator handoff:

```text
docs/firmware-integration-contract.md
tests/test_dashboard_events.py
tests/test_dashboard_sync.py
tests/test_mqtt_config.py
tests/test_mqtt_phase2.py
tests/test_mqtt_phase3.py
tests/test_mqtt_phase3_1_retained_availability.py
tests/test_mqtt_service.py
tests/test_pages.py
tests/test_phase555_final_correction.py
tests/test_phase5_5_5_dashboard_fix.py
POWERABLE_PHASE555_FINAL_CORRECTION_REPORT.md
POWERABLE_PHASE555_FINAL_API_CONTRACT_V2.md
POWERABLE_RENDER_DEPLOYMENT_READY.md
```

### 7.3 Safe staging command

Do **not** use `git add .`. From the repository root:

```powershell
git add `
  .env.example `
  app/config.py `
  app/models/__init__.py `
  app/models/energy_reading.py `
  app/models/mqtt_device_identity.py `
  app/models/mqtt_inbound_message.py `
  app/models/relay_command.py `
  app/models/smart_outlet.py `
  app/routes/api.py `
  app/routes/dashboard.py `
  app/routes/main.py `
  app/services/__init__.py `
  app/services/dashboard_service.py `
  app/services/device_service.py `
  app/services/energy_service.py `
  app/services/mqtt_service.py `
  app/services/relay_service.py `
  app/services/telemetry_service.py `
  app/static/css/dashboard.css `
  app/static/js/dashboard.js `
  app/templates/dashboard/index.html `
  app/templates/main/about.html `
  app/templates/main/index.html `
  app/templates/main/manual.html `
  app/templates/partials/outlet_card.html `
  app/templates/partials/outlet_monitor_card.html `
  app/utils.py `
  requirements.txt `
  migrations/versions/a7b8c9d0e1f2_add_connectivity_provenance.py `
  migrations/versions/b2c3d4e5f6a7_add_telemetry_transition_anchors.py `
  migrations/versions/d4e5f6a7b8c9_final_hardening_observation_audit.py `
  migrations/versions/e3f4a5b6c7d8_add_mqtt_phase2_active_dispatch.py `
  migrations/versions/f1a2b3c4d5e6_add_mqtt_phase1_groundwork.py `
  migrations/versions/f6a7b8c9d0e1_add_mqtt_ack_received_at.py `
  scripts/mqtt_worker.py `
  certs/emqxsl-ca.crt `
  docs/firmware-integration-contract.md `
  tests/test_dashboard_events.py `
  tests/test_dashboard_sync.py `
  tests/test_mqtt_config.py `
  tests/test_mqtt_phase2.py `
  tests/test_mqtt_phase3.py `
  tests/test_mqtt_phase3_1_retained_availability.py `
  tests/test_mqtt_service.py `
  tests/test_pages.py `
  tests/test_phase555_final_correction.py `
  tests/test_phase5_5_5_dashboard_fix.py `
  POWERABLE_PHASE555_FINAL_CORRECTION_REPORT.md `
  POWERABLE_PHASE555_FINAL_API_CONTRACT_V2.md `
  POWERABLE_RENDER_DEPLOYMENT_READY.md

git status --short
git diff --cached --check
git commit -m "PowerAble Phase 5.5.5 final correction and Render deployment readiness"
git push origin master
```

The `git commit` and `git push` lines are the exact intended follow-up commands. They were **not executed** for this report.

### 7.4 Exclude from the deploy commit

The working tree also contains untracked junk and superseded artifacts. Do not stage them:

- `.junie/`
- all `POWERABLE_*.zip` archives
- superseded reports and old API contracts
- `POWERABLE_DEVICE_IDENTITY_AUDIT/`
- `POWERABLE_INTEGRATION_REPORT/`
- `.env`
- all `instance/` and database files
- `.pyc`, caches, `.key`, `.pem`, and unrelated certificate files
- malformed artifacts such as `PowerShell 5.1`, `"\357\200\272"`, and the malformed `git diff --check` filename
- `scripts/seed_mqtt_test_device.py` — local-only simulator utility, not needed by Render

`git diff --check` reported only known LF→CRLF working-copy advisories; no whitespace errors were found.

---

## 8. Deploying the MQTT worker separately

### 8.1 Architecture

The MQTT worker is a separate, always-on process:

```text
python scripts/mqtt_worker.py --log-level INFO
```

It is deliberately not started by `wsgi.py`, Gunicorn, or `scripts/render_start.sh`. Run exactly **one** worker instance; multiple instances would create duplicate MQTT subscribers and dispatchers.

### 8.2 Render worker settings

| Setting | Exact value |
| --- | --- |
| Service type | Background Worker |
| Runtime | Python |
| Plan | `0.5c-512mb` minimum; no free worker plan |
| Instances | `1` |
| Build command | `pip install -r requirements.txt` |
| Start command | `python scripts/mqtt_worker.py --log-level INFO` |
| Health check | Not applicable; background workers do not serve HTTP |

The worker must share the same repository/branch and the same `DATABASE_URL` as the web service. It does not run migrations; deploy the web service first so the schema is at `d4e5f6a7b8c9`.

### 8.3 Worker environment variables

Shared with web:

| Variable | Value |
| --- | --- |
| `SECRET_KEY` | Same value or an equally strong secret; production validation requires 32+ characters. |
| `DATABASE_URL` | Same Render Postgres connection string as the web service. |
| `FLASK_ENV` | `production` |
| `PYTHON_VERSION` | `3.14` |
| `MQTT_LOG_LEVEL` | `INFO` |

MQTT transport:

| Variable | Monitoring-only value |
| --- | --- |
| `MQTT_ENABLED` | `1` |
| `MQTT_BROKER_HOST` | EMQX broker host, supplied as a secret/config value |
| `MQTT_TLS_PORT` | `8883` |
| `MQTT_WS_PORT` | `8084` |
| `MQTT_BACKEND_USERNAME` | Backend MQTT username |
| `MQTT_BACKEND_PASSWORD` | Backend MQTT password |
| `MQTT_CA_CERT_PATH` | `certs/emqxsl-ca.crt` if committed, otherwise the mounted secret-file path |
| `MQTT_CLIENT_ID` | Unique backend client ID, e.g. `powerable-render-worker` |
| `MQTT_TLS_VERIFY` | `1` |
| `MQTT_KEEPALIVE_SECONDS` | `60` |
| `MQTT_RECONNECT_MIN_DELAY_SECONDS` | `1` |
| `MQTT_RECONNECT_MAX_DELAY_SECONDS` | `60` |
| `MQTT_MAX_PAYLOAD_BYTES` | `16384` |
| `MQTT_AUDIT_RETENTION_SECONDS` | `604800` |
| `MQTT_OBSERVED_AT_MAX_SKEW_SECONDS` | `60` |

Independent gates:

| Variable | Value | Meaning |
| --- | --- | --- |
| `MQTT_APPLY_INBOUND_ENABLED` | `0` for shadow audit only; `1` for monitoring | Applies telemetry, state, availability, and hardware ACKs. |
| `MQTT_COMMANDS_ENABLED` | `0` | Remote command dispatch stays off. |
| `MQTT_FIRMWARE_COMPATIBLE` | `0` | Firmware compatibility gate stays off. |

Recommended staged rollout:

1. `MQTT_ENABLED=1`, `MQTT_APPLY_INBOUND_ENABLED=0` — validate and audit only.
2. `MQTT_APPLY_INBOUND_ENABLED=1`, `MQTT_COMMANDS_ENABLED=0` — MQTT monitoring enabled, no remote dispatch.
3. Remote dispatch later requires all of:
   - `MQTT_COMMANDS_ENABLED=1`
   - `MQTT_APPLY_INBOUND_ENABLED=1`
   - `MQTT_FIRMWARE_COMPATIBLE=1`
   - per-device `mqtt_device_identities.active_dispatch_enabled=1`
   - command topic remains unsubscribed by the application; command publication remains worker-only.

PUBACK remains delivery evidence only and never completes a command.

### 8.4 Optional blueprint worker entry

Not applied to `render.yaml` in this pass. If approved, add a service in the same blueprint:

```yaml
  - type: worker
    name: powerable-mqtt-monitor
    runtime: python
    plan: 0.5c-512mb
    buildCommand: pip install -r requirements.txt
    startCommand: python scripts/mqtt_worker.py --log-level INFO
    envVars:
      - key: PYTHON_VERSION
        value: "3.14"
      - key: FLASK_ENV
        value: production
      - key: SECRET_KEY
        generateValue: true
      - key: DATABASE_URL
        fromDatabase:
          name: powerable-db
          property: connectionString
      - key: MQTT_ENABLED
        value: "1"
      - key: MQTT_APPLY_INBOUND_ENABLED
        value: "1"
      - key: MQTT_COMMANDS_ENABLED
        value: "0"
      - key: MQTT_FIRMWARE_COMPATIBLE
        value: "0"
      - key: MQTT_BROKER_HOST
        sync: false
      - key: MQTT_BACKEND_USERNAME
        sync: false
      - key: MQTT_BACKEND_PASSWORD
        sync: false
      - key: MQTT_CA_CERT_PATH
        value: certs/emqxsl-ca.crt
      - key: MQTT_CLIENT_ID
        sync: false
```

Do not copy a generated `SECRET_KEY` from the web service into the blueprint as a literal; if the worker uses a different generated secret, browser sessions are unaffected because the worker does not sign them. The important requirement is that production validation sees a strong secret.

---

## 9. Render costs

Prices checked on Render’s official pricing page on 2026-11-28: <https://render.com/pricing>.

| Configuration | Monthly estimate |
| --- | --- |
| Evaluation: free web service + free Postgres | `$0`, but web sleeps after inactivity and free Postgres expires after 30 days; not suitable for production. |
| Always-on web + paid Postgres, no MQTT worker | web `$7` + Postgres `$6` + storage `$0.30`/GB. About `$13.30`/month for 1 GB storage. |
| Always-on web + MQTT monitoring worker + paid Postgres | web `$7` + worker `$7` + Postgres `$6` + storage `$0.30`/GB. About `$20.30`/month for 1 GB storage. |
| Pro workspace, if required for team features | add `$25`/month workspace fee. |

Background workers have no free plan. Compute is prorated by the second. Bandwidth beyond the included Hobby allowance is `$0.15`/GB. These are Render charges, not application licensing costs.

---

## 10. Final deployment checklist

1. Commit and push only the exact files in §7.
2. Confirm the pushed commit contains:
   - `requirements.txt` with `gunicorn`, `psycopg[binary]`, and `paho-mqtt`.
   - all six post-`d1e2f3a4b5c6` migrations.
   - `scripts/mqtt_worker.py`.
   - the current dashboard CSS/JS/templates.
3. Back up the existing Render Postgres database.
4. Verify current Alembic revision and row counts.
5. Set the web environment variables in §5.2.
6. Deploy the web service once with the exact commands in §5.1.
7. Verify head `d4e5f6a7b8c9` and unchanged row counts.
8. Confirm registration, QR links, login, dashboard, SSE, and HTTP telemetry endpoints.
9. Only if desired, create the separate background worker from §8 with monitoring gates enabled and dispatch gates disabled.
10. Do not enable remote MQTT dispatch until firmware compatibility and per-device opt-in are explicitly approved.

No physical relay testing, live EMQX verification, firmware changes, Render deployment, or production database modification was performed for this report.
