"""Route cards: the invariants the model used to break are now code (cards.py).

Each test names the version-2 failure it rules out, from
docs/agent/evidence/2026-12-01-prompt-only-failures.
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))
from answer_fixtures import FIXTURES, snapshot  # noqa: E402

from agent_service import cards  # noqa: E402
from agent_service.trip_plan import build_result  # noqa: E402


def result(fixture):
    return build_result(FIXTURES[fixture](), snapshot())


def test_cards_follow_the_route_numbers():
    """Ruled out: "1. route 2 / 2. route 1" (list order against the numbers)."""
    shown = cards.cards(result("two_transfers"), "zh")["routes"]
    assert [c["number"] for c in shown] == [1, 2]
    assert [c["title"] for c in shown] == ["路线 1", "路线 2"]


def test_delay_figures_are_the_snapshot_figures():
    """Ruled out: the 049's 27 % share quoted as 10 % (round 3, compare-slack-zh #1)."""
    evidence = cards.cards(result("two_transfers"), "zh")["routes"][1]["evidence"]
    assert evidence["source"] == "根据 Transit 最近的数据清洗结果（截至 2026-11-30）"
    assert (
        "049 在工作日 08:00-09:00 通常晚约 2.5 分钟；每 10 班有 1 班晚 9 分钟或更多；"
        "27% 的观测晚 5 分钟以上。"
    ) in evidence["lines"]


def test_a_leg_without_data_says_nothing():
    """The R4 has too few samples: no line about it, no zero, no "no data"."""
    card = cards.cards(result("tight_high_risk"), "en")["routes"][0]
    assert not any("R4" in line for line in card["evidence"]["lines"])


@pytest.mark.parametrize(
    ("fixture", "phrase"),
    [
        ("two_transfers", "The transfer at Joyce-Collingwood Station is comfortable."),
        ("tight_high_risk", "The transfer at Oakridge-41st Avenue Station is high risk"),
    ],
)
def test_risk_wording_follows_the_label(fixture, phrase):
    """Ruled out: a low-risk connection called tight (rounds 2-3)."""
    lines = [
        line
        for c in cards.cards(result(fixture), "en")["routes"]
        for line in c["evidence"]["lines"]
    ]
    assert any(line.startswith(phrase) for line in lines)
    if fixture == "two_transfers":
        assert not any("risk" in line for line in lines)


def test_comparison_tags_come_from_the_code_comparison():
    """Ruled out: "route 1 is 20 minutes faster than the fastest route"."""
    shown = cards.cards(result("two_transfers"), "en")["routes"]
    assert shown[0]["tags"] == ["Shortest trip, 20 min less", "Arrives first"]
    assert shown[1]["tags"] == ["Most time to transfer"]


def test_a_shorter_trip_with_the_same_arrival_does_not_arrive_sooner():
    """Browser check 2026-12-02: a route leaving 5 minutes later, same arrival, was
    tagged "Fastest, 5 min sooner". Shorter is not earlier."""
    same_arrival = FIXTURES["two_transfers"]()
    early, late = same_arrival["routes"]
    late["legs"][0]["steps"][3]["transitDetails"]["stopDetails"]["arrivalTime"] = early["legs"][0][
        "steps"
    ][3]["transitDetails"]["stopDetails"]["arrivalTime"]
    shown = cards.cards(build_result(same_arrival, snapshot()), "en")["routes"]
    assert not any("Arrives first" in c["tags"] for c in shown)
    assert any(t.startswith("Shortest trip") for t in shown[0]["tags"])


def test_bus_stop_names_read_as_people_say_them():
    assert cards.stop_name("WB W Hastings St @ Richards St", "en") == (
        "W Hastings St & Richards St (westbound)"
    )
    assert cards.stop_name("WB W Hastings St @ Richards St", "zh") == (
        "W Hastings St & Richards St (西行)"
    )
    assert cards.stop_name("Metrotown Station", "zh") == "Metrotown Station"


def test_a_direct_route_and_both_languages_render():
    zh = cards.cards(result("direct_99"), "zh")["routes"][0]
    en = cards.cards(result("direct_99"), "en")["routes"][0]
    # The span is boarding to alighting; the duration is labelled door to door.
    assert zh["summary"] == "08:05 上车 → 08:30 下车 · 含步行全程 31 分钟 · 直达"
    assert en["summary"] == "Board 08:05 → off 08:30 · 31 min door to door · Direct"
    assert zh["tags"] == []


def test_no_cards_without_routes():
    assert cards.cards(result("walking_only"), "en") is None


_FIGURE = re.compile(r"\d{1,2}:\d{2}|\d+(?:\.\d+)?\s*(?:%|min|分钟)")


@pytest.mark.parametrize("fixture", ["two_transfers", "tight_high_risk", "direct_99"])
def test_the_model_and_the_history_see_no_figure(fixture):
    """What the model reads -- now and in the next request's history -- has no time,
    delay, share or minute count it could restate wrongly. Numbers left are route
    numbers and those inside line and station names."""
    view = cards.model_view(result(fixture))
    numbers = [v for r in view["routes"] for k, v in r.items() if isinstance(v, int | float)]
    assert numbers == [r["number"] for r in view["routes"]]
    assert "shortest_by_min" not in (view["comparison"] or {})
    for text in (
        json.dumps(view),
        *(cards.history_text(result(fixture), lang) for lang in ("en", "zh")),
    ):
        assert not _FIGURE.search(text), text


def test_the_history_names_lines_and_stations_for_follow_ups():
    text = cards.history_text(result("two_transfers"), "zh")
    assert "路线 2：Expo Line，在 Waterfront Station 上车，在 Metrotown Station 换乘 049" in text


def test_an_unknown_risk_is_not_in_the_model_view_or_on_the_card():
    """2026-12-11 browser: given "risk": "unknown", the model said "transfer risk is
    listed as unknown". What has no data is not mentioned, so neither carries it;
    the change itself still shows."""
    r = result("unknown_risk")
    assert r.routes[0].transfer_risks[0].risk == "unknown"
    route = cards.model_view(r)["routes"][0]
    assert route["transfer_risks"] == []
    assert route["transfer_at"] == ["Joyce-Collingwood Station"]
    card = cards.cards(r, "en")["routes"][0]
    assert card["transfers"] == ["Change at Joyce-Collingwood Station, 3 min to make it"]
    assert not any("Joyce" in line for line in card["evidence"]["lines"])


def test_known_risks_stay_in_the_model_view():
    route = cards.model_view(result("tight_high_risk"))["routes"][0]
    assert [t["risk"] for t in route["transfer_risks"]] == ["high"]
