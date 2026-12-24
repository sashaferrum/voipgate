"""Подготовка профиля Wi-Fi и маршрутизации для systemd-networkd."""

from __future__ import annotations

import re


_INTERFACE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}\Z")
_HEX_PSK = re.compile(r"[0-9A-Fa-f]{64}\Z")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def validate_wifi_ssid(ssid: str) -> None:
    encoded = ssid.encode("utf-8")
    if not 1 <= len(encoded) <= 32 or _CONTROL_CHARS.search(ssid):
        raise ValueError("Имя Wi-Fi должно занимать от 1 до 32 байт.")


def validate_wifi_password(password: str) -> None:
    encoded = password.encode("utf-8")
    if _CONTROL_CHARS.search(password) or not (
        8 <= len(encoded) <= 63 or _HEX_PSK.fullmatch(password)
    ):
        raise ValueError(
            "Для WPA/WPA2 требуется пароль длиной 8–63 байта "
            "или 64 шестнадцатеричных символа."
        )


def wireless_interfaces(iw_output: str) -> list[str]:
    interfaces = []
    current = None
    for line in iw_output.splitlines():
        match = re.fullmatch(r"\s*Interface\s+([^\s]+)\s*", line)
        if match:
            name = match.group(1)
            current = name if _INTERFACE_NAME.fullmatch(name) else None
            continue
        mode = re.fullmatch(r"\s+type\s+([^\s]+)\s*", line)
        if current and mode:
            if mode.group(1) == "managed":
                interfaces.append(current)
            current = None
    return interfaces


def render_wpa_supplicant_config(ssid: str, password: str) -> str:
    validate_wifi_ssid(ssid)
    validate_wifi_password(password)
    encoded_ssid = ssid.encode("utf-8").hex()
    psk = (
        password
        if _HEX_PSK.fullmatch(password)
        else '"' + password.replace("\\", "\\\\").replace('"', '\\"') + '"'
    )
    return (
        "ctrl_interface=DIR=/run/wpa_supplicant GROUP=netdev\n"
        "update_config=0\n"
        "network={\n"
        f"    ssid={encoded_ssid}\n"
        f"    psk={psk}\n"
        "    key_mgmt=WPA-PSK\n"
        "}\n"
    )


def _validate_dhcp_hostname(hostname: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,62}\Z", hostname):
        raise ValueError("Недопустимое имя устройства для DHCP.")


def render_ethernet_network(
    wifi_enabled: bool, hostname: str = "VOIG"
) -> str:
    _validate_dhcp_hostname(hostname)
    routing = (
        "UseGateway=no\n"
        "UseRoutes=no\n"
        "UseDNS=no\n"
        if wifi_enabled
        else ""
    )
    ipv6_routing = (
        "UseGateway=no\n"
        "UseRoutePrefix=no\n"
        "UseDNS=no\n"
        if wifi_enabled
        else ""
    )
    return (
        "[Match]\n"
        "Type=ether\n"
        "\n"
        "[Network]\n"
        "DHCP=ipv4\n"
        f"IPv6AcceptRA={'no' if wifi_enabled else 'yes'}\n"
        "LinkLocalAddressing=ipv6\n"
        "IPv6PrivacyExtensions=yes\n"
        "\n"
        "[DHCPv4]\n"
        "RouteMetric=50\n"
        "SendHostname=yes\n"
        f"Hostname={hostname}\n"
        f"{routing}"
        "\n"
        "[IPv6AcceptRA]\n"
        "RouteMetric=50\n"
        f"{ipv6_routing}"
    )


def render_wireless_network(hostname: str = "VOIG") -> str:
    _validate_dhcp_hostname(hostname)
    return (
        "[Match]\n"
        "Type=wlan\n"
        "\n"
        "[Network]\n"
        "DHCP=yes\n"
        "IPv6AcceptRA=yes\n"
        "LinkLocalAddressing=ipv6\n"
        "IPv6PrivacyExtensions=yes\n"
        "\n"
        "[DHCPv4]\n"
        "RouteMetric=100\n"
        "UseMTU=true\n"
        "SendHostname=yes\n"
        f"Hostname={hostname}_wifi\n"
        "\n"
        "[IPv6AcceptRA]\n"
        "RouteMetric=100\n"
    )
