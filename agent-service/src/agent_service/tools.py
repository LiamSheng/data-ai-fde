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

from agent_service.delay_snapshot import DelaySnapshot
from agent_service.routes_client import RoutesClient, RoutesError
from agent_service.trip_plan import VANCOUVER, build_result, map_display

log = logging.getLogger("agent_service.tools")

# A tool result above this many characters is cut and marked (M4). plan_trip's
# own limits (3 routes, bounded text) keep it far below; this guards new tools.
MAX_RESULT_CHARS = 12_000
EARLIEST = timedelta(minutes=5)
LATEST = timedelta(days=7)


@dataclass
class ToolOutcome:
    """What the loop sends back to the model, and what it reports to the client."""

    status: str  # ok | invalid_arguments | budget_exhausted | error | unknown_tool
    content: str  # JSON text for the model
    ms: int = 0
    # For the page, never the model: plan_trip's route geometry for the map.
    display: dict | None = None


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
                    "description": "Place name or address as the user gave it.",
                },
                "destination": {
                    "type": "string",
                    "description": "Place name or address as the user gave it.",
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

    def new_request(self) -> "ToolSession":
        return ToolSession(self, dict(self.budgets))


@dataclass
class ToolSession:
    """One chat request's view of the tools: the budget counts down per request."""

    tools: Tools
    remaining: dict[str, int]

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
        try:
            google = await self.tools.routes.transit(args.origin, args.destination, depart)
        except RoutesError as error:
            return _error("error", f"route search failed ({error.reason})")
        except Exception:  # noqa: BLE001 - a bug must reach the model as a failure, not a hang
            log.exception("plan_trip failed")
            return _error("error", "route search failed (internal error)")
        result = build_result(google, self.tools.snapshot)
        payload = result.model_dump(exclude_none=True)
        payload["depart_at_local"] = depart.strftime("%Y-%m-%dT%H:%M")
        return ToolOutcome(result.status, _json(payload), display=map_display(result))


def _short(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'arguments'}: {e['msg']}"
            for e in error.errors()
        )[:300]
    return str(error)[:300]
