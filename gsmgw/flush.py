"""Ограниченное архивирование журналов и CDR из оперативной памяти."""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import os
import select
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import BinaryIO, Iterable

RUNTIME = Path("/run/gsmgw")
DATA = Path("/data/gsmgw")
CHUNK_SIZE = 8 * 1024 * 1024
MAX_ARCHIVE_SIZE = 10 * 1024 * 1024
MAX_ARCHIVES = 6
MAX_AGE = 183 * 86400


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, value: bytes, mode: int = 0o600) -> None:
    fd, temporary = tempfile.mkstemp(prefix=".flush-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), mode)
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(path.parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


class ArchiveWriter:
    def __init__(self, directory: Path, name: str, suffix: str) -> None:
        self.directory, self.name, self.suffix = directory, name, suffix
        self.part = 0
        self.size = 0
        self.raw: BinaryIO | None = None
        self.gzip: gzip.GzipFile | None = None
        self.temporary: str | None = None

    def write(self, data: bytes) -> None:
        if len(data) > CHUNK_SIZE:
            raise RuntimeError("Одна запись превышает допустимый размер архива")
        if self.size and self.size + len(data) > CHUNK_SIZE:
            self.finish()
        if self.raw is None:
            fd, self.temporary = tempfile.mkstemp(prefix=".archive-", dir=self.directory)
            self.raw = os.fdopen(fd, "wb")
            if os.name == "posix":
                os.fchmod(self.raw.fileno(), 0o640)
            self.gzip = gzip.GzipFile(fileobj=self.raw, mode="wb", mtime=0)
        assert self.gzip is not None
        self.gzip.write(data)
        self.size += len(data)

    def finish(self) -> None:
        if self.raw is None:
            return
        assert self.gzip is not None and self.temporary is not None
        self.gzip.close()
        self.raw.flush()
        os.fsync(self.raw.fileno())
        self.raw.close()
        self.raw = None
        self.gzip = None
        if os.path.getsize(self.temporary) > MAX_ARCHIVE_SIZE:
            raise RuntimeError("Сжатый архив превысил допустимый размер")
        destination = self.directory / f"{self.name}-{self.part:04d}.{self.suffix}.gz"
        os.replace(self.temporary, destination)
        self.temporary = None
        _sync_directory(self.directory)
        self.part += 1
        self.size = 0

    def abort(self) -> None:
        if self.gzip is not None:
            self.gzip.close()
            self.gzip = None
        if self.raw is not None:
            self.raw.close()
            self.raw = None
        if self.temporary is not None and os.path.exists(self.temporary):
            os.unlink(self.temporary)
        self.temporary = None


def _archive_records(
    directory: Path, name: str, suffix: str, records: Iterable[bytes]
) -> None:
    writer = ArchiveWriter(directory, name, suffix)
    try:
        for record in records:
            writer.write(record)
        writer.finish()
    finally:
        writer.abort()


def _csv_records(path: Path) -> Iterable[bytes]:
    with path.open("r", encoding="utf-8", errors="surrogateescape", newline="") as stream:
        for row in csv.reader(stream, strict=True):
            output = io.StringIO(newline="")
            csv.writer(output, lineterminator="\n").writerow(row)
            yield output.getvalue().encode("utf-8", errors="surrogateescape")


def _wait_for_asterisk(path: Path) -> None:
    result = subprocess.run(
        ["systemctl", "show", "asterisk.service", "--property=MainPID", "--value"],
        check=True, capture_output=True, text=True, timeout=5,
    )
    pid = int(result.stdout.strip())
    if pid == 0:
        return
    expected = path.stat()
    deadline = time.monotonic() + 10
    while True:
        try:
            descriptors = list((Path("/proc") / str(pid) / "fd").iterdir())
        except FileNotFoundError:
            return
        opened = False
        for descriptor in descriptors:
            try:
                current = descriptor.stat()
            except FileNotFoundError:
                continue
            if (current.st_dev, current.st_ino) == (expected.st_dev, expected.st_ino):
                opened = True
                break
        if not opened:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Asterisk не освободил файл CDR")
        time.sleep(0.1)


def flush_cdr(runtime: Path, directory: Path) -> None:
    source = runtime / "cdr-csv" / "Master.csv"
    if source.exists():
        pending = source.with_name(f"pending-{uuid.uuid4().hex}.csv")
        os.replace(source, pending)
    for pending in sorted((runtime / "cdr-csv").glob("pending-*.csv")):
        _wait_for_asterisk(pending)
        _archive_records(directory, pending.stem, "csv", _csv_records(pending))
        pending.unlink()


def flush_journal(runtime: Path, directory: Path) -> None:
    cursor_path = runtime / "journal-cursor"
    try:
        cursor = cursor_path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        cursor = ""
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    name = hashlib.sha256(f"{boot_id}:{cursor}".encode("ascii")).hexdigest()[:32]
    command = [
        "journalctl", "--quiet", "--boot", "--no-pager", "--output=short-iso", "--show-cursor"
    ]
    if cursor:
        command.append(f"--after-cursor={cursor}")
    next_cursor = ""
    has_content = False
    writer = ArchiveWriter(directory, name, "log")
    try:
        with tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors)
            assert process.stdout is not None
            try:
                deadline = time.monotonic() + 60
                buffer = bytearray()
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not select.select([process.stdout], [], [], remaining)[0]:
                        raise RuntimeError("Чтение системного журнала превысило 60 секунд")
                    block = os.read(process.stdout.fileno(), 65536)
                    if not block:
                        break
                    buffer.extend(block)
                    while b"\n" in buffer:
                        index = buffer.index(b"\n") + 1
                        line = bytes(buffer[:index])
                        del buffer[:index]
                        if len(line) > CHUNK_SIZE:
                            raise RuntimeError("Строка журнала превышает допустимый размер")
                        if line.startswith(b"-- cursor: "):
                            next_cursor = line[len(b"-- cursor: "):].decode("ascii").strip()
                        else:
                            writer.write(line)
                            has_content = True
                    if len(buffer) > CHUNK_SIZE:
                        raise RuntimeError("Строка журнала превышает допустимый размер")
                if buffer:
                    raise RuntimeError("Системный журнал вернул неполную строку")
                returncode = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                if returncode:
                    errors.seek(0)
                    raise RuntimeError(
                        "Не удалось прочитать системный журнал: "
                        + errors.read(4096).decode("utf-8", errors="replace")
                    )
                if has_content and not next_cursor:
                    raise RuntimeError("Системный журнал не вернул курсор")
                writer.finish()
                if next_cursor:
                    _atomic_write(cursor_path, (next_cursor + "\n").encode("ascii"))
            finally:
                process.stdout.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()
    finally:
        writer.abort()


def prune(directory: Path, suffix: str, now: float) -> None:
    archives = sorted(
        directory.glob(f"*.{suffix}.gz"), key=lambda path: path.stat().st_mtime, reverse=True
    )
    for index, path in enumerate(archives):
        if index >= MAX_ARCHIVES or now - path.stat().st_mtime > MAX_AGE:
            path.unlink()
    _sync_directory(directory)


def flush(scheduled: bool = False) -> None:
    import fcntl

    now = time.time()
    if now < 1577836800:
        raise RuntimeError("Системное время не установлено; архивирование запрещено")
    cursor_path = RUNTIME / "journal-cursor"
    if scheduled:
        try:
            daily = now - cursor_path.stat().st_mtime >= 86400
        except FileNotFoundError:
            uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
            daily = uptime >= 86400
        cdr_size = sum(
            path.stat().st_size for path in (RUNTIME / "cdr-csv").glob("*.csv")
        )
        if not daily and cdr_size < 4 * 1024 * 1024:
            return
    else:
        daily = True
    for directory in (DATA / "cdr", DATA / "logs"):
        directory.mkdir(mode=0o750, parents=True, exist_ok=True)
    with (RUNTIME / "flush.lock").open("a", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for directory in (DATA / "cdr", DATA / "logs"):
            for temporary in directory.glob(".archive-*"):
                temporary.unlink()
        try:
            flush_cdr(RUNTIME, DATA / "cdr")
        finally:
            prune(DATA / "cdr", "csv", now)
        if daily:
            try:
                flush_journal(RUNTIME, DATA / "logs")
            finally:
                prune(DATA / "logs", "log", now)
            _atomic_write(
                DATA / "logs" / "last-full-flush",
                f"{int(time.time())}\n".encode("ascii"),
                mode=0o640,
            )


def main() -> int:
    if len(sys.argv) > 2 or (len(sys.argv) == 2 and sys.argv[1] != "--scheduled"):
        print("Использование: python -m gsmgw.flush [--scheduled]", file=sys.stderr)
        return 2
    try:
        flush(scheduled=len(sys.argv) == 2)
    except (OSError, ValueError, RuntimeError, csv.Error, subprocess.SubprocessError) as exc:
        print(f"Не удалось сохранить журналы и CDR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
