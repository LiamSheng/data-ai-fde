"""plan_trip's core against hand-written Routes responses and a small snapshot.

The Google JSON here is written by hand in the shape the 2026-11-30 probe saw
(docs/agent/exploration-routes-api-probe.md), not copied from a real response:
Google's terms limit storing its content.
"""

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from agent_service.delay_snapshot import DelaySnapshot, SnapshotError
from agent_service.trip_plan import (
    VANCOUVER,
    build_result,
    line_key,
    map_display,
    transfer_risk,
)


def row(route, hour, sufficient=True, median=120, p90=360, day_type="weekday"):
    return {
        "route_display_name": route,
        "day_type": day_type,
        "hour": hour,
        "sample_count": 200 if sufficient else 3,
        "trip_count": 40 if sufficient else 2,
        "service_date_count": 9 if sufficient else 1,
        "first_service_date": "2026-11-10",
        "last_service_date": "2026-11-25",
        "is_sufficient": sufficient,
        "median_delay_seconds": median if sufficient else None,
        "p90_delay_seconds": p90 if sufficient else None,
        "late_sample_share": 0.12 if sufficient else None,
    }


def snapshot(rows=None, day_types=None):
    rows = rows or [
        row("Expo Line", 8, median=60, p90=240),
        row("99", 8, median=120, p90=360),
        row("R4", 8, sufficient=False),
        row("99", 0, median=60, p90=60, day_type="sunday"),
    ]
    return DelaySnapshot.parse(
        {
            "schema_version": 1,
            "generated_at_utc": "2026-11-26T16:20:00Z",
            "data_as_of": "2026-11-25",
            "route_keys": {"099": "99", "99": "99", "Expo Line": "Expo Line", "R4": "R4"},
            "day_types": day_types or {"2026-12-01": "weekday", "2026-12-25": "sunday"},
            "delays": rows,
        }
    )


CONTRACT_EXAMPLE = (
    Path(__file__).resolve().parents[2]
    / "data-platform/contracts/agent-delay-snapshot/examples/minimal.json"
)


def utc(local):
    """A Vancouver wall-clock time as Google's UTC instant. Offsets come from tzdata,
    never hard-coded: the tests once assumed UTC-8 for December and were wrong."""
    when = datetime.fromisoformat(local).replace(tzinfo=VANCOUVER)
    return when.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")


def transit(short, name, dep, arr, board="A", alight="B", agency="TransLink"):
    return {
        "travelMode": "TRANSIT",
        "staticDuration": "600s",
        "transitDetails": {
            "stopDetails": {
                "departureStop": {"name": board},
                "arrivalStop": {"name": alight},
                "departureTime": utc(dep),
                "arrivalTime": utc(arr),
            },
            "headsign": "To somewhere",
            "stopCount": 5,
            "transitLine": {
                "name": name,
                "nameShort": short,
                "agencies": [{"name": agency}],
                "vehicle": {"type": "BUS" if short else "SUBWAY"},
            },
        },
    }


def walk(seconds):
    return {"travelMode": "WALK", "staticDuration": f"{seconds}s"}


def google(*routes):
    return {"routes": [{"duration": "3600s", "legs": [{"steps": list(r)}]} for r in routes]}


# Times below are Vancouver local; 2026-12-01 is a Tuesday.
EXPO = transit(None, "Expo Line", "2026-12-01T08:05", "2026-12-01T08:20", alight="Hub")
B99 = transit("099", "Broadway B-Line", "2026-12-01T08:25", "2026-12-01T08:50", board="Hub")


def test_the_zone_comes_from_the_pinned_tzdata_package():
    import tzdata

    version = tuple(int(part) for part in tzdata.__version__.split(".")[:2])
    assert version >= (2026, 6)  # as tuples: as strings "2026.10" < "2026.6"
    noon = datetime(2026, 7, 1, 19, 0, tzinfo=ZoneInfo("UTC")).astimezone(VANCOUVER)
    assert noon.hour == 12  # summer is UTC-7 under every rule set


