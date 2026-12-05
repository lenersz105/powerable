"""Workerless, bounded MQTT command publisher for the web process.

The web process lazily creates one persistent MQTT 5 publisher connection per
Gunicorn process. A process-local lock serializes direct outbox claims and
publication, each process gets a unique client ID, and Paho's network loop
handles reconnects. Explicitly injected client factories retain the short-lived
path for isolated tests.

A broker PUBACK is delivery evidence only. This module never changes a relay
state and never marks a command completed; only a valid hardware ACK may do
that through the shared inbound pipeline.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import threading
import time
import uuid

from app.services import mqtt_service

logger = logging.getLogger(__name__)

_PERSISTENT_PUBLISH_LOCK = threading.Lock()
_PERSISTENT_CLIENT = None
_PERSISTENT_CALLBACKS = None
_PERSISTENT_CLIENT_ID = None
_PERSISTENT_SETTINGS_KEY = None
_PERSISTENT_PROCESS_ID = None
_PERSISTENT_LOOP_STARTED = False

_CONNECTION_SETTING_KEYS = (
    "MQTT_BROKER_HOST",
    "MQTT_TLS_PORT",
    "MQTT_BACKEND_USERNAME",
    "MQTT_PASSWORD",
    "MQTT_CA_CERT_PATH",
    "MQTT_CLIENT_ID",
    "MQTT_KEEPALIVE_SECONDS",
    "MQTT_RECONNECT_MIN_DELAY_SECONDS",
    "MQTT_RECONNECT_MAX_DELAY_SECONDS",
    "MQTT_TLS_VERIFY",
)


def _log_latency(stage, command_id, duration_ms, **fields):
    payload = {
        "event": "powerable_latency",
        "stage": stage,
        "command_id": command_id,
        "duration_ms": round(float(duration_ms), 3),
    }
    payload.update(fields)
    logger.info("%s", json.dumps(payload, sort_keys=True, separators=(",", ":")))


class MqttDirectPublishError(RuntimeError):
    """Raised when a bounded direct publish cannot complete safely."""


class _DirectCallbacks:
    """Minimal Paho v2 callbacks for a single connection attempt."""

    def __init__(self):
        self.connected = threading.Event()
        self.failed = threading.Event()
        self.error = None
        self._publish_lock = threading.Lock()
        # MQTT 5 PUBACK reason codes by message ID. Paho calls on_publish()
        # before marking the MQTTMessageInfo as published, so a waiter can read
        # this after wait_for_publish() returns without a race.
        self._publish_results = {}

    @staticmethod
    def _is_success(reason_code):
        try:
            return int(reason_code) == 0
        except (TypeError, ValueError):
            return not bool(getattr(reason_code, "is_failure", True))

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if self._is_success(reason_code):
            self.error = None
            self.failed.clear()
            self.connected.set()
            return
        self.connected.clear()
        self.error = f"broker_rejected_connection:{reason_code}"
        self.failed.set()

    def on_connect_fail(self, client, userdata):
        self.connected.clear()
        self.error = "broker_connection_failed"
        self.failed.set()

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        # A persistent client remains under Paho's reconnect loop. A disconnect
        # before PUBACK clears readiness so later calls wait for reconnection.
        self.connected.clear()
        self.error = f"broker_disconnected:{reason_code}"
        return None

    def on_subscribe(self, client, userdata, mid, reason_codes, properties):
        # The publisher never subscribes; this keeps the Paho callback surface
        # complete for create_mqtt_client().
        return None

    def on_publish(self, client, userdata, mid, reason_code, properties):
        success = self._is_success(reason_code)
        with self._publish_lock:
            self._publish_results[mid] = (
                success,
                None if success else f"broker_puback_rejected:{reason_code}",
            )

    def on_message(self, client, userdata, message):
        # The publisher never subscribes, so inbound messages are ignored.
        return None

    def publish_result(self, mid, consume=False):
        """Return ``(success, reason)`` for a PUBACK, or ``None`` if unseen."""

        with self._publish_lock:
            if consume:
                return self._publish_results.pop(mid, None)
            return self._publish_results.get(mid)


def _wait_for_broker_puback(info, callbacks, mid, timeout):
    """Wait for one bounded PUBACK and report confirmed transport success.

    Paho's ``Client`` has no ``wait_for_publish()`` method; the returned
    ``MQTTMessageInfo`` does. A negative MQTT 5 PUBACK reason code still marks
    the message as published, so the callback-captured reason code is checked
    in addition to ``is_published()``.
    """

    if info is None:
        return False, "broker_puback_unconfirmed"

    rc = getattr(info, "rc", None)
    if rc is not None and not _DirectCallbacks._is_success(rc):
        return False, f"broker_publish_rejected:{rc}"

    try:
        info.wait_for_publish(timeout=timeout)
    except ValueError:
        return False, "broker_publish_queue_full"
    except RuntimeError:
        return False, "broker_publish_failed"
    except Exception:
        return False, "broker_publish_failed"

    try:
        if not info.is_published():
            return False, "broker_puback_timeout"
    except Exception:
        return False, "broker_publish_failed"

    result = callbacks.publish_result(mid, consume=True)
    if result is None:
        # Paho calls on_publish() before marking a QoS 1 message published, so
        # a missing reason code means the broker acknowledgement was not
        # captured. Never infer success from is_published() alone; keep the
        # command on HTTPS fallback instead.
        return False, "broker_puback_unconfirmed"
    success, reason = result
    if not success:
        return False, reason or "broker_puback_rejected"
    return True, None


def _unique_client_id(base_client_id):
    """Return a fresh, bounded client ID so web workers never share a session."""

    prefix = str(base_client_id or "powerable-direct")[:80]
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def _direct_settings(settings=None):
    """Validate the global gate and return settings with a unique client ID."""

    base = dict(settings or mqtt_service.current_settings())
    if not mqtt_service.direct_publish_configured(base):
        raise MqttDirectPublishError("Workerless MQTT publishing is disabled.")
    mqtt_service.validate_mqtt_config(base, require_enabled=True)

    direct = dict(base)
    direct["MQTT_CLIENT_ID"] = _unique_client_id(base.get("MQTT_CLIENT_ID"))
    return direct


def _connection_settings_key(settings):
    """Return an in-memory-only key for settings that require reconnecting."""

    return tuple(settings.get(key) for key in _CONNECTION_SETTING_KEYS)


def _stop_persistent_client():
    """Stop the current Paho loop when settings change in this process."""

    global _PERSISTENT_CLIENT
    global _PERSISTENT_CALLBACKS
    global _PERSISTENT_CLIENT_ID
    global _PERSISTENT_SETTINGS_KEY
    global _PERSISTENT_PROCESS_ID
    global _PERSISTENT_LOOP_STARTED

    client = _PERSISTENT_CLIENT
    loop_started = _PERSISTENT_LOOP_STARTED
    _PERSISTENT_CLIENT = None
    _PERSISTENT_CALLBACKS = None
    _PERSISTENT_CLIENT_ID = None
    _PERSISTENT_SETTINGS_KEY = None
    _PERSISTENT_PROCESS_ID = None
    _PERSISTENT_LOOP_STARTED = False
    if client is not None:
        try:
            client.disconnect()
        except Exception:  # pragma: no cover - shutdown must stay best-effort
            pass
        if loop_started:
            try:
                client.loop_stop()
            except Exception:  # pragma: no cover - shutdown must stay best-effort
                pass


def close_persistent_connection():
    """Close this process's persistent publisher connection, if initialized."""

    with _PERSISTENT_PUBLISH_LOCK:
        _stop_persistent_client()


