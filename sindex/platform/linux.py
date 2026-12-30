"""Linux: throttling through nice, SCHED_IDLE and I/O priority; a systemd user service."""

from __future__ import annotations

import ctypes
import logging
import os
import platform
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from ..changes import JournalError
from .posix import (
    CREATE_FLAGS,
    default_roots,
    device_of,
    file_attributes,
    keep_private,
    kill_tree,
    mount_of,
    run_tool,
    same_volume,
    spawn_opener,
    start_folders,
    stdin_closed,
    total_memory,
    volume_key,
)
from .spool import SpoolReader

if TYPE_CHECKING:
    from ..config import Config

__all__ = [
    "CREATE_FLAGS", "HARD_CPU_CAP", "PRIVATE_WEB", "UNUSED_SETTINGS", "apply_process_limits",
    "apply_process_priority", "browse_roots", "cpu_times",
    "data_root", "default_roots", "device_of", "file_access", "file_attributes", "is_local_folder",
    "keep_private", "kill_tree", "mount_of", "on_battery", "open_file", "open_folder", "open_journal",
    "rss_bytes", "same_volume", "service_manager", "stdin_closed", "system_exclude_paths", "total_memory",
    "volume_key", "WATCHES_CHANGES",
]

log = logging.getLogger(__name__)

PRIVATE_WEB = True
HARD_CPU_CAP = False  # CPUQuota needs the cpu controller, which Ubuntu 22.04 does not give to user services
WATCHES_CHANGES = True
UNUSED_SETTINGS = frozenset({"efficiency_mode"})

IOPRIO_SET = {"x86_64": 251, "aarch64": 30}  # system call numbers
IOPRIO_WHO_PROCESS = 1
IOPRIO_IDLE = 3 << 13
NETWORK_FS = frozenset({"nfs", "nfs4", "cifs", "smb3", "smbfs", "afs", "ncpfs", "9p", "fuse.sshfs", "fuse.rclone"})
VIRTUAL_FS = frozenset({"autofs", "overlay", "squashfs", "tmpfs"})
DISK_FOLDERS = ("/media/", "/run/media/", "/mnt/")
UNIT_NAME = "sindex.service"


def idle_io() -> None:
    number = IOPRIO_SET.get(platform.machine())
    if number is None:
        log.warning("I/O priority not set: unknown processor %s", platform.machine())
        return
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    if libc.syscall(ctypes.c_long(number), ctypes.c_int(IOPRIO_WHO_PROCESS), ctypes.c_int(0),
                    ctypes.c_int(IOPRIO_IDLE)) != 0:
        log.warning("ioprio_set failed: errno %d", ctypes.get_errno())


def apply_process_priority(cfg: Config) -> None:
    """There is no counterpart of EcoQoS: efficiency_mode does nothing here."""
    if cfg.background_io:
        idle_io()
    if cfg.idle_priority:
        try:
            os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))
        except OSError as e:
            log.warning("SCHED_IDLE not set: %s", e)


def apply_process_limits(cfg: Config) -> None:
    import resource

    apply_process_priority(cfg)
    if cfg.memory_limit_mb > 0:
        # RLIMIT_DATA, not RLIMIT_AS: address space that is only reserved (thread arenas) does not count.
        # Extraction workers inherit it, each for itself
        limit = cfg.memory_limit_mb * 1024 * 1024
        _, hard = resource.getrlimit(resource.RLIMIT_DATA)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_DATA, (limit, hard))


def parse_statm_rss(text: str, page_size: int) -> int:
    return int(text.split()[1]) * page_size


def rss_bytes() -> int:
    return parse_statm_rss(Path("/proc/self/statm").read_text(encoding="ascii"), os.sysconf("SC_PAGE_SIZE"))


def parse_cpu_times(text: str) -> tuple[int, int]:
    """(busy, total) from the first line of /proc/stat."""
    values = [int(v) for v in text.split("\n", 1)[0].split()[1:9]]
    total = sum(values)
    return total - values[3] - values[4], total  # without idle and iowait


def cpu_times() -> tuple[int, int]:
    return parse_cpu_times(Path("/proc/stat").read_text(encoding="ascii"))


def on_battery(supplies: Path = Path("/sys/class/power_supply")) -> bool:
    for supply in supplies.glob("*"):
        try:
            if (supply / "type").read_text(encoding="ascii").strip() != "Battery":
                continue
            scope = supply / "scope"
            if scope.exists() and scope.read_text(encoding="ascii").strip() == "Device":
                continue  # a mouse or a headset, not the computer
            if (supply / "status").read_text(encoding="ascii").strip() == "Discharging":
                return True
        except OSError as e:
            log.debug("cannot read %s: %s", supply, e)  # unplugged while we looked
    return False


