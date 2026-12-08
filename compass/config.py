"""Settings. The only module that reads `config.yaml`, `profile.yaml`, `.env` or environment
variables.

Entry points call `load_config()` and `load_env()` once and pass the results down.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from datetime import date, time, timedelta
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, SecretStr, field_validator, model_validator

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

_HHMM = re.compile(r"^\d{2}:\d{2}$")


def _parse_hhmm(value: object) -> time:
    # PyYAML reads an unquoted 18:00 as the integer 1080 (base 60), so only quoted
    # "HH:MM" strings are accepted. Anything else would silently become the wrong time.
    if isinstance(value, time):
        return value
    if not isinstance(value, str) or not _HHMM.match(value):
        raise ValueError(f'expected a quoted "HH:MM" time, got {value!r}')
    hour, minute = (int(part) for part in value.split(":"))
    if hour > 23 or minute > 59:
        raise ValueError(f"not a valid time: {value!r}")
    return time(hour, minute)


HHMM = Annotated[time, BeforeValidator(_parse_hhmm)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DayWindow(_Section):
    start: HHMM
    end: HHMM

    @model_validator(mode="after")
    def _start_before_end(self) -> DayWindow:
        if self.start >= self.end:
            raise ValueError("day_window start must be before end")
        return self


class Protected(_Section):
    title: str
    start: HHMM
    end: HHMM
    days: list[Weekday] = Field(min_length=1)

    @model_validator(mode="after")
    def _start_before_end(self) -> Protected:
        if self.start >= self.end:
            raise ValueError(f"protected time {self.title!r}: start must be before end")
        return self


class Planner(_Section):
    min_block_minutes: int = Field(gt=0)
    max_block_minutes: int = Field(gt=0)
    break_minutes: int = Field(ge=0)
    daily_cap_minutes: int = Field(gt=0)

    @model_validator(mode="after")
    def _min_not_above_max(self) -> Planner:
        if self.min_block_minutes > self.max_block_minutes:
            raise ValueError("planner min_block_minutes must not exceed max_block_minutes")
        return self


Repo = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")]


class Jobs(_Section):
    github_repos: list[Repo] = []  # "owner/name" of public internship lists
    new_grad_repos: list[Repo] = []  # new-grad lists, read only while new grad roles are wanted
    max_boards_per_run: int = Field(150, gt=0)  # Greenhouse and Lever boards, oldest first
    min_score: int = Field(60, ge=0, le=100)  # listings scoring lower aren't picked for the day


class Sync(_Section):
    repo: str = ""  # git URL of a PRIVATE repo for the shared database; empty turns sync off

    @field_validator("repo")
    @classmethod
    def _no_login_in_url(cls, value: str) -> str:
        if re.match(r"^https?://[^/]*@", value):
            raise ValueError("sync.repo must not contain a user name or token: config.yaml is "
                             "public")
        return value


class Config(_Section):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    timezone: str
    day_window: DayWindow
    protected: list[Protected] = []
    planner: Planner
    calendars: list[str] = Field(min_length=1)
    models: dict[str, str]  # agent name -> model ID
    budgets: dict[str, int] = {}  # agent name -> daily token budget (input + output)
    jobs: Jobs = Jobs()
    sync: Sync = Sync()

    @field_validator("budgets")
    @classmethod
    def _positive_budgets(cls, value: dict[str, int]) -> dict[str, int]:
        bad = [agent for agent, tokens in value.items() if tokens <= 0]
        if bad:
            raise ValueError(f"budgets must be positive: {bad}")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone: {value!r}") from exc
        return value

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


def load_config(path: str | Path = "config.yaml") -> Config:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Config.model_validate(data)


Text = Annotated[str, Field(min_length=1)]


Kind = Literal["internship", "new_grad"]
NOTICE_DAYS = 7  # the brief says so this long before the search switches


class Season(_Section):
    """One stretch of the job search: what is looked for, until when."""

    name: str = Field(pattern=r"^(any|(Spring|Summer|Fall|Winter) 20\d\d)$")  # internships' season
    until: date | None = None    # the last day; only the final entry may leave it out
    kinds: list[Kind] = Field(default=["internship"], min_length=1)

    def describe(self) -> str:
        parts = []
        if "internship" in self.kinds:
            parts.append("internships for any upcoming season" if self.name == "any"
                         else f"{self.name} internships")
        if "new_grad" in self.kinds:
            parts.append("new-grad full-time roles")
        return " and ".join(parts)


Answer = Annotated[str, Field(max_length=200, pattern=r"^[^\n\r]*$")]
Link = Annotated[str, Field(max_length=200, pattern=r"^$|^https://\S+$")]


class ApplicationAnswers(_Section):
    """What Claude may type into an application form for you (step 4.10): name, contact details
    and links, nothing else. Unknown keys are refused, so nothing sensitive can slip in."""

    name: Answer = ""
    email: Answer = ""
    phone: Answer = ""
    location: Answer = ""     # city and state
    linkedin: Link = ""
    github: Link = ""
    website: Link = ""


class Profile(_Section):
    """The user as a job candidate (`profile.yaml`, git-ignored). The scout agent sends Claude
    everything but `graduation` and `work_authorization`."""

    roles: list[Text] = Field(min_length=1)
    locations: list[Text] = Field(min_length=1)
    # Either `season` and `season_until` (internships only), or `seasons` for a search that
    # switches. `season`, `season_until` and `kinds` are the stretch `on(day)` picked.
    season: str = ""
    season_until: date | None = None
    seasons: list[Season] = []
    kinds: list[Kind] = ["internship"]
    graduation: str = Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")  # quoted "YYYY-MM"
    work_authorization: Text
    skills: list[Text] = Field(min_length=1)
    experience: list[Text] = Field(min_length=1)
    # Start of tailored resume file names: <resume_name>_<company>.tex (never sent to Claude)
    full_name: str = Field(default="", max_length=80)  # signs cover letters; never sent to Claude
    resume_name: str = Field(default="resume", pattern=r"^[A-Za-z0-9_-]{1,60}$")
    application: ApplicationAnswers | None = None  # sent to Claude only with an application kit

    @model_validator(mode="before")
    @classmethod
    def _one_way_of_saying_when(cls, data):
        if not isinstance(data, dict):
            return data
        data = dict(data)
        if data.get("seasons"):
            if data.get("season") or data.get("season_until") or "kinds" in data:
                raise ValueError("use either `seasons`, or `season` with `season_until`")
        elif data.get("season") and data.get("season_until"):
            data["seasons"] = [{"name": data["season"], "until": data["season_until"]}]
        else:
            raise ValueError("`season` with `season_until`, or `seasons`, is required")
        return data

    @model_validator(mode="after")
    def _stretches_in_order(self):
        ends = [s.until for s in self.seasons[:-1]]
        if None in ends:
            raise ValueError("only the last entry of `seasons` may leave out `until`")
        dated = ends + [u for u in (self.seasons[-1].until,) if u]
        if dated != sorted(set(dated)):
            raise ValueError("`seasons` must be in order, each ending after the one before")
        first = self.seasons[0]
        if not self.season:  # as written in the file: show the first stretch
            self.__dict__.update(season=first.name, season_until=first.until, kinds=first.kinds)
        return self

    def active(self, day: date) -> Season:
        """The first stretch that hasn't ended; after the last one's end, still the last."""
        return next((s for s in self.seasons if s.until is None or day <= s.until),
                    self.seasons[-1])

    def on(self, day: date) -> Profile:
        """This profile as it applies on `day`: `season`, `season_until` and `kinds` filled in."""
        now = self.active(day)
        return self.model_copy(update={"season": now.name, "season_until": now.until,
                                       "kinds": now.kinds})

    def switch_notice(self, day: date) -> str:
        """One line during the week before the search changes, else ""."""
        i = self.seasons.index(self.active(day))
        current = self.seasons[i]
        if current.until is None or i + 1 >= len(self.seasons):
            return ""
        switch = current.until + timedelta(days=1)
        if not 0 < (switch - day).days <= NOTICE_DAYS:
            return ""
        return (f"On {switch:%B} {switch.day} the job search switches from {current.describe()} "
                f"to {self.seasons[i + 1].describe()}.")


def load_profile(path: str | Path = "profile.yaml") -> Profile:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Profile.model_validate(data)


class Secrets(BaseModel):
    """Credentials and account settings. Never printed: `repr` shows only which fields are set."""

    model_config = ConfigDict(frozen=True)

    canvas_base_url: str | None = None
    canvas_token: SecretStr | None = None
    google_client_file: str | None = None
    google_client_id: str | None = None  # these three replace token.json where there's no browser
    google_client_secret: SecretStr | None = None
    google_refresh_token: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None

    def __repr__(self) -> str:
        fields = ", ".join(
            f"{name}={'set' if getattr(self, name) is not None else 'unset'}"
            for name in type(self).model_fields
        )
        return f"Secrets({fields})"

    __str__ = __repr__


_ENV_KEYS = {
    "CANVAS_BASE_URL": "canvas_base_url",
    "CANVAS_TOKEN": "canvas_token",
    "GOOGLE_CLIENT_FILE": "google_client_file",
    "GOOGLE_CLIENT_ID": "google_client_id",
    "GOOGLE_CLIENT_SECRET": "google_client_secret",
    "GOOGLE_REFRESH_TOKEN": "google_refresh_token",
    "ANTHROPIC_API_KEY": "anthropic_api_key",
}


def load_env(path: str | Path = ".env", environ: Mapping[str, str] | None = None) -> Secrets:
    """Read `.env` (if present), then let real environment variables override it.

    Environment variables win so that GitHub Actions and server secrets work without a `.env`.
    Empty values count as unset. `environ` defaults to `os.environ` and exists for tests.
    """
    values: dict[str, str | None] = dict(dotenv_values(path)) if Path(path).is_file() else {}
    values.update(os.environ if environ is None else environ)
    return Secrets(**{
        field: value
        for key, field in _ENV_KEYS.items()
        if (value := (values.get(key) or "").strip())
    })
