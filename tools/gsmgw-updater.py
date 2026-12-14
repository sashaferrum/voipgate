#!/usr/bin/python3
"""Привилегированное обновление приложения с возвратом предыдущей версии."""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

DATA = Path("/data/gsmgw/update")
DATA_ROOT = Path("/data/gsmgw")
INSTALL = Path("/opt/gsmgw")
RELEASES = Path("/opt/gsmgw-releases")
LIBEXEC = Path("/usr/local/libexec/gsmgw-updater.py")
SYSTEMD = Path("/etc/systemd/system")
ETC = Path("/etc")
SBIN = Path("/usr/local/sbin")
CONFIG = "source.json"
DEFAULT_REPOSITORY_URL = "https://github.com/sashaferrum/voipgate"
DEFAULT_REPOSITORY_BRANCH = "main"
PENDING = "pending.json"
STATUS = "status.json"
BACKUP = "backup.json"
HOST_BACKUP = "host-backup.json"
MANUAL = "manual-recovery.json"
TIMER = "gsmgw-update-rollback.timer"
URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?\Z")
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")
DATA_FILES = (
    "config.yaml", "hardware.yaml", "secrets/sip-passwords.yaml", "secrets/server.crt",
    "secrets/server.key", "secrets/ca.crt", "secrets/ca.key", "secrets/ami-password",
    "secrets/wifi.psk", "secrets/admin.json", "secrets/web-session.key",
)
UNIT_SUFFIXES = {".service", ".socket", ".timer", ".path", ".mount"}
GUARD_FILES = {
    "gsmgw-update.service", "gsmgw-update-recover.service",
    "gsmgw-update-rollback.service", "gsmgw-update-rollback.timer",
}
HOST_CONFIGS = {
    "gsmgw-journald.conf": "systemd/journald.conf.d/99-gsmgw.conf",
    "gsmgw-fail2ban.local": "fail2ban/fail2ban.d/99-gsmgw.local",
    "gsmgw-fail2ban-retention.local": "fail2ban/fail2ban.d/98-gsmgw-retention.local",
    "gsmgw-fail2ban-service.conf": "systemd/system/fail2ban.service.d/gsmgw.conf",
    "gsmgw-jails.local": "fail2ban/jail.d/99-gsmgw.local",
    "gsmgw-tls.conf": "fail2ban/filter.d/gsmgw-tls.conf",
    "gsmgw-chrony.conf": "systemd/system/chrony.service.d/gsmgw.conf",
    "gsmgw-web-storage.conf": "systemd/system/gsmgw-web.service.d/gsmgw-storage.conf",
    "gsmgw-logrotate.conf": "systemd/system/logrotate.service.d/gsmgw.conf",
    "gsmgw-hardware-monitor.conf": "systemd/system/armbian-hardware-monitor.service.d/gsmgw.conf",
    "wpa_supplicant@.service.d/gsmgw.conf": "systemd/system/wpa_supplicant@.service.d/gsmgw.conf",
}


class UpdateError(Exception):
    pass


