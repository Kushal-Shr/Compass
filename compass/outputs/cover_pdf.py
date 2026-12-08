"""A cover letter (Markdown from `compass cover`) as a PDF (step 4.7), in the resume's own look.

The page uses the main resume's preamble and its contact block (the first `center` environment
after `\\begin{document}`), so the letter has the same fonts, name and links, then the date, who
it goes to, the greeting, the paragraphs and the sign-off. Margins are set to one inch. The letter text is escaped, so nothing in it can run a LaTeX command. The `.md` is
never changed. The PDF is written next to it.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from ..engine.resume_tex import escape
from .resume_pdf import PdfError, PdfResult, compile_pdf

_CONTACT = re.compile(r"\\begin\{center\}.*?\\end\{center\}", re.S)
_MARGINS = "\\usepackage[letterpaper,margin=1in]{geometry}\n"
_LAYOUT = "\\setlength{\\parindent}{0pt}\\setlength{\\parskip}{0.85em}\\raggedright\n"
_PUNCTUATION = {"\u2019": "'", "\u2018": "`", "\u201c": "``", "\u201d": "''", "\u2014": "---",
                "\u2013": "--", "\u2026": "\\ldots{}", "\u00a0": "~"}


def typeset(text: str) -> str:
    """One paragraph of plain text as LaTeX: escaped, with typographic quotes and dashes."""
    out = escape(text)
    for char, tex in _PUNCTUATION.items():
        out = out.replace(char, tex)
    return re.sub(r'"([^"]*)"', r"``\1''", out)


def _lines(block: str) -> list[str]:
    return [" ".join(line.split()) for line in block.splitlines()]


def _stacked(lines: list[str]) -> str:
    """Lines of one block, each ending the line before the next."""
    return "\\\\\n".join(typeset(line) for line in lines)


class Letter(NamedTuple):
    head: list[list[str]]   # blocks before the greeting: the date, who it goes to (lines each)
    greeting: str
    body: list[str]
    closing: list[str]      # sign-off lines


def split_letter(markdown: str) -> Letter:
    """A letter as `compass cover` writes it: [date, recipient,] greeting, paragraphs, sign-off,
    each separated by a blank line. The greeting is the block that starts with "Dear"."""
    blocks = [b.strip() for b in re.split(r"\n\s*\n", markdown.strip()) if b.strip()]
    start = next((i for i, b in enumerate(blocks) if re.match(r"dear\b", b, re.I)), None)
    if start is None or len(blocks) - start < 3:
        raise PdfError("This doesn't look like a letter: it needs a greeting that starts with "
                       "\"Dear\", paragraphs and a sign-off, each separated by a blank line.")
    return Letter([_lines(b) for b in blocks[:start]], blocks[start], blocks[start + 1:-1],
                  _lines(blocks[-1]))


def letter_tex(resume_tex: str, markdown: str) -> str:
    """The whole LaTeX document for the letter."""
    begin = resume_tex.find("\\begin{document}")
    if begin < 0:
        raise PdfError("The main resume has no \\begin{document}, so its look can't be reused.")
    contact = _CONTACT.search(re.sub(r"(?<!\\)%.*", "", resume_tex[begin:]))
    if not contact:
        raise PdfError("Couldn't find the contact block (a center environment) in the main "
                       "resume, so the letter would have no name or contact line.")
    letter = split_letter(markdown)
    return (resume_tex[:begin] + _MARGINS + "\\begin{document}\n" + _LAYOUT + contact[0]
            + "\n\\vspace{0.6em}\n\n"
            + "".join(_stacked(block) + "\n\n" for block in letter.head)
            + typeset(letter.greeting) + "\n\n"
            + "\n\n".join(typeset(p) for p in letter.body) + "\n\n"
            + _stacked(letter.closing) + "\n\\end{document}\n")


def compile_letter(letter: Path, resume_tex: str, run: Callable = subprocess.run,
                   which: Callable = shutil.which) -> PdfResult:
    """Write `<letter>.pdf` beside the Markdown file. Raises `PdfError` with a reason."""
    if letter.suffix != ".md" or not letter.is_file():
        raise PdfError(f"{letter} isn't a .md letter.")
    tex = letter_tex(resume_tex, letter.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / f"{letter.stem}.tex"
        source.write_text(tex, encoding="utf-8")
        return compile_pdf(source, run, which, dest=letter.with_suffix(".pdf"))
