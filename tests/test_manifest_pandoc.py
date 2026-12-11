"""
Tests for the other formats that are rendered with pandoc (HTML, reStructuredText, Org, Word, OpenDocument), see also
test_manifest_tex.py for LaTeX
"""
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import codecheck as codecheck_module
from codecheck import Codecheck

from .conftest import build_certificate, requires_pandoc, requires_typst, section

DATA = Path(__file__).parent / "data"
SOURCE_FORMATS = ["tex", "html", "rst", "org"]  # text files: source and rendered
BINARY_FORMATS = ["docx", "odt"]  # no readable source: rendered only
ALL_FORMATS = SOURCE_FORMATS + BINARY_FORMATS


def write_manifest(tmp_path, names):
    (tmp_path / "codecheck.yml").write_text(yaml.dump({
        "repository": "https://github.com/example/repo",
        "manifest": [{"file": n, "comment": f"comment {n}"} for n in names],
    }))


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Every example file under its own name plus a `.htm` copy, broken and large files."""
    outputs = tmp_path / "codecheck" / "outputs"
    outputs.mkdir(parents=True)
    for fmt in ALL_FORMATS:
        shutil.copy2(DATA / f"results_table.{fmt}", outputs / f"results_table.{fmt}")
    shutil.copy2(DATA / "results_table.html", outputs / "old.HTM")  # extensions are not case sensitive
    (outputs / "broken.docx").write_bytes(b"this is not a docx file")
    (outputs / "large.html").write_text("<p>" + "x" * (codecheck_module.MAX_PANDOC_BYTES + 1) + "</p>")
    shutil.copy2(DATA / "results_table.docx", outputs / "padded.docx")  # zip archives often are large (images)
    with open(outputs / "padded.docx", "ab") as f:
        f.write(b"\0" * (codecheck_module.MAX_PANDOC_BYTES + 1))  # data after the zip is ignored by readers
    (outputs / "styled.html").write_text(
        '<div class="x"><p>hi <span style="c">a</span> <a href="u" target="_blank">l</a></p></div>'
        '<h2 id="i">Head</h2>')
    write_manifest(tmp_path, [f"results_table.{fmt}" for fmt in ALL_FORMATS] + ["old.HTM", "broken.docx", "large.html", "padded.docx", "styled.html"])
    monkeypatch.chdir(tmp_path / "codecheck")
    return tmp_path / "codecheck"


def render(name, **kwds):
    return section(Codecheck().manifest_files(**kwds).data, name)


@requires_pandoc
@pytest.mark.parametrize("fmt", ALL_FORMATS)
def test_rendered_table(workspace, fmt):
    sec = render(f"results_table.{fmt}")
    assert "No preview available" not in sec
    assert "A & B" in sec and "**0.52**" in sec and "12%" in sec  # cells and formatting
    assert "α" in sec  # math as text


@requires_pandoc
@pytest.mark.parametrize("fmt,marker", [("tex", r"\begin{tabular}"), ("html", "<thead>"), ("rst", ".. table::"), ("org", "#+caption")])
def test_source_is_shown_for_text_formats(workspace, fmt, marker):
    sec = render(f"results_table.{fmt}")
    assert marker in sec and "~~~" in sec
    assert sec.index(marker) < sec.index("Rendered with pandoc")  # source first, then the rendered version


@requires_pandoc
@pytest.mark.parametrize("fmt", BINARY_FORMATS)
def test_binary_formats_are_rendered_only(workspace, fmt):
    sec = render(f"results_table.{fmt}")
    assert "~~~" not in sec  # no source listing of a zip file
    assert "PK" not in sec


@requires_pandoc
def test_extension_is_not_case_sensitive(workspace):
    assert "| Model" in render("old.HTM")


@requires_pandoc
def test_broken_file_is_reported_and_nothing_raises(workspace):
    sec = render("broken.docx")
    assert "could not be rendered" in sec


@requires_pandoc
def test_large_text_file_is_not_rendered(workspace):
    assert "larger than" in render("large.html")


@requires_pandoc
def test_large_binary_file_is_rendered(workspace):
    assert "| Model" in render("padded.docx")


@requires_pandoc
def test_pandoc_attribute_syntax_is_not_in_the_output(workspace):
    """cmarker does not read `::: div`, `[span]{...}`, `[link](u){...}` or `## Head {#id}`: they would show as text."""
    sec = render("styled.html").split("Rendered with pandoc")[1]
    assert "hi a [l](u)" in sec and "## Head\n" in sec
    assert ":::" not in sec and "{" not in sec


@pytest.mark.parametrize("fmt", ALL_FORMATS)
def test_without_pandoc_only_a_note_and_the_source(workspace, monkeypatch, fmt):
    monkeypatch.setattr(codecheck_module.shutil, "which", lambda name: None)
    sec = render(f"results_table.{fmt}")
    assert "pandoc" in sec and "not found" in sec
    assert ("~~~" in sec) == (fmt in SOURCE_FORMATS)
    assert "Rendered with pandoc" not in sec


def test_pandoc_is_called_safely(workspace, monkeypatch):
    """The reader is selected by the extension, the file is read by path and pandoc may not touch anything else."""
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="| a |\n|---|\n| 1 |\n", stderr="")

    monkeypatch.setattr(codecheck_module.shutil, "which", lambda name: "/usr/bin/pandoc")
    monkeypatch.setattr(codecheck_module.subprocess, "run", fake_run)
    Codecheck().manifest_files(extensions=(".docx", ".html", ".htm"))
    readers = {args[args.index("-f") + 1] for args, _ in calls}
    assert readers == {"docx", "html"}
    for args, kwargs in calls:
        assert args[0] == "pandoc" and "--sandbox" in args
        assert kwargs.get("shell") is None and kwargs["timeout"] == codecheck_module.PANDOC_TIMEOUT
        assert str(workspace / "outputs") in args[-1]  # path of the file, not its content


@requires_pandoc
@requires_typst
def test_all_formats_in_pdf(tmp_path):
    """Build a real certificate with every pandoc format in the manifest."""
    pdf = build_certificate(tmp_path, [DATA / f"results_table.{fmt}" for fmt in ALL_FORMATS])
    assert pdf.read_bytes().startswith(b"%PDF")
