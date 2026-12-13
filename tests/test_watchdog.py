from copy import deepcopy
import json
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gsmgw.core.config import load_hardware
from gsmgw.hw.gpio import GPIO, GPIOError
from gsmgw.watchdog import Daemon, notify_ready, pin_level, resolve_pins
from gsmgw.core.config import WATCHDOG_DEFAULTS
from gsmgw.health import AsteriskUnavailable


ROOT = Path(__file__).resolve().parents[1]


class FakeOutput:
    def __init__(self, value):
        self.values = [value]
        self.closed = False

    def set(self, value):
        self.values.append(value)

    def close(self):
        self.closed = True

    def input(self):
        self.values.append("input")


class FakeGPIO:
    def __init__(self):
        self.calls = []

    def resolve(self, name):
        return "/dev/gpiochip0"

    def output(self, chip, line, value):
        output = FakeOutput(value)
        self.calls.append((chip, line, output))
        return output


def test_polarity():
    assert pin_level({"active_high": True}, True) is True
    assert pin_level({"active_high": False}, True) is False
    assert pin_level({"active_high": False}, False) is True


def test_bootstrap_feeds_wdi_without_health_or_recovery(tmp_path, monkeypatch):
    gpio = Mock(spec=GPIO)
    gpio.resolve.return_value = "/dev/gpiochip0"
    outputs = []

    def output(_chip, line, value):
        result = FakeOutput(value)
        outputs.append((line, result))
        return result

    gpio.output.side_effect = output
    daemon = Daemon(
        load_hardware(ROOT / "hardware.yaml"), gpio, tmp_path,
        tmp_path / "missing-config.yaml", bootstrap=True,
    )
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: None)
    monkeypatch.setattr(
        "gsmgw.watchdog.collect",
        lambda *_args: pytest.fail("Начальный режим не должен запускать проверки"),
    )
    assert daemon.start()
    daemon.feed()
    daemon.start_health_check()
    assert daemon.health_thread is None
    assert daemon.health["status"] == "bootstrap"
    assert [line for line, _output in outputs] == [1, 10, 13]
    assert outputs[0][1].values == [False, True, False, True]


def test_systemd_readiness_notification(monkeypatch):
    sent = []

    class Notifier:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def connect(self, address):
            sent.append(address)

        def sendall(self, value):
            sent.append(value)

    monkeypatch.setenv("NOTIFY_SOCKET", "@systemd-notify")
    monkeypatch.setattr(socket, "AF_UNIX", 1, raising=False)
    monkeypatch.setattr(socket, "socket", lambda *_args: Notifier())
    notify_ready()
    assert sent == ["\0systemd-notify", b"READY=1"]


def test_libgpiod2_request_and_input(monkeypatch):
    class Settings:
        def __init__(self, **kwargs):
            self.options = kwargs

    class Request:
        def __init__(self):
            self.values = []
            self.config = None
            self.closed = False

        def set_value(self, line, value):
            self.values.append((line, value))

        def reconfigure_lines(self, config):
            self.config = config

        def release(self):
            self.closed = True

    request = Request()
    calls = []

    def request_lines(path, **kwargs):
        calls.append((path, kwargs))
        return request

    api = SimpleNamespace(
        line=SimpleNamespace(
            Direction=SimpleNamespace(OUTPUT="output", INPUT="input"),
            Value=SimpleNamespace(ACTIVE="high", INACTIVE="low"),
        ),
        LineSettings=Settings,
        request_lines=request_lines,
    )
    monkeypatch.setitem(sys.modules, "gpiod", api)
    gpio = GPIO()
    output = gpio.output("/dev/gpiochip0", 10, True)
    output.set(False)
    output.input()
    output.close()
    assert calls[0][1]["config"][10].options == {
        "direction": "output", "output_value": "high"
    }
    assert request.values == [(10, "low")]
    assert request.config[10].options == {"direction": "input"}
    assert request.closed


def test_rejects_missing_or_duplicate_pins():
    hardware = load_hardware(ROOT / "hardware.yaml")
    gpio = FakeGPIO()
    duplicate = deepcopy(hardware)
    duplicate["watchdog"]["wdi"]["line"] = duplicate["modems"]["modem1"]["power"]["line"]
    with pytest.raises(GPIOError, match="разными"):
        resolve_pins(duplicate, gpio)
    hardware["watchdog"]["wdi"]["chip"] = None
    with pytest.raises(GPIOError, match="не настроены"):
        resolve_pins(hardware, gpio)


