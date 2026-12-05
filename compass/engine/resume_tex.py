r"""The resume's LaTeX (step 4.5): find what may be tailored, check rewordings, write edits. Pure.

Reads the sb2nov template's commands: `\resumeSubheading`, `\resumeProjectHeading`, `\resumeItem`,
and `\textbf{Label}{: a, b, c.}` lines in a Skills section. Everything it returns lies after
`\begin{document}` in a section, so the preamble and the contact block can't be edited or sent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple


class Bullet(NamedTuple):
    id: str
    start: int       # of `\resumeItem`
    end: int         # just past its closing brace
    inner: str       # the LaTeX between the braces

    @property
    def text(self) -> str:
        return plain(self.inner)

    @property
    def rewordable(self) -> bool:
        """Rewording writes plain text, so a bullet with formatting or a link stays as it is."""
        return not re.search(r"\\(?![%&$#_])", self.inner)


class Entry(NamedTuple):
    id: str
    section: str
    kind: str            # the heading command
    heading: str         # its arguments as plain text
    start: int           # start of the heading's line
    end: int             # start of the next heading, section or list end
    bullets: list[Bullet]

    @property
    def is_project(self) -> bool:
        return self.kind == "resumeProjectHeading" and "project" in self.section.lower()


class SkillLine(NamedTuple):
    id: str
    label: str
    start: int           # of the list inside `{: ... }`
    end: int
    items: list[str]     # LaTeX, in order
    period: bool

    @property
    def names(self) -> list[str]:
        return [plain(item) for item in self.items]


class Resume(NamedTuple):
    tex: str
    entries: list[Entry]
    skills: list[SkillLine]

    @property
    def bullets(self) -> dict[str, tuple[Entry, Bullet]]:
        return {b.id: (e, b) for e in self.entries for b in e.bullets}


# --- LaTeX and plain text ------------------------------------------------------------------------

def plain(tex: str) -> str:
    """Readable text: links keep their label, formatting commands keep their content."""
    tex = re.sub(r"(?<!\\)%.*", "", tex)
    tex = re.sub(r"\\href\s*\{(?:[^{}]|\{[^{}]*\})*\}", "", tex)  # drop the address
    tex = tex.replace("$|$", "|").replace("\\\\", " ")
    tex = re.sub(r"\\([%&$#_{}])", lambda m: "\x00" + str(ord(m[1])) + "\x00", tex)
    tex = re.sub(r"\\[A-Za-z]+\*?(?:\[[^\]]*\])?", " ", tex)
    tex = tex.replace("{", "").replace("}", "").replace("~", " ").replace("$", "").replace("--", "-")
    tex = re.sub("\x00(\\d+)\x00", lambda m: chr(int(m[1])), tex)
    return " ".join(tex.split())


_ESCAPES = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "%": r"\%", "&": r"\&",
            "$": r"\$", "#": r"\#", "_": r"\_", "^": r"\textasciicircum{}",
            "~": r"\textasciitilde{}", "<": r"\textless{}", ">": r"\textgreater{}", "|": "$|$"}


def escape(text: str) -> str:
    """Plain text as LaTeX that can't run a command."""
    return "".join(_ESCAPES.get(c, c) for c in " ".join(text.split()))


# --- reading -------------------------------------------------------------------------------------

_COMMAND = re.compile(r"\\(section\*?|resumeSubheading|resumeSubSubheading|resumeProjectHeading"
                      r"|resumeItem|resumeSubHeadingListEnd|end\{document\})(?![A-Za-z])")
_ARGS = {"resumeSubheading": 4, "resumeSubSubheading": 2, "resumeProjectHeading": 2,
         "resumeItem": 1, "section": 1, "section*": 1}


def _mask(tex: str) -> str:
    """Comments blanked out, with every position kept."""
    return re.sub(r"(?<!\\)%.*", lambda m: " " * len(m[0]), tex)


