"""Every Claude API call goes through here: model by agent, budget, caching, validation, logging.

    llm = LLM(config, store, clock)
    text = llm.call("writer", system, prompt)
    result = llm.call("scout", system, prompt, schema=JobScores)   # a validated pydantic model

- The model comes from `config.models[agent]`, the daily token budget from `config.budgets[agent]`.
- With a `schema`, JSON matching it is requested with structured outputs, then validated with
  pydantic. One retry on failure, then `LLMError`.
- The system prompt is marked for prompt caching (`cache_system=True`). Keep it stable: anything
  that changes per call (dates, data) belongs in `prompt`.
- Every attempt is logged to `llm_calls` with tokens and cost from `PRICES`.
- Before each attempt, the call is refused with `BudgetExceeded` if today's tokens plus this call's
  estimated input plus `max_tokens` would go over the budget. Reserving the worst case means the
  budget is never actually exceeded.
- Sonnet and Opus calls opt into server-side refusal fallbacks (`fallbacks: "default"`), so a
  safety-classifier decline is retried on another model. A final refusal raises `LLMError`.
- Auth is the SDK default: `ANTHROPIC_API_KEY` if set, otherwise the `ant auth login` profile.
- Secrets never go in prompts, and prompts are never logged.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timezone
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from ..config import Config
from ..store import Store

T = TypeVar("T", bound=BaseModel)

DEFAULT_MAX_TOKENS = 16000  # non-streaming ceiling that stays within SDK HTTP timeouts
CHARS_PER_TOKEN = 3         # rough, on the high side, for the pre-call budget estimate
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5"}  # Haiku has none

# USD per million tokens: (input, output, cache read). Cache writes (5-minute TTL) are 1.25x input.
# From the Claude API pricing table (cached 2026-11-03). Haiku 5.5 prompts over 100K tokens cost
# more; Compass never sends prompts that long.
PRICES: dict[str, tuple[float, float, float]] = {
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-sonnet-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-opus-5": (5.00, 25.00, 0.50),
    "claude-opus-4-8": (5.00, 25.00, 0.50),
}
UNKNOWN_PRICE = (10.00, 50.00, 1.00)  # an unlisted model is costed high, never as free
CACHE_WRITE_MULTIPLIER = 1.25


class LLMError(Exception):
    pass


class BudgetExceeded(LLMError):
    pass


class Usage(BaseModel):
    model: str
    input_tokens: int        # uncached + cache read + cache write
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost: float


def cost_usd(model: str, uncached: int, output: int, cache_read: int, cache_write: int) -> float:
    inp, out, read = PRICES.get(model, UNKNOWN_PRICE)
    return (uncached * inp + output * out + cache_read * read
            + cache_write * inp * CACHE_WRITE_MULTIPLIER) / 1_000_000


def _usage(response: Any) -> Usage:
    u = response.usage
    uncached = int(getattr(u, "input_tokens", 0) or 0)
    read = int(getattr(u, "cache_read_input_tokens", 0) or 0)
    write = int(getattr(u, "cache_creation_input_tokens", 0) or 0)
    output = int(getattr(u, "output_tokens", 0) or 0)
    model = getattr(response, "model", "") or ""
    return Usage(model=model, input_tokens=uncached + read + write, output_tokens=output,
                 cache_read_tokens=read, cache_write_tokens=write,
                 cost=cost_usd(model, uncached, output, read, write))


def _text(response: Any) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", "") == "text")


class LLM:
    def __init__(self, config: Config, store: Store, clock: Callable[[], datetime],
                 client: Any = None):
        self._config = config
        self._store = store
        self._clock = clock
        self._client = client
        self.last_usage: Usage | None = None

    def _api(self) -> Any:
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic()
        return self._client

    def model_for(self, agent: str) -> str:
        try:
            return self._config.models[agent]
        except KeyError:
            raise LLMError(f"no model configured for agent {agent!r} in config.yaml") from None

    def _check_budget(self, agent: str, system: str, prompt: str, max_tokens: int) -> None:
        budget = self._config.budgets.get(agent)
        if budget is None:
            raise BudgetExceeded(f"no daily budget configured for agent {agent!r} in config.yaml")
        now = self._clock()
        local_midnight = datetime.combine(now.astimezone(self._config.tz).date(), time(0),
                                          tzinfo=self._config.tz)
        used = self._store.llm_tokens_since(agent, local_midnight.astimezone(timezone.utc))
        estimate = (len(system) + len(prompt)) // CHARS_PER_TOKEN + max_tokens
        if used + estimate > budget:
            raise BudgetExceeded(f"{agent}: {used} of {budget} tokens used today; this call could "
                                 f"use up to {estimate} more")

    def _request(self, model: str, system: str, prompt: str, schema: type[BaseModel] | None,
                 cache_system: bool, max_tokens: int, effort: str | None = None) -> dict:
        system_block: dict = {"type": "text", "text": system}
        if cache_system:
            system_block["cache_control"] = {"type": "ephemeral"}
        request: dict = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [system_block],
            "messages": [{"role": "user", "content": prompt}],
        }
        output_config: dict = {}
        if schema is not None:
            import anthropic
            output_config["format"] = {"type": "json_schema",
                                       "schema": anthropic.transform_schema(schema)}
        if effort is not None:
            output_config["effort"] = effort
        if output_config:
            request["output_config"] = output_config
        if model in FALLBACK_MODELS:
            request["betas"] = [FALLBACK_BETA]
            request["fallbacks"] = "default"
        return request

    def _send(self, request: dict) -> Any:
        import anthropic
        try:
            return self._api().beta.messages.create(**request)
        except anthropic.AuthenticationError:
            raise LLMError("Claude sign-in failed. Run `ant auth login`, or set "
                           "ANTHROPIC_API_KEY.") from None
        except anthropic.PermissionDeniedError:
            raise LLMError("Claude API access denied for this account (HTTP 403).") from None
        except anthropic.NotFoundError:
            raise LLMError(f"Claude model not found: {request['model']!r}. Check models in "
                           "config.yaml.") from None
        except anthropic.RateLimitError:
            raise LLMError("Claude API rate limit hit (HTTP 429) after retries.") from None
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Claude API error (HTTP {exc.status_code}).") from None
        except anthropic.APIConnectionError:
            raise LLMError("Couldn't reach the Claude API (network).") from None
        except TypeError as exc:
            # With no key or sign-in at all, the SDK raises this before sending anything.
            if "authentication method" not in str(exc):
                raise
            raise LLMError("No Claude sign-in found. Run `ant auth login`, or set "
                           "ANTHROPIC_API_KEY.") from None

    def call(self, agent: str, system: str, prompt: str, schema: type[T] | None = None,
             cache_system: bool = True, max_tokens: int = DEFAULT_MAX_TOKENS,
             effort: str | None = None) -> str | T:
        """`effort` (low/medium/high/xhigh/max) trades thinking depth for tokens; None = model default."""
        model = self.model_for(agent)
        attempts = 2 if schema is not None else 1
        problem = ""
        for _ in range(attempts):
            self._check_budget(agent, system, prompt, max_tokens)
            response = self._send(self._request(model, system, prompt, schema, cache_system,
                                                max_tokens, effort))
            usage = _usage(response)
            self.last_usage = usage
            self._store.log_llm_call(agent, usage.model or model, usage.input_tokens,
                                     usage.output_tokens, usage.cost, usage.cache_read_tokens > 0,
                                     self._clock())
            stop = getattr(response, "stop_reason", None)
            if stop == "refusal":
                category = getattr(getattr(response, "stop_details", None), "category", None)
                raise LLMError(f"{agent}: Claude declined the request"
                               + (f" ({category})" if category else ""))
            text = _text(response)
            if schema is None:
                if stop == "max_tokens":
                    raise LLMError(f"{agent}: reply was cut off at max_tokens={max_tokens}")
                return text
            try:
                return schema.model_validate_json(text)
            except ValidationError as exc:
                problem = f"{exc.error_count()} validation error(s)"
                if stop == "max_tokens":
                    problem += f", cut off at max_tokens={max_tokens}"
        raise LLMError(f"{agent}: reply didn't match {schema.__name__} after a retry ({problem})")
