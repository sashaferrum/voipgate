"""Применение правил UFW для подключённых локальных сетей и SIP."""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from gsmgw.core.config import load_config

LOG = logging.getLogger("gsmgw.security")
CONFIG = Path("/data/gsmgw/config.yaml")
SYS_NET = Path("/sys/class/net")
LOCK = Path("/run/lock/gsmgw-firewall.lock")
_IFACE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}\Z")
_TAGS = {
    "gsmgw-ssh",
    "gsmgw-web",
    "gsmgw-sip",
    "gsmgw-rtp",
    "gsmgw-trunk",
}
_LOCAL = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "fc00::/7",
        "fe80::/10",
    )
)


def _run(args: list[str]) -> str:
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{args[0]}: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"{args[0]}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout


def local_networks(addresses: list[dict[str, Any]], interfaces: set[str]) -> list[tuple[str, str]]:
    networks: set[tuple[str, str]] = set()
    for link in addresses:
        name = link.get("ifname")
        if not isinstance(name, str) or name not in interfaces or not _IFACE.fullmatch(name):
            continue
        if "UP" not in link.get("flags", []):
            continue
        for address in link.get("addr_info", []):
            if address.get("family") not in ("inet", "inet6"):
                continue
            if any(flag in address.get("flags", []) for flag in ("tentative", "dadfailed")):
                continue
            try:
                network = ipaddress.ip_interface(
                    f"{address['local']}/{address['prefixlen']}"
                ).network
            except (ValueError, KeyError, TypeError) as exc:
                raise RuntimeError(f"Некорректный адрес интерфейса {name}: {exc}") from exc
            if any(
                network.version == allowed.version and network.subnet_of(allowed)
                for allowed in _LOCAL
            ):
                networks.add((name, str(network)))
    return sorted(networks)


def physical_interfaces() -> set[str]:
    result = set()
    for path in SYS_NET.iterdir():
        if not _IFACE.fullmatch(path.name) or not (path / "device").exists():
            continue
        try:
            if (path / "type").read_text(encoding="ascii").strip() != "1":
                continue
            properties = (path / "uevent").read_text(encoding="ascii").splitlines()
            device_properties = (path / "device" / "uevent").read_text(
                encoding="ascii"
            ).splitlines()
            if "DEVTYPE=wwan" in properties or any(
                line.lower().startswith("product=2c7c/") for line in device_properties
            ):
                continue
            result.add(path.name)
        except OSError as exc:
            raise RuntimeError(f"Не удалось определить тип интерфейса {path.name}: {exc}") from exc
    return result


def desired_rules(config: dict[str, Any], networks: list[tuple[str, str]]) -> set[tuple[str, ...]]:
    sip = config["sip"]
    web_port = config["system"]["web"]["port"]
    if sip["tls_port"] in (22, web_port) or web_port == 22:
        raise ValueError("Порты SSH, веб-интерфейса и SIP-TLS должны различаться.")
    rules = {
        ("allow", f"{sip['tls_port']}/tcp", "comment", "gsmgw-sip"),
        ("allow", f"{sip['rtp_start']}:{sip['rtp_end']}/udp", "comment", "gsmgw-rtp"),
    }
    for line in config.get("virtual_numbers", {}).values():
        if not line["enabled"] or line["transport"] == "tls":
            continue
        for source in line["source_addresses"]:
            rules.add(
                (
                    "allow",
                    "in",
                    "from",
                    source,
                    "to",
                    "any",
                    "port",
                    "5060",
                    "proto",
                    line["transport"],
                    "comment",
                    "gsmgw-trunk",
                )
            )
    for interface, network in networks:
        for port, tag in ((22, "gsmgw-ssh"), (web_port, "gsmgw-web")):
            rules.add((
                "allow", "in", "on", interface, "from", network, "to", "any",
                "port", str(port), "proto", "tcp", "comment", tag,
            ))
    return rules


def existing_rules(output: str) -> set[tuple[str, ...]]:
    managed = set()
    for line in output.splitlines():
        if not line.startswith("ufw "):
            continue
        parts = shlex.split(line)
        if parts[-2:-1] == ["comment"] and parts[-1] in _TAGS:
            managed.add(tuple(parts[1:]))
        else:
            raise RuntimeError(
                "Обнаружено стороннее правило UFW; "
                "проверьте и удалите его вручную перед настройкой защиты: " + line
            )
    return managed


def check_client(client: str, networks: list[tuple[str, str]]) -> None:
    try:
        address = ipaddress.ip_address(client)
    except ValueError as exc:
        raise ValueError("Некорректный адрес SSH-клиента.") from exc
    routes = json.loads(_run(["ip", f"-{address.version}", "-j", "route", "get", str(address)]))
    if not routes or not any(
        interface == routes[0].get("dev") and address in ipaddress.ip_network(network)
        for interface, network in networks
    ):
        raise RuntimeError(
            "Текущий SSH-клиент не входит в обнаруженную локальную сеть; "
            "UFW не включён, чтобы сохранить доступ."
        )


def apply(client: str | None = None) -> None:
    config = load_config(CONFIG)
    addresses = json.loads(_run(["ip", "-j", "address", "show"]))
    networks = local_networks(addresses, physical_interfaces())
    if client:
        check_client(client, networks)
    desired = desired_rules(config, networks)
    existing = existing_rules(_run(["ufw", "show", "added"]))
    for rule in sorted(existing - desired):
        _run(["ufw", "--force", "delete", *rule])
    for rule in sorted(desired - existing):
        _run(["ufw", *rule])
    if existing != desired:
        LOG.info("Правила UFW обновлены; локальных сетей: %d.", len(networks))


def main() -> int:
    import fcntl

    parser = argparse.ArgumentParser(description="Обновить правила UFW шлюза")
    parser.add_argument("--ssh-client", help="проверить доступность текущего SSH-клиента")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        with LOCK.open("w", encoding="ascii") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            apply(args.ssh_client)
    except (OSError, RuntimeError, ValueError, json.JSONDecodeError) as exc:
        LOG.error("Ошибка настройки UFW: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
