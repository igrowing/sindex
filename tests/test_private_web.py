"""On Linux and macOS other users of the computer reach the web UI too: every route that tells anything asks for
the token."""

import os
import stat
import urllib.error
import urllib.request
import webbrowser
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from sindex import cli, config, platform

from .test_index_search import run_index


@pytest.fixture
def private(web, monkeypatch):
    monkeypatch.setattr(platform, "PRIVATE_WEB", True)
    return web


def ask(cfg, path: str, *, form: dict | None = None, **headers):
    """(status, headers, text) of a GET, or of a form POST."""
    data = None if form is None else urlencode(form).encode("ascii")
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.web_port}{path}", data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.headers, r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode("utf-8")


def log_in(cfg, **form) -> str:
    """The cookie a browser holds after logging in."""
    status, headers, _ = ask(cfg, "/login", form={"token": cfg.token, **form})
    assert status == 200
    return headers["Set-Cookie"].split(";")[0]


@pytest.mark.parametrize("path", ["/", "/settings.html", "/api/search?query=walrus", "/api/status",
                                  "/api/search.rss?query=walrus", "/api/export.csv?query=walrus", "/api/settings",
                                  "/api/health", "/no-such-page"])
def test_nothing_is_told_without_the_token(private, path):
    status, _, text = ask(private, path)
    assert status == 403
    assert private.token not in text


def test_logging_in_opens_the_pages_and_the_search(private, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_text("walrus", encoding="utf-8")
    run_index(private, tmp_path / "docs")

    status, headers, _ = ask(private, "/login", form={"token": private.token})
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Max-Age=" in cookie

    # the browser sends the cookies of everything else on 127.0.0.1 too, well formed or not
    jar = f'other=1; bad cookie{{}}; {cookie.split(";")[0]}; last="x'
    status, _, text = ask(private, "/api/search?query=walrus", Cookie=jar)
    assert status == 200 and "a.txt" in text
    status, _, page = ask(private, "/", Cookie=jar)
    assert status == 200 and private.token in page


def test_the_token_header_is_enough_too(private):
    assert ask(private, "/api/status", **{"X-Sindex-Token": private.token})[0] == 200


@pytest.mark.parametrize("token", ["", "wrong", "s\u00e9cret"])
def test_a_wrong_token_does_not_log_in(private, token):
    status, headers, _ = ask(private, "/login", form={"token": token})
    assert status == 403
    assert headers["Set-Cookie"] is None
    assert ask(private, "/api/status", Cookie=f"sindex_{private.web_port}=wrong")[0] == 403


def test_an_empty_token_in_the_settings_lets_nobody_in(private):
    private.token = ""
    assert ask(private, "/login", form={"token": ""})[0] == 403
    assert ask(private, "/api/status", Cookie=f"sindex_{private.web_port}=")[0] == 403


def test_a_cookie_alone_cannot_change_anything(private):
    cookie = log_in(private)
    status, _, _ = ask(private, "/api/pause", form={}, Cookie=cookie)
    assert status == 403
    assert not (private.data_dir / "paused").exists()


@pytest.mark.parametrize(("wanted", "opened"), [
    ("/?query=walrus", "/?query=walrus"),
    ("https://example.com/", "/"),
    ("//example.com/", "/"),
    ('/?q="><script>', "/?q=&quot;&gt;&lt;script&gt;"),
])
def test_logging_in_goes_on_to_a_page_of_ours_only(private, wanted, opened):
    _, _, text = ask(private, "/login", form={"token": private.token, "next": wanted})
    assert f'content="0;url={opened}"' in text


def test_what_holds_nothing_private_stays_open(private):
    assert ask(private, "/style.css")[0] == 200
    assert ask(private, "/opensearch.xml")[0] == 200


def test_windows_keeps_its_pages_open(web, monkeypatch):
    monkeypatch.setattr(platform, "PRIVATE_WEB", False)
    assert ask(web, "/api/status")[0] == 200


def test_ui_logs_the_browser_in_through_a_file_of_this_user_only(cfg, monkeypatch):
    monkeypatch.setattr(platform, "PRIVATE_WEB", True)
    monkeypatch.setattr(cli, "BROWSER_WAIT_S", 0)
    saved = config.load(cfg.data_dir)
    seen = {}

    def browse(url: str) -> bool:
        page = cli.login_page_path()
        seen.update(url=url, page=page.read_text(encoding="utf-8"), mode=stat.S_IMODE(page.stat().st_mode))
        assert url == page.as_uri()
        return True

    monkeypatch.setattr(webbrowser, "open", browse)
    cli.login_page_path().write_text("left over", encoding="utf-8")
    assert cli.cmd_ui(SimpleNamespace(data_dir=str(cfg.data_dir), path=None, query="red fox")) == 0

    assert saved.token not in seen["url"]  # a command line can be read by every user
    assert f'value="{saved.token}"' in seen["page"]
    assert f'action="http://127.0.0.1:{saved.web_port}/login"' in seen["page"]
    assert 'value="/?query=red+fox"' in seen["page"]
    if os.name != "nt":
        assert seen["mode"] == 0o600
    assert not cli.login_page_path().exists()


def test_ui_says_how_to_log_in_without_a_browser(cfg, monkeypatch, capsys):
    monkeypatch.setattr(platform, "PRIVATE_WEB", True)
    monkeypatch.setattr(webbrowser, "open", lambda url: False)
    assert cli.cmd_ui(SimpleNamespace(data_dir=str(cfg.data_dir), path=None, query=None)) == 0
    out = capsys.readouterr().out
    assert "config.toml" in out and "http://127.0.0.1:" in out
    assert not cli.login_page_path().exists()


@pytest.mark.skipif(os.name == "nt", reason="file modes")
def test_the_token_and_the_index_are_readable_by_their_owner_only(cfg, tmp_path):
    saved = config.load(cfg.data_dir)
    toml = cfg.data_dir / "config.toml"
    toml.chmod(0o644)  # written by an older sindex
    config.save(saved)
    (tmp_path / "docs").mkdir()
    run_index(cfg, tmp_path / "docs")

    for path in (toml, toml.with_suffix(".toml.bak"), cfg.db_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


@pytest.mark.skipif(os.name == "nt", reason="file modes")
def test_a_settings_file_open_to_others_is_closed_when_read(cfg):
    config.load(cfg.data_dir)
    toml = cfg.data_dir / "config.toml"
    toml.chmod(0o644)  # written by an older sindex, or by hand
    config.load(cfg.data_dir)
    assert stat.S_IMODE(toml.stat().st_mode) == 0o600
