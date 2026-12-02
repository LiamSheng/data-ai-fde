"""/api/chat event stream with fake router and LLM (no network)."""

import json

import httpx
import pytest

from agent_service import replies
from agent_service.app import MAX_HISTORY_MESSAGES, create_app
from agent_service.llm import (
    LLMStreamInterrupted,
    LLMUnavailable,
    ProviderSelected,
    TextDelta,
    ToolCall,
    Usage,
)
from agent_service.router import RouterDecision, RouterUnavailable
from agent_service.tools import ToolOutcome


class FakeRouter:
    def __init__(self, in_scope=True, unavailable=None, broken=False):
        self.in_scope, self.unavailable, self.broken = in_scope, unavailable, broken

    async def classify(self, message):
        if self.broken:
            raise RuntimeError("bug")
        if self.unavailable:
            raise RouterUnavailable(self.unavailable, 0.02)
        p = 0.9 if self.in_scope else 0.1
        return RouterDecision(in_scope=self.in_scope, latency_s=0.01, p_in_scope=p)


class FakeChat:
    def __init__(self, events=(), error=None):
        self.events, self.error, self.calls = list(events), error, []

    async def stream(self, messages, tools=None):
        self.calls.append(messages)
        for event in self.events:
            yield event
        if self.error:
            raise self.error


async def post(router, chat, tools=None, **body):
    app = create_app(router=router, chat=chat, tools=tools)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.post("/api/chat", json=body)
    return response


def events(response):
    parsed = []
    for block in response.text.strip().split("\n\n"):
        name, data = block.split("\n")
        parsed.append((name.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return parsed


ANSWER = [ProviderSelected("siliconflow", "m"), TextDelta("Hi"), TextDelta("!"), Usage(5, 2)]


async def test_an_in_scope_message_streams_router_provider_text_usage_done():
    response = await post(FakeRouter(), FakeChat(ANSWER), message="99 路晚点吗")
    assert response.headers["content-type"].startswith("text/event-stream")
    names = [name for name, _ in events(response)]
    assert names == ["meta", "router", "provider", "delta", "delta", "usage", "done"]
    assert events(response)[-1][1] == {"reason": "answered"}


async def test_out_of_scope_gets_the_fixed_reply_in_the_users_language_without_the_llm():
    chat = FakeChat(ANSWER)
    response = await post(FakeRouter(in_scope=False), chat, message="讲个笑话")
    parsed = events(response)
    assert [name for name, _ in parsed] == ["meta", "router", "delta", "done"]
    assert parsed[2][1]["text"] == replies.OUT_OF_SCOPE["zh"]
    assert parsed[-1][1] == {"reason": "out_of_scope"} and chat.calls == []


async def test_without_a_router_decision_the_llm_is_never_called():
    """The core invariant of the scope gate: it fails closed."""
    chat = FakeChat(ANSWER)
    response = await post(FakeRouter(unavailable="HTTP 429"), chat, message="99 路晚点吗")
    parsed = events(response)
    assert [name for name, _ in parsed] == ["meta", "router", "error", "done"]
    assert parsed[1][1]["source"] == "unavailable" and parsed[1][1]["in_scope"] is None
    assert parsed[1][1]["error"] == "HTTP 429"
    assert parsed[2][1] == {"code": "router_unavailable", "message": replies.UNAVAILABLE["zh"]}
    assert parsed[-1][1] == {"reason": "error"} and chat.calls == []


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (LLMUnavailable([("siliconflow", "HTTP 500")]), "llm_unavailable"),
        (LLMStreamInterrupted("siliconflow: ReadTimeout"), "interrupted"),
    ],
)
async def test_llm_failures_end_with_an_error_and_done(error, code):
    response = await post(FakeRouter(), FakeChat(ANSWER[:2], error=error), message="hi")
    parsed = events(response)
    assert parsed[-2][0] == "error" and parsed[-2][1]["code"] == code
    assert parsed[-1] == ("done", {"reason": "error"})


async def test_an_unexpected_bug_still_ends_the_stream_without_its_details():
    response = await post(FakeRouter(broken=True), FakeChat(), message="hi")
    parsed = events(response)
    assert parsed[-2][0] == "error" and parsed[-2][1]["code"] == "internal"
    assert "bug" not in response.text and parsed[-1][0] == "done"


async def test_the_llm_sees_the_system_prompt_recent_history_and_the_message():
    chat = FakeChat(ANSWER)
    history = [{"role": "user", "content": f"q{n}"} for n in range(15)]
    await post(FakeRouter(), chat, message="now", history=history)
    (messages,) = chat.calls
    assert messages[0]["role"] == "system"
    assert [m["content"] for m in messages[1:-1]] == [f"q{n}" for n in range(5, 15)]
    assert len(messages[1:-1]) == MAX_HISTORY_MESSAGES and messages[-1]["content"] == "now"


