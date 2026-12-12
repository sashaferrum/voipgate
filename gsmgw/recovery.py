"""Ограниченная эскалация неисправностей и учёт аппаратных перезагрузок."""

from __future__ import annotations

import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any


class Recovery:
    def __init__(self, now: float, runtime_state: Path | None = None) -> None:
        self.started = now
        self.failure_since: float | None = None
        self.restart_times: list[float] = []
        self.failure_restarts = 0
        self.modems: dict[str, dict[str, float | int]] = {}
        self.degraded: str | None = None
        self.runtime_state = runtime_state
        self.automation_blocked = False
        self._saved: str | None = None
        if runtime_state is not None:
            try:
                data = json.loads(runtime_state.read_text(encoding="utf-8"))
                restarts, modems = data["restart_times"], data["modems"]
                if (not isinstance(restarts, list) or not isinstance(modems, dict)
                        or any(type(value) not in (int, float) or not math.isfinite(value)
                               or value < 0 or value > now for value in restarts)
                        or restarts != sorted(restarts)):
                    raise ValueError("неверные счётчики Asterisk")
                for name, state in modems.items():
                    if (name not in {"modem1", "modem2"} or not isinstance(state, dict)
                            or set(state) != {"attempts", "next"}
                            or type(state["attempts"]) is not int or state["attempts"] < 0
                            or type(state["next"]) not in (int, float)
                            or not math.isfinite(state["next"]) or state["next"] < 0
                            or state["next"] > now + 3600):
                        raise ValueError("неверные счётчики модема")
                self.restart_times = restarts
                self.modems = modems
                self._saved = json.dumps(data, sort_keys=True)
            except FileNotFoundError:
                pass
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.degraded = f"Не удалось прочитать счётчики восстановления: {exc}"
                self.automation_blocked = True

    def persist(self) -> bool:
        if self.automation_blocked:
            return False
        if self.runtime_state is None:
            return True
        data = json.dumps(
            {"restart_times": self.restart_times, "modems": self.modems}, sort_keys=True
        )
        if data == self._saved:
            return True
        temporary: str | None = None
        try:
            fd, temporary = tempfile.mkstemp(
                prefix=".watchdog-recovery.", dir=self.runtime_state.parent
            )
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(data)
            os.replace(temporary, self.runtime_state)
            self._saved = data
            return True
        except OSError as exc:
            self.degraded = f"Не удалось сохранить счётчики восстановления: {exc}"
            self.automation_blocked = True
            return False
        finally:
            if temporary is not None and os.path.exists(temporary):
                try:
                    os.unlink(temporary)
                except OSError as exc:
                    self.degraded = f"Не удалось удалить временный файл счётчиков: {exc}"
                    self.automation_blocked = True

    def choose(self, health: dict[str, Any], now: float) -> tuple[str, str | None] | None:
        if self.automation_blocked:
            return None
        policy = health.get("policy")
        ast = health.get("asterisk", {})
        if not isinstance(policy, dict):
            return None
        if ast.get("unreachable"):
            if self.failure_since is None:
                self.failure_since = now
                self.failure_restarts = 0
            self.restart_times = [
                value for value in self.restart_times
                if now - value < policy["asterisk_restart_window"]
            ]
            if now - self.started < policy["startup_grace"]:
                return None
            if (not self.degraded and self.failure_restarts >= policy["asterisk_restart_limit"]
                    and now - self.failure_since >= policy["reboot_after"]):
                return ("reboot", None)
            if (len(self.restart_times) < policy["asterisk_restart_limit"] and (
                not self.restart_times
                or now - self.restart_times[-1] >= policy["asterisk_restart_interval"]
            )):
                self.restart_times.append(now)
                self.failure_restarts += 1
                return ("restart_asterisk", None)
            return None
        if ast.get("status") != "ok":
            self.failure_since = None
            self.failure_restarts = 0
            return None
        self.failure_since = None
        self.failure_restarts = 0
        if now - self.started < policy["startup_grace"]:
            return None
        for name, result in health.get("modems", {}).items():
            if result.get("status") in {"ok", "skipped"}:
                self.modems.pop(name, None)
                continue
            if result.get("status") != "error":
                continue
            if health.get("channels", {}).get("active") != 0:
                continue
            state = self.modems.setdefault(name, {"attempts": 0, "next": 0.0})
            attempts = int(state["attempts"])
            if attempts >= policy["modem_retry_limit"] or now < state["next"]:
                continue
            state["attempts"] = attempts + 1
            state["next"] = now + min(policy["modem_retry_interval"] * (2 ** attempts), 3600)
            if attempts == 0 and result.get("usb"):
                return ("soft_modem", name)
            return ("power_modem", name)
        return None

    def manual(self, modem: str) -> None:
        self.modems.pop(modem, None)

    def defer(self, modem: str) -> None:
        state = self.modems.get(modem)
        if state is not None:
            state["attempts"] = max(0, int(state["attempts"]) - 1)
            state["next"] = 0.0

    def status(self, now: float) -> dict[str, Any]:
        return {
            "degraded": self.degraded,
            "automation_blocked": self.automation_blocked,
            "asterisk_failure_seconds": (
                round(now - self.failure_since) if self.failure_since is not None else None
            ),
            "asterisk_restarts": self.failure_restarts,
            "modem_attempts": {name: value["attempts"] for name, value in self.modems.items()},
        }


def _write_history(path: Path, now: float, limit: int, window: int) -> int:
    if now < 1577836800:
        raise RuntimeError("Время не установлено; аппаратный сброс запрещён")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = []
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Не удалось прочитать счётчик перезагрузок: {exc}") from exc
    if (not isinstance(data, list) or any(
        type(item) not in (int, float) or not math.isfinite(item)
        or item < 1577836800 or item > now + 60
        for item in data
    )):
        raise RuntimeError("Некорректный счётчик или системное время; сброс запрещён")
    recent = [item for item in data if now - item < window]
    if len(recent) >= limit:
        raise RuntimeError(f"Достигнут предел аппаратных сбросов: {len(recent)}/{limit}")
    recent.append(now)
    fd, temporary = tempfile.mkstemp(prefix=".watchdog-reboots.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(recent, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return len(recent)


def record_reboot(data: Path, runtime: Path, limit: int, window: int) -> int:
    """Записать решение о сбросе; любая ошибка запрещает остановку WDI."""
    import fcntl

    lock = runtime / "persist.lock"
    with lock.open("a", encoding="ascii") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        readonly = bool(os.statvfs(data).f_flag & os.ST_RDONLY)
        remounted = False
        if readonly:
            result = subprocess.run(
                ["findmnt", "-n", "-o", "TARGET", "--target", str(data)],
                check=True, capture_output=True, text=True, timeout=5,
            )
            if result.stdout.strip() != "/data":
                raise RuntimeError("ФС /data не является отдельным разделом; сброс запрещён")
            subprocess.run(["mount", "-o", "remount,rw", "/data"], check=True, timeout=10)
            remounted = True
        try:
            return _write_history(data / "watchdog-reboots.json", time.time(), limit, window)
        finally:
            if remounted:
                subprocess.run(["mount", "-o", "remount,ro", "/data"], check=True, timeout=10)
