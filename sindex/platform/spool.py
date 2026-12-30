"""The file through which the watcher process hands changed paths to the indexer.

Its first line is empty text while the watcher is getting ready, then {"id": n}, or {"failed": why} when it gave
up. One line per change follows. The indexer reads it like the NTFS change journal: an id, and a position in it. A
new id means that changes may have been lost, so everything has to be looked through again; that is also how the
file is kept small.

The writer holds a lock on the file as long as it lives, so a file left by a process that was killed, or by the
previous login, is recognised.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from ..changes import Change, JournalError, JournalStarting
from ..paths import with_sep
from .posix import keep_private

FILE_NAME = "changes.spool"
MAX_BYTES = 8_000_000  # about 80,000 changes; reading them all costs more than looking through the folders
BUFFER = 64 * 1024
HEADER_BYTES = 1024
LOCK_ATTEMPTS = 10


def spool_path(data_dir: Path) -> Path:
    return data_dir / FILE_NAME


def create(data_dir: Path) -> int:
    """An empty, locked spool; the descriptor is for the watcher process. BlockingIOError when one is running."""
    import fcntl

    path = spool_path(data_dir)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600)
    try:
        for attempt in range(LOCK_ATTEMPTS):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:  # an indexer that looks whether the lock is held has it for a moment
                if attempt == LOCK_ATTEMPTS - 1:
                    raise
                time.sleep(0.05)
        os.ftruncate(fd, 0)
        keep_private(path)
    except BaseException:
        os.close(fd)
        raise
    return fd


class SpoolWriter:
    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.size = 0

    def _write(self, data: bytes) -> None:
        while data:
            written = os.write(self.fd, data)
            self.size += written
            data = data[written:]

    def _restart(self, header: dict | None) -> None:
        os.ftruncate(self.fd, 0)
        self.size = 0
        if header is not None:
            self._write(json.dumps(header).encode() + b"\n")

    def starting(self) -> None:
        self._restart(None)

    def begin(self) -> None:
        """From here on every change is reported; what happened before has to be looked for."""
        self._restart({"id": time.time_ns()})

    def fail(self, reason: str) -> None:
        self._restart({"failed": reason})

    def add(self, changes: Iterable[tuple[str, int, bool]]) -> None:
        """Append (path, reason, is_dir) records."""
        if self.size > MAX_BYTES:
            self.begin()
            return
        self._write("".join(json.dumps([path, reason, int(is_dir)], ensure_ascii=False) + "\n"
                            for path, reason, is_dir in changes).encode("utf-8"))


class SpoolReader:
    """The changes below one root folder, with the interface of usn.Journal."""

    def __init__(self, data_dir: Path, root: str) -> None:
        self.path = spool_path(data_dir)
        self.root = root
        self.next_usn = 0

    def close(self) -> None:
        """Nothing is kept open: the file may belong to a watcher that is replaced meanwhile."""

    def query(self) -> tuple[int, int, int]:
        """(id, lowest valid position, next position)."""
        import fcntl

        try:
            with open(self.path, "rb", buffering=0) as f:
                try:
                    fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    live = True
                else:
                    live = False
                header = f.read(HEADER_BYTES)
                size = os.fstat(f.fileno()).st_size
        except FileNotFoundError:
            raise JournalError("changes are not being watched", rescan=False) from None
        except OSError as e:
            raise JournalError(f"cannot read {self.path}: {e}", rescan=False) from e
        info, start = _parse_header(header)
        if "failed" in info:
            raise JournalError(str(info["failed"]), rescan=False)
        if not live:
            raise JournalError("changes are not being watched", rescan=False)
        if "id" not in info:
            raise JournalStarting("the folders are being prepared for watching")
        return info["id"], start, max(size, start)

    def read(self, start: int, journal_id: int,
             wanted: Callable[..., bool] = lambda name, reason, *, is_dir: True) -> Iterator[Change]:
        """Yield the changes after `start`; `self.next_usn` tracks progress."""
        self.next_usn = start
        prefix = with_sep(self.root)
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                while True:
                    lines = f.readlines(BUFFER)
                    # a watcher that started again meanwhile has replaced the text: check before using any of it
                    if _parse_header(os.pread(f.fileno(), HEADER_BYTES, 0))[0].get("id") != journal_id:
                        raise JournalError("the record of changes was started again", rescan=True)
                    for line in lines:
                        if not line.endswith(b"\n"):
                            return  # still being written
                        path, reason, is_dir = json.loads(line)
                        if path == self.root or path.startswith(prefix):
                            parent, name = os.path.split(path)
                            if wanted(name, reason, is_dir=bool(is_dir)):
                                yield Change(parent, name, reason, bool(is_dir))
                        self.next_usn += len(line)
                    if not lines:
                        return
        except (OSError, ValueError) as e:
            raise JournalError(f"cannot read {self.path}: {e}", rescan=True) from e


def _parse_header(data: bytes) -> tuple[dict, int]:
    """(header, length of its line); an empty header when the first line is not complete."""
    line, newline, _ = data.partition(b"\n")
    if not newline:
        return {}, 0
    try:
        info = json.loads(line)
    except ValueError:
        return {}, 0
    return (info, len(line) + 1) if isinstance(info, dict) else ({}, 0)
