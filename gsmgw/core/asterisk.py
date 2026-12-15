"""Генерация конфигурации Asterisk из основной конфигурации шлюза."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from gsmgw.core.config import ConfigError, validate_config

_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "asterisk"
_MODEMS = ("modem1", "modem2")
_VIRTUAL_NUMBERS = ("virtual1", "virtual2")
_PASSWORD = re.compile(r"[A-Za-z0-9_-]{20,}\Z")
_ABSOLUTE_CONFIG_PATH = re.compile(r"/[A-Za-z0-9_./-]+\Z")


def _safe_value(value: str, path: str) -> str:
    if any(char in value for char in "\r\n;"):
        raise ConfigError(f"{path}: значение содержит недопустимые символы")
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _safe_config_path(value: str, path: str) -> str:
    if not _ABSOLUTE_CONFIG_PATH.fullmatch(value):
        raise ConfigError(f"{path}: ожидался абсолютный путь без управляющих символов")
    return value


def _enabled_subscribers(config: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [subscriber for subscriber in config["subscribers"] if subscriber["enabled"]]


def _sip_uri_host(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host
    return f"[{host}]" if ":" in host else host


def generate_asterisk_configs(
    config: dict[str, Any],
    sip_passwords: Mapping[str, str],
    *,
    trunk_passwords: Mapping[str, str] | None = None,
    certificate_file: str = "/data/gsmgw/secrets/server.crt",
    private_key_file: str = "/data/gsmgw/secrets/server.key",
    powered: Mapping[str, bool] | None = None,
) -> dict[str, str]:
    """Сформировать PJSIP, dialplan, RTP и chan_quectel конфигурации."""
    validate_config(config)
    certificate_file = _safe_config_path(certificate_file, "certificate_file")
    private_key_file = _safe_config_path(private_key_file, "private_key_file")

    subscribers = _enabled_subscribers(config)
    required_passwords = {subscriber["extension"] for subscriber in subscribers}
    if set(sip_passwords) != required_passwords:
        raise ConfigError(
            "sip_passwords: нужны пароли только для всех включённых абонентов"
        )
    for extension, password in sip_passwords.items():
        if not isinstance(password, str) or not _PASSWORD.fullmatch(password):
            raise ConfigError(
                f"sip_passwords.{extension}: пароль должен содержать не менее "
                "20 символов из латинских букв, цифр, дефиса и подчёркивания"
            )

    trunk_passwords = trunk_passwords or {}
    configured_virtual_numbers = config.get("virtual_numbers", {})
    virtual_numbers: dict[str, dict[str, Any]] = {}
    for name in _VIRTUAL_NUMBERS:
        line = configured_virtual_numbers.get(name)
        if not line:
            continue
        if not line["enabled"]:
            virtual_numbers[name] = {**line, "enabled_subscribers": []}
            continue
        password = trunk_passwords.get(name)
        if line["connection"] == "registration":
            if not isinstance(password, str) or not password:
                raise ConfigError(
                    f"trunk_passwords.{name}: для регистрации нужен пароль провайдера"
                )
            if any(char in password for char in "\r\n;"):
                raise ConfigError(
                    f"trunk_passwords.{name}: пароль содержит недопустимые символы"
                )
        host = _sip_uri_host(line["server"])
        scheme = "sips" if line["transport"] == "tls" else "sip"
        proxy = line["outbound_proxy"]
        if proxy:
            proxy = proxy if proxy.startswith(("sip:", "sips:")) else f"{scheme}:{proxy}"
        virtual_numbers[name] = {
            **line,
            "uri_host": host,
            "scheme": scheme,
            "safe_username": _safe_value(line["username"] or "", f"{name}.username"),
            "safe_auth_username": _safe_value(
                line["auth_username"] or line["username"] or "",
                f"{name}.auth_username",
            ),
            "safe_from_user": _safe_value(
                line["from_user"] or line["number"], f"{name}.from_user"
            ),
            "safe_from_domain": _safe_value(
                _sip_uri_host(line["from_domain"] or line["server"]),
                f"{name}.from_domain",
            ),
            "safe_number": _safe_value(line["number"], f"{name}.number"),
            "safe_outbound_proxy": _safe_value(
                proxy, f"{name}.outbound_proxy"
            ) if proxy else None,
            "safe_password": _safe_value(password or "", f"trunk_passwords.{name}"),
            "safe_source_addresses": ",".join(line["source_addresses"]),
            "enabled_subscribers": [
                extension
                for extension in line["incoming_subscribers"]
                if any(
                    subscriber["extension"] == extension
                    for subscriber in subscribers
                )
            ],
        }

    render_subscribers = []
    for subscriber in subscribers:
        render_subscribers.append(
            {
                **subscriber,
                "safe_name": _safe_value(
                    subscriber["name"],
                    f"subscribers.{subscriber['extension']}.name",
                ),
                "password": sip_passwords[subscriber["extension"]],
            }
        )

    modems = {
        name: {
            **config["modems"][name],
            "data_path": f"/dev/gsm{name[-1]}-at",
            "voice_path": f"/dev/gsm{name[-1]}-voice",
            "start_driver": config["modems"][name]["enabled"]
            and (powered or {}).get(name, True),
            "enabled_subscribers": [
                extension
                for extension in config["modems"][name]["incoming_subscribers"]
                if any(
                    subscriber["extension"] == extension
                    for subscriber in subscribers
                )
            ],
        }
        for name in _MODEMS
    }

    environment = Environment(
        loader=FileSystemLoader(str(_TEMPLATE_DIR)),
        undefined=StrictUndefined,
        autoescape=False,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    context = {
        "sip": config["sip"],
        "subscribers": render_subscribers,
        "modems": modems,
        "modem_names": _MODEMS,
        "virtual_numbers": virtual_numbers,
        "virtual_number_names": _VIRTUAL_NUMBERS,
        "virtual_transport_udp": any(
            line.get("enabled") and line.get("transport") == "udp"
            for line in virtual_numbers.values()
        ),
        "virtual_transport_tcp": any(
            line.get("enabled") and line.get("transport") == "tcp"
            for line in virtual_numbers.values()
        ),
        "routing": config["routing"],
        "incoming_timeout": config["routing"].get("incoming_timeout", 45),
        "certificate_file": certificate_file,
        "private_key_file": private_key_file,
    }
    return {
        filename: environment.get_template(filename).render(**context)
        for filename in (
            "pjsip.conf",
            "extensions.conf",
            "quectel.conf",
            "rtp.conf",
        )
    }
