"""Stands in for `LLM` in `--demo`, so the scout, tailor and cover agents run with no account and no cost.

It answers from the made-up judgements in `demo.DEMO_FIT`, through the same schemas and checks as
a real reply. The tailor's canned edits are `demo.DEMO_TAILORING`.
"""

from __future__ import annotations

import json

from pydantic import BaseModel

from ..demo import DEMO_COVER, DEMO_FIT, DEMO_FIT_DEFAULT, DEMO_TAILORING
from .cover import AGENT as COVER_AGENT, BEST_AGENT as COVER_BEST_AGENT
from .scout import FILTER_AGENT
from .tailor import AGENT as TAILOR_AGENT


class DemoLLM:
    def call(self, agent: str, system: str, prompt: str, schema: type[BaseModel],
             **_: object) -> BaseModel:
        if agent == TAILOR_AGENT:
            return schema.model_validate(DEMO_TAILORING)
        if agent in (COVER_AGENT, COVER_BEST_AGENT):
            return schema.model_validate(DEMO_COVER)
        results = []
        for listing in json.loads(prompt)["listings"]:
            score, reason = DEMO_FIT.get(listing["title"], DEMO_FIT_DEFAULT)
            answer = {"keep": score is not None} if agent == FILTER_AGENT else {"score": score}
            results.append({"n": listing["n"], "reason": reason, **answer})
        return schema.model_validate({"results": results})
