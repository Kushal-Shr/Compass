"""The resume (step 4.4): read the LaTeX files in the `resume/` folder. Read-only.

`resume/main.tex` is the master resume (git-ignored). Tailored copies go in `resume/tailored/`
(4.5), which is skipped here.
"""

from __future__ import annotations

import re
from pathlib import Path

_SKIP_DIRS = {".git", "tailored"}


class ResumeError(Exception):
    pass


def resume_files(dest: str | Path) -> list[Path]:
    """Every file in the folder, relative to `dest`, sorted. Skips `.git` and `tailored/`."""
    root = Path(dest)
    return sorted(p.relative_to(root) for p in root.rglob("*")
                  if p.is_file() and not _SKIP_DIRS & set(p.relative_to(root).parts))


def _strip_comments(tex: str) -> str:
    return re.sub(r"(?<!\\)%.*", "", tex)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ResumeError(f"Couldn't read {path.name}: {exc.strerror or 'unreadable'}") from None


def main_file(dest: str | Path) -> Path:
    """The `.tex` file with `\\documentclass`, relative to `dest`. Prefers `main.tex`, then the
    one nearest the top, then the first by name."""
    root = Path(dest)
    found = [p for p in resume_files(root) if p.suffix == ".tex"
             and re.search(r"\\documentclass\b", _strip_comments(_read(root / p)))]
    if not found:
        raise ResumeError("No .tex file with \\documentclass in the resume folder.")
    return min(found, key=lambda p: (p.name != "main.tex", len(p.parts), str(p)))


_SECTION = re.compile(r"\\section\*?\s*(?:\[[^\]]*\])?\s*\{")
_INPUT = re.compile(r"\\(?:input|include)\s*\{([^}]+)\}")


def _braced(text: str, start: int) -> str:
    """Text up to the brace that closes the one just before `start`."""
    depth = 1
    for i in range(start, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[start:i]
    return text[start:]


def _plain(title: str) -> str:
    title = re.sub(r"\\(?:textbf|textit|emph|textsc|underline|MakeUppercase|uppercase)\b", "", title)
    title = re.sub(r"\\[A-Za-z]+\*?|[{}]", "", title).replace("\\&", "&").replace("~", " ")
    return " ".join(title.split())


def find_sections(tex: str) -> list[str]:
    """Section titles in order of appearance (`\\section{...}` and `\\section*{...}`)."""
    tex = _strip_comments(tex)
    titles = (_plain(_braced(tex, m.end())) for m in _SECTION.finditer(tex))
    return [t for t in titles if t]


def sections(dest: str | Path, main: Path | None = None) -> list[str]:
    """Section titles of the main file and the files it `\\input`s, in reading order."""
    root = Path(dest).resolve()
    seen: set[Path] = set()

    def walk(rel: Path) -> list[str]:
        path = (root / rel).resolve()
        if path in seen or root not in path.parents or not path.is_file():
            return []  # a loop, a path outside the folder, or a file that isn't there
        seen.add(path)
        tex = _read(path)
        out: list[str] = []
        pos = 0
        body = _strip_comments(tex)
        for m in _INPUT.finditer(body):
            out += find_sections(body[pos:m.start()])
            name = m.group(1).strip()
            out += walk(Path(name if name.endswith(".tex") else name + ".tex"))
            pos = m.end()
        return out + find_sections(body[pos:])

    return walk(main or main_file(root))
