from __future__ import annotations

import sys

from sindex import launcher


def test_helper_command_of_an_environment_runs_the_cli_module():
    cmd = launcher.helper_command("show", r"D:\a b.jpg")
    assert cmd[1:] == ["-m", "sindex.cli", "show", r"D:\a b.jpg"]


def test_helper_command_of_the_executable_is_its_own_command(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert launcher.helper_command("show", "x.jpg") == [sys.executable, "show", "x.jpg"]
