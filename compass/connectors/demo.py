"""Fake source for `--demo`: returns the fixed demo data, whatever window is asked for."""

from __future__ import annotations

from datetime import datetime

from ..demo import DEMO_JOBS_README, DEMO_TODAY, DEMO_TZ, demo_events, demo_tasks
from .base import SourceResult
from .jobs_github import GitHubJobsSource


class DemoSource:
    name = "demo"

    def fetch(self, start: datetime, end: datetime) -> SourceResult:
        return SourceResult(source=self.name, tasks=demo_tasks(), events=demo_events())


class _DemoReadme:
    """Stands in for a web session, so `--demo` reads a made-up list without the network."""

    status_code = 200
    content = DEMO_JOBS_README.encode()

    def get(self, url, **kwargs):
        return self


def demo_github_source() -> GitHubJobsSource:
    return GitHubJobsSource(["demo/internships"], DEMO_TZ, DEMO_TODAY, session=_DemoReadme())
