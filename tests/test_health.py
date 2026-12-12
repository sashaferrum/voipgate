from pathlib import Path

import pytest

from gsmgw import health
from gsmgw.core.config import load_hardware


ROOT = Path(__file__).resolve().parents[1]


def test_modem_no_registration_is_not_hardware_error(tmp_path, monkeypatch):
    usb = tmp_path / "usb"
    device = usb / "3-1.2"
    device.mkdir(parents=True)
    (device / "idVendor").write_text("2c7c\n", encoding="ascii")
    (device / "idProduct").write_text("0125\n", encoding="ascii")
    monkeypatch.setattr(health, "SYS_USB", usb)
    monkeypatch.setattr(
        health, "_cli",
        lambda _: "  State : Free\n  GSM Registration Status : No service\n",
    )
    result = health._modem("modem1", "3-1.2", True, True)
    assert result["status"] == "ok"
    assert result["registration"] == "No service"
    assert health._modem("modem1", "3-1.2", False, True)["status"] == "skipped"
    assert health._modem("modem2", "4-1.2", True, True)["usb"] is False


@pytest.mark.parametrize("state", [
    "Active 1", "Held 1", "RingActive 1", "DialingWaitingActive 1Held 2",
    "Incoming SMS", "Outgoing SMS",
])
def test_modem_active_driver_states_are_healthy(tmp_path, monkeypatch, state):
    device = tmp_path / "3-1.2"
    device.mkdir()
    (device / "idVendor").write_text("2c7c", encoding="ascii")
    (device / "idProduct").write_text("0125", encoding="ascii")
    monkeypatch.setattr(health, "SYS_USB", tmp_path)
    monkeypatch.setattr(health, "_cli", lambda _: f"State : {state}\n")

    assert health._modem("modem1", "3-1.2", True, True)["status"] == "ok"


@pytest.mark.parametrize("state", ["Active 0", "Active 1 error", "Active 1 Stop", "Active unknown"])
def test_unrecognized_active_driver_state_is_not_assumed_healthy(tmp_path, monkeypatch, state):
    device = tmp_path / "3-1.2"
    device.mkdir()
    (device / "idVendor").write_text("2c7c", encoding="ascii")
    (device / "idProduct").write_text("0125", encoding="ascii")
    monkeypatch.setattr(health, "SYS_USB", tmp_path)
    monkeypatch.setattr(health, "_cli", lambda _: f"State : {state}\n")

    assert health._modem("modem1", "3-1.2", True, True)["status"] == "unknown"


def test_tls_requires_transport_and_listening_port(tmp_path, monkeypatch):
    net = tmp_path / "net"
    net.mkdir()
    (net / "tcp").write_text(
        "header\n0: 00000000:13C5 00000000:0000 0A 0 0 0 0 0 42\n", encoding="ascii"
    )
    proc = tmp_path / "123"
    (proc / "fd").mkdir(parents=True)
    (proc / "comm").write_text("asterisk\n", encoding="ascii")
    (proc / "fd" / "9").touch()
    pidfile = tmp_path / "asterisk.pid"
    pidfile.write_text("123\n", encoding="ascii")
    monkeypatch.setattr(health, "PROC", tmp_path)
    monkeypatch.setattr(health, "ASTERISK_PID", pidfile)
    monkeypatch.setattr(health.os, "readlink", lambda _: "socket:[42]")
    monkeypatch.setattr(
        health, "_cli", lambda _: "Transport: transport-tls tls 0 0 0.0.0.0:5061\n"
    )
    assert health._tls(5061)["status"] == "ok"
    assert health._tls(5062)["status"] == "error"
    monkeypatch.setattr(health.os, "readlink", lambda _: "socket:[43]")
    assert health._tls(5061)["status"] == "error"
    monkeypatch.setattr(health, "_cli", lambda _: "No objects found.\n")
    assert health._tls(5061)["status"] == "error"


def test_collect_reports_failed_configuration(tmp_path):
    result = health.collect(tmp_path / "missing.yaml", {}, {}, tmp_path)
    assert result["status"] == "unknown"
    assert "error" in result


def test_unknown_driver_state_and_failed_cli_are_explicit(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    hardware["modems"]["modem1"]["usb_path"] = "3-1.2"
    device = tmp_path / "3-1.2"
    device.mkdir()
    (device / "idVendor").write_text("2c7c", encoding="ascii")
    (device / "idProduct").write_text("0125", encoding="ascii")
    monkeypatch.setattr(health, "SYS_USB", tmp_path)
    monkeypatch.setattr(health, "_cli", lambda _: "State: NewUnknownState\n")
    assert health._modem("modem1", "3-1.2", True, True)["status"] == "unknown"
    monkeypatch.setattr(health, "_cli", lambda _: (_ for _ in ()).throw(RuntimeError("offline")))
    result = health.collect(ROOT / "config.yaml", hardware, {"modem1": True}, tmp_path)
    assert result["status"] == "unknown"
    assert result["asterisk"]["error"] == "offline"


def test_asterisk_health_reports_process_identity(tmp_path, monkeypatch):
    hardware = load_hardware(ROOT / "hardware.yaml")
    pidfile = tmp_path / "asterisk.pid"
    pidfile.write_text("123\n", encoding="ascii")
    (tmp_path / "123").mkdir()
    (tmp_path / "123" / "stat").write_text(
        "123 (asterisk) " + " ".join(["S"] + ["0"] * 18 + ["999"]), encoding="ascii"
    )
    monkeypatch.setattr(health, "PROC", tmp_path)
    monkeypatch.setattr(health, "ASTERISK_PID", pidfile)
    monkeypatch.setattr(
        health, "_cli",
        lambda command: "System uptime: 1 second" if command == "core show uptime"
        else "0 active channels",
    )
    monkeypatch.setattr(health, "_module", lambda _: {"status": "ok"})
    monkeypatch.setattr(health, "_tls", lambda _: {"status": "ok"})
    monkeypatch.setattr(health, "_resources", lambda *_args: {"status": "ok"})
    result = health.collect(ROOT / "config.yaml", hardware, {}, tmp_path)
    assert result["asterisk"]["identity"] == "123:999"
