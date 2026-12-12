import unittest
from unittest.mock import patch

from check import check


def vector(name, values, instance="app:8000", job="app", **labels):
    return {
        "metric": {"job": job, "instance": instance, "__name__": name, **labels},
        "values": [[ts, str(value)] for ts, value in values],
    }


def app_target(times, **labels):
    return [
        vector("up", [(ts, 1) for ts in times], **labels),
        vector("process_start_time_seconds", [(ts, 50) for ts in times], **labels),
        vector("http_requests_total", [(ts, ts) for ts in times], endpoint="/pay", **labels),
    ]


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

    def check_at_deadline(self, rows):
        with (
            patch.object(check.time, "time", return_value=135),
            patch.object(check, "api", return_value={"result": rows}),
        ):
            return check.first_workload_gap(90, 105)

    def test_new_target_cannot_close_the_window_for_an_earlier_target(self):
        before = app_target([85, 100], zone="east")
        for replacement in ({"instance": "new:8000", "zone": "east"}, {"zone": "west"}):
            with self.subTest(replacement=replacement):
                after = app_target([115], **replacement)
                self.assertEqual(self.check_at_deadline(before + after), check.ObservationGap(105, "app_boundary"))
                complete = app_target([85, 100, 115], zone="east")
                self.assertIsNone(self.check_at_deadline(complete + after))

    def test_healthy_targets_can_be_scraped_at_different_times(self):
        rows = app_target([85, 100, 115], zone="east") + app_target([80, 95, 110], zone="west")
        self.assertIsNone(self.check_at_deadline(rows))

    def test_exported_route_label_preserves_the_scrape_endpoint(self):
        rows = app_target([85, 100, 115])
        for row in rows:
            if row["metric"]["__name__"] == "http_requests_total":
                row["metric"]["exported_endpoint"] = row["metric"]["endpoint"]
            row["metric"]["endpoint"] = "east"
        self.assertIsNone(self.check_at_deadline(rows))
        rows[-1]["metric"]["endpoint"] = "west"
        self.assertEqual(self.check_at_deadline(rows), check.ObservationGap(90, "traffic_unknown"))

    def test_each_target_needs_its_own_aligned_closing_samples(self):
        east = app_target([85, 100, 115], zone="east")
        for missing in ("up", "process_start_time_seconds", "http_requests_total"):
            with self.subTest(missing=missing):
                west = app_target([85, 100, 115], zone="west")
                for row in west:
                    if row["metric"]["__name__"] == missing:
                        row["values"][-1][0] = 116
                self.assertEqual(self.check_at_deadline(east + west), check.ObservationGap(105, "app_boundary"))

    def test_busy_target_cannot_mask_missing_counters_on_a_peer(self):
        east = app_target([85, 100, 115], zone="east")
        for peer_labels in ({"zone": "west"}, {}):
            with self.subTest(peer_labels=peer_labels):
                peer = [row for row in app_target([85, 100, 115], **peer_labels)
                        if row["metric"]["__name__"] != "http_requests_total"]
                self.assertEqual(self.check_at_deadline(east + peer), check.ObservationGap(90, "traffic_unknown"))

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
        later = app_target([110], instance="new:8000")
        with (
            patch.object(check.time, "time", side_effect=[110, 116]),
            patch.object(check.time, "sleep") as sleep,
            patch.object(check, "api", side_effect=[{"result": before + later}, {"result": after + later}]),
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