def test_a_missing_short_name_matches_by_line_name_not_as_empty():
    assert line_key({"nameShort": None, "name": "Expo Line"}) == "Expo Line"
    assert line_key({"nameShort": "  ", "name": "Expo Line"}) == "Expo Line"
    assert line_key({"nameShort": None, "name": None}) is None
    result = build_result(google([EXPO]), snapshot())
    assert result.routes[0].legs[0].delay.status == "ok"


def test_without_usable_history_a_leg_has_a_reason_and_no_numbers():
    """The core invariant: no data never reads as no delay."""
    r4 = transit("R4", "41st Avenue", "2026-12-01T08:05", "2026-12-01T08:30")
    unknown = transit("777", "Nowhere", "2026-12-01T08:05", "2026-12-01T08:30")
    late_night = transit("099", "B-Line", "2026-12-01T01:00", "2026-12-01T01:20")
    result = build_result(google([r4], [unknown], [late_night]), snapshot())
    statuses = [r.legs[0].delay for r in result.routes]
    assert [d.status for d in statuses] == ["insufficient", "unmatched", "error"]
    for delay in statuses:
        assert delay.typical_delay_min is None
        assert delay.one_in_ten_trips_late_by_min is None
        assert delay.share_of_observations_5min_late is None


def test_the_day_type_comes_from_the_snapshot_calendar():
    # Christmas 2026 is a Friday; Gold runs it as sunday, so 00:xx local uses sunday's row.
    xmas = transit("099", "B-Line", "2026-12-25T00:10", "2026-12-25T00:30")
    delay = build_result(google([xmas]), snapshot()).routes[0].legs[0].delay
    assert delay.status == "ok" and delay.window.startswith("sunday 00:00")


@pytest.mark.parametrize(
    ("slack", "median", "p90", "risk"),
    [
        (300, 360, 600, "high"),
        (300, 120, 360, "elevated"),
        (300, 120, 300, "low"),
        (300, None, None, "unknown"),
        (None, 120, 360, "unknown"),
    ],
)
def test_the_transfer_risk_table(slack, median, p90, risk):
    assert transfer_risk(slack, median, p90) == risk


def test_a_transfer_is_judged_by_the_arriving_line_minus_the_walk():
    # Expo arrives 08:20, 99 leaves 08:25, a 2-minute walk: 180 s of slack.
    # Expo at 08:00: median 60 s, p90 240 s, so the p90 overruns the slack.
    result = build_result(google([EXPO, walk(120), B99]), snapshot())
    (risk,) = result.routes[0].transfer_risks
    assert risk.at == "Hub" and risk.slack_min == 3.0 and risk.risk == "elevated"


def test_a_walk_without_a_duration_makes_the_risk_unknown():
    result = build_result(google([EXPO, {"travelMode": "WALK"}, B99]), snapshot())
    assert result.routes[0].transfer_risks[0].risk == "unknown"


def test_routes_without_translink_are_out_of_area_and_walking_only_is_no_route():
    other = transit("1", "Ferry", "2026-12-01T08:05", "2026-12-01T09:00", agency="BC Ferries")
    assert build_result(google([other]), snapshot()).status == "out_of_area"
    assert build_result(google([walk(600)]), snapshot()).status == "no_routes"
    assert build_result({"routes": []}, snapshot()).status == "no_routes"


def test_at_most_three_routes_and_bounded_text():
    long_name = transit("099", "x" * 500, "2026-12-01T08:05", "2026-12-01T08:20")
    result = build_result(google(*[[long_name]] * 5), snapshot())
    assert len(result.routes) == 3
    assert len(result.routes[0].legs[0].line_name) == 120


def test_a_snapshot_that_breaks_the_contract_refuses_to_load(tmp_path):
    with pytest.raises(SnapshotError):
        DelaySnapshot.load(tmp_path / "missing.json")
    broken = [row("99", 8)]
    broken[0]["median_delay_seconds"], broken[0]["is_sufficient"] = 60, False
    with pytest.raises(SnapshotError, match="without sufficient evidence"):
        snapshot(rows=broken)
    with pytest.raises(SnapshotError, match="without delay rows"):
        snapshot(rows=[row("99", 8)])  # Expo Line and R4 keys point at nothing
    path = tmp_path / "s.json"
    path.write_text(json.dumps({"schema_version": 2}))
    with pytest.raises(SnapshotError, match="schema_version"):
        DelaySnapshot.load(path)


