"""Изолированный доступ к GPIO через Python API libgpiod 2."""

from __future__ import annotations

from glob import glob
import os
from typing import Any


class GPIOError(RuntimeError):
    """Ошибка конфигурации или доступа к GPIO."""


class GPIO:
    def __init__(self) -> None:
        import gpiod

        self.api = gpiod
        if not hasattr(gpiod, "request_lines"):
            raise GPIOError("Требуется Python API libgpiod версии 2")

    def resolve(self, identifier: str) -> str:
        if identifier.startswith("/dev/"):
            return os.path.realpath(identifier)
        if identifier.startswith("gpiochip"):
            return os.path.realpath("/dev/" + identifier)
        matches = []
        for path in sorted(glob("/dev/gpiochip*")):
            chip = self.api.Chip(path)
            try:
                label = chip.get_info().label
                if label == identifier:
                    matches.append(path)
            finally:
                chip.close()
        if len(matches) != 1:
            raise GPIOError(f"Контроллер {identifier!r}: найдено совпадений: {len(matches)}")
        return matches[0]

    def output(self, chip_path: str, offset: int, value: bool) -> "Output":
        line = self.api.line
        settings = self.api.LineSettings(
            direction=line.Direction.OUTPUT,
            output_value=line.Value.ACTIVE if value else line.Value.INACTIVE,
        )
        request = self.api.request_lines(
            chip_path, consumer="gsmgw", config={offset: settings}
        )
        return Output(self.api, offset, request)


class Output:
    def __init__(self, api: Any, offset: int, request: Any) -> None:
        self.api, self.offset, self.request = api, offset, request

    def set(self, value: bool) -> None:
        level = self.api.line.Value.ACTIVE if value else self.api.line.Value.INACTIVE
        self.request.set_value(self.offset, level)

    def input(self) -> None:
        settings = self.api.LineSettings(direction=self.api.line.Direction.INPUT)
        self.request.reconfigure_lines({self.offset: settings})

    def close(self) -> None:
        self.request.release()