def _group(text: str, pos: int) -> tuple[int, int] | None:
    """The inside of the `{...}` that starts at or after whitespace from `pos`."""
    while pos < len(text) and text[pos].isspace():
        pos += 1
    if pos >= len(text) or text[pos] != "{":
        return None
    depth, i = 0, pos
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return pos + 1, i
        i += 1
    return None


def _groups(text: str, pos: int, count: int) -> list[tuple[int, int]]:
    found = []
    for _ in range(count):
        span = _group(text, pos)
        if span is None:
            break
        found.append(span)
        pos = span[1] + 1
    return found


def _line_start(text: str, pos: int) -> int:
    start = text.rfind("\n", 0, pos) + 1
    return start if not text[start:pos].strip() else pos


def _split_items(text: str) -> list[str]:
    items, depth, last = [], 0, 0
    for i, c in enumerate(text):
        depth += {"(": 1, "{": 1, ")": -1, "}": -1}.get(c, 0)
        if c == "," and depth == 0:
            items.append(text[last:i])
            last = i + 1
    items.append(text[last:])
    return [i.strip() for i in items if i.strip()]


def parse(tex: str) -> Resume:
    masked = _mask(tex)
    begin = masked.find("\\begin{document}")
    entries: list[Entry] = []
    sections: list[tuple[int, str]] = []
    current: Entry | None = None
    bullets = 0
    for m in _COMMAND.finditer(masked, max(begin, 0)):
        name = m[1]
        spans = _groups(masked, m.end(), _ARGS.get(name, 0))
        if name == "resumeItem":
            if current is not None and spans:
                a, b = spans[0]
                bullets += 1
                current.bullets.append(Bullet(f"b{bullets}", m.start(), b + 1, tex[a:b]))
            continue
        if current is not None:
            entries.append(current._replace(end=_line_start(masked, m.start())))
            current = None
        if name.startswith("section"):
            if spans:
                sections.append((spans[0][1], plain(tex[spans[0][0]:spans[0][1]])))
        elif name in _ARGS and sections:
            heading = " | ".join(p for p in (plain(tex[a:b]) for a, b in spans) if p)
            current = Entry(f"e{len(entries) + 1}", sections[-1][1], name, heading,
                            _line_start(masked, m.start()), len(tex), [])
    if current is not None:
        entries.append(current)

    skills: list[SkillLine] = []
    for i, (pos, title) in enumerate(sections):
        if "skill" not in title.lower():
            continue
        stop = masked.find("\\section", pos)
        stop = len(masked) if stop < 0 else stop
        for m in re.finditer(r"\\textbf(?![A-Za-z])", masked[:stop]):
            if m.start() < pos:
                continue
            groups = _groups(masked, m.end(), 2)
            if len(groups) != 2 or not masked[groups[1][0]:groups[1][1]].lstrip().startswith(":"):
                continue
            a, b = groups[1]
            a = masked.index(":", a, b) + 1
            while a < b and masked[a].isspace():
                a += 1
            while b > a and masked[b - 1].isspace():
                b -= 1
            body = tex[a:b]
            period = body.endswith(".")
            items = _split_items(body[:-1] if period else body)
            if items:
                label = plain(tex[groups[0][0]:groups[0][1]])
                skills.append(SkillLine(f"s{len(skills) + 1}", label, a, b, items, period))
    return Resume(tex, entries, skills)


# --- the truthfulness check ----------------------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*[%+x]?")
_WORD = re.compile(r"[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*[+#%]*")
# Words a rewording may add. None of them claims anything.
_CONNECTORS = frozenset("a an the and or of to for in on with via by from into across as that which "
                        "while where through using at its it this these both each per then".split())
MAX_BULLET = 300


