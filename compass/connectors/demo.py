"""Fake source for `--demo`: returns the fixed demo data, whatever window is asked for."""

from __future__ import annotations

import json
from datetime import datetime
from urllib.parse import urlsplit

from ..demo import (
    DEMO_GREENHOUSE, DEMO_JOBS_README, DEMO_LEVER, DEMO_TODAY, DEMO_TZ, demo_events, demo_tasks,
)
from ..models import JobBoard
from .base import SourceResult
from .jobs_ats import AtsJobsSource
from .jobs_github import GitHubJobsSource


class DemoSource:
    name = "demo"

    def fetch(self, start: datetime, end: datetime) -> SourceResult:
        return SourceResult(source=self.name, tasks=demo_tasks(), events=demo_events())


class _DemoResponse:
    status_code = 200

    def __init__(self, body: bytes):
        self.content = body

    def json(self):
        return json.loads(self.content)


class _DemoWeb:
    """Stands in for a web session, so `--demo` reads made-up job data without the network."""

    def get(self, url, **kwargs):
        host = urlsplit(url).netloc
        if host == "raw.githubusercontent.com":
            return _DemoResponse(DEMO_JOBS_README.encode())
        data = DEMO_GREENHOUSE if host == "boards-api.greenhouse.io" else DEMO_LEVER
        return _DemoResponse(json.dumps(data).encode())


def demo_github_source() -> GitHubJobsSource:
    return GitHubJobsSource(["demo/internships"], DEMO_TZ, DEMO_TODAY, session=_DemoWeb())


def demo_ats_source(boards: list[JobBoard]) -> AtsJobsSource:
    return AtsJobsSource(boards, DEMO_TZ, session=_DemoWeb(), sleep=lambda _: None)
