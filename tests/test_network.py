import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
import yaml

from gsmgw.core.config import ConfigError, load_config, validate_config
from gsmgw import network_apply
from gsmgw.network import (
    render_ethernet_network,
    render_wireless_network,
    render_wpa_supplicant_config,
    validate_wifi_password,
    wireless_interfaces,
)
from gsmgw.web.services import Gateway

ROOT = Path(__file__).resolve().parents[1]


def test_legacy_config_without_network_settings_is_valid():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    del config["system"]["network"]

    validate_config(config)


def test_enabled_wifi_requires_ssid():
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["system"]["network"]["wifi_enabled"] = True

    with pytest.raises(ConfigError, match="wifi_ssid"):
        validate_config(config)


def test_wifi_networking_disables_ethernet_gateway_and_external_routes():
    wired = render_ethernet_network(True, "OfficeGateway")
    wireless = render_wireless_network("OfficeGateway")

    assert "DHCP=ipv4" in wired
    assert "IPv6AcceptRA=no" in wired
    assert "UseGateway=no" in wired
    assert "UseRoutes=no" in wired
    assert "UseDNS=no" in wired
    assert "[DHCPv6]" not in wired
    assert "Type=wlan" in wireless
    assert "Hostname=OfficeGateway" in wired
    assert "Hostname=OfficeGateway_wifi" in wireless
    assert "DHCP=yes" in wireless
    assert "[DHCPv4]" in wireless
    assert "[DHCP]\n" not in wireless
    assert "RouteMetric=100" in wireless


def test_wired_networking_uses_local_hostname_and_normal_routes():
    wired = render_ethernet_network(False, "VOIG")

    assert "Hostname=VOIG" in wired
    assert "DHCP=ipv4" in wired
    assert "IPv6AcceptRA=yes" in wired
    assert "UseGateway=no" not in wired


def test_wpa_profile_encodes_ssid_and_escapes_password():
    profile = render_wpa_supplicant_config("Домашняя сеть", 'some"pass\\word')

    assert "ssid=" + "Домашняя сеть".encode("utf-8").hex() in profile
    assert 'psk="some\\"pass\\\\word"' in profile
    assert 'Домашняя сеть' not in profile


def test_wifi_password_accepts_raw_wpa_psk_and_rejects_short_value():
    validate_wifi_password("a" * 64)

    with pytest.raises(ValueError, match="8–63"):
        validate_wifi_password("short")


def test_wireless_interface_discovery_ignores_invalid_names():
    output = (
        "phy#0\n"
        "\tInterface wlan0\n"
        "\t\tifindex 5\n"
        "\t\ttype managed\n"
        "\tInterface bad/name\n"
        "\t\ttype managed\n"
        "\tInterface p2p0\n"
        "\t\ttype P2P-client\n"
    )

    assert wireless_interfaces(output) == ["wlan0"]


def test_wifi_settings_are_stored_separately_and_queue_network_apply(tmp_path):
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir()
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )
    secrets = tmp_path / "data" / "secrets"
    runtime = tmp_path / "run"
    gateway = Gateway(
        config_path,
        secrets,
        runtime,
        runtime / "asterisk.conf",
        watchdog_socket=runtime / "modem.sock",
        cdr_dir=tmp_path / "cdr",
        logs_dir=tmp_path / "logs",
        hardware_path=tmp_path / "hardware.yaml",
        runner=lambda args, **kwargs: subprocess.CompletedProcess(args, 0, "", ""),
    )
    config["system"]["network"] = {
        "wifi_enabled": True,
        "wifi_ssid": "test network",
    }

    gateway.save_network_settings(config, password="valid-password")

    assert (secrets / "wifi.psk").read_bytes() == b"valid-password"
    assert "valid-password" not in config_path.read_text(encoding="utf-8")
    assert (runtime / "network-apply.request").exists()
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["system"]["network"]["wifi_enabled"] is True
    assert saved["system"]["network"]["wifi_ssid"] == "test network"


def test_prepare_writes_wifi_profile_before_networkd_start(tmp_path, monkeypatch):
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir()
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["system"]["network"] = {
        "wifi_enabled": True,
        "wifi_ssid": "test network",
    }
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )
    secrets = tmp_path / "data" / "secrets"
    secrets.mkdir()
    (secrets / "wifi.psk").write_text("valid-password", encoding="utf-8")
    runtime = tmp_path / "run"
    networkd = tmp_path / "network"
    monkeypatch.setattr(network_apply, "CONFIG_PATH", config_path)
    monkeypatch.setattr(network_apply, "SECRETS_DIR", secrets)
    monkeypatch.setattr(network_apply, "RUNTIME_DIR", runtime)
    monkeypatch.setattr(network_apply, "NETWORKD_DIR", networkd)
    monkeypatch.setattr(
        network_apply, "ETHERNET_CONFIG", networkd / "00-gsmgw-ethernet.network"
    )
    monkeypatch.setattr(
        network_apply, "WIRELESS_CONFIG", networkd / "00-gsmgw-wireless.network"
    )
    monkeypatch.setattr(network_apply, "_wifi_interfaces", lambda: ["wlan0"])
    monkeypatch.setattr(network_apply, "_write_status", lambda **kwargs: None)

    network_apply._prepare()

    profile = (runtime / "wpa_supplicant-wlan0.conf").read_text(
        encoding="utf-8"
    )
    assert "ssid=" + b"test network".hex() in profile
    assert 'psk="valid-password"' in profile
    assert (networkd / "00-gsmgw-ethernet.network").is_file()
    assert (networkd / "00-gsmgw-wireless.network").is_file()


def test_prepare_writes_wired_hostname_when_wifi_is_disabled(tmp_path, monkeypatch):
    config_path = tmp_path / "data" / "config.yaml"
    config_path.parent.mkdir()
    config = deepcopy(load_config(ROOT / "config.yaml"))
    config["system"]["hostname"] = "OfficeGateway"
    config_path.write_text(
        yaml.safe_dump(config, allow_unicode=True), encoding="utf-8"
    )
    networkd = tmp_path / "network"
    monkeypatch.setattr(network_apply, "CONFIG_PATH", config_path)
    monkeypatch.setattr(network_apply, "RUNTIME_DIR", tmp_path / "run")
    monkeypatch.setattr(network_apply, "NETWORKD_DIR", networkd)
    monkeypatch.setattr(
        network_apply, "ETHERNET_CONFIG", networkd / "00-gsmgw-ethernet.network"
    )
    monkeypatch.setattr(
        network_apply, "WIRELESS_CONFIG", networkd / "00-gsmgw-wireless.network"
    )
    monkeypatch.setattr(network_apply, "_write_status", lambda **kwargs: None)

    network_apply._prepare()

    ethernet = (networkd / "00-gsmgw-ethernet.network").read_text(encoding="ascii")
    assert "Hostname=OfficeGateway" in ethernet
    assert not (networkd / "00-gsmgw-wireless.network").exists()