def test_boot_sequence_and_feed(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    hardware["modems"]["modem1"]["power"]["default_state"] = "on"
    hardware["modems"]["modem2"]["power"]["active_high"] = False
    hardware["modems"]["modem2"]["power"]["default_state"] = "off"
    sleeps = []
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", sleeps.append)
    gpio = FakeGPIO()
    daemon = Daemon(hardware, gpio, tmp_path)
    assert daemon.start()
    assert sleeps == [2.5]
    assert [(line, out.values) for _, line, out in gpio.calls] == [
        (10, [True]), (13, [True]), (1, [False, True])
    ]
    daemon.feed()
    assert gpio.calls[-1][2].values == [False, True, False]
    assert '"pending"' in (tmp_path / "watchdog.json").read_text()


def test_stop_during_boot_never_enables_watchdog(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    gpio = FakeGPIO()
    daemon = Daemon(hardware, gpio, tmp_path)
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: setattr(daemon, "running", False))
    assert not daemon.start()
    assert [line for _, line, _ in gpio.calls] == [10]


def test_slow_health_check_does_not_block_feeding(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    gpio = FakeGPIO()
    daemon = Daemon(hardware, gpio, tmp_path)
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: None)
    entered, finish = threading.Event(), threading.Event()

    def slow_check(*_args):
        entered.set()
        assert finish.wait(3)
        return {"status": "ok"}

    monkeypatch.setattr("gsmgw.watchdog.collect", slow_check)
    assert daemon.start()
    daemon.start_health_check()
    try:
        assert entered.wait(1)
        daemon.feed()
        assert gpio.calls[-1][2].values == [False, True, False]
    finally:
        finish.set()
        assert daemon.health_thread is not None
        daemon.health_thread.join(3)


def test_failed_reboot_record_keeps_feeding_and_raises_alarm(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    daemon = Daemon(hardware, FakeGPIO(), tmp_path, tmp_path / "config.yaml")
    daemon.health = {"asterisk": {"unreachable": True}, "policy": WATCHDOG_DEFAULTS}

    def unavailable(_command):
        raise AsteriskUnavailable("offline")

    def fail_record(*_args):
        raise OSError("read-only")

    monkeypatch.setattr("gsmgw.watchdog._cli", unavailable)
    monkeypatch.setattr("gsmgw.watchdog.record_reboot", fail_record)
    daemon.start_action("reboot", None)
    assert daemon.action_thread is not None
    daemon.action_thread.join(3)
    daemon.finish_action(1)
    assert daemon.feeding
    assert "read-only" in daemon.recovery.degraded


def test_reboot_cancelled_if_asterisk_recovers(tmp_path, monkeypatch):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path)
    daemon.health = {"asterisk": {"unreachable": True}, "policy": WATCHDOG_DEFAULTS}
    monkeypatch.setattr("gsmgw.watchdog._cli", lambda _: "System uptime: 1 second")
    monkeypatch.setattr(
        "gsmgw.watchdog.record_reboot",
        lambda *_args: pytest.fail("Не нужно записывать решение о сбросе"),
    )
    daemon.start_action("reboot", None)
    assert daemon.action_thread is not None
    daemon.action_thread.join(3)
    daemon.finish_action(1)
    assert daemon.feeding
    assert daemon.recovery.degraded is None


def test_reboot_stops_feeding_only_after_durable_record(tmp_path, monkeypatch):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path)
    daemon.health = {"asterisk": {"unreachable": True}, "policy": WATCHDOG_DEFAULTS}
    checks = []

    def unavailable(_command):
        checks.append("check")
        raise AsteriskUnavailable("offline")

    def record(*_args):
        assert daemon.feeding
        checks.append("record")

    monkeypatch.setattr("gsmgw.watchdog._cli", unavailable)
    monkeypatch.setattr("gsmgw.watchdog.record_reboot", record)
    daemon.start_action("reboot", None)
    assert daemon.action_thread is not None
    daemon.action_thread.join(3)
    daemon.finish_action(1)
    assert checks == ["check", "record", "check"]
    assert not daemon.feeding


def test_manual_power_change_cancels_automatic_power_on(tmp_path, monkeypatch):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path)
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: None)
    daemon.start()
    daemon.outputs["modem1"].set(False)
    daemon.states["modem1"] = False
    daemon.power_cycle = ("modem1", 10, daemon.generation["modem1"])
    daemon.generation["modem1"] += 1
    daemon.advance_cycle(11)
    assert daemon.states["modem1"] is False
    assert daemon.outputs["modem1"].values[-1] is False


