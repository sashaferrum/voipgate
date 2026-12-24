"""Локальные интеграции веб-интерфейса с конфигурацией и Asterisk."""

from __future__ import annotations

import csv
import gzip
import json
import logging
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from gsmgw.core.asterisk import generate_asterisk_configs
from gsmgw.core.power import load_power_states
from gsmgw.core.config import ConfigError, validate_config
from gsmgw.modem_state import modem_state_is_healthy
from gsmgw.network import validate_wifi_password, wireless_interfaces

_SIP_PASSWORD = re.compile(r"[A-Za-z0-9_-]{20,}\Z")
NETWORK_CLASS_DIR = Path("/sys/class/net")
LOG = logging.getLogger("gsmgw.web")


def _format_asterisk_uptime(output: str) -> str:
    def format_line(match: re.Match[str]) -> str:
        seconds = int(match.group(2))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{match.group(1)}: {hours}:{minutes:02d}:{seconds:02d}"

    formatted, count = re.subn(
        r"^(System uptime|Last reload):[ \t]*(\d+)[ \t]*$",
        format_line,
        output,
        flags=re.MULTILINE,
    )
    if not count:
        LOG.warning("Не удалось распознать время работы Asterisk: %s", output)
    return formatted


def _last_full_flush(path: Path) -> str:
    try:
        timestamp = int(path.read_text(encoding="ascii").strip())
        if timestamp < 1577836800:
            raise ValueError("Некорректное время сохранения")
        return datetime.fromtimestamp(timestamp).strftime("%y-%m-%d / %H:%M:%S")
    except FileNotFoundError:
        return "нет данных"
    except (OSError, ValueError, OverflowError) as exc:
        LOG.warning("Не удалось прочитать время сохранения журналов и CDR: %s", exc)
        return "недоступно"


