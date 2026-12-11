"""Run the answer eval over answer_cases.yaml and report [2026-12-01].

    cd agent-service && op run --env-file=.env -- uv run python evals/run_answer_eval.py \
        [--case ID] [--repeat N]

What is real and what is fixed (M8: fix what the eval does not measure):
- real: the service's request path (create_app, system prompt, history, agent
  loop, tool execution, result shaping) and the LLM chain from the environment
  (FallbackChat.from_settings), so what is evaluated is what runs (M2);
- fixed: the scope router (always in scope; run_scope_eval.py measures it), the
  clock (answer_fixtures.NOW) and Google, answered from a hand-written fixture.

Each answer is checked against the tool results the model actually received
(answer_checks.py). Rows go to results/answer-<UTC time>.jsonl (git-ignored) with
the full answer and tool results, for the error analysis the counts cannot do.

[2026-12-02] Each row also records what produced it, because an LLM answer cannot
be reproduced and the prompt will change: the git commit (and whether the working
tree had changes), a hash of the system prompt, and every request sent to the
model -- the full message list, so a failing input can be replayed exactly. All
of it is fixture data; no key or Google content is in it.

[2026-12-07] With tracing on, each run's checks are also written to its Langfuse
trace as scores (langfuse_scores.py), after the spans are sent. A failed post is
printed and does not change the result.

[2026-12-11] A run that did not finish is graded on "ran" alone (grade()), so a
check's count is over the runs it could judge: "figures 30/30" with "ran 30/35"
means 5 runs were not judged, not that they passed.
"""

import argparse
import asyncio
import copy
import hashlib
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "src"))
sys.path.insert(0, str(HERE))
import answer_checks as checks  # noqa: E402
import langfuse_scores  # noqa: E402
from answer_fixtures import FIXTURES, NOW, snapshot  # noqa: E402

from agent_service import cards, telemetry  # noqa: E402
from agent_service.app import create_app  # noqa: E402
from agent_service.config import Settings  # noqa: E402
from agent_service.llm import FallbackChat  # noqa: E402
from agent_service.router import RouterDecision  # noqa: E402
from agent_service.tools import Tools, ToolSession  # noqa: E402
from agent_service.trip_plan import build_result  # noqa: E402


class RecordingChat:
    """Passes every call to the real chain and keeps what was sent."""

    def __init__(self, inner):
        self.inner, self.requests = inner, []

    async def stream(self, messages, tools=None):
        offered = None if tools is None else [t.get("function", t).get("name") for t in tools]
        self.requests.append({"messages": copy.deepcopy(list(messages)), "tools": offered})
        async for event in self.inner.stream(messages, tools):
            yield event


def code_version() -> dict:
    """The commit the eval ran at, and whether tracked agent-service files had changes."""

    def git(*args):
        result = subprocess.run(["git", *args], cwd=HERE, capture_output=True, text=True)
        return result.stdout.strip() if result.returncode == 0 else None

    # Tracked files only: untracked scratch (probes/) does not change what ran.
    status = git("status", "--porcelain", "--untracked-files=no", "--", str(HERE.parent))
    return {"commit": git("rev-parse", "HEAD"), "dirty": None if status is None else bool(status)}


def prompt_hash(requests: list[dict]) -> str | None:
    """sha256 of the first system message: the prompt version, with the clock fixed."""
    for request in requests:
        for message in request["messages"]:
            if message.get("role") == "system":
                return hashlib.sha256(message["content"].encode()).hexdigest()[:16]
    return None


def previous_turn(follow_up_of: dict, lang: str) -> list[dict]:
    """A prior turn as the chat client would send it: the question, then the answer
    with the route cards' history text appended (cards.history_text)."""
    result = build_result(FIXTURES[follow_up_of["fixture"]](), snapshot())
    answer = f"{follow_up_of['answer']}\n\n{cards.history_text(result, lang)}"
    return [
        {"role": "user", "content": follow_up_of["message"]},
        {"role": "assistant", "content": answer},
    ]


class InScope:
    async def classify(self, message):
        return RouterDecision(in_scope=True, latency_s=0.0, p_in_scope=1.0, choice="eval")


class FixtureRoutes:
    """Stands in for RoutesClient: the same answer for any arguments, recorded."""

    def __init__(self, payload: dict):
        self.payload, self.calls = payload, []

    async def transit(self, origin, destination, depart_at):
        self.calls.append([origin, destination, depart_at and depart_at.isoformat()])
        return self.payload


class RecordingSession(ToolSession):
    async def execute(self, name, arguments):
        outcome = await super().execute(name, arguments)
        self.tools.seen.append({"status": outcome.status, "content": outcome.content})
        return outcome


class RecordingTools(Tools):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.seen = []

    def new_request(self, lang="en"):
        return RecordingSession(self, dict(self.budgets), lang)


def parse_sse(text: str) -> list[tuple[str, dict]]:
    parsed = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
        parsed.append((lines.get("event", ""), json.loads(lines.get("data", "{}"))))
    return parsed