def _persistent_connection(settings):
    """Return the lazy per-process publisher connection and its callbacks.

    The caller holds ``_PERSISTENT_PUBLISH_LOCK`` for connection setup and the
    complete command publish/PUBACK wait. The Paho client and its network loop
    are created only after the web process has forked and will reconnect
    automatically after a broker/network interruption.
    """

    global _PERSISTENT_CLIENT
    global _PERSISTENT_CALLBACKS
    global _PERSISTENT_CLIENT_ID
    global _PERSISTENT_SETTINGS_KEY
    global _PERSISTENT_PROCESS_ID
    global _PERSISTENT_LOOP_STARTED

    base = dict(settings or mqtt_service.current_settings())
    if not mqtt_service.direct_publish_configured(base):
        raise MqttDirectPublishError("Workerless MQTT publishing is disabled.")
    mqtt_service.validate_mqtt_config(base, require_enabled=True)

    process_id = os.getpid()
    settings_key = _connection_settings_key(base)
    if _PERSISTENT_CLIENT is not None and _PERSISTENT_PROCESS_ID != process_id:
        # A client is initialized lazily by the post-fork web worker. If a
        # process manager nevertheless forks after initialization, never use
        # the inherited socket or client identity in the child.
        _PERSISTENT_CLIENT = None
        _PERSISTENT_CALLBACKS = None
        _PERSISTENT_CLIENT_ID = None
        _PERSISTENT_SETTINGS_KEY = None
        _PERSISTENT_PROCESS_ID = None
        _PERSISTENT_LOOP_STARTED = False
    elif (
        _PERSISTENT_CLIENT is not None
        and _PERSISTENT_SETTINGS_KEY != settings_key
    ):
        _stop_persistent_client()

    if _PERSISTENT_CLIENT is None:
        direct_settings = _direct_settings(base)
        callbacks = _DirectCallbacks()
        client = mqtt_service.create_mqtt_client(
            direct_settings, callbacks=callbacks
        )
        _PERSISTENT_CLIENT = client
        _PERSISTENT_CALLBACKS = callbacks
        _PERSISTENT_CLIENT_ID = direct_settings["MQTT_CLIENT_ID"]
        _PERSISTENT_SETTINGS_KEY = settings_key
        _PERSISTENT_PROCESS_ID = process_id
        try:
            client.connect_async(
                direct_settings["MQTT_BROKER_HOST"],
                int(direct_settings["MQTT_TLS_PORT"]),
                int(direct_settings["MQTT_KEEPALIVE_SECONDS"]),
            )
            client.loop_start()
            _PERSISTENT_LOOP_STARTED = True
        except Exception:
            _stop_persistent_client()
            raise
        return direct_settings, client, callbacks, False

    direct_settings = dict(base)
    direct_settings["MQTT_CLIENT_ID"] = _PERSISTENT_CLIENT_ID
    return (
        direct_settings,
        _PERSISTENT_CLIENT,
        _PERSISTENT_CALLBACKS,
        True,
    )


