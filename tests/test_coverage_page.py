"""packaging/coverage_page.py, which makes the split view of the coverage report."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "packaging" / "coverage_page.py"
spec = importlib.util.spec_from_file_location("coverage_page", SCRIPT)
coverage_page = importlib.util.module_from_spec(spec)
spec.loader.exec_module(coverage_page)


def test_a_source_file_opens_on_the_right_and_other_links_stay_in_the_list(tmp_path):
    index = '<a href="function_index.html">Functions</a> <a href="z_1a_db_py.html">sindex/db.py</a>'
    (tmp_path / "index.html").write_text(index, encoding="utf-8")

    view = coverage_page.build(tmp_path)

    files = (tmp_path / "files.html").read_text(encoding="utf-8")
    assert '<a target="code" href="z_1a_db_py.html">' in files
    assert '<a href="function_index.html">' in files
    page = view.read_text(encoding="utf-8")
    assert 'src="files.html"' in page and 'name="code"' in page


def test_a_report_without_source_files_is_refused(tmp_path):
    (tmp_path / "index.html").write_text("<html></html>", encoding="utf-8")

    with pytest.raises(ValueError, match="no source files"):
        coverage_page.build(tmp_path)
