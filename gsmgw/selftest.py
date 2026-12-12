"""Неразрушающая проверка работающего шлюза."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gsmgw import health
from gsmgw.core.config import ConfigError, load_config, load_hardware

DATA = Path("/data/gsmgw")
RUNTIME = Path("/run/gsmgw")


def command(*args: str) -> str:
    result = subprocess.run(args, capture_output=True, text=True, timeout=10, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"код возврата {result.returncode}")
    return result.stdout


def watchdog_state(path: Path, now: datetime) -> dict[str, Any]:
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise ValueError("неверный формат состояния watchdog")
    timestamp = datetime.fromisoformat(state["last_feed"])
    if timestamp.tzinfo is None:
        raise ValueError("время кормления без часового пояса")
    age = (now - timestamp).total_seconds()
    if not 0 <= age <= 15:
        raise ValueError(f"последнее кормление {age:.0f} с назад")
    recovery = state.get("recovery")
    if not isinstance(recovery, dict) or recovery.get("feeding") is not True:
        raise ValueError("кормление остановлено или состояние неизвестно")
    if recovery.get("degraded") or recovery.get("automation_blocked") is not False:
        raise ValueError("watchdog в деградированном режиме или автоматика заблокирована")
    if not isinstance(state.get("modems"), dict) or any(
        not isinstance(state["modems"].get(name), bool) for name in ("modem1", "modem2")
    ):
        raise ValueError("состояние питания модемов неизвестно")
    return state


def gpio_check(hardware: dict[str, Any]) -> None:
    chips = command("gpiodetect")
    pins = [hardware["watchdog"]["wdi"]] + [
        hardware["modems"][name]["power"] for name in ("modem1", "modem2")
    ]
    for pin in pins:
        label = pin["chip"]
        matches = re.findall(r"^(gpiochip\d+) \[([^\]]+)\]", chips, re.M)
        matches = [name for name, chip_label in matches if label in (name, chip_label, "/dev/" + name)]
        if len(matches) != 1:
            raise ValueError(f"GPIO-контроллер {label!r} не найден однозначно")
        output = command("gpioinfo", "-c", matches[0], str(pin["line"]))
        if not re.search(r'\boutput\b.*\bconsumer=(?:"gsmgw"|gsmgw)(?:\s|$)', output):
            raise ValueError(f"{label}:{pin['line']}: линия не удерживается демоном")


def registration_ok(value: Any) -> bool:
    return isinstance(value, str) and bool(re.match(r"^Registered(?:,|$)", value, re.I))


def main() -> int:
    if sys.platform != "linux":
        print("Самопроверка доступна только на целевом Linux.", file=sys.stderr)
        return 2
    failures = 0

    def run(name: str, function: Any) -> Any:
        nonlocal failures
        try:
            result = function()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as exc:
            failures += 1
            print(f"ОШИБКА: {name}: {exc}")
            return None
        print(f"OK: {name}")
        return result

    config = run("конфигурация", lambda: load_config(DATA / "config.yaml"))
    hardware = run("аппаратная конфигурация", lambda: load_hardware(DATA / "hardware.yaml"))
    state = run("кормление watchdog", lambda: watchdog_state(
        RUNTIME / "watchdog.json", datetime.now(timezone.utc)
    ))
    for unit in ("gsmgw-watchdog.service", "asterisk.service", "gsmgw-web.service",
                 "gsmgw-firewall.timer", "gsmgw-security-control.socket",
                 "gsmgw-flush.timer", "fail2ban.service"):
        run(unit, lambda unit=unit: command("systemctl", "is-active", "--quiet", unit))
    if hardware is not None:
        run("линии GPIO удерживаются watchdog", lambda: gpio_check(hardware))
    run("UFW включён", lambda: require(
        command("ufw", "status").startswith("Status: active"), "UFW не активен"))
    for jail in ("sshd", "asterisk", "gsmgw-tls"):
        run(f"fail2ban {jail}", lambda jail=jail: command("fail2ban-client", "status", jail))

    if config is not None and hardware is not None and state is not None:
        checks = health.collect(DATA / "config.yaml", hardware, state["modems"], RUNTIME)
        for key in ("asterisk", "channels", "chan_quectel", "pjsip", "chan_pjsip", "tls", "resources"):
            item = checks.get(key, {})
            run(f"проверка {key}", lambda item=item: require(
                item.get("status") == "ok", item.get("error", f"состояние: {item.get('status', 'unknown')}")))
        cards = run("ALSA", lambda: command("aplay", "-l"))
        for number in (1, 2):
            name = f"modem{number}"
            if not config["modems"][name]["enabled"] or not state["modems"][name]:
                print(f"ПРОПУЩЕНО: {name} выключен")
                continue
            item = checks.get("modems", {}).get(name, {})
            run(f"{name}: USB и драйвер", lambda item=item: require(
                item.get("status") == "ok", item.get("error", f"состояние: {item.get('driver_state', 'unknown')}")))
            run(f"{name}: регистрация", lambda item=item: require(
                registration_ok(item.get("registration")), f"регистрация: {item.get('registration', 'unknown')}"))
            for suffix in ("at", "voice", "audio"):
                run(f"{name}: /dev/gsm{number}-{suffix}", lambda number=number, suffix=suffix: require(
                    Path(f"/dev/gsm{number}-{suffix}").exists(), "устройство отсутствует"))
            if cards is not None:
                run(f"{name}: ALSA gsm{number}", lambda number=number: require(
                    bool(re.search(rf"^card \d+: gsm{number}\s", cards, re.M)), "карта не найдена"))

    print("AT-ответы и реальные звонки не проверялись: порты заняты драйвером.")
    print(f"Итог: ошибок {failures}. Аппаратное срабатывание watchdog не проверялось.")
    return 1 if failures else 0


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


if __name__ == "__main__":
    raise SystemExit(main())
