"""Проверки состояния шлюза без управления оборудованием."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from gsmgw.core.config import ConfigError, WATCHDOG_DEFAULTS, load_config
from gsmgw.modem_state import modem_state_is_healthy

ASTERISK_CONFIG = "/run/gsmgw/asterisk/asterisk.conf"
SYS_USB = Path("/sys/bus/usb/devices")
PROC = Path("/proc")
ASTERISK_PID = Path("/run/asterisk/asterisk.pid")

class AsteriskUnavailable(RuntimeError):
    """CLI Asterisk недоступен."""


def _cli(command: str) -> str:
    result = subprocess.run(
        ["/usr/sbin/asterisk", "-C", ASTERISK_CONFIG, "-rx", command],
        capture_output=True, text=True, timeout=5, check=False,
    )
    if "Unable to connect" in result.stderr or "Unable to connect" in result.stdout:
        raise AsteriskUnavailable("Asterisk не отвечает на CLI")
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"Ошибка команды {command}")
    return result.stdout


def _check(function: Any) -> dict[str, Any]:
    try:
        return function()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return {"status": "unknown", "error": str(exc)}


def _module(name: str) -> dict[str, Any]:
    output = _cli(f"module show like {name}")
    running = any(
        line.split() and line.split()[0] == name and "Running" in line.split()
        for line in output.splitlines()
    )
    return {"status": "ok" if running else "error"}


def _tls(port: int) -> dict[str, Any]:
    transports = _cli("pjsip show transports")
    tls = bool(re.search(
        r"^\s*Transport:\s+transport-tls\s+tls\b", transports, re.I | re.M
    ))
    listeners: list[str] = []
    for path in (PROC / "net" / "tcp", PROC / "net" / "tcp6"):
        try:
            lines = path.read_text(encoding="ascii").splitlines()[1:]
        except FileNotFoundError:
            continue
        listeners.extend(lines)
    if not listeners and not (PROC / "net" / "tcp").exists():
        raise RuntimeError("Не удалось прочитать список TCP-сокетов")
    inodes = {
        fields[9] for fields in (line.split() for line in listeners)
        if len(fields) > 9 and fields[3] == "0A"
        and int(fields[1].rsplit(":", 1)[1], 16) == port
    }
    listening = False
    if tls and inodes:
        pid = ASTERISK_PID.read_text(encoding="ascii").strip()
        if not pid.isdecimal() or (PROC / pid / "comm").read_text(encoding="ascii").strip() != "asterisk":
            raise RuntimeError("PID Asterisk не подтверждён")
        for descriptor in (PROC / pid / "fd").iterdir():
            try:
                target = os.readlink(descriptor)
            except FileNotFoundError:
                continue
            match = re.fullmatch(r"socket:\[(\d+)\]", target)
            if match and match.group(1) in inodes:
                listening = True
                break
    return {"status": "ok" if tls and listening else "error",
            "transport": tls, "port_listening": listening}


def _resources(min_memory_mb: int, min_run_mb: int, runtime: Path) -> dict[str, Any]:
    meminfo = (PROC / "meminfo").read_text(encoding="ascii")
    match = re.search(r"^MemAvailable:\s+(\d+)\s+kB", meminfo, re.M)
    if match is None:
        raise RuntimeError("MemAvailable отсутствует в /proc/meminfo")
    fs = os.statvfs(runtime)
    memory = int(match.group(1)) * 1024
    available = fs.f_bavail * fs.f_frsize
    return {
        "status": "ok" if memory >= min_memory_mb * 1048576
        and available >= min_run_mb * 1048576 else "error",
        "memory_available_bytes": memory,
        "runtime_available_bytes": available,
    }


def _modem(name: str, usb_path: str | None, powered: bool, enabled: bool) -> dict[str, Any]:
    if not enabled or not powered:
        return {"status": "skipped", "reason": "disabled" if not enabled else "powered_off"}
    if not usb_path or not re.fullmatch(r"\d+-\d+(?:\.\d+)*", usb_path):
        raise RuntimeError(f"{name}: физический USB-путь не настроен")
    device = SYS_USB / usb_path
    try:
        vendor = (device / "idVendor").read_text(encoding="ascii").strip()
        product = (device / "idProduct").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return {"status": "error", "usb": False}
    if (vendor.lower(), product.lower()) != ("2c7c", "0125"):
        return {"status": "error", "usb": False, "error": "Неожиданное USB-устройство"}
    output = _cli(f"quectel show device state {name}")
    state = re.search(r"^\s*State\s*:\s*(.+?)\s*$", output, re.M)
    registration = re.search(r"^\s*GSM Registration Status\s*:\s*(.+?)\s*$", output, re.M)
    if state is None:
        raise RuntimeError(f"{name}: состояние драйвера не распознано")
    value = state.group(1)
    known_bad = {"not initialized", "not connected", "novoice", "no voice"}
    bad = any(value.lower().startswith(item) for item in known_bad)
    return {
        "status": ("ok" if modem_state_is_healthy(value) else
                   "error" if bad else "unknown"),
        "usb": True,
        "driver_state": value,
        "registration": registration.group(1) if registration else "unknown",
    }


def collect(config_path: Path, hardware: dict[str, Any], states: dict[str, bool],
            runtime: Path) -> dict[str, Any]:
    """Собрать независимые проверки; отсутствие сети не вызывает управление."""
    try:
        config = load_config(config_path)
    except ConfigError as exc:
        return {"status": "unknown", "error": str(exc)}
    settings = {**WATCHDOG_DEFAULTS, **config["system"].get("watchdog", {})}

    def asterisk() -> dict[str, Any]:
        try:
            output = _cli("core show uptime").strip()
        except (AsteriskUnavailable, subprocess.TimeoutExpired) as exc:
            return {"status": "error", "unreachable": True, "error": str(exc)}
        if "System uptime:" not in output:
            raise RuntimeError("Ответ Asterisk на запрос uptime не распознан")
        pid = ASTERISK_PID.read_text(encoding="ascii").strip()
        if not pid.isdecimal():
            raise RuntimeError("PID Asterisk не распознан")
        stat = (PROC / pid / "stat").read_text(encoding="ascii")
        parts = stat.rsplit(")", 1)
        if len(parts) != 2 or len(parts[1].split()) < 20:
            raise RuntimeError("Время запуска процесса Asterisk не распознано")
        identity = f"{pid}:{parts[1].split()[19]}"
        return {"status": "ok", "uptime": output, "identity": identity}

    def channels() -> dict[str, Any]:
        output = _cli("core show channels count")
        match = re.search(r"^\s*(\d+)\s+active channels?\s*$", output, re.M | re.I)
        if match is None:
            raise RuntimeError("Число активных каналов не распознано")
        return {"status": "ok", "active": int(match.group(1))}

    ast = _check(asterisk)
    if ast["status"] != "ok":
        return {
            "status": ast["status"], "asterisk": ast, "policy": settings,
            "resources": _check(lambda: _resources(
                settings["min_memory_mb"], settings["min_run_mb"], runtime
            )),
            "modems": {},
        }

    checks = {
        "asterisk": ast,
        "channels": _check(channels),
        "chan_quectel": _check(lambda: _module("chan_quectel.so")),
        "pjsip": _check(lambda: _module("res_pjsip.so")),
        "chan_pjsip": _check(lambda: _module("chan_pjsip.so")),
        "tls": _check(lambda: _tls(config["sip"]["tls_port"])),
        "resources": _check(lambda: _resources(
            settings["min_memory_mb"], settings["min_run_mb"], runtime
        )),
        "modems": {
            name: _check(lambda name=name: _modem(
                name, hardware["modems"][name]["usb_path"], states.get(name, False),
                config["modems"][name]["enabled"],
            ))
            for name in ("modem1", "modem2")
        },
    }
    results = [checks[key] for key in (
        "asterisk", "channels", "chan_quectel", "pjsip", "chan_pjsip", "tls", "resources"
    )]
    results.extend(checks["modems"].values())
    status = "error" if any(item["status"] == "error" for item in results) else (
        "unknown" if any(item["status"] == "unknown" for item in results) else "ok"
    )
    return {"status": status, "policy": settings, **checks}
