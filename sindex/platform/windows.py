"""Windows: priorities, EcoQoS, Job Object caps, Explorer and the NTFS journal."""

from __future__ import annotations

import _winapi
import ctypes
import logging
import msvcrt
import os
import subprocess
from ctypes import wintypes
from pathlib import Path
from typing import TYPE_CHECKING

from .. import launcher, usersession
from ..usn import Journal, fixed_drives, fs_type, is_local_folder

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

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CREATE_FLAGS = 0x08000000  # CREATE_NO_WINDOW
service_manager = None  # cli.py installs and controls the Windows service
PRIVATE_WEB = False  # the web UI is open to every account, see the security model in architecture.md
HARD_CPU_CAP = True  # a Job Object
WATCHES_CHANGES = False
UNUSED_SETTINGS: frozenset[str] = frozenset()


def keep_private(path: str | os.PathLike[str]) -> None:
    """Nothing to do: who may read a file is set on the data folder."""

IDLE_PRIORITY_CLASS = 0x40
PROCESS_MODE_BACKGROUND_BEGIN = 0x00100000
ProcessPowerThrottling = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
JobObjectExtendedLimitInformation = 9
JobObjectCpuRateControlInformation = 15
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4


class _PowerThrottlingState(ctypes.Structure):
    _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(n, ctypes.c_ulonglong) for n in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _BasicLimit(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimit(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimit),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CpuRateControl(ctypes.Structure):
    _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]


class _MemoryStatus(ctypes.Structure):  # MEMORYSTATUSEX
    _fields_ = [
        ("dwLength", wintypes.DWORD),
        ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _MemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("PageFaultCount", wintypes.DWORD),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _SystemPowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD),
    ]


kernel32.GetCurrentProcess.restype = wintypes.HANDLE
kernel32.CreateJobObjectW.restype = wintypes.HANDLE
kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MemoryCounters), wintypes.DWORD]
kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatus)]
kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
kernel32.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]

_job_handle = None  # kept alive for the lifetime of the process


def _check(ok, what: str) -> bool:
    if not ok:
        log.warning("%s failed: WinError %d", what, ctypes.get_last_error())
    return bool(ok)


def apply_process_priority(cfg: Config) -> None:
    """Priority, I/O mode and EcoQoS of the current process (see the [throttle] config).

    Extraction workers call this on their own: background I/O mode and EcoQoS are not inherited
    from the parent, only the priority class is.
    """
    proc = kernel32.GetCurrentProcess()
    # Measured on an idle machine, indexing the same files: EcoQoS about 2x slower, background
    # I/O mode about 1.5x, idle CPU priority no cost until something else wants the CPU.
    if cfg.background_io:
        # lowers I/O and memory priority; it also resets the CPU priority class to NORMAL,
        # so IDLE must be set after it
        _check(kernel32.SetPriorityClass(proc, PROCESS_MODE_BACKGROUND_BEGIN), "SetPriorityClass(BACKGROUND)")
    if cfg.idle_priority:
        _check(kernel32.SetPriorityClass(proc, IDLE_PRIORITY_CLASS), "SetPriorityClass(IDLE)")

    # explicit both ways: turning it off must also opt out of throttling Windows may apply itself
    eco = _PowerThrottlingState(PROCESS_POWER_THROTTLING_CURRENT_VERSION,
                                PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
                                PROCESS_POWER_THROTTLING_EXECUTION_SPEED if cfg.efficiency_mode else 0)
    _check(kernel32.SetProcessInformation(proc, ProcessPowerThrottling, ctypes.byref(eco), ctypes.sizeof(eco)),
           "EcoQoS")


def apply_process_limits(cfg: Config) -> None:
    """Make the current process a polite background citizen, and cap it (and its children) in a Job Object."""
    global _job_handle
    apply_process_priority(cfg)
    proc = kernel32.GetCurrentProcess()
    if cfg.memory_limit_mb <= 0 and cfg.cpu_rate_percent <= 0:
        return
    # extraction workers are started after this, so they join the job: the CPU cap is shared by all of
    # them, the memory cap applies to each process on its own
    job = kernel32.CreateJobObjectW(None, None)
    if not _check(job, "CreateJobObject"):
        return
    if cfg.memory_limit_mb > 0:
        info = _ExtendedLimit()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_PROCESS_MEMORY
        info.ProcessMemoryLimit = cfg.memory_limit_mb * 1024 * 1024
        _check(kernel32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                                ctypes.byref(info), ctypes.sizeof(info)), "job memory limit")
    if cfg.cpu_rate_percent > 0:
        rate = _CpuRateControl(JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP,
                               max(1, min(100, cfg.cpu_rate_percent)) * 100)
        _check(kernel32.SetInformationJobObject(job, JobObjectCpuRateControlInformation,
                                                ctypes.byref(rate), ctypes.sizeof(rate)), "job CPU cap")
    if _check(kernel32.AssignProcessToJobObject(job, proc), "AssignProcessToJobObject"):
        _job_handle = job


