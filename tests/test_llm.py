"""The LLM layer with a fake client. No network, no credentials."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import anthropic
import httpx2
import pytest
from pydantic import BaseModel, ValidationError

from compass.agents.llm import (
    FALLBACK_BETA, LLM, PRICES, BudgetExceeded, LLMError, cost_usd,
)
from compass.config import Config
from compass.store import Store

TZ = ZoneInfo("America/Chicago")
NOW = datetime(2026, 11, 30, 7, 0, tzinfo=TZ)


def make_config(**budgets) -> Config:
    return Config.model_validate({
        "timezone": "America/Chicago",
        "day_window": {"start": "08:00", "end": "23:00"},
        "planner": {"min_block_minutes": 25, "max_block_minutes": 90, "break_minutes": 10,
                    "daily_cap_minutes": 360},
        "calendars": ["primary"],
        "models": {"writer": "claude-sonnet-5-5", "inbox": "claude-haiku-5-5"},
        "budgets": {"writer": 100_000, "inbox": 100_000, **budgets},
    })


def reply(text: str, model="claude-sonnet-5-5", stop="end_turn", inp=1000, out=200,
          read=0, write=0, category=None):
    return SimpleNamespace(
        content=[SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)],
        model=model, stop_reason=stop,
        stop_details=SimpleNamespace(category=category) if stop == "refusal" else None,
        usage=SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=read,
                              cache_creation_input_tokens=write),
    )


class FakeClient:
    """Mimics `client.beta.messages.create(**kw)`: returns queued replies, records requests."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.requests.append(kw)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class Scores(BaseModel):
    title: str
    score: int


def make_llm(*replies, config=None, store=None, clock=lambda: NOW):
    client = FakeClient(*replies)
    store = store or Store(":memory:")
    return LLM(config or make_config(), store, clock, client=client), client, store


def rows(store: Store):
    return [tuple(r) for r in store.db.execute(
        "SELECT agent, model, input_tokens, output_tokens, cost, cache_hit, ts FROM llm_calls")]


def test_text_call_returns_text_and_uses_agent_model():
    llm, client, _ = make_llm(reply("Hello there."))
    assert llm.call("writer", "You write briefs.", "Write one.") == "Hello there."
    req = client.requests[0]
    assert req["model"] == "claude-sonnet-5-5"
    assert req["messages"] == [{"role": "user", "content": "Write one."}]
    assert "output_config" not in req