def _wait_for_connection(callbacks, timeout):
    """Wait a bounded time for initial connect or Paho's automatic reconnect."""

    deadline = time.monotonic() + timeout
    while not callbacks.connected.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise MqttDirectPublishError(
                callbacks.error or "broker_connect_timeout"
            )
        callbacks.connected.wait(min(remaining, 0.1))


def _publish_on_connection(command_id, direct_settings, client, callbacks,
                           connection_reused):
    """Publish one outbox row over an already-created, ready connection."""

    pending_publishes = {}
    pending_publish_infos = {}
    total_started = time.perf_counter()
    try:
        publish_timeout = int(
            direct_settings.get("MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS") or 5
        )
        published = mqtt_service.dispatch_pending_commands(
            client,
            settings=direct_settings,
            pending_publishes=pending_publishes,
            pending_publish_infos=pending_publish_infos,
            limit=1,
            command_ids=[command_id],
            allow_direct=True,
        )
        if published == 0:
            # A concurrent publisher, expiry, or stale connectivity already
            # claimed this command. Never publish a second copy.
            return False

        failures = []
        for mid, tracked_id in list(pending_publishes.items()):
            ack_started = time.perf_counter()
            success, reason = _wait_for_broker_puback(
                pending_publish_infos.get(mid),
                callbacks,
                mid,
                publish_timeout,
            )
            callbacks.publish_result(mid, consume=True)
            _log_latency(
                "mqtt_broker_puback",
                tracked_id,
                (time.perf_counter() - ack_started) * 1000,
                confirmed=success,
                connection_reused=connection_reused,
            )
            if not success:
                failures.append((tracked_id, reason))

        if failures:
            failed_ids = {tracked_id for tracked_id, _reason in failures}
            for tracked_id in pending_publishes.values():
                if tracked_id not in failed_ids:
                    mqtt_service.record_broker_puback(
                        tracked_id, success=True, settings=direct_settings
                    )
            for tracked_id, reason in failures:
                mqtt_service.record_broker_puback(
                    tracked_id,
                    success=False,
                    reason=reason,
                    settings=direct_settings,
                )
            logger.warning(
                "Workerless MQTT publish was not confirmed by the broker; "
                "HTTP fallback remains for command %s: %s",
                command_id,
                mqtt_service._redact_text(failures[0][1], direct_settings),
            )
            return False

        for tracked_id in pending_publishes.values():
            mqtt_service.record_broker_puback(
                tracked_id, success=True, settings=direct_settings
            )
        return True
    except Exception as exc:
        mqtt_service.mark_publish_failure(
            command_id, reason=exc, settings=direct_settings
        )
        logger.warning(
            "Workerless MQTT publish failed; HTTP fallback remains: %s",
            mqtt_service._redact_text(exc, direct_settings),
        )
        return False
    finally:
        _log_latency(
            "mqtt_command_publish",
            command_id,
            (time.perf_counter() - total_started) * 1000,
            connection_reused=connection_reused,
        )


