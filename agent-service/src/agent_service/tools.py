"""The agent's tools: schemas the model sees, and execution it cannot bypass.

A tool's description is only a request to the model (M5); the rules that must
hold are enforced here, in code: arguments are validated before anything runs,
each tool has a per-request call budget, and every outcome -- success, bad
arguments, a failing API, a bug -- goes back to the model as a JSON result that
says what happened (M1). The model is never handed an empty or invented result,
and an exception never escapes into the loop.

plan_trip (docs/agent/plan-trip-contract.md): Google's transit routes plus Gold's
delay history. The input is read-only and narrow -- two places and a time -- so
the model can do nothing through it beyond asking for routes (M6).
"""

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pydantic import BaseModel, Field, ValidationError, field_validator

from agent_service import cards, telemetry
from agent_service.delay_snapshot import DelaySnapshot
from agent_service.routes_client import RoutesClient, RoutesError
from agent_service.trip_plan import VANCOUVER, build_result, map_display

log = logging.getLogger("agent_service.tools")

# A tool result above this many characters is cut and marked (M4). plan_trip's
# own limits (3 routes, bounded text) keep it far below; this guards new tools.
MAX_RESULT_CHARS = 12_000
EARLIEST = timedelta(minutes=5)
LATEST = timedelta(days=7)


def geocoding(google: dict) -> dict:
    """How Google read each address: found (status code 0 or absent), partial match,
    and the place types, e.g. ["transit_station"]. Never the place id or coordinates."""
    results = google.get("geocodingResults") or {}
    places = {}
    for end in ("origin", "destination"):
        waypoint = results.get(end) or {}
        status = waypoint.get("geocoderStatus") or {}
        places[end] = {
            "found": not status.get("code"),
            "partial_match": bool(waypoint.get("partialMatch")),
            "types": [str(t)[:40] for t in waypoint.get("type", [])][:5],
        }
    return places


def _with(outcome: "ToolOutcome", args: dict) -> "ToolOutcome":
    outcome.args = args
    return outcome


@dataclass
class ToolOutcome:
    """What the loop sends back to the model, and what it reports to the client."""

    status: str  # ok | invalid_arguments | budget_exhausted | error | unknown_tool
    content: str  # JSON text for the model
    ms: int = 0
    # For the page, never the model: plan_trip's route geometry for the map.
    display: dict | None = None
    # For the page, never the model: the route cards, and their text for the history.
    cards: dict | None = None
    # For the log and the debug drawer: the arguments as read, and how Google read
    # the places. None when the call never got that far (bad arguments, no budget).
    args: dict | None = None


class PlanTripArgs(BaseModel):
    origin: str = Field(min_length=1, max_length=200)
    destination: str = Field(min_length=1, max_length=200)
    depart_at: str | None = Field(
        default=None,
        description="Local Metro Vancouver time YYYY-MM-DDTHH:MM, no offset; omit for now.",
    )

    @field_validator("origin", "destination")
    @classmethod
    def not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be blank")
        return value.strip()


# [2026-12-01] The model completes the name it understood; the service adds the
# region (routes_client.regional), so the model never has to.
PLACE_DESCRIPTION = (
    "The place as a full name Google can find: a station with 'Station' "
    "(Waterfront -> Waterfront Station), a landmark or street address as given. "
    "Do not add the city or province."
)


PLAN_TRIP_SCHEMA = {
    "type": "function",
    "function": {
        "name": "plan_trip",
        "description": (
            "Transit routes in Metro Vancouver from an origin to a destination, with each "
            "leg's historical punctuality for its weekday and hour and each transfer's "
            "risk. Use it whenever the user asks how to get somewhere. Results are "
            "historical statistics as of `data_as_of`, not live arrivals."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "origin": {
                    "type": "string",
                    "description": PLACE_DESCRIPTION,
                },
                "destination": {
                    "type": "string",
                    "description": PLACE_DESCRIPTION,
                },
                "depart_at": {
                    "type": "string",
                    "description": (
                        "Departure in Metro Vancouver local time, YYYY-MM-DDTHH:MM, no "
                        "offset. Omit to leave now."
                    ),
                },
            },
            "required": ["origin", "destination"],
            "additionalProperties": False,
        },
    },
}


def _json(data: dict) -> str:
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= MAX_RESULT_CHARS:
        return text
    # Cut, and say so: the model must not take a partial result for the whole (M4).
    return json.dumps(
        {"truncated": True, "partial": text[: MAX_RESULT_CHARS - 100]}, ensure_ascii=False
    )


def _error(status: str, message: str) -> ToolOutcome:
    return ToolOutcome(status, _json({"status": status, "message": message}))