def stdin_closed() -> bool:
    """Whether the writing end of our stdin pipe is closed: the supervisor asked us to stop, or is gone.

    This peeks instead of blocking in a read. A thread parked in a synchronous read on the pipe stalls
    the start-up of every process this one spawns: the extraction workers never got as far as running
    Python.
    """
    try:
        _winapi.PeekNamedPipe(msvcrt.get_osfhandle(0), 0)
    except OSError:  # BrokenPipeError: nobody can write to it any more
        return True
    return False


def rss_bytes() -> int:
    counters = _MemoryCounters()
    counters.cb = ctypes.sizeof(counters)
    if kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return counters.WorkingSetSize
    return 0


def total_memory() -> int:
    """Bytes of RAM in the machine."""
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(status)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return status.ullTotalPhys


def on_battery() -> bool:
    status = _SystemPowerStatus()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return False
    return status.ACLineStatus == 0


def cpu_times() -> tuple[int, int]:
    """(busy, total) time of the whole machine."""
    idle, kern, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user))

    def conv(ft: wintypes.FILETIME) -> int:
        return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

    total = conv(kern) + conv(user)  # kernel time includes idle time
    return total - conv(idle), total


default_roots = fixed_drives


def browse_roots() -> list[tuple[str, str]]:
    """(name, path) of where the folder browser starts."""
    return [(drive, drive) for drive in fixed_drives()]


def volume_key(root: str) -> str:
    return root[:2].upper()  # the drive: it has one change journal for all its roots


def open_journal(key: str, data_dir: Path) -> tuple[str, Journal | None]:
    """(file system, change journal). No journal on anything but NTFS; JournalError when it cannot be opened."""
    fs = fs_type(key)
    return fs, Journal(key) if fs == "NTFS" else None


def file_attributes(st: os.stat_result, name: str) -> int:
    return st.st_file_attributes


def device_of(folder: str) -> int:
    return 0  # not needed, see same_volume()


def mount_of(path: str) -> str:
    return ""  # a drive that is gone takes its letter with it; nothing is left to scan


def same_volume(st: os.stat_result, device: int) -> bool:
    return True  # a mounted folder is a reparse point, which is skipped anyway


def file_access() -> bool | None:
    return None  # the service is LocalSystem


def data_root() -> Path:
    return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "sindex"


def system_exclude_paths() -> list[str]:
    paths = []
    for var in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
        if value := os.environ.get(var):
            paths.append(value)
    drive = os.environ.get("SystemDrive", "C:")
    return paths + [drive + "\\Windows.old", drive + "\\PerfLogs", drive + "\\$WinREAgent"]


def kill_tree(proc: subprocess.Popen) -> None:
    # /T: python.exe of a venv is a launcher with the real interpreter as its child
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, creationflags=CREATE_FLAGS)


def open_file(path: str) -> None:
    """Launch `path` in its OS-associated viewer, as a double-click in Explorer would.

    Raises OSError when there is nothing associated with the file type or, in the installed service (LocalSystem
    in Session 0, which has no desktop), when nobody is logged in at the console: it then starts a helper on the
    desktop of that user that opens the file and focuses its window (see usersession.py).
    """
    if usersession.in_service_session():
        # a viewer started from Session 0 may not take the foreground; this helper opens the file and focuses it
        usersession.launch(subprocess.list2cmdline(launcher.helper_command("show", path)))
        return
    os.startfile(path)  # noqa: S606 -- token-gated like every other mutating action; see web/server.py


def open_folder(path: str) -> None:
    """Show the folder of the file `path` in Explorer, with the file selected when it still exists.

    Like open_file() it shows the result on the desktop of the logged-in user. FileNotFoundError says the
    folder is gone, ValueError that `path` is not a full path.
    """
    folder = os.path.dirname(path)
    service = usersession.in_service_session()
    if os.path.exists(path):
        if service:
            usersession.launch(f'explorer.exe /select,"{path}"')
            return
        try:
            # A command line string on purpose: Explorer wants quotes around the path only, /select,"<path>".
            # A list would have Python quote "/select,..." as a whole, and Explorer then ignores it and opens
            # Documents. A path cannot hold a quote character. Explorer answers 1 even when it worked.
            subprocess.run(f'explorer.exe /select,"{path}"', check=False, timeout=15)
        except subprocess.TimeoutExpired as e:
            raise OSError("Explorer did not answer") from e
    elif os.path.isdir(folder):
        # token-gated like open_file(); the file is gone, so there is nothing to select
        if service:
            usersession.launch(f'explorer.exe "{folder}"')
        else:
            os.startfile(folder)
    else:
        raise FileNotFoundError(f"the folder {folder} no longer exists")
