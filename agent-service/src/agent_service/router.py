"""Scope router: one Clef decision per message (docs/agent/adr/0001).

The question (instructions, choice criteria, which options count as in scope)
lives in scope_question.json, shared with evals/run_scope_eval.py, so the
service runs exactly what was measured (M2).

Failure policy [2026-11-29]: the router fails *closed*. A message reaches the
LLM only with a Clef decision that it is in scope; when Clef errors, times out,
rate-limits or answers outside its contract, classify() raises RouterUnavailable
and the request ends with an error. The gate is only a gate if it holds when its
dependency is down (M1: a failure is never passed off as "in scope").

Accepted cost: the assistant is down whenever Clef is (free pool, no SLA, shared
10 requests a minute), and a router timeout becomes a user-visible error. If
availability starts to matter more, add a second classifier, not a pass-through.

Retry: one, only for a 5xx or a failed connection, where a second try is cheap
and likely to differ. Not for a timeout (it would double the wait), a 429 (it
spends the shared quota faster) or a contract break (the answer is wrong, not late).
"""

import json
import logging
import time
from dataclasses import dataclass, field
from importlib.resources import files

import httpx

from agent_service.config import EXPERIENTIAL_BASE_URL, Settings

log = logging.getLogger("agent_service.router")

# Long messages are cut before classification: the intent is in the opening, and
# the free pool's daily token budget is shared with the LLM (M4).
MAX_MESSAGE_CHARS = 2000


class RouterContractError(ValueError):
    """Clef answered, but not in the shape the question asked for."""


class RouterUnavailable(Exception):
    """No Clef decision for this message; the message must not reach the LLM."""

    def __init__(self, reason: str, latency_s: float):
        super().__init__(reason)
        self.reason = reason
        self.latency_s = latency_s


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
    latency_s: float
    p_in_scope: float
    choice: str | None = None
    confidence: float | None = None
    probabilities: dict[str, float] = field(default_factory=dict)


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
        """A Clef decision, or RouterUnavailable. Never a default decision."""
        started = time.monotonic()
        body = {
            **self._question.body,
            "model": self._settings.router_model,
            "state": {"message": message[:MAX_MESSAGE_CHARS]},
        }
        try:
            try:
                intent = await self._ask(body)
            except (httpx.ConnectError, httpx.HTTPStatusError) as error:
                if not _retryable(error):
                    raise
                log.warning("scope router retrying once: %s", _describe(error))
                intent = await self._ask(body)
            probabilities = {k: float(v) for k, v in intent["probabilities"].items()}
            if set(probabilities) != self._question.options:
                raise RouterContractError("answer options differ from the question's")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            reason = _describe(error)
            # A contract break or a 401/403 is ours to fix, not a blip: log it louder.
            broken = isinstance(error, RouterContractError) or reason in ("HTTP 401", "HTTP 403")
            log.log(logging.ERROR if broken else logging.WARNING, "scope router failed: %s", reason)
            raise RouterUnavailable(reason, time.monotonic() - started) from error
        p = sum(probabilities[o] for o in self._question.in_scope)
        return RouterDecision(
            in_scope=p >= self._settings.scope_threshold,
            latency_s=time.monotonic() - started,
            p_in_scope=p,
            choice=intent.get("choice"),
            confidence=intent.get("confidence"),
            probabilities=probabilities,
        )

    async def _ask(self, body: dict) -> dict:
        response = await self._client.post(
            f"{EXPERIENTIAL_BASE_URL}/systemone",
            json=body,
            headers={"Authorization": f"Bearer {self._settings.explabs_api_key}"},
            timeout=self._settings.router_timeout_s,
        )
        response.raise_for_status()
        return response.json()["answers"]["intent"]


def _retryable(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(error, httpx.ConnectError)


def _describe(error: Exception) -> str:
    """Short and safe to show in a debug panel: no response bodies, no headers."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__
