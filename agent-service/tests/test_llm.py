"""LLM tier fallback (fake providers) and the OpenAI-compatible adapter (mocked HTTP)."""

import json

import httpx
import openai
import pytest

from agent_service.llm import (
    FallbackChat,
    LLMStreamInterrupted,
    LLMUnavailable,
    OpenAICompatibleProvider,
    ProviderError,
    ProviderSelected,
    TextDelta,
    Usage,
)

MESSAGES = [{"role": "user", "content": "99 路晚点吗？"}]


class Fake:
    def __init__(self, name, script):
        self.name, self.model, self.script = name, f"{name}-model", script

    async def stream(self, messages, tools=None):
        for step in self.script:
            if isinstance(step, Exception):
                raise step
            yield step


async def collect(chat):
    return [event async for event in chat.stream(MESSAGES)]


async def test_the_first_tier_answers():
    events = await collect(FallbackChat([Fake("free", [TextDelta("a"), TextDelta("b")])]))
    assert events == [ProviderSelected("free", "free-model"), TextDelta("a"), TextDelta("b")]


async def test_a_failure_before_any_text_moves_to_the_next_tier_and_says_why():
    chat = FallbackChat(
        [Fake("free", [ProviderError("HTTP 429")]), Fake("paid", [TextDelta("ok")])]
    )
    events = await collect(chat)
    assert events[0] == ProviderSelected("paid", "paid-model", (("free", "HTTP 429"),))
    assert events[1:] == [TextDelta("ok")]


async def test_an_empty_answer_counts_as_a_failure():
    chat = FallbackChat([Fake("free", []), Fake("paid", [TextDelta("ok")])])
    events = await collect(chat)
    assert events[0].skipped == (("free", "empty response"),)


async def test_usage_before_any_text_does_not_count_as_started():
    # SiliconFlow sends running usage from the first chunk, before any text.
    chat = FallbackChat(
        [
            Fake("free", [Usage(10, 0), ProviderError("HTTP 500")]),
            Fake("paid", [TextDelta("ok")]),
        ]
    )
    events = await collect(chat)
    assert events[0] == ProviderSelected("paid", "paid-model", (("free", "HTTP 500"),))


async def test_usage_without_any_text_is_an_empty_answer():
    chat = FallbackChat([Fake("free", [Usage(10, 0)]), Fake("paid", [TextDelta("ok")])])
    events = await collect(chat)
    assert events[0].skipped == (("free", "empty response"),)


async def test_a_failure_after_text_is_not_papered_over_by_another_tier():
    chat = FallbackChat(
        [
            Fake("free", [TextDelta("half"), ProviderError("ReadTimeout")]),
            Fake("paid", [TextDelta("never")]),
        ]
    )
    events = []
    with pytest.raises(LLMStreamInterrupted, match="free: ReadTimeout"):
        async for event in chat.stream(MESSAGES):
            events.append(event)
    assert TextDelta("never") not in events


async def test_every_tier_failing_names_each_reason():
    chat = FallbackChat(
        [Fake("free", [ProviderError("HTTP 429")]), Fake("paid", [ProviderError("HTTP 500")])]
    )
    with pytest.raises(LLMUnavailable) as raised:
        await collect(chat)
    assert raised.value.attempts == [("free", "HTTP 429"), ("paid", "HTTP 500")]


def sse(*chunks):
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks] + ["data: [DONE]\n\n"]
    return "".join(lines).encode()


def chunk(content=None, usage=None):
    choices = [] if content is None else [{"index": 0, "delta": {"content": content}}]
    return {
        "id": "c",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "m",
        "choices": choices,
        "usage": usage,
    }


def provider(handler):
    adapter = OpenAICompatibleProvider("p", "https://llm.test/v1", "key", "m", 5)
    adapter._client = openai.AsyncOpenAI(
        base_url="https://llm.test/v1",
        api_key="key",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return adapter


async def test_the_adapter_reports_running_usage_once_at_the_end():
    # The SiliconFlow shape seen on 2026-11-27: a running total on every chunk.
    body = sse(
        chunk(usage={"prompt_tokens": 7, "completion_tokens": 0}),
        chunk("你", usage={"prompt_tokens": 7, "completion_tokens": 1}),
        chunk("好", usage={"prompt_tokens": 7, "completion_tokens": 2}),
        chunk(usage={"prompt_tokens": 7, "completion_tokens": 2}),
    )

    def handler(request):
        sent = json.loads(request.content)
        assert sent["stream"] is True and sent["stream_options"] == {"include_usage": True}
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    events = [event async for event in provider(handler).stream(MESSAGES)]
    assert events == [TextDelta("你"), TextDelta("好"), Usage(7, 2)]


async def test_the_adapter_reports_a_rate_limit_without_the_body():
    def handler(request):
        return httpx.Response(429, json={"error": {"message": "secret detail"}})

    with pytest.raises(ProviderError) as raised:
        async for _ in provider(handler).stream(MESSAGES):
            pass
    assert raised.value.reason == "HTTP 429"
