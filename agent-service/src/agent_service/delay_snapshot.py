"""The delay snapshot: Gold's answers, exported once a day, read at startup.

docs/agent/plan-trip-contract.md section 4 [2026-11-30]. Every number here comes
from route_delay_summary itself, run on Databricks for each route x day type x
hour; the route lookup keys and the day types come from the same dbt models the
function reads. This module only looks things up: it re-implements no measurement
rule, no route matching and no calendar (M2). Its one rule of its own is
normalising a key (lower case, surrounding spaces), which the function also does.

File format (JSON, schema_version 1):

    {
      "schema_version": 1,
      "generated_at_utc": "2026-11-26T16:20:00Z",
      "data_as_of": "2026-11-25",                  latest service date in the fact
      "route_keys": {"099": "99", "99": "99", "expo line": "Expo Line", ...},
      "day_types": {"2026-11-30": "weekday", ...},  every date the tool may plan for
      "delays": [ {route_display_name, day_type, hour, sample_count, trip_count,
                   service_date_count, first_service_date, last_service_date,
                   is_sufficient, median_delay_seconds, p90_delay_seconds,
                   late_sample_share}, ... ]
    }

A file that is missing or not in this shape stops startup (M1): the service would
otherwise answer every trip with "no data", which reads as "on time".

[2026-12-01] The source is a local path or a gs:// URI. The slice job writes the
file to an external volume in gs://transit-agent-snapshot-26/volume/, so the
service downloads it at startup with Application Default Credentials (your gcloud
login locally, the service account on Cloud Run) instead of anyone copying it.
It is read once: a newer snapshot reaches the service on its next start.
"""

import asyncio
import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import quote

import httpx

SCHEMA_VERSION = 1
DAY_TYPES = frozenset({"weekday", "saturday", "sunday"})


class SnapshotError(ValueError):
    """The snapshot file is missing or does not match the contract."""


@dataclass(frozen=True)
class DelayRow:
    """One route_delay_summary answer for a route, day type and one-hour window."""

    route_display_name: str
    day_type: str
    hour: int
    sample_count: int
    trip_count: int
    service_date_count: int
    first_service_date: str | None
    last_service_date: str | None
    is_sufficient: bool
    # The function returns these only with sufficient evidence; None otherwise.
    median_delay_seconds: int | None
    p90_delay_seconds: int | None
    late_sample_share: float | None


async def fetch(source: str, client: httpx.AsyncClient, token=None) -> "DelaySnapshot":
    """The snapshot from a path or a gs://bucket/object URI. `token` returns an
    OAuth access token; it defaults to Application Default Credentials. Any
    failure raises SnapshotError, which stops startup."""
    if not source.startswith("gs://"):
        return await asyncio.to_thread(DelaySnapshot.load, source)  # file I/O off the loop (M10)
    bucket, _, name = source.removeprefix("gs://").partition("/")
    if not bucket or not name:
        raise SnapshotError(f"{source!r} is not gs://bucket/object")
    try:
        access_token = await asyncio.to_thread(
            token or _adc_token
        )  # blocking I/O off the loop (M10)
        response = await client.get(
            f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name, safe='')}",
            params={"alt": "media"},
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
        response.raise_for_status()
        raw = response.json()
    except httpx.HTTPStatusError as error:
        raise SnapshotError(
            f"cannot download {source}: HTTP {error.response.status_code}"
        ) from None
    except Exception as error:  # noqa: BLE001 - any cause means no snapshot, and startup stops
        raise SnapshotError(f"cannot download {source}: {type(error).__name__}") from None
    return DelaySnapshot.parse(raw)


def _adc_token() -> str:
    import google.auth
    import google.auth.transport.requests

    credentials, _ = google.auth.default(
        scopes=["https://www.googleapis.com/auth/devstorage.read_only"]
    )
    credentials.refresh(google.auth.transport.requests.Request())
    return credentials.token


def normalise_key(key: str) -> str:
    return key.strip().lower()


@dataclass(frozen=True)
class DelaySnapshot:
    data_as_of: str
    generated_at_utc: str
    route_keys: dict[str, str]
    day_types: dict[str, str]
    delays: dict[tuple[str, str, int], DelayRow]

    @classmethod
    def load(cls, path: str | Path) -> "DelaySnapshot":
        try:
            raw = json.loads(Path(path).read_text())
        except (OSError, ValueError) as error:
            raise SnapshotError(f"cannot read delay snapshot {path}: {error}") from error
        return cls.parse(raw)

    @classmethod
    def parse(cls, raw: dict) -> "DelaySnapshot":
        try:
            if raw["schema_version"] != SCHEMA_VERSION:
                raise SnapshotError(
                    f"schema_version {raw['schema_version']}, want {SCHEMA_VERSION}"
                )
            route_keys = {normalise_key(k): str(v) for k, v in raw["route_keys"].items()}
            day_types = {str(d): str(t) for d, t in raw["day_types"].items()}
            if not set(day_types.values()) <= DAY_TYPES:
                raise SnapshotError(f"unknown day types {set(day_types.values()) - DAY_TYPES}")
            delays = {}
            for item in raw["delays"]:
                row = DelayRow(**item)
                key = (row.route_display_name, row.day_type, row.hour)
                if key in delays:
                    raise SnapshotError(f"duplicate delay row {key}")
                # The function's own rule: no percentiles without sufficient evidence.
                if not row.is_sufficient and row.median_delay_seconds is not None:
                    raise SnapshotError(f"{key} has percentiles without sufficient evidence")
                delays[key] = row
            snapshot = cls(
                data_as_of=str(raw["data_as_of"]),
                generated_at_utc=str(raw["generated_at_utc"]),
                route_keys=route_keys,
                day_types=day_types,
                delays=delays,
            )
        except (KeyError, TypeError) as error:
            raise SnapshotError(f"delay snapshot does not match the contract: {error!r}") from error
        if not delays or not route_keys or not day_types:
            raise SnapshotError("delay snapshot is empty")
        unknown = set(route_keys.values()) - {k[0] for k in delays}
        if unknown:
            raise SnapshotError(
                f"route keys point at routes without delay rows: {sorted(unknown)[:5]}"
            )
        return snapshot

    def route(self, key: str | None) -> str | None:
        """The route display name for a line key, or None when Gold has no such route."""
        if key is None or not key.strip():
            return None
        return self.route_keys.get(normalise_key(key))

    def day_type(self, day: date) -> str | None:
        """Gold's day type for a service date (holidays run as sunday), or None when
        the date is outside the snapshot."""
        return self.day_types.get(day.isoformat())

    def delay(self, route_display_name: str, day_type: str, hour: int) -> DelayRow | None:
        return self.delays.get((route_display_name, day_type, hour))
