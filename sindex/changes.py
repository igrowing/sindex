"""What a change source (the NTFS journal today) reports to the indexer; no OS code."""

from __future__ import annotations

import os
from dataclasses import dataclass

# the values are those of the NTFS change journal
REASON_DATA = 0x1 | 0x2 | 0x4  # overwrite, extend, truncation
REASON_CREATE = 0x100
REASON_DELETE = 0x200
REASON_RENAME_OLD = 0x1000
REASON_RENAME_NEW = 0x2000
REASON_MASK = REASON_DATA | REASON_CREATE | REASON_DELETE | REASON_RENAME_OLD | REASON_RENAME_NEW


class JournalError(Exception):
    """Journal failure. `rescan`: the journal stays usable after a full rescan
    (records were purged); otherwise fall back to periodic rescans."""

    def __init__(self, msg: str, *, rescan: bool) -> None:
        super().__init__(msg)
        self.rescan = rescan


class JournalStarting(JournalError):
    """The change source is getting ready: ask again in a moment, and look through everything then."""

    def __init__(self, msg: str) -> None:
        super().__init__(msg, rescan=False)


@dataclass(slots=True)
class Change:
    parent_path: str | None
    name: str
    reason: int
    is_dir: bool

    @property
    def path(self) -> str | None:
        return None if self.parent_path is None else self.parent_path.rstrip(os.sep) + os.sep + self.name
