"""Ограниченный root-помощник для управления безопасностью и выключением."""

from __future__ import annotations

import configparser
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from gsmgw import security

JAIL_FILE = Path("/etc/fail2ban/jail.d/99-zz-gsmgw-ui.local")
BASE_JAIL_FILE = Path("/etc/fail2ban/jail.d/99-gsmgw.local")
JAILS = ("sshd", "asterisk", "gsmgw-tls")
LIMITS = {"maxretry": (1, 100), "findtime": (60, 86400), "bantime": (60, 604800)}
HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\Z")
TIMEZONE = re.compile(r"[A-Za-z0-9._+-]+(?:/[A-Za-z0-9._+-]+)*\Z")


def run(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{args[0]}: {exc}") from exc
    if check and result.returncode:
        raise RuntimeError(f"{args[0]}: {result.stderr.strip() or result.stdout.strip() or result.returncode}")
    return result


def settings() -> dict[str, int]:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read([str(BASE_JAIL_FILE), str(JAIL_FILE)], encoding="utf-8")
    try:
        values = {}
        for key in LIMITS:
            value = parser.get("asterisk", key).strip()
            parts = re.findall(r"(\d+)\s*([smhdw]?)", value, re.I)
            if not parts or re.sub(r"\d+\s*[smhdw]?\s*", "", value, flags=re.I):
                raise ValueError(f"{key}={value}")
            units = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
            values[key] = sum(int(number) * units[unit.lower()] for number, unit in parts)
        return values
    except (configparser.Error, ValueError) as exc:
        raise RuntimeError(f"Не удалось прочитать параметры fail2ban: {exc}") from exc


def fail2ban_active() -> bool:
    result = run(["systemctl", "is-active", "fail2ban.service"], check=False)
    if result.stdout.strip() in ("active", "inactive", "failed", "activating", "deactivating"):
        return result.stdout.strip() == "active"
    raise RuntimeError(f"Не удалось определить состояние fail2ban: {result.stderr.strip() or result.stdout.strip()}")


def write_settings(values: dict[str, int]) -> None:
    content = "# Managed by gsmgw security UI.\n"
    for jail in JAILS:
        content += f"\n[{jail}]\n"
        content += "".join(f"{key} = {values[key]}\n" for key in LIMITS)
    write_jail(content.encode("utf-8"))


def write_jail(content: bytes) -> None:
    JAIL_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".gsmgw-jail-", dir=JAIL_FILE.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o644)
        os.replace(name, JAIL_FILE)
        if os.name == "posix":
            directory = os.open(JAIL_FILE.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def handle(request: dict[str, Any]) -> dict[str, Any]:
    action = request.get("action")
    if action == "update-status":
        result = run(["/usr/bin/python3", "/usr/local/libexec/gsmgw-updater.py", "status"])
        data = json.loads(result.stdout)
        if not isinstance(data, dict):
            raise RuntimeError("Некорректный ответ службы обновления.")
        active_state = run([
            "systemctl", "show", "--property=ActiveState", "--value",
            "gsmgw-update.service",
        ]).stdout.strip()
        if active_state not in {
            "active", "activating", "deactivating", "reloading",
            "inactive", "failed",
        }:
            raise RuntimeError(f"Неизвестное состояние службы обновления: {active_state or 'пустой ответ'}.")
        data["running"] = active_state in {
            "active", "activating", "deactivating", "reloading",
        }
        return data
    if action == "update":
        checked = run(["/usr/bin/python3", "/usr/local/libexec/gsmgw-updater.py", "check"])
        try:
            result = json.loads(checked.stdout)
        except (AttributeError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Некорректный ответ проверки обновления.") from exc
        if not isinstance(result, dict) or type(result.get("update_available")) is not bool:
            raise RuntimeError("Некорректный ответ проверки обновления.")
        if not result["update_available"]:
            return {"unchanged": True, "message": "Обновление не требуется."}
        run(["systemctl", "start", "--no-block", "gsmgw-update.service"])
        return {}
    if action == "update-confirm":
        run(["/usr/bin/python3", "/usr/local/libexec/gsmgw-updater.py", "confirm"])
        return {}
    if action == "os-update":
        run(["systemctl", "start", "--no-block", "gsmgw-os-update.service"])
        return {}
    if action == "shutdown":
        run(["systemctl", "poweroff", "--no-block"])
        return {}
    if action == "reboot":
        run(["systemctl", "reboot", "--no-block"])
        return {}
    if action == "restart-asterisk":
        run(["systemctl", "restart", "asterisk.service"])
        return {}
    if action == "system-settings":
        hostname = request.get("hostname")
        timezone = request.get("timezone")
        if (
            not isinstance(hostname, str)
            or len(hostname) > 58
            or not HOSTNAME.fullmatch(hostname)
            or ".." in hostname
        ):
            raise ValueError("Недопустимое имя устройства.")
        if (
            not isinstance(timezone, str)
            or len(timezone) > 100
            or not TIMEZONE.fullmatch(timezone)
            or ".." in timezone
        ):
            raise ValueError("Недопустимый часовой пояс.")
        old_hostname = run(["hostnamectl", "--static"]).stdout.strip()
        old_timezone = run(
            ["timedatectl", "show", "--property=Timezone", "--value"]
        ).stdout.strip()
        hostname_changed = False
        try:
            if old_hostname != hostname:
                run(["hostnamectl", "set-hostname", hostname])
                hostname_changed = True
            if old_timezone != timezone:
                run(["timedatectl", "set-timezone", timezone])
        except (RuntimeError, OSError) as exc:
            rollback_errors = []
            if hostname_changed:
                try:
                    run(["hostnamectl", "set-hostname", old_hostname])
                except RuntimeError as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
            message = f"Не удалось применить системные настройки: {exc}"
            if rollback_errors:
                message += "; ошибка отката имени: " + "; ".join(rollback_errors)
            raise RuntimeError(message) from exc
        return {"hostname": old_hostname, "timezone": old_timezone}
    if action == "status":
        ufw = run(["ufw", "status"]).stdout
        if "Status: active" in ufw:
            firewall = True
        elif "Status: inactive" in ufw:
            firewall = False
        else:
            raise RuntimeError("Не удалось определить состояние UFW.")
        return {"firewall": firewall, "fail2ban": fail2ban_active(), "settings": settings()}
    if action == "firewall":
        enabled = request.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("Некорректное состояние UFW.")
        if enabled:
            import fcntl

            client = request.get("client")
            if not isinstance(client, str) or not client:
                raise ValueError("Неизвестен адрес клиента для проверки доступа.")
            with security.LOCK.open("w", encoding="ascii") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                security.apply(client)
                run(["ufw", "--force", "enable"])
        else:
            run(["ufw", "disable"])
        return {}
    if action == "fail2ban":
        enabled = request.get("enabled")
        if not isinstance(enabled, bool):
            raise ValueError("Некорректное состояние fail2ban.")
        run(["systemctl", "enable" if enabled else "disable", "--now", "fail2ban.service"])
        if fail2ban_active() != enabled:
            raise RuntimeError("Состояние fail2ban не изменилось.")
        return {}
    if action == "settings":
        values = request.get("values")
        if not isinstance(values, dict) or set(values) != set(LIMITS):
            raise ValueError("Некорректные параметры fail2ban.")
        for key, (minimum, maximum) in LIMITS.items():
            value = values[key]
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{key}: допустимо от {minimum} до {maximum}.")
        old = JAIL_FILE.read_bytes() if JAIL_FILE.exists() else None
        active = fail2ban_active()
        try:
            write_settings(values)
            run(["fail2ban-client", "-t"])
            if active:
                run(["fail2ban-client", "reload"])
        except (OSError, RuntimeError) as exc:
            try:
                if old is None:
                    JAIL_FILE.unlink(missing_ok=True)
                else:
                    write_jail(old)
                if active:
                    run(["fail2ban-client", "reload"])
            except (OSError, RuntimeError) as rollback_exc:
                raise RuntimeError(f"{exc}; ошибка восстановления: {rollback_exc}") from exc
            raise
        return {}
    raise ValueError("Неизвестная операция безопасности.")


def main() -> None:
    import fcntl

    try:
        raw = sys.stdin.buffer.readline(4097)
        if len(raw) > 4096 or not raw.endswith(b"\n"):
            raise ValueError("Слишком длинный или неполный запрос.")
        request = json.loads(raw)
        if not isinstance(request, dict):
            raise ValueError("Некорректный запрос.")
        with Path("/run/lock/gsmgw-security-control.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            response = {"ok": True, "data": handle(request)}
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"gsmgw-security-control: {exc}", file=sys.stderr)
        response = {"ok": False, "error": str(exc)}
    sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
    sys.stdout.flush()


if __name__ == "__main__":
    main()
