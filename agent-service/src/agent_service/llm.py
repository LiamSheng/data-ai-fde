"""Streaming chat completions over OpenAI-compatible providers, tried in order.

Tiers (M12): Experiential's free pool first, when LLM_FREE_MODEL is set, then
SiliconFlow. Both speak the OpenAI API, so a tier is a base URL, a key and a
model id; nothing else in the service knows which provider answered, except
through the events this module yields.

Fallback happens only *before the first output*: text, or [2026-11-30] a tool
call. A provider that fails after it has streamed part of an answer is not
replaced: the next provider would start a different answer, and the user would
see two half-answers glued together. That case ends the stream with
LLMStreamInterrupted, and the caller reports it (M1).

One stream() call is one model turn. Tool calls arrive in fragments (an id and a
name, then the arguments a few characters at a time); the provider assembles
them and yields each complete ToolCall after the turn ends, so the agent loop
never sees half an argument string.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass

import openai

from agent_service.config import EXPERIENTIAL_BASE_URL, Settings


class ProviderError(RuntimeError):
    """One provider failed; `reason` is short and safe to show (no bodies, no keys)."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class LLMUnavailable(RuntimeError):
    """Every tier failed before producing text."""

    def __init__(self, attempts: list[tuple[str, str]]):
        super().__init__("; ".join(f"{name}: {reason}" for name, reason in attempts))
        self.attempts = attempts


class LLMStreamInterrupted(RuntimeError):
    """A provider failed after it had started answering."""


@dataclass(frozen=True)
class ProviderSelected:
    name: str
    model: str
    # Why earlier tiers were skipped, as (tier, reason); empty on the first tier.
    skipped: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int


@dataclass(frozen=True)
class ToolCall:
    """One complete tool call from a model turn; `arguments` is the raw JSON text."""

    id: str
    name: str
    arguments: str


LLMEvent = ProviderSelected | TextDelta | Usage | ToolCall


class ToolCallAssembler:
    """Joins streamed tool-call fragments, keyed by their index in the turn."""

    def __init__(self):
        self._calls: dict[int, dict] = {}

    def add(self, fragments) -> None:
        for fragment in fragments or ():
            call = self._calls.setdefault(fragment.index, {"id": "", "name": "", "arguments": ""})
            if fragment.id:
                call["id"] = fragment.id
            function = fragment.function
            if function is not None:
                if function.name:
                    call["name"] += function.name
                if function.arguments:
                    call["arguments"] += function.arguments

    def calls(self) -> list[ToolCall]:
        complete = []
        for index in sorted(self._calls):
            call = self._calls[index]
            if not call["id"] or not call["name"]:
                # A call without an id or a name cannot be answered: the model could
                # not match the result to it. Fail the turn rather than drop it.
                raise ProviderError("incomplete tool call")
            complete.append(ToolCall(call["id"], call["name"], call["arguments"] or "{}"))
        return complete


class OpenAICompatibleProvider:
    def __init__(self, name: str, base_url: str, api_key: str, model: str, timeout_s: float):
        self.name, self.model = name, model
        # Retries are ours to decide (the next tier), not the SDK's: it would retry a
        # 429 with backoff while the user waits.
        self._client = openai.AsyncOpenAI(
            base_url=base_url, api_key=api_key, timeout=timeout_s, max_retries=0
        )

    async def stream(
        self, messages: Sequence[dict], tools: Sequence[dict] | None = None
    ) -> AsyncIterator[TextDelta | Usage | ToolCall]:
        try:
            response = await self._client.chat.completions.create(
                model=self.model,
                messages=list(messages),
                stream=True,
                stream_options={"include_usage": True},
                **({"tools": list(tools)} if tools else {}),
            )
            usage = None
            assembler = ToolCallAssembler()
            async for chunk in response:
                if chunk.choices:
                    delta = chunk.choices[0].delta
                    if delta.content:
                        yield TextDelta(delta.content)
                    assembler.add(delta.tool_calls)
                # SiliconFlow repeats a running total on every chunk; others send it
                # once at the end. Keep the last one and report it once.
                if chunk.usage:
                    usage = Usage(chunk.usage.prompt_tokens, chunk.usage.completion_tokens)
            for call in assembler.calls():
                yield call
            if usage:
                yield usage
        except openai.APIStatusError as error:
            raise ProviderError(f"HTTP {error.status_code}") from None
        except openai.APIError as error:
            raise ProviderError(type(error).__name__) from None


class FallbackChat:
    def __init__(self, providers: Sequence):
        if not providers:
            raise ValueError("at least one provider is required")
        self._providers = list(providers)

    @classmethod
    def from_settings(cls, settings: Settings) -> "FallbackChat":
        tiers = []
        if settings.llm_free_model:
            tiers.append(
                OpenAICompatibleProvider(
                    "experiential-free",
                    EXPERIENTIAL_BASE_URL,
                    settings.explabs_api_key,
                    settings.llm_free_model,
                    settings.llm_timeout_s,
                )
            )
        tiers.append(
            OpenAICompatibleProvider(
                "siliconflow",
                settings.siliconflow_base_url,
                settings.siliconflow_api_key,
                settings.llm_model,
                settings.llm_timeout_s,
            )
        )
        return cls(tiers)

    async def stream(
        self, messages: Sequence[dict], tools: Sequence[dict] | None = None
    ) -> AsyncIterator[LLMEvent]:
        skipped: list[tuple[str, str]] = []
        for provider in self._providers:
            # "Started" means output left this turn: text the user saw, or a tool
            # call the loop will act on. Usage before it does not count.
            started = False
            try:
                async for event in provider.stream(messages, tools):
                    if isinstance(event, TextDelta | ToolCall) and not started:
                        started = True
                        yield ProviderSelected(provider.name, provider.model, tuple(skipped))
                    if started:
                        yield event
                if not started:
                    # An empty answer is a failure too, not a silent blank reply.
                    raise ProviderError("empty response")
                return
            except ProviderError as error:
                if started:
                    raise LLMStreamInterrupted(f"{provider.name}: {error.reason}") from None
                skipped.append((provider.name, error.reason))
        raise LLMUnavailable(skipped)
