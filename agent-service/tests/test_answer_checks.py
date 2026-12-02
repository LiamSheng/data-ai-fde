"""The answer eval's checks, against hand-written answers to a real tool result.

Calibrating the grader before trusting its counts (M8): each check must pass a
correct answer and fail the mistakes it exists for, including the two from
2026-11-30 (wrong roomiest route; the p90 and the late share merged).
"""

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import answer_checks as checks  # noqa: E402
from answer_fixtures import FIXTURES, NOW, snapshot  # noqa: E402

from agent_service.tools import Tools  # noqa: E402

OPEN, CLOSE = checks.EVIDENCE_OPEN, checks.EVIDENCE_CLOSE
ATTR = "According to Transit's latest processed data (through 2026-11-30)"


class _Routes:
    def __init__(self, payload):
        self.payload = payload

    async def transit(self, *args):
        return self.payload


def facts(fixture):
    tools = Tools(snapshot(), _Routes(FIXTURES[fixture]()), clock=lambda: NOW)
    call = tools.new_request().execute("plan_trip", json.dumps({"origin": "A", "destination": "B"}))
    return checks.facts([asyncio.run(call).content])


GOOD = (
    "1. Take the 99 from Commercial-Broadway Station at 08:05 to UBC Exchange, arriving 8:30.\n"
    f"{OPEN}{ATTR}, the 99 around 8:00 on weekdays is usually about 0.5 minutes late; "
    f"1 trip in 10 is 6.8 minutes late or more, and 18% of observations are 5 minutes late.{CLOSE}"
)


def test_a_correct_answer_passes_every_check():
    f = facts("direct_99")
    assert checks.check_figures(GOOD, f, "") == []
    assert checks.check_evidence(GOOD, f, "en", "2026-11-30") == []
    assert checks.check_numbering(GOOD, f) == []
    assert checks.check_language(GOOD, "en") == []
    assert checks.check_plain_text(GOOD) == []


def test_a_share_quoted_as_minutes_and_an_invented_time_fail():
    f = facts("direct_99")
    merged = GOOD.replace("6.8 minutes late", "18 minutes late")
    assert any("18 minutes" in p for p in checks.check_figures(merged, f, ""))
    assert checks.check_figures(GOOD.replace("08:05", "08:07"), f, "")


def test_delay_figures_outside_the_markers_or_without_attribution_fail():
    f = facts("direct_99")
    bare = "Take the 99. It is usually about 0.5 minutes late."
    assert checks.check_evidence(bare, f, "en", "2026-11-30")
    unattributed = f"Take the 99. {OPEN}It is usually about 0.5 minutes late.{CLOSE}"
    assert checks.check_evidence(unattributed, f, "en", "2026-11-30")


def test_a_slack_equal_to_a_delay_figure_is_not_taken_for_one():
    """two_transfers: route 2's slack is 9.0 and the 049's p90 is 9.0 too."""
    f = facts("two_transfers")
    assert checks.check_evidence("Route 2 leaves 9 minutes at Metrotown.", f, "en", None) == []
    assert checks.check_evidence("The 049 is usually 2.5 minutes late.", f, "en", None)


def test_the_winner_check_judges_the_route_the_claim_is_about():
    contrast = "Route 2 gives you the most time to transfer, 9 minutes against route 1's 3."
    zh = "路线 2 的换乘余量最大，但比最快的路线 1 慢 20 分钟。"
    assert checks.check_named_winner(contrast, 2) == []
    assert checks.check_named_winner(zh, 2) == []
    assert checks.check_named_winner("换乘最充裕的是 2 号。", 2) == []
    assert checks.check_named_winner("Route 1 gives you the most time to transfer.", 2)
    assert checks.check_named_winner("Both routes work.", 2)  # no claim at all


def tool_result(fixture):
    tools = Tools(snapshot(), _Routes(FIXTURES[fixture]()), clock=lambda: NOW)
    args = json.dumps({"origin": "A", "destination": "B"})
    return [asyncio.run(tools.new_request().execute("plan_trip", args)).content]


def test_risk_wording_must_match_the_labels():
    low, high = tool_result("two_transfers"), tool_result("tight_high_risk")
    assert checks.check_risk_wording("The connection is tight.", low)
    assert checks.check_risk_wording("The connection is comfortable.", low) == []
    assert checks.check_risk_wording("两处换乘的紧张程度都评为低。", low) == []
    assert checks.check_risk_wording("The connection is comfortable.", high)
    assert checks.check_risk_wording("The connection at Oakridge is tight.", high) == []


def test_english_prose_inside_a_chinese_answer_fails():
    names = (
        "1. 在 Waterfront Station 乘 Expo Line 到 Metrotown Station，换乘 049 到 "
        "UBC Exchange，全程约 61 分钟，在 Metrotown 换乘余量充足，不用赶时间。"
    )
    mixed = names + "根据数据，the Expo Line on weekdays is usually about 0.2 minutes late."
    assert checks.check_language(names, "zh") == []
    assert checks.check_language(mixed, "zh")


def test_language_numbering_and_markdown():
    f = facts("direct_99")
    assert checks.check_language("坐 99 路去 UBC。", "en")
    assert checks.check_language("Take the 99.", "zh")
    assert checks.check_numbering("3. Take the 99.", f)
    assert checks.check_plain_text("**Route 1**")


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
