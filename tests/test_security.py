from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from gsmgw import security, security_control
from gsmgw.core.config import ConfigError, load_config, validate_config

ROOT = Path(__file__).resolve().parents[1]


def test_shutdown_helper_requests_nonblocking_poweroff(monkeypatch):
    calls = []
    monkeypatch.setattr(security_control, "run", lambda args: calls.append(args))
    assert security_control.handle({"action": "shutdown"}) == {}
    assert calls == [["systemctl", "poweroff", "--no-block"]]


def test_reboot_helper_requests_nonblocking_reboot(monkeypatch):
    calls = []
    monkeypatch.setattr(security_control, "run", lambda args: calls.append(args))
    assert security_control.handle({"action": "reboot"}) == {}
    assert calls == [["systemctl", "reboot", "--no-block"]]


def test_restart_asterisk_helper_waits_for_systemd(monkeypatch):
    calls = []
    monkeypatch.setattr(security_control, "run", lambda args: calls.append(args))
    assert security_control.handle({"action": "restart-asterisk"}) == {}
    assert calls == [["systemctl", "restart", "asterisk.service"]]


def test_system_settings_helper_applies_hostname_and_timezone(monkeypatch):
    calls = []

    def run(args):
        calls.append(args)
        if args == ["hostnamectl", "--static"]:
            return SimpleNamespace(stdout="old-name\n")
        if args == ["timedatectl", "show", "--property=Timezone", "--value"]:
            return SimpleNamespace(stdout="Etc/UTC\n")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(security_control, "run", run)

    result = security_control.handle(
        {
            "action": "system-settings",
            "hostname": "VOIG",
            "timezone": "Europe/Moscow",
        }
    )

    assert result == {"hostname": "old-name", "timezone": "Etc/UTC"}
    assert ["hostnamectl", "set-hostname", "VOIG"] in calls
    assert ["timedatectl", "set-timezone", "Europe/Moscow"] in calls


def test_system_settings_helper_restores_hostname_on_timezone_error(monkeypatch):
    calls = []

    def run(args):
        calls.append(args)
        if args == ["hostnamectl", "--static"]:
            return SimpleNamespace(stdout="old-name\n")
        if args == ["timedatectl", "show", "--property=Timezone", "--value"]:
            return SimpleNamespace(stdout="Etc/UTC\n")
        if args == ["timedatectl", "set-timezone", "invalid"]:
            raise RuntimeError("invalid timezone")
        return SimpleNamespace(stdout="")

    monkeypatch.setattr(security_control, "run", run)

    with pytest.raises(RuntimeError, match="invalid timezone"):
        security_control.handle(
            {
                "action": "system-settings",
                "hostname": "VOIG",
                "timezone": "invalid",
            }
        )

    assert calls[-1] == ["hostnamectl", "set-hostname", "old-name"]


def test_os_update_helper_starts_nonblocking_service(monkeypatch):
    calls = []
    monkeypatch.setattr(security_control, "run", lambda args: calls.append(args))

    assert security_control.handle({"action": "os-update"}) == {}
    assert calls == [[
        "systemctl", "start", "--no-block", "gsmgw-os-update.service",
    ]]


def test_update_helper_checks_source_before_starting_service(monkeypatch):
    calls = []
    def run(args):
        calls.append(args)
        return SimpleNamespace(stdout='{"update_available": true}')
    monkeypatch.setattr(security_control, "run", run)
    assert security_control.handle({"action": "update"}) == {}
    assert calls == [
        ["/usr/bin/python3", "/usr/local/libexec/gsmgw-updater.py", "check"],
        ["systemctl", "start", "--no-block", "gsmgw-update.service"],
    ]


def test_update_helper_does_not_start_service_when_commit_is_current(monkeypatch):
    calls = []
    def run(args):
        calls.append(args)
        return SimpleNamespace(stdout='{"update_available": false}')
    monkeypatch.setattr(security_control, "run", run)

    assert security_control.handle({"action": "update"}) == {
        "unchanged": True,
        "message": "Обновление не требуется.",
    }
    assert calls == [["/usr/bin/python3", "/usr/local/libexec/gsmgw-updater.py", "check"]]


def test_update_helper_does_not_start_if_check_fails(monkeypatch):
    calls = []
    def run(args):
        calls.append(args)
        raise RuntimeError("Источник не настроен")
    monkeypatch.setattr(security_control, "run", run)
    with pytest.raises(RuntimeError, match="Источник не настроен"):
        security_control.handle({"action": "update"})
    assert len(calls) == 1


