"""Bronze health conditions (no Spark)."""

import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bronze_health import coverage_cutoff, health_problems, uncovered_audits

NOW = datetime(2026, 11, 19, 20, 5, tzinfo=UTC)
HOUR = timedelta(minutes=60)
CLEAR = {"open": 0, "resolved": 2, "waived": 1}


def fresh(minutes=5):
    return {
        feed: NOW - timedelta(minutes=minutes)
        for feed in ("vehicle_positions", "trip_updates", "service_alerts")
    }


class HealthProblems(unittest.TestCase):
    def test_fresh_feeds_and_closed_quarantine_are_healthy(self):
        self.assertEqual(health_problems(fresh(), CLEAR, NOW, HOUR), [])

    def test_exactly_at_the_threshold_is_still_fresh(self):
        self.assertEqual(health_problems(fresh(60), CLEAR, NOW, HOUR), [])

    def test_a_stale_feed_is_named_with_its_age(self):
        last = fresh()
        last["trip_updates"] = NOW - timedelta(minutes=95)
        self.assertEqual(
            health_problems(last, CLEAR, NOW, HOUR),
            ["trip_updates: last successful capture 95 min ago"],
        )

    def test_a_feed_without_any_success_is_a_problem(self):
        last = fresh()
        del last["service_alerts"]
        self.assertEqual(
            health_problems(last, CLEAR, NOW, HOUR),
            ["service_alerts: no successful capture in Bronze"],
        )

    def test_an_empty_bronze_reports_every_realtime_feed(self):
        self.assertEqual(len(health_problems({}, CLEAR, NOW, HOUR)), 3)

    def test_static_schedule_age_is_not_checked(self):
        last = fresh()
        last["gtfs_schedule"] = NOW - timedelta(days=30)
        self.assertEqual(health_problems(last, CLEAR, NOW, HOUR), [])

    def test_open_quarantine_is_a_problem_but_closed_files_are_not(self):
        self.assertEqual(
            health_problems(
                fresh(), {"open": 2, "resolved": 5, "waived": 3}, NOW, HOUR
            ),
            ["2 quarantined file(s) open; see QUARANTINE.md"],
        )

    def test_problems_are_reported_together(self):
        self.assertEqual(len(health_problems({}, {"open": 1}, NOW, HOUR)), 4)

    def test_threshold_must_be_positive(self):
        for bad in (timedelta(0), timedelta(minutes=-5), 60):
            with self.subTest(max_age=bad), self.assertRaises(ValueError):
                health_problems(fresh(), CLEAR, NOW, bad)


START = NOW - timedelta(days=1)
SETTLED = NOW - timedelta(minutes=15)


class Coverage(unittest.TestCase):
    def test_an_audit_missing_from_both_tables_is_named(self):
        # KAN-36 acceptance: delete one capture_attempts row and the check says which.
        landing = [("audit/a.json", SETTLED - HOUR), ("audit/b.json", SETTLED - HOUR)]
        self.assertEqual(
            uncovered_audits(landing, ["audit/a.json"], START, SETTLED),
            ["audit/b.json"],
        )

    def test_converted_quarantined_and_waived_audits_are_covered(self):
        landing = [("audit/a.json", SETTLED - HOUR), ("audit/q.json", SETTLED - HOUR)]
        done = ["audit/a.json", "audit/q.json"]
        self.assertEqual(uncovered_audits(landing, done, START, SETTLED), [])

    def test_audits_up_to_the_start_are_not_expected(self):
        landing = [("audit/old.json", START), ("audit/older.json", START - HOUR)]
        self.assertEqual(uncovered_audits(landing, [], START, SETTLED), [])

    def test_all_expects_every_settled_audit(self):
        landing = [("audit/old.json", START - HOUR)]
        self.assertEqual(
            uncovered_audits(landing, [], None, SETTLED), ["audit/old.json"]
        )

    def test_unsettled_audits_are_the_next_runs_work(self):
        landing = [("audit/new.json", SETTLED), ("audit/newer.json", NOW)]
        self.assertEqual(uncovered_audits(landing, [], START, SETTLED), [])

    def test_uncovered_audits_are_a_problem_naming_the_first_few(self):
        refs = [f"audit/{n}.json" for n in range(5)]
        (problem,) = health_problems(fresh(), CLEAR, NOW, HOUR, refs)
        self.assertEqual(
            problem,
            "5 Landing audit(s) not in Bronze: audit/0.json, audit/1.json, "
            "audit/2.json and 2 more",
        )


if __name__ == "__main__":
    unittest.main()


class CoverageCutoffTest(unittest.TestCase):
    """The settle window counts back from the scan start, not the check."""

    def test_a_long_run_does_not_turn_files_written_during_it_into_gaps(self):
        # 2026-11-30: the scan started 22:15:52, the check ran 22:53, and audits
        # written at 22:20 were reported missing. They are the next run's work.
        scan = datetime(2026, 11, 30, 22, 15, 52, tzinfo=UTC)
        check = datetime(2026, 11, 30, 22, 53, tzinfo=UTC)
        cutoff = coverage_cutoff(scan.isoformat(), check, timedelta(minutes=15))
        self.assertEqual(cutoff, scan - timedelta(minutes=15))
        written_during = [
            ("audit/capture_attempts/x.json", scan + timedelta(minutes=4))
        ]
        self.assertEqual(uncovered_audits(written_during, [], None, cutoff), [])
        written_before = [
            ("audit/capture_attempts/y.json", scan - timedelta(minutes=20))
        ]
        self.assertEqual(
            uncovered_audits(written_before, [], None, cutoff),
            ["audit/capture_attempts/y.json"],
        )

    def test_a_missing_or_naive_scan_start_fails(self):
        with self.assertRaisesRegex(ValueError, "scan start missing"):
            coverage_cutoff("", NOW, timedelta(minutes=15))
        with self.assertRaisesRegex(ValueError, "no time zone"):
            coverage_cutoff("2026-11-30T22:15:52", NOW, timedelta(minutes=15))
