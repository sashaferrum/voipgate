"""Подготовка конфигурации Asterisk в tmpfs перед запуском службы."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

import yaml

from gsmgw.core.asterisk import generate_asterisk_configs
from gsmgw.core.config import load_config, load_hardware

CONFIG_PATH = Path(os.environ.get("GSMGW_CONFIG", "/data/gsmgw/config.yaml"))
PASSWORDS_PATH = Path(
    os.environ.get("GSMGW_SECRETS", "/data/gsmgw/secrets")
) / "sip-passwords.yaml"
RUNTIME_DIR = Path(os.environ.get("GSMGW_RUNTIME", "/run/gsmgw")) / "asterisk"

_ASTERISK_CONFIG = """\
[directories]
astetcdir => /run/gsmgw/asterisk
astmoddir => /usr/lib/asterisk/modules
astvarlibdir => /var/lib/asterisk
astdbdir => /run/gsmgw/astdb
astkeydir => /var/lib/asterisk/keys
astdatadir => /var/lib/asterisk
astagidir => /var/lib/asterisk/agi-bin
astspooldir => /run/gsmgw/spool
astrundir => /run/asterisk
astlogdir => /run/gsmgw

[options]
runuser = asterisk
rungroup = asterisk
nocolor = yes
"""

_LOGGER_CONFIG = """\
[general]
dateformat = %F %T

[logfiles]
console => notice,warning,error,security
"""

_MODULES_CONFIG = """\
[modules]
autoload = yes
"""

_CDR_CONFIG = """\
[general]
enable = yes
unanswered = yes
congestion = yes

[csv]
accountlogs = no
loguniqueid = yes
"""


def _load_passwords(path: Path) -> dict[str, str]:
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise RuntimeError(f"Не удалось прочитать пароли SIP: {exc}") from exc
    try:
        passwords: Any = yaml.safe_load(content) or {}
    except yaml.YAMLError as exc:
        raise RuntimeError(f"Некорректный файл паролей SIP: {exc}") from exc
    if not isinstance(passwords, dict) or any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in passwords.items()
    ):
        raise RuntimeError("Некорректный файл паролей SIP.")
    return passwords


def _write_atomic(path: Path, contents: bytes) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(contents)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o640)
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


def _load_power_states(path: Path, hardware_path: Path) -> dict[str, bool]:
    """Состояние питания модемов так же, как его определяет watchdog при старте."""
    names = ("modem1", "modem2")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(saved, dict) or set(saved) != set(names)
                or any(type(saved[name]) is not bool for name in names)):
            raise ValueError("некорректное состояние питания")
        return saved
    except FileNotFoundError:
        pass
    except OSError:
        # Не удалось прочитать: драйвер запускается, лишь шум в журнале хуже недоступных модемов
        return dict.fromkeys(names, True)
    except (ValueError, UnicodeError):
        return dict.fromkeys(names, False)
    try:
        hardware = load_hardware(hardware_path)
    except (OSError, ValueError):
        return dict.fromkeys(names, True)
    return {
        name: hardware["modems"][name]["power"]["default_state"] == "on"
        for name in names
    }


def generate_runtime_configs() -> None:
    config = load_config(CONFIG_PATH)
    passwords = _load_passwords(PASSWORDS_PATH)
    active_extensions = {
        subscriber["extension"]
        for subscriber in config["subscribers"]
        if subscriber["enabled"]
    }
    active_passwords = {
        extension: password
        for extension, password in passwords.items()
        if extension in active_extensions
    }
    powered = _load_power_states(
        CONFIG_PATH.parent / "modem-power.json", CONFIG_PATH.parent / "hardware.yaml"
    )
    generated = generate_asterisk_configs(config, active_passwords, powered=powered)
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True, mode=0o750)
    for directory in ("astdb", "spool", "cdr-csv"):
        (RUNTIME_DIR.parent / directory).mkdir(exist_ok=True, mode=0o750)
    for directory in ("dictate", "tmp", "voicemail", "system", "monitor", "recording", "meetme"):
        (RUNTIME_DIR.parent / "spool" / directory).mkdir(exist_ok=True, mode=0o750)
    files = {
        "asterisk.conf": _ASTERISK_CONFIG,
        "cdr.conf": _CDR_CONFIG,
        "logger.conf": _LOGGER_CONFIG,
        "modules.conf": _MODULES_CONFIG,
        **generated,
    }
    for filename, contents in files.items():
        _write_atomic(RUNTIME_DIR / filename, contents.encode("utf-8"))


def main() -> int:
    try:
        generate_runtime_configs()
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Не удалось подготовить конфигурацию Asterisk: {exc}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
