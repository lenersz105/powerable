"""Workerless, bounded MQTT command publisher for the web process.

This module deliberately creates only short-lived MQTT 5 clients. Each call:

* requires the separate ``MQTT_DIRECT_PUBLISH_ENABLED`` opt-in;
* creates a unique client ID, so Gunicorn workers cannot share a broker session;
* verifies the broker certificate using the configured CA file;
* connects and waits for a broker PUBACK with explicit timeouts;
* publishes one already-committed outbox row at QoS 1, non-retained, with MQTT
  message expiry;
* stops the Paho network loop and disconnects in ``finally``.

A broker PUBACK is delivery evidence only. This module never changes a relay
state and never marks a command completed; only a valid hardware ACK may do
that through the shared inbound pipeline.
"""

from __future__ import annotations

import logging
import threading
import uuid

from app.services import mqtt_service

logger = logging.getLogger(__name__)


class MqttDirectPublishError(RuntimeError):
    """Raised when a bounded direct publish cannot complete safely."""


class _DirectCallbacks:
    """Minimal Paho v2 callbacks for a single connection attempt."""

    def __init__(self):
        self.connected = threading.Event()
        self.failed = threading.Event()
        self.error = None

    @staticmethod
    def _is_success(reason_code):
        try:
            return int(reason_code) == 0
        except (TypeError, ValueError):
            return not bool(getattr(reason_code, "is_failure", True))

    def on_connect(self, client, userdata, flags, reason_code, properties):
        if self._is_success(reason_code):
            self.connected.set()
            return
        self.error = f"broker_rejected_connection:{reason_code}"
        self.failed.set()

    def on_connect_fail(self, client, userdata):
        self.error = "broker_connection_failed"
        self.failed.set()

    def on_disconnect(self, client, userdata, disconnect_flags, reason_code, properties):
        # Normal cleanup at the end of publish is expected. A disconnect before
        # the PUBACK is surfaced by wait_for_publish() below.
        return None

    def on_subscribe(self, client, userdata, mid, reason_codes, properties):
        # The publisher never subscribes; this keeps the Paho callback surface
        # complete for create_mqtt_client().
        return None

    def on_publish(self, client, userdata, mid, reason_code, properties):
        # wait_for_publish() is the bounded PUBACK authority for this client.
        return None

    def on_message(self, client, userdata, message):
        # The publisher never subscribes, so inbound messages are ignored.
        return None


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


def publish_one_direct_command(command_id, settings=None, client_factory=None):
    """Publish one committed outbox row and wait for its broker PUBACK.

    Returns ``True`` only after a bounded connect, a successful QoS 1 publish,
    and a broker PUBACK. All failures leave the command on its existing
    command ID with HTTP polling as the safe fallback.
    """

    command_id = str(command_id)
    try:
        direct_settings = _direct_settings(settings)
    except Exception as exc:
        logger.warning(
            "Workerless MQTT publish not attempted: %s",
            mqtt_service._redact_text(exc, settings),
        )
        return False

    callbacks = _DirectCallbacks()
    client = None
    loop_started = False
    pending_publishes = {}
    try:
        factory = client_factory or mqtt_service.create_mqtt_client
        client = factory(direct_settings, callbacks=callbacks)

        connect_timeout = int(
            direct_settings.get("MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS") or 5
        )
        publish_timeout = int(
            direct_settings.get("MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS") or 5
        )

        client.connect_async(
            direct_settings["MQTT_BROKER_HOST"],
            int(direct_settings["MQTT_TLS_PORT"]),
            int(direct_settings["MQTT_KEEPALIVE_SECONDS"]),
        )
        client.loop_start()
        loop_started = True
        if not callbacks.connected.wait(connect_timeout):
            reason = callbacks.error or "broker_connect_timeout"
            raise MqttDirectPublishError(reason)

        published = mqtt_service.dispatch_pending_commands(
            client,
            settings=direct_settings,
            pending_publishes=pending_publishes,
            limit=1,
            command_ids=[command_id],
            allow_direct=True,
        )
        if published == 0:
            # A concurrent publisher, expiry, or stale connectivity already
            # claimed this command. Never publish a second copy.
            return False

        timed_out = []
        for mid, tracked_id in list(pending_publishes.items()):
            acknowledged = client.wait_for_publish(mid, timeout=publish_timeout)
            if not acknowledged:
                timed_out.append(tracked_id)

        if timed_out:
            for tracked_id in timed_out:
                mqtt_service.record_broker_puback(
                    tracked_id,
                    success=False,
                    reason="broker_puback_timeout",
                    settings=direct_settings,
                )
            logger.warning(
                "Workerless MQTT publish timed out waiting for PUBACK; "
                "HTTP fallback remains for command %s",
                command_id,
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
        if client is not None:
            try:
                client.disconnect()
            except Exception:  # pragma: no cover - cleanup must not mask result
                pass
        if loop_started:
            try:
                client.loop_stop()
            except Exception:  # pragma: no cover - cleanup must not mask result
                pass


__all__ = ["MqttDirectPublishError", "publish_one_direct_command"]
