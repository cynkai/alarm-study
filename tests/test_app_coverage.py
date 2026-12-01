import unittest
from unittest.mock import patch

from check import check


def vector(name, values, instance="app:8000", job="app"):
    return {
        "metric": {"job": job, "instance": instance, "__name__": name},
        "values": [[ts, str(value)] for ts, value in values],
    }


class AppCoverageTests(unittest.TestCase):
    def test_checks_only_app_and_excludes_failures_at_end(self):
        rows = [
            vector("up", [(99, 1), (114, 1), (120, 0)]),
            vector("process_start_time_seconds", [(99, 50), (114, 50), (130, 120)]),
            vector("up", [(99, 0)], job="prometheus"),
        ]
        self.assertIsNone(check.first_app_gap(rows, 100, 120))

    def test_failed_or_missing_app_scrapes_block_healthy_prometheus(self):
        process = vector("process_start_time_seconds", [(99, 50), (114, 50), (129, 50)])
        healthy_prometheus = vector("up", [(99, 1), (114, 1), (129, 1)], job="prometheus")
        for samples, expected in [
            ([], 100),
            ([(101, 1), (115, 1)], 100),
            ([(99, 1), (114, 0), (129, 1)], 114),
            ([(99, 1), (129.001, 1)], 129),
            ([(100, 1)], 130),
        ]:
            with self.subTest(samples=samples):
                gap = check.first_app_gap([process, healthy_prometheus, vector("up", samples)], 100, 136)
                self.assertEqual(gap, check.ObservationGap(expected, "app_coverage"))

    def test_process_samples_must_match_the_scraped_app(self):
        up = vector("up", [(99, 1), (114, 1), (129, 1)])
        other = vector("process_start_time_seconds", [(99, 80), (114, 80), (129, 80)], instance="old:8000")
        for samples, expected in [([], 100), ([(99, 50)], 129)]:
            with self.subTest(samples=samples):
                rows = [up, other, vector("process_start_time_seconds", samples)]
                self.assertEqual(check.first_app_gap(rows, 100, 136), check.ObservationGap(expected, "app_coverage"))

    def test_quick_restart_seen_after_end_uses_actual_epoch(self):
        up = vector("up", [(99, 1), (114, 1)])
        for started, expected in [(118, check.ObservationGap(118, "app_restart")), (120, None), (121, None)]:
            with self.subTest(started=started):
                process = vector("process_start_time_seconds", [(99, 50), (114, 50), (129, started)])
                self.assertEqual(check.first_app_gap([up, process], 100, 120), expected)

    def test_earliest_of_scrape_gap_and_app_restart_wins(self):
        up = vector("up", [(99, 1), (114, 0), (129, 1)])
        for restart, expected in [(108, (108, "app_restart")), (120, (114, "app_coverage"))]:
            with self.subTest(restart=restart):
                process = vector("process_start_time_seconds", [(99, 50), (129, restart)])
                self.assertEqual(check.first_app_gap([up, process], 100, 135), check.ObservationGap(*expected))

    def test_later_target_does_not_invalidate_a_completed_window(self):
        rows = [
            vector("up", [(99, 1), (114, 1)]),
            vector("process_start_time_seconds", [(99, 50), (114, 50)]),
            vector("up", [(130, 1)], instance="later:8000"),
            vector("process_start_time_seconds", [(130, 125)], instance="later:8000"),
        ]
        self.assertIsNone(check.first_app_gap(rows, 100, 120))

    def test_live_check_waits_for_first_scrape_after_end_to_reveal_restart(self):
        before = [
            vector("up", [(85, 1), (100, 1)]),
            vector("process_start_time_seconds", [(85, 50), (100, 50)]),
            vector("http_requests_total", [(85, 10), (100, 20)]),
        ]
        after = [
            vector("up", [(85, 1), (100, 1), (115, 1)]),
            vector("process_start_time_seconds", [(85, 50), (100, 50), (115, 103)]),
            vector("http_requests_total", [(85, 10), (100, 20), (115, 2)]),
        ]
        with (
            patch.object(check.time, "time", side_effect=[105, 116]),
            patch.object(check.time, "sleep") as sleep,
            patch.object(check, "api", side_effect=[{"result": before}, {"result": after}]),
        ):
            self.assertEqual(check.first_workload_gap(90, 105), check.ObservationGap(103, "app_restart"))
        sleep.assert_called_once()

    def test_end_without_a_covering_scrape_stops_at_the_deadline(self):
        before = [
            vector("up", [(85, 1), (100, 1)]),
            vector("process_start_time_seconds", [(85, 50), (100, 50)]),
            vector("http_requests_total", [(85, 10), (100, 20)]),
        ]
        with (
            patch.object(check.time, "time", side_effect=[134.5, 135]),
            patch.object(check.time, "sleep") as sleep,
            patch.object(check, "api", return_value={"result": before}),
        ):
            self.assertEqual(check.first_workload_gap(90, 105), check.ObservationGap(105, "app_boundary"))
        sleep.assert_called_once_with(0.5)

    def test_invalid_or_unrelated_tail_evidence_does_not_close_the_window(self):
        for process_epoch, count, request_target in [(0, 30, "app:8000"), (50, -1, "app:8000"), (50, 30, "other:8000")]:
            with self.subTest(process_epoch=process_epoch, count=count, request_target=request_target):
                rows = [
                    vector("up", [(85, 1), (100, 1), (115, 1)]),
                    vector("process_start_time_seconds", [(85, 50), (100, 50), (115, process_epoch)]),
                    vector("http_requests_total", [(85, 10), (100, 20)]),
                    vector("http_requests_total", [(115, count)], instance=request_target),
                ]
                with patch.object(check, "api", return_value={"result": rows}), patch.object(check.time, "time", return_value=135):
                    self.assertEqual(check.first_workload_gap(90, 105), check.ObservationGap(105, "app_boundary"))
