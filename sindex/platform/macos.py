"""macOS: background priority, a LaunchAgent, and the Full Disk Access the user has to grant."""

from __future__ import annotations

import ctypes
import logging
import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .posix import (
    CREATE_FLAGS,
    default_roots,
    device_of,
    file_attributes,
    keep_private,
    kill_tree,
    mount_of,
    open_journal,
    run_tool,
    same_volume,
    spawn_opener,
    start_folders,
    stdin_closed,
    total_memory,
    volume_key,
)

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
HARD_CPU_CAP = False
WATCHES_CHANGES = False
UNUSED_SETTINGS = frozenset({"memory_limit_mb", "usn_poll_seconds"})

PRIO_DARWIN_PROCESS = 4
PRIO_DARWIN_BG = 0x1000  # low CPU, disk and network priority
HOST_CPU_LOAD_INFO = 3
TIME_REMAINING_UNLIMITED = -2.0  # IOPSGetTimeRemainingEstimate on mains power
AGENT_LABEL = "io.github.igrowing.sindex"
FULL_DISK_ACCESS_PANE = "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
LOGIN_ITEMS_PANE = "x-apple.systempreferences:com.apple.LoginItems-Settings.extension"


def apply_process_priority(cfg: Config) -> None:
    """There is no separate switch for EcoQoS: the background priority includes it."""
    try:
        if cfg.background_io or cfg.efficiency_mode:
            os.setpriority(PRIO_DARWIN_PROCESS, 0, PRIO_DARWIN_BG)
        if cfg.idle_priority:
            os.setpriority(os.PRIO_PROCESS, 0, 19)
    except OSError as e:
        log.warning("background priority not set: %s", e)


def apply_process_limits(cfg: Config) -> None:
    apply_process_priority(cfg)
    if cfg.memory_limit_mb > 0:
        log.info("memory_limit_mb is not available on macOS, which does not enforce it reliably; recycling remains")


def rss_bytes() -> int:
    """The peak, not the current size. Good enough to decide on a recycle: the new process starts at zero."""
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # bytes on macOS, KB elsewhere


def cpu_times() -> tuple[int, int]:
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    libc.mach_host_self.argtypes = []
    libc.mach_host_self.restype = ctypes.c_uint32
    libc.host_statistics.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.POINTER(ctypes.c_uint32),
                                     ctypes.POINTER(ctypes.c_uint32)]
    libc.host_statistics.restype = ctypes.c_int
    ticks = (ctypes.c_uint32 * 4)()  # user, system, idle, nice
    count = ctypes.c_uint32(4)
    error = libc.host_statistics(libc.mach_host_self(), HOST_CPU_LOAD_INFO, ticks, ctypes.byref(count))
    if error:
        raise OSError(f"host_statistics failed: {error}")
    total = sum(ticks)
    return total - ticks[2], total


def on_battery() -> bool:
    iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
    iokit.IOPSGetTimeRemainingEstimate.argtypes = []
    iokit.IOPSGetTimeRemainingEstimate.restype = ctypes.c_double
    return iokit.IOPSGetTimeRemainingEstimate() != TIME_REMAINING_UNLIMITED


def is_local_mount(path: str, mounts: str) -> bool:
    """Whether the longest mount point of the `mount` output that holds `path` is flagged local."""
    best, local = "", True
    for line in mounts.splitlines():
        head, _, flags = line.rpartition(" (")
        _, on, point = head.partition(" on ")
        if on and (path == point or path.startswith(point.rstrip("/") + "/")) and len(point) >= len(best):
            best, local = point, "local" in flags.rstrip(")").split(", ")
    return local


def _mounts() -> str:
    return subprocess.run(["/sbin/mount"], capture_output=True, encoding="utf-8", errors="replace",
                          timeout=30, check=True).stdout


def is_local_folder(path: str) -> bool:
    return is_local_mount(os.path.realpath(path), _mounts())


def disks(mounts: str) -> list[str]:
    """The local disks under /Volumes in the `mount` output; the system's own disk is not mounted there."""
    points = [line.rpartition(" (")[0].partition(" on ")[2] for line in mounts.splitlines()]
    return [p for p in points if p.startswith("/Volumes/") and is_local_mount(p, mounts)]


def browse_roots() -> list[tuple[str, str]]:
    """(name, path) of where the folder browser starts."""
    return start_folders(disks(_mounts()))


def file_access() -> bool | None:
    """Whether Full Disk Access was granted: only then can this file be opened."""
    try:
        with open(os.path.expanduser("~/Library/Application Support/com.apple.TCC/TCC.db"), "rb"):
            return True
    except PermissionError:
        return False
    except OSError as e:
        log.debug("cannot tell whether there is full disk access: %s", e)
        return None


def data_root() -> Path:
    return Path(os.path.expanduser("~/Library/Application Support/sindex"))


def system_exclude_paths() -> list[str]:
    return [os.path.expanduser("~/Library"), "/System", "/dev"]


def open_file(path: str) -> None:
    spawn_opener(["/usr/bin/open", path])


def open_folder(path: str) -> None:
    if os.path.exists(path):
        spawn_opener(["/usr/bin/open", "-R", path])  # the folder, with the file selected
        return
    folder = os.path.dirname(path)
    if not os.path.isdir(folder):
        raise FileNotFoundError(f"the folder {folder} no longer exists")
    spawn_opener(["/usr/bin/open", folder])


def agent_plist(python: str, log_path: str) -> bytes:
    return plistlib.dumps({
        "Label": AGENT_LABEL,
        "ProgramArguments": [python, "-m", "sindex.cli", "run"],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ExitTimeOut": 45,
        "StandardErrorPath": log_path,
    })


class LaunchAgent:
    """The per-user service; no administrator rights (Full Disk Access needs them once)."""

    @staticmethod
    def plist_path() -> Path:
        return Path(os.path.expanduser("~/Library/LaunchAgents")) / f"{AGENT_LABEL}.plist"

    @staticmethod
    def _domain() -> str:
        return f"gui/{os.getuid()}"

    def install(self, *, start: bool) -> list[str]:
        """Returns what to tell the user. The agent starts as soon as it is loaded."""
        path = self.plist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data_root().mkdir(parents=True, exist_ok=True)
        path.write_bytes(agent_plist(sys.executable, str(data_root() / "launchd-stderr.log")))
        self.stop()  # an update: unload the old one first
        self.start()
        for pane in (LOGIN_ITEMS_PANE, FULL_DISK_ACCESS_PANE):
            run_tool("/usr/bin/open", pane, check=False)
        return [
            f"installed the LaunchAgent {path}",
            "two things only you can confirm, in the System Settings windows that just opened:",
            "  1. General, Login Items & Extensions: sindex (it may be listed as Python) must be ON under",
            "     'Allow in the Background'",
            "  2. Privacy & Security, Full Disk Access: press +, add this program and switch it ON:",
            f"     {os.path.realpath(sys.executable)}",
            "then run: sindex stop && sindex start",
        ]

    def remove(self) -> None:
        self.stop()
        self.plist_path().unlink(missing_ok=True)

    def start(self) -> None:
        run_tool("launchctl", "bootstrap", self._domain(), str(self.plist_path()))

    def stop(self) -> None:
        run_tool("launchctl", "bootout", f"{self._domain()}/{AGENT_LABEL}", check=False)  # fails when not loaded


service_manager = LaunchAgent()
