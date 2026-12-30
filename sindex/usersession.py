"""Start a program on the desktop of the logged-in user from the service.

The installed service is LocalSystem in Session 0, which Windows isolates from every desktop: `os.startfile` and
Explorer started from there either fail (ERROR_NOT_SUPPORTED) or open a window nobody can see. LocalSystem holds
SeTcbPrivilege, so it may ask for the token of the user of the active console session and start the program with it.
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import wintypes

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
userenv = ctypes.WinDLL("userenv", use_last_error=True)
user32 = ctypes.WinDLL("user32", use_last_error=True)

NO_SESSION = 0xFFFFFFFF  # WTSGetActiveConsoleSessionId: nobody is at the console
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000  # the helper is python.exe: no console window may flash
ERROR_NO_SUCH_LOGON_SESSION = 1312
TOKEN_ELEVATION_TYPE = 18  # TOKEN_INFORMATION_CLASS values
TOKEN_LINKED_TOKEN = 19
TOKEN_ELEVATION_FULL = 2  # TokenElevationTypeFull: the administrator's elevated token (1 default, 3 limited)
SECURITY_IMPERSONATION = 2
TOKEN_PRIMARY = 1
MAXIMUM_ALLOWED = 0x02000000


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD), ("lpReserved", wintypes.LPWSTR), ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR), ("dwX", wintypes.DWORD), ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD), ("dwYSize", wintypes.DWORD), ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD), ("dwFillAttribute", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD), ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE), ("hStdOutput", wintypes.HANDLE), ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE),
                ("dwProcessId", wintypes.DWORD), ("dwThreadId", wintypes.DWORD)]


kernel32.GetCurrentProcessId.argtypes = []
kernel32.GetCurrentProcessId.restype = wintypes.DWORD
kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
kernel32.WTSGetActiveConsoleSessionId.argtypes = []
kernel32.WTSGetActiveConsoleSessionId.restype = wintypes.DWORD
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL
wtsapi32.WTSQueryUserToken.argtypes = [wintypes.ULONG, ctypes.POINTER(wintypes.HANDLE)]
wtsapi32.WTSQueryUserToken.restype = wintypes.BOOL
userenv.CreateEnvironmentBlock.argtypes = [ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.BOOL]
userenv.CreateEnvironmentBlock.restype = wintypes.BOOL
userenv.DestroyEnvironmentBlock.argtypes = [ctypes.c_void_p]
userenv.DestroyEnvironmentBlock.restype = wintypes.BOOL
advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
advapi32.GetTokenInformation.restype = wintypes.BOOL
advapi32.DuplicateTokenEx.argtypes = [
    wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.POINTER(wintypes.HANDLE)]
advapi32.DuplicateTokenEx.restype = wintypes.BOOL
advapi32.CreateProcessAsUserW.argtypes = [
    wintypes.HANDLE, wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL,
    wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR, ctypes.POINTER(_StartupInfo),
    ctypes.POINTER(_ProcessInformation)]
advapi32.CreateProcessAsUserW.restype = wintypes.BOOL


def _fail() -> OSError:
    return ctypes.WinError(ctypes.get_last_error())  # an OSError whose text names the WinError number


def _elevation_type(token: wintypes.HANDLE) -> int:
    value = wintypes.DWORD()
    size = wintypes.DWORD()
    if not advapi32.GetTokenInformation(token, TOKEN_ELEVATION_TYPE, ctypes.byref(value), ctypes.sizeof(value),
                                        ctypes.byref(size)):
        raise _fail()
    return value.value


def _limited_token(token: wintypes.HANDLE) -> wintypes.HANDLE:
    """The user's normal (Medium integrity) token; takes over `token` and returns the handle to close.

    For an administrator WTSQueryUserToken gives the elevated token. A program started with it runs at High
    integrity, and Windows then drops the messages it sends to the user's own programs, for example the hand-off
    of a file to an already running viewer: it "opens" and nothing appears. The limited token is linked to it.
    """
    if _elevation_type(token) != TOKEN_ELEVATION_FULL:
        return token
    linked = wintypes.HANDLE()  # TOKEN_LINKED_TOKEN is a struct holding just this handle
    size = wintypes.DWORD()
    primary = wintypes.HANDLE()
    try:
        if not advapi32.GetTokenInformation(token, TOKEN_LINKED_TOKEN, ctypes.byref(linked), ctypes.sizeof(linked),
                                            ctypes.byref(size)):
            raise _fail()
        # the linked token is an impersonation token, and CreateProcessAsUserW needs a primary one
        if not advapi32.DuplicateTokenEx(linked, MAXIMUM_ALLOWED, None, SECURITY_IMPERSONATION, TOKEN_PRIMARY,
                                         ctypes.byref(primary)):
            raise _fail()
    finally:
        if linked:
            kernel32.CloseHandle(linked)
        kernel32.CloseHandle(token)
    return primary


def in_service_session() -> bool:
    session = wintypes.DWORD()
    if not kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session)):
        raise _fail()
    return session.value == 0


def launch(command_line: str) -> None:
    """Start `command_line` on the desktop of the user at the console, without waiting for it.

    Raises OSError (with `winerror`) when nobody is logged in or the caller may not take the user's token,
    which is every caller but LocalSystem.
    """
    session = kernel32.WTSGetActiveConsoleSessionId()
    if session == NO_SESSION:
        raise OSError(ERROR_NO_SUCH_LOGON_SESSION, "nobody is logged in at the console")
    token = wintypes.HANDLE()
    if not wtsapi32.WTSQueryUserToken(session, ctypes.byref(token)):
        raise _fail()
    token = _limited_token(token)
    env = ctypes.c_void_p()
    try:
        if not userenv.CreateEnvironmentBlock(ctypes.byref(env), token, False):
            raise _fail()
        try:
            startup = _StartupInfo()
            startup.cb = ctypes.sizeof(_StartupInfo)
            startup.lpDesktop = r"winsta0\default"  # the interactive desktop, not the service's invisible one
            info = _ProcessInformation()
            buffer = ctypes.create_unicode_buffer(command_line)  # CreateProcessAsUserW may write into it
            if not advapi32.CreateProcessAsUserW(
                    token, None, buffer, None, None, False, CREATE_UNICODE_ENVIRONMENT | CREATE_NO_WINDOW, env, None,
                    ctypes.byref(startup), ctypes.byref(info)):
                raise _fail()
            kernel32.CloseHandle(info.hProcess)
            kernel32.CloseHandle(info.hThread)
        finally:
            userenv.DestroyEnvironmentBlock(env)
    finally:
        kernel32.CloseHandle(token)


_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL
user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
user32.keybd_event.restype = None

SW_RESTORE = 9
VK_MENU = 0x12
KEYEVENTF_KEYUP = 0x0002
FIND_TIMEOUT_S = 5.0  # a viewer that starts cold needs a moment before its window has a title
FIND_POLL_S = 0.1


def _find_window(name: str) -> int | None:
    """A visible top-level window whose title holds `name` (the file name: viewers put it in the title)."""
    wanted = name.lower()
    found: list[int] = []

    def visit(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if wanted in buffer.value.lower():
                    found.append(hwnd)
                    return False
        return True

    user32.EnumWindows(_EnumProc(visit), 0)  # returns 0 when `visit` stops the walk, so the result means nothing
    return found[0] if found else None


def _to_front(hwnd: int) -> None:
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # Windows only lets the process that has had the latest input take the foreground; a tap on Alt, sent by
    # this process, counts as such input
    user32.keybd_event(VK_MENU, 0, 0, 0)
    user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
    user32.SetForegroundWindow(hwnd)


def show(path: str, *, timeout: float = FIND_TIMEOUT_S) -> bool:
    """Open `path` in its associated program and bring that program's window to the front.

    Runs on the user's desktop (see launch()). A viewer that was running already takes the file into its open
    window without a new process, so the window is found by the file name in its title and not by process.
    False when no such window appeared in time (the file was still opened).
    """
    # the path came through the token-gated /api/open, like control.open_file()
    os.startfile(path)  # noqa: S606
    name = os.path.basename(path)
    deadline = time.monotonic() + timeout
    while True:
        if hwnd := _find_window(name):
            _to_front(hwnd)
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(FIND_POLL_S)