def departure(depart_at: str | None, now: datetime) -> datetime:
    """The departure as an aware datetime, or ValueError with a message the model
    can act on (it includes the current local time)."""
    local_now = now.astimezone(VANCOUVER)
    if depart_at is None:
        return local_now
    try:
        when = datetime.strptime(depart_at, "%Y-%m-%dT%H:%M").replace(tzinfo=VANCOUVER)
    except ValueError:
        raise ValueError(f"depart_at {depart_at!r} is not YYYY-MM-DDTHH:MM local time") from None
    if when < local_now - EARLIEST or when > local_now + LATEST:
        raise ValueError(
            f"depart_at must be between now ({local_now:%Y-%m-%dT%H:%M} local) and 7 days ahead"
        )
    return when


@dataclass
class Tools:
    snapshot: DelaySnapshot
    routes: RoutesClient
    # Calls allowed per request, per tool: each plan_trip call is a billed Google request.
    budgets: dict[str, int] = field(default_factory=lambda: {"plan_trip": 3})
    clock: object = None  # tests pass a fixed now(); None means the real clock

    @property
    def schemas(self) -> list[dict]:
        return [PLAN_TRIP_SCHEMA]

    def now(self) -> datetime:
        return self.clock() if self.clock else datetime.now(VANCOUVER)

    def new_request(self, lang: str = "en") -> "ToolSession":
        """lang is the reply language, for the route cards the tools render."""
        return ToolSession(self, dict(self.budgets), lang)


@dataclass
class ToolSession:
    """One chat request's view of the tools: the budget counts down per request."""

    tools: Tools
    remaining: dict[str, int]
    lang: str = "en"

    async def execute(self, name: str, arguments: str) -> ToolOutcome:
        started = time.monotonic()
        outcome = await self._execute(name, arguments)
        outcome.ms = round((time.monotonic() - started) * 1000)
        return outcome

    async def _execute(self, name: str, arguments: str) -> ToolOutcome:
        if name not in self.remaining:
            return _error("unknown_tool", f"there is no tool named {name!r}")
        if self.remaining[name] <= 0:
            return _error(
                "budget_exhausted",
                f"{name} was already called the maximum number of times for this "
                "message; answer with the results you have",
            )
        try:
            raw = json.loads(arguments)
            args = PlanTripArgs.model_validate(raw)
            depart = departure(args.depart_at, self.tools.now())
        except (ValueError, ValidationError) as error:
            # Bad arguments do not spend the budget: the model is expected to fix them.
            return _error("invalid_arguments", _short(error))
        self.remaining[name] -= 1
        # The arguments as the tool read them, for the log and the debug drawer: without
        # them a "no routes" cannot be told apart from a misread place (2026-11-30).
        outcome_args = {
            "origin": args.origin,
            "destination": args.destination,
            "depart_at": args.depart_at,
        }
        try:
            # The Google call's span holds a summary only: status, route count, how the
            # places resolved. Never the body, the geometry or the key (Google's terms;
            # telemetry.py).
            with telemetry.TRACER.start_as_current_span("google routes") as span:
                telemetry.mark(span, "span", {"transit.depart_at_sent": args.depart_at})
                google = await self.tools.routes.transit(
                    args.origin, args.destination, None if args.depart_at is None else depart
                )
                span.set_attribute("transit.routes_returned", len(google.get("routes") or []))
                span.set_attribute("transit.places", telemetry.text(geocoding(google)))
        except RoutesError as error:
            return _with(_error("error", f"route search failed ({error.reason})"), outcome_args)
        except Exception:  # noqa: BLE001 - a bug must reach the model as a failure, not a hang
            log.exception("plan_trip failed")
            return _with(_error("error", "route search failed (internal error)"), outcome_args)
        places = geocoding(google)
        unfound = [end for end, place in places.items() if not place["found"]]
        if unfound:
            outcome = _error(
                "place_not_found",
                f"Google could not find the {' and the '.join(unfound)}; ask the user for a "
                "fuller name or address",
            )
            return _with(outcome, {**outcome_args, "places": places})
        with telemetry.TRACER.start_as_current_span("snapshot lookup") as span:
            result = build_result(google, self.tools.snapshot)
            telemetry.mark(
                span,
                "span",
                {
                    "transit.data_as_of": self.tools.snapshot.data_as_of,
                    "transit.result_status": result.status,
                    # Each leg's match against the snapshot: ok, insufficient, unmatched.
                    "transit.leg_delay_status": [
                        [r.number, leg.line or leg.line_name, leg.delay.status]
                        for r in result.routes
                        for leg in r.legs
                    ],
                },
            )
        # [2026-12-02] The model reads a view with no figures in it; the figures go to
        # the user as code-written route cards (cards.py).
        payload = cards.model_view(result, self.lang)
        # A partial match is Google guessing: the model should say how it read the place.
        guessed = [end for end, place in places.items() if place.get("partial_match")]
        if guessed:
            payload["partial_match"] = guessed
        outcome = ToolOutcome(
            result.status,
            _json(payload),
            display=map_display(result),
            cards=cards.cards(result, self.lang),
        )
        return _with(outcome, {**outcome_args, "places": places})


def _short(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
            for e in error.errors()
        )[:300]
    return str(error)[:300]
