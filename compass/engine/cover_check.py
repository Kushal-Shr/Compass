"""Does a cover letter claim anything its sources don't say (step 4.7)? Pure.

Checks what code can check: every number, and every capitalised name or technology that isn't at
the start of a sentence, must appear in the sources (resume entries, profile, the job text).
Claims written in plain words ("I led a team") can't be caught this way, so the user still reads
the letter. A flag is a question for the user, not a block.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .resume_tex import vocabulary_of

MIN_WORDS, MAX_WORDS = 250, 350
_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?%?")
_TERM = re.compile(r"[A-Za-z0-9]+(?:[.'][A-Za-z0-9]+)*[+#]*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# Wording that claims more than a source says, or hurts the letter. A flag, never a block.
_SCALE = re.compile(r"\b(daily|weekly|every (?:day|week)|for years|(?:for|over) the (?:past|last) "
                    r"\w+|extensive(?:ly)?|numerous|countless)\b", re.I)
_LACKS = re.compile(r"\b(haven't|have not|hasn't|don't have|do not have|lack(?:s|ed)?|"
                    r"no experience|not yet|yet to|never (?:used|worked|trained))\b", re.I)
_QUOTES_POSTING = re.compile(r"\b(?:your|the) (?:job )?(?:description|posting|listing|job ad)\b",
                             re.I)
REWRITE = ("It is ", "It says what you lack", "It refers to the job")  # flags worth a second draft
_PLACEHOLDER = re.compile(r"\[[^\]]*\]|\{[^}]*\}|<[^>]*>|\bTODO\b|\bXXX+\b")


def word_count(paragraphs: Iterable[str]) -> int:
    return len(" ".join(paragraphs).split())


def _digits(text: str) -> set[str]:
    return {n.rstrip(",.").replace(",", "") for n in _NUMBER.findall(text)}


def _is_name(word: str) -> bool:
    """A proper name or technology: capitalised, or with capitals, digits or +#. inside."""
    return len(word) > 1 and (word[0].isupper() or any(c.isupper() or c.isdigit() or c in "+#"
                                                       for c in word[1:]))


def unsupported(paragraphs: list[str], sources: Iterable[str]) -> list[str]:
    """Plain-language flags for what the sources don't back up. Empty means nothing to question."""
    sources = [s for s in sources if s]
    known_numbers = set().union(*(_digits(s) for s in sources)) if sources else set()
    vocabulary = vocabulary_of(sources)
    flags: list[str] = []
    seen: set[str] = set()

    def flag(key: str, message: str) -> None:
        if key not in seen:
            seen.add(key)
            flags.append(message)

    count = word_count(paragraphs)
    if not MIN_WORDS <= count <= MAX_WORDS:
        flag("length", f"It is {count} words; the aim is {MIN_WORDS} to {MAX_WORDS}.")
    for paragraph in paragraphs:
        for found in _SCALE.findall(paragraph):
            if found.lower() not in " ".join(sources).lower():
                flag("s" + found.lower(), f'"{found}" isn\'t in your resume, profile or the job '
                                          "text (a duration or frequency you haven't given).")
        for found in _LACKS.findall(paragraph):
            flag("l" + found.lower(), f'It says what you lack ("{found}"). Cut it unless you '
                                      "want that said.")
        if _QUOTES_POSTING.search(paragraph):
            flag("posting", "It refers to the job description or posting. Show the match with "
                            "facts instead.")
        for found in _PLACEHOLDER.findall(paragraph):
            flag("p" + found, f'It has a placeholder: "{found}".')
        for number in _digits(paragraph) - known_numbers:
            flag("n" + number, f'The number "{number}" isn\'t in your resume, profile or the '
                               "job text.")
        for sentence in _SENTENCE_END.split(paragraph):
            for i, word in enumerate(_TERM.findall(sentence)):
                core = word.split("'")[0]
                if i and _is_name(core) and not core.isdigit() \
                        and not vocabulary_of([core]) <= vocabulary:
                    flag("w" + core.lower(), f'"{core}" isn\'t in your resume, profile or the '
                                             "job text.")
    return flags
