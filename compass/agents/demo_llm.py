"""Stands in for `LLM` in `--demo`, so the scout runs with no account and no cost.

It answers from the made-up judgements in `demo.DEMO_FIT`, through the same schemas and checks as
a real reply. Only the scout agents are covered.
"""

from __future__ import annotations

import json

from pydantic import BaseModel

from ..demo import DEMO_FIT, DEMO_FIT_DEFAULT
from .scout import FILTER_AGENT


class DemoLLM:
    def call(self, agent: str, system: str, prompt: str, schema: type[BaseModel],
             **_: object) -> BaseModel:
        results = []
        for listing in json.loads(prompt)["listings"]:
            score, reason = DEMO_FIT.get(listing["title"], DEMO_FIT_DEFAULT)
            answer = {"keep": score is not None} if agent == FILTER_AGENT else {"score": score}
            results.append({"n": listing["n"], "reason": reason, **answer})
        return schema.model_validate({"results": results})
