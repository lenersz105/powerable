#!/usr/bin/env python3
"""Standalone PowerAble MQTT Phase 2 worker.

This is the ONLY supported entry point that creates an MQTT client. It must be
run as exactly one always-on process. It is deliberately not imported by
``create_app()``, ``wsgi.py``, Gunicorn, or ``scripts/render_start.sh``, so
multiple web workers cannot each open a duplicate subscriber or publisher.

By default the worker stays in genuine shadow mode: it validates and audits
inbound messages but applies none of them. Only with
MQTT_APPLY_INBOUND_ENABLED=1 does it apply telemetry/state/availability and
hardware ACKs. Only when all active-dispatch gates pass does it publish
committed relay commands from the outbox. A broker PUBACK is delivery evidence;
it never marks hardware execution. HTTP polling remains the fallback.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app import create_app  # noqa: E402
from app.config import (  # noqa: E402
    MqttConfigError,
    mqtt_settings_from_env,
    redact_mqtt_config,
    validate_mqtt_config,
)
from app.services.mqtt_service import MqttShadowClient  # noqa: E402

logger = logging.getLogger("powerable.mqtt_worker")


def build_parser():
    parser = argparse.ArgumentParser(description="PowerAble MQTT Phase 2 worker")
    parser.add_argument(
        "--config-check",
        action="store_true",
        help="Validate settings and print redacted diagnostics, then exit.",
    )
    parser.add_argument(
        "--config",
        default=None,
        choices=("development", "testing", "production"),
        help="Flask config name (defaults to FLASK_ENV or production).",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("MQTT_LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        help="Worker log level.",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    settings = mqtt_settings_from_env()

    if args.config_check:
        try:
            validate_mqtt_config(settings, require_enabled=True)
        except MqttConfigError as exc:
            logger.error("MQTT configuration check failed: %s", exc)
            return 2
        print(json.dumps(redact_mqtt_config(settings), indent=2, sort_keys=True))
        return 0

    if not settings.get("MQTT_ENABLED"):
        logger.info("MQTT_ENABLED is off; Phase 2 worker exiting without connecting.")
        return 0

    config_name = args.config or os.environ.get("FLASK_ENV", "production")
    app = create_app(config_name)
    worker = MqttShadowClient(app, settings)
    try:
        worker.run_forever()
    except KeyboardInterrupt:
        logger.info("MQTT worker interrupted")
    finally:
        worker.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
