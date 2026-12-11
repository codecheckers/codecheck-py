"""
Shared fixtures. All test images are converted from one tiny base image, `tests/data/base.png` (24x16 px).
"""
import base64
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

# the modules under test live in `.codecheck/` (the template directory)
sys.path.insert(0, str(Path(__file__).parent.parent / '.codecheck'))

DATA_DIR = Path(__file__).parent / 'data'
BASE_IMAGE = DATA_DIR / 'base.png'

# formats Typst can include (see IMAGE_EXTENSIONS in codecheck.py) and formats it cannot
SUPPORTED_IMAGES = ['base.png', 'photo.jpg', 'photo.jpeg', 'anim.gif', 'vector.svg', 'doc.pdf']
UNSUPPORTED_IMAGES = ['scan.tiff', 'web.webp', 'old.bmp', 'figure.eps']
RASTER_WITH_DIMENSIONS = ['base.png', 'photo.jpg', 'photo.jpeg', 'anim.gif']  # SVG and PDF have no pixel size


@pytest.fixture(scope='session')
def image_dir(tmp_path_factory):
    """Directory with the base PNG converted to JPEG, GIF, TIFF, WebP, BMP, EPS, a 2-page PDF and an SVG."""
    Image = pytest.importorskip('PIL.Image')
    out = tmp_path_factory.mktemp('images')

    base = Image.open(BASE_IMAGE)
    rgb = base.convert('RGB')
    (out / 'base.png').write_bytes(BASE_IMAGE.read_bytes())
    rgb.save(out / 'photo.jpg')
    rgb.save(out / 'photo.jpeg', format='JPEG')
    rgb.save(out / 'anim.gif')
    rgb.save(out / 'scan.tiff')
    rgb.save(out / 'web.webp')
    rgb.save(out / 'old.bmp')
    rgb.save(out / 'figure.eps')
    rgb.save(out / 'doc.pdf', save_all=True, append_images=[rgb.rotate(90, expand=True)])  # 2 pages

    encoded = base64.b64encode(BASE_IMAGE.read_bytes()).decode()
    (out / 'vector.svg').write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        f'width="{base.width}" height="{base.height}">'
        f'<image width="{base.width}" height="{base.height}" xlink:href="data:image/png;base64,{encoded}"/></svg>'
    )
    return out


def section(markdown, fname):
    """The part of the `manifest_files()` output that belongs to one file."""
    return markdown.split(f"### `{fname}`")[1].split("### `")[0]


requires_git = pytest.mark.skipif(shutil.which('git') is None, reason='git is not installed')
requires_pandoc = pytest.mark.skipif(shutil.which('pandoc') is None, reason='pandoc is not installed')
requires_typst = pytest.mark.skipif(shutil.which('typst') is None or shutil.which('jupyter') is None,
                                    reason='typst and jupyter are required')


def git_commit_all(repo, *paths):
    """`git init` in `repo` (no-op if it is a repository already) and commit `paths`; returns the commit SHA."""
    def run(*args):
        return subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@example.org', *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    run('init', '-q')
    run('add', *paths)
    run('commit', '-q', '-m', 'init')
    return run('rev-parse', 'HEAD')


def build_certificate(tmp_path, files):
    """Build a real certificate PDF with the given files (paths) as the manifest; returns the PDF path."""
    root = Path(__file__).parent.parent
    template = tmp_path / 'repo' / '.codecheck'
    (template / 'outputs').mkdir(parents=True)
    for name in ['codecheck.ipynb', 'codecheck.typ', 'codecheck_logo.svg', 'notebook_to_pdf.sh']:
        shutil.copy2(root / '.codecheck' / name, template / name)
    for src in (root / '.codecheck').glob('*.py'):
        shutil.copy2(src, template / src.name)
    for src in files:
        shutil.copy2(src, template / 'outputs' / Path(src).name)
    (template.parent / 'codecheck.yml').write_text(yaml.dump({
        'version': 'https://codecheck.org.uk/spec/config/2.0/',
        'certificate': '2025-001',
        'report': 'https://doi.org/10.5281/zenodo.1234567',
        'paper': {'title': 'A paper', 'authors': [{'name': 'Author', 'ORCID': '0000-0002-0024-5046'}],
                  'reference': 'https://doi.org/10.1234/paper'},
        'repository': 'https://github.com/example/repo',
        'check_time': '2025-01-02T10:00:00',
        'summary': 'Everything reproduced.',
        'codechecker': [{'name': 'Checker', 'ORCID': '0000-0001-8607-8025'}],
        'manifest': [{'file': Path(f).name, 'comment': f'file {Path(f).name}'} for f in files],
    }))
    result = subprocess.run(['sh', 'notebook_to_pdf.sh'], cwd=template, capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    return template / 'codecheck.pdf'
