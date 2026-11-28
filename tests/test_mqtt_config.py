"""Configuration tests for additive MQTT Phase 2 settings."""

import json

import pytest

from app.config import (
    MqttConfigError,
    mqtt_settings_from_env,
    redact_mqtt_config,
    validate_mqtt_config,
)


def _enabled_env(tmp_path, **overrides):
    ca_file = tmp_path / "emqxsl-ca.crt"
    ca_file.write_text("test-ca", encoding="utf-8")
    env = {
        "MQTT_ENABLED": "1",
        "MQTT_BACKEND_USERNAME": "powerable_backend",
        "MQTT_BACKEND_PASSWORD": "test-only-placeholder",
        "MQTT_CA_CERT_PATH": str(ca_file),
    }
    env.update(overrides)
    return env


def test_defaults_keep_all_mqtt_flags_and_credentials_off():
    settings = mqtt_settings_from_env({})

    assert settings["MQTT_ENABLED"] is False
    assert settings["MQTT_WEBHOOK_ENABLED"] is False
    assert settings["MQTT_WEBHOOK_SECRET"] == ""
    assert settings["MQTT_COMMANDS_ENABLED"] is False
    assert settings["MQTT_DIRECT_PUBLISH_ENABLED"] is False
    assert settings["MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS"] == 5
    assert settings["MQTT_DIRECT_PUBLISH_TIMEOUT_SECONDS"] == 5
    assert settings["MQTT_APPLY_INBOUND_ENABLED"] is False
    assert settings["MQTT_FIRMWARE_COMPATIBLE"] is False
    assert settings["MQTT_BROKER_HOST"] == "t619e1a3.ala.asia-southeast1.emqxsl.com"
    assert settings["MQTT_TLS_PORT"] == 8883
    assert settings["MQTT_WS_PORT"] == 8084
    assert settings["MQTT_TLS_VERIFY"] is True
    assert settings["MQTT_BACKEND_USERNAME"] == ""
    assert settings["MQTT_PASSWORD"] == ""
    assert settings["MQTT_COMMAND_RETAIN"] is False
    assert settings["MQTT_COMMAND_QOS"] == 1
    assert settings["MQTT_COMMAND_SCHEMA_VERSION"] == 1
    assert settings["MQTT_OBSERVED_AT_MAX_SKEW_SECONDS"] == 60
    assert settings["MQTT_CA_CERT_PATH"].endswith("emqxsl-ca.crt")
    assert validate_mqtt_config(settings, require_enabled=False) is True


def test_webhook_enabled_requires_a_secret():
    enabled = mqtt_settings_from_env(
        {"MQTT_WEBHOOK_ENABLED": "1", "MQTT_WEBHOOK_SECRET": "  "}
    )
    with pytest.raises(MqttConfigError, match="MQTT_WEBHOOK_SECRET"):
        validate_mqtt_config(enabled, require_enabled=False)

    enabled["MQTT_WEBHOOK_SECRET"] = "test-only-secret"
    assert validate_mqtt_config(enabled, require_enabled=False) is True


def test_enabled_config_requires_environment_credentials_and_ca_file(tmp_path):
    ca_file = tmp_path / "emqxsl-ca.crt"
    ca_file.write_text("test-ca", encoding="utf-8")
    settings = mqtt_settings_from_env(
        {"MQTT_ENABLED": "1", "MQTT_CA_CERT_PATH": str(ca_file)}
    )

    with pytest.raises(MqttConfigError, match="MQTT_BACKEND_USERNAME"):
        validate_mqtt_config(settings, require_enabled=True)

    settings["MQTT_BACKEND_USERNAME"] = "powerable_backend"
    with pytest.raises(MqttConfigError, match="MQTT_BACKEND_PASSWORD"):
        validate_mqtt_config(settings, require_enabled=True)

    settings["MQTT_PASSWORD"] = "test-only-placeholder"
    settings["MQTT_CA_CERT_PATH"] = str(tmp_path / "missing-ca.crt")
    with pytest.raises(MqttConfigError, match="CA file"):
        validate_mqtt_config(settings, require_enabled=True)

    settings["MQTT_CA_CERT_PATH"] = str(ca_file)
    assert validate_mqtt_config(settings, require_enabled=True) is True


def test_commands_flag_requires_explicit_firmware_compatibility(tmp_path):
    settings = mqtt_settings_from_env(
        _enabled_env(tmp_path, MQTT_COMMANDS_ENABLED="1")
    )

    with pytest.raises(MqttConfigError, match="MQTT_FIRMWARE_COMPATIBLE"):
        validate_mqtt_config(settings, require_enabled=True)

    compatible = mqtt_settings_from_env(
        _enabled_env(
            tmp_path,
            MQTT_COMMANDS_ENABLED="1",
            MQTT_APPLY_INBOUND_ENABLED="1",
            MQTT_FIRMWARE_COMPATIBLE="1",
        )
    )
    assert validate_mqtt_config(compatible, require_enabled=True) is True


def test_commands_flag_requires_inbound_acknowledgement_application(tmp_path):
    settings = mqtt_settings_from_env(
        _enabled_env(
            tmp_path,
            MQTT_COMMANDS_ENABLED="1",
            MQTT_FIRMWARE_COMPATIBLE="1",
        )
    )

    with pytest.raises(MqttConfigError, match="MQTT_APPLY_INBOUND_ENABLED"):
        validate_mqtt_config(settings, require_enabled=True)