async def test_an_empty_message_is_rejected():
    response = await post(FakeRouter(), FakeChat(), message="")
    assert response.status_code == 422


async def test_the_reply_follows_the_current_message_after_a_switch_to_chinese():
    chat = FakeChat(ANSWER)
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "Hello"}]
    response = await post(FakeRouter(in_scope=False), chat, message="讲个笑话", history=history)
    assert dict(events(response))["delta"]["text"] == replies.OUT_OF_SCOPE["zh"]


async def test_the_reply_follows_the_current_message_after_a_switch_to_english():
    """The 2026-12-01 report: an English question after a Chinese start got Chinese."""
    chat = FakeChat(ANSWER)
    history = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "你好"}]
    await post(FakeRouter(), chat, message="Is the 99 late?", history=history)
    (messages,) = chat.calls
    assert "Answer in English" in messages[0]["content"]


def test_language_is_chinese_only_with_chinese_characters():
    assert replies.language("99 路晚点吗") == "zh"
    assert replies.language("Is the 99 late?") == "en"


class OneTool:
    """Tools stand-in: one schema, every call answered ok, with a fixed clock."""

    schemas = [{"type": "function", "function": {"name": "plan_trip"}}]

    def __init__(self, display=None, cards=None):
        self.executed, self.display, self.cards, self.langs = [], display, cards, []

    def now(self):
        from datetime import datetime

        from agent_service.trip_plan import VANCOUVER

        return datetime(2026, 12, 1, 7, 30, tzinfo=VANCOUVER)

    def new_request(self, lang="en"):
        tools = self
        self.langs.append(lang)

        class Session:
            async def execute(self, name, arguments):
                tools.executed.append(name)
                return ToolOutcome(
                    "ok", '{"status":"ok"}', ms=7, display=tools.display, cards=tools.cards
                )

        return Session()


class TurnsChat:
    def __init__(self, turns):
        self.turns, self.prompts = list(turns), []

    async def stream(self, messages, tools=None):
        self.prompts.append(messages[0]["content"])
        for event in self.turns.pop(0):
            yield event


async def test_a_tool_call_streams_start_and_end_events_then_the_answer():
    chat = TurnsChat(
        [
            [ProviderSelected("siliconflow", "m"), ToolCall("c1", "plan_trip", "{}")],
            [ProviderSelected("siliconflow", "m"), TextDelta("Take the 99.")],
        ]
    )
    tools = OneTool()
    response = await post(FakeRouter(), chat, tools, message="How do I get to UBC?")
    parsed = events(response)
    names = [name for name, _ in parsed]
    assert names == ["meta", "router", "provider", "tool", "tool", "provider", "delta", "done"]
    start, end = parsed[3][1], parsed[4][1]
    assert start == {"phase": "start", "id": "c1", "name": "plan_trip"}
    assert end == {
        "phase": "end",
        "id": "c1",
        "name": "plan_trip",
        "status": "ok",
        "ms": 7,
        "args": None,
    }
    assert tools.executed == ["plan_trip"] and parsed[-1][1] == {"reason": "answered"}
    # The model is told the local time, to turn "tomorrow at 8" into depart_at.
    assert "Tuesday 2026-12-01 07:30" in chat.prompts[0]


async def test_out_of_scope_never_reaches_the_tools():
    tools = OneTool()
    response = await post(FakeRouter(in_scope=False), TurnsChat([]), tools, message="tell a joke")
    assert events(response)[-1][1] == {"reason": "out_of_scope"} and tools.executed == []


async def test_route_geometry_goes_to_the_page_after_the_tool_and_never_to_the_model():
    display = {"routes": [{"number": 1, "steps": [{"mode": "WALK", "polyline": "xyz"}]}]}
    chat = TurnsChat([[ToolCall("c1", "plan_trip", "{}")], [TextDelta("1. Take the 99.")]])
    response = await post(FakeRouter(), chat, OneTool(display), message="How do I get to UBC?")
    parsed = events(response)
    names = [name for name, _ in parsed]
    assert names[names.index("tool") : names.index("tool") + 3] == ["tool", "tool", "map"]
    assert parsed[names.index("map")][1] == display


async def test_route_cards_go_to_the_page_in_the_reply_language_and_never_to_the_model():
    """[2026-12-02] The cards are what the user reads; the model sees only its view."""
    cards = {"routes": [{"number": 1, "title": "路线 1"}], "history": "（已向用户展示）"}
    chat = TurnsChat([[ToolCall("c1", "plan_trip", "{}")], [TextDelta("选路线 1。")]])
    tools = OneTool(cards=cards)
    response = await post(FakeRouter(), chat, tools, message="去 UBC 怎么走？")
    parsed = events(response)
    names = [name for name, _ in parsed]
    assert names[names.index("tool") : names.index("tool") + 3] == ["tool", "tool", "cards"]
    assert parsed[names.index("cards")][1] == cards and tools.langs == ["zh"]
    assert "路线 1" not in "".join(chat.prompts)