def test_the_producer_s_contract_example_loads():
    """The consumer side of contracts/agent-delay-snapshot: the example Databricks
    tests its output against is one this reader accepts."""
    example = (
        Path(__file__).resolve().parents[2]
        / "data-platform/contracts/agent-delay-snapshot/examples/minimal.json"
    )
    snapshot = DelaySnapshot.load(example)
    assert snapshot.route("099") == "99" and snapshot.data_as_of == "2026-11-25"


def test_routes_are_numbered_and_their_geometry_stays_out_of_the_model_s_copy():
    shaped = dict(B99, polyline={"encodedPolyline": "_p~iF~ps|U_ulLnnqC"})
    walk_shaped = dict(walk(120), polyline={"encodedPolyline": "abc"})
    result = build_result(google([EXPO], [walk_shaped, shaped], [EXPO]), snapshot())
    assert [r.number for r in result.routes] == [1, 2, 3]
    dumped = result.model_dump(exclude_none=True)
    assert "shape" not in json.dumps(dumped) and "_p~iF" not in json.dumps(dumped)
    display = map_display(result)
    assert display == {
        "routes": [
            {
                "number": 2,
                "steps": [
                    {"mode": "WALK", "line": None, "polyline": "abc"},
                    {"mode": "TRANSIT", "line": "099", "polyline": "_p~iF~ps|U_ulLnnqC"},
                ],
            }
        ]
    }


async def test_a_gs_snapshot_is_downloaded_with_a_bearer_token_and_checked():
    import httpx

    from agent_service.delay_snapshot import fetch

    example = CONTRACT_EXAMPLE.read_text()
    seen = []

    def gcs(request):
        seen.append(request)
        return httpx.Response(200, text=example, headers={"content-type": "application/json"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(gcs))
    source = "gs://transit-agent-snapshot-26/volume/delay_snapshot.json"
    snapshot = await fetch(source, client, token=lambda: "tok")
    (request,) = seen
    # The object name's "/" must travel encoded, or GCS reads it as a path.
    assert request.url.raw_path.split(b"?")[0] == (
        b"/storage/v1/b/transit-agent-snapshot-26/o/volume%2Fdelay_snapshot.json"
    )
    assert request.url.params["alt"] == "media"
    assert request.headers["Authorization"] == "Bearer tok"
    assert snapshot.data_as_of == "2026-11-25"


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [(403, "{}", "HTTP 403"), (200, '{"schema_version": 2}', "schema_version")],
)
async def test_a_snapshot_that_cannot_be_downloaded_or_read_stops_startup(status, body, match):
    import httpx

    from agent_service.delay_snapshot import fetch

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status, text=body))
    )
    with pytest.raises(SnapshotError, match=match):
        await fetch("gs://b/o.json", client, token=lambda: "tok")


def test_route_comparisons_are_made_in_code():
    """Finding b: the model picked the wrong route as the roomiest connection."""
    tight = google([EXPO, walk(120), B99])  # 3.0 min of slack
    roomy_expo = transit(None, "Expo Line", "2026-12-01T08:00", "2026-12-01T08:15", alight="Hub")
    roomy = google([roomy_expo, walk(60), B99])["routes"][0]  # 08:15 + 1 min walk, 9 min
    result = build_result({"routes": tight["routes"] + [roomy]}, snapshot())
    first, second = result.routes
    assert first.tightest_transfer_slack_min == 3.0
    assert second.tightest_transfer_slack_min == 9.0
    assert result.comparison["most_transfer_slack"] == 2
    assert result.comparison["fewest_transfers"] is None  # a tie is no winner
    assert result.comparison["shortest"] is None and result.comparison["shortest_by_min"] is None
    assert build_result(tight, snapshot()).comparison is None  # one route, nothing to compare
