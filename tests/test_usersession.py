from __future__ import annotations

import ctypes
from ctypes import wintypes

import pytest

from sindex import usersession


def test_a_test_shell_is_not_the_service_session():
    assert usersession.in_service_session() is False


def test_launch_names_the_windows_error_when_there_is_no_user_token():
    # WTSQueryUserToken needs the privilege that only LocalSystem has: an ordinary shell gets 1314 (an elevated
    # administrator shell has no such privilege either). The error must carry the number, not a bare "not supported".
    with pytest.raises(OSError, match=r"WinError 1314") as info:
        usersession.launch("explorer.exe")
    assert info.value.winerror == 1314


def test_the_token_a_program_is_started_with_is_the_limited_one():
    # WTSQueryUserToken gives an administrator the elevated token. A program started with it runs at High
    # integrity, and Windows then drops the messages it sends to the user's own (Medium) programs, for example
    # the "open this file" hand-off to an already running viewer. The limited token is what Explorer itself uses.
    token = wintypes.HANDLE()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    assert advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x000F01FF, ctypes.byref(token))

    try:
        limited = usersession._limited_token(token)
    except OSError as e:
        if e.winerror != 1346:  # ERROR_BAD_IMPERSONATION_LEVEL
            raise
        # only LocalSystem, which the service is, gets a linked token it can start programs with: an elevated
        # administrator gets one that merely identifies the user
        pytest.skip("an elevated shell cannot copy the linked token; this needs LocalSystem")
    try:
        assert usersession._elevation_type(limited) != usersession.TOKEN_ELEVATION_FULL
    finally:
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle(limited)


def _window(title: str) -> int:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
    user32.CreateWindowExW.restype = wintypes.HWND
    ws_popup_visible = 0x90000000
    return user32.CreateWindowExW(0, "STATIC", title, ws_popup_visible, 0, 0, 100, 50, None, None, None, None)


def test_find_window_matches_a_visible_window_by_the_file_name_in_its_title():
    hwnd = _window("sindex-marker-7431.jpg - Some Viewer")
    assert hwnd
    try:
        assert usersession._find_window("Sindex-Marker-7431.JPG") == hwnd
        assert usersession._find_window("sindex-marker-0000.jpg") is None
    finally:
        ctypes.WinDLL("user32").DestroyWindow(ctypes.c_void_p(hwnd))


def test_show_opens_the_file_then_waits_for_its_window_and_focuses_it(monkeypatch):
    opened, focused, found = [], [], iter([None, None, 77])
    monkeypatch.setattr(usersession.os, "startfile", opened.append)
    monkeypatch.setattr(usersession, "_find_window", lambda name: next(found))
    monkeypatch.setattr(usersession, "_to_front", focused.append)
    monkeypatch.setattr(usersession.time, "sleep", lambda s: None)

    assert usersession.show(r"D:\Pics\my photo.jpg") is True

    assert opened == [r"D:\Pics\my photo.jpg"]
    assert focused == [77]


def test_show_gives_up_when_no_window_appears(monkeypatch):
    monkeypatch.setattr(usersession.os, "startfile", lambda path: None)
    monkeypatch.setattr(usersession, "_find_window", lambda name: None)
    monkeypatch.setattr(usersession.time, "sleep", lambda s: None)
    assert usersession.show(r"D:\Pics\a.jpg", timeout=0.0) is False
