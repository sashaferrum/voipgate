"""Управление питанием модемов и аппаратным сторожевым таймером."""

from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import re
import selectors
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from gsmgw.core.config import ConfigError, load_config, load_hardware
from gsmgw.hw.gpio import GPIO, GPIOError, Output
from gsmgw.health import AsteriskUnavailable, _cli, collect
from gsmgw.recovery import Recovery, record_reboot

LOG = logging.getLogger("gsmgw-watchdog")
INTERVAL = 3.0
START_DELAY = 2.5
HEALTH_INTERVAL = 20.0
MODEMS = ("modem1", "modem2")


class RecoveryCancelled(RuntimeError):
    """Восстановление больше не требуется либо временно небезопасно."""


def pin_level(pin: dict[str, Any], enabled: bool) -> bool:
    return enabled == pin["active_high"]


def save_power_state(path: Path, states: dict[str, bool]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".modem-power.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(states, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Генератор конфигурации (пользователь asterisk) читает файл при загрузке
        os.chmod(temporary, 0o640)
        os.replace(temporary, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def notify_ready() -> None:
    address = os.environ.get("NOTIFY_SOCKET")
    if address:
        if address.startswith("@"):
            address = "\0" + address[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notifier:
            notifier.connect(address)
            notifier.sendall(b"READY=1")


def resolve_pins(hardware: dict[str, Any], gpio: GPIO) -> dict[str, tuple[str, int]]:
    pins = {
        name: hardware["modems"][name]["power"] for name in ("modem1", "modem2")
    }
    pins["wdi"] = hardware["watchdog"]["wdi"]
    result: dict[str, tuple[str, int]] = {}
    for name, pin in pins.items():
        if pin["chip"] is None:
            raise GPIOError(f"{name}: chip и line не настроены")
        result[name] = (gpio.resolve(pin["chip"]), pin["line"])
    if len(set(result.values())) != len(result):
        raise GPIOError("GPIO питания и WDI должны быть разными линиями")
    return result


class Daemon:
    def __init__(self, hardware: dict[str, Any], gpio: GPIO, runtime: Path,
                 config: Path = Path("/data/gsmgw/config.yaml"),
                 *, bootstrap: bool = False) -> None:
        self.hardware, self.gpio, self.runtime = hardware, gpio, runtime
        self.config = config
        self.bootstrap = bootstrap
        self.pins = resolve_pins(hardware, gpio)
        self.outputs: dict[str, Output] = {}
        self.states: dict[str, bool] = {}
        self.power_state_path = config.parent / "modem-power.json"
        self.desired_states: dict[str, bool] = {}
        self.power_state_error: str | None = None
        self.power_result: queue.Queue[str | None] = queue.Queue(maxsize=1)
        self.power_request: tuple[str, bool, socket.socket] | None = None
        self.running = True
        self.wdi_level = False
        self.last_feed: str | None = None
        self.health: dict[str, Any] = {
            "status": "bootstrap" if bootstrap else "pending"
        }
        self.health_results: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self.health_thread: threading.Thread | None = None
        self.recovery = Recovery(time.monotonic(), runtime / "watchdog-recovery.json")
        self.action_thread: threading.Thread | None = None
        self.action_results: queue.Queue[
            tuple[str, str | None, tuple[int, int], str | None]
        ] = queue.Queue(maxsize=1)
        self.action: tuple[str, str | None] | None = None
        self.generation = {"modem1": 0, "modem2": 0}
        self.power_cycle: tuple[str, float, int] | None = None
        self.settle_until: dict[str, float] = {}
        self.feeding = True
        self.last_action_error: str | None = None
        self.last_action_target: str | None = None
        self.asterisk_identity: str | None = None
        self.asterisk_generation = 0

    def publish(self) -> None:
        state = {
            "last_feed": self.last_feed,
            "modems": self.states,
            "power_state_error": self.power_state_error,
            "health_checks": self.health,
            "recovery": {
                **self.recovery.status(time.monotonic()),
                "action": self.action,
                "feeding": self.feeding,
                "last_error": self.last_action_error,
            },
        }
        temporary = self.runtime / "watchdog.json.tmp"
        try:
            temporary.write_text(json.dumps(state, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(temporary, self.runtime / "watchdog.json")
        except OSError as exc:
            LOG.error("Не удалось опубликовать состояние watchdog: %s", exc)

    def feed(self) -> None:
        self.wdi_level = not self.wdi_level
        self.outputs["wdi"].set(self.wdi_level)
        self.last_feed = datetime.now(timezone.utc).isoformat()
        self.publish()

    def start(self) -> bool:
        if self.bootstrap:
            self.outputs["wdi"] = self.gpio.output(*self.pins["wdi"], self.wdi_level)
            self.feed()
        defaults = {
            name: self.hardware["modems"][name]["power"]["default_state"] == "on"
            for name in MODEMS
        }
        try:
            saved = json.loads(self.power_state_path.read_text(encoding="utf-8"))
            if (not isinstance(saved, dict) or set(saved) != set(MODEMS)
                    or any(type(saved[name]) is not bool for name in MODEMS)):
                raise ValueError("ожидаются логические состояния modem1 и modem2")
            self.desired_states = saved
        except FileNotFoundError:
            self.desired_states = defaults
        except (OSError, ValueError, UnicodeError) as exc:
            self.power_state_error = f"Не удалось прочитать состояние питания: {exc}"
            LOG.error("%s; модемы выключены", self.power_state_error)
            self.desired_states = dict.fromkeys(MODEMS, False)
        for index, name in enumerate(MODEMS):
            if index:
                time.sleep(START_DELAY)
            if not self.running:
                return False
            pin = self.hardware["modems"][name]["power"]
            state = self.desired_states[name]
            self.outputs[name] = self.gpio.output(*self.pins[name], pin_level(pin, state))
            self.states[name] = state
        if not self.bootstrap:
            self.outputs["wdi"] = self.gpio.output(*self.pins["wdi"], self.wdi_level)
        self.feed()
        return True

    def request_power(self, name: str, state: bool, conn: socket.socket) -> None:
        self.power_request = (name, state, conn)
        desired = {**self.desired_states, name: state}

        def save() -> None:
            try:
                save_power_state(self.power_state_path, desired)
            except OSError as exc:
                self.power_result.put(f"Не удалось сохранить состояние питания: {exc}")
            else:
                self.power_result.put(None)

        threading.Thread(target=save, daemon=True).start()

    def finish_power_request(self) -> None:
        if self.power_request is None:
            return
        try:
            error = self.power_result.get_nowait()
        except queue.Empty:
            return
        name, state, conn = self.power_request
        self.power_request = None
        if error is None:
            self.desired_states[name] = state
            self.generation[name] += 1
            self.recovery.manual(name)
            if not self.recovery.persist():
                LOG.error("%s", self.recovery.degraded)
            if self.power_cycle is not None and self.power_cycle[0] == name:
                self.power_cycle = None
            try:
                pin = self.hardware["modems"][name]["power"]
                self.outputs[name].set(pin_level(pin, state))
            except OSError as exc:
                error = f"Состояние сохранено, но GPIO не переключён: {exc}"
            else:
                self.states[name] = state
        else:
            self.power_state_error = error
        if error:
            LOG.error("%s", error)
        self.publish()
        try:
            conn.sendall(("error: " + error + "\n" if error else "ok\n").encode("utf-8"))
        except OSError as exc:
            LOG.warning("Не удалось ответить клиенту: %s", exc)
        finally:
            conn.close()

    def start_health_check(self) -> None:
        if self.bootstrap:
            return
        if not self.health_results.empty() or (
            self.health_thread is not None and self.health_thread.is_alive()
        ):
            return
        states = self.states.copy()
        generations = self.generation.copy()

        def run() -> None:
            result = collect(self.config, self.hardware, states, self.runtime)
            result["_generations"] = generations
            self.health_results.put_nowait(result)

        self.health_thread = threading.Thread(target=run, daemon=True)
        self.health_thread.start()

    def start_action(self, action: str, name: str | None) -> None:
        if self.action is not None or not self.action_results.empty():
            return
        self.action = (action, name)
        generation = (self.generation[name] if name else 0, self.asterisk_generation)
        policy = self.health["policy"].copy()

        def run() -> None:
            error: str | None = None
            try:
                if action == "restart_asterisk":
                    subprocess.run(
                        ["systemctl", "restart", "--no-block", "asterisk.service"],
                        check=True, capture_output=True, text=True, timeout=5,
                    )
                elif action in {"soft_modem", "power_modem"}:
                    if name is None or not load_config(self.config)["modems"][name]["enabled"]:
                        raise RecoveryCancelled("Модем выключен в конфигурации")
                    output = _cli("core show channels count")
                    if not re.search(r"^\s*0\s+active channels?\s*$", output, re.I | re.M):
                        raise RecoveryCancelled("Есть активные вызовы или их число неизвестно")
                    if (not self.states.get(name) or not self.desired_states.get(name)
                            or self.generation[name] != generation[0]
                            or self.asterisk_generation != generation[1]):
                        raise RecoveryCancelled("Состояние модема или Asterisk изменилось")
                    if action == "soft_modem":
                        response = _cli(f"quectel cmd {name} AT+CFUN=1,1")
                        if "AT command queued" not in response:
                            raise RuntimeError(f"Команда сброса не поставлена в очередь: {response.strip()}")
                elif action == "reboot":
                    def require_unreachable() -> None:
                        try:
                            response = _cli("core show uptime")
                        except (AsteriskUnavailable, subprocess.TimeoutExpired):
                            return
                        if "System uptime:" in response:
                            raise RecoveryCancelled("Asterisk восстановился")
                        raise RuntimeError("Состояние Asterisk неизвестно; сброс запрещён")

                    require_unreachable()
                    record_reboot(
                        self.config.parent, self.runtime,
                        policy["reboot_limit"], policy["reboot_window"],
                    )
                    require_unreachable()
                else:
                    raise RuntimeError(f"Неизвестное действие: {action}")
            except RecoveryCancelled as exc:
                error = f"отложено: {exc}"
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                error = str(exc)
            self.action_results.put_nowait((action, name, generation, error))

        LOG.warning("Восстановление: %s %s", action, name or "")
        self.action_thread = threading.Thread(target=run, daemon=True)
        self.action_thread.start()

    def finish_action(self, now: float) -> None:
        try:
            action, name, generation, error = self.action_results.get_nowait()
        except queue.Empty:
            if (self.action is not None and self.action_thread is not None
                    and not self.action_thread.is_alive() and self.action_results.empty()):
                LOG.error("Поток восстановления завершился без результата")
                if self.action[0] == "reboot":
                    self.recovery.degraded = "Не удалось записать счётчик перезагрузок"
                self.last_action_error = "Восстановление завершилось без результата"
                self.action = None
                self.action_thread = None
            return
        self.action = None
        self.action_thread = None
        if error:
            self.last_action_error = error
            self.last_action_target = name
            LOG.error("Восстановление %s не выполнено: %s", action, error)
            if name and error.startswith("отложено:"):
                self.recovery.defer(name)
                if not self.recovery.persist():
                    LOG.error("%s", self.recovery.degraded)
            if action == "reboot" and not error.startswith("отложено:"):
                self.recovery.degraded = error
        elif action == "reboot":
            if self.health.get("asterisk", {}).get("unreachable"):
                LOG.critical("Лимит восстановления Asterisk исчерпан; кормление WDI остановлено")
                self.feeding = False
            else:
                LOG.warning("Asterisk восстановился до аппаратного сброса")
        elif (name and self.generation[name] == generation[0]
              and self.asterisk_generation == generation[1] and self.states.get(name)
              and self.desired_states.get(name)):
            self.last_action_error = None
            self.last_action_target = None
            if action == "power_modem":
                pin = self.hardware["modems"][name]["power"]
                self.outputs[name].set(pin_level(pin, False))
                self.states[name] = False
                self.power_cycle = (name, now + 5.0, generation[0])
            elif action == "soft_modem":
                self.settle_until[name] = now + 60.0
        self.publish()

    def observe_health(self, result: dict[str, Any], now: float) -> None:
        identity = result.get("asterisk", {}).get("identity")
        if identity:
            if self.asterisk_identity is not None and identity != self.asterisk_identity:
                self.asterisk_generation += 1
                delay = result["policy"]["startup_grace"]
                for name in ("modem1", "modem2"):
                    self.settle_until[name] = now + delay
                LOG.info("Asterisk перезапущен; ожидание инициализации модемов %s с", delay)
            self.asterisk_identity = identity
        if (
            self.last_action_target
            and result.get("modems", {}).get(self.last_action_target, {}).get("status") == "ok"
        ):
            self.last_action_error = None
            self.last_action_target = None

    def advance_cycle(self, now: float) -> None:
        if self.power_cycle is None:
            return
        name, deadline, generation = self.power_cycle
        if now < deadline:
            return
        self.power_cycle = None
        if self.generation[name] == generation:
            pin = self.hardware["modems"][name]["power"]
            self.outputs[name].set(pin_level(pin, True))
            self.states[name] = True
            self.settle_until[name] = now + 60.0
            self.publish()

    def serve(self) -> None:
        self.runtime.mkdir(parents=True, exist_ok=True)
        path = self.runtime / "modem.sock"
        if path.exists():
            path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        selector = selectors.DefaultSelector()
        try:
            server.bind(str(path))
            if os.name == "posix":
                import grp

                control_group = os.environ.get("GSMGW_CONTROL_GROUP", "asterisk")
                try:
                    group_id = grp.getgrnam(control_group).gr_gid
                except KeyError as exc:
                    raise GPIOError(
                        f"Группа управления {control_group!r} не найдена"
                    ) from exc
                os.chown(path, -1, group_id)
            os.chmod(path, 0o660)
            server.listen(4)
            server.setblocking(False)
            selector.register(server, selectors.EVENT_READ)
            if not self.start():
                return
            notify_ready()
            next_feed = time.monotonic() + INTERVAL
            next_health = time.monotonic()
            while self.running:
                timeout = max(0.0, min(0.5, next_feed - time.monotonic()))
                for _, _ in selector.select(timeout):
                    conn, _ = server.accept()
                    try:
                        conn.settimeout(0.5)
                        try:
                            request = conn.recv(128).decode("ascii").strip().split()
                        except (OSError, UnicodeError) as exc:
                            LOG.warning("Ошибка команды управления: %s", exc)
                            conn.close()
                            continue
                        if len(request) != 2 or request[0] not in self.states or request[1] not in ("on", "off"):
                            conn.sendall(b"error: expected modem1|modem2 on|off\n")
                            conn.close()
                            continue
                        if self.power_state_error or self.power_request is not None:
                            message = self.power_state_error or "Другая команда питания выполняется"
                            conn.sendall(f"error: {message}\n".encode("utf-8"))
                            conn.close()
                            continue
                        self.request_power(request[0], request[1] == "on", conn)
                    except OSError as exc:
                        LOG.warning("Ошибка ответа клиенту: %s", exc)
                        conn.close()
                self.finish_power_request()
                try:
                    result = self.health_results.get_nowait()
                except queue.Empty:
                    if (self.health_thread is not None and not self.health_thread.is_alive()
                            and self.health_results.empty()):
                        LOG.error("Поток проверок завершился без результата")
                        self.health = {
                            "status": "unknown",
                            "error": "Проверка завершилась без результата; см. журнал",
                        }
                        self.health_thread = None
                        self.publish()
                else:
                    self.health_thread = None
                    if result["status"] != self.health["status"]:
                        LOG.info("Состояние проверок здоровья: %s", result["status"])
                    self.health = result
                    now = time.monotonic()
                    self.observe_health(result, now)
                    if self.action is None and self.power_cycle is None:
                        eligible = {**result, "modems": {
                            name: modem for name, modem in result.get("modems", {}).items()
                            if self.states.get(name) and self.desired_states.get(name)
                            and result["_generations"].get(name) == self.generation[name]
                            and now >= self.settle_until.get(name, 0)
                        }}
                        decision = self.recovery.choose(eligible, now)
                        persisted = self.recovery.persist()
                        if not persisted:
                            LOG.error("%s", self.recovery.degraded)
                        if decision is not None and persisted:
                            self.start_action(*decision)
                    self.publish()
                self.finish_action(time.monotonic())
                self.advance_cycle(time.monotonic())
                if time.monotonic() >= next_health:
                    self.start_health_check()
                    next_health = time.monotonic() + self.health.get("policy", {}).get(
                        "check_interval", HEALTH_INTERVAL
                    )
                if time.monotonic() >= next_feed:
                    if self.feeding:
                        self.feed()
                    next_feed = time.monotonic() + INTERVAL
        finally:
            if self.power_request is not None:
                self.power_request[2].close()
            if self.power_cycle is not None:
                name, _, generation = self.power_cycle
                if self.generation[name] == generation:
                    pin = self.hardware["modems"][name]["power"]
                    self.outputs[name].set(pin_level(pin, True))
            with ExitStack() as cleanup:
                for name in ("modem1", "modem2", "wdi"):
                    if name in self.outputs:
                        cleanup.callback(self.outputs[name].close)
                selector.close()
                server.close()
                if path.exists():
                    path.unlink()
                status = self.runtime / "watchdog.json"
                if status.exists():
                    status.unlink()
                if "wdi" in self.outputs and not self.running:
                    self.outputs["wdi"].input()
                LOG.warning("GPIO освобождаются; состояние WDI зависит от аппаратной схемы")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hardware", type=Path, default=Path("/data/gsmgw/hardware.yaml"))
    parser.add_argument("--config", type=Path, default=Path("/data/gsmgw/config.yaml"))
    parser.add_argument("--runtime", type=Path, default=Path("/run/gsmgw"))
    parser.add_argument("--check", action="store_true", help="проверить конфигурацию без изменения GPIO")
    parser.add_argument("--bootstrap", action="store_true", help="кормить WDI без автоматического восстановления")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    try:
        daemon = Daemon(
            load_hardware(args.hardware), GPIO(), args.runtime, args.config,
            bootstrap=args.bootstrap,
        )
        if args.check:
            return 0
        if args.bootstrap:
            LOG.warning("Начальный режим: автоматические проверки и восстановление отключены")

        def stop(_signum: int, _frame: Any) -> None:
            daemon.running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        daemon.serve()
    except (ConfigError, GPIOError, ImportError, OSError, ValueError) as exc:
        LOG.error("Ошибка демона: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
