"""Writer agent: Claude turns the day's data into a short brief. The template is the fallback.

prepare (code)  ->  llm.call("writer")  ->  verify (code)  ->  fallback (code)

- Prepare: compact JSON with titles, courses, local times and minutes, all pre-formatted by code,
  so the model copies numbers instead of computing them. No URLs, IDs or secrets.
- Verify: every clock time in the reply must appear in the data, or the whole reply is rejected.
  Every task due in the window must appear by title; any that don't are added under "Also due".
- Fall back to `render_template` with a one-line note on any LLM error (including the budget).
- Code adds the title line, the source-status lines and the internship section itself, so
  they're always there. The listings never go to the writer: the scout has already judged them.
"""

from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel

from ..outputs.brief import (
    BriefData, day_label, duration, _until, change_lines, due_line, header_lines, internship_lines,
    application_lines,
    match_text, render_template,
)
from .llm import LLM, LLMError

AGENT = "writer"
EFFORT = "low"          # simple writing from structured data; tune if the briefs read thin
MAX_TOKENS = 8000

SYSTEM = """You write Compass's morning brief for one university student: a short, friendly,
direct note they read on their phone before the day starts. You get today's data as JSON. Code
has already done all the planning and arithmetic.

Write Markdown with exactly these parts, in this order:

1. A 2-3 line summary of the day, with no heading: what matters most today and what's coming up.
2. `## Today's plan`: one bullet per item in `plan`, in the given order, as
   `- HH:MM–HH:MM Title`. Mark study blocks as `**Study:** Title`. If `study_total` is given,
   end the section with one line saying how much study time is planned. If `didnt_fit` has
   items, say they didn't fit today.
3. `## Due soon`: every item in `due`, grouped under short day labels (Overdue, Today, Tomorrow,
   then each day), each with its course, due time and work left.
4. `## What changed`: the `changes` sentences, one bullet each, or "Nothing changed." if empty.
5. `## Warnings`: the `warnings` sentences, one bullet each, or "None." if empty.

Rules:
- Use only what's in the data. Never invent tasks, events, times, dates, durations or numbers.
- Copy every title exactly as given. Copy times exactly as given, in 24-hour HH:MM form.
- Include every item in `due`. Don't drop or merge any.
- Don't add a title line or a greeting with the date: code adds the title.
- Keep it short. No filler, no motivational lines, no advice beyond the data.
- Write about the student's work; never write their assignments for them."""


class Written(BaseModel):
    text: str
    by: Literal["claude", "template"]
    note: str = ""   # why the template was used, or which titles had to be appended


def prompt_data(data: BriefData) -> dict:
    """The only data the model sees: no URLs, IDs or secrets. Times are local, pre-formatted."""
    tz = data.tz
    plan = []
    for b in data.plan.blocks:
        if b.kind == "break":
            continue
        kind = {"study": "study", "protected": "protected"}.get(b.kind, "event")
        plan.append({"time": f"{b.start.astimezone(tz):%H:%M}–{b.end.astimezone(tz):%H:%M}",
                     "kind": kind, "title": b.title})
    study = sum(b.minutes for b in data.plan.blocks if b.kind == "study")
    due = []
    for t in data.due:
        local = t.due.astimezone(tz)
        if t.remaining_minutes:
            work_left = duration(t.remaining_minutes)
        else:
            work_left = "none left on the estimate" if t.done_minutes else "not estimated"
        item = {"title": t.title, "course": t.course,
                "due": f"{day_label(local.date())} {local:%H:%M}",
                "when": "overdue" if t.due <= data.now else _until(t.due, data.now),
                "work_left": work_left}
        if t.missing:
            item["missing_from_last_fetch"] = True
        due.append(item)
    return {
        "today": f"{data.date:%A}, {data.date:%B} {data.date.day}",
        "now": f"{data.now.astimezone(tz):%H:%M}",
        "plan": plan,
        "study_total": duration(study) if study else "",
        "didnt_fit": [data.titles.get(i, i) for i in data.plan.unplaced],
        "due": due,
        "changes": [line.replace("**", "") for line in change_lines(data)],
        "warnings": [w.message for w in data.warnings],
    }


_TIME = re.compile(r"\b(\d{1,2}):(\d{2})\b")


def _times(text: str) -> set[str]:
    return {f"{int(h):02d}:{m}" for h, m in _TIME.findall(text)}


def write_brief(data: BriefData, llm: LLM) -> Written:
    payload = json.dumps(prompt_data(data), ensure_ascii=False, separators=(",", ":"))
    try:
        body = llm.call(AGENT, SYSTEM, payload, max_tokens=MAX_TOKENS, effort=EFFORT)
    except LLMError as exc:
        return _fallback(data, f"Claude wasn't available ({exc})")

    if not body.strip():
        return _fallback(data, "Claude returned an empty brief")
    invented = _times(body) - _times(payload)
    if invented:
        return _fallback(data, f"Claude's brief had {len(invented)} time(s) not in the data")

    found = match_text(body)
    missing = [t for t in data.due if match_text(t.title) not in found]
    text = "\n".join(header_lines(data)) + "\n" + body.strip() + "\n"
    note = ""
    if missing:
        text += "\n## Also due\n\n" + "\n".join(due_line(t, data) for t in missing) + "\n"
        note = f"{len(missing)} due item(s) were missing from Claude's brief and were appended"
    if tracked := application_lines(data):
        text += "\n" + "\n".join(tracked)
    if jobs := internship_lines(data):
        text += "\n" + "\n".join(jobs)
    return Written(text=text, by="claude", note=note)


def _fallback(data: BriefData, reason: str) -> Written:
    text = render_template(data).rstrip("\n")
    text += f"\n\n_Written from the template: {reason}._\n"
    return Written(text=text, by="template", note=reason)
