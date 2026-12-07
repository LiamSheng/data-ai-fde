"""The answer eval's checks as Langfuse scores (evals/langfuse_scores.py), and the
trace id the service sends so the eval can find its trace."""

import json
import sys
from pathlib import Path

import httpx
from opentelemetry import trace
from test_telemetry import chat_with_one_tool_call, real_tools, run_request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import langfuse_scores  # noqa: E402

from agent_service import telemetry  # noqa: E402

TRACE = "0af7651916cd43dd8448eb211c80319c"
VERSION = {"commit": "abc123", "dirty": False}


def make(graded):
    return langfuse_scores.bodies(
        TRACE, graded, case_id="c1", run=2, version=VERSION, prompt_sha256="p1"
    )


def test_one_boolean_score_per_check_plus_the_whole_run():
    scores = make({"figures": [], "winner": ["named route 2, expected route 1"]})
    by_name = {s["name"]: s for s in scores}
    assert set(by_name) == {"eval.figures", "eval.winner", "eval.passed"}
    assert by_name["eval.figures"]["value"] == 1.0
    assert by_name["eval.figures"]["comment"] is None
    assert by_name["eval.winner"]["value"] == 0.0
    assert by_name["eval.winner"]["comment"] == "named route 2, expected route 1"
    assert by_name["eval.passed"] == {**by_name["eval.passed"], "value": 0.0}
    assert by_name["eval.passed"]["comment"] == "failed: winner"
    for score in scores:
        assert score["traceId"] == TRACE
        assert score["dataType"] == "BOOLEAN"
        assert score["environment"] == "eval"
        assert score["metadata"] == {
            "case": "c1",
            "run": 2,
            "commit": "abc123",
            "dirty": False,
            "system_prompt_sha256": "p1",
        }


def test_a_clean_run_passes():
    passed = {s["name"]: s for s in make({"figures": [], "language": []})}["eval.passed"]
    assert passed["value"] == 1.0 and passed["comment"] is None


def test_ids_are_stable_so_posting_again_updates_instead_of_duplicating():
    first, again = make({"figures": []}), make({"figures": ["x"]})
    assert [s["id"] for s in first] == [s["id"] for s in again]
    assert len({s["id"] for s in first}) == len(first)


def test_a_long_comment_is_cut_and_says_so():
    score = make({"figures": ["x" * 5000]})[0]
    assert len(score["comment"]) < 1100 and score["comment"].endswith("[cut]")


async def test_post_sends_basic_auth_and_reports_failures_without_raising():
    seen = []

    def handler(request):
        seen.append(request)
        body = json.loads(request.content)
        return httpx.Response(500 if body["name"] == "eval.winner" else 200, json={})

    scores = make({"figures": [], "winner": ["x"]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        problems = await langfuse_scores.post(client, "https://lf.test/", "pk", "sk", scores)
    assert len(seen) == 3
    assert all(str(r.url) == "https://lf.test/api/public/scores" for r in seen)
    assert all(r.headers["authorization"].startswith("Basic ") for r in seen)
    assert problems == [f"eval.winner on {TRACE}: HTTP 500"]


async def test_a_network_error_is_reported_too():
    def handler(request):
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        problems = await langfuse_scores.post(client, "https://lf.test", "pk", "sk", make({}))
    assert problems == [f"eval.passed on {TRACE}: ConnectError"]


async def test_meta_carries_the_trace_id_of_the_requests_root_span(spans):
    response = await run_request(chat_with_one_tool_call(), real_tools())
    meta = json.loads(response.text.split("\n\n")[0].split("\n")[1].removeprefix("data: "))
    root = next(s for s in spans.get_finished_spans() if s.name == "chat")
    assert meta["trace_id"] == format(root.context.trace_id, "032x")
    assert meta["request_id"] == root.attributes["transit.request_id"]


def test_no_trace_id_when_tracing_is_off():
    assert telemetry.trace_id(trace.INVALID_SPAN) is None
