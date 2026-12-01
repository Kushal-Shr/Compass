"""Shared test setup. Tests never touch the network: a real Claude client can't be created, and
git is only run against folders."""

import pytest

from compass import sync
from compass.agents.llm import LLM, LLMError


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    """An LLM without an injected fake client fails like an unavailable API, instead of calling
    Claude with whatever credentials this machine has."""
    def blocked(self):
        if self._client is None:
            raise LLMError("network disabled in tests")
        return self._client
    monkeypatch.setattr(LLM, "_api", blocked)


@pytest.fixture(autouse=True)
def no_remote_git(monkeypatch):
    """Sync tests use bare repos in temporary folders. A command naming a server fails as if
    offline, so the real sync.repo in config.yaml is never contacted."""
    real = sync._git

    def local_only(args, *rest, **kwargs):
        if any(a.startswith(("http://", "https://", "ssh://", "git@")) for a in args):
            raise sync.SyncError("network disabled in tests")
        return real(args, *rest, **kwargs)

    monkeypatch.setattr(sync, "_git", local_only)
