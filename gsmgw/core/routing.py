"""Проверка и нормализация набираемых номеров."""

from __future__ import annotations

import re
from typing import Any


class NumberRoutingError(ValueError):
    """Номер запрещён правилами маршрутизации."""


_RU_NUMBER = re.compile(r"(?:\+7|7|8)[0-9]{10}\Z")
_SHORT_NUMBER = re.compile(r"[0-9]{1,6}\Z")


def normalize_number(number: str, routing: dict[str, Any]) -> str:
    """Проверить номер и привести российский номер к формату +7."""
    if not isinstance(number, str):
        raise NumberRoutingError("номер должен быть строкой")

    short_numbers = routing.get("short_numbers", {})
    if (
        _SHORT_NUMBER.fullmatch(number)
        and number in short_numbers
        and short_numbers[number] is True
    ):
        return number

    if not _RU_NUMBER.fullmatch(number):
        raise NumberRoutingError("допустимы только российские номера и разрешённые короткие")

    normalized = number if number.startswith("+7") else f"+7{number[1:]}"
    if normalized.startswith("+7800"):
        return normalized

    blocked_prefixes = routing.get("blocked_prefixes", [])
    if any(normalized.startswith(prefix) for prefix in blocked_prefixes):
        raise NumberRoutingError("номер заблокирован запрещённым префиксом")

    return normalized
