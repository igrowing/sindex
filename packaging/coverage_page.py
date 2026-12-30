"""Turn the HTML report of `coverage html` into one page: the files on the left, the clicked file on the right."""

from __future__ import annotations

import re
import sys
from pathlib import Path

VIEW = """<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<title>sindex test coverage</title>
<style>
  body { margin: 0; display: flex; height: 100vh; }
  iframe { border: 0; height: 100%; }
  #files { width: 40%; min-width: 15%; resize: horizontal; overflow: hidden; border-right: 1px solid #888; }
  #files iframe { width: 100%; }
  #code { flex: 1; }
</style>
<div id="files"><iframe src="files.html" title="files"></iframe></div>
<iframe id="code" name="code" title="source"></iframe>
"""

# the pages of the source files; the other links of the list (functions, classes) stay on the left
SOURCE_LINK = re.compile(r'<a href="([^"]+_py\.html)')


def build(report: Path) -> Path:
    """Add view.html to the report in `report` and return its path."""
    index = (report / "index.html").read_text(encoding="utf-8")
    files, links = SOURCE_LINK.subn(r'<a target="code" href="\1', index)
    if not links:
        raise ValueError(f"no source files listed in {report / 'index.html'}")
    (report / "files.html").write_text(files, encoding="utf-8")
    view = report / "view.html"
    view.write_text(VIEW, encoding="utf-8")
    return view


if __name__ == "__main__":
    build(Path(sys.argv[1]))
