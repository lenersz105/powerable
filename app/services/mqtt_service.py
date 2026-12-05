"""Phase 2 MQTT transport service.

The worker always validates and records every inbound message. It applies
``ack``, ``state``, ``telemetry``, and ``availability`` only when
``MQTT_APPLY_INBOUND_ENABLED`` is explicitly set; otherwise it remains a
genuine shadow receiver. It publishes DB-backed relay command outbox rows only
when all active-dispatch gates pass.

A broker PUBACK is delivery evidence only. Only a valid hardware completion
ACK can mark a relay command completed; requested state is never displayed as
confirmed before that ACK.

The client uses paho-mqtt 2.x with ``CallbackAPIVersion.VERSION2`` and MQTT 5,
requires TLS certificate verification on port 8883, and reads the broker
password from configuration (ultimately ``MQTT_BACKEND_PASSWORD``). The
standalone worker and optional workerless web publisher use a long-lived client
per process. ``create_app()`` never creates a broker connection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import ssl
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from datetime import datetime, timedelta

from flask import current_app, has_app_context
from paho.mqtt import client as mqtt_client
from sqlalchemy import func, or_, update

from app.config import (
    mqtt_settings_from_env,
    redact_mqtt_config,
    validate_mqtt_config,
)
from app.extensions import db
from app.models import MqttDeviceIdentity, MqttInboundMessage, RelayCommand, SmartOutlet
from app.services.device_service import DeviceError, normalize_hardware_status
from app.services.qr_service import (
    QRFormatError,
    normalize_device_id,
    normalize_esp32_device_id,
)
from app.utils import utcnow

logger = logging.getLogger(__name__)

MQTT_SUBSCRIBE_SUFFIXES = ("ack", "state", "telemetry", "availability")
COMMAND_ID_PATTERN = re.compile(r"^rc-[A-Za-z0-9_-]{4,64}$")
MESSAGE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
MQTT_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")
WEBHOOK_HEADER = "X-PowerAble-Webhook-Secret"
WEBHOOK_USER_PROPERTY_KEY = "mqtt_username"
TELEMETRY_NUMERIC_KEYS = (
    "voltage",
    "current",
    "power_watts",
    "energy_kwh",
    "frequency",
    "power_factor",
)

# Stable audit reasons for schema-valid messages that must not be applied.
# Reception time is never an observation time for a retained message.
SHADOW_MODE_REASON = "shadow_mode"
RETAINED_MISSING_OBSERVED_AT = "retained_missing_observed_at"
RETAINED_ACK_NOT_ALLOWED = "retained_ack_not_allowed"
NETWORK_OBSERVATION_EXPIRED = "retained_network_observation_expired"
HARDWARE_OBSERVATION_EXPIRED = "retained_hardware_observation_expired"
OLD_AVAILABILITY_EVIDENCE = "availability_older_than_evidence"
OBSOLETE_LWT_SESSION = "obsolete_boot_lwt"


class MqttError(RuntimeError):
    """Base MQTT service error with a safe, loggable message."""


class MqttMessageError(MqttError):
    """A rejected inbound message with a short stable reason code."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class MqttWebhookError(MqttError):
    """A rejected HTTP envelope, before MQTT message validation begins."""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class MqttIdentityError(MqttError):
    """A refused MQTT identity mapping change from the installer CLI."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class MqttProcessResult:
    """Outcome of one inbound message; contains no payload data."""

    status: str
    accepted: bool = False
    reason: str | None = None
    message_type: str | None = None
    device_id: str | None = None
    outlet_id: int | None = None
    record_id: int | None = None
    duplicate: bool = False
    applied: bool = False
    # Static validation text for diagnostics (never payload values).
    detail: str | None = None


@dataclass
class MqttDiagnostics:
    """Redacted counters used by the worker log and health checks."""

    started_at: datetime | None = None
    connected: bool = False
    last_connect_at: datetime | None = None
    last_disconnect_at: datetime | None = None
    reconnect_count: int = 0
    messages_received: int = 0
    messages_validated: int = 0
    messages_applied: int = 0
    messages_rejected: int = 0
    duplicates: int = 0
    last_error: str | None = None
    last_error_code: str | None = None
    subscriptions: tuple[str, ...] = field(default_factory=tuple)

    def record_result(self, result):
        self.messages_received += 1
        if result.status == "validated":
            self.messages_validated += 1
            if result.applied:
                self.messages_applied += 1
        elif result.status == "duplicate":
            self.duplicates += 1
        else:
            self.messages_rejected += 1
        if result.reason and result.status != "validated":
            self.last_error_code = result.reason

    def snapshot(self, settings):
        payload = redact_mqtt_config(settings)
        payload.update(
            {
                "connected": self.connected,
                "started_at": self.started_at.isoformat() if self.started_at else None,
                "last_connect_at": (
                    self.last_connect_at.isoformat() if self.last_connect_at else None
                ),
                "last_disconnect_at": (
                    self.last_disconnect_at.isoformat()
                    if self.last_disconnect_at
                    else None
                ),
                "reconnect_count": self.reconnect_count,
                "messages_received": self.messages_received,
                "messages_validated": self.messages_validated,
                "messages_applied": self.messages_applied,
                "messages_rejected": self.messages_rejected,
                "duplicates": self.duplicates,
                "last_error_code": self.last_error_code,
                "subscriptions": list(self.subscriptions),
            }
        )
        return payload


def settings_from_mapping(mapping):
    """Overlay a config mapping onto safe MQTT defaults."""

    settings = mqtt_settings_from_env({})
    for key in settings:
        if key in mapping:
            settings[key] = mapping[key]
    return settings


def current_settings():
    """Read MQTT settings from the active app config, or env outside an app."""

    if has_app_context():
        return settings_from_mapping(current_app.config)
    return mqtt_settings_from_env()


_WEBHOOK_TRUE_VALUES = {"1", "true", "yes", "on"}
_WEBHOOK_FALSE_VALUES = {"0", "false", "no", "off", ""}


def _webhook_bool(value, field_name):
    """Parse one boolean supplied by the broker webhook envelope."""

    if isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _WEBHOOK_TRUE_VALUES:
            return True
        if normalized in _WEBHOOK_FALSE_VALUES:
            return False
    raise MqttWebhookError(
        f"invalid_{field_name}", f"{field_name} must be a boolean value."
    )


def _webhook_retain(envelope):
    """Read retained metadata from the known EMQX envelope locations."""

    sources = []
    for key in ("retain", "retained"):
        if key in envelope:
            sources.append((key, envelope[key]))
    flags = envelope.get("flags")
    if flags is not None:
        if not isinstance(flags, dict):
            raise MqttWebhookError(
                "invalid_flags", "Webhook flags must be a JSON object."
            )
        if "retain" in flags:
            sources.append(("flags.retain", flags["retain"]))

    values = [_webhook_bool(value, key.replace(".", "_")) for key, value in sources]
    if values and any(value != values[0] for value in values):
        raise MqttWebhookError(
            "conflicting_retain_metadata",
            "Webhook retain metadata fields disagree.",
        )
    return values[0] if values else False


def _webhook_transport_timestamp(envelope):
    """Validate broker timestamp metadata without treating it as evidence."""

    if "timestamp" not in envelope:
        return None
    value = envelope["timestamp"]
    if isinstance(value, bool):
        raise MqttWebhookError(
            "invalid_timestamp", "Webhook timestamp must be numeric or text."
        )
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise MqttWebhookError(
                "invalid_timestamp", "Webhook timestamp must be finite."
            )
        return value
    if isinstance(value, str) and value.strip() and len(value) <= 64:
        return value.strip()
    raise MqttWebhookError(
        "invalid_timestamp", "Webhook timestamp must be numeric or text."
    )


def process_webhook_envelope(envelope, settings=None):
    """Adapt one authenticated EMQX HTTP envelope to the shared MQTT pipeline.

    Only broker-supplied metadata is trusted for identity: ``username`` is
    injected as a User Property so an untrusted payload field with the same
    name cannot override it. MQTT transport flags are enabled only in a copied
    settings mapping; outbound MQTT command dispatch stays forced off.
    """

    settings = dict(settings or current_settings())
    if not settings.get("MQTT_WEBHOOK_ENABLED"):
        return MqttProcessResult(status="disabled", reason="webhook_disabled")
    if not str(settings.get("MQTT_WEBHOOK_SECRET") or "").strip():
        return MqttProcessResult(
            status="rejected", reason="webhook_secret_not_configured"
        )

    if not isinstance(envelope, dict):
        raise MqttWebhookError(
            "invalid_envelope", "Webhook body must be a JSON object."
        )

    topic = envelope.get("topic")
    if not isinstance(topic, str) or not topic.strip() or len(topic) > 512:
        raise MqttWebhookError("invalid_topic", "Webhook topic is missing or invalid.")

    username = envelope.get("username")
    if not isinstance(username, str):
        raise MqttWebhookError(
            "invalid_username", "Broker username is missing or invalid."
        )
    username = username.strip()
    if (
        not username
        or username.lower() == "undefined"
        or len(username) > 128
        or not MQTT_USERNAME_PATTERN.fullmatch(username)
    ):
        raise MqttWebhookError(
            "invalid_username", "Broker username is missing or invalid."
        )

    clientid = envelope.get("clientid")
    if clientid is not None and (
        not isinstance(clientid, str) or len(clientid) > 256
    ):
        raise MqttWebhookError(
            "invalid_clientid", "Webhook client ID must be text."
        )

    payload = envelope.get("payload")
    if isinstance(payload, dict):
        try:
            raw_payload = json.dumps(
                payload, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise MqttWebhookError(
                "invalid_payload", "Webhook payload is not valid JSON."
            ) from exc
    elif isinstance(payload, str):
        raw_payload = payload.encode("utf-8")
    else:
        raise MqttWebhookError(
            "invalid_payload", "Webhook payload must be a JSON object or text."
        )

    qos = envelope.get("qos", 0)
    if isinstance(qos, bool) or not isinstance(qos, int) or qos not in (0, 1, 2):
        raise MqttWebhookError("invalid_qos", "Webhook QoS must be 0, 1, or 2.")

    retained = _webhook_retain(envelope)
    # Transport timestamp is validated for shape but never promoted to an
    # observation time: payload observed_at and receive time remain authoritative.
    _webhook_transport_timestamp(envelope)

    # A webhook is its own transport. Enable processing only inside this copy,
    # and force outbound command dispatch off even if worker flags are enabled.
    # ACK completion authorization is derived from the deployment's real
    # command mode before it is zeroed: both the standalone worker
    # (MQTT_COMMANDS_ENABLED) and workerless direct publish
    # (MQTT_DIRECT_PUBLISH_ENABLED) produce commands whose hardware ACKs must
    # be accepted. Dropping the worker flag here rejected every ACK as
    # ``commands_disabled`` on worker deployments. This copy is never used by
    # prepare_command_dispatch() or any publish path, so the webhook still
    # cannot enable outbound MQTT delivery.
    direct_ack_enabled = bool(settings.get("MQTT_DIRECT_PUBLISH_ENABLED"))
    worker_ack_enabled = bool(settings.get("MQTT_COMMANDS_ENABLED"))
    firmware_for_ack = bool(settings.get("MQTT_FIRMWARE_COMPATIBLE"))
    settings["MQTT_ENABLED"] = True
    settings["MQTT_APPLY_INBOUND_ENABLED"] = True
    settings["MQTT_COMMANDS_ENABLED"] = False
    settings["MQTT_DIRECT_PUBLISH_ENABLED"] = direct_ack_enabled
    settings["MQTT_ACK_COMPLETION_ENABLED"] = bool(
        (worker_ack_enabled or direct_ack_enabled) and firmware_for_ack
    )
    settings["MQTT_FIRMWARE_COMPATIBLE"] = firmware_for_ack
    settings["MQTT_COMMAND_RETAIN"] = False
    try:
        validate_mqtt_config(settings, require_enabled=False)
    except MqttConfigError as exc:
        raise MqttWebhookError(
            "webhook_misconfigured",
            "MQTT webhook configuration is not valid.",
            status=503,
        ) from exc

    properties = SimpleNamespace(
        UserProperty=((WEBHOOK_USER_PROPERTY_KEY, username),)
    )
    return process_inbound_message(
        topic.strip(),
        raw_payload,
        username=username,
        properties=properties,
        settings=settings,
        qos=qos,
        retained=retained,
    )


def configure_device_mqtt_identity(device_id, mqtt_username, session=None):
    """Create or confirm one inbound-only MQTT identity, idempotently.

    This installer helper never creates an outlet, changes ownership, or
    enables active command dispatch. Conflicting mappings are refused rather
    than silently reassigned.
    """

    session = session or db.session
    try:
        normalized_device_id = normalize_esp32_device_id(device_id)
    except QRFormatError as exc:
        raise MqttIdentityError(
            "invalid_device_id", "Device ID format is not valid."
        ) from exc

    username = str(mqtt_username or "").strip()
    if (
        not username
        or len(username) > 128
        or not MQTT_USERNAME_PATTERN.fullmatch(username)
    ):
        raise MqttIdentityError(
            "invalid_mqtt_username", "MQTT username is missing or invalid."
        )

    outlet = session.scalar(
        db.select(SmartOutlet).filter_by(device_uid=normalized_device_id)
    )
    if outlet is None or not outlet.is_registered:
        raise MqttIdentityError(
            "device_not_registered",
            "Device must be registered before an MQTT identity is mapped.",
        )

    by_username = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(mqtt_username=username)
    )
    by_device = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(
            outlet_id=outlet.id, device_id=normalized_device_id
        )
    )
    if by_username is not None and by_device is not None and by_username.id != by_device.id:
        raise MqttIdentityError(
            "identity_conflict",
            "Device ID and MQTT username already map to different identities.",
        )
    if by_username is not None and (
        by_username.outlet_id != outlet.id
        or by_username.device_id != normalized_device_id
    ):
        raise MqttIdentityError(
            "identity_conflict",
            "MQTT username is already mapped to another device.",
        )
    if by_device is not None and by_device.mqtt_username != username:
        raise MqttIdentityError(
            "identity_conflict",
            "Device is already mapped to another MQTT username.",
        )

    if by_username is not None:
        identity = by_username
        created = False
    elif by_device is not None:
        identity = by_device
        created = False
    else:
        identity = MqttDeviceIdentity(
            outlet_id=outlet.id,
            device_id=normalized_device_id,
            mqtt_username=username,
        )
        session.add(identity)
        created = True

    identity.enabled = True
    identity.active_dispatch_enabled = False
    identity.updated_at = utcnow()
    session.commit()
    return identity, created


def inspect_device_mqtt_identity(device_id, mqtt_username, session=None):
    """Read-only summary of one device/username mapping.

    This helper never creates, updates, or deletes rows. It is used by the
    installer CLI so production can verify an identity before deciding whether
    to run the idempotent configure command.
    """

    session = session or db.session
    summary = {
        "device_id": None,
        "mqtt_username_set": False,
        "outlet_id": None,
        "registered": False,
        "identity_id": None,
        "identity_enabled": False,
        "active_dispatch_enabled": False,
        "status": "invalid_input",
    }
    try:
        normalized_device_id = normalize_esp32_device_id(device_id)
    except QRFormatError:
        return summary
    summary["device_id"] = normalized_device_id

    username = str(mqtt_username or "").strip()
    if (
        not username
        or len(username) > 128
        or not MQTT_USERNAME_PATTERN.fullmatch(username)
    ):
        return summary
    summary["mqtt_username_set"] = True

    outlet = session.scalar(
        db.select(SmartOutlet).filter_by(device_uid=normalized_device_id)
    )
    if outlet is not None:
        summary["outlet_id"] = outlet.id
        summary["registered"] = bool(outlet.is_registered)

    by_username = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(mqtt_username=username)
    )
    by_device = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(
            outlet_id=outlet.id if outlet is not None else -1,
            device_id=normalized_device_id,
        )
    )
    if by_username is not None and by_device is not None and by_username.id != by_device.id:
        summary["status"] = "identity_conflict"
        return summary
    if by_username is not None and (
        outlet is None
        or by_username.outlet_id != outlet.id
        or by_username.device_id != normalized_device_id
    ):
        summary["status"] = "identity_conflict"
        return summary
    if by_device is not None and by_device.mqtt_username != username:
        summary["status"] = "identity_conflict"
        return summary

    identity = by_username or by_device
    if outlet is None or not outlet.is_registered:
        summary["status"] = "device_not_registered"
        return summary
    if identity is None:
        summary["status"] = "missing_identity"
        return summary

    summary["identity_id"] = identity.id
    summary["identity_enabled"] = bool(identity.enabled)
    summary["active_dispatch_enabled"] = bool(identity.active_dispatch_enabled)
    summary["status"] = "ready" if identity.enabled else "identity_disabled"
    return summary


def enable_device_command_dispatch(device_id, mqtt_username, session=None):
    """Explicitly opt one verified device identity into MQTT command delivery.

    This installer helper is idempotent. It never creates a mapping, changes
    ownership, or enables the global environment gates; those remain separate
    deployment decisions. An unknown or conflicting mapping is refused.
    """

    session = session or db.session
    summary = inspect_device_mqtt_identity(device_id, mqtt_username, session=session)
    if summary["status"] == "invalid_input":
        raise MqttIdentityError(
            "invalid_input", "Device ID or MQTT username is missing or invalid."
        )
    if summary["status"] == "device_not_registered":
        raise MqttIdentityError(
            "device_not_registered",
            "Device must be registered before command dispatch is enabled.",
        )
    if summary["status"] == "missing_identity":
        raise MqttIdentityError(
            "missing_identity",
            "Configure the MQTT identity before enabling command dispatch.",
        )
    if summary["status"] == "identity_conflict":
        raise MqttIdentityError(
            "identity_conflict", "Device ID and MQTT username mapping conflict."
        )
    if not summary["identity_enabled"]:
        raise MqttIdentityError(
            "identity_disabled", "The MQTT identity is disabled."
        )

    identity = session.get(MqttDeviceIdentity, summary["identity_id"])
    if identity is None:  # pragma: no cover - inspect() just resolved this row
        raise MqttIdentityError("missing_identity", "MQTT identity no longer exists.")
    if not identity.active_dispatch_enabled:
        identity.active_dispatch_enabled = True
        identity.updated_at = utcnow()
        session.commit()
    return identity, not summary["active_dispatch_enabled"]


def _redact_text(value, settings=None):
    """Remove credentials and secret-like assignments from diagnostic text."""

    text = str(value or "")
    settings = settings or current_settings()
    for secret in (
        settings.get("MQTT_PASSWORD"),
        settings.get("MQTT_BACKEND_USERNAME"),
    ):
        if secret:
            text = text.replace(str(secret), "[REDACTED]")
    text = re.sub(
        r"(?i)(password|passwd|pwd|secret|token|api[_-]?key)\s*[:=]\s*\S+",
        r"\1=[REDACTED]",
        text,
    )
    return text[:300]


def build_subscription_filters(prefix=None, settings=None):
    """Return the four additive inbound subscription filters."""

    prefix = (prefix or (settings or {}).get("MQTT_TOPIC_PREFIX") or "powerable/devices").strip("/")
    return [f"{prefix}/+/{suffix}" for suffix in MQTT_SUBSCRIBE_SUFFIXES]


def _checked_device_id(value):
    """Normalize a device ID and reject MQTT wildcards explicitly."""

    if not isinstance(value, str) or "+" in value or "#" in value:
        raise MqttMessageError("invalid_device_id", "Invalid device ID in topic.")
    try:
        return normalize_device_id(value)
    except QRFormatError:
        raise MqttMessageError("invalid_device_id", "Invalid device ID in topic.")


def parse_inbound_topic(topic, settings=None):
    """Parse an inbound topic into ``(exact_device_id, message_type)``."""

    if not isinstance(topic, str):
        raise MqttMessageError("invalid_topic", "MQTT topic must be a string.")
    prefix = ((settings or {}).get("MQTT_TOPIC_PREFIX") or "powerable/devices").strip("/")
    expected = prefix.split("/")
    parts = topic.split("/")
    if len(parts) != len(expected) + 2 or parts[: len(expected)] != expected:
        raise MqttMessageError("invalid_topic", "Unrecognized MQTT topic pattern.")
    raw_device_id = parts[len(expected)]
    if "+" in raw_device_id or "#" in raw_device_id:
        raise MqttMessageError("invalid_topic", "Wildcards are not valid inbound device IDs.")
    device_id = _checked_device_id(raw_device_id)
    message_type = parts[-1]
    if message_type not in MQTT_SUBSCRIBE_SUFFIXES:
        raise MqttMessageError("unsupported_message_type", "Unsupported MQTT message type.")
    return device_id, message_type


def build_command_topic(device_id, settings=None):
    """Build the exact publish topic for a command; wildcards are forbidden."""

    prefix = ((settings or {}).get("MQTT_TOPIC_PREFIX") or "powerable/devices").strip("/")
    exact_id = _checked_device_id(device_id)
    return f"{prefix}/{exact_id}/command"


def _payload_bytes(payload):
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, bytearray):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raise MqttMessageError("invalid_payload", "MQTT payload must be bytes or text.")
    return raw


def _reject_json_constant(value):
    raise ValueError(f"Non-finite JSON value rejected: {value}")


def _ensure_finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Non-finite number in MQTT payload.")
    if isinstance(value, dict):
        for child in value.values():
            _ensure_finite(child)
    elif isinstance(value, list):
        for child in value:
            _ensure_finite(child)


def parse_json_payload(payload, max_bytes=None):
    """Parse a bounded UTF-8 JSON object payload."""

    raw = _payload_bytes(payload)
    limit = int(max_bytes or current_settings().get("MQTT_MAX_PAYLOAD_BYTES") or 16384)
    if not raw:
        raise MqttMessageError("empty_payload", "MQTT payload is empty.")
    if len(raw) > limit:
        raise MqttMessageError("payload_too_large", "MQTT payload exceeds the size limit.")
    try:
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        _ensure_finite(data)
    except (UnicodeDecodeError, ValueError, TypeError):
        raise MqttMessageError("invalid_payload", "MQTT payload is not valid JSON.")
    if not isinstance(data, dict):
        raise MqttMessageError("invalid_payload", "MQTT payload must be a JSON object.")
    return data, hashlib.sha256(raw).hexdigest()


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _socket_number(value):
    if not _is_int(value) or value not in (1, 2, 3):
        raise MqttMessageError("invalid_socket", "socket must be 1, 2, or 3.")
    return value


def _finite_number(data, key, required=False):
    value = data.get(key)
    if value is None:
        if required:
            raise MqttMessageError("invalid_payload", f"{key} is required.")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise MqttMessageError("invalid_payload", f"{key} must be a number.")
    value = float(value)
    if not math.isfinite(value):
        raise MqttMessageError("invalid_payload", f"{key} must be finite.")
    return value


def _string_field(data, key, max_length, required=False):
    value = data.get(key)
    if value is None:
        if required:
            raise MqttMessageError("invalid_payload", f"{key} is required.")
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise MqttMessageError("invalid_payload", f"{key} is invalid.")
    return value.strip()


def _optional_connectivity_choice(data, key, allowed):
    """Strictly validate an optional lowercase connectivity enum."""

    if key not in data:
        return None
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise MqttMessageError("invalid_connectivity", f"{key} must be text.")
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized not in allowed:
        raise MqttMessageError(
            "invalid_connectivity",
            f"{key} must be one of: {', '.join(allowed)}.",
        )
    return normalized


def _optional_hardware_status(data):
    """Validate explicit hardware status; never infer it from availability."""

    if "hardware_status" not in data and "hardware_connected" not in data:
        return None

    status = None
    if "hardware_status" in data:
        try:
            status = normalize_hardware_status(
                data["hardware_status"], "hardware_status"
            )
        except DeviceError as exc:
            raise MqttMessageError("invalid_connectivity", exc.message) from exc

    if "hardware_connected" in data:
        legacy = data["hardware_connected"]
        if not isinstance(legacy, bool):
            raise MqttMessageError(
                "invalid_connectivity", "hardware_connected must be true or false."
            )
        legacy_status = "CONNECTED" if legacy else "DISCONNECTED"
        if status is not None and status != legacy_status:
            raise MqttMessageError(
                "invalid_connectivity",
                "hardware_status conflicts with hardware_connected.",
            )
        status = legacy_status
    return status


def _observed_at(data, settings=None, received_at=None, clamp_future=False):
    """Parse optional hardware-observed time into naive UTC.

    Device clocks are not trusted. An implausibly future timestamp is rejected
    before it can be stored and block legitimate later reports. The reference
    clock is the single receive instant supplied by the caller when available.

    ``clamp_future`` is used for ACK messages: the device clock is evidence of
    when hardware observed the change, never proof that the ACK is invalid.
    A skewed clock is discarded (``None``) so command completion can proceed on
    broker receive time instead of rejecting a genuine hardware confirmation.
    """

    value = data.get("observed_at")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise MqttMessageError("invalid_payload", "observed_at is invalid.")
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise MqttMessageError("invalid_payload", "observed_at is not ISO 8601.")
    if parsed.tzinfo is not None:
        offset = parsed.utcoffset()
        if offset is None:
            raise MqttMessageError("invalid_payload", "observed_at has no UTC offset.")
        parsed = (parsed - offset).replace(tzinfo=None)

    tolerance = int(
        (settings or current_settings()).get("MQTT_OBSERVED_AT_MAX_SKEW_SECONDS") or 60
    )
    reference = received_at or utcnow()
    if parsed > reference + timedelta(seconds=tolerance):
        if clamp_future:
            return None
        raise MqttMessageError(
            "future_observed_at", "observed_at is too far in the future."
        )
    return parsed


def validate_payload_schema(
    message_type, data, topic_device_id, settings=None, received_at=None
):
    """Validate one payload and return a small normalized dict."""

    if not isinstance(data, dict):
        raise MqttMessageError("invalid_payload", "MQTT payload must be an object.")

    version = data.get("schema_version", 1)
    if not _is_int(version) or version != 1:
        raise MqttMessageError("unsupported_schema", "Only schema_version 1 is supported.")

    message_id = _string_field(data, "message_id", 128)
    if message_id and not MESSAGE_ID_PATTERN.match(message_id):
        raise MqttMessageError("invalid_message_id", "message_id format is invalid.")

    claimed_device_id = data.get("device_id")
    if claimed_device_id is not None:
        if _checked_device_id(claimed_device_id) != topic_device_id:
            raise MqttMessageError(
                "device_id_mismatch", "Payload device_id does not match the topic."
            )

    mqtt_username = _string_field(data, "mqtt_username", 128)
    observed_at = _observed_at(
        data,
        settings,
        received_at=received_at,
        # ACK ordering uses broker receive time; a skewed device clock must
        # never reject genuine completion evidence.
        clamp_future=(message_type == "ack"),
    )
    normalized = {
        "schema_version": version,
        "message_id": message_id,
        "device_id": topic_device_id,
        "mqtt_username": mqtt_username,
        "observed_at": observed_at,
    }

    if message_type == "ack":
        command_id = _string_field(data, "command_id", 64, required=True)
        if not COMMAND_ID_PATTERN.match(command_id):
            raise MqttMessageError("invalid_command_id", "command_id format is invalid.")
        status = data.get("status", "acknowledged")
        if status not in ("acknowledged", "completed", "failed"):
            raise MqttMessageError("invalid_payload", "Invalid ack status.")
        reported = data.get("reported_states", [])
        if not isinstance(reported, list) or len(reported) > 3:
            raise MqttMessageError("invalid_payload", "reported_states must be a small list.")
        normalized_reported = []
        for item in reported:
            if not isinstance(item, dict):
                raise MqttMessageError("invalid_payload", "Invalid reported state entry.")
            socket_number = _socket_number(
                item.get("socket", item.get("socket_number"))
            )
            if item.get("state") not in ("on", "off"):
                raise MqttMessageError("invalid_payload", "Invalid reported relay state.")
            normalized_reported.append(
                {"socket": socket_number, "state": item["state"]}
            )
        reason = _string_field(data, "reason", 200)
        if status == "completed" and not normalized_reported:
            raise MqttMessageError(
                "missing_completion_evidence",
                "A completed ACK requires reported_states.",
            )
        normalized.update(
            {
                "command_id": command_id,
                "status": status,
                "reported_states": normalized_reported,
                "reason": reason,
            }
        )

    elif message_type == "state":
        socket_number = _socket_number(data.get("socket", data.get("socket_number")))
        state = data.get("state")
        if state not in ("on", "off"):
            raise MqttMessageError("invalid_payload", "state must be 'on' or 'off'.")
        normalized.update({"socket": socket_number, "state": state})

    elif message_type == "telemetry":
        socket_number = _socket_number(data.get("socket", data.get("socket_number")))
        values = {
            key: _finite_number(data, key) for key in TELEMETRY_NUMERIC_KEYS
        }
        if not any(value is not None for value in values.values()):
            raise MqttMessageError("invalid_payload", "Telemetry needs at least one reading.")
        if values["voltage"] is not None and not 0 <= values["voltage"] <= 500:
            raise MqttMessageError("out_of_range", "voltage is out of range.")
        if values["current"] is not None and not 0 <= values["current"] <= 100:
            raise MqttMessageError("out_of_range", "current is out of range.")
        if values["power_watts"] is not None and not 0 <= values["power_watts"] <= 50000:
            raise MqttMessageError("out_of_range", "power_watts is out of range.")
        normalized.update({"socket": socket_number, **values})

    elif message_type == "availability":
        status = data.get("status")
        if status not in ("online", "offline"):
            raise MqttMessageError("invalid_payload", "status must be 'online' or 'offline'.")
        boot_id = _string_field(data, "boot_id", 64)
        reason = _string_field(data, "reason", 200)
        hardware_status = _optional_hardware_status(data)
        network_mode = _optional_connectivity_choice(
            data, "network_mode", ("online", "offline")
        )
        connection_type = _optional_connectivity_choice(
            data, "connection_type", ("router", "access_point")
        )
        normalized.update(
            {
                "status": status,
                "boot_id": boot_id,
                "reason": reason,
                "hardware_status": hardware_status,
                "network_mode": network_mode,
                "connection_type": connection_type,
            }
        )

    else:
        raise MqttMessageError("unsupported_message_type", "Unsupported MQTT message type.")

    return normalized


def _extract_broker_username(data, properties):
    """Prefer a broker-injected MQTT v5 User Property over a claimed payload value."""

    user_properties = getattr(properties, "UserProperty", None) or []
    if isinstance(user_properties, tuple) and len(user_properties) == 2 and isinstance(
        user_properties[0], str
    ):
        user_properties = [user_properties]
    for item in user_properties:
        try:
            key, value = item
        except (TypeError, ValueError):
            continue
        if str(key).lower() in {"mqtt_username", "username"}:
            return str(value).strip()
    return data.get("mqtt_username")


def validate_authorization(topic_device_id, mqtt_username, session=None, settings=None):
    """Require a mapped, enabled identity bound to a registered exact device."""

    session = session or db.session
    if not isinstance(mqtt_username, str) or not mqtt_username.strip():
        raise MqttMessageError("missing_identity", "MQTT username is required.")
    mqtt_username = mqtt_username.strip()
    if len(mqtt_username) > 128:
        raise MqttMessageError("invalid_identity", "MQTT username is too long.")

    identity = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(mqtt_username=mqtt_username)
    )
    if identity is None:
        raise MqttMessageError("unknown_identity", "MQTT username is not authorized.")
    if not identity.enabled:
        raise MqttMessageError("identity_disabled", "MQTT identity is disabled.")

    outlet = session.get(SmartOutlet, identity.outlet_id)
    if outlet is None:
        raise MqttMessageError("unknown_device", "Mapped outlet no longer exists.")
    if not outlet.is_registered:
        raise MqttMessageError("not_registered", "Device is not registered.")

    allowed_ids = {
        _checked_device_id(value)
        for value in (
            outlet.device_uid,
            outlet.hardware_esp32_id,
            outlet.network_esp32_id,
            identity.device_id,
        )
        if value
    }
    if topic_device_id not in allowed_ids or _checked_device_id(identity.device_id) != topic_device_id:
        raise MqttMessageError(
            "identity_mismatch", "MQTT identity does not match the topic device."
        )
    return outlet, identity


def _dedupe_key(
    data,
    payload_hash,
    topic_device_id,
    mqtt_username,
    message_type,
    status="validated",
    reason=None,
):
    """Scope dedupe to a device, identity, and message type.

    A bare ``message_id`` is not globally unique: two outlets may legitimately
    send ``msg-1``. Rejections are keyed by the exact payload and reason so a
    corrected retry with the same message ID is not silently discarded.
    """

    scope = f"{topic_device_id}|{mqtt_username}|{message_type}"
    if status == "rejected":
        raw = f"rejected|{scope}|{payload_hash}|{reason or ''}".encode("utf-8")
        return "rej:" + hashlib.sha256(raw).hexdigest()
    if data.get("message_id"):
        raw = f"id|{scope}|{data['message_id']}".encode("utf-8")
        return "msg:" + hashlib.sha256(raw).hexdigest()
    raw = f"{scope}|{payload_hash}".encode("utf-8")
    return "hash:" + hashlib.sha256(raw).hexdigest()


def _record_inbound(
    topic,
    topic_device_id,
    message_type,
    payload_hash,
    data,
    qos,
    retained,
    status,
    reason,
    outlet,
    identity,
    observed_at=None,
):
    """Insert or count one redacted audit row; never store the payload."""

    dedupe_key = _dedupe_key(
        data,
        payload_hash,
        topic_device_id,
        data.get("mqtt_username") or "",
        message_type,
        status=status,
        reason=reason,
    )
    existing = db.session.scalar(
        db.select(MqttInboundMessage).filter_by(
            outlet_id=outlet.id if outlet else None,
            dedupe_key=dedupe_key,
        )
    )
    if existing is not None:
        if status == "validated":
            existing.duplicate_count = (existing.duplicate_count or 0) + 1
            existing.status = "duplicate"
            existing.reason = "duplicate_message"
            db.session.commit()
            return existing, True
        return existing, False

    record = MqttInboundMessage(
        outlet_id=outlet.id if outlet else None,
        identity_id=identity.id if identity else None,
        dedupe_key=dedupe_key[:128],
        message_id=(data.get("message_id") or None),
        topic=topic[:255],
        message_type=message_type,
        device_id=topic_device_id,
        observed_at=observed_at,
        payload_sha256=payload_hash,
        qos=int(qos or 0),
        retained=bool(retained),
        status=status,
        reason=(reason or None),
        processed_at=utcnow(),
    )
    db.session.add(record)
    db.session.commit()
    return record, False


def _release_inbound_claim(record_id):
    """Release a validated audit claim whose operational apply did not finish.

    The claim is committed before processing so concurrent QoS 1 redeliveries
    cannot both apply. If processing fails, removing it allows the same valid
    message to be retried instead of becoming a permanent duplicate.
    """

    if record_id is None:
        return
    db.session.rollback()
    record = db.session.get(MqttInboundMessage, record_id)
    if record is not None:
        db.session.delete(record)
        db.session.commit()


def _mark_inbound_not_applied(record, reason):
    """Keep a validated audit row and record why it was not applied.

    The message passed schema validation and deduplication, so it stays
    ``validated``. Its reason is the exact safety decision that prevented an
    operational change; this is distinct from a rejected malformed message.
    """

    if record is None:
        return
    record.reason = str(reason)[:120]
    db.session.commit()


def _is_lwt_offline(normalized, message_type):
    """Identify a genuine offline LWT, which need not carry a disconnect time."""

    return (
        message_type == "availability"
        and normalized.get("status") == "offline"
        and (normalized.get("reason") or "").lower() == "lwt"
    )


def _effective_observation(observed_at, received_at, retained=False, allow_receive=False):
    """Cap an accepted observation at the broker receive instant.

    Reception time is only substituted when an authenticated live message (or
    a genuine LWT) could not carry an observation time. It is never used to
    promote a retained online/state/telemetry replay. Accepted device clock
    skew is audit evidence only.
    """

    effective_at = observed_at
    if effective_at is None and (not retained or allow_receive):
        effective_at = received_at
    if effective_at is not None and effective_at > received_at:
        effective_at = received_at
    return effective_at


def _inbound_skip_reason(
    normalized, message_type, outlet, settings, retained, received_at
):
    """Return a stable reason when a validated message must not be applied.

    This gate runs after authorization, schema validation, and deduplication
    but before any device or relay service mutates state. Retained messages use
    their real ``observed_at`` value; reception time is only valid evidence for
    a live, non-retained LWT that could not have carried a disconnect time.
    """

    if not settings.get("MQTT_APPLY_INBOUND_ENABLED"):
        return SHADOW_MODE_REASON
    if retained and message_type == "ack":
        return RETAINED_ACK_NOT_ALLOWED

    observed_at = normalized.get("observed_at")
    if (
        retained
        and observed_at is None
        and not _is_lwt_offline(normalized, message_type)
    ):
        return RETAINED_MISSING_OBSERVED_AT
    # A live LWT (and a broker-retained LWT with reason=lwt) cannot report the
    # unexpected disconnect time. Broker reception is its only evidence; it is
    # never used to refresh a retained online observation.
    effective_at = _effective_observation(
        observed_at,
        received_at,
        retained=retained,
        allow_receive=_is_lwt_offline(normalized, message_type),
    )

    if message_type != "availability":
        # Retained state/telemetry use their real observation timestamp in the
        # service's newer-data-wins check. They never touch connectivity.
        return None

    status = normalized["status"]
    boot_id = normalized.get("boot_id")
    if (
        boot_id
        and outlet.mqtt_last_boot_id
        and boot_id != outlet.mqtt_last_boot_id
        and status == "offline"
    ):
        return OBSOLETE_LWT_SESSION
    if (
        outlet.mqtt_availability_at is not None
        and effective_at < outlet.mqtt_availability_at
    ):
        return OLD_AVAILABILITY_EVIDENCE

    if not retained or status != "online":
        return None

    age_seconds = (received_at - effective_at).total_seconds()
    if age_seconds > outlet.heartbeat_timeout_seconds:
        return NETWORK_OBSERVATION_EXPIRED
    if (
        normalized.get("hardware_status") is not None
        and age_seconds > outlet.hardware_status_freshness_seconds
    ):
        return HARDWARE_OBSERVATION_EXPIRED
    return None


def _service_not_applied_reason(message_type):
    """Audit reason when a service legitimately declines a valid report."""

    return {
        "ack": "ack_not_applied",
        "state": "state_not_newer",
        "telemetry": "telemetry_not_newer",
        "availability": "availability_not_applied",
    }.get(message_type, "not_applied")


def process_inbound_message(
    topic,
    payload,
    username=None,
    properties=None,
    settings=None,
    qos=0,
    retained=False,
):
    """Validate, authorize, dedupe, and apply one authenticated MQTT message."""

    settings = settings or current_settings()
    if not settings.get("MQTT_ENABLED"):
        return MqttProcessResult(
            status="disabled", accepted=False, reason="mqtt_disabled"
        )
    validate_mqtt_config(settings, require_enabled=False)

    outlet = None
    identity = None
    topic_device_id = None
    message_type = None
    payload_hash = ""
    data = {}
    received_at = utcnow()
    try:
        topic_device_id, message_type = parse_inbound_topic(topic, settings)
        data, payload_hash = parse_json_payload(
            payload, settings.get("MQTT_MAX_PAYLOAD_BYTES")
        )
        claimed_username = _extract_broker_username(data, properties) or username
        outlet, identity = validate_authorization(
            topic_device_id, claimed_username, settings=settings
        )
        # mqtt_username may arrive only as a broker User Property, not in JSON.
        data["mqtt_username"] = str(claimed_username).strip()
        normalized = validate_payload_schema(
            message_type, data, topic_device_id, settings, received_at=received_at
        )
        record, duplicate = _record_inbound(
            topic,
            topic_device_id,
            message_type,
            payload_hash,
            data,
            qos,
            retained,
            "validated",
            None,
            outlet,
            identity,
            observed_at=normalized.get("observed_at"),
        )
        if duplicate:
            return MqttProcessResult(
                status="duplicate",
                accepted=False,
                reason="duplicate_message",
                message_type=message_type,
                device_id=topic_device_id,
                outlet_id=outlet.id,
                record_id=record.id,
                duplicate=True,
                applied=False,
            )

        # Deduplication is committed before this gate so QoS 1 redelivery and
        # worker restarts cannot use it to replay a retained message. A safety
        # skip is still a validated message: audit the exact reason instead of
        # silently reporting reason=None while nothing was applied.
        skip_reason = _inbound_skip_reason(
            normalized,
            message_type,
            outlet,
            settings,
            retained,
            received_at,
        )
        if skip_reason:
            _mark_inbound_not_applied(record, skip_reason)
            return MqttProcessResult(
                status="validated",
                accepted=True,
                reason=skip_reason,
                message_type=message_type,
                device_id=topic_device_id,
                outlet_id=outlet.id,
                record_id=record.id,
                duplicate=False,
                applied=False,
            )

        applied = False
        try:
            applied = apply_normalized_message(
                normalized,
                message_type,
                outlet,
                identity,
                record,
                settings,
                received_at=received_at,
                retained=retained,
            )
        except MqttMessageError:
            _release_inbound_claim(record.id)
            raise
        audit_reason = None
        if not applied:
            audit_reason = _service_not_applied_reason(message_type)
            _mark_inbound_not_applied(record, audit_reason)
        return MqttProcessResult(
            status="validated",
            accepted=True,
            reason=audit_reason,
            message_type=message_type,
            device_id=topic_device_id,
            outlet_id=outlet.id,
            record_id=record.id,
            duplicate=False,
            applied=applied,
        )
    except MqttMessageError as exc:
        if outlet is not None and topic_device_id and message_type:
            try:
                record, _ = _record_inbound(
                    topic,
                    topic_device_id,
                    message_type,
                    payload_hash,
                    data,
                    qos,
                    retained,
                    "rejected",
                    exc.code,
                    outlet,
                    identity,
                )
                record_id = record.id
            except Exception:  # pragma: no cover - diagnostics must not mask rejection
                db.session.rollback()
                record_id = None
        else:
            record_id = None
        return MqttProcessResult(
            status="rejected",
            accepted=False,
            reason=exc.code,
            message_type=message_type,
            device_id=topic_device_id,
            outlet_id=outlet.id if outlet else None,
            record_id=record_id,
            detail=exc.message,
        )


def _shared_command_gates(settings):
    """Return True when the shared, transport-independent command gates pass."""

    return bool(
        settings.get("MQTT_ENABLED")
        and settings.get("MQTT_COMMANDS_ENABLED")
        and settings.get("MQTT_APPLY_INBOUND_ENABLED")
        and settings.get("MQTT_FIRMWARE_COMPATIBLE")
        and not settings.get("MQTT_COMMAND_RETAIN")
    )


def active_dispatch_configured(settings=None):
    """Return True only for the standalone worker dispatch path.

    Workerless publishing and the always-on worker are deliberately mutually
    exclusive so they cannot race to publish the same committed command ID.
    """

    settings = settings or current_settings()
    return _shared_command_gates(settings) and not settings.get(
        "MQTT_DIRECT_PUBLISH_ENABLED"
    )


def direct_publish_configured(settings=None):
    """Return True only for workerless outbound publishing from the web app."""

    settings = settings or current_settings()
    return _shared_command_gates(settings) and bool(
        settings.get("MQTT_DIRECT_PUBLISH_ENABLED")
    )


def acknowledgement_configured(settings=None):
    """Return True when validated MQTT ACKs may complete a real command.

    The inbound webhook forces ``MQTT_COMMANDS_ENABLED`` off and never invokes
    a publish path. ``MQTT_ACK_COMPLETION_ENABLED`` is set on that copied
    mapping when the real deployment has either the standalone worker or the
    workerless direct publisher enabled, so authenticated ACKs for commands
    already published by the web app can complete. It grants the webhook no
    ability to publish, and a shadow deployment that never publishes leaves it
    unset.
    """

    settings = settings or current_settings()
    return bool(settings.get("MQTT_APPLY_INBOUND_ENABLED")) and bool(
        settings.get("MQTT_COMMANDS_ENABLED")
        or settings.get("MQTT_DIRECT_PUBLISH_ENABLED")
        # Set only on the webhook's copied settings: it records that the real
        # deployment has a command publisher enabled even though this copy
        # deliberately forces outbound dispatch off.
        or settings.get("MQTT_ACK_COMPLETION_ENABLED")
    )


def resolve_active_dispatch_identity(outlet, settings=None, session=None):
    """Resolve the exact device identity allowed to receive MQTT commands.

    The topic always comes from the DB mapping, never from a client-supplied
    ``mqtt_username`` or JSON field. EMQX ACLs are the first enforcement layer;
    this mapping is the second.
    """

    settings = settings or current_settings()
    if settings.get("MQTT_DIRECT_PUBLISH_ENABLED"):
        if not direct_publish_configured(settings):
            return None
    elif not active_dispatch_configured(settings):
        return None
    session = session or db.session
    if outlet is None or not outlet.is_registered:
        return None
    identity = session.scalar(
        db.select(MqttDeviceIdentity).filter_by(
            outlet_id=outlet.id,
            enabled=True,
            active_dispatch_enabled=True,
        )
    )
    if identity is None:
        return None
    return identity, build_command_topic(identity.device_id, settings)


def prepare_command_dispatch(command, outlet, settings=None, session=None, commit=False):
    """Mark a committed/committable command as MQTT-preferred.

    Called from ``issue_relay_command`` before its single commit. If any gate
    fails the row stays on HTTP polling with the same command ID, so fallback
    delivery is safe and does not generate a second command.
    """

    settings = settings or current_settings()
    resolved = resolve_active_dispatch_identity(outlet, settings, session)
    if resolved is None:
        return False
    _identity, topic = resolved
    command.delivery_transport = "mqtt"
    command.mqtt_dispatch_status = "queued"
    command.mqtt_dispatch_attempts = 0
    command.mqtt_dispatch_next_attempt_at = utcnow()
    command.mqtt_dispatch_lease_until = None
    command.mqtt_command_topic = topic
    command.mqtt_client_id = settings.get("MQTT_CLIENT_ID")
    command.mqtt_retain = False
    if commit:
        db.session.commit()
    return True


def build_command_payload(command, settings=None):
    """Build the exact QoS 1 command payload sent to the device topic."""

    settings = settings or current_settings()
    if command.mqtt_command_topic:
        device_id = command.mqtt_command_topic.strip("/").split("/")[-2]
    else:
        outlet = db.session.get(SmartOutlet, command.outlet_id)
        resolved = resolve_active_dispatch_identity(outlet, settings)
        if resolved is None:
            raise MqttError("No active MQTT dispatch identity is mapped for this outlet.")
        device_id = resolved[0].device_id

    return {
        "schema_version": int(settings.get("MQTT_COMMAND_SCHEMA_VERSION") or 1),
        "command_id": command.command_id,
        "device_id": device_id,
        "socket_number": command.socket_number,
        "desired_state": command.desired_state,
        "created_at": command.created_at.isoformat() if command.created_at else None,
        "expires_at": command.expires_at.isoformat() if command.expires_at else None,
    }


def apply_normalized_message(
    normalized,
    message_type,
    outlet,
    identity,
    record,
    settings,
    received_at=None,
    retained=False,
):
    """Apply one already-validated, non-duplicate message through services."""

    from app.services import device_service, energy_service, relay_service
    from app.services.energy_service import EnergyError
    from app.services.relay_service import RelayError

    # Genuine shadow mode: validation and redacted audit above still happen,
    # but no operational service is called until this explicit flag is set.
    if not settings.get("MQTT_APPLY_INBOUND_ENABLED"):
        return False

    received_at = received_at or utcnow()
    retained = bool(retained)
    if retained and message_type == "ack":
        raise MqttMessageError(
            RETAINED_ACK_NOT_ALLOWED,
            "Retained ACK messages cannot complete relay commands.",
        )
    if (
        retained
        and normalized.get("observed_at") is None
        and not _is_lwt_offline(normalized, message_type)
    ):
        raise MqttMessageError(
            RETAINED_MISSING_OBSERVED_AT,
            "Retained messages require an observation timestamp.",
        )

    # Reception time is evidence only for a live message or an LWT that cannot
    # know its disconnect time. Never substitute it for a missing or old
    # observation time carried by a retained online/state/telemetry message.
    source_observed_at = normalized.get("observed_at")
    observed_at = _effective_observation(
        source_observed_at,
        received_at,
        retained=retained,
        allow_receive=_is_lwt_offline(normalized, message_type),
    )
    applied = False
    try:
        if message_type == "ack":
            _apply_ack(normalized, outlet, identity, received_at, settings)
            applied = True
        elif message_type == "state":
            applied = bool(
                device_service.apply_reported_relay_states(
                    outlet,
                    {normalized["socket"]: normalized["state"]},
                    observed_at=observed_at,
                    source="mqtt",
                )
            )
            db.session.commit()
        elif message_type == "telemetry":
            values = {
                key: normalized[key]
                for key in TELEMETRY_NUMERIC_KEYS
                if normalized.get(key) is not None
            }
            previous = energy_service.get_latest_readings(
                outlet.id, normalized["socket"], limit=1
            )
            stored = energy_service.ingest_telemetry(
                outlet.id,
                normalized["socket"],
                values,
                recorded_at=source_observed_at,
                received_at=received_at,
                observation_trusted=source_observed_at is not None,
            )
            # ingest_telemetry returns the existing newest row for a replay or
            # a conservatively older observation. A retained future-skewed
            # replay must not be reported as a newly applied measurement.
            applied = not previous or stored.id != previous[0].id
        elif message_type == "availability":
            applied = device_service.apply_mqtt_availability(
                outlet,
                normalized["status"],
                observed_at,
                boot_id=normalized.get("boot_id"),
                reason=normalized.get("reason"),
                hardware_status=normalized.get("hardware_status"),
                network_mode=normalized.get("network_mode"),
                connection_type=normalized.get("connection_type"),
                retained=retained,
            )
        else:
            return False
    except MqttMessageError:
        raise
    except (RelayError, EnergyError) as exc:
        raise MqttMessageError(exc.code, exc.message) from exc
    except Exception as exc:
        db.session.rollback()
        logger.exception(
            "MQTT application error: %s", _redact_text(exc, settings)
        )
        raise MqttMessageError("apply_failed", "Message could not be applied.") from exc
    return applied


def _completion_evidence(command, reported_states):
    """Return the single explicit hardware state that proves completion."""

    entries = reported_states or []
    if not isinstance(entries, list) or len(entries) != 1:
        raise MqttMessageError(
            "invalid_completion_evidence",
            "Completion requires exactly one reported socket state.",
        )
    item = entries[0]
    if not isinstance(item, dict):
        raise MqttMessageError(
            "invalid_completion_evidence", "Reported state entry is invalid."
        )
    if item.get("socket") != command.socket_number:
        raise MqttMessageError(
            "wrong_completion_socket",
            "Reported state is for a different socket.",
        )
    if item.get("state") != command.desired_state:
        raise MqttMessageError(
            "ack_state_mismatch", "Reported state contradicts the command."
        )
    return {command.socket_number: item["state"]}


def _require_ack_dispatch_authorization(command, outlet, identity, normalized, settings):
    """Require an enabled per-device identity and genuine MQTT transport history."""

    if identity is None:
        raise MqttMessageError(
            "missing_identity", "No MQTT identity is mapped for this device."
        )
    db.session.refresh(identity)
    if (
        not identity.enabled
        or not identity.active_dispatch_enabled
        or identity.outlet_id != outlet.id
    ):
        raise MqttMessageError(
            "active_dispatch_disabled",
            "This device identity is not enabled for active MQTT dispatch.",
        )
    if identity.device_id != normalized["device_id"]:
        raise MqttMessageError(
            "identity_mismatch", "MQTT identity does not match this command."
        )
    if command.outlet_id != outlet.id:
        raise MqttMessageError(
            "command_not_found", "Command does not belong to this device."
        )
    if command.delivery_transport != "mqtt":
        raise MqttMessageError(
            "transport_mismatch", "Command was not issued for MQTT delivery."
        )
    if command.mqtt_dispatch_status not in (
        "queued",
        "in_flight",
        "published",
        "failed",
    ):
        raise MqttMessageError(
            "transport_mismatch", "Command has no eligible MQTT dispatch history."
        )
    expected_topic = build_command_topic(identity.device_id, settings)
    if command.mqtt_command_topic != expected_topic:
        raise MqttMessageError(
            "topic_mismatch", "Command topic does not match the bound identity."
        )


def _apply_ack(normalized, outlet, identity, received_at, settings=None):
    """Apply an MQTT ACK; only ``status=completed`` completes execution."""

    from app.services import relay_service

    if not acknowledgement_configured(settings):
        raise MqttMessageError(
            "commands_disabled",
            "MQTT command acknowledgement is not enabled.",
        )

    command = db.session.scalar(
        db.select(RelayCommand).filter_by(
            command_id=normalized["command_id"],
            outlet_id=outlet.id,
        )
    )
    if command is None:
        raise MqttMessageError("command_not_found", "Command not found for this device.")
    if command.is_terminal:
        raise MqttMessageError("already_processed", "Command is already terminal.")
    if command.is_expired:
        # Use the shared guarded expiration path so a concurrently completed
        # command cannot be overwritten by this late ACK.
        relay_service.expire_stale_commands_for_outlet(outlet.id)
        raise MqttMessageError("command_expired", "Command has expired.")

    _require_ack_dispatch_authorization(
        command, outlet, identity, normalized, settings
    )

    # Command lifecycle ordering is authoritative on the backend clock. A
    # device clock that is behind `created_at` (common when firmware has no
    # RTC/NTP sync) or ahead of receive time is audit evidence only; it must
    # never reject a genuine, identity-scoped hardware ACK. Keep a plausible
    # device timestamp when it falls inside the command window, otherwise use
    # the broker receive instant. Expiry is still enforced above on server time.
    observed_at = normalized.get("observed_at")
    if (
        observed_at is None
        or observed_at > received_at
        or observed_at < command.created_at
    ):
        observed_at = received_at

    status = normalized["status"]
    if status == "acknowledged":
        relay_service.record_hardware_ack_received(
            command, "acknowledged", observed_at=observed_at
        )
        return
    if status == "completed":
        reported_states = _completion_evidence(command, normalized.get("reported_states"))
        relay_service.complete_command_from_hardware(
            command,
            reported_states,
            observed_at=observed_at,
        )
        return
    if status == "failed":
        relay_service.fail_command_from_hardware(command, normalized.get("reason"))
        return
    raise MqttMessageError("invalid_payload", "Unsupported ACK status.")


def mark_publish_attempt(command_id, client_id=None):
    """Record one MQTT publish attempt without treating it as execution."""

    result = db.session.execute(
        update(RelayCommand)
        .where(
            RelayCommand.command_id == command_id,
            RelayCommand.status == "pending",
            RelayCommand.expires_at > utcnow(),
        )
        .values(
            delivery_transport="mqtt",
            mqtt_client_id=client_id,
            mqtt_publish_attempts=func.coalesce(RelayCommand.mqtt_publish_attempts, 0) + 1,
            mqtt_dispatch_status="in_flight",
            mqtt_retain=False,
        )
    )
    db.session.commit()
    return result.rowcount == 1


def mark_publish_failure(command_id, reason=None, settings=None):
    """Mark a publish attempt failed and schedule bounded HTTP/MQTT retry."""

    settings = settings or current_settings()
    now = utcnow()
    command = db.session.scalar(
        db.select(RelayCommand).filter(
            RelayCommand.command_id == command_id,
            RelayCommand.status == "pending",
            RelayCommand.expires_at > now,
        )
    )
    if command is None:
        return False
    next_attempt = None
    if (command.mqtt_dispatch_attempts or 0) < int(
        settings.get("MQTT_MAX_PUBLISH_ATTEMPTS") or 3
    ):
        next_attempt = now + timedelta(
            seconds=int(settings.get("MQTT_DISPATCH_RETRY_SECONDS") or 10)
        )
    result = db.session.execute(
        update(RelayCommand)
        .where(
            RelayCommand.id == command.id,
            RelayCommand.status == "pending",
            RelayCommand.expires_at > now,
        )
        .values(
            mqtt_dispatch_status="failed",
            mqtt_last_error=_redact_text(reason, settings)[:200],
            mqtt_dispatch_lease_until=None,
            mqtt_dispatch_next_attempt_at=next_attempt,
        )
    )
    db.session.commit()
    return result.rowcount == 1


def record_broker_puback(command_id, success=True, reason=None, settings=None):
    """Store broker PUBACK evidence only; never acknowledge hardware execution."""

    settings = settings or current_settings()
    now = utcnow()
    command = db.session.scalar(
        db.select(RelayCommand).filter(
            RelayCommand.command_id == command_id,
            RelayCommand.status == "pending",
            RelayCommand.expires_at > now,
        )
    )
    if command is None:
        return False
    values = {
        "mqtt_last_error": None if success else _redact_text(reason, settings)[:200],
        "mqtt_dispatch_lease_until": None,
    }
    if success:
        values["mqtt_broker_acked_at"] = now
        if command.mqtt_dispatch_status in ("queued", "in_flight", "failed"):
            values["mqtt_dispatch_status"] = "published"
    else:
        values["mqtt_dispatch_status"] = "failed"
        if (command.mqtt_dispatch_attempts or 0) < int(
            settings.get("MQTT_MAX_PUBLISH_ATTEMPTS") or 3
        ):
            values["mqtt_dispatch_next_attempt_at"] = now + timedelta(
                seconds=int(settings.get("MQTT_DISPATCH_RETRY_SECONDS") or 10)
            )
        else:
            values["mqtt_dispatch_next_attempt_at"] = None
    result = db.session.execute(
        update(RelayCommand)
        .where(
            RelayCommand.id == command.id,
            RelayCommand.status == "pending",
            RelayCommand.expires_at > now,
        )
        .values(**values)
    )
    # Deliberately do not call command.acknowledge(), command.complete(), or
    # any SmartOutlet relay setter. PUBACK is not hardware confirmation.
    db.session.commit()
    if result.rowcount == 1:
        # Dispatch status changed; wake dashboard streams. A late PUBACK that
        # found a terminal command did not change anything, so it stays quiet.
        from app.services.dashboard_events import notify as _notify_dashboard

        _notify_dashboard()
    return result.rowcount == 1


def publish_command(
    command,
    client,
    settings=None,
    pending_publishes=None,
    pending_publish_infos=None,
):
    """Publish one DB-backed command to its exact MQTT 5 topic at QoS 1."""

    settings = settings or current_settings()
    if not (
        active_dispatch_configured(settings) or direct_publish_configured(settings)
    ):
        raise MqttError(
            "Active MQTT dispatch is disabled. Set MQTT_ENABLED, "
            "MQTT_COMMANDS_ENABLED, MQTT_APPLY_INBOUND_ENABLED, and "
            "MQTT_FIRMWARE_COMPATIBLE explicitly."
        )
    validate_mqtt_config(settings, require_enabled=False)

    if command.is_expired:
        # Use the shared atomic expiration path. The command audit row and its
        # original expires_at are preserved; a newer completion wins the race.
        from app.services import relay_service

        relay_service.expire_stale_commands_for_outlet(command.outlet_id)
        raise MqttMessageError("command_expired", "Command has expired.")
    if command.is_terminal:
        raise MqttMessageError("command_terminal", "Command is already terminal.")

    # Re-check the live gate immediately before publish. A command may have
    # been queued while connectivity was fresh and then timed out before the
    # worker claimed it.
    from app.services import relay_service

    outlet = db.session.get(SmartOutlet, command.outlet_id)
    if outlet is not None and not outlet.relay_controls_enabled:
        relay_service.fail_pending_command_for_connectivity(command, outlet=outlet)
        raise MqttMessageError(
            "connectivity_stale",
            "Network or hardware connectivity expired before dispatch.",
        )

    topic = command.mqtt_command_topic
    if not topic:
        outlet = db.session.get(SmartOutlet, command.outlet_id)
        resolved = resolve_active_dispatch_identity(outlet, settings)
        if resolved is None:
            raise MqttError("No active MQTT dispatch identity is mapped for this outlet.")
        topic = resolved[1]

    payload = build_command_payload(command, settings)
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    properties = mqtt_client.Properties(mqtt_client.PacketTypes.PUBLISH)
    properties.PayloadFormatIndicator = 1
    expires_in = int((command.expires_at - utcnow()).total_seconds())
    properties.MessageExpiryInterval = max(1, expires_in)

    publish_started = time.perf_counter()
    info = client.publish(
        topic,
        raw,
        qos=int(settings.get("MQTT_COMMAND_QOS") or 1),
        retain=False,
        properties=properties,
    )
    logger.info(
        "powerable_latency %s",
        json.dumps(
            {
                "event": "powerable_latency",
                "stage": "mqtt_publish",
                "command_id": command.command_id,
                "duration_ms": round(
                    (time.perf_counter() - publish_started) * 1000, 3
                ),
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
    )
    mid = getattr(info, "mid", None)
    if pending_publishes is not None and mid is not None:
        pending_publishes[mid] = command.command_id
    if pending_publish_infos is not None and mid is not None:
        # The direct publisher needs the actual MQTTMessageInfo returned by
        # Paho so it can wait on that object for the bounded PUBACK. Paho's
        # Client has no wait_for_publish() method.
        pending_publish_infos[mid] = info

    command.mqtt_published_at = utcnow()
    # Keep the dispatch state in flight until the broker PUBACK arrives. The
    # publish timestamp is transport evidence only, never hardware completion.
    command.mqtt_command_topic = topic
    command.mqtt_client_id = settings.get("MQTT_CLIENT_ID")
    # Keep the lease until PUBACK (or lease expiry). Clearing it here would
    # let the next poll publish the same committed command ID twice.
    command.mqtt_dispatch_next_attempt_at = None
    command.mqtt_last_error = None
    db.session.commit()
    return info


def dispatch_pending_commands(
    client,
    settings=None,
    pending_publishes=None,
    pending_publish_infos=None,
    limit=None,
    command_ids=None,
    allow_direct=False,
):
    """Claim and publish due MQTT outbox rows.

    Commands are already committed before this function sees them. The
    in-flight lease prevents a second worker, overlapping loop, or workerless
    publisher from publishing the same command ID twice. HTTP polling remains
    available as a fallback when no broker publish evidence exists.
    """

    settings = settings or current_settings()
    if allow_direct:
        configured = active_dispatch_configured(settings) or direct_publish_configured(
            settings
        )
    else:
        configured = active_dispatch_configured(settings)
    if not configured:
        return 0

    def _scoped(statement):
        if command_ids is None:
            return statement
        return statement.where(RelayCommand.command_id.in_(tuple(command_ids)))

    from app.services import relay_service

    validate_mqtt_config(settings, require_enabled=False)
    relay_service.expire_stale_commands()

    # Queued work is only dispatchable while current connectivity still
    # permits relay control. This runs with no new MQTT message required.
    pending_outlet_ids = db.session.scalars(
        _scoped(
            db.select(RelayCommand.outlet_id).where(
                RelayCommand.status == "pending",
                RelayCommand.delivery_transport == "mqtt",
                RelayCommand.mqtt_dispatch_status.in_(
                    ("queued", "in_flight", "failed")
                ),
            )
        )
    ).all()
    for outlet_id in set(pending_outlet_ids):
        outlet = db.session.get(SmartOutlet, outlet_id)
        relay_service.revalidate_pending_commands_for_outlet(outlet)

    now = utcnow()
    batch = int(
        limit or settings.get("MQTT_DISPATCH_BATCH_SIZE") or 20
    )
    max_attempts = int(settings.get("MQTT_MAX_PUBLISH_ATTEMPTS") or 3)

    exhausted = db.session.scalars(
        _scoped(
            db.select(RelayCommand).where(
                RelayCommand.status == "pending",
                RelayCommand.delivery_transport == "mqtt",
                RelayCommand.mqtt_dispatch_status.in_(
                    ("queued", "in_flight", "failed")
                ),
                RelayCommand.mqtt_dispatch_attempts >= max_attempts,
                or_(
                    RelayCommand.mqtt_dispatch_lease_until.is_(None),
                    RelayCommand.mqtt_dispatch_lease_until < now,
                ),
            )
        )
    ).all()
    for command in exhausted:
        command.mqtt_dispatch_status = "failed"
        command.mqtt_dispatch_next_attempt_at = None
        command.mqtt_dispatch_lease_until = None
    if exhausted:
        db.session.commit()

    candidates = db.session.scalars(
        _scoped(
            db.select(RelayCommand)
            .where(
                RelayCommand.status == "pending",
                RelayCommand.delivery_transport == "mqtt",
                RelayCommand.mqtt_dispatch_status.in_(
                    ("queued", "in_flight", "failed")
                ),
                RelayCommand.expires_at > now,
                RelayCommand.mqtt_dispatch_attempts < max_attempts,
                or_(
                    RelayCommand.mqtt_dispatch_next_attempt_at.is_(None),
                    RelayCommand.mqtt_dispatch_next_attempt_at <= now,
                ),
                or_(
                    RelayCommand.mqtt_dispatch_lease_until.is_(None),
                    RelayCommand.mqtt_dispatch_lease_until < now,
                ),
            )
            .order_by(RelayCommand.created_at)
            .limit(batch)
        )
    ).all()

    published = 0
    for command in candidates:
        claim_now = utcnow()
        lease_until = claim_now + timedelta(
            seconds=int(settings.get("MQTT_DISPATCH_LEASE_SECONDS") or 30)
        )
        claimed = db.session.execute(
            _scoped(
                update(RelayCommand)
                .where(
                    RelayCommand.id == command.id,
                    RelayCommand.status == "pending",
                    RelayCommand.delivery_transport == "mqtt",
                    RelayCommand.mqtt_dispatch_status.in_(
                        ("queued", "in_flight", "failed")
                    ),
                    RelayCommand.expires_at > claim_now,
                    RelayCommand.mqtt_dispatch_attempts < max_attempts,
                    or_(
                        RelayCommand.mqtt_dispatch_next_attempt_at.is_(None),
                        RelayCommand.mqtt_dispatch_next_attempt_at <= claim_now,
                    ),
                    or_(
                        RelayCommand.mqtt_dispatch_lease_until.is_(None),
                        RelayCommand.mqtt_dispatch_lease_until < claim_now,
                    ),
                )
            )
            .values(
                mqtt_dispatch_status="in_flight",
                mqtt_dispatch_attempts=func.coalesce(
                    RelayCommand.mqtt_dispatch_attempts, 0
                ) + 1,
                mqtt_dispatch_lease_until=lease_until,
                mqtt_client_id=settings.get("MQTT_CLIENT_ID"),
                delivery_transport="mqtt",
            )
        )
        db.session.commit()
        if claimed.rowcount != 1:
            continue
        db.session.refresh(command)
        try:
            publish_command(
                command,
                client,
                settings=settings,
                pending_publishes=pending_publishes,
                pending_publish_infos=pending_publish_infos,
            )
            published += 1
        except Exception as exc:
            mark_publish_failure(command.command_id, reason=exc, settings=settings)
            logger.warning(
                "MQTT publish failed for command delivery; HTTP fallback remains: %s",
                _redact_text(exc, settings),
            )
    return published


def create_mqtt_client(settings, callbacks=None):
    """Create a Paho v2 MQTT 5 client with mandatory TLS verification."""

    validate_mqtt_config(settings, require_enabled=True)
    client = mqtt_client.Client(
        callback_api_version=mqtt_client.CallbackAPIVersion.VERSION2,
        protocol=mqtt_client.MQTTv5,
        client_id=settings["MQTT_CLIENT_ID"],
    )
    client.username_pw_set(
        settings["MQTT_BACKEND_USERNAME"], settings["MQTT_PASSWORD"]
    )
    client.tls_set(
        ca_certs=settings["MQTT_CA_CERT_PATH"],
        certfile=None,
        keyfile=None,
        cert_reqs=ssl.CERT_REQUIRED,
        tls_version=ssl.PROTOCOL_TLS_CLIENT,
    )
    client.tls_insecure_set(False)
    client.reconnect_delay_set(
        min_delay=int(settings["MQTT_RECONNECT_MIN_DELAY_SECONDS"]),
        max_delay=int(settings["MQTT_RECONNECT_MAX_DELAY_SECONDS"]),
    )
    if callbacks is not None:
        client.on_connect = callbacks.on_connect
        client.on_connect_fail = callbacks.on_connect_fail
        client.on_disconnect = callbacks.on_disconnect
        client.on_subscribe = callbacks.on_subscribe
        client.on_publish = callbacks.on_publish
        client.on_message = callbacks.on_message
    return client


class MqttShadowClient:
    """Standalone worker client. Never instantiate this from create_app()."""

    def __init__(self, app, settings=None):
        self.app = app
        self.settings = settings or settings_from_mapping(app.config)
        validate_mqtt_config(self.settings, require_enabled=False)
        self.diagnostics = MqttDiagnostics()
        self.diagnostics.subscriptions = tuple(
            build_subscription_filters(settings=self.settings)
        )
        self._client = None
        self._stop_event = threading.Event()
        self._pending_publishes = {}
        self._dispatch_thread = None

    def start(self):
        """Connect asynchronously and start Paho's reconnecting network loop."""

        validate_mqtt_config(self.settings, require_enabled=True)
        self._client = create_mqtt_client(self.settings, callbacks=self)
        self.diagnostics.started_at = utcnow()
        self._client.connect_async(
            self.settings["MQTT_BROKER_HOST"],
            int(self.settings["MQTT_TLS_PORT"]),
            int(self.settings["MQTT_KEEPALIVE_SECONDS"]),
        )
        self._client.loop_start()
        if active_dispatch_configured(self.settings):
            self._dispatch_thread = threading.Thread(
                target=self._dispatch_loop,
                name="powerable-mqtt-outbox",
                daemon=True,
            )
            self._dispatch_thread.start()
        logger.info(
            "MQTT Phase 2 client starting: %s",
            redact_mqtt_config(self.settings),
        )
        return self._client

    def _dispatch_loop(self):
        """Publish due outbox rows from a single dedicated thread."""

        interval = max(
            1, int(self.settings.get("MQTT_DISPATCH_POLL_SECONDS") or 2)
        )
        while not self._stop_event.wait(interval):
            if not self.diagnostics.connected:
                continue
            try:
                with self.app.app_context():
                    dispatch_pending_commands(
                        self._client,
                        settings=self.settings,
                        pending_publishes=self._pending_publishes,
                    )
            except Exception as exc:  # pragma: no cover - worker resilience guard
                logger.warning(
                    "MQTT outbox dispatch failed; HTTP polling remains available"
                )
                logger.debug("MQTT outbox dispatch error: %s", exc)

    def run_forever(self):
        """Block the dedicated worker process until stop() is called."""

        self.start()
        try:
            self._stop_event.wait()
        finally:
            self.stop()

    def stop(self):
        self._stop_event.set()
        if self._client is not None:
            try:
                self._client.disconnect()
            finally:
                self._client.loop_stop()
        if self._dispatch_thread is not None:
            self._dispatch_thread.join(timeout=5)
        logger.info("MQTT Phase 2 client stopped")

    # --- Paho MQTT 5 CallbackAPIVersion.VERSION2 callbacks ---

    def on_connect(self, client, userdata, connect_flags, reason_code, properties):
        if getattr(reason_code, "is_failure", False):
            self.diagnostics.connected = False
            self.diagnostics.last_error_code = str(reason_code)
            self.diagnostics.last_error = _redact_text(reason_code, self.settings)
            logger.warning("MQTT connect rejected: %s", reason_code)
            return
        self.diagnostics.connected = True
        self.diagnostics.last_connect_at = utcnow()
        self.diagnostics.last_error = None
        self.diagnostics.last_error_code = None
        session_present = bool(getattr(connect_flags, "session_present", False))
        logger.info(
            "MQTT connected (session_present=%s); subscribing to %d filters",
            session_present,
            len(self.diagnostics.subscriptions),
        )
        for topic in self.diagnostics.subscriptions:
            client.subscribe(topic, qos=1)

    def on_connect_fail(self, client, userdata):
        self.diagnostics.connected = False
        self.diagnostics.reconnect_count += 1
        self.diagnostics.last_error = "Connection attempt failed"
        logger.warning("MQTT connection attempt failed; Paho will retry")

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        self.diagnostics.connected = False
        self.diagnostics.last_disconnect_at = utcnow()
        self.diagnostics.reconnect_count += 1
        self.diagnostics.last_error = _redact_text(reason_code, self.settings)
        logger.warning("MQTT disconnected (%s); automatic reconnect active", reason_code)

    def on_subscribe(self, client, userdata, mid, reason_code_list, properties):
        logger.info("MQTT subscription acknowledged: mid=%s", mid)

    def on_publish(self, client, userdata, mid, reason_code, properties):
        command_id = self._pending_publishes.pop(mid, None)
        if not command_id:
            return
        success = not getattr(reason_code, "is_failure", False)
        with self.app.app_context():
            record_broker_puback(
                command_id, success=success, reason=str(reason_code), settings=self.settings
            )
        logger.info(
            "MQTT PUBACK recorded for command delivery mid=%s success=%s; "
            "hardware execution remains unconfirmed",
            mid,
            success,
        )

    def on_message(self, client, userdata, message):
        result = None
        try:
            with self.app.app_context():
                result = process_inbound_message(
                    message.topic,
                    message.payload,
                    username=None,
                    properties=getattr(message, "properties", None),
                    settings=self.settings,
                    qos=getattr(message, "qos", 0),
                    retained=bool(getattr(message, "retain", False)),
                )
        except Exception as exc:  # pragma: no cover - worker resilience guard
            logger.exception("MQTT message handler error: %s", _redact_text(exc, self.settings))
            return
        if result is not None:
            self.diagnostics.record_result(result)
            logger.info(
                "MQTT inbound message: type=%s status=%s reason=%s applied=%s",
                result.message_type,
                result.status,
                result.reason,
                result.applied,
            )


__all__ = [
    "WEBHOOK_HEADER",
    "MqttError",
    "MqttIdentityError",
    "MqttMessageError",
    "MqttWebhookError",
    "MqttProcessResult",
    "MqttDiagnostics",
    "MqttShadowClient",
    "build_command_topic",
    "build_subscription_filters",
    "configure_device_mqtt_identity",
    "create_mqtt_client",
    "current_settings",
    "mark_publish_attempt",
    "parse_inbound_topic",
    "parse_json_payload",
    "process_inbound_message",
    "process_webhook_envelope",
    "publish_command",
    "record_broker_puback",
    "settings_from_mapping",
    "validate_authorization",
    "validate_payload_schema",
]
