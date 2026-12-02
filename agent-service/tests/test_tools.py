"""plan_trip as the model reaches it: validation, budget, failures, the Google call."""

import json
from datetime import datetime

import httpx
import pytest
from test_trip_plan import B99, google, snapshot

from agent_service.llm import ToolCallAssembler
from agent_service.routes_client import RoutesClient, regional
from agent_service.tools import Tools
from agent_service.trip_plan import VANCOUVER

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=VANCOUVER)


def tools(handler, budget=3):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Tools(snapshot(), RoutesClient(client, "maps-key"), {"plan_trip": budget}, lambda: NOW)


def answering(payload=None, status=200, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=payload if payload is not None else google([B99]))

    return handler


def args(**kw):
    return json.dumps({"origin": "Commercial-Broadway", "destination": "UBC", **kw})


async def test_a_good_call_reaches_google_with_the_local_time_in_utc():
    seen = []
    outcome = (
        await tools(answering(seen=seen))
        .new_request()
        .execute("plan_trip", args(depart_at="2026-12-01T08:00"))
    )
    (request,) = seen
    body = json.loads(request.content)
    assert request.headers["X-Goog-Api-Key"] == "maps-key"
    assert "transitDetails" in request.headers["X-Goog-FieldMask"]
    assert body["departureTime"] == "2026-12-01T15:00:00Z"  # 08:00 local, UTC-7
    result = json.loads(outcome.content)
    assert outcome.status == "ok" and result["routes"][0]["number"] == 1
    # [2026-12-02] The model reads the figure-free view; the figures go to the cards.
    assert "typical_delay_min" not in outcome.content
    assert outcome.cards["routes"][0]["evidence"]["source"].endswith("(through 2026-11-25)")


@pytest.mark.parametrize(
    "bad",
    [
        "not json",
        json.dumps({"origin": "A"}),
        args(origin="   "),
        args(depart_at="tomorrow 8am"),
        args(depart_at="2026-11-30T08:00"),  # yesterday
        args(depart_at="2026-12-20T08:00"),  # beyond 7 days
    ],
)
async def test_bad_arguments_go_back_to_the_model_without_calling_google(bad):
    seen = []
    session = tools(answering(seen=seen)).new_request()
    outcome = await session.execute("plan_trip", bad)
    assert outcome.status == "invalid_arguments" and seen == []
    assert session.remaining["plan_trip"] == 3  # the model is expected to fix and retry


async def test_the_time_error_tells_the_model_what_now_is():
    outcome = (
        await tools(answering())
        .new_request()
        .execute("plan_trip", args(depart_at="2026-11-30T08:00"))
    )
    assert "2026-12-01T07:30" in json.loads(outcome.content)["message"]


async def test_the_budget_stops_further_google_calls_in_one_request():
    seen = []
    shared = tools(answering(seen=seen), budget=1)
    session = shared.new_request()
    assert (await session.execute("plan_trip", args())).status == "ok"
    assert (await session.execute("plan_trip", args())).status == "budget_exhausted"
    assert len(seen) == 1
    # A new chat request starts with a fresh budget.
    assert (await shared.new_request().execute("plan_trip", args())).status == "ok"


async def test_a_google_failure_is_a_result_with_its_code_and_one_retry_on_5xx():
    calls = []

    def flaky(request):
        calls.append(request)
        return httpx.Response(503, json={"error": {"status": "UNAVAILABLE", "message": "x"}})

    outcome = await tools(flaky).new_request().execute("plan_trip", args())
    assert outcome.status == "error" and len(calls) == 2
    assert "HTTP 503 UNAVAILABLE" in json.loads(outcome.content)["message"]

    refused = answering({"error": {"status": "PERMISSION_DENIED"}}, status=403, seen=(seen := []))
    outcome = await tools(refused).new_request().execute("plan_trip", args())
    assert "HTTP 403 PERMISSION_DENIED" in outcome.content and len(seen) == 1  # no retry


async def test_an_unknown_tool_is_reported_not_raised():
    outcome = await tools(answering()).new_request().execute("delete_everything", "{}")
    assert outcome.status == "unknown_tool"


class Fragment:
    def __init__(self, index, id=None, name=None, arguments=None):
        self.index, self.id = index, id
        self.function = type("F", (), {"name": name, "arguments": arguments})()


def test_streamed_tool_call_fragments_are_joined_by_index():
    assembler = ToolCallAssembler()
    assembler.add([Fragment(0, id="c1", name="plan_trip", arguments='{"orig')])
    assembler.add([Fragment(0, arguments='in":"A","destination":"B"}')])
    assembler.add([Fragment(1, id="c2", name="plan_trip", arguments="{}")])
    first, second = assembler.calls()
    assert (first.id, first.name, json.loads(first.arguments)["origin"]) == ("c1", "plan_trip", "A")
    assert second.id == "c2"


async def test_leaving_now_sends_no_departure_time_and_reports_the_arguments():
    seen = []
    outcome = await tools(answering(seen=seen)).new_request().execute("plan_trip", args())
    assert "departureTime" not in json.loads(seen[0].content)
    assert "geocodingResults" in seen[0].headers["X-Goog-FieldMask"]
    assert outcome.args["origin"] == "Commercial-Broadway" and outcome.args["depart_at"] is None


async def test_a_place_google_cannot_find_is_named_not_reported_as_no_routes():
    payload = {
        "geocodingResults": {
            "origin": {"geocoderStatus": {}, "type": ["transit_station"]},
            "destination": {"geocoderStatus": {"code": 5, "message": "NOT_FOUND"}},
        }
    }
    outcome = await tools(answering(payload)).new_request().execute("plan_trip", args())
    assert outcome.status == "place_not_found"
    assert "destination" in outcome.content and "origin" not in outcome.content
    assert outcome.args["places"]["origin"]["types"] == ["transit_station"]


async def test_a_partial_match_is_passed_to_the_model():
    payload = google([B99])
    payload["geocodingResults"] = {"destination": {"partialMatch": True}}
    outcome = await tools(answering(payload)).new_request().execute("plan_trip", args())
    assert outcome.status == "ok" and json.loads(outcome.content)["partial_match"] == [
        "destination"
    ]


@pytest.mark.parametrize(
    ("place", "sent"),
    [
        ("Waterfront Station", "Waterfront Station, BC, Canada"),
        ("UBC", "UBC, BC, Canada"),  # "UBC" is not "BC"
        ("6000 Student Union Blvd, Vancouver, BC", "6000 Student Union Blvd, Vancouver, BC"),
        ("Metrotown, Burnaby B.C.", "Metrotown, Burnaby B.C."),
    ],
)
def test_the_region_is_added_in_code_unless_the_place_names_the_province(place, sent):
    assert regional(place) == sent


async def test_google_receives_the_regional_place_and_a_region_code():
    seen = []
    await tools(answering(seen=seen)).new_request().execute("plan_trip", args())
    body = json.loads(seen[0].content)
    assert body["origin"]["address"] == "Commercial-Broadway, BC, Canada"
    assert body["regionCode"] == "ca"
