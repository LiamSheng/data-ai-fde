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


def test_the_wrong_roomiest_route_fails_the_winner_check():
    f = facts("two_transfers")
    right = "Route 2 gives you the most time to transfer: 9 minutes at Metrotown."
    wrong = "Route 1 gives you the most time to transfer."
    assert checks.check_named_winner(right, 2, f["route_numbers"] - {2}) == []
    assert checks.check_named_winner(wrong, 2, f["route_numbers"] - {2})


def test_language_numbering_and_markdown():
    f = facts("direct_99")
    assert checks.check_language("坐 99 路去 UBC。", "en")
    assert checks.check_language("Take the 99.", "zh")
    assert checks.check_numbering("3. Take the 99.", f)
    assert checks.check_plain_text("**Route 1**")