def test_asterisk_process_change_delays_modem_recovery_and_clears_old_error(tmp_path):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path)
    state = {"asterisk": {"status": "ok", "identity": "123:50"},
             "policy": WATCHDOG_DEFAULTS, "modems": {}}
    daemon.observe_health(state, 10)
    assert daemon.settle_until == {}
    daemon.last_action_error = "old error"
    daemon.last_action_target = "modem1"
    state["asterisk"]["identity"] = "124:70"
    state["modems"] = {"modem1": {"status": "ok"}}
    daemon.observe_health(state, 20)
    assert daemon.settle_until == {"modem1": 200, "modem2": 200}
    assert daemon.asterisk_generation == 1
    assert daemon.last_action_error is None


def test_asterisk_restart_cancels_pending_modem_power_cycle(tmp_path, monkeypatch):
    gpio = FakeGPIO()
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), gpio, tmp_path)
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: None)
    daemon.start()
    daemon.action = ("power_modem", "modem1")
    daemon.action_results.put(("power_modem", "modem1", (0, 0), None))
    daemon.asterisk_generation = 1
    daemon.finish_action(10)
    assert daemon.states["modem1"] is True
    assert daemon.power_cycle is None
    assert gpio.calls[0][2].values == [True]


def test_call_starting_before_action_defers_modem_recovery(tmp_path, monkeypatch):
    gpio = FakeGPIO()
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), gpio, tmp_path)
    monkeypatch.setattr("gsmgw.watchdog.time.sleep", lambda _: None)
    monkeypatch.setattr("gsmgw.watchdog.load_config",
                        lambda _: {"modems": {"modem1": {"enabled": True}}})
    monkeypatch.setattr("gsmgw.watchdog._cli", lambda _: "1 active channel\n")
    daemon.start()
    daemon.health = {"policy": WATCHDOG_DEFAULTS}
    daemon.recovery.modems["modem1"] = {"attempts": 1, "next": 120.0}
    daemon.start_action("power_modem", "modem1")
    assert daemon.action_thread is not None
    daemon.action_thread.join(3)
    daemon.finish_action(10)
    assert daemon.states["modem1"] is True
    assert daemon.power_cycle is None
    assert daemon.recovery.modems["modem1"]["attempts"] == 0


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix domain sockets are required")
def test_control_and_orderly_shutdown(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    hardware["modems"]["modem1"]["power"]["default_state"] = "off"
    gpio = FakeGPIO()
    daemon = Daemon(hardware, gpio, tmp_path, tmp_path / "config.yaml")
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    thread = threading.Thread(target=daemon.serve)
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not (tmp_path / "watchdog.json").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(tmp_path / "modem.sock"))
            client.sendall(b"modem1 on\n")
            assert client.recv(128) == b"ok\n"
        assert daemon.states["modem1"] is True
        assert gpio.calls[0][2].values == [False, True]
    finally:
        daemon.running = False
        thread.join(3)
    assert not thread.is_alive()
    assert gpio.calls[-1][2].values[-1] == "input"
    assert all(output.closed for _, _, output in gpio.calls)
    assert not (tmp_path / "watchdog.json").exists()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix domain sockets are required")
def test_manual_power_persists_across_restart_and_bootstrap(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    config = tmp_path / "config.yaml"
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    daemon = Daemon(hardware, FakeGPIO(), tmp_path, config)
    thread = threading.Thread(target=daemon.serve)
    thread.start()
    try:
        deadline = time.monotonic() + 3
        while not (tmp_path / "watchdog.json").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        for command in (b"modem1 off\n", b"modem2 off\n", b"modem2 on\n"):
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(3)
                client.connect(str(tmp_path / "modem.sock"))
                client.sendall(command)
                assert client.recv(128) == b"ok\n"
    finally:
        daemon.running = False
        thread.join(3)
    assert json.loads((tmp_path / "modem-power.json").read_text()) == {
        "modem1": False, "modem2": True,
    }
    for bootstrap in (False, True):
        restarted = Daemon(hardware, FakeGPIO(), tmp_path, config, bootstrap=bootstrap)
        assert restarted.start()
        assert restarted.states == {"modem1": False, "modem2": True}


def test_corrupt_saved_power_does_not_restore_default_on(tmp_path, monkeypatch):
    (tmp_path / "modem-power.json").write_text('{"modem1": false}', encoding="utf-8")
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path,
                    tmp_path / "config.yaml")
    assert daemon.start()
    assert daemon.states == {"modem1": False, "modem2": False}
    assert daemon.power_state_error


