"""What Linux and macOS share. Importable on Windows too, so that its logic can be tested there."""

from __future__ import annotations

import logging
import os
import select
import stat
import subprocess
import threading
from pathlib import Path

log = logging.getLogger(__name__)

CREATE_FLAGS = 0
UF_HIDDEN = 0x8000  # macOS st_flags
SF_DATALESS = 0x40000000  # macOS: the content is in iCloud only; opening it would download it


def default_roots() -> list[str]:
    return [os.path.expanduser("~")]


def start_folders(disks: list[str]) -> list[tuple[str, str]]:
    """(name, path) of where the folder browser starts: the home folder, the whole computer and `disks`.

    Not default_roots(): that is also what gets indexed while nothing is chosen.
    """
    home = os.path.expanduser("~")
    return [(f"Home ({home})", home), ("Computer (/)", "/"),
            *((f"{path.rsplit('/', 1)[-1]} ({path})", path) for path in sorted(set(disks), key=str.lower))]


def file_attributes(st: os.stat_result, name: str) -> int:
    """The Windows-style attribute bits of an lstat() result, which is what the path rules work with."""
    attrs = 0
    if stat.S_ISDIR(st.st_mode):
        attrs |= stat.FILE_ATTRIBUTE_DIRECTORY
    elif stat.S_ISLNK(st.st_mode):
        attrs |= stat.FILE_ATTRIBUTE_REPARSE_POINT
    elif not stat.S_ISREG(st.st_mode):
        attrs |= stat.FILE_ATTRIBUTE_SYSTEM  # sockets, pipes, devices: opening a pipe would block for ever
    flags = getattr(st, "st_flags", 0)
    if name.startswith(".") or flags & UF_HIDDEN:
        attrs |= stat.FILE_ATTRIBUTE_HIDDEN
    if flags & SF_DATALESS:
        attrs |= stat.FILE_ATTRIBUTE_OFFLINE
    return attrs


def total_memory() -> int:
    """Bytes of RAM in the machine."""
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")


def volume_key(root: str) -> str:
    return root  # without a change journal, each root is scanned on its own


def device_of(folder: str) -> int:
    return os.stat(folder).st_dev


def keep_private(path: str | os.PathLike[str]) -> None:
    """Let only the owner read this file."""
    try:
        if os.stat(path).st_mode & 0o077:  # not again when it is so already: that would write to the disk
            os.chmod(path, 0o600)
    except OSError as e:  # a disk without permissions, such as FAT
        log.warning("other users may be able to read %s: %s", path, e)


def mount_of(path: str) -> str:
    """The mount point that holds `path`, or would hold it: when a disk is not mounted, its folder is gone or
    empty, and the answer is a mount point further up."""
    path = os.path.abspath(path)
    while not os.path.ismount(path) and os.path.dirname(path) != path:
        path = os.path.dirname(path)
    return path


def same_volume(st: os.stat_result, device: int) -> bool:
    """Whether a folder is on the file system of its parent. Another one (a network share, a snapshot, /proc)
    is only indexed when it is a root of its own."""
    return st.st_dev == device


def open_journal(key: str, data_dir: Path) -> tuple[str, None]:
    """(file system, change journal). No journal yet: changes are found by periodic rescans."""
    return "", None


def stdin_closed() -> bool:
    """The supervisor never writes to the pipe, so it is readable only once its other end is closed."""
    if not select.select([0], [], [], 0)[0]:
        return False
    return not os.read(0, 1)


def kill_tree(proc: subprocess.Popen) -> None:
    proc.kill()  # the extraction workers end by themselves when their pipe closes


def spawn_opener(command: list[str]) -> None:
    """Start a desktop opener without waiting: some keep running as long as the viewer does."""
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    # daemon: it only reaps the child, and the child is in a session of its own
    threading.Thread(target=proc.wait, daemon=True, name="opener-wait").start()


def run_tool(*command: str, check: bool = True) -> None:
    """A service manager command. OSError with what it said when it fails."""
    done = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=60, check=False)
    if check and done.returncode != 0:
        raise OSError(f"{' '.join(command)} failed: {(done.stderr or done.stdout).strip()}")
