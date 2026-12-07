"""HTTP API: POST /api/chat streams one answer as typed server-sent events (M11).

Event order for one request:
  meta      {request_id, trace_id}            first, so a client can report it;
            trace_id is null when tracing is off [2026-12-07]
  router    {in_scope, p_in_scope, choice, source, latency_ms, error}
            source "decision", or "unavailable" (then in_scope is null and error set)
  provider  {name, model, skipped}            when the LLM is called; once per model turn
  tool      {phase, id, name[, status, ms, args]}   "start" then "end"; args as the tool read them
  map       {routes: [{number, steps}]}       after a plan_trip end with geometry; page only
  cards     {routes: [card], history}         after a plan_trip end with routes; page only.
            Code-written route cards (cards.py); `history` is the text the client
            appends to this answer in the next request's history.
  delta     {text}                            repeated
  usage     {input_tokens, output_tokens}     when the provider reports it
  error     {code}                            on failure, then done
  done      {reason}                          always last

The stream ends with `done` on every path, including failures, so the client
never waits on a stream that silently stopped.

Invariant [2026-11-29]: the LLM is called only after a model decision that the
message is in scope. Without a decision the request ends with error code
router_unavailable (router.py, "Failure policy").

[2026-11-30] In scope, the answer comes from the agent loop (agent_loop.py): the
model may call plan_trip; the loop and the tools enforce the limits.
"""

import json
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime
from typing import Literal

import httpx
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from opentelemetry import trace
from pydantic import BaseModel, Field

from agent_service import agent_loop, delay_snapshot, replies, telemetry
from agent_service.agent_loop import ToolFinished, ToolStarted
from agent_service.config import Settings
from agent_service.llm import (
    FallbackChat,
    LLMStreamInterrupted,
    LLMUnavailable,
    ProviderSelected,
    TextDelta,
    Usage,
)
from agent_service.prompts import system_prompt
from agent_service.router import RouterUnavailable, ScopeRouter
from agent_service.routes_client import RoutesClient
from agent_service.tools import Tools
from agent_service.trip_plan import VANCOUVER

log = logging.getLogger("agent_service")

# History is counted in turns and cut from the oldest (M4). The client sends it;
# server-side conversation storage comes with Supabase.
MAX_HISTORY_MESSAGES = 10
MAX_MESSAGE_CHARS = 4000


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=MAX_MESSAGE_CHARS)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)
    history: list[Turn] = Field(default_factory=list, max_length=50)


