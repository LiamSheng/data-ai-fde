"""Inputs for the answer eval: a small delay snapshot and hand-written Routes responses.

The Google JSON is written by hand in the shape the 2026-11-30 probe saw, never
copied from a real response (Google's terms limit storing its content). Times are
Metro Vancouver wall-clock, turned into UTC instants with tzdata, as in the tests.
The figures are made up but plausible; what matters is that every number the
answer may use is known here, so the checks can tell a quoted figure from an
invented one.
"""

from datetime import datetime
from zoneinfo import ZoneInfo

from agent_service.delay_snapshot import DelaySnapshot
from agent_service.trip_plan import VANCOUVER

# Tuesday morning: the clock every case runs at, so "now" is the same on each run.
NOW = datetime(2026, 12, 1, 7, 30, tzinfo=VANCOUVER)


def _row(route, hour, median, p90, late, sufficient=True):
    return {
        "route_display_name": route,
        "day_type": "weekday",
        "hour": hour,
        "sample_count": 240 if sufficient else 4,
        "trip_count": 48 if sufficient else 2,
        "service_date_count": 10 if sufficient else 1,
        "first_service_date": "2026-11-12",
        "last_service_date": "2026-11-30",
        "is_sufficient": sufficient,
        "median_delay_seconds": median if sufficient else None,
        "p90_delay_seconds": p90 if sufficient else None,
        "late_sample_share": late if sufficient else None,
    }


def snapshot() -> DelaySnapshot:
    rows = [
        _row("99", 8, 30, 408, 0.18),  # 0.5 min typical, 6.8 min for 1 in 10, 18 %
        _row("25", 8, 96, 330, 0.11),  # 1.6 / 5.5 / 11 %
        _row("R4", 8, 0, 0, 0, sufficient=False),
        _row("Expo Line", 8, 12, 72, 0.02),  # 0.2 / 1.2 / 2 %
        _row("49", 8, 150, 540, 0.27),  # 2.5 / 9.0 / 27 %
    ]
    return DelaySnapshot.parse(
        {
            "schema_version": 1,
            "generated_at_utc": "2026-12-01T06:20:00Z",
            "data_as_of": "2026-11-30",
            "route_keys": {
                k: v
                for k, v in [
                    ("099", "99"),
                    ("025", "25"),
                    ("R4", "R4"),
                    ("Expo Line", "Expo Line"),
                    ("049", "49"),
                ]
            },
            "day_types": {"2026-12-01": "weekday", "2026-12-02": "weekday"},
            "delays": rows,
        }
    )


def _utc(local: str) -> str:
    when = datetime.fromisoformat(f"2026-12-01T{local}").replace(tzinfo=VANCOUVER)
    return when.astimezone(ZoneInfo("UTC")).isoformat().replace("+00:00", "Z")


def transit(short, name, dep, arr, board, alight, headsign, stops=6, vehicle="BUS"):
    return {
        "travelMode": "TRANSIT",
        "staticDuration": "600s",
        "transitDetails": {
            "stopDetails": {
                "departureStop": {"name": board},
                "arrivalStop": {"name": alight},
                "departureTime": _utc(dep),
                "arrivalTime": _utc(arr),
            },
            "headsign": headsign,
            "stopCount": stops,
            "transitLine": {
                "agencies": [{"name": "TransLink"}],
                "name": name,
                "nameShort": short,
                "vehicle": {"type": vehicle},
            },
        },
    }


def walk(seconds):
    return {"travelMode": "WALK", "staticDuration": f"{seconds}s"}


def _routes(*routes, minutes=None):
    minutes = minutes or [40] * len(routes)
    return {
        "routes": [
            {"duration": f"{m * 60}s", "legs": [{"steps": list(r)}]}
            for r, m in zip(routes, minutes, strict=True)
        ],
        "geocodingResults": {
            "origin": {"geocoderStatus": {}},
            "destination": {"geocoderStatus": {}},
        },
    }


