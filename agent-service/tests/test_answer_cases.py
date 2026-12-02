"""answer_cases.yaml is the eval's input: check it parses and every case is runnable.

[2026-12-01] An unquoted "?" in a flow mapping broke the whole file, and nothing
noticed until the paid eval run; this catches it in the free test run (M3).
"""

from pathlib import Path

import yaml
from test_answer_checks import FIXTURES

CASES = Path(__file__).resolve().parents[1] / "evals/answer_cases.yaml"
STATUSES = {"ok", "no_routes", "out_of_area", "place_not_found", "none"}


def test_every_case_parses_and_names_a_fixture_a_language_and_a_status():
    cases = yaml.safe_load(CASES.read_text())["cases"]
    assert len({c["id"] for c in cases}) == len(cases)
    for case in cases:
        assert case["fixture"] in FIXTURES, case["id"]
        assert case["lang"] in {"en", "zh"}, case["id"]
        assert case["expect_status"] in STATUSES, case["id"]
        assert isinstance(case["message"], str) and case["message"].strip(), case["id"]
        if "follow_up_of" in case:
            assert case["follow_up_of"]["fixture"] in FIXTURES, case["id"]
        for turn in case.get("history", []):
            assert turn["role"] in {"user", "assistant"} and isinstance(turn["content"], str)