def test_update_status_reports_if_service_is_running(monkeypatch):
    calls = []

    def run(args):
        calls.append(args)
        stdout = '{"configured": true, "pending": false}' if args[0].endswith("python3") else "activating\n"
        return SimpleNamespace(stdout=stdout)

    monkeypatch.setattr(security_control, "run", run)
    state = security_control.handle({"action": "update-status"})

    assert state["running"] is True
    assert calls[-1] == [
        "systemctl", "show", "--property=ActiveState", "--value",
        "gsmgw-update.service",
    ]


def test_physical_interfaces_exclude_wwan_and_quectel_modems(tmp_path, monkeypatch):
    for name, properties, device_properties in (
        ("end0", "", "DRIVER=dwmac-sun8i\n"),
        ("wlan0", "DEVTYPE=wlan\n", "DRIVER=xradio_wlan\n"),
        ("wwan0", "DEVTYPE=wwan\n", "DRIVER=qmi_wwan\n"),
        ("usb0", "", "PRODUCT=2c7c/125/318\n"),
    ):
        interface = tmp_path / name
        (interface / "device").mkdir(parents=True)
        (interface / "type").write_text("1\n", encoding="ascii")
        (interface / "uevent").write_text(properties, encoding="ascii")
        (interface / "device" / "uevent").write_text(device_properties, encoding="ascii")
    monkeypatch.setattr(security, "SYS_NET", tmp_path)

    assert security.physical_interfaces() == {"end0", "wlan0"}


def test_local_networks_require_physical_up_interfaces_and_private_addresses():
    addresses = [
        {
            "ifname": "end0",
            "flags": ["UP"],
            "addr_info": [
                {"family": "inet", "local": "192.168.3.8", "prefixlen": 24},
                {"family": "inet6", "local": "fe80::1", "prefixlen": 64},
                {"family": "inet", "local": "8.8.8.8", "prefixlen": 24},
            ],
        },
        {
            "ifname": "wlan0",
            "flags": ["UP"],
            "addr_info": [{"family": "inet", "local": "10.1.2.3", "prefixlen": 24}],
        },
        {
            "ifname": "docker0",
            "flags": ["UP"],
            "addr_info": [{"family": "inet", "local": "172.17.0.1", "prefixlen": 16}],
        },
        {
            "ifname": "eth1",
            "flags": [],
            "addr_info": [{"family": "inet", "local": "10.9.0.1", "prefixlen": 24}],
        },
    ]

    assert security.local_networks(addresses, {"end0", "wlan0", "eth1"}) == [
        ("end0", "192.168.3.0/24"),
        ("end0", "fe80::/64"),
        ("wlan0", "10.1.2.0/24"),
    ]


def test_rules_restrict_management_to_each_interface_and_use_configured_ports():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["sip"].update(tls_port=5099, rtp_start=11000, rtp_end=11010)
    rules = security.desired_rules(config, [("end0", "192.168.2.0/24")])

    assert ("allow", "5099/tcp", "comment", "gsmgw-sip") in rules
    assert ("allow", "11000:11010/udp", "comment", "gsmgw-rtp") in rules
    assert (
        "allow", "in", "on", "end0", "from", "192.168.2.0/24", "to", "any",
        "port", "8080", "proto", "tcp", "comment", "gsmgw-web",
    ) in rules
    assert not any(rule[-1] == "gsmgw-web" and "from" not in rule for rule in rules)


@pytest.mark.parametrize("transport", ["udp", "tcp"])
def test_provider_sip_rules_are_limited_to_configured_source_addresses(transport):
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        transport=transport,
        source_addresses=["203.0.113.10/32"],
    )

    rules = security.desired_rules(config, [])

    assert (
        "allow", "from", "203.0.113.10/32", "to", "any",
        "port", "5060", "proto", transport, "comment", "gsmgw-trunk",
    ) in rules
    assert not any(
        rule[-1] == "gsmgw-trunk" and "from" not in rule
        for rule in rules
    )


def test_tls_provider_reuses_existing_sip_listener_without_extra_firewall_rule():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        server="sip.provider.example",
        username="account-1",
        number="+74951234567",
        transport="tls",
    )

    rules = security.desired_rules(config, [])

    assert ("allow", "5061/tcp", "comment", "gsmgw-sip") in rules
    assert not any(rule[-1] == "gsmgw-trunk" for rule in rules)


