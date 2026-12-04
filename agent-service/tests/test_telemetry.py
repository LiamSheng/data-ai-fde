"""The trace a request leaves (telemetry.py, docs/agent/trace-contract.md)."""

import json

import httpx
import pytest
from test_app import FakeRouter, TurnsChat
from test_router import SETTINGS, answer, router
from test_tools import B99, NOW, google, snapshot

from agent_service import telemetry
from agent_service.app import ChatRequest, create_app
from agent_service.app import answer as answer_stream
from agent_service.config import ConfigError, Settings
from agent_service.llm import ProviderSelected, TextDelta, ToolCall, Usage
from agent_service.routes_client import RoutesClient
from agent_service.tools import Tools

MAPS_KEY = "maps-secret-key-123"


def real_tools():
    payload = google([B99])

    def handler(request):
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Tools(snapshot(), RoutesClient(client, MAPS_KEY), {"plan_trip": 3}, lambda: NOW)


def chat_with_one_tool_call():
    call = json.dumps({"origin": "Commercial-Broadway", "destination": "UBC"})
    return TurnsChat(
        [
            [ProviderSelected("siliconflow", "m"), ToolCall("c1", "plan_trip", call), Usage(10, 2)],
            [ProviderSelected("siliconflow", "m"), TextDelta("Take route 1."), Usage(20, 3)],
        ]
    )


async def run_request(chat, tools):
    app = create_app(router=FakeRouter(), chat=chat, tools=tools)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.post("/api/chat", json={"message": "Commercial-Broadway to UBC?"})


async def test_a_request_is_one_tree_of_turns_and_tool_steps(spans):
    await run_request(chat_with_one_tool_call(), real_tools())
    by_name = {s.name: s for s in spans.get_finished_spans()}
    root = by_name["chat"]
    assert root.parent is None and root.attributes["langfuse.observation.type"] == "agent"
    for name in ("llm turn 1", "tool plan_trip", "llm turn 2"):
        assert by_name[name].parent.span_id == root.context.span_id, name
    for name in ("google routes", "snapshot lookup"):
        assert by_name[name].parent.span_id == by_name["tool plan_trip"].context.span_id, name
    turn = by_name["llm turn 2"]
    assert turn.attributes["langfuse.observation.type"] == "generation"
    assert turn.attributes["gen_ai.request.model"] == "m"
    assert turn.attributes["gen_ai.usage.input_tokens"] == 20
    # The turn's input is the full message list, the tool result included.
    assert '"role": "tool"' in turn.attributes["input.value"]
    assert root.attributes["output.value"] == "Take route 1."
    assert root.attributes["transit.reason"] == "answered"


async def test_no_key_and_no_google_geometry_reach_a_span(spans):
    """Google's terms limit storing its content; the key travels in a header."""
    await run_request(chat_with_one_tool_call(), real_tools())
    for span in spans.get_finished_spans():
        for value in span.attributes.values():
            text = str(value)
            assert MAPS_KEY not in text, span.name
            assert "encodedPolyline" not in text and "polyline" not in text, span.name


async def test_the_router_is_a_generation_with_its_tokens(spans):
    payload = answer(transit=0.9) | {"usage": {"total_input_tokens": 321}}
    await router(lambda request: httpx.Response(200, json=payload)).classify("Is the 99 late?")
    (span,) = [s for s in spans.get_finished_spans() if s.name == "router"]
    assert span.attributes["langfuse.observation.type"] == "generation"
    assert span.attributes["gen_ai.request.model"] == SETTINGS.router_model
    assert span.attributes["gen_ai.usage.input_tokens"] == 321
    assert SETTINGS.gemini_api_key not in json.dumps(dict(span.attributes))


async def test_a_closed_stream_still_ends_the_trace_as_cancelled(spans):
    """The client closing the stream (Stop, a closed tab) must not leave the trace open (M11)."""
    stream = answer_stream(
        FakeRouter(),
        chat_with_one_tool_call(),
        real_tools(),
        ChatRequest(message="Commercial-Broadway to UBC?"),
    )
    await anext(stream)  # meta
    await stream.aclose()
    (root,) = [s for s in spans.get_finished_spans() if s.name == "chat"]
    assert root.attributes["transit.reason"] == "cancelled"


def test_a_long_value_is_cut_and_says_so():
    out = telemetry.text("x" * (telemetry.MAX_ATTRIBUTE_CHARS + 5))
    assert out.endswith("... [cut 5 chars]")


@pytest.mark.parametrize(("public", "secret"), [("pk", ""), ("", "sk")])
def test_one_langfuse_key_without_the_other_stops_startup(monkeypatch, public, secret):
    for name, value in {
        "GEMINI_API_KEY": "g",
        "SILICONFLOW_API_KEY": "s",
        "GOOGLE_MAPS_API_KEY": "m",
        "LANGFUSE_PUBLIC_KEY": public,
        "LANGFUSE_SECRET_KEY": secret,
    }.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match="LANGFUSE"):
        Settings.from_env()
