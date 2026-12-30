"""What the file preview of the web UI needs besides HTTP: which files can be shown and as what, signed addresses
for elements that cannot send the token, byte ranges, opening a file safely, and parts of a text file."""

from __future__ import annotations

import hashlib
import hmac
import html
import os
import re
import sys
import threading
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlencode

from .. import textnorm
from ..config import Config
from ..extract import Context, text
from ..search import highlight_spans
from ..throttle import Throttle

BLOCK_BYTES = 64 * 1024
PAGE_CHARS = 200_000  # of a text file shown at once; a longer one is shown in parts

# extension -> (kind, Content-Type): the only files whose bytes are served. HEIC, TIFF and camera RAW are left out,
# because the browser cannot show them.
MEDIA_TYPES = {
    "jpg": ("image", "image/jpeg"), "jpeg": ("image", "image/jpeg"), "png": ("image", "image/png"),
    "gif": ("image", "image/gif"), "webp": ("image", "image/webp"), "avif": ("image", "image/avif"),
    "bmp": ("image", "image/bmp"), "svg": ("image", "image/svg+xml"),
    "mp3": ("audio", "audio/mpeg"), "wav": ("audio", "audio/wav"), "ogg": ("audio", "audio/ogg"),
    "oga": ("audio", "audio/ogg"), "opus": ("audio", "audio/ogg"), "m4a": ("audio", "audio/mp4"),
    "aac": ("audio", "audio/aac"), "flac": ("audio", "audio/flac"),
    "pdf": ("pdf", "application/pdf"),
}


# the PDF viewer that comes with sindex (PDF.js, see THIRD_PARTY_NOTICES.md). A name cannot hold a path separator or
# start with a dot, so no address leads out of the folder
_ASSET = re.compile(r"/pdfjs/((?:(?:cmaps|standard_fonts|iccs|wasm)/)?[A-Za-z0-9_][A-Za-z0-9_.-]*)")
_ASSET_TYPES = {".mjs": "text/javascript; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8", ".wasm": "application/wasm"}
STATIC = Path(__file__).with_name("static")


def asset(url_path: str) -> tuple[Path, str] | None:
    """(file, Content-Type) of a file of the PDF viewer; None when the address names none."""
    m = _ASSET.fullmatch(url_path)
    if m is None:
        return None
    path = STATIC / "pdfjs" / m[1]
    if not path.is_file():
        return None
    return path, _ASSET_TYPES.get(path.suffix, "application/octet-stream")


def kind_of(ext: str, cfg: Config) -> str | None:
    """"image", "audio", "pdf" or "text"; None for a file that is not shown."""
    if ext in MEDIA_TYPES:
        return MEDIA_TYPES[ext][0]
    return "text" if ext in cfg.text_exts else None


def _signature(key: bytes, ref: dict[str, str], expires: str) -> str:
    message = "\0".join([ref.get("id", ""), ref.get("dir", ""), ref.get("name", ""), expires])
    return hmac.new(key, message.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def signed_url(key: bytes, ref: dict[str, str], expires: float) -> str:
    """The address of the file that `ref` (`id`, or `dir` and `name`) means, usable until `expires`."""
    until = str(int(expires))
    return "/api/file?" + urlencode({**ref, "expires": until, "sig": _signature(key, ref, until)})


def signature_ok(key: bytes, q: dict[str, str], now: float) -> bool:
    until = q.get("expires", "")
    if not until.isdecimal() or int(until) < now:
        return False
    return hmac.compare_digest(q.get("sig", "").encode("utf-8"), _signature(key, q, until).encode("ascii"))


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """(first, last) byte of a `Range: bytes=...` header; None sends the whole file (no header, or one that is not
    a single byte range, which a server may ignore). ValueError: nothing of the file is in the range."""
    if not header or not header.startswith("bytes=") or "," in header:
        return None
    first, dash, last = header[len("bytes="):].strip().partition("-")
    if not dash or not (first + last).isdecimal():
        return None
    if not first:  # the last so many bytes
        start, end = max(0, size - int(last)), size - 1
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    if start > end:
        raise ValueError("range not satisfiable")
    return start, end


def _no_link(path: str) -> None:
    """The service reads as LocalSystem: a link put where an indexed file or one of its folders was must not lead
    it to a file that the index does not hold."""
    real = os.path.realpath(path, strict=True)
    if os.path.normcase(real) != os.path.normcase(os.path.abspath(path)):
        raise PermissionError(f"{path} leads through a link to another place")


def open_file(path: str) -> BinaryIO:
    """`path` opened for reading, unless it goes through a link or junction. OSError: gone, locked or a link."""
    _no_link(path)
    f = open(path, "rb")
    try:
        _no_link(path)  # again: it may have been swapped between the check and the open
        if not os.path.samestat(os.fstat(f.fileno()), os.lstat(path)):
            raise PermissionError(f"{path} was replaced while it was opened")
    except OSError:
        f.close()
        raise
    return f


def _marked_html(body: str, spans: list[tuple[int, int]]) -> str:
    out: list[str] = []
    done = 0
    for start, end in spans:
        out += [html.escape(body[done:start]), "<mark>", html.escape(body[start:end]), "</mark>"]
        done = end
    out.append(html.escape(body[done:]))
    return "".join(out)


def text_page(path: str, cfg: Config, page: int | None, query: str, *, regex: bool, case_sensitive: bool) -> dict:
    """One part of a text file as HTML with the search words marked. `page` counts from 0; None is the first part
    with a hit (else the first part). The file is decoded as it is read and only one part is kept.

    NotText: binary content. OSError: the file cannot be read.
    """
    def marks(body: str) -> list[tuple[int, int]]:
        if not query.strip():
            return []
        try:
            return highlight_spans(body, query, regex=regex, case_sensitive=case_sensitive)
        except ValueError:
            return []  # a bad pattern: the file is shown without highlighting

    def answer(number: int, body: str, spans: list[tuple[int, int]], *, has_more: bool) -> dict:
        return {"page": number, "has_more": has_more, "html": _marked_html(body, spans)}

    first: tuple[str, bool] | None = None
    with open_file(path) as f:
        # the context only takes the encoding; the throttle is not used, a person is waiting
        pieces = text.extract(f, Context(Throttle(cfg, threading.Event())))
        parts = textnorm.chunks(pieces, PAGE_CHARS, sys.maxsize)
        number, body = 0, next(parts, None)
        while body is not None:
            following = next(parts, None)
            if page is None:
                if spans := marks(body):
                    return answer(number, body, spans, has_more=following is not None)
                if number == 0:
                    first = (body, following is not None)
            elif number == page:
                return answer(number, body, marks(body), has_more=following is not None)
            number, body = number + 1, following
    if first is not None:
        return answer(0, first[0], [], has_more=first[1])
    return {"message": "The file is empty." if number == 0 else "The file has no such part."}
