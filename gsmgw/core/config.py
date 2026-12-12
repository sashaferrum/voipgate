"""Загрузка и валидация файлов конфигурации шлюза."""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any

import yaml

WATCHDOG_DEFAULTS = {
    "check_interval": 20,
    "startup_grace": 180,
    "asterisk_restart_interval": 120,
    "asterisk_restart_limit": 3,
    "asterisk_restart_window": 3600,
    "reboot_after": 900,
    "reboot_limit": 3,
    "reboot_window": 3600,
    "modem_retry_interval": 120,
    "modem_retry_limit": 3,
    "min_memory_mb": 32,
    "min_run_mb": 8,
}

_WATCHDOG_RANGES = {
    "check_interval": (15, 30),
    "startup_grace": (30, 3600),
    "asterisk_restart_interval": (30, 3600),
    "asterisk_restart_limit": (1, 20),
    "asterisk_restart_window": (60, 86400),
    "reboot_after": (120, 86400),
    "reboot_limit": (1, 20),
    "reboot_window": (3600, 86400),
    "modem_retry_interval": (30, 3600),
    "modem_retry_limit": (1, 20),
    "min_memory_mb": (1, 4096),
    "min_run_mb": (1, 4096),
}


class ConfigError(ValueError):
    """Ошибка структуры или значения конфигурации."""


def _mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ConfigError(f"{path}: ожидался объект")
    return value


def _keys(
    value: dict[str, Any],
    path: str,
    required: set[str],
    optional: set[str] | None = None,
) -> None:
    optional = optional or set()
    missing = required - value.keys()
    extra = value.keys() - required - optional
    if missing:
        raise ConfigError(f"{path}: отсутствуют поля: {', '.join(sorted(missing))}")
    if extra:
        raise ConfigError(f"{path}: неизвестные поля: {', '.join(sorted(extra))}")


def _string(value: Any, path: str, *, nullable: bool = False) -> None:
    if nullable and value is None:
        return
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}: ожидалась непустая строка")


def _integer(value: Any, path: str, low: int, high: int) -> None:
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{path}: ожидалось целое число от {low} до {high}")


def _boolean(value: Any, path: str) -> None:
    if type(value) is not bool:
        raise ConfigError(f"{path}: ожидалось логическое значение")


def _yaml_file(path: str | Path) -> dict[str, Any]:
    try:
        with Path(path).open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"{path}: не удалось прочитать YAML: {exc}") from exc
    return _mapping(data, str(path))


def load_config(path: str | Path) -> dict[str, Any]:
    """Прочитать и проверить config.yaml."""
    data = _yaml_file(path)
    validate_config(data)
    return data


def load_hardware(path: str | Path) -> dict[str, Any]:
    """Прочитать и проверить hardware.yaml."""
    data = _yaml_file(path)
    validate_hardware(data)
    return data


def validate_hardware(data: dict[str, Any]) -> None:
    """Проверить структуру аппаратных настроек."""
    _keys(data, "hardware", {"schema_version", "modems", "watchdog"})
    _integer(data["schema_version"], "schema_version", 1, 1)

    modems = _mapping(data["modems"], "modems")
    _keys(modems, "modems", {"modem1", "modem2"})
    for modem_name, modem_value in modems.items():
        modem = _mapping(modem_value, f"modems.{modem_name}")
        _keys(modem, f"modems.{modem_name}", {"power", "usb_path"})
        _gpio(modem["power"], f"modems.{modem_name}.power", {"on", "off"})
        _string(modem["usb_path"], f"modems.{modem_name}.usb_path", nullable=True)

    watchdog = _mapping(data["watchdog"], "watchdog")
    _keys(watchdog, "watchdog", {"wdi"})
    _gpio(watchdog["wdi"], "watchdog.wdi", {"input"})

