"""Live changes on Linux: the inotify binding, the watcher, the spool, and the indexer that reads it."""

import json
import os
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

from sindex import db, service, watcher
from sindex.changes import REASON_CREATE, REASON_DELETE, REASON_RENAME_NEW, JournalError, JournalStarting
from sindex.indexer import Indexer
from sindex.platform import inotify, linux, spool
from sindex.platform.spool import SpoolReader, SpoolWriter

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="tests inotify itself")


def wait_for(condition, seconds: float = 20.0):
    deadline = time.monotonic() + seconds
    while not (result := condition()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)
    return result


class Running:
    """A watcher in a thread, on a real spool."""

    def __init__(self, cfg, root: Path) -> None:
        self.cfg, self.root = cfg, root
        self.reader = SpoolReader(cfg.data_dir, str(root))
        self.fd = spool.create(cfg.data_dir)
        self.stop_read, self.stop_write = os.pipe()
        self.watcher = watcher.Watcher(cfg, [str(root)], SpoolWriter(self.fd), self.stop_read)
        self.code = None
        self.thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        self.code = self.watcher.run()

    def start(self) -> "Running":
        self.thread.start()
        return self

    def ready(self) -> bool:
        return self.id() != 0

    def id(self) -> int:
        """0 while the watcher gets ready."""
        try:
            return self.reader.query()[0]
        except JournalStarting:
            return 0

    def changes(self) -> dict[str, int]:
        """Everything reported so far: path below the root -> reasons."""
        jid, start, _ = self.reader.query()
        found: dict[str, int] = {}
        for ch in self.reader.read(start, jid):
            rel = os.path.relpath(ch.path, self.root)
            found[rel] = found.get(rel, 0) | ch.reason
        return found

    def reports(self, *paths: str) -> bool:
        wait_for(lambda: set(paths) <= self.changes().keys())
        return True

    def stop(self) -> None:
        if self.stop_write >= 0:
            os.close(self.stop_write)
            self.stop_write = -1
            self.thread.join(10)
            assert not self.thread.is_alive()
            os.close(self.stop_read)
            os.close(self.fd)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(watcher, "SETTLE_SECONDS", 0.01)
    monkeypatch.setattr(watcher, "FLUSH_SECONDS", 0.05)
    monkeypatch.setattr(watcher, "ROOTS_SECONDS", 0.1)
    monkeypatch.setattr(watcher, "OVERFLOW_PAUSE", 0.1)


@pytest.fixture
def root(tmp_path) -> Path:
    folder = tmp_path / "root"
    (folder / "sub").mkdir(parents=True)
    return folder


@pytest.fixture
def running(cfg, root, quick):
    made: list[Running] = []

    def start(folder: Path = root) -> Running:
        made.append(Running(cfg, folder).start())
        wait_for(made[-1].ready)
        return made[-1]

    yield start
    for r in made:
        r.stop()


# ---- inotify ----------------------------------------------------------------


def test_events_are_parsed_with_and_without_a_name():
    raw = struct.pack("iIII", 3, inotify.IN_CREATE, 0, 16) + b"a.txt".ljust(16, b"\0")
    raw += struct.pack("iIII", -1, inotify.IN_Q_OVERFLOW, 0, 0)
    assert list(inotify.parse_events(raw)) == [(3, inotify.IN_CREATE, "a.txt"), (-1, inotify.IN_Q_OVERFLOW, "")]


def test_a_folder_that_is_gone_is_not_an_error(tmp_path):
    notify = inotify.Inotify()
    try:
        assert notify.add(str(tmp_path / "gone")) is None
        first = notify.add(str(tmp_path))
        assert notify.add(str(tmp_path)) == first
        notify.remove(first)
        notify.remove(first)  # already gone
    finally:
        notify.close()
        notify.close()


# ---- what the watcher reports --------------------------------------------------


