import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from check import check


RECORD = "/etc/prometheus/rules/checkout.yml;inputs"
OTHER = "/etc/prometheus/rules/other.yml;inputs"
FAILURES = "prometheus_rule_evaluation_failures_total"
INVENTORY = "prometheus_rule_group_rules"


def observations(timestamps, counters):
    def row(metric, values, **labels):
        return {
            "metric": {"job": "prometheus", "instance": "localhost:9090", "__name__": metric, **labels},
            "values": [[ts, str(value)] for ts, value in zip(timestamps, values, strict=True)],
        }

    ones = [1] * len(timestamps)
    rows = [row("up", ones)]
    for group, counts in counters.items():
        rows.append(row(INVENTORY, ones, rule_group=group))
        rows.append(row(FAILURES, counts, rule_group=group))
    return rows


class RuleEvaluationTests(unittest.TestCase):
    def test_recovered_group_is_identified_by_file_and_group(self):
        rows = observations([85, 100, 115, 130], {
            OTHER: [3, 3, 3, 3], RECORD: [2, 2, 4, 4],
        })
        gap = check.rule_evaluation_gap(rows, 90, 128)
        self.assertEqual((gap.reason, gap.group), ("rule_failure", RECORD))

    def test_only_deltas_in_scrape_intervals_overlapping_the_report_matter(self):
        times = [70, 85, 100, 115, 130, 145]
        for counts, withheld in (
            ([0, 2, 2, 2, 2, 9], False),  # Increase before opening and after closing sample.
            ([2, 2, 3, 3, 3, 3], True),   # First delta straddles start.
            ([2, 2, 2, 2, 3, 3], True),   # Last delta straddles end.
        ):
            with self.subTest(counts=counts):
                gap = check.rule_evaluation_gap(observations(times, {RECORD: counts}), 90, 120)
                self.assertEqual(gap is not None, withheld)

    def test_missing_or_invalid_group_evidence_does_not_establish_zero_failures(self):
        times = [85, 100, 115, 130]
        for bad in (None, "NaN", "+Inf", -1, 1):
            with self.subTest(bad=bad):
                rows = observations(times, {RECORD: [2, 2, 2, 2], OTHER: [0, 0, 0, 0]})
                values = next(row["values"] for row in rows if row["metric"]["__name__"] == FAILURES
                              and row["metric"]["rule_group"] == RECORD)
                if bad is None:
                    del values[2]
                else:
                    values[2][1] = str(bad)
                gap = check.rule_evaluation_gap(rows, 90, 125)
                self.assertEqual((gap.reason, gap.group), ("rule_coverage", RECORD))
        rows = observations(times, {RECORD: [0] * 4, OTHER: [0] * 4})
        missing_group = [row for row in rows if not (
            row["metric"]["__name__"] == FAILURES and row["metric"]["rule_group"] == RECORD
        )]
        self.assertEqual(check.rule_evaluation_gap(missing_group, 90, 125).group, RECORD)
        self.assertEqual(check.rule_evaluation_gap(observations(times, {}), 90, 125).reason, "rule_coverage")

    def test_waits_for_a_self_scrape_to_close_the_frozen_window(self):
        before = observations([85, 100, 115], {RECORD: [0, 0, 0]})
        after = observations([85, 100, 115, 130, 145], {RECORD: [0, 0, 0, 0, 1]})
        with (
            patch.object(check.time, "time", return_value=120) as clock,
            patch.object(check.time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 145)) as sleep,
            patch.object(check, "api", side_effect=[{"result": before}, {"result": after}]),
        ):
            self.assertIsNone(check.first_rule_evaluation_gap(90, 120))
        sleep.assert_called_once()
        with (
            patch.object(check.time, "time", return_value=150),
            patch.object(check.time, "sleep") as sleep,
            patch.object(check, "api", return_value={"result": before}),
        ):
            self.assertEqual(check.first_rule_evaluation_gap(90, 120).reason, "rule_boundary")
        sleep.assert_not_called()

    def test_failed_post_run_scrape_can_be_followed_by_a_valid_closing_sample(self):
        for last in (3, 4):
            rows = observations([85, 100, 115, 145], {RECORD: [3, 3, 3, last]})
            rows[0]["values"].insert(3, [130, "0"])
            gap = check.rule_evaluation_gap(rows, 90, 120)
            self.assertEqual(gap.reason if gap else None, "rule_failure" if last == 4 else None)

    def test_new_group_with_zero_failures_and_removed_group(self):
        rows = observations([85, 100, 115, 130], {RECORD: [0]*4, OTHER: [0]*4})
        for row in rows:
            if row["metric"].get("rule_group") == OTHER:
                row["values"].pop(0)
        self.assertIsNone(check.rule_evaluation_gap(rows, 90, 120))
        for row in rows:
            if row["metric"].get("rule_group") == OTHER:
                row["values"].pop()
        gap = check.rule_evaluation_gap(rows, 90, 120)
        self.assertEqual((gap.reason, gap.group), ("rule_coverage", OTHER))

    def test_failed_input_group_withholds_cli_results_during_run_and_after_recovery(self):
        events = [
            {"event": "armed", "run_id": "chosen", "start": 1000, "end": 1060},
            {"event": "on", "run_id": "chosen", "ts": 1000},
            {"event": "rule_snapshot", "run_id": "chosen", "ts": 1001, "rules": [
                {"name": "CheckoutFailure", "file": "alerts.yml", "group": "alerts", "labels": {}, "duration": 0},
            ]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, "fault.log")
            log.write_text("\n".join(map(json.dumps, events)))
            for now, failure_at, as_json in (
                (1030, 1015, False), (1200, 1015, True), (1200, 1080, True),
            ):
                with self.subTest(now=now, failure_at=failure_at, as_json=as_json):
                    def api(path, params):
                        if path == "/api/v1/query_range" and params["query"] == "ALERTS":
                            return {"result": []}
                        self.assertEqual(path, "/api/v1/query")
                        self.assertIn(FAILURES, params["query"])
                        self.assertIn(INVENTORY, params["query"])
                        times = list(range(385, int(params["time"]) + 1, 15))
                        return {"result": observations(times, {
                            RECORD: [3 + int(ts >= failure_at) for ts in times],
                            "alerts.yml;alerts": [0] * len(times),
                        })}

                    with (
                        patch.object(check, "LOG", log),
                        patch.object(check.time, "time", return_value=now),
                        patch.object(check, "first_prometheus_gap", return_value=None),
                        patch.object(check, "first_workload_gap", return_value=None),
                        patch.object(check, "api", side_effect=api) as queries,
                        redirect_stdout(io.StringIO()) as output,
                        redirect_stderr(io.StringIO()) as errors,
                    ):
                        code = check.result(run_id="chosen", as_json=as_json)
                    if failure_at < 1060:
                        self.assertEqual(code, 1)
                        self.assertIn(RECORD, errors.getvalue() if as_json else output.getvalue())
                        self.assertNotIn("장애 중 울림 없음", output.getvalue())
                        if as_json:
                            self.assertEqual(output.getvalue(), "")
                        self.assertFalse(any(c.args[0] == "/api/v1/query_range" for c in queries.call_args_list))
                    else:
                        self.assertEqual(code, 0)
                        report = json.loads(output.getvalue())
                        self.assertEqual(report["run_id"], "chosen")
                        self.assertEqual(report["alerts"][0]["new_firing_count"], 0)
