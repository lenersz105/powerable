"""Application configuration.

Configuration is split by environment so development and future
production settings never get mixed up.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

# Folder one level above the "app" package (the project root).
BASE_DIR = Path(__file__).resolve().parent.parent

# Load .env BEFORE the config classes below read os.environ.
# Doing this here (rather than in app/__init__.py) guarantees that
# SECRET_KEY and DATABASE_URL from .env are available no matter how
# the app is started (python run.py, flask CLI, or tests).
load_dotenv(BASE_DIR / ".env")


def normalize_database_url(raw_url):
    """Return a SQLAlchemy URL for SQLite or Render Postgres.

    Render (and Heroku) hand out ``postgres://`` or ``postgresql://``
    connection strings. SQLAlchemy's default PostgreSQL driver is psycopg2,
    but this project installs psycopg 3, so the scheme is rewritten to
    ``postgresql+psycopg://``. An explicit driver in the URL is preserved.
    """

    url = (raw_url or "").strip()
    if not url:
        return "sqlite:///" + str(BASE_DIR / "instance" / "powerable.sqlite3")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


_TRUE_VALUES = {"1", "true", "yes", "on"}
_FALSE_VALUES = {"0", "false", "no", "off", ""}


def _env_flag(environ, name, default=False):
    """Parse a boolean environment variable, failing closed on bad values."""

    raw = environ.get(name)
    if raw is None:
        return bool(default)
    normalized = str(raw).strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    return False


def _env_int(environ, name, default, minimum=None, maximum=None):
    """Parse an integer environment variable with optional bounds."""

    raw = environ.get(name)
    if raw is None or str(raw).strip() == "":
        value = int(default)
    else:
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            value = int(default)
    if minimum is not None:
        value = max(minimum, value)
    if maximum is not None:
        value = min(maximum, value)
    return value


def mqtt_settings_from_env(environ=None):
    """Return the MQTT settings from an environment mapping.

    All MQTT feature flags default to off. Applying validated inbound messages
    requires ``MQTT_APPLY_INBOUND_ENABLED=1``; active command dispatch also
    requires ``MQTT_COMMANDS_ENABLED=1``, ``MQTT_FIRMWARE_COMPATIBLE=1``,
    ``MQTT_APPLY_INBOUND_ENABLED=1``, and a per-device identity whose
    ``active_dispatch_enabled`` column was explicitly enabled.

    Workerless outbound publishing has a separate ``MQTT_DIRECT_PUBLISH_ENABLED``
    opt-in. It never starts in the web app on its own, is mutually exclusive with
    the standalone worker, and still requires every command-dispatch gate.
    The broker password is never assigned a fallback value: it must come from
    ``MQTT_BACKEND_PASSWORD``.
    """

    env = os.environ if environ is None else environ
    return {
        "MQTT_ENABLED": _env_flag(env, "MQTT_ENABLED", False),
        # HTTP webhook transport is independent of MQTT_ENABLED. It stays off
        # until explicitly enabled, and it never enables command dispatch.
        "MQTT_WEBHOOK_ENABLED": _env_flag(env, "MQTT_WEBHOOK_ENABLED", False),
        "MQTT_WEBHOOK_SECRET": env.get("MQTT_WEBHOOK_SECRET") or "",
        "MQTT_COMMANDS_ENABLED": _env_flag(env, "MQTT_COMMANDS_ENABLED", False),
        # Separate workerless outbound opt-in. This stays off even when the
        # inbound webhook is enabled; the webhook never turns it on.
        "MQTT_DIRECT_PUBLISH_ENABLED": _env_flag(
            env, "MQTT_DIRECT_PUBLISH_ENABLED", False
        ),
        # Bounds for each short-lived Paho client used by the web process.
        "MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS": _env_int(
            env, "MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS", 5, 1, 30
        ),
        "MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS": _env_int(
            env, "MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS", 5, 1, 30
        ),
        # Shadow mode is the default. Operational application of validated
        # inbound messages requires an explicit opt-in in addition to
        # MQTT_ENABLED.
        "MQTT_APPLY_INBOUND_ENABLED": _env_flag(
            env, "MQTT_APPLY_INBOUND_ENABLED", False
        ),
        "MQTT_BROKER_HOST": (
            env.get("MQTT_BROKER_HOST")
            or "t619e1a3.ala.asia-southeast1.emqxsl.com"
        ).strip(),
        "MQTT_TLS_PORT": _env_int(env, "MQTT_TLS_PORT", 8883, 1, 65535),
        "MQTT_WS_PORT": _env_int(env, "MQTT_WS_PORT", 8084, 1, 65535),
        # Both MQTT credentials come from the environment. The expected backend
        # username is documented in .env.example, never embedded in source.
        "MQTT_BACKEND_USERNAME": env.get("MQTT_BACKEND_USERNAME", "").strip(),
        "MQTT_PASSWORD": env.get("MQTT_BACKEND_PASSWORD") or "",
        "MQTT_CA_CERT_PATH": (
            env.get("MQTT_CA_CERT_PATH")
            or str(BASE_DIR / "certs" / "emqxsl-ca.crt")
        ).strip(),
        "MQTT_TLS_VERIFY": True,
        "MQTT_CLIENT_ID": (env.get("MQTT_CLIENT_ID") or "powerable-backend-shadow").strip(),
        "MQTT_KEEPALIVE_SECONDS": _env_int(env, "MQTT_KEEPALIVE_SECONDS", 60, 5, 1200),
        "MQTT_RECONNECT_MIN_DELAY_SECONDS": _env_int(
            env, "MQTT_RECONNECT_MIN_DELAY_SECONDS", 1, 1, 300
        ),
        "MQTT_RECONNECT_MAX_DELAY_SECONDS": _env_int(
            env, "MQTT_RECONNECT_MAX_DELAY_SECONDS", 60, 1, 900
        ),
        "MQTT_MAX_PAYLOAD_BYTES": _env_int(
            env, "MQTT_MAX_PAYLOAD_BYTES", 16384, 256, 1048576
        ),
        "MQTT_AUDIT_RETENTION_SECONDS": _env_int(
            env, "MQTT_AUDIT_RETENTION_SECONDS", 604800, 3600, 2592000
        ),
        # Hardware clocks are not authoritative. Reject observed_at values
        # farther ahead of the worker clock than this tolerance.
        "MQTT_OBSERVED_AT_MAX_SKEW_SECONDS": _env_int(
            env, "MQTT_OBSERVED_AT_MAX_SKEW_SECONDS", 60, 1, 3600
        ),
        "MQTT_TOPIC_PREFIX": "powerable/devices",
        "MQTT_COMMAND_QOS": 1,
        "MQTT_COMMAND_RETAIN": False,
        "MQTT_COMMAND_SCHEMA_VERSION": 1,
        "MQTT_FIRMWARE_COMPATIBLE": _env_flag(
            env, "MQTT_FIRMWARE_COMPATIBLE", False
        ),
        "MQTT_DISPATCH_POLL_SECONDS": _env_int(
            env, "MQTT_DISPATCH_POLL_SECONDS", 2, 1, 60
        ),
        "MQTT_DISPATCH_RETRY_SECONDS": _env_int(
            env, "MQTT_DISPATCH_RETRY_SECONDS", 10, 1, 300
        ),
        "MQTT_MAX_PUBLISH_ATTEMPTS": _env_int(
            env, "MQTT_MAX_PUBLISH_ATTEMPTS", 3, 1, 10
        ),
        "MQTT_DISPATCH_LEASE_SECONDS": _env_int(
            env, "MQTT_DISPATCH_LEASE_SECONDS", 30, 5, 300
        ),
        "MQTT_DISPATCH_BATCH_SIZE": _env_int(
            env, "MQTT_DISPATCH_BATCH_SIZE", 20, 1, 100
        ),
    }


class MqttConfigError(ValueError):
    """Raised when MQTT configuration is unsafe or incomplete."""


def validate_mqtt_config(settings, require_enabled=False):
    """Validate MQTT settings without exposing secrets in error messages.

    ``require_enabled`` is used by the standalone worker: the web app never
    validates or starts an MQTT client.
    """

    if require_enabled and not settings.get("MQTT_ENABLED"):
        raise MqttConfigError("MQTT_ENABLED must be set to 1 for the MQTT worker.")

    if settings.get("MQTT_WEBHOOK_ENABLED") and not str(
        settings.get("MQTT_WEBHOOK_SECRET") or ""
    ).strip():
        raise MqttConfigError(
            "MQTT_WEBHOOK_SECRET is required when MQTT_WEBHOOK_ENABLED=1."
        )

    if not settings.get("MQTT_TLS_VERIFY"):
        raise MqttConfigError("MQTT TLS certificate verification must remain enabled.")

    if settings.get("MQTT_COMMANDS_ENABLED") and not settings.get(
        "MQTT_FIRMWARE_COMPATIBLE"
    ):
        raise MqttConfigError(
            "MQTT_COMMANDS_ENABLED requires MQTT_FIRMWARE_COMPATIBLE=1; "
            "legacy firmware has no command-ID deduplication."
        )
    if settings.get("MQTT_COMMANDS_ENABLED") and not settings.get(
        "MQTT_APPLY_INBOUND_ENABLED"
    ):
        raise MqttConfigError(
            "MQTT_COMMANDS_ENABLED requires MQTT_APPLY_INBOUND_ENABLED=1; "
            "hardware acknowledgements cannot complete otherwise."
        )
    if settings.get("MQTT_DIRECT_PUBLISH_ENABLED") and not settings.get(
        "MQTT_FIRMWARE_COMPATIBLE"
    ):
        raise MqttConfigError(
            "MQTT_DIRECT_PUBLISH_ENABLED requires MQTT_FIRMWARE_COMPATIBLE=1."
        )
    if settings.get("MQTT_DIRECT_PUBLISH_ENABLED") and not settings.get(
        "MQTT_APPLY_INBOUND_ENABLED"
    ):
        raise MqttConfigError(
            "MQTT_DIRECT_PUBLISH_ENABLED requires MQTT_APPLY_INBOUND_ENABLED=1; "
            "hardware acknowledgements cannot complete otherwise."
        )
    if settings.get("MQTT_COMMAND_RETAIN"):
        raise MqttConfigError("Retained MQTT relay commands are prohibited.")
    if int(settings.get("MQTT_COMMAND_QOS") or 0) != 1:
        raise MqttConfigError("MQTT relay commands must use QoS 1.")
    if int(settings.get("MQTT_COMMAND_SCHEMA_VERSION") or 0) != 1:
        raise MqttConfigError("Only MQTT command schema version 1 is supported.")
    for key in (
        "MQTT_DISPATCH_POLL_SECONDS",
        "MQTT_DISPATCH_RETRY_SECONDS",
        "MQTT_DISPATCH_LEASE_SECONDS",
        "MQTT_DISPATCH_BATCH_SIZE",
        "MQTT_MAX_PUBLISH_ATTEMPTS",
        "MQTT_OBSERVED_AT_MAX_SKEW_SECONDS",
        "MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS",
        "MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS",
    ):
        if int(settings.get(key) or 0) < 1:
            raise MqttConfigError(f"{key} must be positive.")

    if not require_enabled:
        return True

    if not str(settings.get("MQTT_BROKER_HOST") or "").strip():
        raise MqttConfigError("MQTT_BROKER_HOST is required when MQTT is enabled.")
    if not str(settings.get("MQTT_BACKEND_USERNAME") or "").strip():
        raise MqttConfigError("MQTT_BACKEND_USERNAME is required when MQTT is enabled.")
    if not str(settings.get("MQTT_PASSWORD") or ""):
        raise MqttConfigError(
            "MQTT_BACKEND_PASSWORD is required when MQTT is enabled."
        )

    ca_path = str(settings.get("MQTT_CA_CERT_PATH") or "").strip()
    if not ca_path or not Path(ca_path).is_file():
        raise MqttConfigError("MQTT_CA_CERT_PATH must point to an existing CA file.")

    if not str(settings.get("MQTT_CLIENT_ID") or "").strip():
        raise MqttConfigError("MQTT_CLIENT_ID is required when MQTT is enabled.")

    minimum = int(settings.get("MQTT_RECONNECT_MIN_DELAY_SECONDS") or 0)
    maximum = int(settings.get("MQTT_RECONNECT_MAX_DELAY_SECONDS") or 0)
    if minimum < 1 or maximum < minimum:
        raise MqttConfigError("MQTT reconnect delays must be positive and ordered.")

    if int(settings.get("MQTT_MAX_PAYLOAD_BYTES") or 0) < 1:
        raise MqttConfigError("MQTT_MAX_PAYLOAD_BYTES must be positive.")
    return True


def redact_mqtt_config(settings):
    """Return log-safe diagnostics: no username, password, or payload values."""

    return {
        "mqtt_enabled": bool(settings.get("MQTT_ENABLED")),
        "mqtt_webhook_enabled": bool(settings.get("MQTT_WEBHOOK_ENABLED")),
        "mqtt_webhook_secret_set": bool(str(settings.get("MQTT_WEBHOOK_SECRET") or "")),
        "mqtt_commands_enabled": bool(settings.get("MQTT_COMMANDS_ENABLED")),
        "direct_publish_enabled": bool(settings.get("MQTT_DIRECT_PUBLISH_ENABLED")),
        "apply_inbound_enabled": bool(settings.get("MQTT_APPLY_INBOUND_ENABLED")),
        "broker_host": str(settings.get("MQTT_BROKER_HOST") or ""),
        "tls_port": int(settings.get("MQTT_TLS_PORT") or 0),
        "tls_verify": bool(settings.get("MQTT_TLS_VERIFY")),
        "username_set": bool(str(settings.get("MQTT_BACKEND_USERNAME") or "")),
        "password_set": bool(str(settings.get("MQTT_PASSWORD") or "")),
        "ca_cert_configured": bool(str(settings.get("MQTT_CA_CERT_PATH") or "")),
        "client_id_configured": bool(str(settings.get("MQTT_CLIENT_ID") or "")),
        "max_payload_bytes": int(settings.get("MQTT_MAX_PAYLOAD_BYTES") or 0),
        "command_retain": bool(settings.get("MQTT_COMMAND_RETAIN")),
        "command_qos": int(settings.get("MQTT_COMMAND_QOS") or 0),
        "command_schema_version": int(
            settings.get("MQTT_COMMAND_SCHEMA_VERSION") or 0
        ),
        "firmware_compatible": bool(settings.get("MQTT_FIRMWARE_COMPATIBLE")),
        "observed_at_max_skew_seconds": int(
            settings.get("MQTT_OBSERVED_AT_MAX_SKEW_SECONDS") or 0
        ),
        "dispatch_poll_seconds": int(
            settings.get("MQTT_DISPATCH_POLL_SECONDS") or 0
        ),
        "max_publish_attempts": int(
            settings.get("MQTT_MAX_PUBLISH_ATTEMPTS") or 0
        ),
        "direct_connect_timeout_seconds": int(
            settings.get("MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS") or 0
        ),
        "direct_publish_timeout_seconds": int(
            settings.get("MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS") or 0
        ),
    }


class Config:
    """Settings shared by every environment."""

    # Secret key: read from the .env file, never hardcode real secrets.
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-fallback-key")

    # SQLite locally; managed Postgres on Render via DATABASE_URL.
    SQLALCHEMY_DATABASE_URI = normalize_database_url(
        os.environ.get("DATABASE_URL")
    )

    # SQLAlchemy 2.x requires this flag to be set explicitly.
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Session security basics (Flask's built-in features).
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"

    # Set to 1 only when the site is served over HTTPS. The local HTTPS
    # helper uses its own certificate; cookies can stay non-secure there
    # because the certificate is self-signed and HTTP is still used for
    # desktop development.
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "0") == "1"

    # CSRF protection is implemented in app/security.py.
    CSRF_ENABLED = True

    # Reject oversized request bodies (QR payloads are under 1 KB).
    MAX_CONTENT_LENGTH = 1024 * 256

    # Pairing / device limits.
    MAX_OUTLETS_PER_USER = int(os.environ.get("MAX_OUTLETS_PER_USER", "16"))

    # Shared secret used by the ESP32 Network Handler when it calls the
    # machine-to-machine API. The environment variable always wins; the
    # fallback exists only for local development and must never be used
    # in production. ProductionConfig overrides this to fail closed (503)
    # when DEVICE_API_KEY is not set.
    DEVICE_API_KEY = (
        os.environ.get("DEVICE_API_KEY") or "dev-only-fallback-key-do-not-use-in-production"
    ).strip()

    # Self-registration QR links. PUBLIC_BASE_URL overrides automatic LAN
    # detection. Render injects RENDER_EXTERNAL_URL, so deployed QR codes point
    # at the public HTTPS address without hardcoding the service name.
    PUBLIC_BASE_URL = (
        os.environ.get("PUBLIC_BASE_URL")
        or os.environ.get("RENDER_EXTERNAL_URL")
        or ""
    ).strip() or None
    PUBLIC_PORT = int(os.environ.get("PUBLIC_PORT", os.environ.get("PORT", "5000")))

    # A device is shown as online only while its last heartbeat is fresh.
    DEVICE_HEARTBEAT_TIMEOUT_SECONDS = int(
        os.environ.get("DEVICE_HEARTBEAT_TIMEOUT_SECONDS", "60")
    )

    # Hardware UART evidence expires independently of network availability. A
    # relay control is allowed only while a CONNECTED report is newer than this
    # window. This preserves HTTP-only devices that never reported hardware
    # status, while preventing stale MQTT/HTTP hardware reports from enabling
    # physical outputs.
    HARDWARE_STATUS_FRESHNESS_SECONDS = _env_int(
        os.environ, "HARDWARE_STATUS_FRESHNESS_SECONDS", 60, 1, 3600
    )

    # Relay command TTL in seconds (how long a command stays pending).
    RELAY_COMMAND_TTL_SECONDS = int(
        os.environ.get("RELAY_COMMAND_TTL_SECONDS", "120")
    )

    # Maximum pending relay commands per outlet.
    MAX_PENDING_COMMANDS = int(
        os.environ.get("MAX_PENDING_COMMANDS", "10")
    )

    # Wi-Fi credential encryption key (separate from SECRET_KEY).
    # Falls back to SECRET_KEY if not set, but should be separate in production.
    WIFI_ENCRYPTION_KEY = os.environ.get("WIFI_ENCRYPTION_KEY", "")

    # Electricity rate in PHP per kWh for cost estimation on the dashboard.
    # Philippine average residential rate is approximately PHP 12-18/kWh.
    ELECTRICITY_RATE_PHP_KWH = float(
        os.environ.get("ELECTRICITY_RATE_PHP_KWH", "14.0")
    )

    # Phase 5.5.5 telemetry lifecycle. Firmware normally publishes every ~15 s
    # while a relay is ON, so 45 s tolerates dropped samples without presenting
    # an old ON-cycle reading as live. The initialization grace covers the
    # first sample after a confirmed ON transition.
    TELEMETRY_FRESHNESS_SECONDS = _env_int(
        os.environ, "TELEMETRY_FRESHNESS_SECONDS", 45, 1, 3600
    )
    TELEMETRY_INITIALIZING_GRACE_SECONDS = _env_int(
        os.environ, "TELEMETRY_INITIALIZING_GRACE_SECONDS", 15, 0, 300
    )

    # Application-level metadata shown on the About page.
    APP_NAME = "PowerAble"

    # Phase 2 MQTT transport. Values are additive and disabled by default;
    # create_app() never constructs an MQTT client or subscriber.
    _MQTT_SETTINGS = mqtt_settings_from_env()
    MQTT_ENABLED = _MQTT_SETTINGS["MQTT_ENABLED"]
    MQTT_WEBHOOK_ENABLED = _MQTT_SETTINGS["MQTT_WEBHOOK_ENABLED"]
    MQTT_WEBHOOK_SECRET = _MQTT_SETTINGS["MQTT_WEBHOOK_SECRET"]
    MQTT_COMMANDS_ENABLED = _MQTT_SETTINGS["MQTT_COMMANDS_ENABLED"]
    MQTT_DIRECT_PUBLISH_ENABLED = _MQTT_SETTINGS["MQTT_DIRECT_PUBLISH_ENABLED"]
    MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS = _MQTT_SETTINGS[
        "MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS"
    ]
    MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS = _MQTT_SETTINGS[
        "MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS"
    ]
    MQTT_APPLY_INBOUND_ENABLED = _MQTT_SETTINGS["MQTT_APPLY_INBOUND_ENABLED"]
    MQTT_BROKER_HOST = _MQTT_SETTINGS["MQTT_BROKER_HOST"]
    MQTT_TLS_PORT = _MQTT_SETTINGS["MQTT_TLS_PORT"]
    MQTT_WS_PORT = _MQTT_SETTINGS["MQTT_WS_PORT"]
    MQTT_BACKEND_USERNAME = _MQTT_SETTINGS["MQTT_BACKEND_USERNAME"]
    MQTT_PASSWORD = _MQTT_SETTINGS["MQTT_PASSWORD"]
    MQTT_CA_CERT_PATH = _MQTT_SETTINGS["MQTT_CA_CERT_PATH"]
    MQTT_TLS_VERIFY = _MQTT_SETTINGS["MQTT_TLS_VERIFY"]
    MQTT_CLIENT_ID = _MQTT_SETTINGS["MQTT_CLIENT_ID"]
    MQTT_KEEPALIVE_SECONDS = _MQTT_SETTINGS["MQTT_KEEPALIVE_SECONDS"]
    MQTT_RECONNECT_MIN_DELAY_SECONDS = _MQTT_SETTINGS[
        "MQTT_RECONNECT_MIN_DELAY_SECONDS"
    ]
    MQTT_RECONNECT_MAX_DELAY_SECONDS = _MQTT_SETTINGS[
        "MQTT_RECONNECT_MAX_DELAY_SECONDS"
    ]
    MQTT_MAX_PAYLOAD_BYTES = _MQTT_SETTINGS["MQTT_MAX_PAYLOAD_BYTES"]
    MQTT_AUDIT_RETENTION_SECONDS = _MQTT_SETTINGS["MQTT_AUDIT_RETENTION_SECONDS"]
    MQTT_OBSERVED_AT_MAX_SKEW_SECONDS = _MQTT_SETTINGS[
        "MQTT_OBSERVED_AT_MAX_SKEW_SECONDS"
    ]
    MQTT_TOPIC_PREFIX = _MQTT_SETTINGS["MQTT_TOPIC_PREFIX"]
    MQTT_COMMAND_QOS = _MQTT_SETTINGS["MQTT_COMMAND_QOS"]
    MQTT_COMMAND_RETAIN = _MQTT_SETTINGS["MQTT_COMMAND_RETAIN"]
    MQTT_COMMAND_SCHEMA_VERSION = _MQTT_SETTINGS["MQTT_COMMAND_SCHEMA_VERSION"]
    MQTT_FIRMWARE_COMPATIBLE = _MQTT_SETTINGS["MQTT_FIRMWARE_COMPATIBLE"]
    MQTT_DISPATCH_POLL_SECONDS = _MQTT_SETTINGS["MQTT_DISPATCH_POLL_SECONDS"]
    MQTT_DISPATCH_RETRY_SECONDS = _MQTT_SETTINGS["MQTT_DISPATCH_RETRY_SECONDS"]
    MQTT_MAX_PUBLISH_ATTEMPTS = _MQTT_SETTINGS["MQTT_MAX_PUBLISH_ATTEMPTS"]
    MQTT_DISPATCH_LEASE_SECONDS = _MQTT_SETTINGS["MQTT_DISPATCH_LEASE_SECONDS"]
    MQTT_DISPATCH_BATCH_SIZE = _MQTT_SETTINGS["MQTT_DISPATCH_BATCH_SIZE"]
    del _MQTT_SETTINGS

    # Authenticated dashboard SSE cadence. Command completion wakes streams
    # immediately within a process; this 500 ms fallback also converges when
    # the webhook and a long-lived SSE stream land on different workers.
    DASHBOARD_EVENT_POLL_SECONDS = max(
        0.25, float(os.environ.get("DASHBOARD_EVENT_POLL_SECONDS", "0.5"))
    )
    DASHBOARD_COMMAND_HISTORY_LIMIT = int(
        os.environ.get("DASHBOARD_COMMAND_HISTORY_LIMIT", "12")
    )


class DevelopmentConfig(Config):
    """Local development."""

    DEBUG = True


class TestingConfig(Config):
    """Isolated configuration for pytest."""

    TESTING = True
    DEBUG = False
    WTF_CSRF_ENABLED = False  # Flask-WTF is not used; kept for clarity.
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SERVER_NAME = "localhost"
    MAX_OUTLETS_PER_USER = 16
    # Deterministic, non-loopback address so QR assertions never depend on
    # the machine running the tests.
    PUBLIC_BASE_URL = "http://192.168.1.10:5000"
    PUBLIC_PORT = 5000
    DEVICE_HEARTBEAT_TIMEOUT_SECONDS = 60
    # Deterministic device key for tests; never used outside pytest.
    DEVICE_API_KEY = "test-device-key-do-not-use"
    # Valid Fernet key for Wi-Fi encryption tests (32-byte url-safe base64).
    WIFI_ENCRYPTION_KEY = "ZmFrZS1mZXJuZXQta2V5LWZvci10ZXN0aW5nLW9ubHk="
    # MQTT stays off even if a developer has MQTT variables in the environment.
    MQTT_ENABLED = False
    MQTT_WEBHOOK_ENABLED = False
    MQTT_WEBHOOK_SECRET = ""
    MQTT_COMMANDS_ENABLED = False
    MQTT_DIRECT_PUBLISH_ENABLED = False
    MQTT_APPLY_INBOUND_ENABLED = False
    MQTT_FIRMWARE_COMPATIBLE = False
    MQTT_PASSWORD = ""
    MQTT_CLIENT_ID = "powerable-test-shadow"
    DASHBOARD_EVENT_POLL_SECONDS = 0.5
    DASHBOARD_COMMAND_HISTORY_LIMIT = 12
    TELEMETRY_FRESHNESS_SECONDS = 45
    TELEMETRY_INITIALIZING_GRACE_SECONDS = 15


class ProductionConfig(Config):
    """Production settings.

    Required environment variables:

    * ``SECRET_KEY`` — long random value used to sign session cookies;
    * ``DATABASE_URL`` — Render Postgres connection string, or a SQLite path
      when ``ALLOW_SQLITE_IN_PRODUCTION=1`` (persistent-disk deployments).

    Recommended:

    * ``DEVICE_API_KEY`` — shared ESP32 secret (device routes return 503 when
      unset, so the API fails closed);
    * ``PUBLIC_BASE_URL`` — only needed for a custom domain. It otherwise
      falls back to Render's ``RENDER_EXTERNAL_URL``.
    """

    DEBUG = False

    # No development fallback in production: the device API stays closed
    # (503) until DEVICE_API_KEY is set in the server environment.
    DEVICE_API_KEY = (os.environ.get("DEVICE_API_KEY") or "").strip()

    # Render terminates TLS and forwards HTTP to Gunicorn. Secure cookies are
    # required in production; set SESSION_COOKIE_SECURE=0 only for a local
    # production-style smoke test over plain HTTP.
    SESSION_COOKIE_SECURE = (
        os.environ.get("SESSION_COOKIE_SECURE", "1") == "1"
    )
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    PREFERRED_URL_SCHEME = "https"

    # Trust one proxy hop (Render) for X-Forwarded-Proto / Host / For.
    TRUST_PROXY_HEADERS = True

    # Recycle connections before Render Postgres drops idle ones.
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }


# Simple mapping so the factory can pick a config by name.
config_by_name = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
}
