"""The system prompt's contracts with the rest of the system."""

from datetime import datetime

from agent_service.prompts import system_prompt
from agent_service.trip_plan import VANCOUVER

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=VANCOUVER)


def test_the_prompt_follows_the_reply_language_and_ends_with_the_time():
    assert "Answer in Simplified Chinese" in system_prompt("zh", NOW)
    assert "Answer in English" in system_prompt("en", NOW)
    # The per-request time last, so the stable prefix can be cached (M4).
    assert system_prompt("en", NOW).rstrip().endswith("Tuesday 2026-12-01 07:30.")


def test_the_prompt_leaves_figures_to_the_cards():
    """[2026-12-02] Version 3: the model must not restate what the cards show."""
    prompt = " ".join(system_prompt("en", NOW).split())
    assert "numbered route cards" in prompt
    assert "Never write a time, duration, delay, percentage or minute count" in prompt