def publish_one_direct_command(command_id, settings=None, client_factory=None):
    """Publish one committed outbox row and wait for the broker PUBACK.

    The production web path reuses one TLS-verified connection per process.
    Supplying ``client_factory`` explicitly selects a bounded, short-lived
    connection for isolated tests. Broker PUBACK never means hardware success.
    """

    command_id = str(command_id)
    try:
        base_settings = dict(settings or mqtt_service.current_settings())
        if not mqtt_service.direct_publish_configured(base_settings):
            raise MqttDirectPublishError(
                "Workerless MQTT publishing is disabled."
            )
        mqtt_service.validate_mqtt_config(base_settings, require_enabled=True)
    except Exception as exc:
        logger.warning(
            "Workerless MQTT publish not attempted: %s",
            mqtt_service._redact_text(exc, settings),
        )
        return False

    direct_settings = base_settings
    persistent = client_factory is None
    if persistent:
        _PERSISTENT_PUBLISH_LOCK.acquire()
    client = None
    loop_started = False
    started = time.perf_counter()
    try:
        if persistent:
            (
                direct_settings,
                client,
                callbacks,
                connection_reused,
            ) = _persistent_connection(settings)
            connect_timeout = int(
                direct_settings.get("MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS") or 5
            )
            if not callbacks.connected.is_set():
                connect_started = time.perf_counter()
                _wait_for_connection(callbacks, connect_timeout)
                _log_latency(
                    "mqtt_connection_ready",
                    command_id,
                    (time.perf_counter() - connect_started) * 1000,
                    connection_reused=connection_reused,
                )
            return _publish_on_connection(
                command_id,
                direct_settings,
                client,
                callbacks,
                connection_reused,
            )

        direct_settings = _direct_settings(settings)
        callbacks = _DirectCallbacks()
        client = client_factory(direct_settings, callbacks=callbacks)
        client.connect_async(
            direct_settings["MQTT_BROKER_HOST"],
            int(direct_settings["MQTT_TLS_PORT"]),
            int(direct_settings["MQTT_KEEPALIVE_SECONDS"]),
        )
        client.loop_start()
        loop_started = True
        connect_timeout = int(
            direct_settings.get("MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS") or 5
        )
        if not callbacks.connected.wait(connect_timeout):
            raise MqttDirectPublishError(
                callbacks.error or "broker_connect_timeout"
            )
        return _publish_on_connection(
            command_id,
            direct_settings,
            client,
            callbacks,
            False,
        )
    except Exception as exc:
        if direct_settings is not None:
            mqtt_service.mark_publish_failure(
                command_id, reason=exc, settings=direct_settings
            )
        logger.warning(
            "Workerless MQTT publish failed; HTTPS fallback remains: %s",
            mqtt_service._redact_text(exc, direct_settings or settings),
        )
        return False
    finally:
        if not persistent and client is not None:
            try:
                client.disconnect()
            except Exception:  # pragma: no cover - cleanup must not mask result
                pass
            if loop_started:
                try:
                    client.loop_stop()
                except Exception:  # pragma: no cover - cleanup must not mask result
                    pass
        if persistent:
            _PERSISTENT_PUBLISH_LOCK.release()
        _log_latency(
            "relay_http_to_mqtt_publish",
            command_id,
            (time.perf_counter() - started) * 1000,
        )


atexit.register(close_persistent_connection)


__all__ = [
    "MqttDirectPublishError",
    "close_persistent_connection",
    "publish_one_direct_command",
]
