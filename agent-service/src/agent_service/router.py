"""Scope router: one decision-model call per message (docs/agent/adr/0001).

[2026-11-29] The model is Gemini Decision 1 through Google's Decisions API
(POST /v1beta/decisions), after Clef on Experiential stopped being available.
Decision models share the question format (typed questions; a choice question's
criteria map each option to a description), so the question file did not change.
The message goes in as JSON text {"message": ...}: the instructions refer to
`message`, and a field value keeps the user's text visibly data, not instructions.

The question (instructions, choice criteria, which options count as in scope)
lives in scope_question.json, shared with evals/run_scope_eval.py, so the
service runs exactly what was measured (M2).

Failure policy [2026-11-29]: the router fails *closed*. A message reaches the
LLM only with a decision that it is in scope; when the model errors, times out,
rate-limits or answers outside its contract, classify() raises RouterUnavailable
and the request ends with an error. The gate is only a gate if it holds when its
dependency is down (M1: a failure is never passed off as "in scope").

Accepted cost: the assistant is down whenever the Decisions API is (free tier,
no SLA), and a router timeout becomes a user-visible error. If
availability starts to matter more, add a second classifier, not a pass-through.

Retry: one, only for a 5xx or a failed connection, where a second try is cheap
and likely to differ. Not for a timeout (it would double the wait), a 429 (it
spends the quota faster), a 400 (Google also uses it for quota rules) or a
contract break (the answer is wrong, not late).

A safety block (400, code "safety") is a decision, not an outage: the message
was judged harmful, so it gets the out-of-scope reply instead of "try again".
"""

import json
import logging
import re
import time
from dataclasses import dataclass, field
from importlib.resources import files

import httpx

from agent_service import telemetry
from agent_service.config import GEMINI_BASE_URL, Settings

log = logging.getLogger("agent_service.router")

# Long messages are cut before classification: the intent is in the opening, and
# the free pool's daily token budget is shared with the LLM (M4).
MAX_MESSAGE_CHARS = 2000


class RouterContractError(ValueError):
    """The model answered, but not in the shape the question asked for."""


class RouterUnavailable(Exception):
    """No model decision for this message; the message must not reach the LLM."""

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


def request_body(question: ScopeQuestion, model: str, message: str) -> dict:
    """The Decisions API request; the eval builds its requests here too (M2)."""
    return {
        **question.body,
        "model": model,
        "input": json.dumps({"message": message[:MAX_MESSAGE_CHARS]}, ensure_ascii=False),
    }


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
        """A model decision, or RouterUnavailable. Never a default decision.
        Traced as a generation (telemetry.py), so its tokens count in the trace (M13)."""
        with telemetry.TRACER.start_as_current_span("router") as span:
            decision = await self._classify(message, span)
            telemetry.io(
                span,
                output={
                    "in_scope": decision.in_scope,
                    "choice": decision.choice,
                    "p_in_scope": decision.p_in_scope,
                    "probabilities": decision.probabilities,
                },
            )
            return decision

    async def _classify(self, message: str, span) -> RouterDecision:
        started = time.monotonic()
        body = request_body(self._question, self._settings.router_model, message)
        telemetry.mark(
            span,
            "llm",
            {"gen_ai.provider.name": "gemini", "gen_ai.request.model": body["model"]},
        )
        telemetry.io(span, input=body)
        try:
            try:
                answer = await self._ask(body)
            except (httpx.ConnectError, httpx.HTTPStatusError) as error:
                if not _retryable(error):
                    raise
                log.warning("scope router retrying once: %s", _describe(error))
                span.set_attribute("transit.retried", _describe(error))
                answer = await self._ask(body)
            telemetry.usage(span, answer.get("usage", {}).get("total_input_tokens"), 0)
            intent = answer["answers"]["intent"]
            probabilities = {k: float(v) for k, v in intent["probabilities"].items()}
            if set(probabilities) != self._question.options:
                raise RouterContractError("answer options differ from the question's")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            reason = _describe(error)
            # A RouterUnavailable leaving the span marks it failed (OTel records the
            # exception); a safety block is an answer, so it is only noted.
            span.set_attribute("transit.router_error", reason)
            if reason == "HTTP 400 safety":
                log.warning("scope router: message blocked by the model's safety filter")
                return RouterDecision(
                    in_scope=False,
                    latency_s=time.monotonic() - started,
                    p_in_scope=0.0,
                    choice="safety_blocked",
                )
            # A contract break or a 401/403 is ours to fix, not a blip: log it louder.
            broken = isinstance(error, RouterContractError) or (
                isinstance(error, httpx.HTTPStatusError)
                and error.response.status_code in (401, 403)
            )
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
            f"{GEMINI_BASE_URL}/decisions",
            json=body,
            headers={"x-goog-api-key": self._settings.gemini_api_key},
            timeout=self._settings.router_timeout_s,
        )
        response.raise_for_status()
        return response.json()


def _retryable(error: httpx.HTTPError) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    return isinstance(error, httpx.ConnectError)


_CODE = re.compile(r"[A-Za-z_]{1,40}")


def _describe(error: Exception) -> str:
    """Short and safe to show in a debug panel: the status and the API's error code
    (e.g. "HTTP 429 RESOURCE_EXHAUSTED"), never the message, the body or headers.

    The code is kept because it is what tells a quota, a revoked model and a
    safety block apart; only a short identifier passes, so no user text can leak.
    """
    if isinstance(error, httpx.HTTPStatusError):
        code = _api_code(error.response)
        status = error.response.status_code
        return f"HTTP {status} {code}" if code else f"HTTP {status}"
    return type(error).__name__


def _api_code(response: httpx.Response) -> str | None:
    try:
        detail = response.json().get("error", {})
    except (ValueError, AttributeError):
        return None
    if not isinstance(detail, dict):
        return None
    for key in ("code", "status"):
        value = detail.get(key)
        if isinstance(value, str) and _CODE.fullmatch(value):
            return value
    return None
