"""The file preview of the web UI: what is served, to whom, and how the search words are marked."""

import json
import os
import urllib.error
import urllib.parse
import urllib.request

import pytest

from sindex import config
from sindex.indexer import Indexer
from sindex.search import highlight_spans
from sindex.web import preview

from .conftest import call, make_pdf, make_png

NOTES = "alpha\nÄpfel <b>bold</b> and Kyoto\n"


def _index(cfg, tmp_path):
    cfg.index_all_names = True  # sound files are only listed by name
    cfg.index_media_metadata = True
    root = tmp_path / "docs"
    root.mkdir()
    (root / "notes.md").write_text(NOTES, encoding="utf-8")
    make_png(root / "picture.png")
    make_pdf(root / "paper.pdf", ["alpha in a paper"])
    (root / "song.mp3").write_bytes(bytes(range(256)) * 400)
    (root / "data.xyz").write_bytes(b"whatever")
    assert Indexer(cfg, [str(root)], until_idle=True, limits=False).run() == 0
    return root


def _result(cfg, name):
    status, body = call(cfg, "/api/search?" + urllib.parse.urlencode({"query": name.split(".")[0], "names": "1"}))
    assert status == 200
    return next(r for r in json.loads(body)["results"] if r["name"] == name)


def _ref(result):
    return {"dir": result["dir_id"], "name": result["name"]} if result["id"] is None else {"id": result["id"]}


def _preview(cfg, ref, **params):
    status, body = call(cfg, "/api/preview?" + urllib.parse.urlencode({**ref, **params}), token="secret")
    return status, json.loads(body)


