"""plan_trip's deterministic core: Google's transit routes plus Gold's delay history.

docs/agent/plan-trip-contract.md [2026-11-30]. The order is fixed (a workflow,
M7): keep TransLink routes, match each transit leg's line to a Gold route, look up
the delay for its day type and hour, and label each transfer's risk. The LLM only
fills the inputs and retells the result; every judgement (statuses, risk labels)
is made here, in code, so the same data always gets the same answer (M5).

Statuses are explicit (M1). A leg without usable history says *why* -- unmatched,
insufficient or error -- and carries no numbers: "no data" must never read as
"no delay".

Intentionally not protected (README): delays are measured at a vehicle's next stop,
not at the transfer stop; the connecting vehicle's own lateness is ignored, so the
risk errs on the cautious side; the local calendar date stands in for the service
date, so a trip after midnight uses the next day's type; a leg is judged by the
one-hour window it falls in, so 16:59 and 17:01 can differ.
"""

from datetime import datetime
from importlib.resources import files
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from agent_service.delay_snapshot import DelaySnapshot

# Loaded from the pinned tzdata package, not the OS: zoneinfo prefers the system
# database, and an image whose copy predates a rule change would shift every hour
# by one, silently looking up the wrong delay window. Gold's hours come from
# Databricks' own time zone rules; the two must agree (README, "Time zone").
with (files("tzdata.zoneinfo") / "America" / "Vancouver").open("rb") as _tz:
    VANCOUVER = ZoneInfo.from_file(_tz, key="America/Vancouver")
AGENCY = "TransLink"
MAX_ROUTES = 3
MAX_TEXT = 120

DelayStatus = Literal["ok", "insufficient", "unmatched", "error"]
Risk = Literal["low", "elevated", "high", "unknown"]


class Stop(BaseModel):
    stop: str
    time_local: str


class Delay(BaseModel):
    status: DelayStatus
    window: str | None = None
    # Only with status "ok"; None otherwise, never 0. [2026-12-01] Named for what they
    # say, not for the statistic: the model read "p90_min" and "late_share" as one
    # figure and garbled both (finding b, 2026-11-30). The field name is the only
    # documentation the model reads at the moment it uses the number (M5).
    typical_delay_min: float | None = None  # median
    one_in_ten_trips_late_by_min: float | None = None  # p90: 1 in 10 is this late or more
    share_of_observations_5min_late: float | None = None  # 0-1, of samples, not of trips
    trips: int | None = None
    service_dates: int | None = None
    first_date: str | None = None
    last_date: str | None = None


class Leg(BaseModel):
    mode: str
    line: str | None
    line_name: str | None
    headsign: str | None
    board: Stop
    alight: Stop
    stops: int | None
    delay: Delay


class TransferRisk(BaseModel):
    at: str
    # Minutes between arriving and the next departure, after the walk.
    slack_min: float | None
    risk: Risk
    basis_leg: int


class Route(BaseModel):
    # 1-based, assigned by code: the answer and the map use the same number (M2).
    number: int = 0
    duration_min: int | None
    departure_local: str
    arrival_local: str
    transfers: int
    legs: list[Leg]
    transfer_risks: list[TransferRisk]
    # The tightest connection of the route, so "which route has more room" is read off
    # one field, never computed by the model (finding b). None without transfers or
    # when any slack is unknown.
    tightest_transfer_slack_min: float | None = None
    # Each step's encoded polyline, for the map only: excluded from the model's copy,
    # where it would cost tokens and context and add nothing it can use (M4).
    shape: list[dict] = Field(default_factory=list, exclude=True)


class TripResult(BaseModel):
    status: Literal["ok", "no_routes", "out_of_area"]
    data_as_of: str
    routes: list[Route]
    # Comparisons made here, not by the model: the route numbers that win, or None
    # when there is nothing to compare (fewer than two routes, or unknown slack).
    comparison: dict[str, int | None] | None = None


def _text(value: object) -> str | None:
    return None if value is None else str(value)[:MAX_TEXT]


def _local(instant: str) -> datetime:
    return datetime.fromisoformat(instant).astimezone(VANCOUVER)


def _seconds(duration: object) -> float | None:
    """Google's durations are strings like "123s"."""
    if not isinstance(duration, str) or not duration.endswith("s"):
        return None
    try:
        return float(duration[:-1])
    except ValueError:
        return None


