"""Scope router against a mocked Clef endpoint (no network)."""

import json

import httpx
import pytest

from agent_service.config import Settings
from agent_service.router import MAX_MESSAGE_CHARS, ScopeQuestion, ScopeRouter

QUESTION = ScopeQuestion.load()
SETTINGS = Settings(
    explabs_api_key="test",
    router_model="clef:free",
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


async def test_in_scope_sums_the_in_scope_options():
    decision = await router(
        responding(payload=answer(transit=0.3, smalltalk=0.25, unrelated=0.45))
    ).classify("hi")
    assert decision.source == "clef"
    assert decision.p_in_scope == pytest.approx(0.55)
    assert decision.in_scope


async def test_below_the_threshold_is_out_of_scope():
    decision = await router(responding(payload=answer(unrelated=0.9, transit=0.1))).classify("x")
    assert not decision.in_scope and decision.p_in_scope == pytest.approx(0.1)


async def test_exactly_at_the_threshold_is_in_scope():
    decision = await router(responding(payload=answer(transit=0.5, unrelated=0.5))).classify("x")
    assert decision.in_scope


@pytest.mark.parametrize("status", [429, 403, 500])
async def test_http_errors_fail_open_and_say_why(status):
    decision = await router(responding(status=status)).classify("99 路晚点吗")
    assert decision.in_scope and decision.source == "fallback"
    assert decision.error == f"HTTP {status}" and decision.p_in_scope is None


async def test_a_timeout_fails_open():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    decision = await router(handler).classify("x")
    assert decision.source == "fallback" and decision.error == "ReadTimeout"


async def test_an_answer_outside_the_contract_fails_open():
    payload = {"answers": {"intent": {"probabilities": {"transit": 1.0}}}}
    decision = await router(responding(payload=payload)).classify("x")
    assert decision.source == "fallback" and decision.error == "RouterContractError"


async def test_the_request_carries_the_shared_question_and_a_cut_message():
    seen = []
    await router(responding(payload=answer(transit=1.0), seen=seen)).classify("a" * 5000)
    (body,) = seen
    assert body["model"] == "clef:free"
    assert len(body["state"]["message"]) == MAX_MESSAGE_CHARS
    assert set(body["questions"]["intent"]["criteria"]) == QUESTION.options
    assert not any(key.startswith("_") for key in body)
