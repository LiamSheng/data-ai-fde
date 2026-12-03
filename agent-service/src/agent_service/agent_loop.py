"""The agent loop: the model decides which tool to call; code decides when it stops.

M7: the path through tools is the model's choice -- that is what makes this an
agent rather than the fixed workflow inside plan_trip. Stopping is not left to
the model: a turn without tool calls ends the loop, and after MAX_STEPS turns
with tools, one last turn runs *without* tools, so the model must answer from the
results it has. The loop therefore always ends, in at most MAX_STEPS + 1 model
turns, whatever the model does.

Each turn's assistant message (its text and tool calls) and every tool result go
back into the messages, in order, so the next turn sees exactly what happened.
"""

import copy
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.context import Context

from agent_service import telemetry
from agent_service.llm import ProviderSelected, TextDelta, ToolCall, Usage
from agent_service.tools import ToolSession

MAX_STEPS = 4


@dataclass(frozen=True)
class ToolStarted:
    id: str
    name: str


@dataclass(frozen=True)
class ToolFinished:
    id: str
    name: str
    status: str
    ms: int
    # The tool's data for the page (the route map), which the model never sees.
    display: dict | None = None
    # The arguments as the tool read them, for the log and the debug drawer.
    args: dict | None = None
    # The route cards the page shows in place of the model restating the routes.
    cards: dict | None = None


LoopEvent = ProviderSelected | TextDelta | Usage | ToolStarted | ToolFinished


async def run(
    chat,
    session: ToolSession,
    schemas: Sequence[dict],
    messages: list[dict],
    parent: Context | None = None,
) -> AsyncIterator[LoopEvent]:
    """Stream one answer. `messages` is extended in place with each turn's
    assistant message and tool results. `parent` is the trace context the turns
    and tool calls are recorded under (telemetry.py)."""
    input_tokens = output_tokens = 0
    shown = ""  # the text streamed so far, across turns
    for step in range(MAX_STEPS + 1):
        offer_tools = step < MAX_STEPS
        text, calls = [], []
        offered = list(schemas) if offer_tools else None
        # One generation per model turn, open while it streams; ended in finally so a
        # closed stream still leaves a finished span (M11).
        span = telemetry.start(
            f"llm turn {step + 1}",
            "llm",
            parent,
            {"transit.tools_offered": [t["function"]["name"] for t in offered or []] or None},
        )
        telemetry.io(span, input=copy.deepcopy(messages))
        try:
            async for event in _turn(chat, messages, offered, text, calls, shown, span):
                if isinstance(event, TextDelta):
                    shown += event.text
                elif isinstance(event, Usage):
                    input_tokens += event.input_tokens
                    output_tokens += event.output_tokens
                    continue
                yield event
            telemetry.io(
                span,
                output={
                    "text": "".join(text),
                    "tool_calls": [{"name": c.name, "arguments": c.arguments} for c in calls],
                },
            )
        except Exception as error:
            telemetry.fail(span, type(error).__name__)
            raise
        finally:
            span.end()
        if not calls:
            break
        messages.append(
            {
                "role": "assistant",
                "content": "".join(text) or None,
                "tool_calls": [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": call.arguments},
                    }
                    for call in calls
                ],
            }
        )
        for call in calls:
            yield ToolStarted(call.id, call.name)
            # A plain await: the tool span is the current span while it runs, so the
            # tool's own spans (Google, the snapshot) nest under it.
            tool_span = telemetry.start(f"tool {call.name}", "tool", parent)
            telemetry.io(tool_span, input=call.arguments)
            try:
                with trace.use_span(tool_span, end_on_exit=False):
                    outcome = await session.execute(call.name, call.arguments)
                telemetry.io(tool_span, output=outcome.content)
                telemetry.mark(
                    tool_span,
                    "tool",
                    {
                        "transit.tool_status": outcome.status,
                        "transit.tool_args": outcome.args,
                        # The cards as the user saw them; route geometry stays out.
                        "transit.cards": outcome.cards,
                    },
                )
                if outcome.status not in ("ok", "no_routes", "out_of_area", "place_not_found"):
                    telemetry.fail(tool_span, outcome.status)
            finally:
                tool_span.end()
            yield ToolFinished(
                call.id,
                call.name,
                outcome.status,
                outcome.ms,
                outcome.display,
                outcome.args,
                outcome.cards,
            )
            messages.append({"role": "tool", "tool_call_id": call.id, "content": outcome.content})
    # Token use summed over every turn: the cost of the answer, not of its last turn.
    if input_tokens or output_tokens:
        yield Usage(input_tokens, output_tokens)


async def _turn(chat, messages, offered, text, calls, shown, span):
    """One model turn: stream its events, collect its text and tool calls into
    `text` and `calls`, and record provider, model and tokens on its span."""
    async for event in chat.stream(messages, offered):
        if isinstance(event, TextDelta):
            # Turns stream into one answer: a turn's first text after an earlier
            # turn's text starts a new paragraph ("...for that trip.I couldn't",
            # 2026-12-01).
            if not text and shown and not shown[-1].isspace():
                yield TextDelta("\n\n")
            text.append(event.text)
            yield event
        elif isinstance(event, ToolCall):
            calls.append(event)
        elif isinstance(event, Usage):
            telemetry.usage(span, event.input_tokens, event.output_tokens)
            yield event
        else:
            if isinstance(event, ProviderSelected):
                telemetry.mark(
                    span,
                    "llm",
                    {
                        "gen_ai.provider.name": event.name,
                        "gen_ai.request.model": event.model,
                        "transit.providers_skipped": [list(p) for p in event.skipped] or None,
                    },
                )
            yield event