def line_key(line: dict) -> str | None:
    """The key Gold matches a line by: the short name ("099", "R4"), or for SkyTrain,
    whose short name is missing, the line name ("Expo Line"). A missing short name is
    not an empty one: the spike matched "" to four unrelated routes."""
    short = line.get("nameShort")
    if isinstance(short, str) and short.strip():
        return short
    name = line.get("name")
    return name if isinstance(name, str) and name.strip() else None


def _row(snapshot: DelaySnapshot, line: str | None, when: datetime):
    """(status, row) for a line at a local time; row only with status ok/insufficient."""
    route = snapshot.route(line)
    if route is None:
        return "unmatched", None
    day_type = snapshot.day_type(when.date())
    if day_type is None:
        return "error", None  # outside the snapshot's calendar: a contract gap, not "no data"
    row = snapshot.delay(route, day_type, when.hour)
    if row is None:
        return "error", None  # the export covers every hour; a hole is a broken file
    return ("ok" if row.is_sufficient else "insufficient"), row


def leg_delay(snapshot: DelaySnapshot, line: str | None, when: datetime) -> Delay:
    status, row = _row(snapshot, line, when)
    if row is None:
        return Delay(status=status)
    window = f"{row.day_type} {row.hour:02d}:00-{(row.hour + 1) % 24:02d}:00"
    if status != "ok":
        return Delay(status=status, window=window, trips=row.trip_count)
    return Delay(
        status="ok",
        window=window,
        typical_delay_min=round(row.median_delay_seconds / 60, 1),
        one_in_ten_trips_late_by_min=round(row.p90_delay_seconds / 60, 1),
        share_of_observations_5min_late=round(row.late_sample_share, 2),
        trips=row.trip_count,
        service_dates=row.service_date_count,
        first_date=row.first_service_date,
        last_date=row.last_service_date,
    )


def transfer_risk(slack_seconds: float | None, median: int | None, p90: int | None) -> Risk:
    """The contract's table: compare the transfer slack with the arriving line's
    usual delay. Unknown whenever either side is missing."""
    if slack_seconds is None or median is None or p90 is None:
        return "unknown"
    if median > slack_seconds:
        return "high"
    if p90 > slack_seconds:
        return "elevated"
    return "low"


def _translink(details: dict) -> bool:
    agencies = details.get("transitLine", {}).get("agencies", [])
    return any(a.get("name") == AGENCY for a in agencies)


def _route(google_route: dict, snapshot: DelaySnapshot) -> Route | None:
    steps = [s for leg in google_route.get("legs", []) for s in leg.get("steps", [])]
    transit = [(i, s) for i, s in enumerate(steps) if s.get("transitDetails")]
    if not transit or not any(_translink(s["transitDetails"]) for _, s in transit):
        return None
    legs, risks = [], []
    previous = None  # (step index, arrival datetime, line key, alight stop)
    for n, (index, step) in enumerate(transit):
        details = step["transitDetails"]
        stops = details.get("stopDetails", {})
        line = details.get("transitLine", {})
        departs = _local(stops["departureTime"])
        arrives = _local(stops["arrivalTime"])
        key = line_key(line)
        legs.append(
            Leg(
                mode=str(line.get("vehicle", {}).get("type", "TRANSIT")),
                line=_text(key),
                line_name=_text(line.get("name")),
                headsign=_text(details.get("headsign")),
                board=Stop(
                    stop=_text(stops.get("departureStop", {}).get("name")) or "",
                    time_local=departs.strftime("%H:%M"),
                ),
                alight=Stop(
                    stop=_text(stops.get("arrivalStop", {}).get("name")) or "",
                    time_local=arrives.strftime("%H:%M"),
                ),
                stops=details.get("stopCount"),
                delay=leg_delay(snapshot, key, departs),
            )
        )
        if previous is not None:
            prev_index, prev_arrival, prev_key, at = previous
            walks = [_seconds(s.get("staticDuration")) for s in steps[prev_index + 1 : index]]
            # A walk without a duration makes the slack unknown, not longer.
            slack = None
            if all(w is not None for w in walks):
                slack = (departs - prev_arrival).total_seconds() - sum(walks)
            status, row = _row(snapshot, prev_key, prev_arrival)
            ok = status == "ok" and row is not None
            risks.append(
                TransferRisk(
                    at=at,
                    slack_min=None if slack is None else round(slack / 60, 1),
                    risk=transfer_risk(
                        slack,
                        row.median_delay_seconds if ok else None,
                        row.p90_delay_seconds if ok else None,
                    ),
                    basis_leg=n - 1,
                )
            )
        previous = (index, arrives, key, legs[-1].alight.stop)
    duration = _seconds(google_route.get("duration"))
    slacks = [r.slack_min for r in risks]
    tightest = min(slacks) if slacks and all(x is not None for x in slacks) else None
    shape = []
    for step in steps:
        encoded = step.get("polyline", {}).get("encodedPolyline")
        if isinstance(encoded, str) and encoded:
            details = step.get("transitDetails")
            shape.append(
                {
                    "mode": "TRANSIT" if details else "WALK",
                    "line": line_key(details.get("transitLine", {})) if details else None,
                    "polyline": encoded,
                }
            )
    return Route(
        duration_min=None if duration is None else round(duration / 60),
        departure_local=legs[0].board.time_local,
        arrival_local=legs[-1].alight.time_local,
        transfers=len(legs) - 1,
        legs=legs,
        transfer_risks=risks,
        tightest_transfer_slack_min=tightest,
        shape=shape,
    )


