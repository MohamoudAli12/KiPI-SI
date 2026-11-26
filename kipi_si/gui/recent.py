"""The board and schematic files opened lately, newest first, for the Open button's menu and
the start screen."""

from __future__ import annotations

from pathlib import Path
from typing import List

from qtpy.QtCore import QSettings

KEY = "recent/boards"
SCHEMATICS_KEY = "recent/schematics"
LIMIT = 10


def settings() -> QSettings:
    return QSettings("KiPI-SI", "KiPI-SI")


def _paths(key: str) -> List[str]:
    """The files under ``key`` that still exist."""
    value = settings().value(key, [])
    if isinstance(value, str):          # QSettings gives a one-item list back as a string
        value = [value]
    return [p for p in (value or []) if isinstance(p, str) and Path(p).is_file()]


def _add(key: str, path) -> None:
    path = str(Path(path).resolve())
    keep = [p for p in _paths(key) if Path(p) != Path(path)]
    settings().setValue(key, [path] + keep[:LIMIT - 1])


def boards() -> List[str]:
    """The recent boards that still exist."""
    return _paths(KEY)


def add(path) -> None:
    _add(KEY, path)


def clear() -> None:
    settings().remove(KEY)


def schematics() -> List[str]:
    """The recent schematics that still exist."""
    return _paths(SCHEMATICS_KEY)


def add_schematic(path) -> None:
    _add(SCHEMATICS_KEY, path)


def clear_schematics() -> None:
    settings().remove(SCHEMATICS_KEY)
