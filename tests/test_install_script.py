"""install.sh, run with stand-ins for every program that would download or install something."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "install.sh"

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the script is for Linux")

RECORD = '#!/bin/sh\necho "$(basename "$0") $*" >> "$CALLS"\n'
UV = RECORD + 'if [ "$1 $2 ${3:-}" = "tool dir --bin" ]; then echo "$STUBS"; fi\n'
# answers the three downloads: the page of the latest release, the wheel, and the installer of uv
CURL = RECORD + """
for last; do :; done
while [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done
case $last in
    */releases/latest) printf %s "$LATEST" ;;
    *.whl) [ -z "${NO_WHEEL:-}" ] || exit 22; echo wheel > "$out" ;;
    *astral.sh*) echo 'mkdir -p "$HOME/.local/bin" && cp "$STUBS/hidden-uv" "$HOME/.local/bin/uv"' > "$out" ;;
esac
"""


@pytest.fixture
def machine(tmp_path):
    """run(*arguments, **environment) -> (exit code, output, the commands that were called)"""
    stubs, home = tmp_path / "stubs", tmp_path / "home"
    stubs.mkdir()
    home.mkdir()
    for name, text in {"curl": CURL, "uv": UV, "hidden-uv": UV, "sindex": RECORD, "systemctl": RECORD,
                       "id": "#!/bin/sh\necho ${FAKE_UID:-1000}\n"}.items():
        (stubs / name).write_text(text, encoding="utf-8")
        (stubs / name).chmod(0o755)
    calls = tmp_path / "calls"

    def run(*arguments: str, **environment: str) -> tuple[int, str, list[str]]:
        calls.write_text("", encoding="utf-8")
        env = {"PATH": f"{stubs}:/usr/bin:/bin", "HOME": str(home), "STUBS": str(stubs), "CALLS": str(calls),
               "LATEST": "https://github.com/igrowing/sindex/releases/tag/v1.2.3", **environment}
        # through standard input, as `curl ... | sh` does it
        done = subprocess.run(["sh", "-s", "--", *arguments], input=SCRIPT.read_bytes(), env=env, cwd=tmp_path,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30, check=False)
        return done.returncode, done.stdout.decode("utf-8"), calls.read_text(encoding="utf-8").splitlines()

    run.stubs, run.home = stubs, home
    return run


def test_the_latest_release_is_installed_and_started(machine):
    code, out, calls = machine()

    assert code == 0, out
    assert any(c.endswith("/releases/download/v1.2.3/sindex-1.2.3-py3-none-any.whl") for c in calls)
    assert not any("astral.sh" in c for c in calls), "uv is there already"
    install = next(i for i, c in enumerate(calls) if c.startswith("uv tool install --force --python 3.12 "))
    assert calls[install].endswith("/sindex-1.2.3-py3-none-any.whl")
    assert calls.index("sindex install --start") > install
    assert "sindex ui" not in calls, "there is no desktop to open a browser on"


def test_uv_is_installed_when_it_is_missing(machine):
    (machine.stubs / "uv").unlink()

    code, out, calls = machine()

    assert code == 0, out
    assert any("astral.sh" in c for c in calls) and "sindex install --start" in calls


def test_a_first_install_opens_the_search_page_and_an_update_does_not(machine):
    assert "sindex ui" in machine(DISPLAY=":0")[2]
    unit = machine.home / ".config/systemd/user/sindex.service"
    unit.parent.mkdir(parents=True)
    unit.touch()

    code, out, calls = machine(DISPLAY=":0")

    assert code == 0 and "updated" in out
    assert "sindex install --start" in calls and "sindex ui" not in calls


def test_a_local_file_is_installed_without_a_download(machine, tmp_path):
    (tmp_path / "my sindex.whl").touch()

    code, out, calls = machine("./my sindex.whl")

    assert code == 0, out
    assert "uv tool install --force --python 3.12 ./my sindex.whl" in calls
    assert not any(c.startswith("curl") for c in calls)


@pytest.mark.parametrize("environment,reason", [
    ({"FAKE_UID": "0"}, "without sudo"),
    ({"LATEST": "https://github.com/igrowing/sindex/releases"}, "found no release"),
    ({"NO_WHEEL": "1"}, "no file for Linux"),
])
def test_it_says_why_it_cannot_install_and_changes_nothing(machine, environment, reason):
    code, out, calls = machine(**environment)

    assert code == 1 and reason in out
    assert not any(c.startswith(("uv tool install", "sindex")) for c in calls)


def test_a_download_that_breaks_off_runs_nothing(machine):
    half = SCRIPT.read_bytes()[:-len(b'main "$@"\n')]
    done = subprocess.run(["sh"], input=half, env={**os.environ, "PATH": str(machine.stubs)}, capture_output=True,
                          timeout=30, check=False, executable="/bin/sh")
    assert done.returncode == 0 and done.stdout == b""