def _gpio(value: Any, path: str, states: set[str]) -> None:
    gpio = _mapping(value, path)
    _keys(gpio, path, {"chip", "line", "active_high", "default_state"})
    chip = gpio["chip"]
    line = gpio["line"]
    if (chip is None) != (line is None):
        raise ConfigError(f"{path}: chip и line должны быть заданы вместе")
    if chip is not None:
        _string(chip, f"{path}.chip")
        _integer(line, f"{path}.line", 0, 100000)
    _boolean(gpio["active_high"], f"{path}.active_high")
    if gpio["default_state"] not in states:
        raise ConfigError(
            f"{path}.default_state: допустимы значения {', '.join(sorted(states))}"
        )


def validate_config(data: dict[str, Any]) -> None:
    """Проверить структуру прикладной конфигурации."""
    _keys(
        data,
        "config",
        {"schema_version", "system", "sip", "modems", "subscribers", "routing"},
    )
    _integer(data["schema_version"], "schema_version", 1, 1)

    system = _mapping(data["system"], "system")
    _keys(system, "system", {"hostname", "web"}, {"network", "watchdog"})
    _string(system["hostname"], "system.hostname")
    web = _mapping(system["web"], "system.web")
    _keys(web, "system.web", {"host", "port"})
    _string(web["host"], "system.web.host")
    _integer(web["port"], "system.web.port", 1, 65535)
    if "watchdog" in system:
        watchdog = _mapping(system["watchdog"], "system.watchdog")
        _keys(watchdog, "system.watchdog", set(), set(WATCHDOG_DEFAULTS))
        for name, value in watchdog.items():
            low, high = _WATCHDOG_RANGES[name]
            _integer(value, f"system.watchdog.{name}", low, high)
    if "network" in system:
        network = _mapping(system["network"], "system.network")
        _keys(network, "system.network", {"wifi_enabled", "wifi_ssid"})
        _boolean(network["wifi_enabled"], "system.network.wifi_enabled")
        _string(network["wifi_ssid"], "system.network.wifi_ssid", nullable=True)
        if network["wifi_ssid"] is not None:
            ssid = network["wifi_ssid"]
            if (
                len(ssid.encode("utf-8")) > 32
                or any(ord(char) < 32 or ord(char) == 127 for char in ssid)
            ):
                raise ConfigError(
                    "system.network.wifi_ssid: длина должна быть 1–32 байта"
                )
        if network["wifi_enabled"] and not network["wifi_ssid"]:
            raise ConfigError(
                "system.network.wifi_ssid: укажите имя сети для включения Wi-Fi"
            )

    sip = _mapping(data["sip"], "sip")
    _keys(
        sip,
        "sip",
        {"tls_port", "external_address", "local_net", "rtp_start", "rtp_end"},
    )
    _integer(sip["tls_port"], "sip.tls_port", 1, 65535)
    if system["web"]["port"] == 22 or sip["tls_port"] in (22, system["web"]["port"]):
        raise ConfigError("Порты SSH, веб-интерфейса и SIP-TLS должны различаться")
    _string(sip["external_address"], "sip.external_address", nullable=True)
    if sip["external_address"] is not None:
        host = sip["external_address"]
        if not re.fullmatch(r"[A-Za-z0-9.:-]+", host):
            raise ConfigError("sip.external_address: ожидался IP-адрес или DNS-имя")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not re.fullmatch(
                r"(?=.{1,253}\Z)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)(?:\."
                r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*",
                host,
            ):
                raise ConfigError(
                    "sip.external_address: ожидался IP-адрес или DNS-имя"
                )
    if sip["local_net"] is not None:
        _string(sip["local_net"], "sip.local_net")
        try:
            ipaddress.ip_network(sip["local_net"], strict=False)
        except ValueError as exc:
            raise ConfigError("sip.local_net: ожидалась подсеть в формате CIDR") from exc
    _integer(sip["rtp_start"], "sip.rtp_start", 1024, 65535)
    _integer(sip["rtp_end"], "sip.rtp_end", 1024, 65535)
    if sip["rtp_start"] > sip["rtp_end"]:
        raise ConfigError("sip.rtp_start: начало диапазона больше конца")

    modems = _mapping(data["modems"], "modems")
    _keys(modems, "modems", {"modem1", "modem2"})
    for modem_name, modem_value in modems.items():
        modem = _mapping(modem_value, f"modems.{modem_name}")
        _keys(
            modem,
            f"modems.{modem_name}",
            {"enabled", "incoming_subscribers"},
            {"sim_number", "factory_imei"},
        )
        _boolean(modem["enabled"], f"modems.{modem_name}.enabled")
        if "sim_number" in modem:
            _string(modem["sim_number"], f"modems.{modem_name}.sim_number", nullable=True)
            if modem["sim_number"] is not None and not re.fullmatch(
                r"\+?[0-9]{5,20}", modem["sim_number"]
            ):
                raise ConfigError(
                    f"modems.{modem_name}.sim_number: ожидалось от 5 до 20 цифр"
                )
        if "factory_imei" in modem:
            imei = modem["factory_imei"]
            if imei is not None and (
                not isinstance(imei, str) or not re.fullmatch(r"[0-9]{15}", imei)
            ):
                raise ConfigError(
                    f"modems.{modem_name}.factory_imei: ожидалось 15 цифр"
                )
        incoming = modem["incoming_subscribers"]
        if not isinstance(incoming, list) or any(not isinstance(item, str) for item in incoming):
            raise ConfigError(
                f"modems.{modem_name}.incoming_subscribers: ожидался список логинов"
            )

    subscribers = data["subscribers"]
    if not isinstance(subscribers, list):
        raise ConfigError("subscribers: ожидался список")
    extensions: set[str] = set()
    for index, subscriber_value in enumerate(subscribers):
        path = f"subscribers[{index}]"
        subscriber = _mapping(subscriber_value, path)
        _keys(subscriber, path, {"extension", "name", "enabled", "outgoing", "comment"})
        extension = subscriber["extension"]
        if not isinstance(extension, str) or not re.fullmatch(r"[0-9]{2,8}", extension):
            raise ConfigError(f"{path}.extension: логин должен содержать 2–8 цифр")
        if extension in extensions:
            raise ConfigError(f"{path}.extension: повторяющийся логин {extension}")
        extensions.add(extension)
        _string(subscriber["name"], f"{path}.name")
        _boolean(subscriber["enabled"], f"{path}.enabled")
        if subscriber["outgoing"] not in {"modem1", "modem2", "any"}:
            raise ConfigError(f"{path}.outgoing: допустимы modem1, modem2 или any")
        if not isinstance(subscriber["comment"], str):
            raise ConfigError(f"{path}.comment: ожидалась строка")

    for modem_name, modem in modems.items():
        for extension in modem["incoming_subscribers"]:
            if extension not in extensions:
                raise ConfigError(
                    f"modems.{modem_name}.incoming_subscribers: "
                    f"абонент {extension!r} не объявлен"
                )

    routing = _mapping(data["routing"], "routing")
    _keys(
        routing,
        "routing",
        {"blocked_prefixes", "short_numbers"},
        {"incoming_timeout"},
    )
    if "incoming_timeout" in routing:
        _integer(routing["incoming_timeout"], "routing.incoming_timeout", 1, 300)
    prefixes = routing["blocked_prefixes"]
    if not isinstance(prefixes, list) or any(
        not isinstance(item, str) or not re.fullmatch(r"\+[0-9]+", item)
        for item in prefixes
    ):
        raise ConfigError("routing.blocked_prefixes: ожидался список префиксов вида +7809")
    short_numbers = _mapping(routing["short_numbers"], "routing.short_numbers")
    for number, enabled in short_numbers.items():
        if not re.fullmatch(r"[0-9]{1,6}", number):
            raise ConfigError(
                f"routing.short_numbers.{number}: ожидался номер длиной 1–6 цифр"
            )
        _boolean(enabled, f"routing.short_numbers.{number}")