async def run_case(inner_chat, case: dict) -> dict:
    chat = RecordingChat(inner_chat)
    routes = FixtureRoutes(FIXTURES[case["fixture"]]())
    tools = RecordingTools(snapshot(), routes, clock=lambda: NOW)
    app = create_app(router=InScope(), chat=chat, tools=tools)
    history = case.get("history", [])
    if case.get("follow_up_of"):
        history = previous_turn(case["follow_up_of"], case["lang"])
    body = {"message": case["message"], "history": history}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://eval") as client:
            response = await client.post("/api/chat", json=body, timeout=120)
    events = parse_sse(response.text)
    answer = "".join(d["text"] for name, d in events if name == "delta")
    errors = [d for name, d in events if name == "error"]
    return {
        "history": history,
        "cards": [d for name, d in events if name == "cards"],
        "answer": answer,
        "errors": errors,
        "tool_results": tools.seen,
        "google_calls": routes.calls,
        "provider": next((d for name, d in events if name == "provider"), None),
        # The trace's request id: find this run in Langfuse (transit.request_id).
        "request_id": next((d["request_id"] for name, d in events if name == "meta"), None),
        # Null when tracing is off; then no scores are written.
        "trace_id": next((d.get("trace_id") for name, d in events if name == "meta"), None),
        "system_prompt_sha256": prompt_hash(chat.requests),
        "requests": chat.requests,
    }


def grade(case: dict, run: dict) -> dict[str, list[str]]:
    """The checks for one run. [2026-12-11] A run that did not finish (an error
    event or no answer) is graded on "ran" alone: the other checks have nothing to
    judge, and an empty answer passing "figures" or "data_gaps" is not a pass. On
    2026-12-11 a rejected LLM key left 35 empty answers that scored 1 on every
    check but "ran", in the counts and in Langfuse."""
    ran = [str(e) for e in run["errors"]] + ([] if run["answer"] else ["empty answer"])
    if ran:
        return {"ran": ran}
    answer, results = run["answer"], [t["content"] for t in run["tool_results"]]
    f = checks.facts(results)
    user_text = " ".join([case["message"], *(t["content"] for t in run["history"])])
    statuses = [t["status"] for t in run["tool_results"]]
    expect_tool = case["expect_status"] != "none"
    tool_problems = [] if case["expect_status"] in statuses else [f"tool statuses {statuses}"]
    if not expect_tool:
        tool_problems = []  # a follow-up may search again; it need not
    graded = {
        "ran": [],
        "tool": tool_problems,
        # Cards whenever routes came back: what the user reads instead of the model.
        "cards": [] if ("ok" in statuses) == bool(run["cards"]) else ["cards missing or stray"],
        "figures": checks.check_figures(answer, f, user_text),
        "language": checks.check_language(answer, case["lang"]),
        "plain_text": checks.check_plain_text(answer),
        "risk": checks.check_risk_wording(answer, f),
        "data_gaps": checks.check_data_gaps(answer),
    }
    if case.get("expect_destination"):
        # What the model passed, before the service adds the region.
        sent = [call[1] for call in run["google_calls"]]
        wanted = case["expect_destination"].lower()
        graded["place"] = [] if any(wanted in d.lower() for d in sent) else [f"sent {sent}"]
    if case.get("winner"):
        graded["winner"] = checks.check_named_winner(answer, f["comparison"].get(case["winner"]))
    if case.get("expect_mentions"):
        wanted = case["expect_mentions"]
        graded["mentions"] = [] if wanted.lower() in answer.lower() else [f"no {wanted!r}"]
    return graded


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--case", help="run one case id")
    parser.add_argument("--repeat", type=int, default=1, help="runs per case (variance)")
    args = parser.parse_args()

    cases = yaml.safe_load((HERE / "answer_cases.yaml").read_text())["cases"]
    if args.case:
        cases = [c for c in cases if c["id"] == args.case]
    settings = Settings.from_env()
    chat = FallbackChat.from_settings(settings)
    # Eval runs are traced too, in their own environment, so they can be told apart
    # from real requests and their failures picked out later (telemetry.py).
    provider = None
    if settings.tracing:
        provider = telemetry.setup(
            settings.langfuse_public_key,
            settings.langfuse_secret_key,
            settings.langfuse_base_url,
            "eval",
        )
    version = code_version()
    if version["dirty"]:
        print("warning: agent-service has uncommitted changes; rows record the commit only")
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / ("answer-" + datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".jsonl")

    totals: dict[str, list[int]] = {}
    scores: list[dict] = []
    with out.open("w") as sink:
        for case in cases:
            for n in range(args.repeat):
                run = await run_case(chat, case)
                graded = grade(case, run)
                failed = {k: v for k, v in graded.items() if v}
                if provider is not None and run["trace_id"]:
                    scores += langfuse_scores.bodies(
                        run["trace_id"],
                        graded,
                        case_id=case["id"],
                        run=n,
                        version=version,
                        prompt_sha256=run["system_prompt_sha256"],
                    )
                for check, problems in graded.items():
                    passed, seen = totals.setdefault(check, [0, 0])
                    totals[check] = [passed + (not problems), seen + 1]
                sink.write(
                    json.dumps(
                        {**case, "run": n, "version": version, **run, "checks": graded},
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                mark = "PASS" if not failed else "FAIL"
                print(f"{mark} {case['id']} #{n}")
                for check, problems in failed.items():
                    for problem in problems:
                        print(f"     {check}: {problem}")
    if provider is not None:
        provider.shutdown()  # sends the spans still queued
        if scores:
            async with httpx.AsyncClient() as client:
                problems = await langfuse_scores.post(
                    client,
                    settings.langfuse_base_url,
                    settings.langfuse_public_key,
                    settings.langfuse_secret_key,
                    scores,
                )
            print(f"\nLangfuse scores: {len(scores) - len(problems)}/{len(scores)} written")
            for line in problems[:10]:
                print(f"     not written: {line}")
    print(f"\nResults: {out}")
    for check, (passed, seen) in totals.items():
        print(f"  {check:<11} {passed}/{seen}")


if __name__ == "__main__":
    asyncio.run(main())
