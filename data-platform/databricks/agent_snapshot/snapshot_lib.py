"""Assemble the agent delay snapshot (contracts/agent-delay-snapshot) from Gold rows.

No Spark here, so the rules are tested locally. The notebook reads the three Gold
tables, passes plain dicts in and writes what comes out. A document that would
break the contract raises instead of being written (M1): the agent would answer
every trip with "no data", which reads as "on time".
"""

from datetime import date, datetime

SCHEMA_VERSION = 1
DAY_TYPES = ("weekday", "saturday", "sunday")
HOURS = range(24)
DELAY_FIELDS = (
    "route_display_name",
    "day_type",
    "hour",
    "sample_count",
    "trip_count",
    "service_date_count",
    "first_service_date",
    "last_service_date",
    "is_sufficient",
    "median_delay_seconds",
    "p90_delay_seconds",
    "late_sample_share",
)


class SnapshotRuleError(ValueError):
    """The Gold rows would make a snapshot that breaks the contract."""


def _iso(value):
    return value.isoformat() if isinstance(value, date | datetime) else value


def assemble(delay_rows, key_rows, day_rows, generated_at_utc):
    """The snapshot document for agent_route_hour_delay, agent_route_keys and
    agent_day_types rows (dicts keyed by column name)."""
    delays = []
    seen = set()
    for row in delay_rows:
        if row["route_display_name"] != row["requested_route"]:
            raise SnapshotRuleError(
                f"{row['requested_route']!r} resolved to {row['route_display_name']!r}"
            )
        item = {field: _iso(row[field]) for field in DELAY_FIELDS}
        if item["late_sample_share"] is not None:
            item["late_sample_share"] = float(item["late_sample_share"])
        if not item["is_sufficient"] and item["median_delay_seconds"] is not None:
            raise SnapshotRuleError(f"percentiles without sufficient evidence: {item}")
        seen.add((item["route_display_name"], item["day_type"], item["hour"]))
        delays.append(item)
    routes = {route for route, _, _ in seen}
    missing = [
        (route, day_type, hour)
        for route in sorted(routes)
        for day_type in DAY_TYPES
        for hour in HOURS
        if (route, day_type, hour) not in seen
    ]
    if missing:
        raise SnapshotRuleError(
            f"{len(missing)} grid rows missing, first {missing[:3]}"
        )
    route_keys = {row["route_key"]: row["route_display_name"] for row in key_rows}
    dangling = sorted(set(route_keys.values()) - routes)
    if dangling:
        raise SnapshotRuleError(f"route keys without delay rows: {dangling[:5]}")
    day_types = {_iso(row["service_date"]): row["day_type"] for row in day_rows}
    last_dates = [d["last_service_date"] for d in delays if d["last_service_date"]]
    if not delays or not route_keys or not day_types or not last_dates:
        raise SnapshotRuleError("empty snapshot: no delays, keys, day types or samples")
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": generated_at_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_as_of": max(last_dates),
        "route_keys": route_keys,
        "day_types": day_types,
        "delays": sorted(
            delays, key=lambda d: (d["route_display_name"], d["day_type"], d["hour"])
        ),
    }
