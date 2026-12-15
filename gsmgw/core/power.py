"""Сохранённое состояние питания модемов (его ведёт демон watchdog)."""

from __future__ import annotations

import json
from pathlib import Path

from gsmgw.core.config import load_hardware

_MODEMS = ("modem1", "modem2")


def load_power_states(path: Path, hardware_path: Path) -> dict[str, bool]:
    """Состояние питания так же, как его определяет watchdog при старте."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(saved, dict) or set(saved) != set(_MODEMS)
                or any(type(saved[name]) is not bool for name in _MODEMS)):
            raise ValueError("некорректное состояние питания")
        return saved
    except FileNotFoundError:
        pass
    except OSError:
        # Не удалось прочитать: драйвер запускается, лишний шум в журнале лучше недоступных модемов
        return dict.fromkeys(_MODEMS, True)
    except (ValueError, UnicodeError):
        return dict.fromkeys(_MODEMS, False)
    try:
        hardware = load_hardware(hardware_path)
    except (OSError, ValueError):
        return dict.fromkeys(_MODEMS, True)
    return {
        name: hardware["modems"][name]["power"]["default_state"] == "on"
        for name in _MODEMS
    }