def command(args: list[str], *, cwd: Path | None = None, timeout: int = 120,
            env_extra: dict[str, str] | None = None) -> str:
    env = os.environ.copy()
    env.update(GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", HOME="/root")
    if env_extra:
        env.update(env_extra)
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, text=True, capture_output=True, timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpdateError(f"{args[0]}: {exc}") from exc
    if result.returncode:
        raise UpdateError(f"{args[0]}: {result.stderr.strip() or result.stdout.strip() or result.returncode}")
    return result.stdout.strip()


def directory() -> int:
    fd = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise UpdateError("Каталог обновлений должен принадлежать root и иметь права 0700.")
    return fd


def read_json(fd: int, name: str, *, missing_ok: bool = True) -> dict:
    try:
        file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        if not missing_ok:
            raise
        return {}
    with os.fdopen(file_fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise UpdateError(f"Недопустимые владелец или права файла {name}.")
        value = json.load(stream)
    if not isinstance(value, dict):
        raise UpdateError(f"Некорректный файл {name}.")
    return value


def write_json(fd: int, name: str, value: dict) -> None:
    temporary = f".{name}.{os.getpid()}"
    file_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        with os.fdopen(file_fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=fd, dst_dir_fd=fd)
        os.fsync(fd)
    finally:
        try:
            os.unlink(temporary, dir_fd=fd)
        except FileNotFoundError:
            pass


def remove_file(fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=fd)
    except FileNotFoundError:
        return
    os.fsync(fd)


@contextlib.contextmanager
def data_directories():
    root = os.open(DATA_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        secret = os.open("secrets", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root)
        try:
            yield root, secret
        finally:
            os.close(secret)
    finally:
        os.close(root)


def save_data(fd: int) -> None:
    snapshot = {}
    total = 0
    with data_directories() as (root, secret):
        for path in DATA_FILES:
            parent, name = (secret, path.removeprefix("secrets/")) if path.startswith("secrets/") else (root, path)
            try:
                file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            except FileNotFoundError:
                if path in ("config.yaml", "hardware.yaml", "secrets/admin.json", "secrets/web-session.key"):
                    raise UpdateError(f"Обязательный файл {path} отсутствует.")
                snapshot[path] = None
                continue
            with os.fdopen(file_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    raise UpdateError(f"{path}: требуется обычный файл.")
                content = stream.read(10 * 1024 * 1024 + 1)
                total += len(content)
                if len(content) > 10 * 1024 * 1024 or total > 20 * 1024 * 1024:
                    raise UpdateError("Размер настроек и секретов превышает допустимый для резервной копии.")
                snapshot[path] = {
                    "data": base64.b64encode(content).decode("ascii"),
                    "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid,
                }
    write_json(fd, BACKUP, snapshot)


def restore_data(fd: int) -> None:
    snapshot = read_json(fd, BACKUP)
    if set(snapshot) != set(DATA_FILES):
        raise UpdateError("Резервная копия настроек отсутствует или повреждена.")
    with data_directories() as (root, secret):
        for path in DATA_FILES:
            parent, name = (secret, path.removeprefix("secrets/")) if path.startswith("secrets/") else (root, path)
            entry = snapshot[path]
            if entry is None:
                remove_file(parent, name)
                continue
            if not isinstance(entry, dict) or set(entry) != {"data", "mode", "uid", "gid"}:
                raise UpdateError(f"Повреждена резервная копия {path}.")
            content = base64.b64decode(entry["data"], validate=True)
            temporary = f".gsmgw-restore-{secrets.token_hex(8)}"
            file_fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            try:
                with os.fdopen(file_fd, "wb") as stream:
                    stream.write(content)
                    stream.flush()
                    os.fchown(stream.fileno(), entry["uid"], entry["gid"])
                    os.fchmod(stream.fileno(), entry["mode"])
                    os.fsync(stream.fileno())
                os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            finally:
                try:
                    os.unlink(temporary, dir_fd=parent)
                except FileNotFoundError:
                    pass


@contextlib.contextmanager
def locked(fd: int, *, blocking: bool = True):
    import fcntl

    lock_fd = os.open("lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=fd)
    try:
        info = os.fstat(lock_fd)
        if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
            raise UpdateError("Некорректные права блокировки обновления.")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise UpdateError("Обновление или восстановление уже выполняется.") from exc
        yield
    finally:
        os.close(lock_fd)


def source(fd: int) -> tuple[str, str]:
    try:
        data = read_json(fd, CONFIG, missing_ok=False)
    except FileNotFoundError:
        data = {"url": DEFAULT_REPOSITORY_URL, "branch": DEFAULT_REPOSITORY_BRANCH}
    url, branch = data.get("url"), data.get("branch")
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise UpdateError("Адрес публичного репозитория GitHub не настроен или некорректен.")
    if (not isinstance(branch, str) or not BRANCH.fullmatch(branch)
            or ".." in branch or "//" in branch or branch.endswith((".", "/", ".lock"))
            or "/." in branch or "@{" in branch):
        raise UpdateError("Ветка обновлений не настроена или некорректна.")
    return url, branch


def installed_revision() -> str | None:
    if INSTALL.is_symlink():
        try:
            current = INSTALL.resolve(strict=True)
        except OSError as exc:
            raise UpdateError(f"Не удалось определить установленную версию: {exc}") from exc
        if current.parent != RELEASES:
            raise UpdateError("Текущая версия находится вне каталога версий.")
        match = re.fullmatch(r"v-([a-f0-9]{40,64})-[a-f0-9]{8}", current.name)
        if not match:
            raise UpdateError("Не удалось определить commit установленной версии.")
        return match.group(1)
    if (INSTALL / ".git").exists():
        revision = command(["git", "-C", str(INSTALL), "rev-parse", "HEAD"], timeout=10)
        if re.fullmatch(r"[a-f0-9]{40,64}", revision):
            return revision
        raise UpdateError("Некорректный commit установленной версии.")
    return None


def remote_revision(url: str, branch: str) -> str:
    ref = f"refs/heads/{branch}"
    output = command(
        ["git", "ls-remote", "--exit-code", "--heads", "--", url, ref],
        timeout=30,
    )
    revisions = []
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1] == ref:
            revisions.append(fields[0])
    if len(revisions) != 1 or not re.fullmatch(r"[a-f0-9]{40,64}", revisions[0]):
        raise UpdateError("Не удалось определить commit ветки обновлений.")
    return revisions[0]


def update_available(fd: int) -> bool:
    local = installed_revision()
    if local is None:
        return True
    url, branch = source(fd)
    return local != remote_revision(url, branch)


def current_boot_id() -> str | None:
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return value if re.fullmatch(r"[a-fA-F0-9-]{36}", value) else None


def verify_guard() -> None:
    pairs = [(INSTALL / "tools/gsmgw-updater.py", LIBEXEC)]
    for name in ("gsmgw-update.service", "gsmgw-update-recover.service",
                 "gsmgw-update-rollback.service", "gsmgw-update-rollback.timer"):
        pairs.append((INSTALL / "systemd" / name, SYSTEMD / name))
    pairs.append((INSTALL / "systemd/gsmgw-update-watchdog.conf",
                  SYSTEMD / "gsmgw-watchdog.service.d/gsmgw-update.conf"))
    for expected, installed in pairs:
        if normalized(expected.read_bytes()) != normalized(installed.read_bytes()):
            raise UpdateError(f"Защита обновления отличается от установленной версии: {installed}.")
    command(["systemctl", "is-active", "--quiet", "gsmgw-update-recover.service"])


def sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def sync_tree(path: Path) -> None:
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            item = Path(root) / name
            if not item.is_symlink():
                with item.open("rb") as stream:
                    os.fsync(stream.fileno())
        sync_dir(Path(root))


def tree_size(path: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = [name for name in dirs if name not in (".git", ".venv", "venv", "__pycache__")]
        for name in files:
            item = Path(root) / name
            if not item.is_symlink() and item.suffix != ".pyc":
                total += item.stat().st_size
    return total


def require_space(required: int) -> None:
    if shutil.disk_usage(RELEASES).free < required:
        raise UpdateError("Недостаточно места для обновления и безопасного запаса на карте.")


def prune_releases(keep: set[str]) -> None:
    for path in RELEASES.iterdir():
        release = re.fullmatch(r"v-[a-f0-9]{40,64}-[a-f0-9]{8}", path.name)
        download = re.fullmatch(r"download-[a-z0-9_]{8}", path.name)
        if path.name in keep or not (release or download):
            continue
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0:
            continue
        marker = path / (".gsmgw-release" if release else ".gsmgw-download")
        try:
            marker_fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            continue
        with os.fdopen(marker_fd, "rb") as stream:
            marker_info = os.fstat(stream.fileno())
            expected = b"gsmgw-release-v1\n" if release else b"gsmgw-download-v1\n"
            if marker_info.st_uid != 0 or not stat.S_ISREG(marker_info.st_mode) or stream.read(32) != expected:
                continue
        shutil.rmtree(path)
    sync_dir(RELEASES)


def same_files(left: Path, right: Path, *, ignored: frozenset[str] = frozenset()) -> bool:
    def files(path: Path) -> dict[str, tuple[str, str]]:
        if not path.is_dir() or path.is_symlink():
            raise UpdateError(f"Нет каталога для сравнения: {path}")
        result = {}
        for item in path.rglob("*"):
            relative = item.relative_to(path)
            if relative.parts[0] in ignored or "__pycache__" in item.parts or item.suffix == ".pyc":
                continue
            name = str(relative)
            if item.is_symlink():
                result[name] = ("link", os.readlink(item))
            elif item.is_file():
                result[name] = ("file", hashlib.sha256(normalized(item.read_bytes())).hexdigest())
        return result
    return files(left) == files(right)


def managed_targets(old: Path, new: Path) -> dict[str, tuple[Path, Path, Path, int, bool]]:
    result = {}
    unit_names = set()
    for root in (old, new):
        directory = root / "systemd"
        if not directory.is_dir():
            raise UpdateError(f"Отсутствует каталог системных служб: {directory}")
        unit_names.update(
            item.name for item in directory.iterdir()
            if item.suffix in UNIT_SUFFIXES and (
                item.name.startswith("gsmgw-") or item.name in ("asterisk.service", "var-log.mount")
            ) and item.name != "gsmgw-watchdog-image.service"
        )
    for name in sorted(unit_names):
        result[f"unit:{name}"] = (old / "systemd" / name, new / "systemd" / name,
                                   SYSTEMD / name, 0o644, name in GUARD_FILES)
    for name, target in HOST_CONFIGS.items():
        result[f"config:{name}"] = (old / "systemd" / name, new / "systemd" / name,
                                     ETC / target, 0o644, False)
    result["watchdog-guard"] = (
        old / "systemd/gsmgw-update-watchdog.conf", new / "systemd/gsmgw-update-watchdog.conf",
        SYSTEMD / "gsmgw-watchdog.service.d/gsmgw-update.conf", 0o644, True,
    )
    result["updater"] = (old / "tools/gsmgw-updater.py", new / "tools/gsmgw-updater.py", LIBEXEC, 0o755, True)
    result["modem-setup"] = (old / "tools/gsmgw-modem-setup.sh", new / "tools/gsmgw-modem-setup.sh",
                              SBIN / "gsmgw-modem-setup", 0o755, False)
    return result


def regular_bytes(path: Path) -> bytes | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise UpdateError(f"Ожидался обычный файл: {path}")
    return path.read_bytes()


def normalized(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def equal_contents(left: bytes | None, right: bytes | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return normalized(left) == normalized(right)


def host_changes(old: Path, new: Path) -> tuple[dict, list[str], list[str]]:
    backup = {}
    early, late = [], []
    for key, (old_source, new_source, target, _mode, is_guard) in managed_targets(old, new).items():
        old_content, new_content = regular_bytes(old_source), regular_bytes(new_source)
        if equal_contents(old_content, new_content):
            continue
        current = regular_bytes(target)
        if equal_contents(current, new_content):
            continue
        if current is not None and not equal_contents(current, old_content):
            raise UpdateError(f"Системный файл изменён вручную: {target}; обновление остановлено.")
        if current is None:
            backup[key] = None
        else:
            info = target.stat()
            backup[key] = {"data": base64.b64encode(current).decode("ascii"),
                           "mode": stat.S_IMODE(info.st_mode), "uid": info.st_uid, "gid": info.st_gid}
        (late if is_guard else early).append(key)
    return backup, early, late


def replace_host(target: Path, content: bytes | None, mode: int, uid: int = 0, gid: int = 0) -> None:
    if content is None:
        try:
            target.unlink()
        except FileNotFoundError:
            return
        sync_dir(target.parent)
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".gsmgw-update-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchown(stream.fileno(), uid, gid)
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(temporary, target)
        sync_dir(target.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def install_host(old: Path, new: Path, keys: list[str]) -> None:
    mapping = managed_targets(old, new)
    for key in keys:
        _old_source, new_source, target, mode, _guard = mapping[key]
        replace_host(target, regular_bytes(new_source), mode)


def refresh_units(old: Path, new: Path, keys: list[str]) -> None:
    mapping = managed_targets(old, new)
    core = {"gsmgw-watchdog.service", "gsmgw-configgen.service", "asterisk.service", "gsmgw-web.service"}
    for key in keys:
        if not key.startswith("unit:"):
            continue
        name = key.removeprefix("unit:")
        old_source, new_source = mapping[key][:2]
        content = regular_bytes(new_source)
        if content is None:
            continue
        if regular_bytes(old_source) is None:
            is_template = "@." in name
            has_default_instance = re.search(rb"(?m)^\s*DefaultInstance\s*=", content)
            if re.search(rb"(?m)^\s*\[Install\]\s*$", content) and (not is_template or has_default_instance):
                command(["systemctl", "enable", "--now", name], timeout=120)
        elif name not in core and not name.endswith(".mount") and name not in (
            "gsmgw-network-prepare.service", "gsmgw-network-apply.service",
        ):
            command(["systemctl", "try-restart", name], timeout=120)
    if any(key.startswith("config:gsmgw-fail2ban") or key in
           ("config:gsmgw-jails.local", "config:gsmgw-tls.conf") for key in keys):
        command(["systemctl", "try-reload-or-restart", "fail2ban.service"], timeout=120)


def restore_host(fd: int, old: Path, new: Path) -> bool:
    data = read_json(fd, HOST_BACKUP)
    mapping = managed_targets(old, new)
    for key, entry in data.items():
        if key not in mapping:
            raise UpdateError(f"Неизвестный системный файл в резервной копии: {key}")
        target = mapping[key][2]
        if entry is None:
            replace_host(target, None, 0o644)
        elif isinstance(entry, dict) and set(entry) == {"data", "mode", "uid", "gid"}:
            replace_host(target, base64.b64decode(entry["data"], validate=True),
                         entry["mode"], entry["uid"], entry["gid"])
        else:
            raise UpdateError(f"Повреждена резервная копия системного файла {key}.")
    return bool(data)


def switch_to(name: str) -> None:
    if not re.fullmatch(r"[a-z0-9-]+", name):
        raise UpdateError("Некорректное имя сохранённой версии.")
    target = RELEASES / name
    if not target.is_dir() or target.is_symlink():
        raise UpdateError("Сохранённая версия отсутствует.")
    temporary = INSTALL.parent / ".gsmgw-update-link"
    if temporary.exists() or temporary.is_symlink():
        temporary.unlink()
    os.symlink(str(target), temporary)
    os.replace(temporary, INSTALL)
    sync_dir(INSTALL.parent)


def restart() -> None:
    for unit in ("gsmgw-watchdog.service", "gsmgw-configgen.service", "asterisk.service", "gsmgw-web.service"):
        command(["systemctl", "restart", unit], timeout=120)


def repair_data_permissions(data_root: Path | None = None) -> None:
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
        raise UpdateError("Безопасное восстановление прав поддерживается только в Linux.")
    try:
        import grp

        if data_root is None:
            data_root = DATA_ROOT
        group_id = grp.getgrnam("asterisk").gr_gid
        directory_fd = os.open(
            data_root,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
        try:
            os.fchown(directory_fd, 0, group_id)
            os.fchmod(directory_fd, 0o2770)
            config_fd = os.open(
                "config.yaml",
                os.O_RDWR | os.O_NOFOLLOW,
                dir_fd=directory_fd,
            )
            try:
                if not stat.S_ISREG(os.fstat(config_fd).st_mode):
                    raise UpdateError("/data/gsmgw/config.yaml должен быть обычным файлом.")
                os.fchown(config_fd, 0, group_id)
                os.fchmod(config_fd, 0o660)
                os.fsync(config_fd)
            finally:
                os.close(config_fd)
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except (OSError, KeyError) as exc:
        raise UpdateError(f"Не удалось восстановить права /data/gsmgw: {exc}") from exc


def restore(fd: int, *, boot: bool, manual: bool = False) -> bool:
    record = MANUAL if manual else PENDING
    pending = read_json(fd, record)
    if not pending:
        return False
    old = pending.get("previous")
    candidate_name = pending.get("candidate")
    if not isinstance(old, str) or not re.fullmatch(r"[a-z0-9-]+", old):
        raise UpdateError("Повреждена запись о предыдущей версии.")
    if not isinstance(candidate_name, str) or not re.fullmatch(r"v-[a-f0-9]{40,64}-[a-f0-9]{8}", candidate_name):
        raise UpdateError("Повреждена запись о новой версии.")
    candidate = RELEASES / candidate_name
    previous = RELEASES / old
    if old == "original" and INSTALL.is_dir() and not INSTALL.is_symlink() and not previous.exists():
        previous = INSTALL
    if not previous.is_dir() or not candidate.is_dir():
        raise UpdateError("Версии для восстановления отсутствуют.")
    if not boot:
        command(["systemctl", "stop", "gsmgw-web.service"])
    try:
        os.stat(HOST_BACKUP, dir_fd=fd, follow_symlinks=False)
        host_restored = restore_host(fd, previous, candidate)
        restore_data(fd)
        repair_data_permissions()
        if INSTALL.is_dir() and not INSTALL.is_symlink():
            if old != "original" or (RELEASES / old).exists():
                raise UpdateError("Неоднозначное состояние предыдущей версии.")
        else:
            switch_to(old)
        if host_restored:
            command(["systemctl", "daemon-reload"])
        if not boot:
            restart()
    except (OSError, UpdateError, ValueError) as exc:
        if not boot:
            try:
                command(["systemctl", "start", "gsmgw-web.service"])
            except UpdateError as restart_exc:
                raise UpdateError(f"{exc}; не удалось запустить веб-интерфейс: {restart_exc}") from exc
        raise
    remove_file(fd, record)
    remove_file(fd, BACKUP)
    remove_file(fd, HOST_BACKUP)
    write_json(fd, STATUS, {"message": "Обновление отменено; восстановлена предыдущая версия.", "pending": False})
    return True


def health(timeout: int = 90) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            for unit in ("gsmgw-watchdog.service", "asterisk.service", "gsmgw-web.service"):
                command(["systemctl", "is-active", "--quiet", unit], timeout=5)
            uptime = command(["/usr/sbin/asterisk", "-C", "/run/gsmgw/asterisk/asterisk.conf",
                              "-rx", "core show uptime"], timeout=5)
            if "System uptime:" not in uptime:
                raise UpdateError("Asterisk не ответил на проверку.")
            config = command([str(INSTALL / "venv/bin/python"), "-c",
                              "from gsmgw.core.config import load_config; "
                              "import json; print(json.dumps(load_config('/data/gsmgw/config.yaml')['system']['web']))"],
                             cwd=INSTALL, timeout=10)
            web = json.loads(config)
            host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(web["host"], web["host"])
            if ":" in host:
                host = f"[{host}]"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(f"http://{host}:{web['port']}/login", timeout=5) as response:
                if response.status != 200:
                    raise UpdateError("Страница входа недоступна.")
            return
        except (UpdateError, OSError, ValueError, KeyError, urllib.error.URLError):
            time.sleep(2)
    raise UpdateError("Проверка служб после обновления не пройдена.")


@contextlib.contextmanager
def release_umask():
    previous = os.umask(0o022)
    try:
        yield
    finally:
        os.umask(previous)


def apply(fd: int) -> None:
    url, branch = source(fd)
    verify_guard()
    if read_json(fd, PENDING):
        raise UpdateError("Предыдущее обновление ещё не подтверждено.")
    if not INSTALL.is_dir() or not (INSTALL / "venv/bin/python").is_file():
        raise UpdateError("Установка приложения не найдена.")
    RELEASES.mkdir(mode=0o755, exist_ok=True)
    info = RELEASES.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise UpdateError("Небезопасный каталог версий приложения.")
    RELEASES.chmod(0o755)
    keep = {INSTALL.resolve().name} if INSTALL.is_symlink() else set()
    previous = read_json(fd, STATUS).get("previous")
    if isinstance(previous, str):
        keep.add(previous)
    manual = read_json(fd, MANUAL).get("previous")
    if isinstance(manual, str):
        keep.add(manual)
    prune_releases(keep)
    require_space(512 * 1024 * 1024)
    write_json(fd, STATUS, {"message": "Загрузка и проверка обновления.", "pending": False})
    with release_umask(), tempfile.TemporaryDirectory(prefix="download-", dir=RELEASES) as tmp:
        marker = Path(tmp) / ".gsmgw-download"
        with marker.open("wb") as stream:
            stream.write(b"gsmgw-download-v1\n")
            stream.flush()
            os.fsync(stream.fileno())
        sync_dir(Path(tmp))
        sync_dir(RELEASES)
        checkout = Path(tmp) / "source"
        command(["git", "clone", "--no-checkout", "--depth=1", "--filter=blob:none",
                 "--single-branch", "--branch", branch, "--", url, str(checkout)], timeout=600)
        command(["git", "-C", str(checkout), "checkout", "HEAD", "--", "."], timeout=600)
        revision = command(["git", "-C", str(checkout), "rev-parse", "HEAD"])
        if not re.fullmatch(r"[a-f0-9]{40,64}", revision):
            raise UpdateError("Некорректный идентификатор версии.")
        require_space(tree_size(checkout) + tree_size(INSTALL / "venv") + 128 * 1024 * 1024)
        release_name = "v-" + revision + "-" + secrets.token_hex(4)
        candidate = RELEASES / release_name
        if candidate.exists() or candidate.is_symlink():
            raise UpdateError("Каталог загруженной версии уже существует; требуется проверка администратора.")
        candidate.mkdir(mode=0o755)
        (candidate / ".gsmgw-release").write_text("gsmgw-release-v1\n", encoding="ascii")
        shutil.copytree(
            checkout, candidate, symlinks=True, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".git", ".venv", "venv", "__pycache__", "*.pyc"),
        )
        requirements_changed = not equal_contents(
            (INSTALL / "requirements.txt").read_bytes(), (candidate / "requirements.txt").read_bytes()
        )
        if not requirements_changed:
            shutil.copytree(INSTALL / "venv", candidate / "venv", symlinks=True)
        else:
            command(["/usr/bin/python3", "-m", "venv", str(candidate / "venv")], timeout=120)
            command([str(candidate / "venv/bin/python"), "-m", "pip", "install", "--no-cache-dir",
                     "-r", str(candidate / "requirements.txt")], timeout=900)
        require_space(128 * 1024 * 1024)
        command([str(candidate / "venv/bin/python"), "-m", "compileall", "-q", str(candidate / "gsmgw")], timeout=120)
        command([
            "systemd-run", "--quiet", "--wait", "--pipe", "--collect", "--service-type=exec",
            "-p", "User=asterisk", "-p", "Group=asterisk",
            "-p", f"WorkingDirectory={candidate}", "-p", "ProtectSystem=strict",
            "-p", "ProtectHome=yes", "-p", "PrivateTmp=yes", "-p", "PrivateNetwork=yes",
            "-p", "NoNewPrivileges=yes", "-p", "InaccessiblePaths=-/run/gsmgw",
            "-p", "InaccessiblePaths=-/run/gsmgw-security-control.sock",
            "--", str(candidate / "venv/bin/python"), "-c",
            "from gsmgw.core.config import load_config,load_hardware; "
            "load_config('/data/gsmgw/config.yaml'); load_hardware('/data/gsmgw/hardware.yaml')",
        ], timeout=30)
        command(["/usr/bin/python3", "-m", "py_compile", str(candidate / "tools/gsmgw-updater.py")], timeout=30)
        sync_tree(candidate)
    host_backup, early, late = host_changes(INSTALL, candidate)
    mapping = managed_targets(INSTALL, candidate)
    units = [str(mapping[key][1]) for key in early + late
             if key.startswith("unit:") and regular_bytes(mapping[key][1]) is not None]
    if units:
        command(["systemd-analyze", "verify", *units], timeout=120,
                env_extra={"SYSTEMD_UNIT_PATH": str(candidate / "systemd") + ":"})
    early_remove = [key for key in early if regular_bytes(mapping[key][1]) is None]
    early_install = [key for key in early if key not in early_remove]
    risky = requirements_changed or bool(early or late) or not same_files(
        INSTALL / "gsmgw", candidate / "gsmgw", ignored=frozenset({"web"})
    )
    if INSTALL.is_symlink():
        previous = INSTALL.resolve(strict=True)
        if previous.parent != RELEASES or not re.fullmatch(r"[a-z0-9-]+", previous.name):
            raise UpdateError("Текущая версия находится вне каталога версий.")
        old = previous.name
    else:
        old = "original"
        if (RELEASES / old).exists():
            raise UpdateError("Каталог первоначальной версии уже существует.")
    remove_file(fd, MANUAL)
    save_data(fd)
    write_json(fd, HOST_BACKUP, host_backup)
    command(["systemctl", "stop", "gsmgw-update-rollback.service"])
    command(["systemctl", "restart", TIMER])
    transaction = {"previous": old, "candidate": release_name, "revision": revision}
    write_json(fd, PENDING, transaction)
    try:
        write_json(fd, STATUS, {"message": "Применение обновления; дождитесь проверки служб.", "pending": True})
        previous = INSTALL
        install_host(previous, candidate, early_install)
        if any(key.startswith("config:gsmgw-fail2ban") or key in
               ("config:gsmgw-jails.local", "config:gsmgw-tls.conf") for key in early):
            command(["fail2ban-client", "-t"])
        if not INSTALL.is_symlink():
            os.rename(INSTALL, RELEASES / old)
            sync_dir(INSTALL.parent)
            sync_dir(RELEASES)
        switch_to(release_name)
        previous = RELEASES / old
        if risky:
            write_json(fd, MANUAL, transaction)
            remove_file(fd, PENDING)
            command(["systemctl", "stop", TIMER])
            install_host(previous, candidate, late)
            for key in early_remove:
                if key.startswith("unit:"):
                    command(["systemctl", "disable", "--now", key.removeprefix("unit:")], timeout=120)
            install_host(previous, candidate, early_remove)
        if early or late:
            command(["systemctl", "daemon-reload"])
        if risky:
            refresh_units(previous, candidate, early)
        repair_data_permissions()
        restart()
        health()
        if risky:
            boot_id = current_boot_id()
            write_json(fd, STATUS, {
                "message": "Обновление применено.",
                "pending": False,
                "revision": revision,
                "previous": old,
                "reboot_required": boot_id is not None,
                "boot_id": boot_id,
            })
        else:
            command(["systemctl", "restart", TIMER])
            write_json(fd, STATUS, {"message": "Подтвердите обновление в течение 15 минут.", "pending": True, "revision": revision})
    except (OSError, UpdateError, ValueError) as exc:
        if not read_json(fd, PENDING):
            raise UpdateError(f"{exc}; автоматический откат системного обновления отключён, проверьте шлюз по SSH.") from exc
        try:
            restore(fd, boot=False)
            command(["systemctl", "stop", TIMER])
        except (OSError, UpdateError, ValueError) as rollback_exc:
            raise UpdateError(f"{exc}; ошибка отката: {rollback_exc}") from exc
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("apply", "check", "status", "confirm", "rollback", "manual-rollback", "boot"))
    args = parser.parse_args()
    fd = None
    try:
        fd = directory()
        if args.action == "status":
            result = read_json(fd, STATUS)
            result["pending"] = bool(read_json(fd, PENDING))
            message = result.get("message")
            boot_id = current_boot_id()
            result["reboot_required"] = bool(
                result.get("reboot_required")
                and result.get("boot_id")
                and result["boot_id"] == boot_id
            )
            if not result["pending"] and isinstance(message, str):
                for prefix in ("Обновление подтверждено", "Обновление применено"):
                    if message.startswith(prefix):
                        modified = os.stat(STATUS, dir_fd=fd, follow_symlinks=False).st_mtime
                        date = time.strftime("%y-%m-%d  /  %H:%M:%S", time.localtime(modified))
                        suffix = message[len(prefix):] if prefix == "Обновление подтверждено" else ""
                        result["message"] = f"Успешное обновление {date}{suffix}"
                        if result["reboot_required"]:
                            result["message"] += " - Требуется перезагрузка"
                        break
            try:
                repository_url, branch = source(fd)
                result["configured"] = True
                result["branch"] = branch
                revision = result.get("revision")
                if isinstance(revision, str) and re.fullmatch(r"[a-f0-9]{40,64}", revision):
                    result["commit_url"] = repository_url.removesuffix(".git") + "/commit/" + revision
            except UpdateError as exc:
                result["configured"] = False
                result.pop("branch", None)
                result["configuration_error"] = str(exc)
            print(json.dumps(result, ensure_ascii=False))
            return 0
        with locked(fd, blocking=args.action in ("boot", "rollback", "manual-rollback")):
            if args.action == "check":
                source(fd)
                if read_json(fd, PENDING):
                    raise UpdateError("Предыдущее обновление ещё не подтверждено.")
                verify_guard()
                print(json.dumps({"update_available": update_available(fd)}))
            elif args.action == "apply":
                apply(fd)
            elif args.action in ("boot", "rollback"):
                restore(fd, boot=args.action == "boot")
            elif args.action == "manual-rollback":
                if not restore(fd, boot=False, manual=True):
                    raise UpdateError("Нет сохранённого системного обновления для ручного восстановления.")
            elif args.action == "confirm":
                pending = read_json(fd, PENDING)
                if not pending:
                    raise UpdateError("Нет ожидающего подтверждения обновления.")
                health(20)
                command(["systemctl", "stop", TIMER])
                remove_file(fd, PENDING)
                remove_file(fd, BACKUP)
                remove_file(fd, HOST_BACKUP)
                previous = pending.get("previous")
                message = "Обновление подтверждено."
                try:
                    prune_releases({INSTALL.resolve(strict=True).name, str(previous)})
                except OSError as exc:
                    message += f" Не удалось удалить старые версии: {exc}"
                    print(message, file=sys.stderr)
                write_json(fd, STATUS, {
                    "message": message,
                    "pending": False,
                    "previous": previous,
                    "revision": pending.get("revision"),
                })
    except (OSError, UpdateError, ValueError, json.JSONDecodeError) as exc:
        print(f"gsmgw-update: {exc}", file=sys.stderr)
        if fd is not None and args.action == "apply":
            try:
                write_json(fd, STATUS, {"message": f"Ошибка обновления: {exc}", "pending": bool(read_json(fd, PENDING))})
            except (OSError, UpdateError, ValueError) as status_exc:
                print(f"gsmgw-update: ошибка записи состояния: {status_exc}", file=sys.stderr)
        return 1
    finally:
        if fd is not None:
            os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main())
