"""Google Routes API (computeRoutes, TRANSIT) for plan_trip.

Same failure rules as the scope router: one retry, only for a 5xx or a failed
connection; the reason keeps the status and Google's short error code (for
example "HTTP 403 PERMISSION_DENIED"), never the body, which can echo the user's
addresses back into logs.

The field mask asks only for what trip_plan reads (it also decides the billed
SKU). The probe of 2026-11-30 (docs/agent/exploration-routes-api-probe.md)
showed the shape; staticDuration on walking steps is what the transfer slack
subtracts.
"""

import re
from datetime import UTC, datetime

import httpx
from opentelemetry import trace

URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
FIELD_MASK = ",".join(
    [
        "routes.duration",
        "routes.legs.steps.travelMode",
        "routes.legs.steps.staticDuration",
        "routes.legs.steps.transitDetails",
        # [2026-11-30] Geometry for the map beside the chat; it never reaches the model.
        "routes.legs.steps.polyline.encodedPolyline",
        # [2026-12-01] How Google read each address: a failed lookup is "place not found",
        # not "no route", and a partial match explains a surprising answer.
        "geocodingResults",
    ]
)
TIMEOUT_S = 10.0
_CODE = re.compile(r"[A-Za-z_]{1,40}")


class RoutesError(RuntimeError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_PROVINCE = re.compile(r"(?<!\w)(?:BC|B\.C\.|British Columbia)(?!\w)", re.IGNORECASE)
REGION_SUFFIX = ", BC, Canada"


def regional(place: str) -> str:
    """The place as sent to Google: with the province, unless it already names it.

    [2026-12-01] "Waterfront" alone was not found; the service covers Metro
    Vancouver only, so the region is added in code, every time, rather than asked
    of the model (M5). The model separately completes the name ("Waterfront
    Station"); code cannot know which Waterfront was meant. The word boundaries
    keep "UBC" from counting as "BC".
    """
    return place if _PROVINCE.search(place) else place + REGION_SUFFIX


class RoutesClient:
    def __init__(self, client: httpx.AsyncClient, api_key: str):
        self._client, self._key = client, api_key

    async def transit(self, origin: str, destination: str, depart_at: datetime | None) -> dict:
        """depart_at must be aware; it is sent as UTC (Google's "Z" timestamps).
        None means "leave now" and sends no time at all [2026-12-01]: "now" computed
        here is already past when Google reads it, and a departure in the past is
        one suspect for the 2026-11-30 "no routes" answer."""
        body = {
            "origin": {"address": regional(origin)},
            "destination": {"address": regional(destination)},
            "travelMode": "TRANSIT",
            # Ranks Canadian matches first; the suffix below does the real work.
            "regionCode": "ca",
            "computeAlternativeRoutes": True,
            "languageCode": "en",
        }
        if depart_at is not None:
            if depart_at.tzinfo is None:
                raise ValueError("depart_at must carry a time zone")
            body["departureTime"] = depart_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        try:
            try:
                return await self._post(body)
            except (httpx.ConnectError, httpx.HTTPStatusError) as error:
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500:
                    raise
                # On the caller's span (tools.py "google routes"); a no-op without tracing.
                trace.get_current_span().set_attribute("transit.retried", type(error).__name__)
                return await self._post(body)
        except httpx.HTTPStatusError as error:
            raise RoutesError(_describe(error.response)) from None
        except (httpx.HTTPError, ValueError) as error:
            raise RoutesError(type(error).__name__) from None

    async def _post(self, body: dict) -> dict:
        response = await self._client.post(
            URL,
            json=body,
            headers={"X-Goog-Api-Key": self._key, "X-Goog-FieldMask": FIELD_MASK},
            timeout=TIMEOUT_S,
        )
        response.raise_for_status()
        return response.json()


def _describe(response: httpx.Response) -> str:
    try:
        status = response.json().get("error", {}).get("status")
    except (ValueError, AttributeError):
        status = None
    code = status if isinstance(status, str) and _CODE.fullmatch(status) else None
    return f"HTTP {response.status_code} {code}" if code else f"HTTP {response.status_code}"