def test_reconcile_removes_obsolete_rules_and_is_idempotent(monkeypatch):
    config = load_config(ROOT / "config.yaml")
    addresses = [{
        "ifname": "end0",
        "flags": ["UP"],
        "addr_info": [{"family": "inet", "local": "192.168.1.34", "prefixlen": 24}],
    }]
    calls = []
    old = "ufw allow 5090/tcp comment 'gsmgw-sip'\n"

    def run(args):
        calls.append(args)
        if args == ["ip", "-j", "address", "show"]:
            import json
            return json.dumps(addresses)
        if args == ["ufw", "show", "added"]:
            return old
        return ""

    monkeypatch.setattr(security, "_run", run)
    monkeypatch.setattr(security, "physical_interfaces", lambda: {"end0"})
    monkeypatch.setattr(security, "load_config", lambda _path: config)
    security.apply()
    assert ["ufw", "--force", "delete", "allow", "5090/tcp", "comment", "gsmgw-sip"] in calls
    assert ["ufw", "allow", "5061/tcp", "comment", "gsmgw-sip"] in calls

    rules = security.desired_rules(config, [("end0", "192.168.1.0/24")])
    import shlex
    old = "\n".join("ufw " + shlex.join(rule) for rule in rules)
    calls.clear()
    security.apply()
    assert calls == [["ip", "-j", "address", "show"], ["ufw", "show", "added"]]


def test_reconcile_accepts_ufw_canonical_provider_rules(monkeypatch):
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["virtual_numbers"]["virtual1"].update(
        enabled=True,
        transport="udp",
        source_addresses=["85.94.32.92", "85.94.32.80/28"],
    )
    existing = "\n".join(
        [
            "ufw allow 5061/tcp comment 'gsmgw-sip'",
            "ufw allow 10000:10100/udp comment 'gsmgw-rtp'",
            "ufw allow from 85.94.32.92 to any port 5060 proto udp comment 'gsmgw-trunk'",
            "ufw allow from 85.94.32.80/28 to any port 5060 proto udp comment 'gsmgw-trunk'",
        ]
    )
    calls = []

    def run(args):
        calls.append(args)
        if args == ["ip", "-j", "address", "show"]:
            return "[]"
        if args == ["ufw", "show", "added"]:
            return existing
        raise AssertionError(f"Unexpected UFW change: {args}")

    monkeypatch.setattr(security, "_run", run)
    monkeypatch.setattr(security, "physical_interfaces", lambda: set())
    monkeypatch.setattr(security, "load_config", lambda _path: config)

    security.apply()
    assert calls == [["ip", "-j", "address", "show"], ["ufw", "show", "added"]]


@pytest.mark.parametrize("rule", ["ufw allow 8080/tcp\n", "ufw deny 22/tcp\n"])
def test_foreign_rule_is_rejected_without_removing_it(rule):
    with pytest.raises(RuntimeError, match="стороннее правило"):
        security.existing_rules(rule)


def test_check_client_requires_matching_local_interface(monkeypatch):
    monkeypatch.setattr(security, "_run", lambda _args: '[{"dev":"end0"}]')
    security.check_client("192.168.1.5", [("end0", "192.168.1.0/24")])
    with pytest.raises(RuntimeError, match="SSH-клиент"):
        security.check_client("192.168.1.5", [("wlan0", "192.168.1.0/24")])


@pytest.mark.parametrize(("web", "tls"), [(22, 5061), (8080, 22), (8080, 8080)])
def test_management_and_tls_ports_must_not_overlap(web, tls):
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["system"]["web"]["port"] = web
    config["sip"]["tls_port"] = tls
    with pytest.raises(ConfigError, match="Порты SSH"):
        validate_config(config)


def test_fail2ban_settings_reject_invalid_and_restore_on_failure(tmp_path, monkeypatch):
    jail = tmp_path / "jail.local"
    jail.write_text("original", encoding="utf-8")
    monkeypatch.setattr(security_control, "JAIL_FILE", jail)
    monkeypatch.setattr(security_control, "fail2ban_active", lambda: False)
    monkeypatch.setattr(security_control, "write_settings", lambda _values: jail.write_text("changed"))
    monkeypatch.setattr(security_control, "run", lambda _args: (_ for _ in ()).throw(RuntimeError("invalid")))
    with pytest.raises(ValueError):
        security_control.handle({"action": "settings", "values": {"maxretry": 0, "findtime": 600, "bantime": 600}})
    assert jail.read_text() == "original"
    with pytest.raises(RuntimeError, match="invalid"):
        security_control.handle({"action": "settings", "values": {"maxretry": 10, "findtime": 600, "bantime": 600}})
    assert jail.read_text() == "original"


def test_fail2ban_settings_read_duration_units(tmp_path, monkeypatch):
    base = tmp_path / "base.local"
    base.write_text("[asterisk]\nmaxretry = 5\nfindtime = 10m\nbantime = 1h 30m\n")
    monkeypatch.setattr(security_control, "BASE_JAIL_FILE", base)
    monkeypatch.setattr(security_control, "JAIL_FILE", tmp_path / "override.local")
    assert security_control.settings() == {"maxretry": 5, "findtime": 600, "bantime": 5400}
