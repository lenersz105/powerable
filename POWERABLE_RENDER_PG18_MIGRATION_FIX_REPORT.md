# PowerAble PostgreSQL 18.6 Migration Fix Report

**Date:** 2026-11-28  
**Target:** Render PostgreSQL 18.6  
**HEAD:** `b88c8186bd114ba3b71ca14e6fc964b8348f3cb1` (unchanged)  
**Alembic head:** `d4e5f6a7b8c9` (unchanged)  
**Scope:** six pending migrations from `d1e2f3a4b5c6` to `d4e5f6a7b8c9`.

No commit, push, deploy, database restoration, or local migration test was performed.

---

## Modified files

1. `migrations/versions/f1a2b3c4d5e6_add_mqtt_phase1_groundwork.py`
2. `migrations/versions/e3f4a5b6c7d8_add_mqtt_phase2_active_dispatch.py`
3. `POWERABLE_RENDER_PG18_MIGRATION_FIX_REPORT.md` — this report

Both migration files are currently untracked relative to HEAD, so they must be explicitly added to Git.

---

## Fixes applied

| Migration | Column | Before | After | Effect |
| --- | --- | --- | --- | --- |
| `f1a2b3c4d5e6` | `mqtt_device_identities.enabled` | `server_default=sa.text("1")` | `server_default=sa.true()` | Removes the integer default PostgreSQL 18 rejects. Preserves the intended default of enabled identity rows. |
| `f1a2b3c4d5e6` | `mqtt_inbound_messages.retained` | `server_default=sa.text("0")` | `server_default=sa.false()` | PostgreSQL-native Boolean false default. |
| `f1a2b3c4d5e6` | `relay_commands.mqtt_retain` | `server_default=sa.text("0")` | `server_default=sa.false()` | PostgreSQL-native Boolean false default. |
| `e3f4a5b6c7d8` | `mqtt_device_identities.active_dispatch_enabled` | `server_default=sa.text("0")` | `server_default=sa.false()` | PostgreSQL-native Boolean false default; remote dispatch remains opt-in. |

Revision IDs and `down_revision` links were not changed.

---

## Audit results

Audited all six pending migrations:

| Revision | Result |
| --- | --- |
| `f1a2b3c4d5e6` | Fixed three incompatible Boolean defaults. Integer defaults (`qos`, `mqtt_publish_attempts`, `duplicate_count`) are valid and unchanged. |
| `e3f4a5b6c7d8` | Fixed one incompatible Boolean default. Integer/string defaults are valid and unchanged. |
| `f6a7b8c9d0e1` | No Boolean defaults; nullable timestamp only. |
| `a7b8c9d0e1f2` | No Boolean columns or defaults; additive provenance columns and HTTP-source backfills only. |
| `b2c3d4e5f6a7` | No Boolean columns or defaults; nullable transition anchors and conservative backfills only. |
| `d4e5f6a7b8c9` | No incompatible defaults; new Boolean columns are nullable and backfilled with SQL `FALSE`, which PostgreSQL accepts. |

No other PostgreSQL-incompatible Boolean defaults were found in the pending chain.

---

## Preservation checks

- No existing production row is deleted, rewritten, or reset by these edits.
- Registered SmartOutlet rows and MQTT identity mappings are unaffected.
- `active_dispatch_enabled` still defaults to false; existing identities do not gain dispatch permission.
- The four global MQTT feature flags remain disabled by default in `app/config.py`:
  - `MQTT_ENABLED`
  - `MQTT_COMMANDS_ENABLED`
  - `MQTT_APPLY_INBOUND_ENABLED`
  - `MQTT_FIRMWARE_COMPATIBLE`
- No `.env` file was modified.
- No credentials were exposed.
- No ESP32 firmware, website design, HTTP route, MQTT service, model, or test file was changed in this pass.

---

## Verification performed

Static verification only, per the instruction not to perform further local database restoration or migration testing:

```text
compileall migrations/versions: exit 0
git diff --check: exit 0
```

`git diff --check` emitted only the already-known LF→CRLF working-copy advisories. No live PostgreSQL connection, migration execution, or database restore was attempted.

---

## Remaining deployment risks

1. **Critical code is still uncommitted.** Deploying from HEAD would omit required migrations, models, services, requirements, and the MQTT worker. Use the exact allowlist in `POWERABLE_RENDER_DEPLOYMENT_READY.md`; do not use `git add .`.
2. **Back up the production database before deployment**, and record `flask --app wsgi:app db current` and row counts. Do not reset or recreate the database.
3. **No live PostgreSQL 18.6 migration test was performed** in this pass by instruction. The fix is based on static compatibility auditing.
4. **Free Render plans are not production-safe**: the web service sleeps and free Postgres expires. Use paid always-on plans for a real installation.
5. **MQTT worker remains separate and paid**; there is no free background worker plan. Keep dispatch gates off unless firmware compatibility and per-device opt-in are explicitly approved.
6. **`DEVICE_API_KEY` must match firmware.** Set it only in Render; production fails closed with HTTP 503 if missing.
7. **Historical caveat:** if the live database is still before `a7d4c1e9b2f6`, that revision drops obsolete `pairing_expires_at`. Archive it first if needed.
8. **Non-blocking index drift** remains in older revisions; do not add a migration for it during this deployment.

---

## GitHub / Render preparation

Required follow-up after your approval:

```powershell
git add `
  migrations/versions/f1a2b3c4d5e6_add_mqtt_phase1_groundwork.py `
  migrations/versions/e3f4a5b6c7d8_add_mqtt_phase2_active_dispatch.py `
  POWERABLE_RENDER_PG18_MIGRATION_FIX_REPORT.md

# Then add the remaining exact deployment files listed in
# POWERABLE_RENDER_DEPLOYMENT_READY.md before committing.

git status --short
git diff --cached --check
git commit -m "Fix PostgreSQL 18 compatible boolean migration defaults"
git push origin master
```

Render web build and start commands remain unchanged:

```text
build: pip install -r requirements.txt
start: bash scripts/render_start.sh
```

The start script applies migrations to head `d4e5f6a7b8c9`, creates the first admin only if none exists, then starts Gunicorn.
