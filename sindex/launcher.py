"""The command lines that start another sindex process: the indexer, or a helper for the user's desktop."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def frozen() -> bool:
    """Whether this runs from the PyInstaller executable instead of from a Python environment."""
    return bool(getattr(sys, "frozen", False))


def indexer_command(*args: str) -> list[str]:
    """Command line that starts an indexer process.

    The executable has no python.exe to run `-m sindex.indexer` with, so it carries the indexer as its own
    `indexer` command.
    """
    if frozen():
        return [sys.executable, "indexer", *args]
    return [python_exe(), "-m", "sindex.indexer", *args]


def watcher_command(*args: str) -> list[str]:
    """Command line that starts the watcher process. Linux only, where there is no executable."""
    return [python_exe(), "-m", "sindex.watcher", *args]


def python_exe() -> str:
    """python.exe of this environment, even when hosted by pythonservice.exe."""
    if os.name != "nt":
        return sys.executable  # there is no service host that replaces it
    exe = Path(sys.executable)
    if exe.name.lower() in ("python.exe", "pythonw.exe"):
        return str(exe)
    for candidate in (Path(sys.prefix) / "Scripts" / "python.exe", Path(sys.base_prefix) / "python.exe"):
        if candidate.exists():
            return str(candidate)
    raise RuntimeError("cannot find python.exe")


def helper_command(name: str, *args: str) -> list[str]:
    """Command line of an internal cli command (see cli.INTERNAL_COMMANDS), for example `show <path>`."""
    if frozen():
        return [sys.executable, name, *args]
    return [python_exe(), "-m", "sindex.cli", name, *args]