def mounts_of(mountinfo: str) -> list[tuple[str, str]]:
    """(mount point, file system type) of every mount."""
    mounts = []
    for line in mountinfo.splitlines():
        left, _, right = line.partition(" - ")
        if right:
            # spaces and backslashes in a mount point are written as octal escapes
            point = left.split()[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
            mounts.append((point, right.split()[0]))
    return mounts


def fs_type_of(path: str, mountinfo: str) -> str:
    """The file system type of the longest mount point that holds `path`."""
    best, fs = "", ""
    for point, kind in mounts_of(mountinfo):
        if (path == point or path.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
            best, fs = point, kind
    return fs


def _mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="surrogateescape")


def is_local_folder(path: str) -> bool:
    return fs_type_of(os.path.realpath(path), _mountinfo()) not in NETWORK_FS


def reports_changes(folder: str) -> bool:
    """Whether inotify tells about every change below `folder`. On a network drive, and on most file systems made
    by a program, it only knows what this computer changed itself. (NTFS through ntfs-3g is "fuseblk".)"""
    kind = fs_type_of(os.path.realpath(folder), _mountinfo())
    return kind not in NETWORK_FS and not kind.startswith("fuse.")


def open_journal(key: str, data_dir: Path) -> tuple[str, SpoolReader]:
    """(file system, change source) of a root: what the watcher process reports about it."""
    if not reports_changes(key):
        raise JournalError("changes on a network drive are not reported", rescan=False)
    return fs_type_of(os.path.realpath(key), _mountinfo()), SpoolReader(data_dir, key)


def disks(mountinfo: str) -> list[str]:
    """Where the user's own disks are mounted: data partitions and USB disks, no system or network mounts."""
    return [point for point, kind in mounts_of(mountinfo)
            if (point + "/").startswith(DISK_FOLDERS) and kind not in NETWORK_FS and kind not in VIRTUAL_FS]


def browse_roots() -> list[tuple[str, str]]:
    """(name, path) of where the folder browser starts."""
    return start_folders(disks(_mountinfo()))


def file_access() -> bool | None:
    """Whether the system lets us read the user's files; None where nothing can withhold it."""
    return None


def data_root() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return Path(base) / "sindex"


def system_exclude_paths() -> list[str]:
    return ["/proc", "/sys", "/dev", os.path.expanduser("~/snap")]


def open_file(path: str) -> None:
    spawn_opener(["xdg-open", path])


def open_folder(path: str) -> None:
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        raise FileNotFoundError(f"the folder {folder} no longer exists")
    spawn_opener(["xdg-open", folder])


def unit_text(python: str) -> str:
    quoted = python.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f"""[Unit]
Description=sindex content indexer

[Service]
ExecStart="{quoted}" -m sindex.cli run
# SIGTERM to the supervisor only: it stops the indexer, which finishes its file
KillMode=mixed
TimeoutStopSec=45
Restart=on-failure

[Install]
WantedBy=default.target
"""


class SystemdUser:
    """The per-user service; no administrator rights."""

    @staticmethod
    def unit_path() -> Path:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
        return Path(base) / "systemd" / "user" / UNIT_NAME

    def install(self, *, start: bool) -> list[str]:
        """Returns what to tell the user."""
        path = self.unit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(unit_text(sys.executable), encoding="utf-8")
        run_tool("systemctl", "--user", "daemon-reload")
        run_tool("systemctl", "--user", "enable", UNIT_NAME)
        # a running one is restarted, so that an update takes effect
        run_tool("systemctl", "--user", "restart" if start else "try-restart", UNIT_NAME)
        return [f"installed the user service {path}",
                "to keep indexing while you are logged out: loginctl enable-linger"]

    def remove(self) -> None:
        run_tool("systemctl", "--user", "disable", "--now", UNIT_NAME, check=False)
        self.unit_path().unlink(missing_ok=True)
        run_tool("systemctl", "--user", "daemon-reload")

    def start(self) -> None:
        run_tool("systemctl", "--user", "start", UNIT_NAME)

    def stop(self) -> None:
        run_tool("systemctl", "--user", "stop", UNIT_NAME)


service_manager = SystemdUser()
