"""Tracing with OpenTelemetry, exported to Langfuse over OTLP [2026-12-03].

The code depends on the OpenTelemetry API only; Langfuse is one exporter target,
set here and nowhere else (M12): another OTLP backend means another endpoint and
headers, not new instrumentation.

What a trace holds (docs/agent/trace-contract.md):
- chat (agent, root): the user message, the reply language, the final answer,
  the end reason, the request id that the log and the debug drawer also show.
- router (generation): the Gemini Decisions request and answer, input tokens.
- llm turn N (generation): the full messages sent, the tools offered, the text
  or tool calls returned, tokens, provider and model.
- tool plan_trip (tool): arguments, status, the model's view, the cards' text.
  - google routes (span): status, route count, retries. Never the response body,
    the route geometry or any header: Google's terms limit storing its content,
    and the key travels in a header.
  - snapshot lookup (span): each leg's match status and the snapshot date.
Every LLM call is a span, the router's included, or the cost a trace shows is
too low (M13). Traces are business data sent to a third party; the project keeps
them 30 days.

Attribute names follow the OTel GenAI conventions (gen_ai.*) and OpenInference
(input.value, output.value, openinference.span.kind), which Langfuse maps; the
langfuse.observation.type attribute picks the observation type Langfuse shows,
since it does not map OpenInference span kinds to types.

Spans that stay open across `yield` (the root, each LLM turn) are started with an
explicit parent and never attached to the current context: a context attached in
an async generator and detached after a yield, or from the task that closes it,
breaks. Spans around a plain await (router, tool) are attached as usual.
"""

import base64
import json
import logging
from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Span, Status, StatusCode

log = logging.getLogger(__name__)

TRACER = trace.get_tracer("agent_service")
LANGFUSE_US = "https://us.cloud.langfuse.com"
# Large enough for the full message list of a turn (system prompt, history, tool
# results); a longer value is cut and says so (M4).
MAX_ATTRIBUTE_CHARS = 32_000

# Span kind -> (OpenInference kind, Langfuse observation type).
_KINDS = {
    "agent": ("AGENT", "agent"),
    "llm": ("LLM", "generation"),
    "tool": ("TOOL", "tool"),
    "chain": ("CHAIN", "chain"),
    "span": ("CHAIN", "span"),
}


def setup(public_key: str, secret_key: str, base_url: str, environment: str) -> object:
    """Starts exporting spans; returns the provider, to shut down on exit."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    auth = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    exporter = OTLPSpanExporter(
        endpoint=f"{base_url.rstrip('/')}/api/public/otel/v1/traces",
        # The ingestion-version header makes spans show at once instead of
        # up to ten minutes later.
        headers={"Authorization": f"Basic {auth}", "x-langfuse-ingestion-version": "4"},
    )
    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": "agent-service", "deployment.environment.name": environment}
        )
    )
    # Batched and sent from a background thread: tracing never blocks a request (M10).
    provider.add_span_processor(BatchSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    log.info("tracing to %s (environment %s)", base_url, environment)
    return provider


def text(value: object) -> str:
    """An attribute value: strings as they are, anything else as JSON, cut to the
    budget with a visible marker."""
    out = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(out) > MAX_ATTRIBUTE_CHARS:
        cut = len(out) - MAX_ATTRIBUTE_CHARS
        out = f"{out[:MAX_ATTRIBUTE_CHARS]}... [cut {cut} chars]"
    return out


def start(
    name: str,
    kind: str,
    parent: Context | None = None,
    attributes: Mapping[str, object] | None = None,
) -> Span:
    """A span not attached to the current context (see the module docstring)."""
    span = TRACER.start_span(name, context=parent)
    mark(span, kind, attributes)
    return span


def mark(span: Span, kind: str, attributes: Mapping[str, object] | None = None) -> None:
    openinference, langfuse = _KINDS[kind]
    span.set_attribute("openinference.span.kind", openinference)
    span.set_attribute("langfuse.observation.type", langfuse)
    for key, value in (attributes or {}).items():
        if value is not None:
            span.set_attribute(key, value if isinstance(value, bool | int | float) else text(value))


def io(span: Span, input: object = None, output: object = None) -> None:
    if input is not None:
        span.set_attribute("input.value", text(input))
    if output is not None:
        span.set_attribute("output.value", text(output))


def usage(span: Span, input_tokens: int | None, output_tokens: int | None) -> None:
    if input_tokens is not None:
        span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
    if output_tokens is not None:
        span.set_attribute("gen_ai.usage.output_tokens", output_tokens)


def fail(span: Span, reason: str) -> None:
    span.set_status(Status(StatusCode.ERROR, reason))


def context_of(span: Span) -> Context:
    return trace.set_span_in_context(span)


def trace_id(span: Span) -> str | None:
    """The span's trace id as Langfuse shows it (32 hex characters), or None when
    tracing is off: a span from the no-op provider has no valid id [2026-12-07]."""
    context = span.get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None