def _asterisk_metrics(
    results: dict[str, str | None], formatted: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    metrics: dict[str, str] = {}
    errors = [formatted["channels"]] if results["channels"] is None else []
    for key, source, pattern, label in (
        ("channels", "channels", r"^\s*(\d+)\s+active channels?\s*$", "каналы"),
        ("calls", "channels", r"^\s*(\d+)\s+active calls?\s*$", "активные вызовы"),
        ("processed", "channels", r"^\s*(\d+)\s+calls? processed\s*$", "обработанные вызовы"),
    ):
        output = formatted[source]
        match = (
            re.search(pattern, output, re.MULTILINE | re.IGNORECASE)
            if results[source] is not None
            else None
        )
        metrics[key] = match.group(1) if match else "недоступно"
        if match is None and results[source] is not None:
            LOG.warning("Не удалось распознать показатель Asterisk «%s»: %s", label, output)
            errors.append(f"Не удалось распознать показатель Asterisk: {label}.")
    return metrics, errors


def _modem_summary(output: str, powered: bool | None) -> dict[str, Any]:
    state = re.search(r"^\s*State\s*:\s*(.+?)\s*$", output, re.I | re.M)
    registration = re.search(
        r"^\s*GSM Registration Status\s*:\s*(.+?)\s*$", output, re.I | re.M
    )
    signal = re.search(r"(?:\+CSQ\s*:\s*|RSSI\s*[:=]\s*)(-?\d+)", output, re.I)
    network = re.search(
        r"^\s*(?:Access technology|Network(?: type)?|Technology|RAT)\s*:\s*(.+?)\s*$",
        output,
        re.I | re.M,
    )

    level = None
    if signal:
        value = int(signal.group(1))
        if 0 <= value <= 31:
            level = min(5, value * 5 // 32 + 1)
        elif -113 <= value <= -51:
            level = min(5, max(1, (value + 113) * 5 // 63 + 1))

    network_name = "нет данных"
    if network:
        value = network.group(1).upper()
        if "LTE" in value or "4G" in value:
            network_name = "4G (LTE)"
        elif any(name in value for name in ("WCDMA", "UMTS", "3G", "HSDPA", "HSUPA", "HSPA")):
            network_name = "3G"
        elif "GSM" in value or "2G" in value or "EDGE" in value:
            network_name = "2G"
        elif "NR5G" in value or "5G" in value:
            network_name = "5G"

    registration_name = "нет данных"
    if registration:
        value = registration.group(1).lower()
        if "not registered" in value or "no service" in value:
            registration_name = "нет регистрации"
        elif "registered" in value:
            registration_name = "зарегистрирован"

    driver_state = state.group(1).lower() if state else ""
    call_state = (
        "Свободен"
        if driver_state == "free"
        else "Занят"
        if modem_state_is_healthy(driver_state)
        else "Недоступен"
    )
    if call_state == "Недоступен":
        level = None
    if powered is False:
        call_state = "Недоступен"
        registration_name = "нет данных"
        level = None
        network_name = "нет данных"
    return {
        "power": (
            "Включён"
            if powered is True
            else "Выключен"
            if powered is False
            else "нет данных"
        ),
        "call_state": call_state,
        "registration": registration_name,
        "signal_level": level,
        "network": network_name,
    }


def _subscriber_statuses(
    subscribers: list[dict[str, Any]], contacts: str | None, channels: str | None
) -> list[dict[str, str]]:
    contact_states: dict[str, str] = {}
    for line in (contacts or "").splitlines():
        match = re.search(
            r"^\s*Contact:\s*(\d+)/\S+\s+\S+\s+(Avail|Unavail|Unknown)\b",
            line,
            re.I,
        )
        if match:
            extension, state = match.groups()
            if state.lower() == "avail" or extension not in contact_states:
                contact_states[extension] = state.lower()

    busy: set[str] = set()
    for line in (channels or "").splitlines():
        match = re.match(r"\s*PJSIP/(\d+)-", line, re.I)
        if match:
            busy.add(match.group(1))

    result = []
    for subscriber in subscribers:
        extension = str(subscriber.get("extension", ""))
        if not subscriber.get("enabled", True):
            state = "Отключён"
        elif extension in busy:
            state = "Занят"
        elif contacts is None or channels is None:
            state = "Нет данных"
        elif contact_states.get(extension) == "avail":
            state = "Доступен"
        elif contact_states.get(extension) == "unavail":
            state = "Зарегистрирован; проверка SIP не пройдена"
        elif extension in contact_states:
            state = "Зарегистрирован; состояние неизвестно"
        else:
            state = "Не зарегистрирован"
        result.append(
            {
                "extension": extension,
                "name": str(subscriber.get("name", "")),
                "state": state,
            }
        )
    return result


def _virtual_number_statuses(
    virtual_numbers: dict[str, dict[str, Any]],
    registrations: str | None,
    contacts: str | None,
    channels: str | None,
) -> dict[str, dict[str, str]]:
    registration_states: dict[str, str] = {}
    contact_states: dict[str, str] = {}
    busy: set[str] = set()

    for name in ("virtual1", "virtual2"):
        pattern = re.compile(
            rf"^\s*{re.escape(name)}-registration/\S+.*?\b"
            r"(Registered|Unregistered|Rejected|Retrying|Stopped|Stopping)\b",
            re.I,
        )
        for line in (registrations or "").splitlines():
            match = pattern.search(line)
            if match:
                registration_states[name] = match.group(1).lower()
                break

    for line in (contacts or "").splitlines():
        match = re.search(
            r"^\s*Contact:\s*([^/\s]+)/\S+\s+\S+\s+(Avail|Unavail|Unknown)\b",
            line,
            re.I,
        )
        if match and match.group(1) in {"virtual1", "virtual2"}:
            name, state = match.groups()
            contact_states[name] = state.lower()

    for line in (channels or "").splitlines():
        for name in ("virtual1", "virtual2"):
            if re.match(rf"\s*PJSIP/(?:[^/!@]+@)?{name}-", line, re.I):
                busy.add(name)

    result: dict[str, dict[str, str]] = {}
    for name in ("virtual1", "virtual2"):
        line = virtual_numbers.get(name, {})
        enabled = bool(line.get("enabled"))
        if not enabled:
            registration = "Отключена"
            call_state = "Отключена"
        else:
            registration_state = registration_states.get(name)
            if line.get("connection") == "ip_auth":
                registration = "IP-аутентификация"
            elif registrations is None:
                registration = "Нет данных"
            elif registration_state == "registered":
                registration = "Зарегистрирована"
            elif registration_state is None:
                registration = "Не зарегистрирована"
            else:
                registration = {
                    "unregistered": "Не зарегистрирована",
                    "rejected": "Ошибка регистрации",
                    "retrying": "Повтор регистрации",
                    "stopped": "Остановлена",
                    "stopping": "Останавливается",
                }[registration_state]

            if name in busy:
                call_state = "Занята"
            elif contacts is None:
                call_state = "Нет данных"
            elif contact_states.get(name) == "avail":
                call_state = "Свободна"
            elif contact_states.get(name) == "unavail":
                call_state = "Недоступна"
            elif contact_states.get(name) == "unknown":
                call_state = "Нет данных"
            else:
                call_state = "Недоступна"
        result[name] = {
            "enabled": "Включена" if enabled else "Выключена",
            "registration": registration,
            "call_state": call_state,
            "number": str(line.get("number") or "не задан"),
        }
    return result


def _watchdog_rows(watchdog: dict[str, Any]) -> list[dict[str, str]]:
    if not watchdog.get("available"):
        return [{"name": "Watchdog", "status": "Отказ"}]

    health = watchdog.get("health_checks")
    if not isinstance(health, dict):
        health = {}
    recovery = watchdog.get("recovery")
    if not isinstance(recovery, dict):
        recovery = {}

    def status_for(checks: list[Any], target: str) -> str:
        action = recovery.get("action")
        if isinstance(action, (list, tuple)) and action:
            if action[0] == "restart_asterisk" and target == "asterisk":
                return "Восстановление"
            if len(action) > 1 and action[1] == target:
                return "Восстановление"
        states = [
            item.get("status", "unknown") if isinstance(item, dict) else "unknown"
            for item in checks
        ]
        if states and all(state == "skipped" for state in states):
            return "Отключён"
        if states and all(state == "ok" for state in states):
            return "ОК"
        if "error" in states:
            return "Тревога"
        return "Нет данных"

    definitions = (
        ("Asterisk", "asterisk", ("asterisk",)),
        ("Каналы Asterisk", "channels", ("channels",)),
        ("SIP и драйвер", "services", ("pjsip", "chan_pjsip", "chan_quectel")),
        ("SIP TLS", "tls", ("tls",)),
        ("Память и /run", "resources", ("resources",)),
        ("Модем 1", "modem1", ("modems", "modem1")),
        ("Модем 2", "modem2", ("modems", "modem2")),
    )
    rows = [{
        "name": "Watchdog",
        "status": (
            "Тревога"
            if (watchdog.get("power_state_error") or recovery.get("degraded")
                or recovery.get("feeding") is False)
            else "ОК"
            if watchdog.get("last_feed")
            else "Нет данных"
        ),
    }]
    for name, target, keys in definitions:
        checks: list[Any] = []
        if keys[0] == "modems":
            modems = health.get("modems", {})
            checks = [modems.get(keys[1])] if isinstance(modems, dict) else []
        elif target == "services":
            checks = [health.get(key) for key in keys]
        else:
            checks = [health.get(keys[0])]
        rows.append({"name": name, "status": status_for(checks, target)})
    return rows


class GatewayError(RuntimeError):
    """Ошибка локальной операции шлюза."""


def cdr_summary(row: list[str]) -> dict[str, str]:
    if len(row) < 15:
        LOG.warning("Некорректная запись CDR: полей %d, ожидалось не менее 15", len(row))
        return {key: "нет данных" for key in ("time", "caller", "interface", "callee", "result", "duration")}
    source, destination, context = row[1:4]
    channel, destination_channel, last_data = row[5], row[6], row[8]
    modem = re.search(r"(?:Quectel/|gsmgw-in-)(modem[12])", " ".join((channel, destination_channel, last_data, context)), re.I)
    virtual = re.search(
        r"(?:gsmgw-in-|PJSIP/(?:[^/@,\s&]+@)?)(virtual[12])(?=[-/, &]|$)",
        " ".join((context, channel, destination_channel, last_data)),
        re.I,
    )
    internal = (
        context.startswith("gsmgw-user-")
        and channel.startswith("PJSIP/")
        and re.search(r"(?:^|&)PJSIP/", destination_channel or last_data, re.I)
    )
    if context.startswith("gsmgw-in-"):
        called = re.findall(r"PJSIP/(\d+)", destination_channel or last_data)
        callee = ", ".join(dict.fromkeys(called)) or "нет данных"
        caller = source or "неизвестен"
    else:
        subscriber = re.search(r"PJSIP/(\d+)", channel)
        caller = (subscriber.group(1) if virtual and subscriber else source) or (
            subscriber.group(1) if subscriber else "неизвестен"
        )
        callee = destination or "неизвестен"
        if virtual and destination in ("", "s"):
            target = re.search(r"PJSIP/([^/@,\s&]+)@virtual[12](?=[, &]|$)", last_data, re.I)
            callee = target.group(1) if target else "неизвестен"
    results = {
        "ANSWERED": "Состоялся",
        "NO ANSWER": "Нет ответа",
        "BUSY": "Занято",
        "FAILED": "Ошибка",
        "CONGESTION": "Недоступен",
    }
    return {
        "time": row[9] or "нет данных",
        "caller": caller,
        "interface": (
            f"Модем {modem.group(1)[-1]}" if modem
            else f"Виртуальный {virtual.group(1)[-1]}" if virtual
            else "Внутренний" if internal else "не определён"
        ),
        "callee": callee,
        "result": results.get(row[14].upper(), row[14] or "нет данных"),
        "duration": f"{row[13]} с" if row[13].isdigit() else "нет данных",
    }


def route_label(name: str, net_dir: Path = Path("/sys/class/net")) -> str:
    interface = net_dir / name
    if (interface / "wireless").exists() or (interface / "phy80211").exists():
        return "Wifi"
    if (interface / "device").exists() and (interface / "type").exists():
        try:
            kind = (interface / "type").read_text(encoding="ascii").strip()
        except OSError:
            kind = ""
        if kind == "1":
            suffix = re.search(r"(\d+)$", name)
            return f"Ethernet {suffix.group(1) if suffix else '0'}"
    return name


def _network_interface_addresses(
    name: str,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> str:
    try:
        result = runner(
            ["ip", "-o", "addr", "show", "dev", name],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Не удалось получить IP-адрес интерфейса %s: %s", name, exc)
        return "недоступно"
    if result.returncode:
        LOG.warning(
            "Не удалось получить IP-адрес интерфейса %s: %s",
            name,
            result.stderr.strip() or "команда завершилась с ошибкой",
        )
        return "недоступно"
    addresses = []
    for line in result.stdout.splitlines():
        if " scope global " not in line:
            continue
        match = re.search(r"\sinet6?\s+([^\s/]+)", line)
        if match:
            addresses.append(match.group(1))
    return ", ".join(addresses) if addresses else "нет адреса"


def _interface_enabled(interface: Path) -> bool | None:
    try:
        flags = int((interface / "flags").read_text(encoding="ascii").strip(), 16)
    except (OSError, ValueError):
        return None
    return bool(flags & 1)


def _wifi_status(
    interface: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, Any]:
    name = interface.name
    enabled = _interface_enabled(interface)
    ssid = "не подключено"
    signal_level = None
    try:
        result = runner(
            ["iw", "dev", name, "link"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Не удалось получить состояние Wi-Fi %s: %s", name, exc)
        ssid = "недоступно"
    else:
        if result.returncode:
            LOG.warning(
                "Не удалось получить состояние Wi-Fi %s: %s",
                name,
                result.stderr.strip() or "команда завершилась с ошибкой",
            )
            ssid = "недоступно"
        else:
            match = re.search(r"^\s*SSID:\s*(.*?)\s*$", result.stdout, re.M)
            if match:
                ssid = match.group(1) or "нет данных"
            signal = re.search(r"^\s*signal:\s*(-?\d+)\s+dBm\s*$", result.stdout, re.M)
            if signal:
                rssi = int(signal.group(1))
                signal_level = min(5, max(1, (rssi + 113) * 5 // 63 + 1))
    return {
        "enabled": enabled,
        "state": "Включено" if enabled is True else (
            "Выключено" if enabled is False else "нет данных"
        ),
        "signal_level": signal_level,
        "ssid": ssid,
        "ip": _network_interface_addresses(name, runner),
    }


def _ethernet_status(
    interface: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> dict[str, str]:
    if interface is None:
        return {"link": "нет адаптера", "ip": "нет данных"}
    try:
        carrier = (interface / "carrier").read_text(encoding="ascii").strip()
    except OSError:
        link = "нет данных"
    else:
        link = "Подключено" if carrier == "1" else (
            "Отключено" if carrier == "0" else "нет данных"
        )
    return {
        "link": link,
        "ip": _network_interface_addresses(interface.name, runner),
    }


def _network_status(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    net_dir: Path | None = None,
) -> dict[str, Any]:
    if net_dir is None:
        net_dir = NETWORK_CLASS_DIR
    try:
        interfaces = sorted(net_dir.iterdir(), key=lambda item: item.name)
    except OSError as exc:
        LOG.warning("Не удалось определить сетевые интерфейсы: %s", exc)
        return {
            "wifi": {
                "enabled": None,
                "state": "недоступно",
                "signal_level": None,
                "ssid": "недоступно",
                "ip": "недоступно",
            },
            "ethernet": {"link": "недоступно", "ip": "недоступно"},
        }

    try:
        wireless_result = runner(
            ["iw", "dev"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("Не удалось определить Wi-Fi-интерфейсы: %s", exc)
        wireless_names = None
    else:
        if wireless_result.returncode:
            LOG.warning(
                "Не удалось определить Wi-Fi-интерфейсы: %s",
                wireless_result.stderr.strip() or "команда завершилась с ошибкой",
            )
            wireless_names = None
        else:
            wireless_names = wireless_interfaces(wireless_result.stdout)
    wireless = (
        next(
            (
                net_dir / name
                for name in wireless_names
                if (net_dir / name).exists()
            ),
            None,
        )
        if wireless_names is not None
        else None
    )
    ethernet = None
    for interface in interfaces:
        if not (interface / "device").exists() or not (interface / "type").exists():
            continue
        if (
            (interface / "wireless").exists()
            or (interface / "phy80211").exists()
            or (wireless_names is not None and interface.name in wireless_names)
        ):
            continue
        try:
            is_ethernet = (interface / "type").read_text(encoding="ascii").strip() == "1"
        except OSError:
            continue
        if is_ethernet:
            ethernet = interface
            break
    if wireless_names is None:
        wifi_status = {
            "enabled": None,
            "state": "недоступно",
            "signal_level": None,
            "ssid": "недоступно",
            "ip": "недоступно",
        }
    elif wireless is None:
        wifi_status = {
            "enabled": False,
            "state": "Выключено",
            "signal_level": None,
            "ssid": "адаптер не найден",
            "ip": "нет данных",
        }
    else:
        wifi_status = _wifi_status(wireless, runner)
    return {
        "wifi": wifi_status,
        "ethernet": _ethernet_status(ethernet, runner),
    }


class Gateway:
    def __init__(
        self,
        config_path: Path,
        secrets_dir: Path,
        runtime_dir: Path,
        asterisk_conf: Path,
        *,
        watchdog_socket: Path,
        cdr_dir: Path,
        logs_dir: Path,
        hardware_path: Path,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.config_path = config_path
        self.secrets_dir = secrets_dir
        self.runtime_dir = runtime_dir
        self.asterisk_conf = asterisk_conf
        self.watchdog_socket = watchdog_socket
        self.cdr_dir = cdr_dir
        self.logs_dir = logs_dir
        self.hardware_path = hardware_path
        self.runner = runner
        self._save_lock = threading.RLock()

    @property
    def passwords_path(self) -> Path:
        return self.secrets_dir / "sip-passwords.yaml"

    @property
    def trunk_passwords_path(self) -> Path:
        return self.secrets_dir / "trunk-passwords.yaml"

    @property
    def wifi_password_path(self) -> Path:
        return self.secrets_dir / "wifi.psk"

    def load_config(self) -> dict[str, Any]:
        try:
            with self.config_path.open(encoding="utf-8") as stream:
                config = yaml.safe_load(stream)
        except (OSError, yaml.YAMLError) as exc:
            raise GatewayError(f"Не удалось прочитать конфигурацию: {exc}") from exc
        if not isinstance(config, dict):
            raise GatewayError("Файл конфигурации должен содержать YAML-объект.")
        validate_config(config)
        return config

    def load_passwords(self) -> dict[str, str]:
        try:
            with self.passwords_path.open(encoding="utf-8") as stream:
                passwords = yaml.safe_load(stream) or {}
        except FileNotFoundError:
            return {}
        except (OSError, yaml.YAMLError) as exc:
            raise GatewayError(f"Не удалось прочитать пароли SIP: {exc}") from exc
        if not isinstance(passwords, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in passwords.items()
        ):
            raise GatewayError("Некорректный файл паролей SIP.")
        return passwords

    def load_trunk_passwords(self) -> dict[str, str]:
        try:
            with self.trunk_passwords_path.open(encoding="utf-8") as stream:
                passwords = yaml.safe_load(stream) or {}
        except FileNotFoundError:
            return {}
        except (OSError, yaml.YAMLError) as exc:
            raise GatewayError(f"Не удалось прочитать пароли SIP-транков: {exc}") from exc
        if not isinstance(passwords, dict) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in passwords.items()
        ):
            raise GatewayError("Некорректный файл паролей SIP-транков.")
        return passwords

    def asterisk_cli(self, command: str) -> subprocess.CompletedProcess[str]:
        try:
            return self.runner(
                [
                    "/usr/sbin/asterisk",
                    "-C",
                    str(self.asterisk_conf),
                    "-rx",
                    command,
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GatewayError(f"Не удалось выполнить команду Asterisk: {exc}") from exc

    @staticmethod
    def _require_cli_success(result: subprocess.CompletedProcess[str], command: str) -> str:
        output = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
        failures = ("No such command", "Unable to", "Failed", "ERROR", "not loaded")
        if result.returncode or any(marker.lower() in output.lower() for marker in failures):
            raise GatewayError(f"Asterisk отклонил «{command}»: {output or 'нет ответа'}")
        return output

    def is_asterisk_running(self) -> bool:
        result = self.asterisk_cli("core show uptime")
        if result.returncode == 0:
            return True
        output = "\n".join((result.stdout, result.stderr)).lower()
        if "unable to connect" in output or "connection refused" in output:
            return False
        raise GatewayError(
            "Не удалось определить состояние Asterisk: "
            + (output.strip() or "команда завершилась с ошибкой")
        )

    def restart_asterisk(self, tls_port: int) -> None:
        self.security_control({"action": "restart-asterisk"})
        deadline = time.monotonic() + 30
        last_error = "нет ответа"
        while time.monotonic() < deadline:
            try:
                result = self.asterisk_cli("pjsip show transport transport-tls")
                output = self._require_cli_success(result, "pjsip show transport transport-tls")
                if re.search(
                    rf"^\s*Transport:\s+transport-tls\s+tls\s+\d+\s+\d+\s+0\.0\.0\.0:{tls_port}\s*$",
                    output,
                    re.I | re.M,
                ):
                    return
                last_error = "TLS-транспорт не слушает ожидаемый порт"
            except GatewayError as exc:
                last_error = str(exc)
            time.sleep(1)
        raise GatewayError(f"Asterisk не запустился с TLS-портом {tls_port}: {last_error}")

    def save_config(
        self,
        config: dict[str, Any],
        passwords: dict[str, str],
        trunk_passwords: dict[str, str] | None = None,
    ) -> None:
        with self._save_lock:
            if trunk_passwords is None:
                trunk_passwords = self.load_trunk_passwords()
            self._save_config(config, passwords, trunk_passwords)

    def save_network_settings(
        self,
        config: dict[str, Any],
        *,
        password: str | None,
        forget_password: bool = False,
    ) -> None:
        validate_config(config)
        with self._save_lock:
            network = config["system"]["network"]
            if forget_password and network["wifi_enabled"]:
                raise GatewayError(
                    "Сначала выключите Wi-Fi, затем удаляйте сохранённый пароль."
                )
            if forget_password and password is not None:
                raise GatewayError(
                    "Не вводите новый пароль и запрос удаления пароля одновременно."
                )
            old_config = self._read_optional(self.config_path)
            old_password = self._read_optional(self.wifi_password_path)
            effective_password = (
                password.encode("utf-8") if password is not None else old_password
            )
            if forget_password:
                effective_password = None
            if effective_password is not None:
                try:
                    validate_wifi_password(effective_password.decode("utf-8"))
                except (UnicodeDecodeError, ValueError) as exc:
                    raise GatewayError(str(exc)) from exc
            if network["wifi_enabled"] and effective_password is None:
                raise GatewayError("Для включения Wi-Fi укажите пароль сети.")
            config_written = False
            password_written = False
            password_removed = False
            try:
                self.secrets_dir.mkdir(parents=True, exist_ok=True)
                if forget_password:
                    self.wifi_password_path.unlink(missing_ok=True)
                    password_removed = old_password is not None
                elif password is not None:
                    self._atomic_write(
                        self.wifi_password_path,
                        password.encode("utf-8"),
                        0o600,
                    )
                    password_written = True

                if old_config is not None:
                    backup = self.config_path.with_name(
                        f"config.yaml.{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.bak"
                    )
                    self._atomic_write(backup, old_config, 0o600)
                serialized = yaml.safe_dump(
                    config, allow_unicode=True, sort_keys=False
                ).encode("utf-8")
                self._atomic_write(self.config_path, serialized, 0o640)
                config_written = True
                self.request_network_apply()
                self._prune_backups()
            except (OSError, yaml.YAMLError) as exc:
                try:
                    if config_written:
                        self._restore_optional(self.config_path, old_config)
                    if password_written or password_removed:
                        self._restore_optional(self.wifi_password_path, old_password)
                except OSError as rollback_exc:
                    raise GatewayError(
                        f"Не удалось сохранить Wi-Fi-настройки: {exc}; "
                        f"ошибка отката: {rollback_exc}"
                    ) from exc
                raise GatewayError(f"Не удалось сохранить Wi-Fi-настройки: {exc}") from exc

    def save_system_settings(self, config: dict[str, Any]) -> None:
        validate_config(config)
        system = config["system"]
        if "timezone" not in system:
            raise GatewayError("Укажите часовой пояс.")
        with self._save_lock:
            old_config_data = self._read_optional(self.config_path)
            old_config = (
                yaml.safe_load(old_config_data)
                if old_config_data is not None
                else None
            )
            old_system = old_config.get("system") if isinstance(old_config, dict) else None
            config_written = False
            applied: dict[str, Any] | None = None
            try:
                if old_config_data is not None:
                    backup = self.config_path.with_name(
                        f"config.yaml.{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.bak"
                    )
                    self._atomic_write(backup, old_config_data, 0o600)
                self._atomic_write(
                    self.config_path,
                    yaml.safe_dump(
                        config, allow_unicode=True, sort_keys=False
                    ).encode("utf-8"),
                    0o640,
                )
                config_written = True
                applied = self.security_control(
                    {
                        "action": "system-settings",
                        "hostname": system["hostname"],
                        "timezone": system["timezone"],
                    }
                )
                self.request_network_apply()
                self._prune_backups()
            except (OSError, GatewayError, yaml.YAMLError) as exc:
                rollback_errors = []
                if applied is not None:
                    old_timezone = applied.get("timezone")
                    old_hostname = applied.get("hostname")
                    if (
                        not isinstance(old_hostname, str)
                        or not isinstance(old_timezone, str)
                    ) and isinstance(old_system, dict):
                        old_timezone = old_system.get("timezone")
                        old_hostname = old_system.get("hostname")
                    if isinstance(old_hostname, str) and isinstance(old_timezone, str):
                        try:
                            self.security_control(
                                {
                                    "action": "system-settings",
                                    "hostname": old_hostname,
                                    "timezone": old_timezone,
                                }
                            )
                        except GatewayError as rollback_exc:
                            rollback_errors.append(str(rollback_exc))
                if config_written:
                    try:
                        self._restore_optional(self.config_path, old_config_data)
                    except OSError as rollback_exc:
                        rollback_errors.append(str(rollback_exc))
                message = f"Не удалось применить системные настройки: {exc}"
                if rollback_errors:
                    message += "; ошибки отката: " + "; ".join(rollback_errors)
                raise GatewayError(message) from exc

    def request_network_apply(self) -> None:
        request_path = self.runtime_dir / "network-apply.request"
        request_path.parent.mkdir(parents=True, exist_ok=True)
        with request_path.open("w", encoding="ascii") as stream:
            stream.write(f"{time.time_ns()}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(request_path, 0o660)

    def network_state(self) -> dict[str, Any]:
        try:
            state = json.loads(
                (self.runtime_dir / "network-state.json").read_text(
                    encoding="utf-8"
                )
            )
        except (OSError, json.JSONDecodeError):
            state = {}
        if not isinstance(state, dict):
            state = {}

        routes: set[str] = set()
        for family in ("-4", "-6"):
            try:
                result = self.runner(
                    ["ip", family, "route", "show", "default"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if result.returncode:
                continue
            for line in result.stdout.splitlines():
                parts = line.split()
                if "dev" in parts:
                    index = parts.index("dev")
                    if index + 1 < len(parts):
                        routes.add(parts[index + 1])
        return {"apply": state, "default_routes": [route_label(name) for name in sorted(routes)]}

    def security_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not hasattr(socket, "AF_UNIX"):
            raise GatewayError("Локальные Unix-сокеты недоступны на этой системе.")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(120)
                connection.connect("/run/gsmgw-security-control.sock")
                connection.sendall(json.dumps(payload).encode("utf-8") + b"\n")
                with connection.makefile("rb") as stream:
                    raw = stream.readline(16385)
            if len(raw) > 16384 or not raw.endswith(b"\n"):
                raise GatewayError("Некорректный ответ службы безопасности.")
            response = json.loads(raw)
            if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
                raise GatewayError("Некорректный ответ службы безопасности.")
            if not response["ok"]:
                raise GatewayError(str(response.get("error", "Ошибка службы безопасности.")))
            data = response.get("data")
            if not isinstance(data, dict):
                raise GatewayError("Некорректные данные службы безопасности.")
            return data
        except (OSError, ValueError) as exc:
            raise GatewayError(f"Служба безопасности недоступна: {exc}") from exc

    def _save_config(
        self,
        config: dict[str, Any],
        passwords: dict[str, str],
        trunk_passwords: dict[str, str],
    ) -> None:
        validate_config(config)
        extensions = {item["extension"] for item in config["subscribers"]}
        for extension, password in passwords.items():
            if (
                extension not in extensions
                or not isinstance(password, str)
                or not _SIP_PASSWORD.fullmatch(password)
            ):
                raise ConfigError(f"sip_passwords.{extension}: неверный логин или пароль")
        for line_name, password in trunk_passwords.items():
            if (
                line_name not in {"virtual1", "virtual2"}
                or not isinstance(password, str)
                or not password
                or len(password) > 256
                or any(char in password for char in "\r\n;")
            ):
                raise ConfigError(
                    f"trunk_passwords.{line_name}: недопустимый пароль SIP-транка"
                )
        active = {
            item["extension"]
            for item in config["subscribers"]
            if item["enabled"]
        }
        active_passwords = {key: value for key, value in passwords.items() if key in active}
        generated = generate_asterisk_configs(
            config,
            active_passwords,
            trunk_passwords=trunk_passwords,
            powered=load_power_states(
                self.config_path.parent / "modem-power.json", self.hardware_path
            ),
        )
        self.secrets_dir.mkdir(parents=True, exist_ok=True)
        asterisk_dir = self.asterisk_conf.parent
        asterisk_dir.mkdir(parents=True, exist_ok=True)
        old_config = self._read_optional(self.config_path)
        old_passwords = self._read_optional(self.passwords_path)
        old_trunk_passwords = self._read_optional(self.trunk_passwords_path)
        old_runtime = {
            name: self._read_optional(asterisk_dir / name) for name in generated
        }
        running = self.is_asterisk_running()
        old_data = yaml.safe_load(old_config) if old_config is not None else None
        old_sip = old_data.get("sip") if isinstance(old_data, dict) else None
        old_port = old_sip.get("tls_port") if isinstance(old_sip, dict) else None
        if running and type(old_port) is not int:
            raise GatewayError("Не удалось определить прежний TLS-порт для отката.")
        restart_needed = running and old_port != config["sip"]["tls_port"]
        restart_attempted = False
        config_written = False
        passwords_written = False
        trunk_passwords_written = False

        try:
            for name, contents in generated.items():
                self._atomic_write(
                    asterisk_dir / name, contents.encode("utf-8"), 0o640
                )
            if running and not restart_needed:
                for command in (
                    "module reload res_pjsip.so",
                    "dialplan reload",
                    "module reload chan_quectel.so",
                ):
                    self._require_cli_success(self.asterisk_cli(command), command)
            if old_config is not None:
                backup = self.config_path.with_name(
                    f"config.yaml.{datetime.now().strftime('%Y%m%dT%H%M%S%f')}.bak"
                )
                self._atomic_write(backup, old_config, 0o600)
            serialized_config = yaml.safe_dump(
                config, allow_unicode=True, sort_keys=False
            ).encode("utf-8")
            serialized_passwords = yaml.safe_dump(
                passwords, allow_unicode=True, sort_keys=True
            ).encode("utf-8")
            serialized_trunk_passwords = yaml.safe_dump(
                trunk_passwords, allow_unicode=True, sort_keys=True
            ).encode("utf-8")
            self._atomic_write(self.config_path, serialized_config, 0o640)
            config_written = True
            self._atomic_write(self.passwords_path, serialized_passwords, 0o600)
            passwords_written = True
            self._atomic_write(
                self.trunk_passwords_path, serialized_trunk_passwords, 0o600
            )
            trunk_passwords_written = True
            if restart_needed:
                restart_attempted = True
                self.restart_asterisk(config["sip"]["tls_port"])
            self._prune_backups()
        except (OSError, GatewayError, yaml.YAMLError, ConfigError) as exc:
            rollback_errors = []
            try:
                self._restore_files(old_runtime, asterisk_dir)
            except OSError as rollback_exc:
                rollback_errors.append(f"runtime: {rollback_exc}")
            if config_written:
                try:
                    self._restore_optional(self.config_path, old_config)
                except OSError as rollback_exc:
                    rollback_errors.append(f"config.yaml: {rollback_exc}")
            if passwords_written:
                try:
                    self._restore_optional(self.passwords_path, old_passwords)
                except OSError as rollback_exc:
                    rollback_errors.append(f"пароли SIP: {rollback_exc}")
            if trunk_passwords_written:
                try:
                    self._restore_optional(
                        self.trunk_passwords_path, old_trunk_passwords
                    )
                except OSError as rollback_exc:
                    rollback_errors.append(f"пароли SIP-транков: {rollback_exc}")
            if restart_attempted and old_port is not None:
                try:
                    self.restart_asterisk(old_port)
                except GatewayError as rollback_exc:
                    rollback_errors.append(f"перезапуск Asterisk: {rollback_exc}")
            elif running:
                for command in (
                    "module reload res_pjsip.so",
                    "dialplan reload",
                    "module reload chan_quectel.so",
                ):
                    try:
                        self._require_cli_success(self.asterisk_cli(command), command)
                    except GatewayError as rollback_exc:
                        rollback_errors.append(f"{command}: {rollback_exc}")
            message = f"Не удалось сохранить конфигурацию: {exc}"
            if rollback_errors:
                message += "; ошибки отката: " + "; ".join(rollback_errors)
            raise GatewayError(message) from exc

    def _prune_backups(self) -> None:
        backups = sorted(
            self.config_path.parent.glob("config.yaml.*.bak"),
            key=lambda path: path.stat().st_mtime,
            reverse=True,
        )
        for backup in backups[5:]:
            backup.unlink()

    @staticmethod
    def _read_optional(path: Path) -> bytes | None:
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    @classmethod
    def _restore_optional(cls, path: Path, contents: bytes | None) -> None:
        if contents is None:
            path.unlink(missing_ok=True)
        else:
            cls._atomic_write(path, contents, 0o600)

    @classmethod
    def _restore_files(cls, old: dict[str, bytes | None], directory: Path) -> None:
        for name, contents in old.items():
            cls._restore_optional(directory / name, contents)

    @staticmethod
    def _atomic_write(path: Path, contents: bytes, mode: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(contents)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
            if os.name == "posix":
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise

    def watchdog_state(self) -> dict[str, Any]:
        try:
            path = self.runtime_dir / "watchdog.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            if time.time() - path.stat().st_mtime > 20:
                return {"available": False}
        except (OSError, json.JSONDecodeError):
            return {"available": False}
        if not isinstance(value, dict):
            return {"available": False}
        return {"available": True, **value}

    def set_modem_power(self, modem: str, action: str) -> None:
        if modem not in {"modem1", "modem2"} or action not in {"on", "off"}:
            raise GatewayError("Неизвестный модем или команда питания.")
        if action == "off":
            self.ensure_idle()
            # Без питания драйвер не должен бесконечно открывать отсутствующий /dev/gsmN-at
            command = f"quectel stop now {modem}"
            self._require_cli_success(self.asterisk_cli(command), command)
        try:
            socket_family = getattr(socket, "AF_UNIX", None)
            if socket_family is None:
                raise GatewayError("Локальные Unix-сокеты недоступны на этой системе.")
            with socket.socket(socket_family, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(self.watchdog_socket))
                client.sendall(f"{modem} {action}\n".encode("ascii"))
                response = client.recv(1024).decode("utf-8", errors="replace").strip()
        except (OSError, GatewayError) as exc:
            self._restore_driver(modem, action)
            if isinstance(exc, GatewayError):
                raise
            raise GatewayError(f"Сокет управления watchdog недоступен: {exc}") from exc
        if response != "ok":
            self._restore_driver(modem, action)
            raise GatewayError(f"Watchdog не выполнил команду: {response or 'нет ответа'}")
        if action == "on" and self.load_config()["modems"][modem]["enabled"]:
            command = f"quectel start {modem}"
            self._require_cli_success(self.asterisk_cli(command), command)

    def _restore_driver(self, modem: str, action: str) -> None:
        """Вернуть драйвер, если выключение питания не состоялось."""
        if action != "off":
            return
        try:
            self.asterisk_cli(f"quectel start {modem}")
        except GatewayError:
            pass

    def ensure_idle(self) -> None:
        command = "core show channels count"
        result = self.asterisk_cli(command)
        output = self._require_cli_success(result, command)
        match = re.search(r"(\d+)\s+active\s+channel", output, re.IGNORECASE)
        if match is None:
            raise GatewayError("Не удалось проверить активные вызовы; операция отменена.")
        if int(match.group(1)):
            raise GatewayError("Операция доступна только при отсутствии активных вызовов.")

    def modem_command(self, modem: str, command: str) -> str:
        if modem not in {"modem1", "modem2"}:
            raise GatewayError("Неизвестный модем.")
        if (
            not command
            or len(command) > 160
            or not command.isascii()
            or any(ord(char) < 32 or ord(char) == 127 or char == ";" for char in command)
        ):
            raise GatewayError("Команда AT содержит недопустимые символы или слишком длинная.")
        escaped = command.replace("\\", "\\\\").replace('"', '\\"').replace(" ", "\\ ")
        result = self.asterisk_cli(f"quectel cmd {modem} {escaped}")
        output = self._require_cli_success(result, f"quectel cmd {modem}")
        if "AT command queued" not in output:
            raise GatewayError(f"Не удалось поставить AT-команду в очередь для {modem}.")
        return output

    def status(self, config: dict[str, Any] | None = None) -> dict[str, Any]:
        if config is None:
            config = self.load_config()
        watchdog = self.watchdog_state()
        powered_states = watchdog.get("modems", {})
        if not isinstance(powered_states, dict):
            powered_states = {}
        modem_output: dict[str, dict[str, Any]] = {}
        modem_raw: dict[str, str] = {}
        for modem in ("modem1", "modem2"):
            try:
                result = self.asterisk_cli(f"quectel show device state {modem}")
                output = (
                    result.stdout.strip()
                    if result.returncode == 0
                    else result.stderr.strip() or "Нет ответа драйвера"
                )
            except GatewayError as exc:
                output = str(exc)
            modem_raw[modem] = output
            powered = powered_states.get(modem)
            modem_output[modem] = _modem_summary(
                output, powered if isinstance(powered, bool) else None
            )
        cli_status: dict[str, str] = {}
        cli_results: dict[str, str | None] = {}
        for key, command in (
            ("channels", "core show channels count"),
            ("registrations", "pjsip show contacts"),
            ("outbound_registrations", "pjsip show registrations"),
            ("channel_list", "core show channels concise"),
            ("uptime", "core show uptime seconds"),
        ):
            try:
                result = self.asterisk_cli(command)
                cli_results[key] = self._require_cli_success(result, command)
            except GatewayError as exc:
                cli_results[key] = None
                cli_status[key] = str(exc)
            else:
                cli_status[key] = cli_results[key] or ""
                if key == "uptime":
                    cli_status[key] = _format_asterisk_uptime(cli_status[key])
        asterisk_metrics, asterisk_errors = _asterisk_metrics(cli_results, cli_status)
        contacts = cli_results.get("registrations")
        if contacts is not None and not re.search(
            r"(?:^\s*Contact:|Objects found:|No objects found)", contacts, re.I | re.M
        ):
            contacts = None
        subscribers = _subscriber_statuses(
            config.get("subscribers", []),
            contacts,
            cli_results.get("channel_list"),
        )
        virtual_numbers = _virtual_number_statuses(
            config.get("virtual_numbers", {}),
            cli_results.get("outbound_registrations"),
            contacts,
            cli_results.get("channel_list"),
        )
        system = system_metrics()
        system["last_flush"] = _last_full_flush(self.cdr_dir.parent / "logs" / "last-full-flush")
        return {
            "modems": modem_output,
            "virtual_numbers": virtual_numbers,
            "network": _network_status(self.runner),
            "modem_raw": modem_raw,
            "subscribers": subscribers,
            "asterisk": cli_status,
            "asterisk_metrics": asterisk_metrics,
            "asterisk_errors": asterisk_errors,
            "watchdog": watchdog,
            "watchdog_rows": _watchdog_rows(watchdog),
            "system": system,
        }

    def cdr_rows(self) -> Iterator[list[str]]:
        paths = list(self.cdr_dir.glob("*.csv"))
        paths.extend(self.cdr_dir.glob("*.csv.gz"))
        paths.sort()
        runtime_cdr = self.runtime_dir / "cdr-csv" / "Master.csv"
        if runtime_cdr.exists():
            paths.append(runtime_cdr)
        for path in paths:
            try:
                opener = gzip.open if path.suffix == ".gz" else open
                with opener(path, "rt", encoding="utf-8", errors="replace", newline="") as stream:
                    yield from csv.reader(stream)
            except (OSError, gzip.BadGzipFile):
                LOG.warning("Не удалось прочитать CDR-файл %s", path, exc_info=True)
                continue

    def recent_logs(self) -> dict[str, str]:
        result = {}
        for name, unit in (
            ("asterisk.log", "asterisk.service"),
            ("gsmgw-watchdog.log", "gsmgw-watchdog.service"),
            ("gsmgw-web.log", "gsmgw-web.service"),
            ("fail2ban.log", "fail2ban.service"),
        ):
            try:
                output = self.runner(
                    ["journalctl", "--boot", "--no-pager", "--reverse", "-n", "80", "-u", unit],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                if output.returncode:
                    result[name] = output.stderr.strip() or "Не удалось прочитать журнал."
                else:
                    result[name] = output.stdout or "Записи пока отсутствуют."
            except (OSError, subprocess.TimeoutExpired) as exc:
                result[name] = f"Не удалось прочитать журнал: {exc}"
        return result


def cpu_load() -> str:
    def sample() -> tuple[int, int]:
        fields = Path("/proc/stat").read_text(encoding="ascii").splitlines()[0].split()
        if fields[0] != "cpu" or len(fields) < 5:
            raise ValueError("Неверный формат /proc/stat")
        counters = [int(value) for value in fields[1:9]]
        idle = counters[3] + (counters[4] if len(counters) > 4 else 0)
        return sum(counters), idle

    try:
        total_before, idle_before = sample()
        time.sleep(0.2)
        total_after, idle_after = sample()
        total = total_after - total_before
        idle = idle_after - idle_before
        if total <= 0 or idle < 0 or idle > total:
            raise ValueError("Некорректные счётчики CPU")
        return f"{100 * (total - idle) / total:.1f} %"
    except (OSError, ValueError, IndexError) as exc:
        LOG.warning("Не удалось определить загрузку CPU: %s", exc)
        return "недоступно"


def system_metrics() -> dict[str, str]:
    try:
        uptime_seconds = float(Path("/proc/uptime").read_text().split()[0])
        if uptime_seconds < 0:
            raise ValueError("Отрицательное время работы")
        days, remainder = divmod(int(uptime_seconds), 86400)
        hours, remainder = divmod(remainder, 3600)
        minutes, seconds = divmod(remainder, 60)
        uptime = f"{days:02d} д. {hours:02d}:{minutes:02d}:{seconds:02d}"
    except (OSError, ValueError, IndexError, OverflowError) as exc:
        LOG.warning("Не удалось определить время работы системы: %s", exc)
        uptime = "недоступно"
    load = cpu_load()
    try:
        meminfo = Path("/proc/meminfo").read_text()
        total = int(re.search(r"MemTotal:\s+(\d+)", meminfo).group(1))  # type: ignore[union-attr]
        available = int(re.search(r"MemAvailable:\s+(\d+)", meminfo).group(1))  # type: ignore[union-attr]
        memory = f"{available // 1024} / {total // 1024} МБ свободно"
    except (OSError, ValueError, AttributeError):
        memory = "недоступно"
    temperatures = []
    for path in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
        try:
            temperatures.append(f"{int(path.read_text().strip()) / 1000:.1f} °C")
        except (OSError, ValueError):
            continue
    return {
        "uptime": uptime,
        "cpu_load": load,
        "memory": memory,
        "temperature": ", ".join(temperatures) if temperatures else "недоступно",
    }
