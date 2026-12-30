"""The portable path rules and the Linux and macOS code, as far as it can be checked on any system."""

import os
import plistlib
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from sindex import cli, control, db, indexer, paths, platform
from sindex.indexer import Indexer
from sindex.platform import linux, macos, posix

from .test_index_search import names, run_index

# a name Python can make here but SQLite cannot store: a lone surrogate
BAD_NAME = "bad" + chr(0xD83D if os.name == "nt" else 0xDCE9) + ".txt"


def _stat(mode: int, flags: int = 0) -> SimpleNamespace:
    return SimpleNamespace(st_mode=mode, st_flags=flags)


@pytest.mark.parametrize(("st", "name", "expected"), [
    (_stat(stat.S_IFREG), "a.txt", 0),
    (_stat(stat.S_IFDIR), "src", stat.FILE_ATTRIBUTE_DIRECTORY),
    (_stat(stat.S_IFDIR), ".git", stat.FILE_ATTRIBUTE_DIRECTORY | stat.FILE_ATTRIBUTE_HIDDEN),
    (_stat(stat.S_IFLNK), "link", stat.FILE_ATTRIBUTE_REPARSE_POINT),
    (_stat(stat.S_IFIFO), "pipe", stat.FILE_ATTRIBUTE_SYSTEM),
    (_stat(stat.S_IFREG, posix.UF_HIDDEN), "a", stat.FILE_ATTRIBUTE_HIDDEN),
    (_stat(stat.S_IFREG, posix.SF_DATALESS), "cloud.pdf", stat.FILE_ATTRIBUTE_OFFLINE),
])
def test_posix_file_attributes(st, name, expected):
    assert posix.file_attributes(st, name) == expected


