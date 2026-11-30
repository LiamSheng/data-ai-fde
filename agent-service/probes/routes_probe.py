"""Spike [2026-11-30]: what Google's Routes API returns for a Metro Vancouver transit
trip, and how well its lines and stops match TransLink's static GTFS.

Questions this answers (docs/agent: trip-planning tool):
  1. Does a transit step carry any GTFS id (route_id, stop_id), or only names and
     coordinates? Every key under transitDetails is listed, so an unexpected field shows.
  2. Does transitLine.nameShort equal routes.txt route_short_name ("99"? "099"?)?
  3. How far is Google's stop from the nearest stops.txt stop, and is the nearest one
     the right one (same name), or a neighbouring bay or the opposite direction?

    cd agent-service
    op run --env-file .env -- uv run python probes/routes_probe.py \
        --gtfs probes/out/google_transit.zip [--trip "A|B" ...]

Needs GOOGLE_MAPS_API_KEY (Routes API enabled). Without --trip it runs three default
trips: three requests, inside the free monthly cap. Raw responses go to probes/out/
(git-ignored: Google's terms limit storing its content; delete them after the spike).
Standard library only, so it runs without touching the service's dependencies.
"""

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path

URL = "https://routes.googleapis.com/directions/v2:computeRoutes"
# Only what the spike needs; the field mask also decides the billed SKU.
FIELD_MASK = ",".join(
    [
        "routes.duration",
        "routes.legs.steps.travelMode",
        "routes.legs.steps.transitDetails",
    ]
)
DEFAULT_TRIPS = [
    ("Metrotown Station, Burnaby, BC", "UBC Bus Exchange, Vancouver, BC"),
    ("Langley Centre, Langley, BC", "Waterfront Station, Vancouver, BC"),
    ("Surrey Central Station, Surrey, BC", "Vancouver International Airport, Richmond, BC"),
]
OUT = Path(__file__).parent / "out"


def compute_routes(origin, destination, key):
    body = {
        "origin": {"address": origin},
        "destination": {"address": destination},
        "travelMode": "TRANSIT",
        "computeAlternativeRoutes": True,
        "languageCode": "en",
    }
    request = urllib.request.Request(
        URL,
        data=json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": key,
            "X-Goog-FieldMask": FIELD_MASK,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        # The body names the problem (API not enabled, key restricted, billing off).
        raise SystemExit(f"HTTP {error.code}: {error.read().decode()[:800]}") from None


def load_gtfs(path):
    with zipfile.ZipFile(path) as archive:

        def rows(name):
            with archive.open(name) as raw:
                return list(csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig")))

        return rows("stops.txt"), rows("routes.txt")


def metres(a_lat, a_lng, b_lat, b_lng):
    phi1, phi2 = math.radians(a_lat), math.radians(b_lat)
    d_phi, d_lambda = phi2 - phi1, math.radians(b_lng - a_lng)
    h = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * 6_371_000 * math.asin(math.sqrt(h))


def normalise(name):
    return re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()


def similarity(a, b):
    return SequenceMatcher(None, " ".join(normalise(a)), " ".join(normalise(b))).ratio()


def nearest_stops(stop, stops, n=3):
    lat_lng = stop.get("location", {}).get("latLng", {})
    lat, lng = lat_lng.get("latitude"), lat_lng.get("longitude")
    if lat is None or lng is None:
        return []
    ranked = sorted(
        (metres(lat, lng, float(s["stop_lat"]), float(s["stop_lon"])), s)
        for s in stops
        if s.get("stop_lat") and s.get("stop_lon")
    )
    return [(d, s, similarity(stop.get("name", ""), s.get("stop_name", ""))) for d, s in ranked[:n]]


def matching_routes(line, routes):
    short = (line.get("nameShort") or "").strip()
    exact = [r for r in routes if r.get("route_short_name", "").strip() == short]
    # A zero-padded or otherwise reformatted short name would only match loosely.
    unpadded = short.lstrip("0")
    loose = [
        r
        for r in routes
        if r not in exact and short and r.get("route_short_name", "").lstrip("0") == unpadded
    ]
    return short, exact, loose


def keys(obj, prefix=""):
    """Every key path in obj, so a field we did not expect (an id) is visible."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield f"{prefix}{k}"
            yield from keys(v, f"{prefix}{k}.")
    elif isinstance(obj, list) and obj:
        yield from keys(obj[0], f"{prefix}[]")


def report(origin, destination, data, gtfs):
    print(f"\n=== {origin}  ->  {destination}")
    routes = data.get("routes", [])
    if not routes:
        print("  no routes returned")
        return set()
    seen = set()
    for i, route in enumerate(routes, 1):
        print(f"  route {i}: {route.get('duration')}")
        for leg in route.get("legs", []):
            for step in leg.get("steps", []):
                details = step.get("transitDetails")
                if not details:
                    continue
                seen.update(keys(details))
                line = details.get("transitLine", {})
                stops = details.get("stopDetails", {})
                vehicle = line.get("vehicle", {}).get("name", {}).get("text")
                agency = ", ".join(a.get("name", "") for a in line.get("agencies", []))
                print(
                    f"    {vehicle} {line.get('nameShort')!r} / {line.get('name')!r}"
                    f" ({agency}) headsign {details.get('headsign')!r}"
                )
                for end in ("departureStop", "arrivalStop"):
                    stop = stops.get(end, {})
                    print(f"      {end}: {stop.get('name')!r} {stop.get('location', {})}")
                    if gtfs:
                        for d, s, sim in nearest_stops(stop, gtfs[0]):
                            print(
                                f"        {d:6.0f} m  name~{sim:.2f}  stop_id={s['stop_id']}"
                                f" code={s.get('stop_code')} {s.get('stop_name')!r}"
                            )
                if gtfs:
                    short, exact, loose = matching_routes(line, gtfs[1])
                    found = [r["route_id"] for r in exact] or [
                        f"loose:{r['route_id']}/{r['route_short_name']}" for r in loose
                    ]
                    print(f"      routes.txt for nameShort {short!r}: {found or 'NO MATCH'}")
    return seen


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--gtfs", type=Path, help="TransLink static GTFS zip (stops, routes)")
    parser.add_argument("--trip", action="append", help='"origin|destination", repeatable')
    args = parser.parse_args()
    key = os.environ.get("GOOGLE_MAPS_API_KEY")
    if not key:
        raise SystemExit("GOOGLE_MAPS_API_KEY is not set")
    trips = [tuple(t.split("|", 1)) for t in args.trip] if args.trip else DEFAULT_TRIPS
    gtfs = load_gtfs(args.gtfs) if args.gtfs else None
    OUT.mkdir(exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    all_keys = set()
    for n, (origin, destination) in enumerate(trips, 1):
        data = compute_routes(origin.strip(), destination.strip(), key)
        (OUT / f"{stamp}_trip{n}.json").write_text(json.dumps(data, indent=2))
        all_keys |= report(origin, destination, data, gtfs)
    print("\nEvery key seen under transitDetails:")
    for k in sorted(all_keys):
        print(f"  {k}")
    ids = [k for k in all_keys if re.search(r"(^|\.)(id|.*Id|.*_id)$", k)]
    print(f"\nId-like keys: {ids or 'none'}")


if __name__ == "__main__":
    sys.exit(main())
