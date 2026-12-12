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
