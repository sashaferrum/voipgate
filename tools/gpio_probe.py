#!/usr/bin/env python3
"""Безопасное перечисление и кратковременное переключение свободных GPIO."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gsmgw.core.config import ConfigError, load_hardware

LINE_RE = re.compile(r'^\s*line\s+(\d+):\s+"([^"]*)"\s+(.*)$')
CHIP_RE = re.compile(r"^(gpiochip\S+)\s+-")


def configured_lines(path: Path) -> set[tuple[str, int]]:
    if not path.exists():
        print(f"Предупреждение: {path} не найден; исключения из hardware.yaml не применены.")
        return set()
    hardware = load_hardware(path)
    pins: set[tuple[str, int]] = set()
    for modem in hardware["modems"].values():
        pin = modem["power"]
        if pin["chip"] is not None:
            pins.add((pin["chip"], pin["line"]))
    pin = hardware["watchdog"]["wdi"]
    if pin["chip"] is not None:
        pins.add((pin["chip"], pin["line"]))
    return pins


def list_lines() -> tuple[str, set[tuple[str, int]]]:
    result = subprocess.run(
        ["gpioinfo"], check=True, capture_output=True, text=True, encoding="utf-8"
    )
    available: set[tuple[str, int]] = set()
    current_chip: str | None = None
    for line in result.stdout.splitlines():
        chip_match = CHIP_RE.match(line)
        if chip_match:
            current_chip = chip_match.group(1)
            continue
        line_match = LINE_RE.match(line)
        if not current_chip or not line_match:
            continue
        offset, name, details = line_match.groups()
        normalized_name = re.sub(r"\s+", "", name).upper()
        if (
            re.search(r"\bunused\b", details)
            and normalized_name not in {"PC0", "PC1", "PC2", "PC3"}
        ):
            available.add((current_chip, int(offset)))
    return result.stdout, available


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--hardware",
        type=Path,
        default=Path("/data/gsmgw/hardware.yaml"),
        help="путь к hardware.yaml (по умолчанию: /data/gsmgw/hardware.yaml)",
    )
    args = parser.parse_args()

    for command in ("gpioinfo", "gpioget", "gpioset"):
        if shutil.which(command) is None:
            print(f"Ошибка: команда {command} не найдена (установите пакет libgpiod).", file=sys.stderr)
            return 1
    try:
        excluded = configured_lines(args.hardware)
        listing, candidates = list_lines()
    except (ConfigError, subprocess.CalledProcessError) as exc:
        print(f"Ошибка GPIO: {exc}", file=sys.stderr)
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            print(exc.stderr, file=sys.stderr)
        return 1

    candidates -= excluded
    print("=== gpioinfo ===")
    print(listing, end="" if listing.endswith("\n") else "\n")
    print("\nСвободные линии (занятые, настроенные и PC0–PC3 исключены):")
    for chip, offset in sorted(candidates):
        print(f"  {chip} line {offset}")
    if not candidates:
        print("  Подходящих свободных линий не найдено.")
        return 0

    chip = input("Чип (например gpiochip0; Enter — выход): ").strip()
    if not chip:
        return 0
    options = {name for name, _ in candidates}
    if chip not in options:
        print("Ошибка: выбранный чип отсутствует в списке свободных линий.", file=sys.stderr)
        return 2
    try:
        offset = int(input("Номер свободной линии: ").strip())
        duration = int(input("Длительность, секунд (1–30): ").strip())
        level_text = input("Физический уровень (0=низкий, 1=высокий): ").strip()
    except ValueError:
        print("Ошибка: введите целые числа.", file=sys.stderr)
        return 2
    if (chip, offset) not in candidates:
        print("Ошибка: линия не входит в список безопасных кандидатов.", file=sys.stderr)
        return 2
    if not 1 <= duration <= 30 or level_text not in {"0", "1"}:
        print("Ошибка: длительность должна быть 1–30 секунд, уровень — 0 или 1.", file=sys.stderr)
        return 2

    print(
        f"Будет установлен физический уровень {level_text} на {chip} line {offset} "
        f"на {duration} с. После завершения линия будет освобождена."
    )
    if input('Для продолжения введите ТОЧНО: ПЕРЕКЛЮЧИТЬ: ').strip() != "ПЕРЕКЛЮЧИТЬ":
        print("Отменено.")
        return 0

    process: subprocess.Popen[str] | None = None
    try:
        process = subprocess.Popen(
            ["gpioset", chip, f"{offset}={level_text}"],
            text=True,
        )
        time.sleep(duration)
        if process.poll() is None:
            process.terminate()
        return_code = process.wait(timeout=3)
        if return_code != 0:
            print(f"Ошибка: gpioset завершился с кодом {return_code}.", file=sys.stderr)
            return 1
        print("Тест завершён; запрос GPIO освобождён.")
        return 0
    except KeyboardInterrupt:
        print("\nТест прерван.")
        return 130
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Ошибка переключения GPIO: {exc}", file=sys.stderr)
        return 1
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
