import csv
import gzip
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from gsmgw import flush


@pytest.fixture(autouse=True)
def portable_directory_sync(monkeypatch):
    if os.name != "posix":
        monkeypatch.setattr(flush, "_sync_directory", lambda _: None)


def test_cdr_rotation_splits_complete_csv_records(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    cdr = runtime / "cdr-csv"
    cdr.mkdir(parents=True)
    archives = tmp_path / "archives"
    archives.mkdir()
    rows = [["123", "hello\nworld"], ["456", "other"], ["789", "last"]]
    with (cdr / "Master.csv").open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows(rows)
    monkeypatch.setattr(flush, "CHUNK_SIZE", 25)
    monkeypatch.setattr(flush, "_wait_for_asterisk", lambda _: None)

    flush.flush_cdr(runtime, archives)

    recovered = []
    files = sorted(archives.glob("*.csv.gz"))
    assert len(files) > 1
    for path in files:
        with gzip.open(path, "rt", encoding="utf-8", newline="") as stream:
            recovered.extend(csv.reader(stream))
    assert recovered == rows
    assert list(cdr.iterdir()) == []


def test_failed_cdr_flush_preserves_pending_data_for_retry(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    cdr = runtime / "cdr-csv"
    cdr.mkdir(parents=True)
    archives = tmp_path / "archives"
    archives.mkdir()
    (cdr / "Master.csv").write_bytes(b'"123","456"\n')

    def busy(_path: Path) -> None:
        raise RuntimeError("busy")

    monkeypatch.setattr(flush, "_wait_for_asterisk", busy)
    with pytest.raises(RuntimeError, match="busy"):
        flush.flush_cdr(runtime, archives)
    assert next(cdr.glob("pending-*.csv")).read_bytes() == b'"123","456"\n'
    assert not list(archives.iterdir())
    monkeypatch.setattr(flush, "_wait_for_asterisk", lambda _: None)
    flush.flush_cdr(runtime, archives)
    with gzip.open(next(archives.glob("*.csv.gz")), "rt", newline="") as stream:
        assert list(csv.reader(stream)) == [["123", "456"]]


@pytest.mark.skipif(not Path("/proc/self/fd").is_dir(), reason="requires Linux /proc")
def test_cdr_waits_for_inflight_writer(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    cdr = runtime / "cdr-csv"
    cdr.mkdir(parents=True)
    archives = tmp_path / "archives"
    archives.mkdir()
    source = cdr / "Master.csv"
    source.write_text("first,row\n", encoding="utf-8")
    code = (
        "import sys,time; f=open(sys.argv[1],'a'); print('ready',flush=True); "
        "time.sleep(1); f.write('late,row\\n'); f.close()"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(source)], stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None
    try:
        assert process.stdout.readline().strip() == "ready"
        monkeypatch.setattr(
            flush.subprocess, "run",
            lambda args, **kwargs: subprocess.CompletedProcess(args, 0, f"{process.pid}\n", ""),
        )
        started = time.monotonic()
        flush.flush_cdr(runtime, archives)
        assert time.monotonic() - started > 0.5
        with gzip.open(next(archives.glob("*.csv.gz")), "rb") as stream:
            assert stream.read() == b"first,row\nlate,row\n"
    finally:
        process.stdout.close()
        process.wait(timeout=5)


def test_retry_replaces_same_cdr_archive_without_duplicates(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    cdr = runtime / "cdr-csv"
    cdr.mkdir(parents=True)
    archives = tmp_path / "archives"
    archives.mkdir()
    pending = cdr / "pending-test.csv"
    pending.write_text("123,456\n", encoding="utf-8")
    monkeypatch.setattr(flush, "_wait_for_asterisk", lambda _: None)
    original_unlink = Path.unlink
    fail = True

    def interrupted(path, *args, **kwargs):
        nonlocal fail
        if path == pending and fail:
            fail = False
            raise OSError("interrupted")
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        flush.flush_cdr(runtime, archives)
    flush.flush_cdr(runtime, archives)
    assert len(list(archives.glob("*.csv.gz"))) == 1


def test_archive_of_incompressible_data_stays_within_size_limit(tmp_path):
    flush._archive_records(tmp_path, "random", "log", [os.urandom(flush.CHUNK_SIZE)])
    assert next(tmp_path.glob("*.log.gz")).stat().st_size <= flush.MAX_ARCHIVE_SIZE


def test_archives_enforce_size_and_retention(tmp_path, monkeypatch):
    monkeypatch.setattr(flush, "CHUNK_SIZE", 32)
    with pytest.raises(RuntimeError, match="превышает"):
        flush._archive_records(tmp_path, "large", "log", [b"x" * 33])
    assert not list(tmp_path.iterdir())

    now = 1800000000
    for index in range(8):
        path = tmp_path / f"{index}.log.gz"
        path.write_bytes(b"old")
        age = flush.MAX_AGE + 1 if index == 7 else index
        os.utime(path, (now - age, now - age))
    flush.prune(tmp_path, "log", now)
    assert len(list(tmp_path.glob("*.log.gz"))) == flush.MAX_ARCHIVES
    assert not (tmp_path / "7.log.gz").exists()


@pytest.mark.parametrize("failure", [None, "cdr", "journal", "prune"])
def test_full_flush_records_only_successful_completion(tmp_path, monkeypatch, failure):
    runtime = tmp_path / "run"
    runtime.mkdir()
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    marker = logs / "last-full-flush"
    marker.write_text("1700000000\n", encoding="ascii")
    monkeypatch.setattr(flush, "RUNTIME", runtime)
    monkeypatch.setattr(flush, "DATA", data)
    monkeypatch.setattr(flush.time, "time", lambda: 1800000000)
    monkeypatch.setitem(
        sys.modules, "fcntl",
        types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *_args: None),
    )

    def cdr(*_args):
        assert marker.read_text(encoding="ascii") == "1700000000\n"
        if failure == "cdr":
            raise RuntimeError("cdr failed")

    def journal(*_args):
        assert marker.read_text(encoding="ascii") == "1700000000\n"
        if failure == "journal":
            raise RuntimeError("journal failed")

    def prune(directory, *_args):
        if failure == "prune" and directory == logs:
            raise RuntimeError("prune failed")

    monkeypatch.setattr(flush, "flush_cdr", cdr)
    monkeypatch.setattr(flush, "flush_journal", journal)
    monkeypatch.setattr(flush, "prune", prune)
    if failure:
        with pytest.raises(RuntimeError, match="failed"):
            flush.flush()
        assert marker.read_text(encoding="ascii") == "1700000000\n"
    else:
        flush.flush()
        assert marker.read_text(encoding="ascii") == "1800000000\n"
        if os.name == "posix":
            assert marker.stat().st_mode & 0o777 == 0o640


def test_early_cdr_flush_does_not_update_full_flush_time(tmp_path, monkeypatch):
    runtime = tmp_path / "run"
    cdr = runtime / "cdr-csv"
    cdr.mkdir(parents=True)
    with (cdr / "Master.csv").open("wb") as stream:
        stream.truncate(4 * 1024 * 1024)
    (runtime / "journal-cursor").write_text("cursor", encoding="ascii")
    data = tmp_path / "data"
    logs = data / "logs"
    logs.mkdir(parents=True)
    marker = logs / "last-full-flush"
    marker.write_text("1700000000\n", encoding="ascii")
    monkeypatch.setattr(flush, "RUNTIME", runtime)
    monkeypatch.setattr(flush, "DATA", data)
    monkeypatch.setitem(
        sys.modules, "fcntl",
        types.SimpleNamespace(LOCK_EX=1, LOCK_NB=2, flock=lambda *_args: None),
    )
    calls = []
    monkeypatch.setattr(flush, "flush_cdr", lambda *_args: calls.append("cdr"))
    monkeypatch.setattr(flush, "flush_journal", lambda *_args: calls.append("journal"))
    monkeypatch.setattr(flush, "prune", lambda *_args: None)

    flush.flush(scheduled=True)

    assert calls == ["cdr"]
    assert marker.read_text(encoding="ascii") == "1700000000\n"
