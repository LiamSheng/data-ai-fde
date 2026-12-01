"""The agent loop against a scripted model: one invariant per test."""

import json

from agent_service import agent_loop
from agent_service.agent_loop import MAX_STEPS, ToolFinished, ToolStarted
from agent_service.llm import TextDelta, ToolCall, Usage
from agent_service.tools import ToolOutcome


class ScriptedChat:
    """Plays one scripted turn per stream() call and records what it was offered."""

    def __init__(self, turns):
        self.turns, self.offered, self.seen = list(turns), [], []

    async def stream(self, messages, tools=None):
        self.offered.append(tools)
        self.seen.append([dict(m) for m in messages])
        for event in self.turns.pop(0):
            yield event


class FakeSession:
    def __init__(self, status="ok", content='{"status":"ok"}'):
        self.calls, self.status, self.content = [], status, content

    async def execute(self, name, arguments):
        self.calls.append((name, arguments))
        return ToolOutcome(self.status, self.content, ms=5)


SCHEMAS = [{"type": "function", "function": {"name": "plan_trip"}}]
CALL = ToolCall("c1", "plan_trip", json.dumps({"origin": "A", "destination": "B"}))


async def run(chat, session):
    messages = [{"role": "user", "content": "A to B?"}]
    events = [e async for e in agent_loop.run(chat, session, SCHEMAS, messages)]
    return events, messages


async def test_a_tool_result_goes_back_to_the_model_before_it_answers():
    chat = ScriptedChat([[CALL, Usage(100, 10)], [TextDelta("Take the 99."), Usage(300, 20)]])
    session = FakeSession()
    events, messages = await run(chat, session)
    assert session.calls == [("plan_trip", CALL.arguments)]
    assert [type(e) for e in events] == [ToolStarted, ToolFinished, TextDelta, Usage]
    assert events[-1] == Usage(400, 30)  # every turn's tokens, not the last one's
    assistant, tool = messages[1], messages[2]
    assert assistant["tool_calls"][0]["id"] == "c1" and assistant["content"] is None
    assert tool == {"role": "tool", "tool_call_id": "c1", "content": '{"status":"ok"}'}
    assert chat.seen[1][-1] == tool  # the second turn saw the result


async def test_the_loop_always_ends_with_a_turn_without_tools():
    """A model that never stops calling tools still gets one last turn, without them."""
    chat = ScriptedChat([[CALL]] * MAX_STEPS + [[TextDelta("Here is what I found.")]])
    session = FakeSession()
    events, _ = await run(chat, session)
    assert len(session.calls) == MAX_STEPS
    assert chat.offered[:MAX_STEPS] == [SCHEMAS] * MAX_STEPS and chat.offered[-1] is None
    assert events[-1] == TextDelta("Here is what I found.")


async def test_a_failed_tool_is_reported_to_the_model_not_raised():
    error = '{"status":"error","message":"route search failed (HTTP 503)"}'
    chat = ScriptedChat([[CALL], [TextDelta("The route search did not work.")]])
    events, messages = await run(chat, FakeSession(status="error", content=error))
    finished = next(e for e in events if isinstance(e, ToolFinished))
    assert finished.status == "error" and messages[2]["content"] == error


async def test_text_before_a_tool_call_is_streamed_and_kept_in_the_history():
    chat = ScriptedChat([[TextDelta("Let me look."), CALL], [TextDelta("Done.")]])
    events, messages = await run(chat, FakeSession())
    assert events[0] == TextDelta("Let me look.")
    assert messages[1]["content"] == "Let me look."


async def test_text_from_two_turns_is_two_paragraphs_not_one_run_on_word():
    chat = ScriptedChat([[TextDelta("Looking that up."), CALL], [TextDelta("Take the 99.")]])
    events, messages = await run(chat, FakeSession())
    text = "".join(e.text for e in events if isinstance(e, TextDelta))
    assert text == "Looking that up.\n\nTake the 99."
    assert messages[1]["content"] == "Looking that up."  # the history keeps each turn's own text
