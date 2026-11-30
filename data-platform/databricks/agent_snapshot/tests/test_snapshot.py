"""Agent delay snapshot assembly against the contract (no Spark)."""

import json
import sys
import unittest
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import jsonschema

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from snapshot_lib import DAY_TYPES, HOURS, SnapshotRuleError, assemble

CONTRACT = Path(__file__).resolve().parents[3] / "contracts" / "agent-delay-snapshot"
SCHEMA = json.loads((CONTRACT / "delay_snapshot.v1.schema.json").read_text())
NOW = datetime(2026, 11, 26, 16, 20, tzinfo=UTC)


def grid(route="99", sufficient_at=(("weekday", 8),)):
    for day_type in DAY_TYPES:
        for hour in HOURS:
            sufficient = (day_type, hour) in sufficient_at
            yield {
                "requested_route": route,
                "route_display_name": route,
                "day_type": day_type,
                "hour": hour,
                "sample_count": 214 if sufficient else 0,
                "trip_count": 41 if sufficient else 0,
                "service_date_count": 9 if sufficient else 0,
                "first_service_date": date(2026, 11, 10) if sufficient else None,
                "last_service_date": date(2026, 11, 25) if sufficient else None,
                "is_sufficient": sufficient,
                "median_delay_seconds": 120 if sufficient else None,
                "p90_delay_seconds": 390 if sufficient else None,
                # Spark returns DOUBLE as float, DECIMAL as Decimal; both must serialise.
                "late_sample_share": Decimal("0.12") if sufficient else None,
            }


KEYS = [{"route_key": "099", "route_display_name": "99"}]
DAYS = [{"service_date": date(2026, 12, 1), "day_type": "weekday"}]


class AssembleTest(unittest.TestCase):
    def test_a_full_grid_makes_a_document_the_schema_accepts(self):
        document = assemble(grid(), KEYS, DAYS, NOW)
        jsonschema.validate(document, SCHEMA)
        self.assertEqual(len(document["delays"]), 72)
        self.assertEqual(document["data_as_of"], "2026-11-25")
        self.assertEqual(document["generated_at_utc"], "2026-11-26T16:20:00Z")
        json.dumps(document)  # no Decimal or date left

    def test_the_contract_example_is_valid(self):
        for example in (CONTRACT / "examples").glob("*.json"):
            jsonschema.validate(json.loads(example.read_text()), SCHEMA)

    def test_a_hole_in_the_grid_fails_instead_of_writing(self):
        rows = list(grid())[1:]
        with self.assertRaisesRegex(SnapshotRuleError, "grid rows missing"):
            assemble(rows, KEYS, DAYS, NOW)

    def test_a_key_without_delay_rows_fails(self):
        keys = KEYS + [{"route_key": "r4", "route_display_name": "R4"}]
        with self.assertRaisesRegex(SnapshotRuleError, "without delay rows"):
            assemble(grid(), keys, DAYS, NOW)

    def test_percentiles_without_sufficient_evidence_fail(self):
        rows = list(grid())
        rows[5]["median_delay_seconds"] = 60
        with self.assertRaisesRegex(SnapshotRuleError, "without sufficient evidence"):
            assemble(rows, KEYS, DAYS, NOW)

    def test_a_display_name_that_resolves_elsewhere_fails(self):
        rows = list(grid())
        rows[0]["route_display_name"] = "99, R4"
        with self.assertRaisesRegex(SnapshotRuleError, "resolved to"):
            assemble(rows, KEYS, DAYS, NOW)

    def test_no_samples_anywhere_is_an_empty_snapshot(self):
        with self.assertRaisesRegex(SnapshotRuleError, "empty snapshot"):
            assemble(grid(sufficient_at=()), KEYS, DAYS, NOW)


if __name__ == "__main__":
    unittest.main()
