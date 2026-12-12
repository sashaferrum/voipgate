import json
from pathlib import Path

import pytest

from gsmgw.core.config import WATCHDOG_DEFAULTS
from gsmgw.recovery import Recovery, _write_history


def policy(**values):
    return {**WATCHDOG_DEFAULTS, **values}


def unavailable(settings):
    return {"policy": settings, "asterisk": {"status": "error", "unreachable": True}}


def test_asterisk_escalation_is_limited_and_requires_sustained_failure():
    settings = policy(startup_grace=30, asterisk_restart_interval=30,
                      asterisk_restart_limit=2, reboot_after=120)
    state = Recovery(0)
    health = unavailable(settings)
    assert state.choose(health, 0) is None
    assert state.choose(health, 30) == ("restart_asterisk", None)
    assert state.choose(health, 45) is None
    assert state.choose(health, 60) == ("restart_asterisk", None)
    assert state.choose(health, 119) is None
    assert state.choose(health, 120) == ("reboot", None)
    state.degraded = "лимит"
    assert state.choose(health, 121) is None
    state.choose({"policy": settings, "asterisk": {"status": "ok"}}, 122)
    assert state.failure_since is None


def test_unknown_asterisk_status_never_triggers_reboot():
    state = Recovery(0)
    result = {"policy": policy(), "asterisk": {"status": "unknown"}}
    assert state.choose(result, 100000) is None
    assert state.failure_since is None


def test_modem_recovery_is_idle_only_limited_and_never_reboots_board():
    settings = policy(startup_grace=30, modem_retry_interval=30, modem_retry_limit=2)
    state = Recovery(0)
    health = {"policy": settings, "asterisk": {"status": "ok"},
              "channels": {"active": 1},
              "modems": {"modem2": {"status": "error", "usb": True}}}
    assert state.choose(health, 30) is None
    health["channels"]["active"] = 0
    assert state.choose(health, 31) == ("soft_modem", "modem2")
    assert state.choose(health, 60) is None
    assert state.choose(health, 61) == ("power_modem", "modem2")
    assert state.choose(health, 10000) is None
    health["modems"]["modem2"] = {"status": "ok", "registration": "No service"}
    assert state.choose(health, 10001) is None
    assert "modem2" not in state.modems


def test_deferred_recovery_does_not_consume_attempt():
    state = Recovery(0)
    health = {"policy": policy(startup_grace=30), "asterisk": {"status": "ok"},
              "channels": {"active": 0},
              "modems": {"modem1": {"status": "error", "usb": True}}}
    assert state.choose(health, 30) == ("soft_modem", "modem1")
    state.defer("modem1")
    assert state.choose(health, 31) == ("soft_modem", "modem1")


def test_restart_and_modem_limits_survive_daemon_restart(tmp_path):
    path = tmp_path / "recovery.json"
    settings = policy(startup_grace=30, asterisk_restart_limit=1,
                      asterisk_restart_window=3600, modem_retry_limit=1)
    state = Recovery(100, path)
    assert state.choose(unavailable(settings), 130) == ("restart_asterisk", None)
    assert state.persist()
    restored = Recovery(131, path)
    assert restored.choose(unavailable(settings), 161) is None

    health = {"policy": settings, "asterisk": {"status": "ok"},
              "channels": {"active": 0},
              "modems": {"modem2": {"status": "error", "usb": True}}}
    assert restored.choose(health, 162) == ("soft_modem", "modem2")
    assert restored.persist()
    again = Recovery(163, path)
    assert again.choose(health, 1000) is None


def test_corrupt_runtime_counters_block_automatic_recovery(tmp_path):
    path = tmp_path / "recovery.json"
    path.write_text("{bad", encoding="utf-8")
    state = Recovery(100, path)
    assert state.automation_blocked
    assert state.degraded
    assert state.choose(unavailable(policy()), 1000) is None
    assert not state.persist()


def test_reboot_history_is_durable_and_fails_closed(tmp_path):
    path = tmp_path / "watchdog-reboots.json"
    now = 1800000000.0
    assert _write_history(path, now, 2, 3600) == 1
    assert _write_history(path, now + 1, 2, 3600) == 2
    with pytest.raises(RuntimeError, match="предел"):
        _write_history(path, now + 2, 2, 3600)
    assert len(json.loads(path.read_text())) == 2
    assert _write_history(path, now + 3601, 2, 3600) == 1
    path.write_text("[NaN]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Некорректный"):
        _write_history(path, now + 3602, 2, 3600)
    with pytest.raises(RuntimeError, match="Время не установлено"):
        _write_history(Path(tmp_path / "other"), 0, 2, 3600)