def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def create_app(router=None, chat=None, tools=None) -> FastAPI:
    """Real dependencies come from the environment; tests pass fakes instead."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if router is not None and chat is not None:
            app.state.router, app.state.chat, app.state.tools = router, chat, tools
            yield
            return
        if not logging.getLogger().handlers:
            logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
        settings = Settings.from_env()  # fails startup on a missing key (M1)
        provider = None
        if settings.tracing:
            provider = telemetry.setup(
                settings.langfuse_public_key,
                settings.langfuse_secret_key,
                settings.langfuse_base_url,
                settings.trace_environment,
            )
        else:
            log.warning("tracing off: LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are not set")
        app.state.tracing = settings.tracing
        try:
            async with httpx.AsyncClient() as client:
                # A missing or malformed snapshot stops startup too (delay_snapshot.py).
                snapshot = await delay_snapshot.fetch(settings.delay_snapshot_path, client)
                log.info(
                    "delay snapshot loaded from %s: data_as_of %s, generated %s",
                    settings.delay_snapshot_path,
                    snapshot.data_as_of,
                    snapshot.generated_at_utc,
                )
                app.state.router = ScopeRouter(settings, client)
                app.state.chat = FallbackChat.from_settings(settings)
                app.state.tools = Tools(
                    snapshot, RoutesClient(client, settings.google_maps_api_key)
                )
                yield
        finally:
            # Sends the spans still queued; without it the last requests' traces are lost.
            if provider is not None:
                provider.shutdown()

    # FastAPI's own spans are off [2026-12-03]: with them, the trace's root would be
    # an HTTP span without input or output, and Langfuse shows a trace's input and
    # output from its root. The chat span (answer below) is the root and covers the
    # whole stream.
    app = FastAPI(
        title="Transit agent-service",
        lifespan=lifespan,
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )

    @app.get("/healthz")
    async def healthz():
        # How old the data behind the answers is, without reading the logs.
        tools = getattr(app.state, "tools", None)
        snapshot = getattr(tools, "snapshot", None)
        if snapshot is None:
            return {"status": "ok"}
        return {
            "status": "ok",
            "tracing": getattr(app.state, "tracing", False),
            "data_as_of": snapshot.data_as_of,
            "snapshot_generated_at_utc": snapshot.generated_at_utc,
        }

    @app.post("/api/chat")
    async def chat_endpoint(body: ChatRequest):
        stream = answer(app.state.router, app.state.chat, app.state.tools, body)
        return StreamingResponse(
            stream,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


async def answer(router, chat, tools, body: ChatRequest) -> AsyncIterator[str]:
    request_id = uuid.uuid4().hex
    started = time.monotonic()
    # [2026-12-01] The reply follows the language of this message, not the first one.
    lang = replies.language(body.message)
    summary: dict = {"request_id": request_id, "lang": lang}
    reason = "error"
    finished = False
    # The trace's root: open for the whole stream, ended in finally whatever happens
    # (M11). The request id ties the trace to the log line and the debug drawer.
    root = telemetry.start(
        "chat",
        "agent",
        attributes={
            "transit.request_id": request_id,
            "transit.lang": lang,
            "transit.history_messages": len(body.history),
        },
    )
    telemetry.io(root, input=body.message)
    summary["trace"] = root
    try:
        # The trace id lets a caller attach results to this trace afterwards (the
        # answer eval writes its checks as Langfuse scores).
        meta = {"request_id": request_id, "trace_id": telemetry.trace_id(root)}
        yield sse("meta", meta)
        async for chunk in _answer_events(router, chat, tools, body, lang, summary):
            yield chunk
        reason = summary.get("reason", "error")
        finished = True
    except Exception:
        # A bug, not a provider failure: still end the stream properly (M1), and keep
        # the traceback in the log, not in the client's event.
        finished = True
        log.exception("chat request %s failed", request_id)
        yield sse("error", {"code": "internal", "message": replies.UNAVAILABLE[lang]})
    finally:
        # Also runs when the client closes the stream (the generator is closed), so
        # every request leaves exactly one summary line and one finished trace.
        summary.pop("trace", None)
        answer_text = summary.pop("answer", "")
        failure = summary.get("failure")
        summary.update(reason=reason, ms=round((time.monotonic() - started) * 1000))
        log.info(json.dumps(summary, ensure_ascii=False, default=str))
        telemetry.io(root, output=answer_text)
        # The trace says how the request ended: answered, out of scope, failed, or
        # cancelled by the client (the stream closed before it finished).
        root.set_attribute("transit.reason", reason if finished else "cancelled")
        if failure or (finished and reason == "error"):
            telemetry.fail(root, failure or "internal error")
        root.end()
    yield sse("done", {"reason": reason})


async def _answer_events(router, chat, tools, body: ChatRequest, lang: str, summary: dict):
    root = summary.get("trace")
    try:
        # A plain await, so the root can be the current span while it runs: the
        # router's own span (router.py) becomes its child.
        with trace.use_span(root, end_on_exit=False) if root is not None else nullcontext():
            decision = await router.classify(body.message)
    except RouterUnavailable as error:
        summary["failure"] = "router_unavailable"
        latency_ms = round(error.latency_s * 1000)
        summary["router"] = {"source": "unavailable", "error": error.reason, "ms": latency_ms}
        yield sse(
            "router",
            {
                "in_scope": None,
                "p_in_scope": None,
                "choice": None,
                "source": "unavailable",
                "latency_ms": latency_ms,
                "error": error.reason,
            },
        )
        yield sse("error", {"code": "router_unavailable", "message": replies.UNAVAILABLE[lang]})
        return
    latency_ms = round(decision.latency_s * 1000)
    # Router latency goes in the summary line so the timeout can be set from its
    # distribution rather than a guess.
    summary["router"] = {"source": "decision", "p": decision.p_in_scope, "ms": latency_ms}
    yield sse(
        "router",
        {
            "in_scope": decision.in_scope,
            "p_in_scope": decision.p_in_scope,
            "choice": decision.choice,
            "source": "decision",
            "latency_ms": latency_ms,
            "error": None,
        },
    )
    if not decision.in_scope:
        summary["answer"] = replies.OUT_OF_SCOPE[lang]
        yield sse("delta", {"text": replies.OUT_OF_SCOPE[lang]})
        summary["reason"] = "out_of_scope"
        return

    history = [turn.model_dump() for turn in body.history][-MAX_HISTORY_MESSAGES:]
    session = tools.new_request(lang) if tools is not None else None
    schemas = tools.schemas if tools is not None else []
    messages = [
        {
            "role": "system",
            "content": system_prompt(
                lang, tools.now() if tools is not None else datetime.now(VANCOUVER)
            ),
        },
        *history,
        {"role": "user", "content": body.message},
    ]
    try:
        parent = telemetry.context_of(root) if root is not None else None
        async for event in agent_loop.run(chat, session, schemas, messages, parent=parent):
            if isinstance(event, ToolStarted):
                yield sse("tool", {"phase": "start", "id": event.id, "name": event.name})
            elif isinstance(event, ToolFinished):
                summary.setdefault("tools", []).append(
                    [event.name, event.status, event.ms, event.args]
                )
                yield sse(
                    "tool",
                    {
                        "phase": "end",
                        "id": event.id,
                        "name": event.name,
                        "status": event.status,
                        "ms": event.ms,
                        "args": event.args,
                    },
                )
                if event.display is not None:
                    yield sse("map", event.display)
                if event.cards is not None:
                    yield sse("cards", event.cards)
            elif isinstance(event, ProviderSelected):
                summary["provider"] = event.name
                yield sse(
                    "provider",
                    {
                        "name": event.name,
                        "model": event.model,
                        "skipped": [list(pair) for pair in event.skipped],
                    },
                )
            elif isinstance(event, TextDelta):
                summary["answer"] = summary.get("answer", "") + event.text
                yield sse("delta", {"text": event.text})
            elif isinstance(event, Usage):
                summary["tokens"] = [event.input_tokens, event.output_tokens]
                yield sse(
                    "usage",
                    {"input_tokens": event.input_tokens, "output_tokens": event.output_tokens},
                )
        summary["reason"] = "answered"
    except LLMUnavailable as error:
        summary["failure"] = "llm_unavailable"
        summary["llm_error"] = error.attempts
        yield sse("error", {"code": "llm_unavailable", "message": replies.UNAVAILABLE[lang]})
    except LLMStreamInterrupted as error:
        summary["failure"] = "interrupted"
        summary["llm_error"] = str(error)
        yield sse("error", {"code": "interrupted", "message": replies.INTERRUPTED[lang]})