def build_result(google: dict, snapshot: DelaySnapshot) -> TripResult:
    """Turn a computeRoutes response into the tool's answer (pure, no I/O)."""
    google_routes = google.get("routes", [])
    if not google_routes:
        return TripResult(status="no_routes", data_as_of=snapshot.data_as_of, routes=[])
    routes = [r for r in (_route(g, snapshot) for g in google_routes) if r is not None]
    if not routes:
        has_transit = any(
            s.get("transitDetails")
            for g in google_routes
            for leg in g.get("legs", [])
            for s in leg.get("steps", [])
        )
        # Walking-only answers are "no transit route", not "outside the area".
        status = "out_of_area" if has_transit else "no_routes"
        return TripResult(status=status, data_as_of=snapshot.data_as_of, routes=[])
    kept = routes[:MAX_ROUTES]
    for number, route in enumerate(kept, 1):
        route.number = number
    return TripResult(
        status="ok", data_as_of=snapshot.data_as_of, routes=kept, comparison=compare(kept)
    )


def _unique_best(scores: dict[int, float]) -> int | None:
    """The route number with the best score, None for a tie or fewer than two."""
    if len(scores) < 2:
        return None
    best = max(scores.values())
    winners = [n for n, v in scores.items() if v == best]
    return winners[0] if len(winners) == 1 else None


def compare(routes: list[Route]) -> dict[str, int | None] | None:
    """Which route takes the least time door to door, gets off its last vehicle
    first, has fewest transfers, and has the most room at its tightest connection.

    [2026-12-02] "Fastest" was the shortest duration, and the card said it arrived
    N minutes sooner; a route leaving 5 minutes later with the same arrival was
    tagged "5 min sooner" (browser check). Duration and arrival are now separate.
    Arrival is the last alighting time ("HH:MM", same day): the final walk differs
    by route by a few minutes, and a trip past midnight compares wrongly; both
    are accepted, not guarded. Only routes with transfers and known slack compete
    for slack; a direct route has no connection to miss and is told apart by
    transfers."""
    if len(routes) < 2:
        return None
    durations = {r.number: r.duration_min for r in routes if r.duration_min is not None}
    shortest = _unique_best({n: -d for n, d in durations.items()})
    others = [d for n, d in durations.items() if n != shortest]
    arrivals = {r.number: _minutes(r.arrival_local) for r in routes}
    return {
        "shortest": shortest,
        # How much less than the next route, quoted on the card, never by the model.
        "shortest_by_min": None if shortest is None else min(others) - durations[shortest],
        "arrives_first": _unique_best({n: -a for n, a in arrivals.items()}),
        "fewest_transfers": _unique_best({r.number: -r.transfers for r in routes}),
        "most_transfer_slack": _unique_best(
            {
                r.number: r.tightest_transfer_slack_min
                for r in routes
                if r.tightest_transfer_slack_min is not None
            }
        ),
    }


def _minutes(hhmm: str) -> int:
    hours, minutes = hhmm.split(":")
    return int(hours) * 60 + int(minutes)


def map_display(result: TripResult) -> dict | None:
    """What the chat's map draws: each route's number and step polylines. None when
    no route carries geometry."""
    routes = [{"number": r.number, "steps": r.shape} for r in result.routes if r.shape]
    return {"routes": routes} if routes else None
