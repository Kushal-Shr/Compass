"""A tailored resume as a PDF (step 4.6), compiled on this computer with tectonic.

`--untrusted` turns off shell escapes and other unsafe features. The compile runs in a temporary
folder, so only the finished PDF is written, next to its `.tex`. The `.tex` is never changed, and
a failed compile leaves it as it was.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

TIMEOUT_SECONDS = 180  # the first run can download LaTeX packages
INSTALL_HELP = "tectonic isn't installed. Install it with: brew install tectonic"


class PdfError(Exception):
    pass


class PdfResult(NamedTuple):
    pdf: Path
    pages: int  # 0 if the compiler didn't say


def _problems(output: str) -> str:
    """The lines of tectonic's output that say what went wrong."""
    lines = [line.strip()[:200] for line in output.splitlines()
             if re.match(r"\s*(error:|!|l\.\d+ )", line)]
    return "\n".join(lines[:8]) or output.strip()[-400:] or "tectonic gave no details."


def compile_pdf(tex: Path, run: Callable = subprocess.run, which: Callable = shutil.which,
                dest: Path | None = None) -> PdfResult:
    """Compile `tex` into a PDF beside it (or at `dest`). Raises `PdfError` with a reason."""
    if tex.suffix != ".tex" or not tex.is_file():
        raise PdfError(f"{tex} isn't a .tex file.")
    tectonic = which("tectonic")
    if not tectonic:
        raise PdfError(INSTALL_HELP)
    with tempfile.TemporaryDirectory() as work:
        try:
            done = run([tectonic, "--untrusted", "--keep-logs", "--outdir", work, str(tex)],
                       capture_output=True, text=True, timeout=TIMEOUT_SECONDS,
                       stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired:
            raise PdfError(f"tectonic took more than {TIMEOUT_SECONDS} s, so it was stopped.")
        except OSError as exc:
            raise PdfError(f"Couldn't start tectonic: {exc.strerror or exc}")
        made = Path(work) / f"{tex.stem}.pdf"
        if done.returncode != 0 or not made.is_file():
            raise PdfError("LaTeX couldn't compile it:\n" + _problems(
                (done.stderr or "") + (done.stdout or "")))
        log = Path(work) / f"{tex.stem}.log"
        # TeX wraps its log at 79 columns, even inside a file name
        found = re.search(r"Output written on .*? \((\d+) pages?",
                          log.read_text(errors="replace").replace("\n", "") if log.is_file()
                          else "")
        out = dest or tex.with_suffix(".pdf")
        shutil.copyfile(made, out)
    return PdfResult(out, int(found[1]) if found else 0)
