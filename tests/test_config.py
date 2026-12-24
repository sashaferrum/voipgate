from copy import deepcopy
from pathlib import Path

import pytest

from gsmgw.core.config import (
    ConfigError,
    load_config,
    load_hardware,
    validate_config,
    validate_hardware,
)

ROOT = Path(__file__).resolve().parents[1]


def test_example_configurations_load():
    config = load_config(ROOT / "config.yaml")
    hardware = load_hardware(ROOT / "hardware.yaml")

    assert config["schema_version"] == 1
    assert hardware["watchdog"]["wdi"]["default_state"] == "input"


def test_config_rejects_unknown_fields():
    config = load_config(ROOT / "config.yaml")
    config["unexpected"] = True

    with pytest.raises(ConfigError, match="неизвестные поля"):
        validate_config(config)


def test_config_rejects_unassigned_incoming_subscriber():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["modems"]["modem1"]["incoming_subscribers"] = ["1001"]

    with pytest.raises(ConfigError, match="не объявлен"):
        validate_config(config)


def test_hardware_rejects_partially_configured_gpio(tmp_path):
    hardware_path = tmp_path / "hardware.yaml"
    hardware_path.write_text(
        (ROOT / "hardware.yaml").read_text(encoding="utf-8").replace(
            '      chip: "1c20800.pinctrl"\n      line: 10',
            '      chip: "1c20800.pinctrl"\n      line: null',
            1,
        ),
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="должны быть заданы вместе"):
        load_hardware(hardware_path)


def test_hardware_rejects_unknown_fields():
    hardware = load_hardware(ROOT / "hardware.yaml")
    hardware["unexpected"] = True

    with pytest.raises(ConfigError, match="неизвестные поля"):
        validate_hardware(hardware)


def test_watchdog_thresholds_must_be_positive():
    config = load_config(ROOT / "config.yaml")
    config["system"]["watchdog"]["min_run_mb"] = 0
    with pytest.raises(ConfigError, match="system.watchdog.min_run_mb"):
        validate_config(config)


@pytest.mark.parametrize("hostname", ["", "-gateway", "bad/name", "a" * 59])
def test_system_hostname_rejects_invalid_values(hostname):
    config = load_config(ROOT / "config.yaml")
    config["system"]["hostname"] = hostname

    with pytest.raises(ConfigError, match="system.hostname"):
        validate_config(config)


@pytest.mark.parametrize("timezone", ["", "../UTC", "Europe//Moscow", "a" * 101])
def test_system_timezone_rejects_invalid_values(timezone):
    config = load_config(ROOT / "config.yaml")
    config["system"]["timezone"] = timezone

    with pytest.raises(ConfigError, match="system.timezone"):
        validate_config(config)


def test_virtual_number_defaults_are_disabled_and_configurable():
    config = load_config(ROOT / "config.yaml")

    assert set(config["virtual_numbers"]) == {"virtual1", "virtual2"}
    assert all(not line["enabled"] for line in config["virtual_numbers"].values())

    line = config["virtual_numbers"]["virtual1"]
    line.update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        source_addresses=["203.0.113.10/32"],
    )
    validate_config(config)


def test_ip_authenticated_virtual_line_requires_source_addresses():
    config = load_config(ROOT / "config.yaml")
    line = config["virtual_numbers"]["virtual1"]
    line.update(
        enabled=True,
        connection="ip_auth",
        server="sip.provider.example",
        number="74951234567",
    )

    with pytest.raises(ConfigError, match="source_addresses"):
        validate_config(config)


def test_virtual_number_rejects_unsupported_codec_and_transport():
    config = load_config(ROOT / "config.yaml")
    line = config["virtual_numbers"]["virtual1"]
    line["codecs"] = ["g722"]
    with pytest.raises(ConfigError, match="кодеки"):
        validate_config(config)

    line["codecs"] = ["alaw"]
    line["transport"] = "ws"
    with pytest.raises(ConfigError, match="transport"):
        validate_config(config)


def test_legacy_config_without_virtual_numbers_remains_valid():
    config = load_config(ROOT / "config.yaml")
    config.pop("virtual_numbers")

    validate_config(config)
