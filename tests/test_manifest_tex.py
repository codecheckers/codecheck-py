"""
Tests for LaTeX (.tex) files in the manifest: source listing plus a table rendered with pandoc (issue #22)
"""
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

import codecheck as codecheck_module
from codecheck import Codecheck

from .conftest import requires_pandoc, section

EXAMPLE = Path(__file__).parent / "data" / "results_table.tex"
TABLE = EXAMPLE.read_text()

@pytest.fixture
def workspace(tmp_path, monkeypatch):
    codecheck_dir = tmp_path / 'codecheck'
    outputs = codecheck_dir / 'outputs'
    outputs.mkdir(parents=True)
    (outputs / 'table.tex').write_text(TABLE)
    (outputs / 'fence.tex').write_text("% ~~~ in a comment\n" + r"\newcommand{\n}{1}" + "\n")
    (outputs / 'long.tex').write_text("".join(f"% comment {i}\n" for i in range(500)))
    (outputs / 'empty.tex').write_text("")
    (tmp_path / 'codecheck.yml').write_text(yaml.dump({
        'repository': 'https://github.com/example/repo',
        'manifest': [{'file': f, 'comment': f'comment {f}'}
                     for f in ['table.tex', 'fence.tex', 'long.tex', 'empty.tex']],
    }))
    monkeypatch.chdir(codecheck_dir)
    return codecheck_dir


@requires_pandoc
def test_source_and_rendered_table(workspace):
    sec = section(Codecheck().manifest_files().data, 'table.tex')
    assert r"\begin{tabular}{lrr}" in sec  # source
    assert "| Model |" in sec and "**0.52**" in sec  # rendered pipe table, formatting applied
    assert "α" in sec  # math as text, not as $...$ that Typst would show literally
    assert "Lines |" not in sec  # file_info is off by default


@requires_pandoc
def test_line_count_with_file_info(workspace):
    assert "Lines | 12" in section(Codecheck().manifest_files(file_info=True).data, 'table.tex')


@requires_pandoc
def test_source_fence_cannot_be_closed_by_content(workspace):
    sec = section(Codecheck().manifest_files().data, 'fence.tex')
    assert "~~~ in a comment" in sec and "\\newcommand" in sec
    assert "~~~~\n" in sec


@requires_pandoc
def test_source_is_truncated(workspace):
    sec = section(Codecheck().manifest_files(max_lines=10).data, 'long.tex')
    assert "% comment 9" in sec and "% comment 10" not in sec
    assert "490 more lines omitted" in sec


def test_empty_file_does_not_raise(workspace):
    assert "### `empty.tex`" in Codecheck().manifest_files().data


@pytest.mark.parametrize('failure', ['returncode', 'timeout', 'oserror'])
def test_pandoc_failure_keeps_source_and_adds_note(workspace, monkeypatch, failure):
    monkeypatch.setattr(codecheck_module.shutil, 'which', lambda name: '/usr/bin/pandoc')

    def fake_run(*args, **kwargs):
        if failure == 'timeout':
            raise subprocess.TimeoutExpired('pandoc', 1)
        if failure == 'oserror':
            raise OSError("cannot execute")
        return subprocess.CompletedProcess(args, 1, stdout='', stderr='boom')

    monkeypatch.setattr(codecheck_module.subprocess, 'run', fake_run)
    sec = section(Codecheck().manifest_files().data, 'table.tex')
    assert r"\begin{tabular}{lrr}" in sec
    assert "could not be rendered" in sec


@requires_pandoc
def test_rendered_output_is_limited(workspace, monkeypatch):
    rows = "".join(f"{i} & {i} \\\\\n" for i in range(2000))
    (workspace / 'outputs' / 'big.tex').write_text("\\begin{tabular}{rr}\n" + rows + "\\end{tabular}\n")
    config = yaml.safe_load((workspace.parent / 'codecheck.yml').read_text())
    config['manifest'] = [{'file': 'big.tex'}]
    (workspace.parent / 'codecheck.yml').write_text(yaml.dump(config))
    sec = section(Codecheck().manifest_files().data, 'big.tex')
    assert sec.count("\n") < 400
    assert "more lines omitted" in sec
