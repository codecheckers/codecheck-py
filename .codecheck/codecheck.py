"""
Helper module to prepare a CODECHECK report
https://codecheck.org.uk
"""
import filecmp
import hashlib
import itertools
import json
import os
import os.path as op
import pandas as pd
import re
import session_info2 as si
import shutil
import subprocess
import warnings
import yaml
from IPython.display import Markdown
from datetime import datetime
from pathlib import Path

import doi_metadata
from manifest import ManifestProcessor, existing_file, find_outputs_dir, manifest_file_paths, output_path
from register import certificate_candidates, fetch_register_issues, first_author_surname, markdown_row
from validation import CodecheckValidator, online_checks
from validation_config import TEMPLATE_DIRS, as_list


def name_orcid(entry):
    """Helper function for Name + ORCID"""
    if 'ORCID' in entry:
        return f"{entry['name']} (ORCID: {entry['ORCID']})"
    else:
        return entry['name']

def multiple_name_orcid(entries):
    """Helper function for multiple people to return their Name + ORCID"""
    entries = as_list(entries)
    return f"{', '.join([name_orcid(a) for a in entries])}"

def multiple_name(entries):
    """Helper function for multiple people to return their names"""
    entries = as_list(entries)
    return f"{', '.join([a['name'] for a in entries])}"

def url_link(url):
    """Helper function to create Markdown links for the full URL with the protocol in front."""
    return f"[{url}]({url})"

def short_link(url):
    """Helper function to create Markdown links for the short URL without the protocol in front."""
    return f"[{url.split('://')[1]}]({url})"

# File types of manifest files and how they are shown in `Codecheck.manifest_files()`
TABULAR_SEPARATORS = {".csv": ",", ".tsv": "\t"}
EXCEL_EXTENSIONS = (".xlsx", ".xlsm")
TEXT_EXTENSIONS = (".txt", ".log", ".rout", ".out", ".md", ".json")
# files converted to Markdown by pandoc (if it is installed): extension -> pandoc reader; the text formats are also
# shown as source, the binary ones (zip archives) only rendered
PANDOC_READERS = {".tex": "latex", ".html": "html", ".htm": "html", ".rst": "rst", ".org": "org",
                  ".docx": "docx", ".odt": "odt"}
PANDOC_BINARY = (".docx", ".odt")
SOURCE_EXTENSIONS = TEXT_EXTENSIONS + tuple(ext for ext in PANDOC_READERS if ext not in PANDOC_BINARY)  # shown as text
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf")  # supported natively by Typst
# number formats of the `describe()` table: index and `count` without, the 7 other statistics with decimals
DESCRIBE_FLOATFMT = (".0f", ".0f") + (".4f",) * 7
VECTOR_EXTENSIONS = (".svg", ".pdf")  # images without a pixel size
NO_PREVIEW_DEFAULT = "*No preview available for this file type.*"
NO_PREVIEW = {  # hints for figure types that Typst cannot include
    **{ext: "*No preview available: Typst cannot include EPS files, convert the figure to PDF or PNG.*"
       for ext in (".eps",)},
    **{ext: f"*No preview available: Typst cannot include {ext[1:].upper()} images, convert the figure to PNG or JPG.*"
       for ext in (".tif", ".tiff", ".webp", ".bmp")},
}
MAX_JSON_BYTES = 1024 * 1024  # larger JSON files are not parsed for pretty-printing
MAX_LINE_WIDTH = 200  # longer lines of text files are cut
MAX_PANDOC_BYTES = 256 * 1024  # larger text files are not converted
MAX_PANDOC_BINARY_BYTES = 10 * 1024 * 1024  # same for zip archives (.docx, .odt), which contain images
MAX_RENDERED_LINES = 100  # lines of the converted file
PANDOC_TIMEOUT = 30  # seconds
# Markdown that Typst's cmarker reads: pipe tables only, math as Unicode text instead of `$...$`, and none of pandoc's
# attribute syntax (`::: div`, `[span]{.x}`, `## Head {#id}`, ...), which would show up as text
PANDOC_WRITER = ("markdown-tex_math_dollars-simple_tables-multiline_tables-grid_tables+pipe_tables"
                 "-fenced_divs-native_divs-bracketed_spans-native_spans-link_attributes-header_attributes"
                 "-auto_identifiers-implicit_header_references-inline_code_attributes-raw_html-raw_attribute")

