"""Scope router against a mocked Decisions API endpoint (no network)."""

import json

import httpx
import pytest

from agent_service.config import Settings
from agent_service.router import (
    MAX_MESSAGE_CHARS,
    RouterUnavailable,
    ScopeQuestion,
    ScopeRouter,
)

QUESTION = ScopeQuestion.load()
SETTINGS = Settings(
    gemini_api_key="test-key",
    router_model="gemini-decision-1",
    router_timeout_s=5,
    scope_threshold=0.5,
    siliconflow_api_key="test",
    siliconflow_base_url="https://llm.test/v1",
    llm_model="m",
    llm_free_model="",
    llm_timeout_s=5,
)


def answer(**probabilities):
    full = {option: 0.0 for option in QUESTION.options} | probabilities
    choice = max(full, key=full.get)
    return {
        "answers": {
            "intent": {"type": "choice", "choice": choice, "confidence": 0.9, "probabilities": full}
        }
    }


def router(handler):
    return ScopeRouter(SETTINGS, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def responding(status=200, payload=None, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(json.loads(request.content))
        return httpx.Response(status, json=payload or {})

    return handler


def sequence(*steps):
    """Answers the n-th request with steps[n]: a status code, a payload or an exception."""
    calls = []

    def handler(request):
        step = steps[len(calls)]
        calls.append(request)
        if isinstance(step, Exception):
            raise step
        if isinstance(step, int):
            return httpx.Response(step, json={})
        return httpx.Response(200, json=step)

    return handler, calls


async def test_in_scope_sums_the_in_scope_options():
    decision = await router(
        responding(payload=answer(transit=0.3, smalltalk=0.25, unrelated=0.45))
    ).classify("hi")
    assert decision.p_in_scope == pytest.approx(0.55)
    assert decision.in_scope


async def test_below_the_threshold_is_out_of_scope():
    decision = await router(responding(payload=answer(unrelated=0.9, transit=0.1))).classify("x")
    assert not decision.in_scope and decision.p_in_scope == pytest.approx(0.1)


async def test_exactly_at_the_threshold_is_in_scope():
    decision = await router(responding(payload=answer(transit=0.5, unrelated=0.5))).classify("x")
    assert decision.in_scope


@pytest.mark.parametrize("status", [400, 401, 403, 429])
async def test_client_errors_fail_closed_without_a_retry(status):
    handler, calls = sequence(status, answer(transit=1.0))
    with pytest.raises(RouterUnavailable) as raised:
        await router(handler).classify("99 路晚点吗")
    assert raised.value.reason == f"HTTP {status}" and len(calls) == 1


async def test_a_server_error_is_retried_once_then_fails_closed():
    handler, calls = sequence(503, 500)
    with pytest.raises(RouterUnavailable) as raised:
        await router(handler).classify("x")
    assert raised.value.reason == "HTTP 500" and len(calls) == 2


async def test_a_server_error_then_an_answer_is_a_decision():
    handler, calls = sequence(502, answer(transit=0.9, unrelated=0.1))
    decision = await router(handler).classify("x")
    assert decision.in_scope and len(calls) == 2


async def test_a_timeout_fails_closed_without_a_retry():
    handler, calls = sequence(httpx.ReadTimeout("slow"), answer(transit=1.0))
    with pytest.raises(RouterUnavailable) as raised:
        await router(handler).classify("x")
    assert raised.value.reason == "ReadTimeout" and len(calls) == 1


async def test_an_answer_outside_the_contract_fails_closed():
    payload = {"answers": {"intent": {"probabilities": {"transit": 1.0}}}}
    with pytest.raises(RouterUnavailable) as raised:
        await router(responding(payload=payload)).classify("x")
    assert raised.value.reason == "RouterContractError"


async def test_the_request_carries_the_shared_question_and_a_cut_message():
    seen, headers = [], []

    def handler(request):
        headers.append(request.headers)
        return responding(payload=answer(transit=1.0), seen=seen)(request)

    await router(handler).classify("a" * 5000)
    (body,), (sent,) = seen, headers
    assert sent["x-goog-api-key"] == "test-key" and "authorization" not in sent
    assert set(body) == {"model", "input", "questions"}
    assert body["model"] == "gemini-decision-1"
    assert json.loads(body["input"]) == {"message": "a" * MAX_MESSAGE_CHARS}
    assert set(body["questions"]["intent"]["criteria"]) == QUESTION.options


async def test_the_api_error_code_is_kept_and_nothing_else_of_the_body():
    payload = {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": "user text"}}
    with pytest.raises(RouterUnavailable) as raised:
        await router(responding(status=429, payload=payload)).classify("x")
    assert raised.value.reason == "HTTP 429 RESOURCE_EXHAUSTED"


async def test_a_safety_block_is_an_out_of_scope_decision_not_an_outage():
    payload = {"error": {"code": "safety", "message": "Request blocked due to safety violations"}}
    decision = await router(responding(status=400, payload=payload)).classify("x")
    assert not decision.in_scope and decision.choice == "safety_blocked"
