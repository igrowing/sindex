"""Linux inotify through ctypes: which files change in a set of folders. Importable everywhere, usable on Linux."""

from __future__ import annotations

import ctypes
import errno
import os
import select
import struct
from collections.abc import Iterator
from pathlib import Path

IN_CLOSE_WRITE = 0x8
IN_MOVED_FROM = 0x40
IN_MOVED_TO = 0x80
IN_CREATE = 0x100
IN_DELETE = 0x200
IN_Q_OVERFLOW = 0x4000  # events were lost
IN_IGNORED = 0x8000  # a watch is gone: its folder was deleted or unmounted, or we removed it
IN_ONLYDIR = 0x01000000
IN_EXCL_UNLINK = 0x04000000  # nothing about files that are deleted but still open
IN_ISDIR = 0x40000000
# not IN_MODIFY: it reports every single write, and a file is worth reading once its writer is done
WATCH = IN_CLOSE_WRITE | IN_MOVED_FROM | IN_MOVED_TO | IN_CREATE | IN_DELETE | IN_ONLYDIR | IN_EXCL_UNLINK

LIMIT_FILE = Path("/proc/sys/fs/inotify/max_user_watches")
BUFFER = 64 * 1024
MAX_READS = 16  # buffers per read(): the caller gets to check for other things now and then
_EVENT = struct.Struct("iIII")  # watch, mask, cookie, length of the name that follows


class WatchLimitError(Exception):
    """The system allows no more watches."""


def max_user_watches() -> int:
    return int(LIMIT_FILE.read_text(encoding="ascii"))


def parse_events(raw: bytes) -> Iterator[tuple[int, int, str]]:
    """(watch, mask, name) of every event in what the kernel returned."""
    offset = 0
    while offset < len(raw):
        watch, mask, _, length = _EVENT.unpack_from(raw, offset)
        offset += _EVENT.size
        yield watch, mask, os.fsdecode(raw[offset:offset + length].rstrip(b"\0"))
        offset += length


class Inotify:
    def __init__(self) -> None:
        self._libc = ctypes.CDLL(None, use_errno=True)
        self._libc.inotify_init1.argtypes = [ctypes.c_int]
        self._libc.inotify_init1.restype = ctypes.c_int
        self._libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self._libc.inotify_add_watch.restype = ctypes.c_int
        self._libc.inotify_rm_watch.argtypes = [ctypes.c_int, ctypes.c_int]
        self._libc.inotify_rm_watch.restype = ctypes.c_int
        self.fd = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            err = ctypes.get_errno()
            if err in (errno.EMFILE, errno.ENOMEM):
                raise WatchLimitError(f"inotify is not available: {os.strerror(err)}")
            raise OSError(err, os.strerror(err))

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def add(self, folder: str) -> int | None:
        """Watch `folder` and return the number of the watch (the same one when it was watched already).
        None when it is gone or may not be read."""
        watch = self._libc.inotify_add_watch(self.fd, os.fsencode(folder), WATCH)
        if watch >= 0:
            return watch
        err = ctypes.get_errno()
        if err in (errno.ENOSPC, errno.ENOMEM):
            raise WatchLimitError(os.strerror(err))
        if err in (errno.ENOENT, errno.ENOTDIR, errno.EACCES, errno.ELOOP, errno.ENAMETOOLONG, errno.EIO,
                   errno.ESTALE, errno.ENODEV, errno.EPERM):
            return None
        raise OSError(err, os.strerror(err), folder)

    def remove(self, watch: int) -> None:
        self._libc.inotify_rm_watch(self.fd, watch)  # fails only when the watch is gone already

    def read(self) -> Iterator[tuple[int, int, str]]:
        """The events that are waiting; does not block."""
        for _ in range(MAX_READS):
            try:
                raw = os.read(self.fd, BUFFER)
            except BlockingIOError:
                return
            yield from parse_events(raw)

    def wait(self, timeout: float, stop_fd: int) -> bool:
        """Sleep until something changes, `timeout` seconds have passed or `stop_fd` is closed or written to;
        True in the last case."""
        poll = select.poll()
        poll.register(self.fd, select.POLLIN)
        poll.register(stop_fd, select.POLLIN)
        return any(fd == stop_fd for fd, _ in poll.poll(max(0, round(timeout * 1000))))
