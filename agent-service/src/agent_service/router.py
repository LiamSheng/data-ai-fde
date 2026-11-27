"""Scope router: one Clef decision per message (docs/agent/adr/0001).

The question (instructions, choice criteria, which options count as in scope)
lives in scope_question.json, shared with evals/run_scope_eval.py, so the
service runs exactly what was measured (M2).

Failure policy: the router fails *open*. When Clef errors, times out, rate-limits
or answers outside its contract, the message goes to the agent with
source="fallback" and the reason, instead of being rejected. Rejecting every
user while the free endpoint is down is worse than letting the agent, whose own
instructions keep it on topic, see an off-topic message. The decision says so
explicitly; it never passes off a fallback as a Clef answer (M1).
"""

import json
import logging
import time
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Literal

import httpx

from agent_service.config import EXPERIENTIAL_BASE_URL, Settings

log = logging.getLogger("agent_service.router")

# Long messages are cut before classification: the intent is in the opening, and
# the free pool's daily token budget is shared with the LLM (M4).
MAX_MESSAGE_CHARS = 2000


class RouterContractError(ValueError):
    """Clef answered, but not in the shape the question asked for."""


@dataclass(frozen=True)
class ScopeQuestion:
    body: dict
    in_scope: tuple[str, ...]
    options: frozenset[str]

    @classmethod
    def load(cls) -> "ScopeQuestion":
        raw = json.loads(files("agent_service").joinpath("scope_question.json").read_text())
        body = {k: v for k, v in raw.items() if not k.startswith("_")}
        options = frozenset(body["questions"]["intent"]["criteria"])
        in_scope = tuple(raw["_in_scope"])
        if not set(in_scope) < options:
            raise RouterContractError("_in_scope must be a proper subset of the criteria")
        return cls(body=body, in_scope=in_scope, options=options)


@dataclass(frozen=True)
class RouterDecision:
    in_scope: bool
    source: Literal["clef", "fallback"]
    latency_s: float
    p_in_scope: float | None = None
    choice: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)
    error: str | None = None


class ScopeRouter:
    def __init__(
        self,
        settings: Settings,
        client: httpx.AsyncClient,
        question: ScopeQuestion | None = None,
    ):
        self._settings = settings
        self._client = client
        self._question = question or ScopeQuestion.load()

    async def classify(self, message: str) -> RouterDecision:
        started = time.monotonic()
        body = {
            **self._question.body,
            "model": self._settings.router_model,
            "state": {"message": message[:MAX_MESSAGE_CHARS]},
        }
        try:
            response = await self._client.post(
                f"{EXPERIENTIAL_BASE_URL}/systemone",
                json=body,
                headers={"Authorization": f"Bearer {self._settings.explabs_api_key}"},
                timeout=self._settings.router_timeout_s,
            )
            response.raise_for_status()
            intent = response.json()["answers"]["intent"]
            probabilities = {k: float(v) for k, v in intent["probabilities"].items()}
            if set(probabilities) != self._question.options:
                raise RouterContractError("answer options differ from the question's")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            # Failing open keeps users served, so the failure must be loud elsewhere:
            # a 401 or 403 here is a configuration problem that would otherwise only
            # show up as slightly worse answers.
            log.warning("scope router fell back: %s", _describe(error))
            return RouterDecision(
                in_scope=True,
                source="fallback",
                latency_s=time.monotonic() - started,
                error=_describe(error),
            )
        p = sum(probabilities[o] for o in self._question.in_scope)
        return RouterDecision(
            in_scope=p >= self._settings.scope_threshold,
            source="clef",
            latency_s=time.monotonic() - started,
            p_in_scope=p,
            choice=intent.get("choice"),
            confidence=intent.get("confidence"),
            probabilities=probabilities,
        )


def _describe(error: Exception) -> str:
    """Short and safe to show in a debug panel: no response bodies, no headers."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__
