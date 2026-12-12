import json
from datetime import datetime, timedelta, timezone

import pytest

from gsmgw.selftest import gpio_check, registration_ok, watchdog_state


def test_watchdog_rejects_stale_stopped_and_degraded(tmp_path):
    now = datetime.now(timezone.utc)
    state = {
        "last_feed": now.isoformat(),
        "modems": {"modem1": True, "modem2": False},
        "recovery": {"feeding": True, "degraded": None, "automation_blocked": False},
    }
    path = tmp_path / "watchdog.json"

    def write():
        path.write_text(json.dumps(state), encoding="utf-8")

    write()
    assert watchdog_state(path, now) == state
    state["last_feed"] = (now - timedelta(seconds=16)).isoformat()
    write()
    with pytest.raises(ValueError):
        watchdog_state(path, now)
    state["last_feed"] = now.isoformat()
    state["recovery"]["feeding"] = False
    write()
    with pytest.raises(ValueError):
        watchdog_state(path, now)
    state["recovery"]["feeding"] = True
    state["recovery"]["automation_blocked"] = True
    write()
    with pytest.raises(ValueError):
        watchdog_state(path, now)


@pytest.mark.parametrize("value,expected", [
    ("Registered, home network", True), ("Registered, roaming", True),
    ("Not registered", False), ("Unknown", False), (None, False),
])
def test_registration(value, expected):
    assert registration_ok(value) is expected


def test_gpio_requires_expected_consumer(monkeypatch):
    pin = {"chip": "chip-label", "line": 1}
    hardware = {"watchdog": {"wdi": pin}, "modems": {
        "modem1": {"power": pin}, "modem2": {"power": pin}}}
    monkeypatch.setattr("gsmgw.selftest.command", lambda *args: (
        "gpiochip0 [chip-label] (32 lines)" if args[0] == "gpiodetect"
        else "line 1: unnamed output consumer=gsmgw"
    ))
    gpio_check(hardware)
    monkeypatch.setattr("gsmgw.selftest.command", lambda *args: (
        "gpiochip0 [chip-label] (32 lines)" if args[0] == "gpiodetect"
        else "line 1: unnamed output consumer=other"
    ))
    with pytest.raises(ValueError):
        gpio_check(hardware)
