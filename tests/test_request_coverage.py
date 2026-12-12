import unittest

from check import check


def samples(name, points, **labels):
    return {"metric": {"job": "app", "__name__": name, **labels}, "values": points}


def traffic_gap(start, end, times, *counters):
    series = [samples("up", [(ts, "1") for ts in times])]
    series.extend(samples("http_requests_total", points, endpoint=f"/{idx}")
                  for idx, points in enumerate(counters))
    return check.first_request_gap(series, start, end)


def replica(zone, times, counts):
    return [
        samples("up", [(ts, 1) for ts in times], instance="app:8000", zone=zone),
        samples("http_requests_total", list(zip(times, counts)), instance="app:8000", zone=zone,
                endpoint="/checkout", method="POST", status="200"),
    ]


class RequestCoverageTests(unittest.TestCase):
    def test_busy_replica_keeps_traffic_active_but_cannot_hide_a_peer_reset(self):
        east = replica("east", [85, 100, 115, 130], [7, 7, 7, 7])
        west = replica("west", [90, 105, 120, 135], [1, 2, 3, 4])
        self.assertIsNone(check.first_request_gap(east + west, 92, 125))
        reset = replica("east", [85, 100, 115, 130], [7, 7, 1, 2])
        self.assertEqual(check.first_request_gap(west + reset, 92, 125),
                         check.ObservationGap(115, "traffic_unknown"))

    def test_replica_silence_requires_fifteen_seconds_of_shared_flat_counters(self):
        east = replica("east", [85, 100, 115, 130], [1, 2, 2, 2])
        west = replica("west", [90, 105, 120, 135], [1, 2, 2, 3])
        # East is idle from 100 to 130, west only from 105 to 120.
        self.assertIsNone(check.first_request_gap(east + west, 92, 119.999))
        self.assertEqual(check.first_request_gap(east + west, 92, 120),
                         check.ObservationGap(105, "traffic_silent"))
        self.assertEqual(check.first_request_gap(west + east, 92, 130),
                         check.ObservationGap(105, "traffic_silent"))

    def test_resumed_traffic_does_not_hide_internal_pause(self):
        times = [85, 100, 115, 130, 145]
        busy = list(zip(times, [5, 12, 12, 20, 26]))
        idle_route = list(zip(times, [0] * len(times)))
        self.assertEqual(traffic_gap(89, 142, times, busy, idle_route),
                         check.ObservationGap(100, "traffic_silent"))

    def test_one_active_route_or_new_label_is_enough(self):
        times = [85, 100, 115, 130]
        old = list(zip(times, [0, 0, 0, 0]))
        dynamic = [(100, 3), (115, 4), (130, 5)]
        self.assertIsNone(traffic_gap(86, 130, times, old, dynamic))

    def test_disappearing_reset_and_invalid_labels_cannot_be_masked_by_growth(self):
        for last in (None, "1", "NaN", "+Inf", "-1"):
            with self.subTest(last=last):
                times = [90, 105, 120]
                rising = [(90, 1), (105, 10), (120, 30)]
                second = [(90, 9), (105, 12)] + ([(120, last)] if last is not None else [])
                self.assertEqual(traffic_gap(91, 121, times, rising, second),
                                 check.ObservationGap(120, "traffic_unknown"))
                self.assertIsNone(traffic_gap(91, 120, times, rising, second))

    def test_up_without_counter_data_and_expired_evidence(self):
        cases = [
            (100, 118, [95, 110], [], 100),
            (100, 118, [95, 110], [(95, 3)], 110),
            (100, 118, [105, 115], [(105, 3), (115, 5)], 100),
            (100, 145, [95, 140], [(95, 3), (140, 8)], 125),
            (100, 135.006, [105.005], [(105.005, 3)], 100),
            (105.005, 135.006, [105.005], [(105.005, 3)], 135.005),
        ]
        for start, end, times, counter, expected in cases:
            with self.subTest(start=start, end=end, times=times):
                self.assertEqual(traffic_gap(start, end, times, counter),
                                 check.ObservationGap(expected, "traffic_unknown"))

    def test_only_confirmed_flat_overlap_counts(self):
        times = [85, 100, 114.9, 129.9, 144.9]
        counter = list(zip(times, [1, 2, 2, 2, 3]))
        self.assertIsNone(traffic_gap(91, 114.999, times, counter))
        self.assertEqual(traffic_gap(91, 115, times, counter),
                         check.ObservationGap(100, "traffic_silent"))
        self.assertIsNone(traffic_gap(115, 142, times, counter))
        self.assertEqual(traffic_gap(114, 142, times, counter),
                         check.ObservationGap(114, "traffic_silent"))

    def test_acceptable_unsampled_tail_and_later_change_do_not_invalidate_history(self):
        self.assertIsNone(traffic_gap(100, 130, [100], [(100, 3)]))
        self.assertIsNone(traffic_gap(100, 113, [100, 115, 130], [(100, 3), (115, 4), (130, 4)]))
        self.assertIsNone(traffic_gap(100, 118, [100, 145], [(100, 3), (145, 3)]))

    def test_failed_app_scrapes_do_not_supply_request_snapshots(self):
        series = [
            samples("up", [(90, "1"), (105, "0"), (120, "1")]),
            samples("http_requests_total", [(90, "4"), (105, "4"), (120, "14")]),
        ]
        self.assertIsNone(check.first_request_gap(series, 90, 120))
