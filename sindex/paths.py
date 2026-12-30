"""How paths compare and are written on this system. Pure functions, no OS calls."""

from __future__ import annotations

import os
import sys

# Linux file systems tell "Work" from "work"; Windows and (by default) macOS do not
CASE_SENSITIVE = sys.platform.startswith("linux")
COLLATION = "BINARY" if CASE_SENSITIVE else "NOCASE"  # of every path and name column of the index


def fold(text: str) -> str:
    """The form of a path or name under which two that mean the same file are equal."""
    return text if CASE_SENSITIVE else text.lower()


def with_sep(path: str) -> str:
    return path if path.endswith(os.sep) else path + os.sep


def native(text: str) -> str:
    """A path or pattern typed with either separator, written with the one of this system."""
    return text.replace("/" if os.sep == "\\" else "\\", os.sep)


def storable(name: str) -> bool:
    """Whether a name can be stored. Python keeps the bytes of a name that is not valid Unicode as lone
    surrogates, which SQLite refuses."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True
