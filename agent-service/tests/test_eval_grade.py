"""grade() in run_answer_eval.py: what a run is scored on [2026-12-11].

A rejected LLM key left 35 empty answers that passed every check but "ran", in
the printed counts and as Langfuse scores. A run that did not finish is graded on
"ran" alone, so no check reports a pass it never judged.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
import langfuse_scores  # noqa: E402
from run_answer_eval import grade  # noqa: E402

CASE = {"id": "c", "message": "UBC to Waterfront?", "lang": "zh", "expect_status": "ok"}
OK_RESULT = '{"status": "ok", "routes": [], "comparison": null}'


def run(answer="", errors=(), tool_results=()):
    return {
        "answer": answer,
        "errors": list(errors),
        "history": [],
        "tool_results": list(tool_results),
        "cards": [],
        "google_calls": [],
    }


def test_a_run_without_an_answer_is_graded_on_ran_alone():
    unavailable = {"code": "llm_unavailable", "message": "..."}
    graded = grade(CASE, run(errors=[unavailable]))
    assert list(graded) == ["ran"]
    assert graded["ran"][-1] == "empty answer"


def test_its_scores_are_ran_and_passed_only():
    graded = grade(CASE, run())
    scores = langfuse_scores.bodies(
        "t" * 32, graded, case_id="c", run=0, version={}, prompt_sha256=None
    )
    assert {s["name"]: s["value"] for s in scores} == {"eval.ran": 0.0, "eval.passed": 0.0}


def test_a_finished_run_gets_every_check():
    answer = "路线 1：坐 R4 到 Joyce-Collingwood Station，再换 Expo Line。"
    graded = grade(CASE, run(answer, tool_results=[{"status": "ok", "content": OK_RESULT}]))
    assert graded["ran"] == []
    assert {"tool", "figures", "language", "plain_text", "risk", "data_gaps"} <= set(graded)
