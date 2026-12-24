"""Root helper for applying the persisted Wi-Fi routing selection."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from gsmgw.core.config import validate_config
from gsmgw.network import (
    render_ethernet_network,
    render_wireless_network,
    render_wpa_supplicant_config,
    wireless_interfaces,
)

LOG = logging.getLogger("gsmgw.network")
CONFIG_PATH = Path(os.environ.get("GSMGW_CONFIG", "/data/gsmgw/config.yaml"))
SECRETS_DIR = Path(os.environ.get("GSMGW_SECRETS", "/data/gsmgw/secrets"))
RUNTIME_DIR = Path(os.environ.get("GSMGW_RUNTIME", "/run/gsmgw"))
NETWORKD_DIR = Path("/run/systemd/network")
ETHERNET_CONFIG = NETWORKD_DIR / "00-gsmgw-ethernet.network"
WIRELESS_CONFIG = NETWORKD_DIR / "00-gsmgw-wireless.network"
_INTERFACE_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,14}\Z")


def _run(arguments: list[str], *, check: bool = True, timeout: int = 20) -> str:
    try:
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if check:
            raise RuntimeError(f"{arguments[0]}: {exc}") from exc
        return ""
    output = result.stdout.strip()
    if check and result.returncode:
        detail = result.stderr.strip()
        raise RuntimeError(
            f"{arguments[0]} завершилась с кодом {result.returncode}"
            + (f": {detail}" if detail else "")
        )
    return output


def _write_atomic(path: Path, contents: bytes, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _load_settings() -> tuple[bool, str | None, str]:
    try:
        config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise RuntimeError(f"Не удалось прочитать конфигурацию сети: {exc}") from exc
    if not isinstance(config, dict):
        raise RuntimeError("Конфигурация сети должна быть YAML-объектом.")
    validate_config(config)
    system = config.get("system", {})
    network = system.get("network", {})
    return (
        bool(network.get("wifi_enabled", False)),
        network.get("wifi_ssid"),
        system.get("hostname", "VOIG"),
    )


def _wifi_interfaces() -> list[str]:
    output = _run(["iw", "dev"], check=False)
    return wireless_interfaces(output)


def _ethernet_interfaces() -> list[str]:
    interfaces = []
    for path in Path("/sys/class/net").iterdir():
        if path.name == "lo" or not _INTERFACE_NAME.fullmatch(path.name):
            continue
        try:
            link_type = (path / "type").read_text(encoding="ascii").strip()
        except OSError:
            continue
        if link_type == "1" and not (path / "wireless").exists():
            interfaces.append(path.name)
    return sorted(interfaces)


def _write_network_files(wifi_enabled: bool, hostname: str) -> None:
    _write_atomic(
        ETHERNET_CONFIG,
        render_ethernet_network(wifi_enabled, hostname).encode("ascii"),
        0o644,
    )
    if wifi_enabled:
        _write_atomic(
            WIRELESS_CONFIG,
            render_wireless_network(hostname).encode("ascii"),
            0o644,
        )
    else:
        WIRELESS_CONFIG.unlink(missing_ok=True)


def _read_wifi_password() -> str | None:
    try:
        return (SECRETS_DIR / "wifi.psk").read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _write_wpa_profile(interface: str, ssid: str, password: str) -> Path:
    if not _INTERFACE_NAME.fullmatch(interface):
        raise RuntimeError("Обнаружено недопустимое имя Wi-Fi-интерфейса.")
    path = RUNTIME_DIR / f"wpa_supplicant-{interface}.conf"
    rendered = render_wpa_supplicant_config(ssid, password)
    _write_atomic(path, rendered.encode("utf-8"), 0o600)
    return path


def _write_status(
    *,
    wifi_enabled: bool,
    ssid: str | None,
    state: str,
    message: str,
    interface: str | None = None,
) -> None:
    route_interfaces = set()
    for family in ("-4", "-6"):
        output = _run(
            ["ip", family, "route", "show", "default"],
            check=False,
            timeout=3,
        )
        for line in output.splitlines():
            parts = line.split()
            if "dev" in parts:
                index = parts.index("dev")
                if index + 1 < len(parts):
                    route_interfaces.add(parts[index + 1])
    state_data: dict[str, Any] = {
        "wifi_enabled": wifi_enabled,
        "wifi_ssid": ssid,
        "wifi_interface": interface,
        "default_route_interfaces": sorted(route_interfaces),
        "state": state,
        "message": message,
        "updated_at": int(time.time()),
    }
    try:
        import grp

        group_id = grp.getgrnam("asterisk").gr_gid
    except (ImportError, KeyError):
        group_id = -1
    data = (json.dumps(state_data, ensure_ascii=True) + "\n").encode("utf-8")
    path = RUNTIME_DIR / "network-state.json"
    _write_atomic(path, data, 0o640)
    if group_id >= 0:
        os.chown(path, 0, group_id)


def _reconfigure_links(interfaces: list[str]) -> None:
    _run(["networkctl", "reload"])
    for interface in interfaces:
        _run(["networkctl", "reconfigure", interface], check=False, timeout=10)


def _supplicant_action(interface: str, action: str) -> None:
    if not _INTERFACE_NAME.fullmatch(interface):
        raise RuntimeError("Обнаружено недопустимое имя Wi-Fi-интерфейса.")
    _run(["systemctl", action, f"wpa_supplicant@{interface}.service"], timeout=30)


def _wifi_has_default_route(interface: str) -> bool:
    for family in ("-4", "-6"):
        output = _run(
            ["ip", family, "route", "show", "default"],
            check=False,
            timeout=3,
        )
        for line in output.splitlines():
            parts = line.split()
            if "dev" in parts:
                index = parts.index("dev")
                if index + 1 < len(parts) and parts[index + 1] == interface:
                    return True
    return False


def _wait_for_wifi_route(interface: str, timeout: int = 15) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _wifi_has_default_route(interface):
            return True
        time.sleep(1)
    return _wifi_has_default_route(interface)


def _remove_wifi_profiles() -> None:
    for path in RUNTIME_DIR.glob("wpa_supplicant-*.conf"):
        path.unlink(missing_ok=True)


def _apply() -> None:
    wifi_enabled, ssid, hostname = _load_settings()
    interfaces = _wifi_interfaces()
    ethernet = _ethernet_interfaces()

    if not wifi_enabled:
        _remove_wifi_profiles()
        if interfaces:
            _supplicant_action(interfaces[0], "stop")
        _write_network_files(False, hostname)
        _reconfigure_links(ethernet + interfaces)
        _write_status(
            wifi_enabled=False,
            ssid=ssid,
            state="wired",
            message="Wi-Fi выключен; используется проводной маршрут.",
        )
        return

    _write_network_files(True, hostname)
    try:
        _reconfigure_links(ethernet + interfaces)
        if not interfaces:
            raise RuntimeError("Wi-Fi-интерфейс не обнаружен.")
        password = _read_wifi_password()
        if password is None:
            raise RuntimeError("Не задан пароль Wi-Fi; введите его в веб-интерфейсе.")
        _write_wpa_profile(interfaces[0], ssid or "", password)
        _supplicant_action(interfaces[0], "restart")
        connected = _wait_for_wifi_route(interfaces[0])
        if connected:
            _write_status(
                wifi_enabled=True,
                ssid=ssid,
                interface=interfaces[0],
                state="connected",
                message="Исходящий маршрут установлен через Wi-Fi.",
            )
        else:
            _write_status(
                wifi_enabled=True,
                ssid=ssid,
                interface=interfaces[0],
                state="disconnected",
                message=(
                    "Wi-Fi не получил маршрут по умолчанию. "
                    "Проводной интернет не используется."
                ),
            )
    except (OSError, RuntimeError, ValueError) as exc:
        _write_status(
            wifi_enabled=True,
            ssid=ssid,
            interface=interfaces[0] if interfaces else None,
            state="error",
            message=str(exc),
        )
        raise


def _prepare() -> None:
    wifi_enabled, ssid, hostname = _load_settings()
    if not wifi_enabled:
        _write_network_files(False, hostname)
        _remove_wifi_profiles()
        _write_status(
            wifi_enabled=False,
            ssid=ssid,
            state="wired",
            message="Wi-Fi выключен; используется проводное подключение.",
        )
        return

    _write_network_files(True, hostname)
    interfaces = _wifi_interfaces()
    password = _read_wifi_password()
    if interfaces and password is not None and ssid:
        _write_wpa_profile(interfaces[0], ssid, password)
        state = "prepared"
        message = "Конфигурация Wi-Fi подготовлена."
    else:
        state = "error"
        message = (
            "Не найден Wi-Fi-интерфейс."
            if not interfaces
            else "Для включённого Wi-Fi отсутствуют SSID или пароль."
        )
    _write_status(
        wifi_enabled=True,
        ssid=ssid,
        interface=interfaces[0] if interfaces else None,
        state=state,
        message=message,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Применить сетевые настройки GSMGW")
    parser.add_argument("phase", choices=("prepare", "apply"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    try:
        if args.phase == "prepare":
            _prepare()
        else:
            _apply()
    except (OSError, RuntimeError, ValueError) as exc:
        LOG.error("Не удалось применить сетевые настройки: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