def _stem(word: str) -> str:
    word = word.lower().rstrip("%+") if word[:1].isdigit() else word.lower()
    for suffix in ("ing", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 4:
            word = word[:-len(suffix)]
            break
    return word[:-1] if word.endswith("e") and len(word) > 4 else word


def _is_name(word: str, first: bool, vocabulary: set[str]) -> bool:
    """A technology, employer, date or other proper term that a rewording must keep."""
    return (any(c.isdigit() or c in "+#." for c in word) or any(c.isupper() for c in word[1:])
            or (word[0].isupper() and not first) or _stem(word) in vocabulary)


def vocabulary_of(terms: Iterable[str]) -> set[str]:
    return {_stem(w) for term in terms for w in _WORD.findall(term)}


def check_rewording(old: str, new: str, context: str = "",
                    vocabulary: set[str] | None = None) -> str | None:
    """Why `new` (plain text) can't replace `old`, or None if it can.

    A rewording may reorder, shorten and reconnect. It may use only words of the bullet and of
    its own entry heading (`context`), plus connecting words, so it can't add a technology,
    number or claim. It must keep every number in order, every name, and the opening verb.
    """
    vocabulary = vocabulary or set()
    new = " ".join(new.split())
    if not new:
        return "is empty"
    if len(new) > min(MAX_BULLET, int(len(old) * 1.2) + 20):
        return "is much longer than the original"
    if _NUMBER.findall(old) != _NUMBER.findall(new):
        return "changes, adds, drops or reorders a number"
    old_words, new_words = _WORD.findall(old), _WORD.findall(new)
    allowed = {_stem(w) for w in old_words + _WORD.findall(context)} | _CONNECTORS
    added = [w for w in new_words if _stem(w) not in allowed and w.lower() not in _CONNECTORS]
    if added:
        return "adds " + ", ".join(f'"{w}"' for w in dict.fromkeys(added))
    kept = {_stem(w) for w in new_words}
    lost = [w for i, w in enumerate(old_words)
            if (i == 0 or _is_name(w, i == 0, vocabulary)) and _stem(w) not in kept]
    if lost:
        return "drops " + ", ".join(f'"{w}"' for w in dict.fromkeys(lost))
    return None


# --- writing -------------------------------------------------------------------------------------

def render(resume: Resume, rewordings: Mapping[str, str] | None = None,
           orders: Mapping[str, Sequence[str]] | None = None,
           projects: Sequence[str] | None = None,
           skills: Mapping[str, Sequence[int]] | None = None) -> str:
    """The resume with edits applied. The caller has checked them.

    `rewordings`: bullet ID to new plain text. `orders`: entry ID to all its bullet IDs.
    `projects`: the project entry IDs to show, in order. `skills`: line ID to item positions.
    """
    rewordings, orders, skills = rewordings or {}, orders or {}, skills or {}
    tex, found = resume.tex, resume.bullets

    def command(bullet_id: str) -> str:
        bullet = found[bullet_id][1]
        if bullet_id in rewordings:
            return "\\resumeItem{" + escape(rewordings[bullet_id]) + "}"
        return tex[bullet.start:bullet.end]

    edits: list[tuple[int, int, str]] = []
    for entry in resume.entries:
        order = orders.get(entry.id) or [b.id for b in entry.bullets]
        for slot, bullet_id in zip(entry.bullets, order, strict=True):
            if bullet_id != slot.id or bullet_id in rewordings:
                edits.append((slot.start, slot.end, command(bullet_id)))
    for line in resume.skills:
        if line.id in skills:
            body = ", ".join(line.items[i] for i in skills[line.id])
            edits.append((line.start, line.end, body + ("." if line.period else "")))
    edits.sort()

    def piece(a: int, b: int) -> str:
        out, pos = [], a
        for start, end, new in edits:
            if a <= start and end <= b:
                out += [tex[pos:start], new]
                pos = end
        return "".join(out + [tex[pos:b]])

    shown = [e for e in resume.entries if e.is_project]
    if projects is None or not shown or list(projects) == [e.id for e in shown]:
        return piece(0, len(tex))
    by_id = {e.id: e for e in shown}
    first, last = shown[0].start, shown[-1].end
    return (piece(0, first) + "".join(piece(by_id[i].start, by_id[i].end) for i in projects)
            + piece(last, len(tex)))
