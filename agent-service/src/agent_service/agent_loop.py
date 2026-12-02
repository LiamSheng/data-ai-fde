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

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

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
    chat, session: ToolSession, schemas: Sequence[dict], messages: list[dict]
) -> AsyncIterator[LoopEvent]:
    """Stream one answer. `messages` is extended in place with each turn's
    assistant message and tool results."""
    input_tokens = output_tokens = 0
    shown = ""  # the text streamed so far, across turns
    for step in range(MAX_STEPS + 1):
        offer_tools = step < MAX_STEPS
        text, calls = [], []
        async for event in chat.stream(messages, list(schemas) if offer_tools else None):
            if isinstance(event, TextDelta):
                # Turns stream into one answer: a turn's first text after an earlier
                # turn's text starts a new paragraph ("...for that trip.I couldn't",
                # 2026-12-01).
                if not text and shown and not shown[-1].isspace():
                    yield TextDelta("\n\n")
                    shown += "\n\n"
                text.append(event.text)
                shown += event.text
                yield event
            elif isinstance(event, ToolCall):
                calls.append(event)
            elif isinstance(event, Usage):
                input_tokens += event.input_tokens
                output_tokens += event.output_tokens
            else:
                yield event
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
            outcome = await session.execute(call.name, call.arguments)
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