def test_a_name_that_is_not_unicode_is_left_out_and_does_not_stop_the_scan(cfg, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    (root / "good.txt").write_text("walrus", encoding="utf-8")
    try:
        (root / BAD_NAME).write_text("walrus", encoding="utf-8")
    except (OSError, UnicodeError):
        pytest.skip("this file system refuses such a name")
    run_index(cfg, root)
    assert names(cfg, "walrus") == {"good.txt"}


def test_storable():
    assert paths.storable("caf\u00e9")
    assert not paths.storable("x" + chr(0xD83D))


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_under_selects_the_folder_and_below(monkeypatch, case_sensitive):
    monkeypatch.setattr(db, "CASE_SENSITIVE", case_sensitive)
    top = os.path.join(os.sep + "a", "Work")
    inside = [top, os.path.join(top, "x"), os.path.join(top, "x", "y")]
    outside = [top + "-2", top + "2", os.path.join(os.sep + "a", "Wor")]
    other_case = os.path.join(os.sep + "a", "work", "x")
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE d (path TEXT)")
    conn.executemany("INSERT INTO d VALUES (?)", [(p,) for p in [*inside, *outside, other_case]])
    condition, params = db.under("path", top)
    found = {row[0] for row in conn.execute(f"SELECT path FROM d WHERE {condition}", params)}
    assert found == set(inside) | (set() if case_sensitive else {other_case})


@pytest.mark.skipif(not paths.CASE_SENSITIVE, reason="names differ by case only on Linux")
def test_files_that_differ_in_case_only_are_both_indexed(cfg, tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    for name in ("Notes.txt", "notes.txt"):
        (root / name).write_text("walrus", encoding="utf-8")
    run_index(cfg, root)
    assert names(cfg, "walrus") == {"Notes.txt", "notes.txt"}


def test_an_index_of_another_system_is_refused(tmp_path):
    path = tmp_path / "index.db"
    conn = db.connect(path)
    db.init(conn)
    db.set_meta(conn, "path_collation", "BINARY" if paths.COLLATION == "NOCASE" else "NOCASE")
    conn.close()
    with pytest.raises(db.DbLocationError, match="another operating system"):
        db.check_index_file(path)


def test_a_root_whose_disk_is_not_mounted_is_not_scanned(cfg, monkeypatch):
    disk = os.path.join(os.sep + "mnt", "disk")
    root = os.path.join(disk, "docs")
    ix = Indexer(cfg, [root], limits=False)
    ix.conn = db.connect(cfg.db_path)
    db.init(ix.conn)
    mount = [disk]
    monkeypatch.setattr(indexer, "mount_of", lambda path: mount[0])
    assert not ix._not_mounted(root)
    mount[0] = os.path.join(os.sep + "mnt")  # unmounted: the folder now belongs to the file system above
    assert ix._not_mounted(root)
    mount[0] = disk
    assert not ix._not_mounted(root)
    ix.conn.close()
    ix.runner.close()


@pytest.fixture
def disk(cfg, tmp_path, monkeypatch):
    """An indexed folder on a disk that can be unmounted, and run(), which indexes until nothing can be done."""
    root, shelf = tmp_path / "disk", tmp_path / "shelf"
    root.mkdir()
    (root / "old.txt").write_text("walrus", encoding="utf-8")
    here = tmp_path / "here"
    here.mkdir()

    def mounted() -> bool:
        return not shelf.exists()

    def run() -> None:
        Indexer(cfg, [str(root), str(here)], until_idle=True, limits=False).run()

    def unmount() -> None:  # the empty mount point stays
        root.rename(shelf)
        root.mkdir()

    def mount() -> None:
        root.rmdir()
        shelf.rename(root)

    monkeypatch.setattr(indexer, "mount_of", lambda p: str(root) if p == str(root) and mounted() else os.sep)
    run()
    return SimpleNamespace(root=root, shelf=shelf, here=here, run=run, unmount=unmount, mount=mount)


def test_a_disk_that_is_mounted_later_is_scanned_then(cfg, disk):
    disk.unmount()
    (disk.shelf / "new.txt").write_text("walrus", encoding="utf-8")  # changed while sindex could not see it
    (disk.shelf / "old.txt").unlink()
    disk.run()
    disk.run()  # sindex was restarted meanwhile
    assert names(cfg, "walrus") == {"old.txt"}, "nothing is forgotten while the disk is away"

    disk.mount()
    disk.run()  # long before rescan_hours are over, and nobody asked for it
    assert names(cfg, "walrus") == {"new.txt"}


def test_files_queued_on_a_missing_disk_wait_and_do_not_hold_up_the_others(cfg, disk, caplog):
    conn = db.connect(cfg.db_path)
    for i in range(indexer.QUEUE_BATCH * 2):  # more than one round takes, and first in line
        (disk.root / f"{i}.txt").write_text("giraffe", encoding="utf-8")
        db.enqueue(conn, str(disk.root / f"{i}.txt"), priority=0)
    (disk.here / "near.txt").write_text("penguin", encoding="utf-8")
    db.enqueue(conn, str(disk.here / "near.txt"))
    conn.close()
    disk.unmount()

    disk.run()

    assert names(cfg, "penguin") == {"near.txt"} and names(cfg, "giraffe") == set()
    assert len([r for r in caplog.records if "is not mounted" in r.message]) == 1, "said once, not for every file"
    disk.mount()
    disk.run()
    conn = db.connect(cfg.db_path)
    assert conn.execute("SELECT count(*) FROM files WHERE status = 'ok'").fetchone()[0] == indexer.QUEUE_BATCH * 2 + 2
    assert conn.execute("SELECT count(*) FROM queue").fetchone()[0] == 0
    conn.close()


def test_mount_of_ends_at_a_mount_point(tmp_path):
    assert os.path.ismount(posix.mount_of(str(tmp_path / "not" / "there")))


def test_linux_parsers():
    assert linux.parse_statm_rss("100 25 3 1 0 9 0\n", 4096) == 25 * 4096
    assert linux.parse_cpu_times("cpu  10 0 20 60 10 0 0 0 0 0\ncpu0 1 1 1 1\n") == (30, 100)
    mounts = ("22 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
              "40 22 0:40 / /mnt/my\\040share rw shared:1 - cifs //host/share rw\n")
    assert linux.fs_type_of("/mnt/my share/docs", mounts) == "cifs"
    assert linux.fs_type_of("/home/u", mounts) == "ext4"


@pytest.mark.parametrize(("scope", "status", "expected"), [
    (None, "Discharging", True), (None, "Charging", False), ("Device", "Discharging", False)])
def test_linux_on_battery(tmp_path, scope, status, expected):
    battery = tmp_path / "BAT0"
    battery.mkdir()
    values = {"type": "Battery", "status": status} | ({"scope": scope} if scope else {})
    for name, value in values.items():
        (battery / name).write_text(value + "\n", encoding="ascii")
    assert linux.on_battery(tmp_path) is expected


def test_macos_local_mounts():
    mounts = ("/dev/disk3s1 on / (apfs, sealed, local, read-only)\n"
              "//u@host/share on /Volumes/My Share (smbfs, nodev, nosuid)\n")
    assert macos.is_local_mount("/Users/u/Documents", mounts)
    assert not macos.is_local_mount("/Volumes/My Share/x", mounts)


def test_linux_disks_are_the_users_own():
    mounts = "\n".join(f"{i} 1 8:{i} / {point} rw shared:{i} - {kind} source rw" for i, (point, kind) in enumerate([
        ("/", "ext4"), ("/boot/efi", "vfat"), ("/run/user/1000", "tmpfs"), ("/snap/core/1", "squashfs"),
        ("/media/u/data", "ntfs3"), ("/run/media/u/USB\\040disk", "exfat"), ("/mnt", "ext4"),
        ("/mnt/nas", "nfs4"), ("/mnt/wsl", "tmpfs"), ("/mntx", "ext4")]))
    assert linux.disks(mounts) == ["/media/u/data", "/run/media/u/USB disk", "/mnt"]


def test_macos_disks_are_the_local_volumes():
    mounts = ("/dev/disk3s1 on / (apfs, sealed, local, read-only)\n"
              "/dev/disk4s1 on /Volumes/Photos (old) (apfs, local, nodev)\n"
              "//u@host/share on /Volumes/My Share (smbfs, nodev, nosuid)\n")
    assert macos.disks(mounts) == ["/Volumes/Photos (old)"]


def test_start_folders_are_named_and_listed_once():
    starts = posix.start_folders(["/media/u/data", "/media/u/Backup", "/media/u/data"])
    assert starts[1] == ("Computer (/)", "/")
    assert starts[2:] == [("Backup (/media/u/Backup)", "/media/u/Backup"), ("data (/media/u/data)", "/media/u/data")]


def test_systemd_unit_quotes_the_python_path():
    assert 'ExecStart="/opt/a b/100%%/python" -m sindex.cli run\n' in linux.unit_text("/opt/a b/100%/python")


def test_launch_agent_plist():
    plist = plistlib.loads(macos.agent_plist("/usr/local/bin/python3", "/tmp/err.log"))
    assert plist["ProgramArguments"] == ["/usr/local/bin/python3", "-m", "sindex.cli", "run"]
    assert plist["Label"] == macos.AGENT_LABEL
    assert plist["RunAtLoad"] is True


@pytest.mark.parametrize(("start", "verb"), [(True, "restart"), (False, "try-restart")])
def test_systemd_install_and_remove(tmp_path, monkeypatch, start, verb):
    calls = []
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setattr(linux, "run_tool", lambda *command, check=True: calls.append(command))
    linux.SystemdUser().install(start=start)
    unit = tmp_path / "systemd" / "user" / "sindex.service"
    assert unit.exists()
    assert ("systemctl", "--user", verb, "sindex.service") in calls
    linux.SystemdUser().remove()
    assert not unit.exists()


@pytest.mark.parametrize("command", ["install", "start", "stop", "remove"])
def test_cli_uses_the_user_service_where_there_is_one(tmp_path, monkeypatch, capsys, command):
    calls = []
    manager = SimpleNamespace(install=lambda *, start: calls.append("install") or ["installed"],
                              start=lambda: calls.append("start"), stop=lambda: calls.append("stop"),
                              remove=lambda: calls.append("remove"))
    monkeypatch.setenv("SINDEX_HOME", str(tmp_path))
    monkeypatch.setattr(platform, "service_manager", manager)
    assert cli.main([command]) == 0
    assert calls == [command]


def test_cli_reports_a_service_manager_that_fails(tmp_path, monkeypatch, capsys):
    def fail():
        raise OSError("systemctl failed: no bus")

    monkeypatch.setattr(platform, "service_manager", SimpleNamespace(start=fail))
    assert cli.main(["start"]) == 1
    assert "no bus" in capsys.readouterr().err


def test_posix_has_no_change_journal():
    assert posix.open_journal("/home/u", Path("/data")) == ("", None)


def test_temporary_and_removable_folders_are_not_built_in_exclusions():
    # a folder the user chooses there must be indexed; Fedora mounts USB disks below /run/media
    assert not {"/tmp", "/run"} & set(linux.system_exclude_paths())
    assert "/private" not in macos.system_exclude_paths()  # temporary folders live there


@pytest.mark.parametrize("ask", ["rebuild", "reindex a folder", "reindex a file"])
def test_asking_to_read_again_keeps_the_files_of_a_disk_that_is_not_mounted(cfg, tmp_path, monkeypatch, ask):
    root = tmp_path / "disk"
    (root / "sub").mkdir(parents=True)
    note = root / "sub" / "note.txt"
    note.write_text("walrus", encoding="utf-8")
    mount = ["/mnt/disk"]
    monkeypatch.setattr(indexer, "mount_of", lambda path: mount[0])
    run_index(cfg, root)
    assert names(cfg, "walrus") == {"note.txt"}

    note.unlink()  # what an unmounted disk looks like: its folder is there, the files are not
    mount[0] = "/"
    if ask == "rebuild":
        control.request_rebuild(cfg)
    else:
        control.request_reindex(cfg, str(note.parent if ask == "reindex a folder" else note))
    run_index(cfg, root)
    assert names(cfg, "walrus") == {"note.txt"}

    mount[0] = "/mnt/disk"  # mounted again, and the file really is gone: now it leaves the index
    control.request_rebuild(cfg)
    run_index(cfg, root)
    assert names(cfg, "walrus") == set()