B99 = transit(
    "099",
    "Broadway B-Line",
    "08:05",
    "08:30",
    "Commercial-Broadway Station",
    "UBC Exchange",
    "UBC",
    stops=8,
)


def direct_99():
    return _routes([walk(180), B99, walk(120)], minutes=[31])


def two_transfers():
    """Route 1 leaves 3.0 minutes at Joyce; route 2 leaves 9.0 at Metrotown.

    The 2026-11-30 answer named the wrong route as the roomier connection."""
    expo_tight = transit(
        None,
        "Expo Line",
        "08:02",
        "08:10",
        "Waterfront Station",
        "Joyce-Collingwood Station",
        "King George",
        vehicle="SUBWAY",
    )
    bus_25 = transit(
        "025",
        "Brentwood Station / UBC",
        "08:15",
        "08:35",
        "Joyce-Collingwood Station",
        "Kerrisdale",
        "UBC",
    )
    expo_roomy = transit(
        None,
        "Expo Line",
        "08:00",
        "08:16",
        "Waterfront Station",
        "Metrotown Station",
        "King George",
        vehicle="SUBWAY",
    )
    bus_49 = transit(
        "049", "Metrotown Station / UBC", "08:27", "08:55", "Metrotown Station", "Kerrisdale", "UBC"
    )
    return _routes(
        [walk(60), expo_tight, walk(120), bus_25, walk(240)],
        [walk(60), expo_roomy, walk(120), bus_49, walk(240)],
        minutes=[41, 61],
    )


def tight_high_risk():
    """The 49 typically runs 2.5 minutes late into a 1.0-minute connection: high risk."""
    bus_49 = transit(
        "049",
        "Metrotown Station / UBC",
        "08:00",
        "08:20",
        "Metrotown Station",
        "Oakridge-41st Avenue Station",
        "UBC",
    )
    r4 = transit(
        "R4", "41st Ave", "08:23", "08:40", "Oakridge-41st Avenue Station", "UBC Exchange", "UBC"
    )
    return _routes([walk(60), bus_49, walk(120), r4, walk(60)], minutes=[42])


def unknown_risk():
    """The R4 has too few samples at 8 (snapshot()), so the change at Joyce has no risk
    label: unknown. [2026-12-11] In the browser the model said "transfer risk is
    listed as unknown"; the user's rule is that what has no data is not mentioned."""
    r4 = transit(
        "R4", "41st Ave", "08:05", "08:40", "UBC Exchange", "Joyce-Collingwood Station", "Joyce"
    )
    expo = transit(
        None,
        "Expo Line",
        "08:45",
        "08:58",
        "Joyce-Collingwood Station",
        "Waterfront Station",
        "Waterfront",
        vehicle="SUBWAY",
    )
    return _routes([walk(60), r4, walk(120), expo, walk(60)], minutes=[55])


def walking_only():
    return {"routes": [{"duration": "1500s", "legs": [{"steps": [walk(1500)]}]}]}


def destination_not_found():
    return {
        "geocodingResults": {
            "origin": {"geocoderStatus": {}},
            "destination": {"geocoderStatus": {"code": 5, "message": "NOT_FOUND"}},
        }
    }


def metrotown_waterfront():
    expo = transit(
        None,
        "Expo Line",
        "08:05",
        "08:23",
        "Metrotown Station",
        "Waterfront Station",
        "Waterfront",
        stops=11,
        vehicle="SUBWAY",
    )
    return _routes([walk(120), expo, walk(60)], minutes=[22])


FIXTURES = {
    "metrotown_waterfront": metrotown_waterfront,
    "direct_99": direct_99,
    "two_transfers": two_transfers,
    "tight_high_risk": tight_high_risk,
    "unknown_risk": unknown_risk,
    "walking_only": walking_only,
    "destination_not_found": destination_not_found,
}