class Codecheck:
    """
    Object that generates automatic Markdown/LaTeX output for inclusion in a jupyter notebook,
    based on a `codecheck.yml` file.
    """

    def __init__(self, manifest_file=op.join("..", "codecheck.yml"),
                 validate=False, strict=False, check_orcid_online=None, *, online=None, check_register=None):
        """
        Create new `Codecheck` object with optional validation.

        Parameters
        ----------
        manifest_file : str, optional
            The path/name of the `codecheck.yml` file. Defaults to `../codecheck.yml`.
        validate : bool, optional
            Whether to run validation on initialization. Defaults to False.
            Set to True to validate configuration before processing.
        strict : bool, optional
            If True, raises error on validation failure (when validate=True).
            If False, only warnings are issued. Defaults to False.
        online : bool, str or iterable of str, optional
            The online checks of the validation (when validate=True), see `CodecheckValidator.validate_all()`.
        check_orcid_online, check_register : bool, optional
            Deprecated, use `online`.
        """
        self.manifest_file = manifest_file
        self.validator = CodecheckValidator(manifest_file)
        self.manifest_processor = None

        # Optionally validate on initialization
        checks = online_checks(online, check_register=check_register, check_orcid_online=check_orcid_online)
        if validate:
            passed, issues = self.validator.validate_all(
                check_manifest=False,  # Don't check files until explicitly requested
                online=checks,
                strict=strict
            )
            if not passed and strict:
                raise ValueError(
                    f"Validation failed for {manifest_file}:\n{self.validator.format_report(markdown=False)}"
                )

        with open(manifest_file) as f:
            self.conf = yaml.safe_load(f)

        # Reproduced files: `outputs/` in the working directory (the template directory, where the notebook runs and
        # Typst compiles), otherwise `.codecheck/outputs` or `codecheck/outputs` next to `codecheck.yml` (e.g. Binder)
        base_dir = Path(manifest_file).parent
        self.repo_dir = base_dir.resolve()  # where git runs and the manifest paths start
        outputs_dir = Path("outputs") if op.isdir("outputs") else find_outputs_dir(base_dir)
        self.outputs_dir = Path(op.abspath(outputs_dir))  # no resolve(): a symlinked outputs/ keeps its link path

        # Initialize manifest processor if manifest exists
        if self.conf and 'manifest' in self.conf:
            self.manifest_processor = ManifestProcessor(self.conf['manifest'], base_dir, self.outputs_dir)

    @property
    def outputs_link(self):
        """
        `outputs_dir` relative to the working directory, for links in the Markdown output: `outputs` when the notebook
        runs in the template directory (where Typst compiles the certificate).
        """
        try:
            return Path(op.relpath(self.outputs_dir)).as_posix()
        except ValueError:  # Windows: working directory on another drive
            return self.outputs_dir.as_posix()

    def _output_size(self, fname):
        """File size of a manifest file in `outputs_dir` as text, or `missing` (also for paths outside of it)."""
        path = output_path(self.outputs_dir, fname)
        return str(op.getsize(path)) if path and path.is_file() else "**missing**"

    def get_formatted_summary(self):
        """Remove additional whitespaces and newline characters from the summary."""
        return self.conf['summary'].strip().replace("\n", " ")

    def title(self):
        """
        Markdown title with the certificate number, the doi of the report, and the CODECHECK
        logo. The logo is expected to be stored as `codecheck_logo.png` in the current
        directory.
        """
        return Markdown(
            f"""# CODECHECK certificate {self.conf['certificate']}
## {url_link(self.conf['report'])}
[![CODECHECK logo](codecheck_logo.svg)](https://codecheck.org.uk)"""
        )

    def summary_table(self):
        """
        Markdown table with the general information (title, authors, etc.) from the `codecheck.yml`
        file.
        """
        summary_header = """
Item | Value
:--- | :----
"""
        summary_rows = [
            f"Title | *{self.conf['paper']['title']}*",
            f"Author(s) | {multiple_name_orcid(self.conf['paper']['authors'])}",
            f"Reference | {url_link(self.conf['paper']['reference'])}",
            f"Repository | {url_link(self.conf['repository'])}",
            f"Codechecker(s) | {multiple_name_orcid(self.conf['codechecker'])}",
            f"Date of check | {self._check_time(lambda t: t.date())}",
            f"Summary | {self.get_formatted_summary()}",
        ]
        return Markdown(summary_header + "\n".join(summary_rows))

    def files(self, remove_dirname=True):
        """
        Markdown table with the name, comment and file size of all files in the manifest.
        Only shows the file name without the directory by default.
        
        Parameters
        ----------
        remove_dirname: bool
            Whether to remove the directory names from the file names in the `file` column.
            Defaults to `True`.
        """
        # Note that the &nbsp; below are used to work around the fact that pandoc seems to
        # calculate the column width for the LaTeX output based on the length of the headers
        files_header = """
File | Comment | Size (b)
:--------------------- | :----------------------------------- | -------:
"""
        files_rows = [
            (
                "`"
                + (op.basename(entry["file"]) if remove_dirname else entry["file"])
                + "` | "
                + str(entry.get("comment") or "")
                + " | "
                + self._output_size(entry["file"])
            )
            for entry in self.conf["manifest"]
            if isinstance(entry, dict) and entry.get("file")
        ]
        return Markdown(files_header + "\n".join(files_rows))

    def _check_time(self, part):
        """`part` of the parsed `check_time`, or the value in italics if it is not a date (e.g. a placeholder)."""
        value = self.conf.get('check_time')
        try:
            return part(value if isinstance(value, datetime) else datetime.fromisoformat(value))
        except (TypeError, ValueError):
            return f"*{value}*"

    def summary(self):
        """
        Markdown rendering of the `summary` field in `codecheck.yml`.
        """
        return Markdown(self.get_formatted_summary())

    def citation(self):
        """
        Markdown citation for this CODECHECK.
        """
        return Markdown(
            f"{multiple_name(self.conf['codechecker'])} "
            f"({self._check_time(lambda t: t.year)}). "
            f"CODECHECK Certificate {self.conf['certificate']}. "
            f"CODECHECK Community on Zenodo. {url_link(self.conf['report'])}"
        )

    def about_codecheck(self):
        """
        Markdown boilerplate text about what a CODECHECK is.
        """
        return Markdown(
            """
This certificate confirms that the codechecker could independently reproduce the results of a computational analysis given the data and code from a third party. A CODECHECK does not check whether the original computation analysis is correct. However, as all materials required for the reproduction are freely availableby following the links in this document, the reader can then study for themselves the code and data."""
        )
    
    def session_info(self):
        """
        Markdown formatted session info
        """
        return Markdown(f"""```bash
{si.session_info(os=True, cpu=True, gpu=True, dependencies=True)}
```
"""
)

    @staticmethod
    def _file_info(path):
        """Size, modification time, SHA-256 checksum and number of lines of a file (read in chunks)."""
        sha256 = hashlib.sha256()
        lines = 0
        last = b""
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                sha256.update(chunk)
                lines += chunk.count(b"\n")
                last = chunk
        if last and not last.endswith(b"\n"):
            lines += 1  # last line without trailing newline
        stat = os.stat(path)
        return {
            "size": stat.st_size,
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            "sha256": sha256.hexdigest(),
            "lines": lines,
        }

    @staticmethod
    def _info_table(rows):
        """Markdown table with `Item | Value` rows."""
        return "Item | Value\n:--- | :----\n" + "\n".join(f"{k} | {v}" for k, v in rows) + "\n"

    @staticmethod
    def _info_rows(info):
        """Table rows for the output of `_file_info()`."""
        return [
            ("Size (b)", f"{info['size']:,}"),
            ("Modified", info["modified"]),
            ("SHA-256", f"`{info['sha256']}`"),
        ]

    @staticmethod
    def _fenced(text):
        """Fenced code block that cannot be closed by the text itself."""
        longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
        fence = "~" * max(3, longest + 1)
        return f"{fence}\n{text}\n{fence}\n"

    def _tabular(self, path, ext, info, max_rows, max_cols, describe, head, full_rows, **kwds):
        """
        Extra info rows and Markdown of a CSV/TSV/Excel file: the whole table if it has fewer than `full_rows` data
        rows, otherwise the first `head` rows and summary statistics of the first `max_rows` rows; at most `max_cols`
        columns.
        """
        rows = []
        # one row more than shown in full tells whether the table is complete; `nrows` in kwds takes precedence
        user_nrows = "nrows" in kwds
        nrows = kwds.pop("nrows", max(max_rows, full_rows, head))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", pd.errors.DtypeWarning)
            if ext in EXCEL_EXTENSIONS:
                with pd.ExcelFile(path) as workbook:
                    sheets = workbook.sheet_names
                    df = workbook.parse(nrows=nrows, **kwds)
                shown = ", ".join(f"`{name}`" for name in sheets[:10])
                rows.append(("Sheets", shown + (f", ... ({len(sheets)} in total)" if len(sheets) > 10 else "")))
                rows.append(("Columns (first sheet)", f"{df.shape[1]:,}"))
            else:
                read_kwds = {"nrows": nrows, **kwds}
                if "delimiter" not in read_kwds:  # `delimiter` is an alias of `sep` in pandas
                    read_kwds.setdefault("sep", TABULAR_SEPARATORS[ext])
                n_cols = None
                if "usecols" not in read_kwds:
                    # Only parse the first `max_cols` columns, wide files are otherwise very slow
                    n_cols = pd.read_csv(path, **{**read_kwds, "nrows": 1}).shape[1]
                    read_kwds["usecols"] = list(range(min(n_cols, max_cols)))
                df = pd.read_csv(path, **read_kwds)
                if info:
                    rows.append(("Lines", f"{info['lines']:,}"))
                rows.append(("Columns", f"{n_cols if n_cols is not None else df.shape[1]:,}"))
        df = df.iloc[:, :max_cols]

        if (nrows is None or len(df) < nrows) and len(df) < full_rows:  # the whole table is read and short
            return rows, f"""**Complete table** (up to {max_cols} columns):

{df.to_markdown(index=False)}
"""
        body = ""
        if head:
            body += f"""**First {min(head, len(df))} rows** (up to {max_cols} columns):

{df.head(head).to_markdown(index=False)}

"""
        stats = df if user_nrows else df.head(max_rows)
        if describe and len(df.columns) > 0:
            body += f"""**Column summary statistics** (first {len(stats)} rows, up to {max_cols} columns):

{stats.describe().transpose().to_markdown(floatfmt=DESCRIBE_FLOATFMT)}
"""
        return rows, body

    @staticmethod
    def _json_lines(path, info):
        """Pretty-printed lines of a JSON file, or `None` if it is too large or invalid (then shown as plain text)."""
        if info["size"] > MAX_JSON_BYTES:
            return None
        try:
            with open(path, encoding="utf-8") as f:
                return json.dumps(json.load(f), indent=2, ensure_ascii=False).splitlines()
        except ValueError:
            return None

    def _text(self, path, ext, info, max_lines):
        """Extra info rows and Markdown (first `max_lines` lines) of a text or JSON file."""
        lines = self._json_lines(path, info) if ext == ".json" else None
        if lines is not None:
            total = len(lines)
        else:
            total = info["lines"]
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = [line.rstrip("\r\n") for line in itertools.islice(f, max_lines)]
        lines = [line if len(line) <= MAX_LINE_WIDTH else line[:MAX_LINE_WIDTH] + " [...]" for line in lines[:max_lines]]
        body = self._fenced("\n".join(lines))
        if total > max_lines:
            body += f"\n*... {total - max_lines:,} more lines omitted*\n"
        return [("Lines", f"{total:,}")], body

    @staticmethod
    def _pandoc_render(path, ext):
        """Markdown of a file converted by pandoc (tables, text), or a note why that was not possible."""
        if shutil.which("pandoc") is None:
            return "*Not rendered: `pandoc` not found, install it to see tables as tables.*\n"
        limit = MAX_PANDOC_BINARY_BYTES if ext in PANDOC_BINARY else MAX_PANDOC_BYTES
        if path.stat().st_size > limit:
            return f"*Not rendered: the file is larger than {limit // 1024:,} kB.*\n"
        try:
            # the file is read by pandoc (binary formats), `--sandbox` forbids everything but reading the input
            result = subprocess.run(["pandoc", "--sandbox", "-f", PANDOC_READERS[ext], "-t", PANDOC_WRITER, "--wrap=none", str(path)],
                                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=PANDOC_TIMEOUT)
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is None or result.returncode != 0:
            return "*The file could not be rendered with `pandoc`.*\n"
        lines = result.stdout.strip().splitlines()
        if not lines:
            return "*Nothing to render.*\n"
        text = "**Rendered with pandoc:**\n\n" + "\n".join(lines[:MAX_RENDERED_LINES]) + "\n"
        if len(lines) > MAX_RENDERED_LINES:
            text += f"\n*... {len(lines) - MAX_RENDERED_LINES:,} more lines omitted*\n"
        return text

    def _image(self, fname, comment, path, ext):
        """Extra info rows and Markdown of an image (embedded by Typst, so only formats supported by Typst)."""
        rows = []
        if ext not in VECTOR_EXTENSIONS:
            try:
                from PIL import Image
                with Image.open(path) as img:
                    rows.append(("Dimensions", f"{img.width} x {img.height} px"))
            except (ImportError, OSError):  # Pillow is optional, the dimensions are not essential
                pass
        if ext == ".pdf":
            rows.append(("Preview", "first page"))
        alt = re.sub(r"[\[\]\n]", " ", comment or fname)
        return rows, f"![{alt}](<{self.outputs_link}/{fname}>)\n"

    @staticmethod
    def _entry_heading(fname, comment):
        """Heading of a manifest entry with the comment from the manifest."""
        return f"### `{fname}`\n" + (f"Comment: *{comment}*" if comment else " ")

    def _render_manifest_entry(self, entry, max_rows, max_cols, max_lines, describe, head, full_rows, file_info,
                               **kwds):
        """Markdown section for one manifest entry; problems are reported in the section, they never raise."""
        fname = str(entry["file"])
        comment = str(entry["comment"]) if entry.get("comment") else None
        path = output_path(self.outputs_dir, fname)
        ext = op.splitext(fname)[1].lower()
        section = self._entry_heading(fname, comment) + "\n\n"
        if path is None:
            return section + f"> **Not shown:** the path is not inside the `{self.outputs_link}/` directory.\n"
        if not path.is_file():
            return section + f"> **File missing:** `{self.outputs_link}/{fname}` does not exist.\n"
        try:
            # read the file once for size, checksum and line count; text files need the size and line count anyway
            info = self._file_info(path) if file_info or ext in SOURCE_EXTENSIONS else None
            if ext in TABULAR_SEPARATORS or ext in EXCEL_EXTENSIONS:
                rows, body = self._tabular(path, ext, info, max_rows, max_cols, describe, head, full_rows, **kwds)
            elif ext in SOURCE_EXTENSIONS:
                rows, body = self._text(path, ext, info, max_lines)
                if ext in PANDOC_READERS:
                    body += "\n" + self._pandoc_render(path, ext)
            elif ext in PANDOC_BINARY:
                rows, body = [], self._pandoc_render(path, ext)
            elif ext in IMAGE_EXTENSIONS:
                rows, body = self._image(fname, comment, path, ext)
            else:
                rows, body = [], NO_PREVIEW.get(ext, NO_PREVIEW_DEFAULT) + "\n"
            table = self._info_table(self._info_rows(info) + rows) + "\n" if file_info else ""
            return section + table + body
        except Exception as e:  # one broken file must not break the whole certificate
            message = re.sub(r"\s+", " ", f"{type(e).__name__}: {e}")[:300]
            return section + f"> **Could not display this file:** {message}\n"

    def manifest_files(self, max_rows=15, max_cols=50, max_lines=50, describe=True, head=10, full_rows=20,
                       extensions=None, file_info=False, **kwds):
        """
        Markdown section for every file in the manifest, shown according to the file type. Each section starts with
        the comment from the manifest and, with `file_info=True`, a table with file size, modification time, SHA-256
        checksum and the information listed below (number of lines, columns, image dimensions, ...).

        - `.csv`, `.tsv`, `.xlsx`: the whole table if it has fewer than `full_rows` data rows, otherwise the first
          `head` rows and summary statistics
        - `.txt`, `.log`, `.out`, `.Rout`, `.md`, `.json`: the first lines (JSON is pretty-printed)
        - `.tex`, `.html`/`.htm`, `.rst`, `.org`: the first lines of the source, followed by the file converted by `pandoc`
          (tables as tables), if `pandoc` is installed; `.docx`, `.odt`: only the converted file
        - `.png`, `.jpg`, `.gif`, `.svg`, `.pdf`: the image (first page for PDFs)
        - anything else: a note that there is no preview

        Missing or broken files are reported in the section instead of raising an error. The size of the output does
        not depend on the size of the files.

        Parameters
        ----------
        max_rows: int
            Number of rows of a table that are summarised by the statistics. Defaults to `15`.
        max_cols: int
            Limit of table columns to display. Defaults to `50`.
        max_lines: int
            Limit of lines to display of text and JSON files. Defaults to `50`.
        describe: bool
            Whether to show summary statistics of tables that are not shown completely. Defaults to `True`.
        head: int
            Number of first rows to show of tables that are not shown completely. Defaults to `10`.
        full_rows: int
            Tables with fewer data rows are shown completely, without statistics. Defaults to `20`.
        extensions: sequence, optional
            Only show files with these extensions (in lower case, e.g. `('.csv',)`). Defaults to all files.
        file_info: bool
            Whether to show the table with the file information (size, modification time, checksum, ...) of every
            file. Defaults to `False` (not shown).
        **kwds
            Additional arguments (e.g. index_col=False) that will be handed over to Panda's `read_csv`/`read_excel`
            function. Arguments given here (e.g. `nrows`, `usecols`) take precedence over the row and column limits.
            They have to be valid for all table types in the manifest, use `extensions` to handle e.g. CSV and Excel
            files with different arguments.
        """
        sections = [
            self._render_manifest_entry(entry, max_rows, max_cols, max_lines, describe, head, full_rows, file_info,
                                        **kwds)
            for entry in self.conf["manifest"]
            # malformed entries are reported by the validation, they are skipped here
            if isinstance(entry, dict) and entry.get("file")
            and (extensions is None or op.splitext(str(entry["file"]))[1].lower() in extensions)
        ]
        return Markdown("\n\n".join(sections))

    def csv_files(self, max_rows=15, max_cols=50, describe=True, head=10, full_rows=20, file_info=False, **kwds):
        """Like `manifest_files()`, but only for the `.csv` files in the manifest (see there for the arguments)."""
        return self.manifest_files(max_rows=max_rows, max_cols=max_cols, describe=describe, head=head,
                                   full_rows=full_rows, extensions=(".csv",), file_info=file_info, **kwds)

    def _git(self, *args):
        """Run git in the directory of `codecheck.yml`; raises OSError or TimeoutExpired if git is not available."""
        return subprocess.run(["git", "-C", str(self.repo_dir), *args], capture_output=True, text=True, timeout=10)

    def _git_unchanged(self, files):
        """
        The `files` (paths relative to the directory of `codecheck.yml`) that are tracked by git and have no changes
        compared to the last commit, and the short commit SHA. Empty if git or the repository are not available.
        """
        try:
            commit = self._git("rev-parse", "--short", "HEAD")
            tracked = self._git("--literal-pathspecs", "ls-files", "-z", "--", *files)
            changed = self._git("--literal-pathspecs", "diff", "-z", "--name-only", "--relative", "HEAD", "--", *files)
        except (OSError, subprocess.TimeoutExpired):
            commit = None
        if commit is None or any(r.returncode != 0 for r in (commit, tracked, changed)):
            return set(), None
        unchanged = set(tracked.stdout.split('\0')) - set(changed.stdout.split('\0'))  # -z: no quoting of names
        return {f for f in files if Path(op.normpath(f)).as_posix() in unchanged}, commit.stdout.strip()

    def git_info(self):
        """
        Markdown sentence with the git commit that this check is based on (the repository that contains
        `codecheck.yml`). Reports if the information is not available (e.g. no git repository).
        """
        try:
            commit = self._git("rev-parse", "HEAD")
            # the codechecker's own files (template, certificate config) are changed by definition, ignore them
            ignore = [f":(exclude){name}" for name in (*TEMPLATE_DIRS, "codecheck.yml")]
            status = self._git("status", "--porcelain", "--untracked-files=no", "--", ".", *ignore)
            dirty = commit.returncode == 0 and bool(status.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            commit = None
        if commit is None or commit.returncode != 0:
            return Markdown("*Git commit information is not available (not a git repository, or git is not installed).*")
        text = f"This check is based on the commit `{commit.stdout.strip()}`"
        if dirty:
            text += " (the working tree had uncommitted changes to tracked files outside of the CODECHECK files)"
        return Markdown(text + ".")

    def latex_figures(self, extensions=(".pdf", ".eps")):
        """
        LaTeX output (therefore only useful for the LaTeX/PDF version of the notebook) of all the figures in the
        manifest.
        
        Parameters
        ----------
        extensions : sequence
            A list/tuple of extensions (in lower case) that should be handled by this function.
            Defaults to `('.pdf', '.eps')`.
        """
        full_text = []
        # Figures (only PDF versions)
        for entry in self.conf["manifest"]:
            if not (isinstance(entry, dict) and entry.get("file")):
                continue
            fname = str(entry["file"])
            if not op.splitext(fname)[1].lower() in extensions:
                continue
            comment = str(entry.get("comment") or "")
            heading = self._entry_heading(fname, comment)
            full_text.extend(
                [
                    f"{heading}![Comment: {comment}](<{self.outputs_link}/{fname}>)",
                    "",
                ]
            )
        return Markdown("\n".join(full_text))

    def validate(self, check_manifest=True, check_register=None, strict=False, check_orcid_online=None, *,
                 online=None):
        """
        Run validation checks on the codecheck.yml file.

        Parameters
        ----------
        check_manifest : bool, optional
            Whether to check if manifest files exist in outputs/. Defaults to True.
        strict : bool, optional
            If True, warnings are treated as failures. Defaults to False.
        online : bool, str or iterable of str, optional
            The checks that use the network, see `CodecheckValidator.validate_all()`; e.g. True for all, False for none.
        check_register, check_orcid_online : bool, optional
            Deprecated, use `online`.

        Returns
        -------
        tuple
            (passed: bool, issues: List[ValidationIssue])
        """
        return self.validator.validate_all(
            check_manifest=check_manifest,
            strict=strict,
            online=online_checks(online, check_register=check_register, check_orcid_online=check_orcid_online)
        )

    def _paper_doi(self):
        """DOI from `paper.reference` in `codecheck.yml` (None if missing or a placeholder)."""
        paper = self.conf.get("paper") if isinstance(self.conf.get("paper"), dict) else {}
        reference = paper.get("reference")
        return None if self.validator.is_placeholder(reference) else doi_metadata.doi_from(reference)

    def fetch_paper_metadata(self, doi=None, mailto=None, timeout=10):
        """
        Metadata of the checked paper from Crossref and OpenAlex: dict with `title`, `authors` (list of `name` and
        `ORCID` if known), `reference` (DOI URL), `date` (publication date) and `source`.

        `doi` defaults to the DOI in `paper.reference`. `mailto` (or the `CODECHECK_MAILTO` environment variable) is
        sent to the polite pools of the APIs. Raises `ValueError` without DOI, `doi_metadata.DoiNotFound` for unknown
        DOIs and `requests.exceptions.RequestException` on network errors.
        """
        doi = doi or self._paper_doi()
        if not doi:
            raise ValueError("No DOI: pass doi=... or set paper.reference in codecheck.yml to the DOI of the paper")
        return doi_metadata.fetch_paper_metadata(doi, mailto=mailto, timeout=timeout)

    def update_config_from_doi(self, doi=None, apply=False, overwrite=False, mailto=None, timeout=10):
        """
        Fill `paper.title`, `paper.authors` and `paper.reference` in `codecheck.yml` from the DOI of the paper (see
        `fetch_paper_metadata()`). Only missing values and placeholders (FIXME, TODO, example, invalid ORCIDs) are
        replaced, all values with `overwrite=True`.

        A dry run by default: returns a Markdown table of the changes. `apply=True` writes them to `codecheck.yml`,
        keeping comments and formatting (needs `ruamel.yaml`). Problems (no DOI, offline, unknown DOI) are reported in
        the output.
        """
        try:
            metadata = self.fetch_paper_metadata(doi, mailto=mailto, timeout=timeout)
        except Exception as e:  # no DOI, network, unknown DOI: never stop the notebook
            return Markdown(f"*Could not get the metadata of the paper: {type(e).__name__}: {e}*")

        source = f"{metadata['source']} ({metadata['reference']}, published {metadata['date'] or 'unknown'})"
        plan = doi_metadata.plan_paper_updates(self.conf, metadata, overwrite)
        if not plan:
            return Markdown(f"`codecheck.yml` already matches the metadata from {source}.")
        updates = {key: new for key, _, new, replace in plan if replace}
        rows = [f"paper.{key} | {self._cell(current)} | {self._cell(new)} | "
                f"{'update' if replace else 'kept (overwrite=True to replace)'}" for key, current, new, replace in plan]
        table = f"""Metadata from {source}:

Field | In codecheck.yml | From the DOI | Action
:--- | :--- | :--- | :---
""" + "\n".join(rows)

        if not updates:
            note = ""
        elif not apply:
            note = "*Dry run: call with `apply=True` to write the updates to `codecheck.yml`.*"
        else:
            try:
                self.conf = doi_metadata.write_paper_fields(self.manifest_file, updates)
                note = f"*Updated `{self.manifest_file}`.*"
            except ImportError:
                note = ("*Not written: `ruamel.yaml` is needed to keep the comments in `codecheck.yml` "
                        "(`pip install ruamel.yaml`).*")
            except Exception as e:  # e.g. read-only file, YAML that ruamel cannot read: the file is unchanged
                note = f"*Not written: {type(e).__name__}: {e}*"
        return Markdown(f"{table}\n\n{note}" if note else table)

    @staticmethod
    def _cell(value):
        """Table cell for a value of `codecheck.yml` (authors as names with ORCID, `|` escaped)."""
        if not value:
            return "*missing*"
        people = as_list(value)  # a single author may be a mapping
        authors = isinstance(people, list) and all(isinstance(a, dict) and "name" in a for a in people)
        text = multiple_name_orcid(people) if authors else str(value)
        return " ".join(text.split()).replace("|", "\\|")

    def find_certificate_id(self, name=None, timeout=10):
        """
        Markdown list of the CODECHECK register issues that may belong to this check, with their certificate IDs:
        open and closed issues with `name` in the title (default: surname of the first author of the paper). For
        looking up the certificate ID; `codecheck.yml` is never changed. Network problems are reported in the output.
        A `GITHUB_TOKEN` or `GITHUB_PAT` environment variable raises the GitHub API rate limit.
        """
        name = name or first_author_surname(self.conf)
        if not name:
            return Markdown("*No name to search for: add the authors of the paper to `codecheck.yml`.*")
        try:
            candidates = certificate_candidates(fetch_register_issues(timeout=timeout), name)
        except Exception as e:  # network, rate limit, unexpected response: never stop the notebook
            return Markdown(f"*Could not read the CODECHECK register issues: {e}*")
        if not candidates:
            return Markdown(f"*No issue in the CODECHECK register has `{name}` in the title.*")
        rows = [markdown_row(c) for c in candidates]
        return Markdown(f"""Register issues with `{name}` in the title:

Certificate | Issue | State | Assignees
:--- | :--- | :--- | :---
""" + "\n".join(rows))

    def validation_report(self, markdown=True):
        """
        Display validation report.

        Parameters
        ----------
        markdown : bool, optional
            If True, return Markdown formatted report. Otherwise plain text.
            Defaults to True.

        Returns
        -------
        Markdown or str
            Formatted validation report
        """
        report = self.validator.format_report(markdown=markdown)
        if markdown:
            return Markdown(report)
        else:
            return report

    def validate_manifest_files(self):
        """
        Validate that all manifest files exist in outputs/ directory.

        Returns
        -------
        tuple
            (all_exist: bool, missing_files: List[str])
        """
        if not self.manifest_processor:
            return False, []
        return self.manifest_processor.validate_output_files_exist()

    def manifest_summary(self):
        """
        Get summary statistics about the manifest.

        Returns
        -------
        Markdown
            Formatted manifest summary with file counts, sizes, and types
        """
        if not self.manifest_processor:
            return Markdown("*No manifest found*")

        summary = self.manifest_processor.get_manifest_summary()

        markdown = f"""### Manifest Summary

- **Total files**: {summary['total_files']}
- **Total size**: {summary['total_size']:,} bytes ({summary['total_size_mb']} MB)
- **Files with comments**: {summary['has_comments']}

**File types:**
"""
        for ext, count in sorted(summary['file_types'].items()):
            ext_display = ext if ext else "(no extension)"
            markdown += f"- `{ext_display}`: {count} file(s)\n"

        return Markdown(markdown)

    def copy_manifest_files(self, source_dir=None, keep_full_path=True,
                          overwrite=True, dry_run=False, update=False):
        """
        Copy manifest files from source to outputs directory.

        Parameters
        ----------
        source_dir : str or Path, optional
            Source directory containing files. Defaults to parent of config file.
        keep_full_path : bool, optional
            If True, maintain directory structure. If False, flatten. Defaults to True.
        overwrite : bool, optional
            If True, overwrite existing files. Defaults to True.
        dry_run : bool, optional
            If True, don't actually copy files. Defaults to False.
        update : bool, optional
            If True, replace a file in outputs/ only if the source is newer. Defaults to False.

        Returns
        -------
        Markdown
            Report of the copied files and of the files in outputs/ that are tracked by git and unchanged since the
            last commit (were they reproduced?)
        """
        if not self.manifest_processor:
            return Markdown("*No manifest found*")

        if source_dir is None:
            source_dir = self.repo_dir

        copied = self.manifest_processor.copy_manifest_files(
            source_dir=source_dir,
            keep_full_path=keep_full_path,
            overwrite=overwrite,
            dry_run=dry_run,
            update=update
        )
        lines = [f"- `{e['file']}` ({e['size'] / 1024:.1f} KB)" for e in copied]
        parts = [f"Copied {len(copied)} file(s) to the outputs directory." if copied else "*No files copied*",
                 "\n".join(lines)]

        # the copies in outputs/ that equal the committed originals (also those copied in earlier runs)
        if keep_full_path and not dry_run and Path(source_dir).resolve() == self.repo_dir:
            same = [str(f) for f in manifest_file_paths(self.conf['manifest'])
                    if (src := existing_file(source_dir, f)) and (dst := existing_file(self.outputs_dir, f))
                    and filecmp.cmp(src, dst, shallow=False)]
            unchanged, commit = self._git_unchanged(same) if same else (set(), None)
            if unchanged:
                parts.append(f"**Unchanged since commit `{commit}`**, were they reproduced? "
                             + ", ".join(f"`{f}`" for f in same if f in unchanged))
        return Markdown("\n\n".join(p for p in parts if p))