def test_direct_publish_requires_firmware_and_inbound_acknowledgement(tmp_path):
    missing_firmware = mqtt_settings_from_env(
        _enabled_env(
            tmp_path,
            MQTT_DIRECT_PUBLISH_ENABLED="1",
            MQTT_APPLY_INBOUND_ENABLED="1",
        )
    )
    with pytest.raises(MqttConfigError, match="MQTT_FIRMWARE_COMPATIBLE"):
        validate_mqtt_config(missing_firmware, require_enabled=False)

    missing_inbound = mqtt_settings_from_env(
        _enabled_env(
            tmp_path,
            MQTT_DIRECT_PUBLISH_ENABLED="1",
            MQTT_FIRMWARE_COMPATIBLE="1",
        )
    )
    with pytest.raises(MqttConfigError, match="MQTT_APPLY_INBOUND_ENABLED"):
        validate_mqtt_config(missing_inbound, require_enabled=False)

    valid = mqtt_settings_from_env(
        _enabled_env(
            tmp_path,
            MQTT_DIRECT_PUBLISH_ENABLED="1",
            MQTT_APPLY_INBOUND_ENABLED="1",
            MQTT_FIRMWARE_COMPATIBLE="1",
        )
    )
    assert validate_mqtt_config(valid, require_enabled=True) is True


def test_direct_publish_timeouts_must_be_positive():
    settings = mqtt_settings_from_env({})
    settings["MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS"] = 0
    with pytest.raises(MqttConfigError, match="MQTT_DIRECT_CONNECT_TIMEOUT_SECONDS"):
        validate_mqtt_config(settings, require_enabled=False)


def test_retained_or_wrong_qos_commands_are_rejected(tmp_path):
    retained = mqtt_settings_from_env(_enabled_env(tmp_path))
    retained["MQTT_COMMAND_RETAIN"] = True
    with pytest.raises(MqttConfigError, match="Retained"):
        validate_mqtt_config(retained, require_enabled=False)

    wrong_qos = mqtt_settings_from_env(_enabled_env(tmp_path))
    wrong_qos["MQTT_COMMAND_QOS"] = 0
    with pytest.raises(MqttConfigError, match="QoS 1"):
        validate_mqtt_config(wrong_qos, require_enabled=False)


def test_dispatch_tuning_values_must_be_positive():
    settings = mqtt_settings_from_env({})
    settings["MQTT_DISPATCH_LEASE_SECONDS"] = 0
    with pytest.raises(MqttConfigError, match="MQTT_DISPATCH_LEASE_SECONDS"):
        validate_mqtt_config(settings, require_enabled=False)


def test_observed_at_skew_tolerance_must_be_positive():
    settings = mqtt_settings_from_env({})
    settings["MQTT_OBSERVED_AT_MAX_SKEW_SECONDS"] = 0
    with pytest.raises(MqttConfigError, match="MQTT_OBSERVED_AT_MAX_SKEW_SECONDS"):
        validate_mqtt_config(settings, require_enabled=False)


def test_tls_verification_cannot_be_disabled(tmp_path):
    settings = mqtt_settings_from_env(_enabled_env(tmp_path))
    settings["MQTT_TLS_VERIFY"] = False

    with pytest.raises(MqttConfigError, match="certificate verification"):
        validate_mqtt_config(settings, require_enabled=True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("true", True), ("YES", True), ("on", True), ("0", False),
     ("false", False), ("", False), ("maybe", False)],
)
def test_boolean_flags_fail_closed(raw, expected):
    settings = mqtt_settings_from_env({"MQTT_ENABLED": raw})
    assert settings["MQTT_ENABLED"] is expected


def test_redacted_diagnostics_hide_username_and_password():
    settings = mqtt_settings_from_env(
        {
            "MQTT_BACKEND_USERNAME": "powerable_backend",
            "MQTT_BACKEND_PASSWORD": "test-only-placeholder",
            "MQTT_FIRMWARE_COMPATIBLE": "1",
            "MQTT_WEBHOOK_ENABLED": "1",
            "MQTT_WEBHOOK_SECRET": "test-only-webhook-secret",
            "MQTT_DIRECT_PUBLISH_ENABLED": "1",
        }
    )

    snapshot = redact_mqtt_config(settings)
    serialized = json.dumps(snapshot)

    assert "powerable_backend" not in serialized
    assert "test-only-placeholder" not in serialized
    assert "test-only-webhook-secret" not in serialized
    assert snapshot["mqtt_webhook_enabled"] is True
    assert snapshot["mqtt_webhook_secret_set"] is True
    assert snapshot["username_set"] is True
    assert snapshot["password_set"] is True
    assert snapshot["tls_verify"] is True
    assert snapshot["firmware_compatible"] is True
    assert snapshot["direct_publish_enabled"] is True
    assert snapshot["direct_connect_timeout_seconds"] == 5
    assert snapshot["direct_publish_timeout_seconds"] == 5
    assert snapshot["apply_inbound_enabled"] is False
    assert snapshot["observed_at_max_skew_seconds"] == 60
    assert snapshot["command_qos"] == 1


def test_testing_config_forces_mqtt_off(app):
    assert app.config["MQTT_ENABLED"] is False
    assert app.config["MQTT_WEBHOOK_ENABLED"] is False
    assert app.config["MQTT_WEBHOOK_SECRET"] == ""
    assert app.config["MQTT_COMMANDS_ENABLED"] is False
    assert app.config["MQTT_DIRECT_PUBLISH_ENABLED"] is False
    assert app.config["MQTT_APPLY_INBOUND_ENABLED"] is False
    assert app.config["MQTT_FIRMWARE_COMPATIBLE"] is False
    assert app.config["MQTT_PASSWORD"] == ""
    assert app.config["HARDWARE_STATUS_FRESHNESS_SECONDS"] == 60
