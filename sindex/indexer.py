"""The indexer process: scans, follows the record of changes, extracts and stores text.

Runs as a child of the service and exits with EXIT_RECYCLE after a number of files
(or when its memory grows) so the supervisor can start a fresh process; all work
is persisted in the queue table, so nothing is lost.

Control from the web UI goes through files in the data directory, so the web
side never has to write to the database:
    paused            exists -> indexing is paused
    requests/*.json   {"path": ...} -> reindex a file or folder
    status.json       written by the indexer
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from . import config, control, db, scanner
from .changes import REASON_DELETE, REASON_RENAME_NEW, REASON_RENAME_OLD, Change, JournalError, JournalStarting
from .extract import file_ext, kind_of, lists_name_only, max_bytes
from .extract.job import Chunk, Result, Task
from .extract.pool import make_runner
from .filters import SKIP_FILE_ATTRS, PathFilter
from .paths import fold
from .platform import (
    default_roots,
    file_access,
    file_attributes,
    keep_private,
    mount_of,
    open_journal,
    volume_key,
)
from .throttle import Stopped, Throttle, apply_process_limits, rss_bytes, stdin_closed

if TYPE_CHECKING:
    from .platform.spool import SpoolReader
    from .usn import Journal

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_CONFIG = 2  # the configuration cannot be used; restarting does not help until it is fixed
EXIT_RECYCLE = 3
DIR_REASONS = REASON_RENAME_OLD | REASON_RENAME_NEW | REASON_DELETE
QUEUE_BATCH = 50  # queue rows looked at per round
MEASURE_BATCH = 500  # files of an older index whose stored text is measured per idle round (see _measure_text)
PROGRESS_EVERY = 1000  # log a progress line after this many indexed files
STDIN_POLL_SECONDS = 1.0  # how often the supervisor's stdin pipe is checked
MAX_CHUNKS = (1 << db.CHUNK_BITS) - 1  # chunks of one file: the rowid range reserved for it
CHUNK_SOURCE = {db.STAGE_TEXT: "text", db.STAGE_META: "meta"}  # extraction stages this indexer processes


@dataclass
class Volume:
    letter: str
    roots: list[str]
    fs: str = ""
    journal: Journal | SpoolReader | None = None  # what tells about changes; without it: periodic rescans
    starting: bool = False  # it exists but does not answer yet
    problem: str = ""  # why there is none
    journal_id: int | None = None
    next_usn: int | None = None
    last_full_scan: float | None = None
    scanned_roots: list[str] = field(default_factory=list)
    needs_scan: bool = False
    next_poll: float = 0.0


@dataclass(slots=True)
class _Job:
    """A file whose text is being extracted (by the runner) and stored (by us, chunk by chunk)."""

    file_id: int  # also the job id: unique among the files in flight
    path: str
    kind: str
    stage: str
    seq: int = 0  # chunks stored so far
    text_bytes: int = 0  # their size; a file is read by one stage (scanner.queue_target), so this is all its text


class _DiskMissing(Exception):
    """The disk of a queued file is not mounted; its queue row must stay."""


class Indexer:
    def __init__(self, cfg: config.Config, roots: list[str] | None = None,
                 stop: threading.Event | None = None, *, until_idle: bool = False,
                 limits: bool = True) -> None:
        self.cfg = cfg
        self.stop = stop or threading.Event()
        self.until_idle = until_idle
        self.limits = limits
        self.filter = PathFilter(cfg, roots or cfg.roots or default_roots())
        self.throttle = Throttle(cfg, self.stop, extra_pause=self._user_pause, on_pause=self._on_pause)
        self.paused_flag = cfg.data_dir / "paused"
        self.requests_dir = cfg.data_dir / "requests"
        self.status_path = cfg.data_dir / "status.json"
        self.volumes: list[Volume] = []
        self._pending_rules: dict | None = None  # indexing rules to remember once the rescan they caused is done
        self.files_done = 0
        self.dirty = False
        self.runner = make_runner(cfg, self.throttle, self.paused_flag)
        self.jobs: dict[int, _Job] = {}  # files being extracted right now, by file id
        self._progress_at = time.monotonic()
        # write batching: one transaction spans many files (see _commit)
        self.in_txn = False
        self.batch_files = 0
        self.batch_chars = 0
        self.batch_started = 0.0
        # stored text plus its index pages take roughly 1.5x the characters in the cache
        self.batch_max_chars = max(1_000_000, cfg.sqlite_cache_mb * 1_000_000 // 2)
        self._status_state = ""
        self._status_at = 0.0
        self._missing: set[str] = set()  # roots whose disk is not mounted (see _check_disks)
        self._measured_up_to = 0  # file ids below this have their text measured (see _measure_text)
        self.conn: sqlite3.Connection

    # ---- control plane -------------------------------------------------

    def _user_pause(self) -> str | None:
        return "paused by user" if self.paused_flag.exists() else None

    def _on_pause(self, reason: str | None) -> None:
        if reason and not self.jobs:
            self._commit()  # do not sit on uncommitted work while paused
        self._status("paused" if reason else "working", reason or "", force=True)

    # ---- write batching ------------------------------------------------
    #
    # Every commit appends whole 4 KB pages to the WAL and makes FTS5 write a new small
    # segment that is merged and rewritten later, so committing per file multiplies the
    # bytes written (SSD wear). Instead a transaction stays open across many files and
    # is committed when it holds enough work, is old enough, or the indexer goes
    # idle, is paused, recycles or stops. A file's queue row is deleted in the same
    # transaction as its index rows, so a crash loses at most the uncommitted batch,
    # which is simply redone from the queue: never half a file. Files are extracted in
    # parallel, so a commit waits until the files in flight are complete (_settle): a
    # committed half file would be visible to searches until it is finished.
    #
    # Two things must hold for this to save writes (measured, see docs/performance.md):
    #  - no SAVEPOINT per file: FTS5 flushes to a new segment at every savepoint, which
    #    brings the small-segment write amplification straight back. Interrupted files
    #    are instead removed again by _abandon_jobs().
    #  - the batch must fit in SQLite's page cache: otherwise dirty pages spill to the
    #    WAL mid-transaction and hot pages get written over and over. batch_max_chars
    #    is derived from sqlite_cache_mb. It is checked before each new file, so the files
    #    already in flight can overshoot it by their own size.

    def _begin(self) -> None:
        if not self.in_txn:
            self.conn.execute("BEGIN")
            self.in_txn = True
            self.batch_started = time.monotonic()

    def _commit(self) -> None:
        assert not self.jobs, "committing while files are still being extracted"
        if self.in_txn:
            self.conn.execute("COMMIT")
            self.in_txn = False
            self.batch_files = 0
            self.batch_chars = 0

    def _rollback(self) -> None:
        if self.in_txn:
            self.in_txn = False
            self.conn.execute("ROLLBACK")

    def _batch_due(self) -> bool:
        return (self.batch_files + len(self.jobs) >= self.cfg.commit_every_files  # files in flight will join it
                or self.batch_chars >= self.batch_max_chars
                or time.monotonic() - self.batch_started >= self.cfg.commit_every_seconds)

    def _status(self, state: str, detail: str = "", *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and state == self._status_state and now - self._status_at < 10:
            return  # rate-limit per-file updates: status.json is rewritten each time
        self._status_state, self._status_at = state, now
        data = {
            "state": state, "detail": detail, "pid": os.getpid(),
            "rss_mb": round(rss_bytes() / 1048576, 1), "files_done": self.files_done,
            "paused_reason": self.throttle.paused_reason, "roots": self.filter.roots,
            "usn": {v.letter: v.journal is not None for v in self.volumes},
            "usn_problem": {v.letter: v.problem for v in self.volumes if v.problem},
            "file_access": file_access(), "updated": time.time(),
        }
        tmp = self.status_path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.status_path)
        except (OSError, MemoryError) as e:
            # best effort. At the memory cap even opening a small file can fail, and losing the
            # status file must not turn a normal exit or recycle into a crash
            log.debug("status write failed: %s", e)

    def _take_requests(self) -> None:
        if not self.requests_dir.is_dir():
            return
        for entry in sorted(os.scandir(self.requests_dir), key=lambda e: e.name):
            try:
                self._handle_request(json.loads(Path(entry.path).read_text(encoding="utf-8")))
            except (OSError, ValueError, KeyError, TypeError) as e:
                log.warning("bad request %s: %s", entry.name, e)
            try:
                os.remove(entry.path)
            except OSError as e:
                # the request was already handled; a leftover file only means it is redone once
                log.debug("cannot remove request %s: %s", entry.name, e)

    def _handle_request(self, req: dict) -> None:
        if "status" in req:
            self._retry_status(req["status"])
        elif req.get("rebuild"):
            self._rebuild()
        elif "maintenance" in req:
            action = req["maintenance"]
            if action not in control.MAINTENANCE_ACTIONS:
                raise ValueError(f"unknown maintenance action {action!r}")
            pending = db.get_meta(self.conn, "maintenance_pending", [])
            if action not in pending:
                db.set_meta(self.conn, "maintenance_pending", [*pending, action])
            log.info("maintenance requested: %s (runs when the queue is empty)", action)
        else:
            path = os.path.normpath(req["path"])
            if os.path.isdir(path):
                stage, prio = db.STAGE_DIR, db.PRIORITY_FORCED
            else:
                stage, prio = scanner.queue_target(os.path.basename(path), self.cfg, force=True)
            db.enqueue(self.conn, path, stage, reason="force", priority=prio)
            log.info("reindex requested: %s", path)

    def _rebuild(self) -> None:
        """Start again with an empty index. Only when a disk is missing are the files replaced one by one instead:
        those on that disk could not be read again, so they must stay."""
        self._settle()  # files in flight belong to the old index
        missing = [root for root in self.filter.roots if self._not_mounted(root)]
        self._begin()
        if missing:
            log.info("rebuild requested, but %s is not mounted: the index is kept and its files are read again",
                     ", ".join(missing))
        else:
            log.info("rebuild requested: the index is emptied and every file is read again")
            self._status("rebuilding", force=True)
            db.clear(self.conn)
            self._measured_up_to = 0  # file ids start again
        for root in self.filter.roots:
            db.enqueue(self.conn, root, db.STAGE_DIR, reason="force" if missing else "rebuild",
                       priority=db.PRIORITY_FORCED)
        self._commit()
        if not missing:
            self._shrink_empty()

    def _shrink_empty(self) -> None:
        """Give the disk space of the emptied index back. Next to nothing is left to copy, so it is quick."""
        try:
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.OperationalError as e:
            # a long search holds the database: the free space is used again by the files that follow
            log.warning("the emptied index keeps its size for now: %s", e)

    def _retry_status(self, status: str) -> None:
        """Queue every file that ended with `status` for another attempt (a limit or a rule may have changed)."""
        if status not in control.RETRY_STATUSES:
            raise ValueError(f"cannot retry files with status {status!r}")
        self._begin()
        cursor = self.conn.execute(
            "SELECT d.path, f.name FROM files f JOIN dirs d ON d.id = f.dir_id WHERE f.status = ?", (status,))
        count = 0
        while rows := cursor.fetchmany(500):
            for d, name in rows:
                stage, prio = scanner.queue_target(name, self.cfg, force=True)
                db.enqueue(self.conn, os.path.join(d, name), stage, reason="force", priority=prio)
            count += len(rows)
        log.info("retry requested: %d files with status %s", count, status)

    def _run_maintenance(self) -> bool:
        """Do one pending maintenance job; only called when the queue is empty and nothing is uncommitted.

        These rewrite much of the database (SSD writes) and cannot be interrupted, so they are only run on
        request. The request is dropped before the work starts: a job that kills the process must not be
        retried forever.
        """
        pending = db.get_meta(self.conn, "maintenance_pending", [])
        if not pending:
            return False
        action = pending[0]
        db.set_meta(self.conn, "maintenance_pending", pending[1:])
        self._status("maintenance", action, force=True)
        mb_before, started = control.db_size_bytes(self.cfg) / 1048576, time.monotonic()
        log.info("maintenance: %s (database is %.0f MB)", action, mb_before)
        if action == "optimize":
            self.conn.execute("INSERT INTO chunks(chunks) VALUES ('optimize')")  # one segment: smaller and faster
        else:
            self.conn.execute("VACUUM")
        self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        mb_after, seconds = control.db_size_bytes(self.cfg) / 1048576, round(time.monotonic() - started, 1)
        db.set_meta(self.conn, "last_maintenance", {"action": action, "at": time.time(), "seconds": seconds,
                                                    "mb_before": round(mb_before, 1), "mb_after": round(mb_after, 1)})
        log.info("maintenance %s done in %.1f s: %.0f MB -> %.0f MB", action, seconds, mb_before, mb_after)
        return True

    def _measure_text(self) -> bool:
        """Fill in files.text_bytes for files indexed before schema 3, one batch per idle round. It reads their
        stored text once and rewrites the files table's pages once; new files get it as they are indexed."""
        rows = self.conn.execute(
            "SELECT id FROM files WHERE id > ? AND text_bytes IS NULL AND status != 'indexing' ORDER BY id LIMIT ?",
            (self._measured_up_to, MEASURE_BATCH)).fetchall()
        if not rows:
            return False
        self._status("measuring", f"stored text of {len(rows)} files", force=True)
        self._begin()
        for (file_id,) in rows:
            self.throttle.checkpoint()
            self.conn.execute("UPDATE files SET text_bytes = ? WHERE id = ?",
                              (db.stored_text_bytes(self.conn, file_id), file_id))
        self._commit()
        self._measured_up_to = rows[-1][0]
        if len(rows) < MEASURE_BATCH:
            log.info("stored text measured for the files of an older index")
        return True

    # ---- main loop -----------------------------------------------------

    def run(self) -> int:
        if self.limits:
            apply_process_limits(self.cfg)
        try:
            db.check_location(self.cfg.db_path)
        except db.DbLocationError as e:
            log.error("%s", e)
            self._status("error", str(e), force=True)
            self.runner.close()
            return EXIT_CONFIG
        self.conn = db.connect(self.cfg.db_path, wal_pages=self.cfg.wal_autocheckpoint_pages,
                               cache_mb=self.cfg.sqlite_cache_mb)
        keep_private(self.cfg.db_path)  # SQLite gives its -wal and -shm files the same mode
        db.init(self.conn)
        log.info("indexer started; roots: %s", ", ".join(self.filter.roots))
        clean = True
        try:
            self._prune_removed_roots()
            self._migrate_queue_priorities()
            self._load_volumes()
            return self._loop()
        except Stopped:
            self._abandon_jobs()
            return EXIT_OK
        except KeyboardInterrupt:
            self._abandon_jobs()
            raise
        except BaseException:
            clean = False  # unexpected (e.g. a database error): do not trust the open batch
            raise
        finally:
            self.runner.close()
            try:
                # after a stop the finished files are consistent (_abandon_jobs() removed the
                # interrupted ones); an unfinished file would just be redone from the queue
                self._commit() if clean else self._rollback()
            except sqlite3.Error:
                log.exception("closing the open batch failed")
            self._status("stopped", force=True)
            for v in self.volumes:
                if v.journal:
                    v.journal.close()
            self.conn.close()

    def _loop(self) -> int:
        while True:
            self.throttle.wait_while_paused()
            self._take_requests()
            self._check_disks()
            did = self._full_scans()
            did |= self._poll_journals()
            did |= self._process_queue()
            if self._should_recycle():
                self._drain()  # the files in flight are complete before the process goes away
                log.info("recycling after %d files (rss %.0f MB)", self.files_done, rss_bytes() / 1048576)
                return EXIT_RECYCLE
            if not did:
                self._commit()
                if self._run_maintenance() or self._measure_text():
                    continue
                if self.until_idle and not any(v.starting for v in self.volumes):
                    return EXIT_OK
                self._idle()

    def _should_recycle(self) -> bool:
        return (self.files_done >= self.cfg.recycle_after_files
                or rss_bytes() > self.cfg.recycle_rss_mb * 1048576
                or self.runner.wants_recycle)

    def _idle(self) -> None:
        if self.dirty:
            self.dirty = False
            # a small incremental merge keeps the FTS index compact without a big optimize
            self.conn.execute("INSERT INTO chunks(chunks, rank) VALUES ('merge', 64)")
        starting = any(v.starting for v in self.volumes)
        detail = "preparing to notice changes" if starting else ""
        if self._missing:
            detail = f"waiting for the disk of {', '.join(sorted(self._missing))}"
        self._status("idle", detail)
        now = time.monotonic()
        wake = [now if v.starting else v.next_poll for v in self.volumes if v.journal]
        delay = min([30.0] + [max(1.0, w - now) for w in wake])
        self.throttle.sleep(delay)

    # ---- volumes, scans and the journal --------------------------------

    def _prune_removed_roots(self) -> None:
        """Forget files under roots that were removed from the configuration."""
        roots = sorted(fold(r) for r in self.filter.roots)
        if db.get_meta(self.conn, "roots") == roots:
            return
        removed = 0
        for dir_id, d in self.conn.execute("SELECT id, path FROM dirs").fetchall():
            if self.filter.root_of(d) is None:
                self.conn.execute("BEGIN")
                for (fid,) in self.conn.execute("SELECT id FROM files WHERE dir_id = ?", (dir_id,)).fetchall():
                    db.delete_file(self.conn, fid)
                    removed += 1
                removed += self.conn.execute("DELETE FROM names WHERE dir_id = ?", (dir_id,)).rowcount
                self.conn.execute("DELETE FROM dirs WHERE id = ?", (dir_id,))
                self.conn.execute("COMMIT")
        db.set_meta(self.conn, "roots", roots)
        if removed:
            log.info("removed %d files outside the configured roots", removed)

    def _migrate_queue_priorities(self) -> None:
        """One-time fix for files queued before the easy/hard split existed.

        Every STAGE_TEXT file used to be enqueued at PRIORITY_TEXT_EASY, whatever its kind. `enqueue()`
        merges priorities with min(), so a later rescan of an already-queued PDF cannot raise it back to
        PRIORITY_TEXT_HARD on its own; without this, PDFs queued by an older version keep running ahead
        of plain text files forever. Runs once (a meta flag records that), since after this every queued
        file gets its priority right from `scanner.queue_priority()` at enqueue time.
        """
        if db.get_meta(self.conn, "queue_priorities_migrated"):
            return
        rows = self.conn.execute("SELECT path FROM queue WHERE stage = ? AND priority = ?",
                                 (db.STAGE_TEXT, db.PRIORITY_TEXT_EASY)).fetchall()
        fixed = 0
        self.conn.execute("BEGIN")
        for (path,) in rows:
            if scanner.queue_priority(os.path.basename(path), self.cfg) != db.PRIORITY_TEXT_EASY:
                self.conn.execute("UPDATE queue SET priority = ? WHERE path = ? AND stage = ?",
                                  (db.PRIORITY_TEXT_HARD, path, db.STAGE_TEXT))
                fixed += 1
        db.set_meta(self.conn, "queue_priorities_migrated", True)
        self.conn.execute("COMMIT")
        if fixed:
            log.info("queue: corrected priority for %d files queued before the easy/hard split existed", fixed)

    def _rules(self) -> dict:
        """What decides which files are in the index, apart from the roots (those are compared on their own)."""
        c = self.cfg
        return {
            "exclude_paths": sorted(fold(p) for p in c.builtin_exclude_paths() + c.exclude_paths),
            "exclude_extensions": sorted(c.excluded_exts),
            "exclude_globs": sorted(g.lower() for g in c.exclude_globs),
            "index_hidden": c.index_hidden,
            "text_extensions": sorted(c.text_exts),
            "index_media_metadata": c.index_media_metadata,
            "index_all_names": c.index_all_names,
        }

    def _load_volumes(self) -> None:
        groups: dict[str, list[str]] = {}
        for root in self.filter.roots:
            groups.setdefault(volume_key(root), []).append(root)
        now = time.time()
        for letter, roots in groups.items():
            v = Volume(letter, roots)
            row = self.conn.execute(
                "SELECT roots, journal_id, next_usn, last_full_scan FROM volumes WHERE letter = ?",
                (letter,)).fetchone()
            if row:
                v.scanned_roots = json.loads(row[0] or "[]")
                v.journal_id, v.next_usn, v.last_full_scan = row[1], row[2], row[3]
            self._open_volume(v)
            if v.journal is None:
                v.needs_scan = v.last_full_scan is None or now - v.last_full_scan > self.cfg.rescan_hours * 3600
            if sorted(fold(r) for r in roots) != sorted(fold(r) for r in v.scanned_roots):
                v.needs_scan = True
            self.volumes.append(v)
        rules = self._rules()
        if db.get_meta(self.conn, "rules") != rules:
            # files that are excluded now must leave the index, and files that are allowed now must enter it
            log.info("indexing rules changed; rescanning")
            self._pending_rules = rules
            for v in self.volumes:
                v.needs_scan = True

    def _open_volume(self, v: Volume) -> None:
        """Connect to what tells about changes on `v`, and find out whether anything was missed since last time."""
        v.starting = False
        v.next_poll = time.monotonic() + self.cfg.usn_poll_seconds
        try:
            if v.journal is None:
                v.fs, v.journal = open_journal(v.letter, self.cfg.data_dir)
            if v.journal:
                jid, lowest, _ = v.journal.query()
                if v.journal_id != jid or v.next_usn is None or v.next_usn < lowest:
                    v.needs_scan = True
                v.problem = ""
        except JournalStarting:
            v.starting = v.needs_scan = True  # it only knows what happens from then on
            v.problem = ""
        except JournalError as e:
            self._drop_journal(v, e)

    def _drop_journal(self, v: Volume, error: JournalError) -> None:
        if str(error) != v.problem:  # it is tried again every time changes are looked for
            log.warning("%s: changes are not reported (%s); rescanning every %d h", v.letter, error,
                        self.cfg.rescan_hours)
            v.problem = str(error)
        if v.journal:
            v.journal.close()
        v.journal, v.starting = None, False

    def _save_volume(self, v: Volume) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO volumes VALUES (?, ?, ?, ?, ?, ?)",
            (v.letter, json.dumps(v.roots), v.fs, v.journal_id, v.next_usn, v.last_full_scan))

    def _not_mounted(self, root: str) -> bool:
        """Whether the disk that held `root` is not mounted now. Its empty folder must not be scanned: every
        file below it would leave the index."""
        mounts = db.get_meta(self.conn, "root_mounts", {})
        mount = mount_of(root)
        known = mounts.get(root)
        # a mount point further down than before is a disk that was added, not one that is missing
        if known and len(mount) < len(known):
            return True
        if mount != (known or ""):
            db.set_meta(self.conn, "root_mounts", {**mounts, root: mount})
        return False

    def _check_disks(self) -> None:
        """Find out which roots are on a disk that is not mounted, as after a login that starts sindex before the
        disks. A scan of such a root is queued: like everything queued below it, it waits until the disk is there."""
        missing = {root for root in self.filter.roots if self._not_mounted(root)}
        for root in sorted(missing - self._missing):
            log.warning("%s not scanned: %s is not mounted; waiting for it", root,
                        db.get_meta(self.conn, "root_mounts", {}).get(root))
            db.enqueue(self.conn, root, db.STAGE_DIR, reason="mounted")
        for root in sorted(self._missing - missing):
            log.info("%s: its disk is mounted, looking for changes", root)
        self._missing = missing

    def _on_missing_disk(self, path: str) -> bool:
        root = self.filter.root_of(path)
        return root is not None and self._not_mounted(root)

    def _full_scans(self) -> bool:
        did = False
        now = time.time()
        for v in self.volumes:
            if v.journal is None and v.last_full_scan and now - v.last_full_scan > self.cfg.rescan_hours * 3600:
                v.needs_scan = True
            if v.starting:
                self._open_volume(v)
            if v.starting or not v.needs_scan:
                continue  # a scan before the changes are recorded would have to be repeated
            start = None
            if v.journal:
                try:
                    start = v.journal.query()  # position recorded before scanning: nothing is missed
                except JournalStarting:
                    v.starting = True
                    continue
                except JournalError as e:
                    self._drop_journal(v, e)
            self._settle()  # the scanner runs its own transactions
            for root in v.roots:
                if self._not_mounted(root):
                    continue
                self._status("scanning", root, force=True)
                scanner.scan(self.conn, root, self.filter, self.throttle,
                             progress=lambda d, n: self._status("scanning", d))
            v.last_full_scan = time.time()
            v.scanned_roots = list(v.roots)
            if start:
                v.journal_id, _, v.next_usn = start
            v.needs_scan = False
            self._save_volume(v)
            did = True
        if self._pending_rules is not None and not any(v.needs_scan for v in self.volumes):
            db.set_meta(self.conn, "rules", self._pending_rules)  # the scans have queued everything that follows
            self._pending_rules = None
        return did

    def _wanted(self, name: str, reason: int, *, is_dir: bool) -> bool:
        if is_dir:
            return bool(reason & DIR_REASONS)
        ext = file_ext(name)
        return kind_of(ext, self.cfg) is not None or lists_name_only(ext, self.cfg)

    def _on_change(self, ch: Change) -> None:
        is_root = ch.is_dir and ch.path in self.filter.roots  # its parent is outside the index
        if ch.parent_path is None or (not is_root and self.filter.dir_excluded(ch.parent_path)):
            return  # parent gone (its own record covers it) or outside the index
        if ch.is_dir:
            db.enqueue(self.conn, ch.path, db.STAGE_DIR, reason="usn")
        elif self.filter.lists_name(ch.path):
            # nothing to extract: listed or dropped right away, a queue row would only double the writes
            self._prepare_file(ch.path, db.STAGE_TEXT, force=False)
        else:
            stage, priority = scanner.queue_target(os.path.basename(ch.path), self.cfg)
            db.enqueue(self.conn, ch.path, stage, reason="usn", priority=priority)

    def _poll_journals(self) -> bool:
        did = False
        now = time.monotonic()
        for v in self.volumes:
            if v.needs_scan or now < v.next_poll:
                continue
            if v.journal is None:
                self._open_volume(v)  # it may be back
                continue
            v.next_poll = now + self.cfg.usn_poll_seconds
            try:
                jid, lowest, nxt = v.journal.query()
                if jid != v.journal_id or v.next_usn < lowest:
                    log.warning("%s: the record of changes was started again; full rescan", v.letter)
                    v.needs_scan = True
                    continue
                if nxt == v.next_usn:
                    continue
                self._settle()  # new changes and the journal position are stored atomically
                self.conn.execute("BEGIN")
                try:
                    count = 0
                    for ch in v.journal.read(v.next_usn, jid, self._wanted):
                        self._on_change(ch)
                        count += 1
                        if count % 200 == 0:
                            self.throttle.checkpoint()
                    v.next_usn = v.journal.next_usn
                    self._save_volume(v)
                    self.conn.execute("COMMIT")
                except BaseException:
                    self.conn.execute("ROLLBACK")
                    raise
                if count:
                    log.info("%s: %d changes reported", v.letter, count)
                    did = True
            except JournalStarting:
                v.starting = v.needs_scan = True
            except JournalError as e:
                if e.rescan:
                    log.warning("%s: %s; full rescan", v.letter, e)
                    v.needs_scan = True
                else:
                    self._drop_journal(v, e)
        return did

    # ---- the queue -------------------------------------------------------

    def _process_queue(self) -> bool:
        # the files already in flight are still queued: ask for that many more rows and skip them
        waiting, params = "", []  # what is on a missing disk stays queued
        for root in self._missing:
            condition, values = db.under("path", root)
            waiting += f" AND NOT {condition}"
            params += values
        rows = self.conn.execute(
            f"SELECT path, stage, reason FROM queue WHERE 1{waiting} ORDER BY priority, enqueued_at LIMIT ?",
            (*params, QUEUE_BATCH + len(self.jobs))).fetchall()
        in_flight = {job.path for job in self.jobs.values()}
        did = False
        for path, stage, reason in rows:
            if stage in (db.STAGE_TEXT, db.STAGE_META) and path in in_flight:
                continue
            did = True
            self.throttle.checkpoint()
            if self.jobs:
                self._pump(0)  # take finished work now: workers block while their output is not read
            if self.in_txn and self._batch_due():
                self._settle()
            if stage == db.STAGE_DIR:
                self._settle()
                self._status("scanning", path, force=True)
                if self._on_missing_disk(path):
                    break  # unmounted a moment ago: _check_disks() takes note of it
                scanner.scan(self.conn, path, self.filter, self.throttle, force=reason == "force")
                self._dequeue(path, stage)
            elif stage in (db.STAGE_TEXT, db.STAGE_META):
                try:
                    self._start_file(path, stage, force=reason == "force")
                except _DiskMissing:
                    break
                if self._should_recycle():
                    break
            else:
                self._dequeue(path, stage)  # stages of later phases
        if not did and self.jobs:
            self._drain()  # nothing new to start: wait for the files in flight
            did = True
        return did

    def _dequeue(self, path: str, stage: str) -> None:
        self.conn.execute("DELETE FROM queue WHERE path = ? AND stage = ?", (path, stage))

    # ---- extraction pipeline -----------------------------------------------
    #
    # A queued file is prepared here (stat, what to do with it, its `files` row), handed to the
    # runner, and its chunks are stored as they come back. Up to `extract_workers` files are in
    # flight, so the runner (not this process) is where the parsing time is spent.

    def _start_file(self, path: str, stage: str, *, force: bool) -> None:
        self._status("indexing", path)
        self._begin()
        extracted, job = self._prepare_file(path, stage, force=force)
        if job is None:
            self._file_done(path, stage, extracted=extracted)
            return
        # tracked from here on, even while it waits for a free worker: its `files` row exists, so a
        # stop must remove it and nothing may commit it half done
        self.jobs[job.file_id] = job
        while not self.runner.has_slot():
            self.throttle.checkpoint()
            self._pump(1.0)
        self.runner.submit(Task(job.file_id, path, job.kind, MAX_CHUNKS))

    def _pump(self, timeout: float) -> None:
        for msg in self.runner.poll(timeout):
            self._on_message(msg)

    def _drain(self) -> None:
        """Wait until every file in flight is complete."""
        while self.jobs:
            self.throttle.checkpoint()
            self._pump(1.0)

    def _settle(self) -> None:
        """Commit at a moment when no file is half done."""
        self._drain()
        self._commit()

    def _abandon_jobs(self) -> None:
        # interrupted: remove the half-indexed files; their queue rows are still there, so they are
        # redone later. (No savepoint: see the note on write batching.)
        for file_id in self.jobs:
            db.delete_file(self.conn, file_id)
        self.jobs.clear()

    def _on_message(self, msg: Chunk | Result) -> None:
        job = self.jobs[msg.job]
        if isinstance(msg, Chunk):
            self.conn.execute("INSERT INTO chunks (rowid, body, source) VALUES (?, ?, ?)",
                              ((job.file_id << db.CHUNK_BITS) + job.seq, msg.text, CHUNK_SOURCE[job.stage]))
            job.seq += 1
            job.text_bytes += len(msg.text.encode("utf-8"))
            self.batch_chars += len(msg.text)
            return
        del self.jobs[msg.job]
        self.conn.execute("UPDATE files SET status = ?, encoding = ?, error = ?, text_bytes = ? WHERE id = ?",
                          (msg.status, msg.encoding, msg.error, job.text_bytes, job.file_id))
        if msg.media is not None:
            db.upsert_media(self.conn, job.file_id, msg.media)
        self._file_done(job.path, job.stage, extracted=True)

    def _file_done(self, path: str, stage: str, *, extracted: bool) -> None:
        self._dequeue(path, stage)
        self.dirty = True
        self.batch_files += 1
        if extracted:
            self.files_done += 1
            if self.files_done % PROGRESS_EVERY == 0:
                self._log_progress()

    def _log_progress(self) -> None:
        stats = control.index_stats(self.conn, self.cfg)
        now = time.monotonic()
        rate = PROGRESS_EVERY / max(now - self._progress_at, 0.001)
        self._progress_at = now
        log.info("progress: %d files indexed, %d files in queue (%.1f files/s)",
                 stats["total_files"], stats["queued"], rate)

    def _prepare_file(self, path: str, stage: str, *, force: bool) -> tuple[bool, _Job | None]:
        """Decide what to do with a queued file and record it as being indexed. Runs inside a transaction.

        Returns whether the file's content is read, and the job that still has to extract its text
        (None when the file was dropped, is unchanged, or is too big).
        """
        conn = self.conn
        d, name = os.path.split(path)
        dir_id = db.find_dir(conn, d)
        row = None if dir_id is None else conn.execute(
            "SELECT id, size, mtime_ns, status FROM files WHERE dir_id = ? AND name = ?", (dir_id, name)).fetchone()
        kind = self.filter.file_kind(path)
        name_only = kind is None and self.filter.lists_name(path)
        try:
            st = os.stat(path, follow_symlinks=False) if kind or name_only else None
        except (FileNotFoundError, NotADirectoryError):
            st = None
        except OSError as e:
            log.debug("cannot stat %s: %s", path, e)
            return False, None  # transient (locked, access denied): keep what we have
        if st is None and (kind or name_only) and self._on_missing_disk(path):
            raise _DiskMissing(path)  # keep what we have, and the queue row
        gone = st is None or not os.path.isfile(path) or file_attributes(st, name) & SKIP_FILE_ATTRS
        if gone or name_only:
            if row:
                db.delete_file(conn, row[0])  # deleted, excluded, or its content is not read any more
            if gone and dir_id is not None:
                db.unlist_name(conn, dir_id, name)
                db.drop_dir_if_empty(conn, dir_id)
            elif name_only:
                db.list_name(conn, db.add_dir(conn, d) if dir_id is None else dir_id, name)
            return False, None
        if row and not force and row[1] == st.st_size and row[2] == st.st_mtime_ns and row[3] != "indexing":
            return False, None  # unchanged ('indexing' is a leftover of an interrupted run: redo)

        if dir_id is None:
            dir_id = db.add_dir(conn, d)
        elif row is None:
            db.unlist_name(conn, dir_id, name)  # it was listed by name while its content was not read
        file_id = conn.execute(
            """INSERT INTO files (dir_id, name, size, mtime_ns, status, indexed_at)
               VALUES (?, ?, ?, ?, 'indexing', ?)
               ON CONFLICT (dir_id, name) DO UPDATE SET
                 name = excluded.name, size = excluded.size, mtime_ns = excluded.mtime_ns,
                 status = 'indexing', encoding = NULL, error = NULL, indexed_at = excluded.indexed_at,
                 text_bytes = NULL
               RETURNING id""",
            (dir_id, name, st.st_size, st.st_mtime_ns, time.time())).fetchone()[0]
        db.delete_chunks(conn, file_id, source=CHUNK_SOURCE[stage])
        if st.st_size > max_bytes(kind, self.cfg):
            conn.execute("UPDATE files SET status = 'too_big', text_bytes = 0 WHERE id = ?", (file_id,))
            return True, None
        return True, _Job(file_id, path, kind, stage)


