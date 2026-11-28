"""Shared test setup. Tests never touch the network: a real Claude client can't be created."""

import pytest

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
