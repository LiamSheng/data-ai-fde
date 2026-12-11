"""The answer eval's checks, against hand-written answers to a real tool result.

Calibrating the grader before trusting its counts (M8): each check must pass a
correct answer and fail the mistakes it exists for. [2026-12-02] Card mode: the
model writes a short recommendation from a view with no figures; the version-2
failures (10% for 27%, list order, tight for low) are kept as evidence in
docs/agent/evidence/ and, where the model can still make them, as cases here.
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import answer_checks as checks  # noqa: E402
from answer_fixtures import FIXTURES, NOW, snapshot  # noqa: E402

from agent_service.tools import Tools  # noqa: E402


class _Routes:
    def __init__(self, payload):
        self.payload = payload

    async def transit(self, *args):
        return self.payload


def tool_result(fixture):
    tools = Tools(snapshot(), _Routes(FIXTURES[fixture]()), clock=lambda: NOW)
    args = json.dumps({"origin": "A", "destination": "B"})
    return [asyncio.run(tools.new_request().execute("plan_trip", args)).content]


def facts(fixture):
    return checks.facts(tool_result(fixture))


GOOD = (
    "Route 2 gives you the most time to transfer at Metrotown Station; "
    "route 1 via Joyce-Collingwood Station is the fastest."
)


def test_a_correct_recommendation_passes_every_check():
    f = facts("two_transfers")
    assert checks.check_figures(GOOD, f, "") == []
    assert checks.check_language(GOOD, "en") == []
    assert checks.check_plain_text(GOOD) == []
    assert checks.check_risk_wording(GOOD, f) == []
    assert checks.check_named_winner(GOOD, 2) == []


def test_any_figure_in_the_recommendation_fails():
    """The model's view has none; a figure is invented or taken from somewhere else."""
    f = facts("two_transfers")
    assert checks.check_figures("Route 1 is 20 minutes faster.", f, "")
    assert checks.check_figures("The 049 is late 10% of the time.", f, "")
    assert checks.check_figures("路线 1 快 20 分钟。", f, "")
    assert checks.check_figures("Leave at 08:02 for route 1.", f, "")
    assert checks.check_figures("Route 7 is best.", f, "")  # not a route in the result


def test_line_and_station_numbers_and_the_users_own_are_allowed():
    f = facts("tight_high_risk")
    answer = "Route 1 takes the 049 to Oakridge-41st Avenue Station, then the R4."
    assert checks.check_figures(answer, f, "") == []
    assert checks.check_figures("You asked about 8:00; route 1 works.", f, "leave at 8:00") == []


def test_a_list_or_markdown_fails():
    assert checks.check_plain_text("1. Route 1\n2. Route 2")
    assert checks.check_plain_text("**Route 2** is best.")


def test_the_winner_check_judges_the_route_the_claim_is_about():
    contrast = "Route 2 gives you the most time to transfer, unlike route 1."
    assert checks.check_named_winner(contrast, 2) == []
    assert checks.check_named_winner("路线 2 的换乘余量最大，但路线 1 更快。", 2) == []
    assert checks.check_named_winner("换乘最充裕的是 2 号。", 2) == []
    # 2026-12-02 false positive: a comparative, not a superlative, with two routes.
    assert checks.check_named_winner("想换乘更从容的话选路线 2，赶时间选路线 1。", 2) == []
    # 2026-12-02 false positives: the route is named in another clause of the sentence.
    assert checks.check_named_winner("Take Route 2: it has the most slack at its change.", 2) == []
    assert checks.check_named_winner("Route 2 gives you the most transfer slack of the two.", 2) == []
    assert checks.check_named_winner("路线 2 在 Metrotown Station 换乘，换乘余裕最充裕。", 2) == []
    assert checks.check_named_winner("Route 1 gives you the most time to transfer.", 2)
    assert checks.check_named_winner("Both routes work.", 2)  # no claim at all


def test_tight_for_a_low_risk_connection_fails():
    """Version 2 evidence: a low-risk 3-minute connection was called tight / 偏紧 / 偏小."""
    low, high = facts("two_transfers"), facts("tight_high_risk")
    assert checks.check_risk_wording("Route 1's connection is tight.", low)
    assert checks.check_risk_wording("路线 1 的换乘偏小。", low)
    assert checks.check_risk_wording("两处换乘的紧张程度都评为低。", low) == []
    assert checks.check_risk_wording("The connection at Oakridge is tight.", high) == []


def test_english_prose_inside_a_chinese_answer_fails():
    names = "想换乘从容就选路线 2，在 Metrotown Station 换乘 049；赶时间选路线 1。"
    mixed = names + "the Expo Line is usually on time and the 049 is often late."
    assert checks.check_language(names, "zh") == []
    assert checks.check_language(mixed, "zh")
    assert checks.check_language("坐路线 1。", "en")
    # 2026-12-02 false positive: a short card-mode answer is still Chinese.
    assert checks.check_language("路线 2 在 Metrotown Station 换乘 049。", "zh") == []


def test_the_eval_records_every_request_and_the_prompt_version():
    """[2026-12-02] An answer cannot be reproduced; its input must be replayable."""
    import run_answer_eval as runner  # noqa: PLC0415

    class Inner:
        async def stream(self, messages, tools=None):
            yield "event"

    async def drive():
        chat = runner.RecordingChat(Inner())
        messages = [{"role": "system", "content": "prompt"}, {"role": "user", "content": "hi"}]
        events = [e async for e in chat.stream(messages, [{"function": {"name": "plan_trip"}}])]
        messages.append({"role": "assistant", "content": "later"})  # the loop mutates its list
        return chat, events

    chat, events = asyncio.run(drive())
    assert events == ["event"]
    assert chat.requests == [
        {
            "messages": [
                {"role": "system", "content": "prompt"},
                {"role": "user", "content": "hi"},
            ],
            "tools": ["plan_trip"],
        }
    ]
    assert runner.prompt_hash(chat.requests) == runner.prompt_hash(chat.requests)
    assert runner.code_version()["commit"]


def test_talk_of_missing_data_fails_and_ordinary_answers_pass():
    """2026-12-11 browser answer: "transfer risk is listed as unknown"."""
    for bad in (
        "Take Route 1; the transfer risk at Joyce-Collingwood Station is listed as unknown.",
        "There is no delay data for the R4, so the change is hard to judge.",
        "We have not enough reliable data for that connection.",
        "路线 1 在 Joyce-Collingwood Station 换乘，换乘风险未知。",
        "R4 的数据不足，无法评估换乘风险。",
        "这段没有延误数据。",
    ):
        assert checks.check_data_gaps(bad), bad
    for good in (
        GOOD,
        "Take Route 1: the R4 to Joyce-Collingwood Station, then the Expo Line to Waterfront.",
        "路线 1：坐 R4 到 Joyce-Collingwood Station，再换 Expo Line 到 Waterfront Station。",
        "I can't check live arrivals or current alerts.",
        "I couldn't find Blorp Plaza. Could you give a fuller name or address?",
    ):
        assert checks.check_data_gaps(good) == [], good