def _get(cfg, url, headers=None):
    req = urllib.request.Request(f"http://127.0.0.1:{cfg.web_port}{url}", headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


# -- highlighting ------------------------------------------------------

def _marked(text, query, **kwargs):
    return [text[a:b] for a, b in highlight_spans(text, query, **kwargs)]


@pytest.mark.parametrize(("text", "query", "expected"), [
    ("Kyoto and Tokyo", "kyo", ["Kyo"]),
    ("Kyoto and Tokyo", "*kyo", ["Kyo", "Tokyo"]),  # a leading star takes the start of the word
    ("Ein Äpfel, ein Apfel", "apfel", ["Äpfel", "Apfel"]),
    ("Cafe\u0301 au lait", "cafe", ["Cafe\u0301"]),
    ("στην Ελλάδα σήμερα", "ελλαδα", ["Ελλάδα"]),
    ("\u05e9\u05b8\u05c1\u05dc\u05d5\u05b9\u05dd \u05dc\u05db\u05dd", "\u05e9\u05dc\u05d5\u05dd",
     ["\u05e9\u05b8\u05c1\u05dc\u05d5\u05b9\u05dd"]),
    ("今日は東京都へ", "東京", ["東京"]),
    ("one two one", "one -two", ["one", "one"]),
    ("a c++ b c", "c++", ["c++"]),
    ("hello world", '"hello world"', ["hello world"]),
    ("", "x", []),
])
def test_words_are_marked_as_search_matches_them(text, query, expected):
    assert _marked(text, query) == expected


def test_case_and_regex_searches_mark_exactly():
    assert _marked("Kyoto kyoto", "kyoto", case_sensitive=True) == ["kyoto"]
    assert _marked("a12 b7", r"[ab]\d+", regex=True) == ["a12", "b7"]
    with pytest.raises(ValueError):
        highlight_spans("x", "(", regex=True)


# -- ranges, signatures, opening ---------------------------------------

@pytest.mark.parametrize(("header", "expected"), [
    (None, None), ("bytes=0-9", (0, 9)), ("bytes=10-", (10, 99)), ("bytes=-5", (95, 99)),
    ("bytes=90-1000", (90, 99)), ("bytes=0-1,5-6", None), ("bytes=a-b", None), ("items=0-1", None),
])
def test_parse_range(header, expected):
    assert preview.parse_range(header, 100) == expected


@pytest.mark.parametrize("header", ["bytes=100-", "bytes=5-2", "bytes=-0"])
def test_unsatisfiable_ranges(header):
    with pytest.raises(ValueError):
        preview.parse_range(header, 100)


def test_a_signature_covers_the_file_and_the_time():
    url = preview.signed_url(b"key", {"id": "7"}, 1000)
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert preview.signature_ok(b"key", q, 999)
    assert not preview.signature_ok(b"key", q, 1001)
    assert not preview.signature_ok(b"other", q, 999)
    assert not preview.signature_ok(b"key", {**q, "id": "8"}, 999)
    assert not preview.signature_ok(b"key", {**q, "expires": "9999"}, 999)
    assert not preview.signature_ok(b"key", {**q, "sig": "ü"}, 999)


def test_a_link_is_not_followed(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        os.symlink(secret, link)
    except OSError:
        pytest.skip("making a symbolic link needs a right this account does not have")
    with pytest.raises(PermissionError):
        preview.open_file(str(link))


def test_a_junction_is_not_followed(tmp_path):
    _winapi = pytest.importorskip("_winapi")
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.txt").write_text("a", encoding="utf-8")
    _winapi.CreateJunction(str(tmp_path / "real"), str(tmp_path / "joined"))
    with pytest.raises(PermissionError):
        preview.open_file(str(tmp_path / "joined" / "a.txt"))
    with preview.open_file(str(tmp_path / "real" / "a.txt")) as f:
        assert f.read() == b"a"


# -- text parts --------------------------------------------------------

def test_a_long_text_is_shown_in_parts_starting_at_the_first_hit(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(preview, "PAGE_CHARS", 100)
    path = tmp_path / "long.txt"
    path.write_text("filler words here\n" * 30 + "needle\n" + "more filler\n" * 30, encoding="utf-8")
    found = preview.text_page(str(path), cfg, None, "needle", regex=False, case_sensitive=False)
    assert "<mark>needle</mark>" in found["html"] and found["page"] > 0 and found["has_more"]
    start = preview.text_page(str(path), cfg, None, "absent", regex=False, case_sensitive=False)
    assert start["page"] == 0 and start["has_more"]
    assert preview.text_page(str(path), cfg, 1, "", regex=False, case_sensitive=False)["page"] == 1
    assert "no such part" in preview.text_page(str(path), cfg, 999, "", regex=False, case_sensitive=False)["message"]


def test_an_empty_file_says_so(cfg, tmp_path):
    path = tmp_path / "empty.txt"
    path.write_bytes(b"")
    assert "empty" in preview.text_page(str(path), cfg, None, "x", regex=False, case_sensitive=False)["message"]


# -- the web API -------------------------------------------------------

def test_text_is_escaped_and_marked(web, tmp_path):
    _index(web, tmp_path)
    status, data = _preview(web, _ref(_result(web, "notes.md")), query="apfel")
    assert status == 200 and data["kind"] == "text"
    assert "<mark>Äpfel</mark> &lt;b&gt;bold&lt;/b&gt;" in data["html"]


@pytest.mark.parametrize(("name", "kind", "ctype"), [
    ("picture.png", "image", "image/png"), ("paper.pdf", "pdf", "application/pdf"),
    ("song.mp3", "audio", "audio/mpeg"),
])
def test_media_is_served_by_a_signed_address(web, tmp_path, name, kind, ctype):
    root = _index(web, tmp_path)
    status, data = _preview(web, _ref(_result(web, name)))
    assert status == 200 and data["kind"] == kind
    status, body, headers = _get(web, data["url"])
    assert status == 200 and body == (root / name).read_bytes()
    assert headers["Content-Type"] == ctype and headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in headers["Content-Security-Policy"]


def test_ranges(web, tmp_path):
    root = _index(web, tmp_path)
    _, data = _preview(web, _ref(_result(web, "song.mp3")))
    whole = (root / "song.mp3").read_bytes()
    status, body, headers = _get(web, data["url"], {"Range": "bytes=10-19"})
    assert status == 206 and body == whole[10:20] and headers["Content-Range"] == f"bytes 10-19/{len(whole)}"
    status, _, headers = _get(web, data["url"], {"Range": f"bytes={len(whole)}-"})
    assert status == 416 and headers["Content-Range"] == f"bytes */{len(whole)}"


def test_the_token_and_the_signature_are_required(web, tmp_path):
    _index(web, tmp_path)
    result = _result(web, "picture.png")
    assert call(web, f"/api/preview?id={result['id']}")[0] == 403
    assert _get(web, f"/api/file?id={result['id']}")[0] == 403
    _, data = _preview(web, _ref(result))
    assert _get(web, data["url"].replace(f"id={result['id']}", "id=999"))[0] == 403


def test_only_what_the_index_holds_and_the_browser_shows(web, tmp_path):
    root = _index(web, tmp_path)
    assert _preview(web, {"id": 999999})[0] == 404
    assert _preview(web, {"id": "x"})[0] == 400
    assert _preview(web, {"id": "9" * 30})[0] == 400
    listed = _result(web, "song.mp3")
    assert _preview(web, {"dir": listed["dir_id"], "name": "..\\secret.txt"})[0] == 404
    status, data = _preview(web, _ref(_result(web, "data.xyz")))
    assert status == 200 and data["kind"] == "none" and data["message"]
    text = _result(web, "notes.md")
    url = preview.signed_url(web_key(web), {"id": str(text["id"])}, 2**40)
    assert _get(web, url)[0] == 415  # text is never served as a file
    (root / "picture.png").unlink()
    assert _preview(web, _ref(_result(web, "picture.png")))[0] == 404


def web_key(cfg):
    """The signing key of the running server, found through the thread that serves it."""
    import gc

    from sindex.web.server import _Server

    return next(s for s in gc.get_objects() if isinstance(s, _Server) and s.cfg is cfg).url_key


def test_binary_content_is_not_shown_as_text(web, tmp_path):
    root = _index(web, tmp_path)
    (root / "notes.md").write_bytes(b"\x00\x01\x02" * 100)
    status, data = _preview(web, _ref(_result(web, "notes.md")))
    assert status == 200 and data["kind"] == "none" and "not text" in data["message"]


def test_the_pdf_viewer_is_served(web):
    for path, ctype in (("pdf.min.mjs", "text/javascript"), ("pdf.worker.min.mjs", "text/javascript"),
                        ("pdf_viewer.mjs", "text/javascript"), ("pdf_viewer.css", "text/css"),
                        ("wasm/openjpeg.wasm", "application/wasm"), ("cmaps/90ms-RKSJ-H.bcmap", "application/"),
                        ("LICENSE", "application/")):
        status, body, headers = _get(web, f"/pdfjs/{path}")
        assert status == 200 and body and headers["Content-Type"].startswith(ctype), path
        assert "'wasm-unsafe-eval'" in headers["Content-Security-Policy"]


@pytest.mark.parametrize("path", ["/pdfjs/../server.py", "/pdfjs/%2e%2e/server.py", "/pdfjs/wasm/../../index.html",
                                  "/pdfjs/wasm\\..\\x", "/pdfjs/", "/pdfjs/wasm", "/pdfjs/other/x", "/pdfjs/.x",
                                  "/pdfjs/C:/Windows/win.ini"])
def test_only_the_viewer_files_are_served(path):
    assert preview.asset(path) is None


def test_the_setting_turns_it_off(web, tmp_path):
    _index(web, tmp_path)
    result = _result(web, "picture.png")
    _, data = _preview(web, _ref(result))
    assert b"const PREVIEW = true;" in call(web, "/")[1]
    config.apply(web.data_dir, {"preview_enabled": False})
    assert b"const PREVIEW = false;" in call(web, "/")[1]
    assert _preview(web, _ref(result))[0] == 403
    assert _get(web, data["url"])[0] == 403
