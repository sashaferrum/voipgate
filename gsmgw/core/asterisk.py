"""Генерация конфигурации Asterisk из основной конфигурации шлюза."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from gsmgw.core.config import ConfigError, validate_config

_TEMPLATE_DIR = Path(__file__).resolve().parents[2] / "templates" / "asterisk"
_MODEMS = ("modem1", "modem2")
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


def generate_asterisk_configs(
    config: dict[str, Any],
    sip_passwords: Mapping[str, str],
    *,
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