def finish_manual_power(daemon, name, state):
    conn = Mock()
    daemon.request_power(name, state, conn)
    deadline = time.monotonic() + 3
    while daemon.power_request is not None and time.monotonic() < deadline:
        daemon.finish_power_request()
        time.sleep(0.001)
    assert daemon.power_request is None
    return conn


def test_persistent_manual_states_and_automatic_cycle(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    config = tmp_path / "config.yaml"
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    daemon = Daemon(hardware, FakeGPIO(), tmp_path, config)
    assert daemon.start()
    assert finish_manual_power(daemon, "modem1", False).sendall.call_args.args[0] == b"ok\n"
    assert finish_manual_power(daemon, "modem2", False).sendall.call_args.args[0] == b"ok\n"
    assert finish_manual_power(daemon, "modem2", True).sendall.call_args.args[0] == b"ok\n"
    saved = json.loads((tmp_path / "modem-power.json").read_text())
    assert saved == {"modem1": False, "modem2": True}
    daemon.states["modem2"] = False
    daemon.power_cycle = ("modem2", 10, daemon.generation["modem2"])
    daemon.advance_cycle(11)
    assert json.loads((tmp_path / "modem-power.json").read_text()) == saved
    for bootstrap in (False, True):
        restarted = Daemon(hardware, FakeGPIO(), tmp_path, config, bootstrap=bootstrap)
        assert restarted.start()
        assert restarted.states == saved


def test_failed_power_save_does_not_switch_gpio(tmp_path, monkeypatch):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path,
                    tmp_path / "config.yaml")
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    monkeypatch.setattr("gsmgw.watchdog.save_power_state",
                        Mock(side_effect=OSError("disk full")))
    assert daemon.start()
    conn = finish_manual_power(daemon, "modem1", False)
    assert daemon.states["modem1"] is True
    assert daemon.outputs["modem1"].values == [True]
    assert daemon.power_state_error
    assert b"error:" in conn.sendall.call_args.args[0]


def test_failed_gpio_off_preserves_intent_and_prevents_recovery(tmp_path, monkeypatch):
    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path,
                    tmp_path / "config.yaml")
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    assert daemon.start()
    daemon.outputs["modem1"].set = Mock(side_effect=OSError("GPIO error"))
    conn = finish_manual_power(daemon, "modem1", False)
    assert b"error:" in conn.sendall.call_args.args[0]
    assert daemon.desired_states["modem1"] is False
    daemon.action = ("power_modem", "modem1")
    daemon.action_results.put(("power_modem", "modem1", (daemon.generation["modem1"], 0), None))
    daemon.finish_action(10)
    assert daemon.power_cycle is None
    assert json.loads((tmp_path / "modem-power.json").read_text())["modem1"] is False


def test_failed_atomic_replace_preserves_previous_state(tmp_path, monkeypatch):
    from gsmgw.watchdog import save_power_state

    path = tmp_path / "modem-power.json"
    original = {"modem1": False, "modem2": True}
    save_power_state(path, original)
    monkeypatch.setattr("gsmgw.watchdog.os.replace", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        save_power_state(path, {"modem1": True, "modem2": True})
    assert json.loads(path.read_text()) == original
    assert sorted(p.name for p in tmp_path.iterdir()) == ["modem-power.json"]


def test_slow_power_save_does_not_block_wdi(tmp_path, monkeypatch):
    from gsmgw.watchdog import save_power_state

    daemon = Daemon(load_hardware(ROOT / "hardware.yaml"), FakeGPIO(), tmp_path,
                    tmp_path / "config.yaml")
    monkeypatch.setattr("gsmgw.watchdog.START_DELAY", 0)
    entered, finish = threading.Event(), threading.Event()

    def slow_save(path, states):
        entered.set()
        assert finish.wait(3)
        save_power_state(path, states)

    monkeypatch.setattr("gsmgw.watchdog.save_power_state", slow_save)
    assert daemon.start()
    conn = Mock()
    daemon.request_power("modem1", False, conn)
    try:
        assert entered.wait(1)
        daemon.feed()
        assert daemon.outputs["wdi"].values == [False, True, False]
        assert daemon.states["modem1"] is True
    finally:
        finish.set()
    deadline = time.monotonic() + 3
    while daemon.power_request is not None and time.monotonic() < deadline:
        daemon.finish_power_request()
        time.sleep(0.001)
    assert daemon.power_request is None
    assert daemon.states["modem1"] is False