def test_valid_json_is_parsed_into_schema():
    llm, client, _ = make_llm(reply('{"title": "SWE Intern", "score": 8}'))
    result = llm.call("writer", "Score jobs.", "Job: ...", schema=Scores)
    assert result == Scores(title="SWE Intern", score=8)
    fmt = client.requests[0]["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["properties"].keys() == {"title", "score"}


def test_invalid_json_retried_once_then_raises():
    llm, client, store = make_llm(reply("not json"), reply('{"title": "x"}'))
    with pytest.raises(LLMError, match="didn't match Scores after a retry"):
        llm.call("writer", "Score jobs.", "Job: ...", schema=Scores)
    assert len(client.requests) == 2
    assert len(rows(store)) == 2  # both attempts cost tokens, so both are logged


def test_invalid_then_valid_succeeds():
    llm, client, _ = make_llm(reply("{oops"), reply('{"title": "x", "score": 3}'))
    assert llm.call("writer", "s", "p", schema=Scores).score == 3
    assert len(client.requests) == 2


def test_each_call_logs_one_row_with_cost():
    llm, _, store = make_llm(reply("ok", inp=1000, out=200, read=3000, write=500))
    llm.call("writer", "s", "p")
    [(agent, model, inp, out, cost, cache_hit, ts)] = rows(store)
    assert (agent, model, inp, out, cache_hit) == ("writer", "claude-sonnet-5-5", 4500, 200, 1)
    expected = (1000 * 2.00 + 200 * 10.00 + 3000 * 0.10 + 500 * 2.00 * 1.25) / 1_000_000
    assert cost == pytest.approx(expected)
    assert ts == "2026-11-30T13:00:00+00:00"  # UTC, from the injected clock
    assert llm.last_usage.cost == pytest.approx(expected)


def test_cost_uses_the_model_that_served_and_unknown_models_cost_high():
    llm, _, store = make_llm(reply("ok", model="claude-opus-5", inp=1000, out=0))
    llm.call("writer", "s", "p")
    assert rows(store)[0][1] == "claude-opus-5"  # a fallback model that answered
    assert rows(store)[0][4] == pytest.approx(1000 * 5.00 / 1_000_000)
    assert cost_usd("claude-mystery-9", 1_000_000, 0, 0, 0) >= max(p[0] for p in PRICES.values())


def test_budget_refuses_the_call_that_would_go_over():
    config = make_config(writer=5000)
    store = Store(":memory:")
    llm, client, _ = make_llm(reply("ok", inp=1500, out=500), config=config, store=store)
    llm.call("writer", "s", "p", max_tokens=1000)          # 0 used + ~1000 reserved: fine
    assert store.llm_tokens_since("writer", NOW - timedelta(hours=1)) == 2000
    llm2, client2, _ = make_llm(reply("ok"), config=config, store=store)
    llm2.call("writer", "s", "p", max_tokens=2900)          # 2000 + 2900 + tiny < 5000
    llm3, client3, _ = make_llm(reply("never sent"), config=config, store=store)
    with pytest.raises(BudgetExceeded, match="writer"):
        llm3.call("writer", "s", "p", max_tokens=3000)      # 2000 + 1200 + 3000 > 5000
    assert client3.requests == []                            # refused before any request


def test_budget_resets_at_local_midnight():
    config = make_config(writer=3000)
    store = Store(":memory:")
    yesterday = NOW - timedelta(days=1)
    llm, _, _ = make_llm(reply("ok", inp=2000, out=500), config=config, store=store,
                         clock=lambda: yesterday)
    llm.call("writer", "s", "p", max_tokens=100)
    today, _, _ = make_llm(reply("ok"), config=config, store=store)
    today.call("writer", "s", "p", max_tokens=2000)  # yesterday's 2500 don't count


def test_agent_without_model_or_budget():
    config = make_config()
    llm, _, _ = make_llm(reply("ok"), config=config)
    with pytest.raises(LLMError, match="no model"):
        llm.call("scout", "s", "p")
    config = make_config().model_copy(update={"budgets": {}})
    llm, client, _ = make_llm(reply("ok"), config=config)
    with pytest.raises(BudgetExceeded, match="no daily budget"):
        llm.call("writer", "s", "p")
    assert client.requests == []


def test_system_prompt_marked_for_caching():
    llm, client, _ = make_llm(reply("ok"), reply("ok"))
    llm.call("writer", "Stable system prompt.", "p")
    llm.call("writer", "Stable system prompt.", "p", cache_system=False)
    cached, plain = client.requests
    assert cached["system"] == [{"type": "text", "text": "Stable system prompt.",
                                 "cache_control": {"type": "ephemeral"}}]
    assert "cache_control" not in plain["system"][0]


def test_fallbacks_on_sonnet_not_haiku():
    llm, client, _ = make_llm(reply("ok"), reply("ok", model="claude-haiku-5-5"))
    llm.call("writer", "s", "p")
    llm.call("inbox", "s", "p")
    sonnet, haiku = client.requests
    assert sonnet["betas"] == [FALLBACK_BETA] and sonnet["fallbacks"] == "default"
    assert haiku["model"] == "claude-haiku-5-5" and "fallbacks" not in haiku


def test_refusal_and_cut_off_raise():
    llm, _, store = make_llm(reply("", stop="refusal", category="cyber"))
    with pytest.raises(LLMError, match="declined the request \\(cyber\\)"):
        llm.call("writer", "s", "p")
    assert len(rows(store)) == 1  # still logged: refusals can cost tokens
    llm, _, _ = make_llm(reply("partial", stop="max_tokens"))
    with pytest.raises(LLMError, match="cut off"):
        llm.call("writer", "s", "p")


def test_api_errors_become_clear_llm_errors():
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    auth = anthropic.AuthenticationError(
        "bad", response=httpx2.Response(401, request=request), body=None)
    llm, _, _ = make_llm(auth)
    with pytest.raises(LLMError, match="ant auth login"):
        llm.call("writer", "s", "p")
    llm, _, _ = make_llm(anthropic.APIConnectionError(request=request))
    with pytest.raises(LLMError, match="network"):
        llm.call("writer", "s", "p")


def test_no_sign_in_at_all_is_an_llm_error(monkeypatch, tmp_path):
    """The real SDK client with no key anywhere, so a missing secret means the template brief."""
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    nowhere = anthropic.Anthropic(base_url="http://127.0.0.1:9", max_retries=0)
    store = Store(":memory:")
    llm = LLM(make_config(), store, lambda: NOW, client=nowhere)
    with pytest.raises(LLMError, match="No Claude sign-in"):
        llm.call("writer", "s", "p")


def test_another_type_error_is_not_hidden():
    llm, _, _ = make_llm(TypeError("a real bug"))
    with pytest.raises(TypeError, match="a real bug"):
        llm.call("writer", "s", "p")


def test_config_budgets_must_be_positive():
    with pytest.raises(ValidationError):
        make_config(writer=0)
