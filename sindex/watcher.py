"""The watcher process (Linux): notices changes as they happen and writes them down for the indexer.

inotify only reports to a process that is listening, and only about folders that are watched one by one. The indexer
is replaced every few thousand files and would lose its watches, so this small process keeps them. It runs as a
child of the service, never opens a file and never touches the database; see platform/spool.py for what it writes.

Order matters everywhere: a folder is watched first and looked into afterwards, so whatever appears in between is
seen by one of the two.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from pathlib import Path

from . import config
from .changes import REASON_CREATE, REASON_DATA, REASON_DELETE, REASON_RENAME_NEW, REASON_RENAME_OLD
from .extract import file_ext, kind_of, lists_name_only
from .filters import A_DIRECTORY, A_HIDDEN, PathFilter
from .paths import storable
from .platform import default_roots, device_of, file_attributes, same_volume
from .platform.inotify import (
    IN_CLOSE_WRITE,
    IN_CREATE,
    IN_DELETE,
    IN_IGNORED,
    IN_ISDIR,
    IN_MOVED_FROM,
    IN_MOVED_TO,
    IN_Q_OVERFLOW,
    Inotify,
    WatchLimitError,
    max_user_watches,
)
from .platform.linux import idle_io, reports_changes
from .platform.spool import SpoolWriter

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_GAVE_UP = 4  # too few watches: starting again does not help until a setting changes
SHARE = 0.75  # of the watches the system allows a user; editors and file managers need some too
FOLDERS_PER_STEP = 100  # watched between two looks at the events
SETTLE_SECONDS = 0.2  # events are read this often while they keep coming, not one by one
FLUSH_SECONDS = 2.0
FLUSH_CHANGES = 5000
ROOTS_SECONDS = 30.0  # how often the roots are checked for a disk that was mounted or unmounted
OVERFLOW_PAUSE = 30.0  # doubled up to the maximum while events keep getting lost
MAX_OVERFLOW_PAUSE = 900.0
REASONS = {IN_CLOSE_WRITE: REASON_DATA, IN_CREATE: REASON_CREATE, IN_DELETE: REASON_DELETE,
           IN_MOVED_FROM: REASON_RENAME_OLD, IN_MOVED_TO: REASON_RENAME_NEW}


class EventsLostError(Exception):
    """More happened than the kernel keeps for us."""


class Watcher:
    def __init__(self, cfg: config.Config, roots: list[str], spool: SpoolWriter, stop_fd: int) -> None:
        """Stops when `stop_fd` is closed at its other end."""
        self.cfg = cfg
        self.filter = PathFilter(cfg, roots)
        self.spool = spool
        self.stop_fd = stop_fd
        self.max_watches = int(max_user_watches() * SHARE)
        self.notify: Inotify
        self.folders: dict[int, str] = {}  # by watch
        # folders to watch, with the device of their tree; without one: everything below the folder is watched now
        self.todo: list[tuple[str, int | None]] = []
        self.changes: dict[tuple[str, bool], int] = {}  # (path, is folder) -> reasons, not written yet
        self.root_ids: dict[str, tuple[int, int] | None] = {}

    # ---- life ------------------------------------------------------------

    def run(self) -> int:
        pause = OVERFLOW_PAUSE
        while True:
            started = time.monotonic()
            try:
                self.notify = Inotify()
                try:
                    self._watch()
                    return EXIT_OK
                except EventsLostError:
                    self.spool.starting()
                    if time.monotonic() - started > MAX_OVERFLOW_PAUSE:
                        pause = OVERFLOW_PAUSE
                    log.warning("too many changes at once, some were lost; all folders are looked through again "
                                "in %.0f s", pause)
                    if self._sleep(pause):
                        return EXIT_OK
                    pause = min(pause * 2, MAX_OVERFLOW_PAUSE)
                finally:
                    self.notify.close()
            except WatchLimitError as e:
                reason = (f"more than {len(self.folders):,} folders would have to be watched, and the system allows "
                          f"{max_user_watches():,} watches for all programs (fs.inotify.max_user_watches)")
                log.warning("%s (%s)", reason, e)
                self.spool.fail(reason)
                return EXIT_GAVE_UP

    def _sleep(self, seconds: float) -> bool:
        """Wait without reading events; True when it is time to stop."""
        deadline = time.monotonic() + seconds
        while (left := deadline - time.monotonic()) > 0:
            if self.notify.wait(0, self.stop_fd):
                return True
            time.sleep(min(left, 0.5))
        return False

    def _watch(self) -> None:
        """Watch all roots until it is time to stop."""
        self.folders.clear()
        self.todo.clear()
        self.changes.clear()
        self.root_ids = dict.fromkeys(self.filter.roots)
        self._check_roots()
        started = time.monotonic()
        ready = False
        flush_at = 0.0
        roots_at = started + ROOTS_SECONDS
        while True:
            for _ in range(min(FOLDERS_PER_STEP, len(self.todo))):
                if self.todo:
                    self._watch_next()
            now = time.monotonic()
            if self.todo:
                timeout = 0.0
            elif not ready:
                ready = True
                self.changes.clear()  # the full scan that follows finds them
                self.spool.begin()
                log.info("watching %d folders, ready after %.1f s", len(self.folders), now - started)
                continue
            else:
                timeout = max(0.0, (min(flush_at, roots_at) if self.changes else roots_at) - now)
            if self.notify.wait(timeout, self.stop_fd):
                if ready:
                    self._flush()
                return
            had_changes = bool(self.changes)
            events = 0
            for watch, mask, name in self.notify.read():
                self._on_event(watch, mask, name)
                events += 1
            now = time.monotonic()
            if self.changes and not had_changes:
                flush_at = now + FLUSH_SECONDS
            if ready and self.changes and (now >= flush_at or len(self.changes) >= FLUSH_CHANGES):
                self._flush()
            if now >= roots_at:
                roots_at = now + ROOTS_SECONDS
                self._check_roots()
            if events and not self.todo:
                time.sleep(SETTLE_SECONDS)

    # ---- folders -----------------------------------------------------------

    def _check_roots(self) -> None:
        """Watch the roots that are new: at the start, or because their disk was mounted, or they were replaced."""
        for root, known in self.root_ids.items():
            try:
                st = os.stat(root)
                current = (st.st_dev, st.st_ino)
            except OSError:
                current = None
            if current == known:
                continue
            self.root_ids[root] = current
            self._forget(root)
            if current is not None and reports_changes(root):
                self._watch_tree(root, current[0])

    def _watch_tree(self, folder: str, device: int) -> None:
        self.todo.append((folder, None))  # taken after everything below
        self.todo.append((folder, device))

    def _watch_next(self) -> None:
        folder, device = self.todo.pop()
        if device is None:
            # only now: whoever looks through it because of this record finds what came before the watches
            self._note(folder, REASON_RENAME_NEW, is_dir=True)
            return
        watch = self.notify.add(folder)
        if watch is None:
            return
        self.folders[watch] = folder
        if len(self.folders) > self.max_watches:
            raise WatchLimitError(f"{SHARE:.0%} of them are used")
        try:
            with os.scandir(folder) as entries:
                for e in entries:
                    if not storable(e.name) or not e.is_dir(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                    if same_volume(st, device) and not self.filter.skip_dir_entry(
                            e.path, e.name, file_attributes(st, e.name)):
                        self.todo.append((e.path, device))
        except OSError as e:
            log.debug("cannot list %s: %s", folder, e)  # gone again, or not ours to read; so says the scanner too

    def _forget(self, folder: str) -> None:
        """Drop the watches of a folder that is not there any more: they would report under its old name."""
        prefix = folder.rstrip(os.sep) + os.sep
        for watch in [w for w, path in self.folders.items() if path == folder or path.startswith(prefix)]:
            del self.folders[watch]
            self.notify.remove(watch)

    # ---- changes -------------------------------------------------------------

    def _note(self, path: str, reason: int, *, is_dir: bool) -> None:
        self.changes[path, is_dir] = self.changes.get((path, is_dir), 0) | reason

    def _on_event(self, watch: int, mask: int, name: str) -> None:
        if mask & IN_Q_OVERFLOW:
            raise EventsLostError
        if mask & IN_IGNORED:
            self.folders.pop(watch, None)
            return
        folder = self.folders.get(watch)
        if folder is None or not name or not storable(name):
            return
        path = os.path.join(folder, name)
        reason = REASONS.get(mask & (IN_CLOSE_WRITE | IN_CREATE | IN_DELETE | IN_MOVED_FROM | IN_MOVED_TO), 0)
        hidden = A_HIDDEN if name.startswith(".") else 0
        if not mask & IN_ISDIR:
            if self._file_matters(path, name, hidden, written=bool(mask & IN_CLOSE_WRITE)):
                self._note(path, reason, is_dir=False)
        elif not self.filter.skip_dir_entry(path, name, A_DIRECTORY | hidden):
            if mask & IN_MOVED_FROM:
                self._forget(path)
            if mask & (IN_MOVED_FROM | IN_DELETE):
                self._note(path, reason, is_dir=True)
            else:
                self._on_new_folder(folder, path)

    def _file_matters(self, path: str, name: str, attrs: int, *, written: bool) -> bool:
        ext = file_ext(name)
        if kind_of(ext, self.cfg) is None and (written or not lists_name_only(ext, self.cfg)):
            return False  # nobody reads what was written to a file that is listed by its name alone
        return not self.filter.skip_file_entry(path, name, attrs)

    def _on_new_folder(self, parent: str, path: str) -> None:
        try:
            device = device_of(parent)
            if same_volume(os.stat(path, follow_symlinks=False), device):
                self._watch_tree(path, device)
        except OSError as e:
            log.debug("%s is gone again: %s", path, e)  # which has an event of its own

    def _flush(self) -> None:
        folders = {path for path, is_dir in self.changes if is_dir}
        self.spool.add((path, reason, is_dir) for (path, is_dir), reason in self.changes.items()
                       if not _below(path, folders))
        self.changes.clear()


def _below(path: str, folders: set[str]) -> bool:
    """Whether one of `folders` holds `path`: that one is looked through as a whole."""
    if not folders:
        return False
    while (parent := os.path.dirname(path)) != path:
        if parent in folders:
            return True
        path = parent
    return False


def _apply_priority(cfg: config.Config) -> None:
    # not SCHED_IDLE, which may get no turn for seconds while the computer is busy: that is when events are lost
    os.nice(10)
    if cfg.background_io:
        idle_io()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sindex.watcher")
    ap.add_argument("--data-dir", type=Path, required=True)
    ap.add_argument("--spool-fd", type=int, required=True, help="the locked spool, opened by the supervisor")
    ap.add_argument("--root", action="append", help="watch this folder (repeatable; overrides config)")
    args, _ = ap.parse_known_args(argv)  # the others are meant for the indexer

    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C in a console: the supervisor stops us
    cfg = config.load(args.data_dir)
    config.setup_logging(cfg.data_dir, "watcher")
    _apply_priority(cfg)
    roots = args.root or cfg.roots or default_roots()
    return Watcher(cfg, roots, SpoolWriter(args.spool_fd), stop_fd=0).run()


if __name__ == "__main__":
    sys.exit(main())