def _stop_on_stdin_eof(stop: threading.Event) -> None:
    def watch() -> None:
        # polls, see stdin_closed(). Daemon: it holds nothing, and it ends by itself once `stop` is set
        while not stop.wait(STDIN_POLL_SECONDS):
            if stdin_closed():
                stop.set()
    threading.Thread(target=watch, daemon=True, name="stdin-watch").start()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sindex.indexer")
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--root", action="append", help="index this folder (repeatable; overrides config)")
    ap.add_argument("--until-idle", action="store_true", help="exit when there is nothing left to do")
    ap.add_argument("--no-limits", action="store_true", help="do not apply priority/job limits")
    ap.add_argument("--stdin-stop", action="store_true", help="stop when stdin is closed (supervisor)")
    ap.add_argument("--console", action="store_true", help="also log to the console")
    args = ap.parse_args(argv)

    cfg = config.load(args.data_dir)
    config.setup_logging(cfg.data_dir, "indexer", console=args.console)
    stop = threading.Event()
    if args.stdin_stop:
        _stop_on_stdin_eof(stop)
    indexer = Indexer(cfg, args.root, stop, until_idle=args.until_idle, limits=not args.no_limits)
    try:
        code = indexer.run()
    except KeyboardInterrupt:
        code = EXIT_OK
    return code


if __name__ == "__main__":
    sys.exit(main())