def test_create_edit_rename_and_delete_are_reported(running, root):
    r = running()
    (root / "a.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("a.txt")
    (root / "a.txt").rename(root / "sub" / "b.txt")
    assert r.reports("sub/b.txt")
    (root / "sub" / "b.txt").unlink()
    wait_for(lambda: r.changes()["sub/b.txt"] & REASON_DELETE)


def test_a_new_tree_is_watched_and_reported_as_one_folder(running, root):
    r = running()
    (root / "x" / "y").mkdir(parents=True)
    (root / "x" / "y" / "a.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("x")
    wait_for(lambda: str(root / "x" / "y") in list(r.watcher.folders.values()))
    (root / "x" / "y" / "later.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("x/y/later.txt")


def test_a_moved_folder_reports_under_its_new_name_only(running, root):
    (root / "old" / "deep").mkdir(parents=True)
    r = running()
    (root / "old").rename(root / "new")
    assert r.reports("old", "new")
    wait_for(lambda: str(root / "new" / "deep") in list(r.watcher.folders.values()))
    (root / "new" / "deep" / "a.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("new/deep/a.txt")
    assert not any(path.startswith("old/") for path in r.changes())
    assert not any("old" in path.split("/") for path in r.watcher.folders.values())


def test_a_folder_moved_out_is_not_watched_any_more(running, root, tmp_path):
    r = running()
    (root / "sub").rename(tmp_path / "elsewhere")
    assert r.reports("sub")
    assert list(r.watcher.folders.values()) == [str(root)]


def test_excluded_folders_and_unwanted_files_are_left_alone(cfg, running, root):
    cfg.index_all_names = False
    (root / "node_modules" / "deep").mkdir(parents=True)
    (root / ".hidden").mkdir()
    r = running()
    assert sorted(r.watcher.folders.values()) == [str(root), str(root / "sub")]
    (root / "x.unknown").write_text("x", encoding="utf-8")
    (root / ".secret.txt").write_text("x", encoding="utf-8")
    (root / ".new").mkdir()
    (root / "a.txt").write_text("x", encoding="utf-8")
    assert r.reports("a.txt")
    assert r.changes().keys() == {"a.txt"}


def test_writing_to_a_file_listed_by_name_only_is_not_reported(cfg, running, root):
    cfg.index_all_names = True
    (root / "old.unknown").write_text("x", encoding="utf-8")
    r = running()
    (root / "old.unknown").write_text("y", encoding="utf-8")
    (root / "new.unknown").write_text("y", encoding="utf-8")
    assert r.reports("new.unknown")
    assert r.changes() == {"new.unknown": REASON_CREATE}


def test_names_that_are_not_unicode_do_no_harm(running, root):
    os.mkdir(os.fsencode(root) + b"/d\xff")
    r = running()
    os.mkdir(os.fsencode(root) + b"/e\xff")
    with open(os.fsencode(root) + b"/f\xff.txt", "wb") as f:
        f.write(b"x")
    (root / "line\nbreak.txt").write_text("x", encoding="utf-8")
    assert r.reports("line\nbreak.txt")
    assert r.changes().keys() == {"line\nbreak.txt"}


def test_a_root_that_appears_later_or_is_replaced_is_watched(running, tmp_path):
    late = tmp_path / "late"
    r = running(late)
    assert not r.watcher.folders
    late.mkdir()
    assert r.reports(".")
    late.rename(tmp_path / "away")  # as when its disk is unmounted and another one is mounted
    wait_for(lambda: not r.watcher.folders)
    late.mkdir()
    wait_for(lambda: r.watcher.folders)
    (late / "a.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("a.txt")


# ---- limits -----------------------------------------------------------------


def test_too_many_folders_give_up_and_say_why(cfg, root, quick, monkeypatch):
    monkeypatch.setattr(watcher, "max_user_watches", lambda: 2)  # one is ours: SHARE leaves the rest to others
    r = Running(cfg, root).start()
    try:
        r.thread.join(10)
        assert r.code == watcher.EXIT_GAVE_UP
        with pytest.raises(JournalError, match="max_user_watches") as e:
            r.reader.query()
        assert not e.value.rescan
    finally:
        r.stop()


def test_a_real_overflow_ends_in_a_new_id_and_nothing_is_missing(cfg, running, root, monkeypatch):
    queue = int(Path("/proc/sys/fs/inotify/max_queued_events").read_text(encoding="ascii"))
    if queue > 50_000:
        pytest.skip("the kernel keeps too many events to fill its queue quickly")
    r = running()
    Indexer(cfg, [str(root)], until_idle=True, limits=False).run()
    before = r.id()
    busy = threading.Event()
    real = r.watcher._on_event
    monkeypatch.setattr(r.watcher, "_on_event", lambda *a: (busy.wait(30), real(*a)))  # does not keep up
    a, b = root / "a.unknown", root / "b.unknown"
    for _ in range(queue // 2 + 3000):  # more than fit; the kernel merges equal events that follow each other
        a.write_bytes(b"")
        b.write_bytes(b"")
    (root / "lost.txt").write_text("walrus", encoding="utf-8")
    (root / "newdir").mkdir()
    busy.set()
    wait_for(lambda: r.id() not in (0, before))
    assert str(root / "newdir") in r.watcher.folders.values()
    Indexer(cfg, [str(root)], until_idle=True, limits=False).run()
    assert indexed(cfg) == {"lost.txt"}


# ---- the spool ----------------------------------------------------------------


@pytest.fixture
def written(cfg):
    fd = spool.create(cfg.data_dir)
    yield SpoolWriter(fd)
    os.close(fd)


def read_all(reader: SpoolReader, start: int, jid: int) -> list[str]:
    return [ch.path for ch in reader.read(start, jid)]


def test_the_reader_continues_where_it_stopped(cfg, written):
    reader = SpoolReader(cfg.data_dir, "/r")
    with pytest.raises(JournalStarting):
        reader.query()
    written.begin()
    jid, lowest, position = reader.query()
    assert lowest == position
    written.add([("/r/a.txt", REASON_CREATE, False), ("/other/x.txt", REASON_CREATE, False)])
    assert read_all(reader, position, jid) == ["/r/a.txt"]
    position = reader.next_usn
    assert position == reader.query()[2]
    written.add([("/r/ü", REASON_RENAME_NEW, True), ("/r", REASON_RENAME_NEW, True)])
    assert read_all(reader, position, jid) == ["/r/ü", "/r"]


def test_a_record_that_is_still_being_written_waits(cfg, written):
    reader = SpoolReader(cfg.data_dir, "/r")
    written.begin()
    jid, position, _ = reader.query()
    written._write(b'["/r/a.t')
    assert read_all(reader, position, jid) == []
    assert reader.next_usn == position
    written._write(b'xt", 256, 0]\n')
    assert read_all(reader, position, jid) == ["/r/a.txt"]


def test_a_spool_that_started_again_is_not_mistaken_for_the_old_one(cfg, written):
    reader = SpoolReader(cfg.data_dir, "/r")
    written.begin()
    jid, position, _ = reader.query()
    written.begin()
    written.add([("/r/a.txt", REASON_CREATE, False)])
    with pytest.raises(JournalError) as e:
        read_all(reader, position, jid)
    assert e.value.rescan


def test_the_spool_does_not_grow_without_end(cfg, written, monkeypatch):
    monkeypatch.setattr(spool, "MAX_BYTES", 300)
    reader = SpoolReader(cfg.data_dir, "/r")
    written.begin()
    jid = reader.query()[0]
    for i in range(20):
        written.add([(f"/r/{i:050}", REASON_CREATE, False)])
        assert spool.spool_path(cfg.data_dir).stat().st_size < 450
    assert reader.query()[0] != jid


def test_what_a_killed_watcher_left_behind_is_not_trusted(cfg):
    fd = spool.create(cfg.data_dir)
    SpoolWriter(fd).begin()
    reader = SpoolReader(cfg.data_dir, "/r")
    assert reader.query()
    with pytest.raises(BlockingIOError):
        spool.create(cfg.data_dir)
    os.close(fd)
    with pytest.raises(JournalError, match="not being watched"):
        reader.query()
    spool.spool_path(cfg.data_dir).unlink()
    with pytest.raises(JournalError, match="not being watched"):
        reader.query()


def test_changes_on_a_network_drive_are_not_expected(cfg, monkeypatch):
    lines = ("1 0 8:1 / / rw - ext4 /dev/x rw\n2 1 0:5 / /net rw - nfs4 srv:/ rw\n"
             "3 1 0:6 / /cloud rw - fuse.rclone r rw\n4 1 0:7 / /usb rw - fuseblk /dev/y rw\n")
    monkeypatch.setattr(linux, "_mountinfo", lambda: lines)
    assert [linux.reports_changes(p) for p in ("/home", "/usb/x", "/net/x", "/cloud")] == [True, True, False, False]
    with pytest.raises(JournalError, match="network"):
        linux.open_journal("/net/x", cfg.data_dir)
    fs, journal = linux.open_journal("/home", cfg.data_dir)
    assert fs == "ext4" and journal.root == "/home"


# ---- the indexer ----------------------------------------------------------------


def indexed(cfg) -> set[str]:
    conn = db.connect(cfg.db_path, readonly=True)
    try:
        return {name for (name,) in conn.execute("SELECT name FROM files WHERE status = 'ok'")}
    finally:
        conn.close()


def test_the_indexer_follows_the_watcher(cfg, running, root, monkeypatch):
    cfg.usn_poll_seconds = 0
    (root / "a.txt").write_text("walrus", encoding="utf-8")
    r = running()
    scans = []
    monkeypatch.setattr(Indexer, "_full_scans", count_scans(scans))

    def index() -> set[str]:
        Indexer(cfg, [str(root)], until_idle=True, limits=False).run()
        return indexed(cfg)

    assert index() == {"a.txt"}
    (root / "sub" / "b.txt").write_text("walrus", encoding="utf-8")
    assert r.reports("sub/b.txt") and index() == {"a.txt", "b.txt"}
    (root / "sub").rename(root / "moved")
    assert r.reports("sub", "moved") and index() == {"a.txt", "b.txt"}
    (root / "a.txt").unlink()
    wait_for(lambda: r.changes().get("a.txt", 0) & REASON_DELETE)
    assert index() == {"b.txt"}
    assert scans == [str(root)], "one full scan, then only what was reported"


def count_scans(scans: list[str]):
    real = Indexer._full_scans

    def full_scans(self) -> bool:
        scans.extend(v.letter for v in self.volumes if v.needs_scan and not v.starting)
        return real(self)
    return full_scans


def test_a_root_that_was_replaced_is_looked_through(cfg, running, root, tmp_path):
    cfg.usn_poll_seconds = 0
    (root / "a.txt").write_text("walrus", encoding="utf-8")
    r = running()
    Indexer(cfg, [str(root)], until_idle=True, limits=False).run()
    root.rename(tmp_path / "away")
    wait_for(lambda: not r.watcher.folders)
    root.mkdir()
    (root / "b.txt").write_text("walrus", encoding="utf-8")
    assert r.reports(".")
    Indexer(cfg, [str(root)], until_idle=True, limits=False).run()
    assert indexed(cfg) == {"b.txt"}


def test_the_first_scan_waits_until_the_folders_are_watched(cfg, root):
    (root / "a.txt").write_text("walrus", encoding="utf-8")
    fd = spool.create(cfg.data_dir)
    indexer = Indexer(cfg, [str(root)], until_idle=True, limits=False)
    thread = threading.Thread(target=indexer.run)
    thread.start()
    try:
        status = wait_for(lambda: (cfg.data_dir / "status.json").exists() and json.loads(
            (cfg.data_dir / "status.json").read_text(encoding="utf-8")))
        wait_for(lambda: indexer.volumes and indexer.volumes[0].starting)
        assert status["files_done"] == 0 and indexed(cfg) == set()
        SpoolWriter(fd).begin()
        thread.join(20)
        assert indexed(cfg) == {"a.txt"}
    finally:
        indexer.stop.set()
        thread.join(20)
        os.close(fd)


def test_without_a_watcher_folders_are_rescanned_and_a_new_one_is_found(cfg, root, quick):
    cfg.usn_poll_seconds = 0
    indexer = Indexer(cfg, [str(root)], until_idle=True, limits=False)
    indexer.conn = db.connect(cfg.db_path)
    db.init(indexer.conn)
    try:
        indexer._load_volumes()
        [v] = indexer.volumes
        assert v.journal is None and "not being watched" in v.problem
        indexer._full_scans()
        assert not v.needs_scan
        indexer._poll_journals()
        assert v.journal is None and not v.needs_scan
        r = Running(cfg, root).start()
        try:
            wait_for(r.ready)
            indexer._poll_journals()
            assert v.journal is not None and v.needs_scan and v.problem == ""
        finally:
            r.stop()
    finally:
        indexer.conn.close()
        indexer.runner.close()


# ---- the process --------------------------------------------------------------------


@pytest.fixture
def process(cfg, root):
    cfg.roots = [str(root)]
    from sindex import config
    config.save(cfg)
    (cfg.data_dir / "logs").mkdir(exist_ok=True)
    p = service.WatcherProcess(cfg.data_dir, [])
    yield p
    p.stop()


def test_the_process_watches_is_replaced_when_killed_and_leaves_nothing(cfg, process, root):
    reader = SpoolReader(cfg.data_dir, str(root))

    def ready() -> int:
        process.check()
        try:
            return reader.query()[0]
        except JournalError:
            return 0

    process.check()
    with pytest.raises(JournalStarting):
        reader.query()  # already locked: an indexer that starts now waits
    first = wait_for(ready)
    (root / "a.txt").write_text("walrus", encoding="utf-8")
    wait_for(lambda: read_all(reader, reader.query()[1], first) == [str(root / "a.txt")])
    process.proc.kill()
    wait_for(lambda: ready() not in (0, first))
    proc = process.proc
    process.stop()
    assert proc.returncode == 0
    assert not spool.spool_path(cfg.data_dir).exists()


def test_only_settings_that_matter_restart_the_process(cfg, process, tmp_path):
    from sindex import config
    process.check()
    proc = process.proc
    config.apply(cfg.data_dir, {"duty_factor": 3.0})
    process.settings_changed()
    assert process.proc is proc
    config.apply(cfg.data_dir, {"exclude_paths": [str(tmp_path / "x")]})
    process.settings_changed()
    assert process.proc is None and proc.returncode == 0


def test_a_watcher_that_gave_up_is_not_started_again(cfg, process, monkeypatch):
    monkeypatch.setattr(service, "watcher_command",
                        lambda *a: [sys.executable, "-c", f"raise SystemExit({watcher.EXIT_GAVE_UP})"])
    process.check()
    process.proc.wait(20)
    process.check()
    process.check()
    assert process.proc is None and process.gave_up
