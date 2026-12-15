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
RELOAD = "prometheus_config_last_reload_success_timestamp_seconds"


def observations(timestamps, counters, reloads=None):
    def row(metric, values, **labels):
        return {
            "metric": {"job": "prometheus", "instance": "localhost:9090", "__name__": metric, **labels},
            "values": [[ts, str(value)] for ts, value in zip(timestamps, values, strict=True)],
        }

    ones = [1] * len(timestamps)
    rows = [row("up", ones)]
    if reloads is not None:
        rows.append(row(RELOAD, reloads))
    for group, counts in counters.items():
        rows.append(row(INVENTORY, ones, rule_group=group))
        rows.append(row(FAILURES, counts, rule_group=group))
    return rows


def first_observed_gaps(rows, start, end):
    return check.first_group_gaps(check.observed_rule_gaps(rows, start, end))


class RuleEvaluationTests(unittest.TestCase):
    def test_each_epoch_retains_its_latest_failure_bracket_for_later_lookbacks(self):
        rows = observations([85, 100, 115, 130, 145, 160, 175], {RECORD: [1, 2, 3, 3, 3, 4, 4]},
                            reloads=[40, 95, 95, 121, 139, 151, 167])
        gaps = check.observed_rule_gaps(rows, 90, 170)
        self.assertEqual([(g.reload_window, g.timestamp, g.until, g.reload_epochs) for g in gaps], [
            ((90, 100), 85, 100, {40, 95}), ((100, 115), 100, 115, {95}),
            ((115, 130), 100, 115, {95, 121}), ((130, 145), 100, 115, {121, 139}),
            ((145, 160), 145, 160, {139, 151}), ((160, 170), 145, 160, {151, 167}),
        ])

    def test_new_configuration_effective_only_after_cutoff_cannot_affect_the_report(self):
        rows = observations([85, 100, 115, 130], {RECORD: [0, 0, 0, 1]}, reloads=[40, 40, 40, 126])
        gap, = check.observed_rule_gaps(rows, 90, 125)
        self.assertEqual((gap.timestamp, gap.until), (115, 130))
        self.assertEqual(gap.reload_epochs, {40})
        self.assertEqual(gap.reload_window, (115, 125))

    def test_bad_or_missing_reload_evidence_cannot_prove_independence(self):
        for bad in (None, "NaN", "+Inf", -1, 0, 150):
            with self.subTest(bad=bad):
                rows = observations([85, 100, 115, 130], {RECORD: [0, 0, 1, 1]}, reloads=[40, 40, 40, 40])
                values = next(row["values"] for row in rows if row["metric"]["__name__"] == RELOAD)
                if bad is None:
                    values.pop(2)
                else:
                    values[2][1] = str(bad)
                gap, = first_observed_gaps(rows, 90, 125)
                self.assertEqual(gap.reload_epochs, {40, None})

    def test_disappeared_group_remains_uncertain_across_later_reloads(self):
        rows = observations([85, 100, 115, 130], {RECORD: [0] * 4, OTHER: [0] * 4},
                            reloads=[40, 40, 110, 123])
        for row in rows:
            if row["metric"].get("rule_group") == RECORD:
                del row["values"][1:]
        gaps = check.observed_rule_gaps(rows, 90, 125)
        self.assertEqual({g.group for g in gaps}, {RECORD})
        self.assertEqual([g.reload_epochs for g in gaps], [{40}, {40, 110}, {110, 123}])
        self.assertEqual([g.reload_window for g in gaps], [(90, 100), (100, 115), (115, 125)])

    def test_recovered_group_is_identified_by_file_and_group(self):
        rows = observations([85, 100, 115, 130], {
            OTHER: [3, 3, 3, 3], RECORD: [2, 2, 4, 4],
        })
        self.assertEqual(first_observed_gaps(rows, 90, 128), [
            check.ObservationGap(100, "rule_failure", RECORD, 115),
        ])

    def test_only_deltas_in_scrape_intervals_overlapping_the_report_matter(self):
        times = [70, 85, 100, 115, 130, 145]
        for counts, withheld in (
            ([0, 2, 2, 2, 2, 9], False),  # Increase before opening and after closing sample.
            ([2, 2, 3, 3, 3, 3], True),   # First delta straddles start.
            ([2, 2, 2, 2, 3, 3], True),   # Last delta straddles end.
        ):
            with self.subTest(counts=counts):
                gaps = first_observed_gaps(observations(times, {RECORD: counts}), 90, 120)
                self.assertEqual(bool(gaps), withheld)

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
                self.assertEqual(first_observed_gaps(rows, 90, 125), [
                    check.ObservationGap(100, "rule_coverage", RECORD),
                ])
        rows = observations(times, {RECORD: [0] * 4, OTHER: [0] * 4})
        missing_group = [row for row in rows if not (
            row["metric"]["__name__"] == FAILURES and row["metric"]["rule_group"] == RECORD
        )]
        self.assertEqual(first_observed_gaps(missing_group, 90, 125), [
            check.ObservationGap(90, "rule_coverage", RECORD),
        ])
        self.assertEqual(first_observed_gaps(observations(times, {}), 90, 125), [
            check.ObservationGap(90, "rule_coverage"),
        ])

    def test_waits_for_a_self_scrape_to_close_the_frozen_window(self):
        before = observations([85, 100, 115], {RECORD: [0, 0, 0]})
        after = observations([85, 100, 115, 130, 145], {RECORD: [0, 0, 0, 0, 1]})
        with (
            patch.object(check.time, "time", return_value=120) as clock,
            patch.object(check.time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 145)) as sleep,
            patch.object(check, "api", side_effect=[{"result": before}, {"result": after}]),
        ):
            self.assertEqual(check.rule_evaluation_gaps(90, 120), [])
        sleep.assert_called_once()
        with (
            patch.object(check.time, "time", return_value=150),
            patch.object(check.time, "sleep") as sleep,
            patch.object(check, "api", return_value={"result": before}),
        ):
            self.assertEqual(check.rule_evaluation_gaps(90, 120), [check.ObservationGap(120, "rule_boundary")])
        sleep.assert_not_called()

    def test_failed_post_run_scrape_can_be_followed_by_a_valid_closing_sample(self):
        for last in (3, 4):
            rows = observations([85, 100, 115, 145], {RECORD: [3, 3, 3, last]})
            rows[0]["values"].insert(3, [130, "0"])
            gaps = first_observed_gaps(rows, 90, 120)
            self.assertEqual(gaps, [check.ObservationGap(115, "rule_failure", RECORD, 145)] if last == 4 else [])

    def test_new_group_with_zero_failures_and_removed_group(self):
        rows = observations([85, 100, 115, 130], {RECORD: [0]*4, OTHER: [0]*4})
        for row in rows:
            if row["metric"].get("rule_group") == OTHER:
                row["values"].pop(0)
        self.assertEqual(first_observed_gaps(rows, 90, 120), [])
        for row in rows:
            if row["metric"].get("rule_group") == OTHER:
                row["values"].pop()
        self.assertEqual(first_observed_gaps(rows, 90, 120), [
            check.ObservationGap(115, "rule_coverage", OTHER),
        ])

    def test_waits_for_closing_sample_even_after_another_group_failed(self):
        before = observations([85, 100, 115], {RECORD: [0, 1, 4], OTHER: [0, 0, 0]})
        after = observations([85, 100, 115, 130], {RECORD: [0, 1, 4, 6], OTHER: [0, 0, 0, 1]})
        with (
            patch.object(check.time, "time", return_value=120) as clock,
            patch.object(check.time, "sleep", side_effect=lambda _: setattr(clock, "return_value", 132)) as sleep,
            patch.object(check, "api", side_effect=[{"result": before}, {"result": after}]),
        ):
            gaps = check.rule_evaluation_gaps(90, 120)
        sleep.assert_called_once()
        self.assertEqual(check.first_group_gaps(gaps), [
            check.ObservationGap(85, "rule_failure", RECORD, 100),
            check.ObservationGap(115, "rule_failure", OTHER, 130),
        ])

    def test_a_missing_group_and_later_failures_are_all_retained(self):
        times = [85, 100, 115, 130]
        alerts = "/etc/prometheus/rules/alerts.yml;alerts"
        rows = observations(times, {RECORD: [0] * 4, OTHER: [0, 0, 1, 1], alerts: [0, 0, 0, 1]})
        for row in rows:
            if row["metric"].get("rule_group") == RECORD:
                row["values"].pop(1)
        self.assertEqual(first_observed_gaps(rows, 90, 125), [
            check.ObservationGap(90, "rule_coverage", RECORD),
            check.ObservationGap(100, "rule_failure", OTHER, 115),
            check.ObservationGap(115, "rule_failure", alerts, 130),
        ])

    def test_global_coverage_loss_after_known_failure_is_not_hidden(self):
        rows = observations([85, 100, 115, 155], {RECORD: [0, 2, 3, 3]})
        self.assertEqual(first_observed_gaps(rows, 90, 140), [
            check.ObservationGap(85, "rule_failure", RECORD, 100),
            check.ObservationGap(115, "rule_coverage"),
        ])

    def test_multiple_targets_contribute_distinct_groups_and_deduplicate_common_failures(self):
        first = observations([85, 100, 115, 130], {RECORD: [0, 0, 1, 1], OTHER: [0] * 4})
        second = observations([88, 103, 118, 133], {RECORD: [0, 0, 1, 1], OTHER: [1, 2, 3, 4]})
        for row in second:
            row["metric"]["instance"] = "other"
        self.assertEqual(first_observed_gaps(first + second, 90, 125), [
            check.ObservationGap(88, "rule_failure", OTHER, 103),
            check.ObservationGap(100, "rule_failure", RECORD, 115),
        ])


ALERT_GROUP = "/etc/prometheus/rules/alerts.yml;alerts"


def checkout_rule(source, *dependencies):
    return {
        "name": "CheckoutFailure", "file": "alerts.yml", "group": "alerts", "duration": 10,
        "labels": {"source": source, "service": "checkout"},
        "evaluation_groups": [ALERT_GROUP, *dependencies],
    }


def alert_samples(name, state, ticks, **labels):
    return {"metric": {"alertname": name, "alertstate": state, **labels}, "values": [[t, "1"] for t in ticks]}


def record_consumer(source):
    return {**checkout_rule(source, RECORD),
            "evaluation_rules": {ALERT_GROUP: ["CheckoutFailure"], RECORD: [source]}}


class ScopedResultTests(unittest.TestCase):
    def result(self, rules, failures, series=None, *, now=1200, as_json=True, reloads=(), journal=(), receipts=(),
               during_wait=(), run_id="chosen", expected_query="ALERTS"):
        events = [
            {"event": "armed", "run_id": "chosen", "start": 1000, "end": 1060},
            {"event": "on", "run_id": "chosen", "ts": 1000},
        ]
        if rules is not None:
            events.append({"event": "rule_snapshot", "run_id": "chosen", "ts": 1001, "reload_ts": 200, "rules": rules})
        for epoch, definitions in journal:
            events.append({"event": "rule_dependencies", "run_id": "chosen", "ts": epoch + 0.5,
                           "reload_ts": epoch, "rules": definitions})
        events.extend(receipts)

        def api(path, params):
            if path == "/api/v1/query_range":
                self.assertIsNotNone(series, "A fully withheld run must stop before querying ALERTS")
                self.assertEqual(params, {"query": expected_query, "start": 400, "end": min(now, 1060), "step": 5})
                return {"result": series}
            self.assertEqual(path, "/api/v1/query")
            self.assertIn(FAILURES, params["query"])
            self.assertIn(INVENTORY, params["query"])
            self.assertIn(RELOAD, params["query"])
            times = range(385, int(params["time"]) + 1, 15)
            counters = {}
            if failures is not None:
                for group in (RECORD, OTHER, ALERT_GROUP):
                    steps = failures.get(group, ())
                    if isinstance(steps, int):
                        steps = (steps,)
                    counters[group] = [3 + sum(step <= ts for step in steps) for ts in times]
            active_epochs = [max(epoch for epoch in (200, *reloads) if epoch <= ts) for ts in times]
            rows = observations(times, counters, reloads=active_epochs)
            rows.append({"metric": {"__name__": "process_start_time_seconds", "job": "prometheus",
                                    "instance": "localhost:9090"}, "values": [[ts, "100"] for ts in times]})
            return {"result": rows}

        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory, "fault.log")
            log.write_text("\n".join(map(json.dumps, events)))

            def close_scrape(_):
                self.assertEqual(clock.return_value, now, "Expected the next self-scrape to close the window")
                with log.open("a") as history:
                    for event in during_wait:
                        history.write("\n" + json.dumps(event))
                clock.return_value = now + 15

            with (
                patch.object(check, "LOG", log),
                patch.object(check.time, "time", return_value=now) as clock,
                patch.object(check.time, "sleep", side_effect=close_scrape),
                patch.object(check, "first_prometheus_gap", return_value=None),
                patch.object(check, "first_workload_gap", return_value=None),
                patch.object(check, "api", side_effect=api),
                redirect_stdout(io.StringIO()) as output,
                redirect_stderr(io.StringIO()) as errors,
            ):
                code = check.result(run_id=run_id, as_json=as_json)
        return code, output.getvalue(), errors.getvalue()

    @staticmethod
    def timestamped_alert(state, labels, *samples):
        row = alert_samples("CheckoutFailure", state, [], **labels)
        row["values"] = [[tick, str(source)] for tick, source in samples]
        return row

    def test_added_variant_only_withholds_matching_original_at_first_overlapping_sample(self):
        pay = {**checkout_rule("pay"), "labels": {"team": "pay"}}
        orders = {**pay, "labels": {"team": "orders"}}
        observed = {"team": "pay", "tier": "api"}
        original = [pay, orders]
        samples = [
            self.timestamped_alert("firing", observed, (1025, 1024.5)),
            self.timestamped_alert("pending", observed, (1015, 1011.9), (1020, 1019.5)),
            self.timestamped_alert("firing", orders["labels"], (1010, 1009.5), (1015, 1014.5), (1020, 1019.5)),
        ]
        for tier in ("api", "{{ $labels.tier }}"):
            with self.subTest(tier=tier):
                added = {**pay, "group": "extra", "labels": {"team": "pay", "tier": tier}}
                code, output, errors = self.result(
                    original, {}, samples, reloads=(1012, 1032), expected_query="timestamp(ALERTS)",
                    journal=[(1012, [added, *original]), (1032, original)])
                self.assertEqual((code, errors), (1, ""))
                rows = json.loads(output)["alerts"]
                control, = [r for r in rows if r.get("labels") == orders["labels"]]
                self.assertEqual((control["new_firing_count"], control["firing_seconds"]), (1, 15))
                withheld, = [r for r in rows if r.get("labels") == pay["labels"]]
                self.assertFalse({"new_pending_count", "new_firing_count", "firing_seconds"} & withheld.keys())
                gap, = withheld["evaluation_gaps"]
                self.assertEqual((gap["reason"], gap["timestamp"], gap["observed_labels"]),
                                 ("alert_ambiguous", 1020, observed))
                extra, = [r for r in rows if r.get("rule_group") == "extra"]
                self.assertEqual([g["reason"] for g in extra["evaluation_gaps"]], ["alert_added", "alert_ambiguous"])
                self.assertNotIn("firing_seconds", extra)

    def test_renamed_variant_last_sample_after_restore_does_not_withhold_control(self):
        old, new, control = map(checkout_rule, ("old", "new", "control"))
        original = [old, control]
        samples = [
            self.timestamped_alert("firing", new["labels"], (1035, 1031.9)),
            self.timestamped_alert("firing", control["labels"], (1025, 1024.5), (1030, 1029.5), (1035, 1034.5)),
        ]
        code, output, errors = self.result(
            original, {}, samples, reloads=(1012, 1032), expected_query="timestamp(ALERTS)",
            journal=[(1012, [new, control]), (1032, original)])
        self.assertEqual((code, errors), (1, ""))
        rows = json.loads(output)["alerts"]
        stable, = [r for r in rows if r.get("labels") == control["labels"]]
        self.assertEqual((stable["new_firing_count"], stable["firing_seconds"]), (1, 15))
        held = {r["evaluation_gaps"][0]["reason"]: r for r in rows if r.get("evaluation_status") == "withheld"}
        self.assertEqual(set(held), {"alert_missing", "alert_added"})
        self.assertEqual(held["alert_missing"]["labels"], old["labels"])
        self.assertEqual(held["alert_added"]["labels"], new["labels"])
        self.assertEqual(held["alert_added"]["evaluation_gaps"][0]["timestamp"], 1012)
        self.assertIsNone(held["alert_added"]["configured_for_seconds"])
        self.assertNotIn("new_firing_count", held["alert_added"])

    def test_added_variant_without_matching_source_samples_preserves_original_counts(self):
        original = checkout_rule("pay")
        added = {**original, "labels": {**original["labels"], "tier": "api"}}
        history = {"reloads": (1012, 1032), "journal": [(1012, [original, added]), (1032, [original])]}
        # The first grid tick follows the addition, but its source predates the reload.
        samples = [self.timestamped_alert("firing", added["labels"], (1015, 1011.9), (1035, 1032))]
        code, output, errors = self.result([original], {}, samples, expected_query="timestamp(ALERTS)", **history)
        self.assertEqual((code, errors), (0, ""))
        row, = json.loads(output)["alerts"]
        self.assertEqual((row["new_firing_count"], row["firing_seconds"]), (2, 10))
        self.assertEqual(self.result([original], {}, [], now=1012, **history)[0], 0)

    def test_pending_stays_continuous_across_pages_and_added_variant_epochs(self):
        stable, added = checkout_rule("stable"), checkout_rule("added")
        base = {check.alert_identity(stable): stable}
        changed = {**base, check.alert_identity(added): added}
        variants = check.reloaded_variants([stable], {1013: base, 1005: changed}, 1000, 1017.5)
        first = self.timestamped_alert("pending", stable["labels"], (1000, 999), (1005, 1005))
        last = self.timestamped_alert("pending", stable["labels"], (1010, 1009), (1015, 1014))
        extra = self.timestamped_alert("firing", added["labels"], (1010, 1009))
        with (
            patch.object(check, "MAX_POINTS_PER_QUERY", 2),
            patch.object(check, "api", side_effect=[{"result": [first]}, {"result": [last, extra]}]) as api,
        ):
            series = check.alert_history(1000, 1017.5, source_times=True)
            rows = check.summarize_rules([stable], series, 1000, 1017.5, variants=variants)
        self.assertEqual([c.args[1]["query"] for c in api.call_args_list], ["timestamp(ALERTS)"] * 2)
        control, = [row for row in rows if row["labels"] == stable["labels"]]
        self.assertEqual((control["new_pending_count"], control["longest_new_pending_seconds"]), (1, 17.5))

    def test_reload_then_restore_withholds_only_changed_or_missing_alerts(self):
        changed, quiet, control = map(checkout_rule, ("changed", "quiet", "control"))
        original = [changed, quiet, control]
        edited = [control, {**changed, "duration": 0}]
        samples = [
            alert_samples("CheckoutFailure", "pending", [1005], **changed["labels"]),
            alert_samples("CheckoutFailure", "firing", [1010, 1015], **changed["labels"]),
            alert_samples("CheckoutFailure", "firing", [1010, 1015, 1020], **control["labels"]),
        ]
        history = {"reloads": (1008, 1020), "journal": [(1008, edited), (1020, original)]}
        code, output, errors = self.result(original, {}, samples, **history)
        self.assertEqual((code, errors), (1, ""))
        report = json.loads(output)
        self.assertEqual((report["schema_version"], report["evaluation_status"]), (2, "partial"))
        rows = {r["labels"]["source"]: r for r in report["alerts"]}
        for source, reason in (("changed", "alert_for_changed"), ("quiet", "alert_missing")):
            row = rows[source]
            self.assertEqual((row["evaluation_status"], row["configured_for_seconds"]), ("withheld", 10))
            self.assertNotIn("new_firing_count", row)
            self.assertNotIn("longest_new_pending_seconds", row)
            gap, = row["evaluation_gaps"]
            self.assertEqual((gap["reason"], gap["timestamp"]), (reason, 1008))
        self.assertEqual(rows["changed"]["evaluation_gaps"][0]["observed_for_seconds"], 0)
        self.assertEqual((rows["control"]["new_firing_count"], rows["control"]["firing_seconds"]), (1, 15))
        code, text, _ = self.result(original, {}, samples, as_json=False, **history)
        self.assertEqual(code, 1)
        self.assertIn("for가 0분 0초", text)
        self.assertIn("동일한 룰을 찾을 수 없", text)

    def test_timing_change_then_restore_preserves_controls_and_reports_first_reload(self):
        edited = {**checkout_rule("edited"), "keep_firing_for": 0, "interval": 1}
        control = {**edited, "file": "other.yml", "group": "inputs",
                   "labels": {"source": "control"}, "evaluation_groups": [OTHER]}
        original = [edited, control]
        samples = [alert_samples("CheckoutFailure", "firing", [1005, 1010, 1040], **r["labels"]) for r in original]
        baseline = json.loads(self.result(original, {}, samples)[1])
        for field, value, message in (("keep_firing_for", 30, "keep_firing_for"), ("interval", 2.5, "평가 간격")):
            with self.subTest(field=field):
                changed = [control, {**edited, field: value}]
                history = {"reloads": (1010, 1020, 1030),
                           "journal": [(1010, original), (1020, changed), (1030, original)]}
                code, output, errors = self.result(original, {}, samples, **history)
                self.assertEqual((code, errors), (1, ""))
                rows = {row["labels"]["source"]: row for row in json.loads(output)["alerts"]}
                self.assertEqual(rows["control"], next(r for r in baseline["alerts"] if r["labels"] == control["labels"]))
                self.assertEqual(rows["control"]["new_firing_count"], 2)
                row = rows["edited"]
                self.assertEqual(row["evaluation_status"], "withheld")
                self.assertEqual((row["configured_keep_firing_for_seconds"], row["configured_interval_seconds"]), (0, 1))
                self.assertFalse({"new_pending_count", "new_firing_count", "firing_seconds"} & row.keys())
                gap, = row["evaluation_gaps"]
                self.assertEqual((gap["reason"], gap["timestamp"], gap[f"observed_{field}_seconds"]),
                                 (f"alert_{field}_changed", 1020, value))
                text = self.result(original, {}, samples, as_json=False, **history)[1]
                self.assertIn(message, text)
                self.assertIn(f"{value}초", text)
                self.assertEqual(self.result(original, {}, samples, now=1020, **history)[0], 0)

    def test_disabling_keep_firing_for_reports_zero_and_ignores_later_changes(self):
        edited = {**checkout_rule("edited"), "keep_firing_for": 20}
        control = {**checkout_rule("control"), "keep_firing_for": 0}
        original = [edited, control]
        history = {"reloads": (1020, 1060), "journal": [
            (1020, [{**edited, "keep_firing_for": 0}, control]),
            (1060, [edited, {**control, "keep_firing_for": 30}]),
        ]}
        code, output, errors = self.result(original, {}, [], **history)
        self.assertEqual((code, errors), (1, ""))
        rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
        self.assertEqual(rows["control"]["configured_keep_firing_for_seconds"], 0)
        self.assertEqual(rows["control"]["new_firing_count"], 0)
        self.assertEqual(rows["edited"]["configured_keep_firing_for_seconds"], 20)
        gap, = rows["edited"]["evaluation_gaps"]
        self.assertEqual((gap["reason"], gap["observed_keep_firing_for_seconds"]), ("alert_keep_firing_for_changed", 0))

    def test_optional_timing_settings_distinguish_missing_values_from_zero(self):
        legacy = checkout_rule("quiet")
        for field, value in (("keep_firing_for", 0), ("interval", 1)):
            known = {**legacy, field: value}
            for before, after in ((known, legacy), (legacy, known)):
                with self.subTest(field=field, before=before):
                    control = checkout_rule("control")
                    code, output, _ = self.result([before, control], {}, [], reloads=(1015,),
                                                  journal=[(1015, [after, control])])
                    self.assertEqual(code, 1)
                    rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
                    gap, = rows["quiet"]["evaluation_gaps"]
                    self.assertEqual(gap["reason"], f"alert_{field}_unknown")
                    self.assertEqual(gap.get(f"observed_{field}_seconds"), after.get(field))
                    self.assertEqual(rows["quiet"].get(f"configured_{field}_seconds"), before.get(field))
                    self.assertEqual(rows["control"]["new_firing_count"], 0)
            code, output, errors = self.result([known], {}, reloads=(1015,), journal=[(1015, [{**known, field: 10}])])
            self.assertEqual((code, output), (1, ""))
            self.assertIn("10초", errors)

    def test_query_change_then_restore_keeps_same_name_control_and_first_reload(self):
        edited = {**checkout_rule("edited"), "query_sha256": "a" * 64}
        control = {**checkout_rule("control"), "query_sha256": edited["query_sha256"]}
        original = [edited, control]
        changed = [control, {**edited, "query_sha256": "b" * 64}]
        history = {"reloads": (1015, 1020, 1030),
                   "journal": [(1015, original), (1020, changed), (1030, original)]}
        samples = [
            alert_samples("CheckoutFailure", "pending", [1005, 1010, 1035, 1040], **edited["labels"]),
            alert_samples("CheckoutFailure", "firing", [1015, 1045, 1050], **edited["labels"]),
            alert_samples("CheckoutFailure", "pending", [1005, 1010], **control["labels"]),
            alert_samples("CheckoutFailure", "firing", range(1015, 1060, 5), **control["labels"]),
        ]
        code, output, errors = self.result(original, {}, samples, **history)
        self.assertEqual((code, errors), (1, ""))
        report = json.loads(output)
        self.assertEqual((report["schema_version"], report["evaluation_status"]), (2, "partial"))
        rows = {r["labels"]["source"]: r for r in report["alerts"]}
        row = rows["edited"]
        self.assertEqual((row["configured_for_seconds"], row["evaluation_status"]), (10, "withheld"))
        gap, = row["evaluation_gaps"]
        self.assertEqual((gap["reason"], gap["timestamp"]), ("alert_query_changed", 1020))
        for field in ("new_pending_count", "longest_new_pending_seconds", "new_firing_count", "firing_seconds"):
            self.assertNotIn(field, row)
        baseline = json.loads(self.result(original, {}, samples)[1])
        self.assertEqual(rows["control"], next(r for r in baseline["alerts"] if r["labels"] == control["labels"]))
        self.assertEqual((rows["control"]["new_firing_count"], rows["control"]["firing_seconds"]), (1, 45))
        self.assertIn("쿼리 식", self.result(original, {}, samples, as_json=False, **history)[1])

    def test_upstream_change_then_restore_withholds_only_the_consumer(self):
        consumer = {**checkout_rule("derived", RECORD), "query_sha256": "a" * 64, "inputs_sha256": "b" * 64}
        control = {**consumer, "labels": {"source": "control"}, "inputs_sha256": "c" * 64}
        original = [consumer, control]
        samples = [alert_samples("CheckoutFailure", "firing", [1005, 1010, 1030], **consumer["labels"]),
                   alert_samples("CheckoutFailure", "firing", range(1005, 1060, 5), **control["labels"])]
        baseline = json.loads(self.result(original, {}, samples)[1])
        for fingerprint, reason in (("d" * 64, "alert_inputs_changed"), (None, "alert_inputs_unknown")):
            with self.subTest(reason=reason):
                reloaded = {**consumer, "inputs_sha256": fingerprint}
                if fingerprint is None:
                    del reloaded["inputs_sha256"]
                history = {"reloads": (1015, 1025), "journal": [(1015, [control, reloaded]), (1025, original)]}
                code, output, errors = self.result(original, {}, samples, **history)
                self.assertEqual((code, errors), (1, ""))
                report = json.loads(output)
                self.assertEqual((report["schema_version"], report["evaluation_status"]), (2, "partial"))
                rows = {row["labels"]["source"]: row for row in report["alerts"]}
                self.assertEqual(rows["control"], next(r for r in baseline["alerts"] if r["labels"] == control["labels"]))
                withheld = rows["derived"]
                gap, = withheld["evaluation_gaps"]
                self.assertEqual((gap["reason"], gap["timestamp"]), (reason, 1015))
                self.assertFalse({"new_pending_count", "new_firing_count", "firing_seconds"} & withheld.keys())
                self.assertIn("참조", self.result(original, {}, samples, as_json=False, **history)[1])
                self.assertEqual(self.result(original, {}, samples, now=1015, **history)[0], 0)

    def test_query_comparison_respects_legacy_captures_and_missing_evidence(self):
        legacy = checkout_rule("edited")
        known = {**legacy, "query_sha256": "a" * 64}
        changed = {**known, "query_sha256": "b" * 64}
        for rule in (legacy, known):
            with self.subTest(rule=rule):
                result = self.result([rule], {}, [], reloads=(1015, 1060), journal=[(1015, [rule]), (1060, [changed])])
                self.assertEqual(result, self.result([rule], {}, []))

        control = {**checkout_rule("control"), "query_sha256": known["query_sha256"]}
        for before, after in ((legacy, known), (known, legacy)):
            with self.subTest(before=before):
                code, output, _ = self.result([before, control], {}, [], reloads=(1015,),
                                              journal=[(1015, [after, control])])
                self.assertEqual(code, 1)
                rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
                self.assertEqual(rows["edited"]["evaluation_gaps"][0]["reason"], "alert_query_unknown")
                self.assertEqual(rows["control"]["new_firing_count"], 0)

    def test_query_only_change_of_quiet_rule_withholds_without_alert_samples(self):
        rule = {**checkout_rule("quiet"), "query_sha256": "a" * 64}
        late = {"event": "rule_dependencies", "run_id": "chosen", "ts": 1011, "reload_ts": 1009,
                "rules": [{**rule, "query_sha256": "b" * 64}]}
        code, output, errors = self.result([rule], {}, now=1010, reloads=(1009,), during_wait=[late])
        self.assertEqual((code, output), (1, ""))
        self.assertIn('"source": "quiet"', errors)
        self.assertIn("쿼리 식", errors)
        self.assertEqual(self.result([rule], {}, [], now=1010, reloads=(1010,),
                                     during_wait=[{**late, "reload_ts": 1010}])[0], 0)

    def test_missing_quiet_rule_needs_no_alert_samples_to_withhold(self):
        quiet = checkout_rule("quiet")
        for rules in ([], [checkout_rule("renamed")], [{**quiet, "group": "another"}], [{**quiet, "name": "Other"}]):
            with self.subTest(rules=rules):
                code, output, errors = self.result([quiet], {}, reloads=(1010,), journal=[(1010, rules)])
                self.assertEqual((code, output), (1, ""))
                self.assertIn("CheckoutFailure", errors)
                self.assertIn('"source": "quiet"', errors)
                self.assertIn("동일한 룰을 찾을 수 없", errors)

    def test_duplicate_identity_after_reload_preserves_existing_failure_reason(self):
        failed, control = checkout_rule("derived", RECORD), checkout_rule("control")
        duplicated = [failed, {**failed, "duration": 60}, control]
        code, output, _ = self.result([failed, control], {RECORD: 1010}, [],
                                      reloads=(1020,), journal=[(1020, duplicated)])
        self.assertEqual(code, 1)
        rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
        gaps = rows["derived"]["evaluation_gaps"]
        self.assertEqual([g["reason"] for g in gaps], ["rule_failure", "alert_duplicate"])
        self.assertEqual(rows["control"]["new_firing_count"], 0)

    def test_reload_time_limits_late_settings_to_observed_run(self):
        changed, control = checkout_rule("changed"), checkout_rule("control")
        event = {"event": "rule_dependencies", "run_id": "chosen", "ts": 1012, "reload_ts": 1009,
                 "rules": [control, {**changed, "duration": 45}]}
        late = [event, {**event, "ts": 1013, "reload_ts": 1010, "rules": []}]
        code, output, _ = self.result([changed, control], {}, [], now=1010, reloads=(1009, 1010), during_wait=late)
        self.assertEqual(code, 1)
        rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
        self.assertEqual(rows["changed"]["evaluation_gaps"][0]["observed_for_seconds"], 45)
        self.assertEqual(rows["control"]["new_firing_count"], 0)

        foreign = {**event, "run_id": "other"}
        actual = self.result([changed, control], {}, [], receipts=[foreign], reloads=(1008, 1009, 1060),
                             journal=[(1008, [control, changed]), (1060, [])])
        self.assertEqual(actual, self.result([changed, control], {}, []))

    def test_closing_scrape_includes_late_graph_effective_before_frozen_cutoff(self):
        orders, control = checkout_rule("orders"), checkout_rule("control")
        rewired = [checkout_rule("orders", RECORD), control]
        samples = [alert_samples("CheckoutFailure", "firing", [1005], **control["labels"])]
        late = [
            {"event": "rule_dependencies", "run_id": "chosen", "ts": 1010.5, "reload_ts": 1009, "rules": rewired},
            {"event": "rule_dependencies", "run_id": "chosen", "ts": 1014, "reload_ts": 1012,
             "rules": [orders, checkout_rule("control", RECORD)]},
        ]
        code, output, _ = self.result([orders, control], {RECORD: 1009}, samples, now=1010,
                                      reloads=(1009, 1012), during_wait=late)
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["observed_end_ts"], 1010)
        rows = {r["labels"]["source"]: r for r in report["alerts"]}
        self.assertEqual(rows["orders"]["evaluation_status"], "withheld")
        self.assertNotIn("new_firing_count", rows["orders"])
        self.assertEqual((rows["control"]["new_firing_count"], rows["control"]["firing_seconds"]), (1, 5))

    def test_latest_run_keeps_its_late_activation_snapshot_across_replacement_while_waiting(self):
        original = {**checkout_rule("orders"), "duration": 45}
        late = [
            {"event": "rule_snapshot", "run_id": "chosen", "ts": 1010.5, "reload_ts": 200, "rules": [original]},
            {"event": "replaced", "run_id": "chosen", "ts": 1011},
            {"event": "armed", "run_id": "next", "start": 1011, "end": 1100},
            {"event": "on", "run_id": "next", "ts": 1011},
            {"event": "rule_snapshot", "run_id": "next", "ts": 1012, "reload_ts": 1011, "rules": []},
        ]
        code, output, _ = self.result(None, {}, [], now=1010, during_wait=late, run_id=None)
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual((report["run_id"], report["status"], report["observed_end_ts"]), ("chosen", "in_progress", 1010))
        self.assertEqual(report["rule_snapshot_status"], "captured")
        self.assertEqual([r["configured_for_seconds"] for r in report["alerts"]], [45])
        # A delayed event after the original run's terminal record cannot supply its snapshot.
        code, output, _ = self.result(None, {}, [], now=1010, during_wait=[*late[1:], late[0]], run_id=None)
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual((report["rule_snapshot_status"], report["alerts"]), ("unavailable", []))

    def test_one_failed_record_in_shared_group_preserves_other_record_consumers(self):
        good, bad = record_consumer("good"), record_consumer("broken")
        samples = [alert_samples("CheckoutFailure", "firing", [1010, 1015, 1020], **good["labels"])]
        receipt = {"event": "rule_failures", "run_id": "chosen", "ts": 1009, "group": RECORD,
                   "process_start": 100, "reload_ts": 200, "first_failure": 4, "last_failure": 4,
                   "rules": ["broken"], "evaluation_ts": 1008, "evaluation_end": 1008.1}
        second = {**receipt, "ts": 1014, "evaluation_ts": 1013, "evaluation_end": 1013.1,
                  "first_failure": 5, "last_failure": 5}
        counts = {RECORD: (1008, 1013)}
        for now, as_json in ((1030, False), (1200, True)):
            code, output, _ = self.result([good, bad], counts, samples, now=now, as_json=as_json,
                                           receipts=[receipt, {**receipt, "ts": 1009.2}, second])
            self.assertEqual(code, 1)
            if as_json:
                by_source = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
                self.assertEqual(by_source["good"]["firing_seconds"], 15)
                self.assertEqual(by_source["good"]["new_firing_count"], 1)
                self.assertNotIn("new_firing_count", by_source["broken"])
                self.assertEqual(by_source["broken"]["evaluation_gaps"][0]["rule"], "broken")
            else:
                self.assertIn("broken 평가 실패", output)
                self.assertIn("새 울림 1회", output)

        # Every counter increment needs direct evidence from the selected run, process and round.
        for replacement in (None, {"run_id": "other"}, {"process_start": 90}, {"reload_ts": 150},
                            {"first_failure": 4}, {"evaluation_ts": 1016, "evaluation_end": 1016.1, "ts": 1017},
                            {"rules": []}):
            records = [receipt] if replacement is None else [receipt, {**second, **replacement}]
            with self.subTest(replacement=replacement):
                code, output, errors = self.result([good, bad], counts, receipts=records)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(RECORD, errors)

        # Historical graphs with only group dependencies still abstain on that group.
        old = checkout_rule("legacy", RECORD)
        _, output, _ = self.result([good, old], counts, samples, receipts=[receipt, second])
        rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
        self.assertEqual(rows["good"]["new_firing_count"], 1)
        self.assertEqual(rows["legacy"]["evaluation_status"], "withheld")

    def test_single_failure_in_round_spanning_scrape_uses_observed_counter_ordinal(self):
        good, bad = record_consumer("good"), record_consumer("broken")
        samples = [alert_samples("CheckoutFailure", "firing", [1010, 1015, 1020], **good["labels"])]
        earlier = {"event": "rule_failures", "run_id": "chosen", "ts": 1009, "group": RECORD,
                   "process_start": 100, "reload_ts": 200, "first_failure": 4, "last_failure": 4,
                   "rules": ["unused"], "evaluation_ts": 1008, "evaluation_end": 1008.1}
        spanning = {**earlier, "ts": 1016, "first_failure": 5, "last_failure": 5, "rules": ["broken"],
                    "evaluation_ts": 1014.9, "evaluation_end": 1015.1}
        # The 1015 self-scrape may see either 4 or 5 despite the same completed round.
        for increment, bracket in ((1014.95, (1000, 1015)), (1015.05, (1015, 1030))):
            with self.subTest(increment=increment):
                code, output, errors = self.result([good, bad], {RECORD: (1008, increment)}, samples,
                                                   receipts=[earlier, spanning])
                self.assertEqual(code, 1)
                self.assertTrue(output, errors)
                rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
                self.assertEqual((rows["good"]["new_firing_count"], rows["good"]["firing_seconds"]), (1, 15))
                gap, = rows["broken"]["evaluation_gaps"]
                self.assertEqual(gap["rule"], "broken")
                self.assertEqual((gap["timestamp"], gap["until"]), bracket)

    def test_ambiguous_or_incomplete_round_at_scrape_keeps_group_withheld(self):
        good, bad = record_consumer("good"), record_consumer("broken")
        receipt = {"event": "rule_failures", "run_id": "chosen", "ts": 1016, "group": RECORD,
                   "process_start": 100, "reload_ts": 200, "first_failure": 4, "last_failure": 4,
                   "rules": ["broken"], "evaluation_ts": 1014.9, "evaluation_end": 1015.1}
        overlapping = {**receipt, "first_failure": 5, "last_failure": 5,
                       "evaluation_ts": 1015.01, "evaluation_end": 1015.2}
        for scenario, increments, records in (
            ("missing ordinal", (1015.05, 1016), [receipt]),
            ("conflicting witnesses", (1015.05,), [receipt, {**receipt, "rules": ["other"]}]),
            ("split multi-failure round", (1014.95, 1015.05), [{**receipt, "last_failure": 5}]),
            ("overlapping rounds in one counter delta", (1015.05, 1015.15), [receipt, overlapping]),
            ("overlapping rounds in adjacent deltas", (1014.95, 1015.15), [receipt, overlapping]),
        ):
            with self.subTest(scenario=scenario):
                code, output, errors = self.result([good, bad], {RECORD: increments}, receipts=records)
                self.assertEqual((code, output), (1, ""))
                self.assertIn(RECORD, errors)

    def test_flat_counter_across_reload_checks_whether_preceding_scrape_saw_the_failure(self):
        good, broken = record_consumer("good"), record_consumer("broken")
        direct = checkout_rule("http")
        rules = [good, broken, direct]
        samples = [alert_samples("CheckoutFailure", "firing", [1020, 1025], **r["labels"]) for r in (good, direct)]
        receipt = {"event": "rule_failures", "run_id": "chosen", "ts": 1016, "group": RECORD,
                   "process_start": 100, "reload_ts": 200, "first_failure": 4, "last_failure": 4,
                   "rules": ["broken"], "evaluation_ts": 1014.9, "evaluation_end": 1015.1}
        new_graph = {"event": "rule_dependencies", "run_id": "chosen", "ts": 1020.5, "reload_ts": 1020, "rules": rules}
        # With count 3 at both 1015 and 1030, the reload masked failure 4.
        # With count 4 at both scrapes, the old group already reported it at 1015.
        for already_counted in (False, True):
            with self.subTest(already_counted=already_counted):
                counts = {RECORD: (1014.95,)} if already_counted else {}
                code, output, _ = self.result(rules, counts, samples, reloads=(1020,), receipts=[receipt, new_graph])
                self.assertEqual(code, 1)
                rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
                self.assertEqual((rows["http"]["new_firing_count"], rows["http"]["firing_seconds"]), (1, 10))
                if already_counted:
                    self.assertEqual((rows["good"]["new_firing_count"], rows["good"]["firing_seconds"]), (1, 10))
                    gap, = rows["broken"]["evaluation_gaps"]
                    self.assertEqual((gap["rule"], gap["timestamp"], gap["until"]), ("broken", 1000, 1015))
                else:
                    for source in ("good", "broken"):
                        gap, = rows[source]["evaluation_gaps"]
                        self.assertEqual((gap["reason"], gap["group"], gap["timestamp"]), ("rule_coverage", RECORD, 1015))
                        self.assertNotIn("new_firing_count", rows[source])

    def test_same_name_partial_result_keeps_independent_firing_and_pending(self):
        direct = checkout_rule("http")
        recorded = checkout_rule("recording", RECORD, OTHER)
        rules = [direct, recorded]
        series = [
            alert_samples("CheckoutFailure", "pending", [1000, 1005], **direct["labels"]),
            alert_samples("CheckoutFailure", "firing", [1010, 1015, 1020, 1035], **direct["labels"]),
            alert_samples("CheckoutFailure", "firing", [1040], **recorded["labels"]),
        ]
        failures = {RECORD: 1015, OTHER: 1030}
        for now, expected_status in ((1045, "in_progress"), (1200, "complete")):
            with self.subTest(now=now):
                code, output, _ = self.result(rules, failures, series, now=now)
                self.assertEqual(code, 1)
                report = json.loads(output)
                self.assertEqual((report["schema_version"], report["evaluation_status"], report["status"]),
                                 (2, "partial", expected_status))
                self.assertEqual(report["run_id"], "chosen")
                self.assertEqual(len(report["alerts"]), 2)
                by_source = {row["labels"]["source"]: row for row in report["alerts"]}
                healthy = by_source["http"]
                self.assertEqual(healthy["labels"], direct["labels"])
                self.assertEqual((healthy["new_firing_count"], healthy["first_new_firing_ts"],
                                  healthy["firing_seconds"]), (2, 1010, 20))
                self.assertEqual((healthy["new_pending_count"], healthy["longest_new_pending_seconds"]), (1, 10))
                self.assertEqual(by_source["recording"], {
                    "name": "CheckoutFailure", "configured_for_seconds": 10, "evaluation_status": "withheld",
                    "labels": recorded["labels"], "rule_file": "alerts.yml", "rule_group": "alerts",
                    "evaluation_gaps": [
                        {"reason": "rule_failure", "group": RECORD, "timestamp": 1000, "until": 1015},
                        {"reason": "rule_failure", "group": OTHER, "timestamp": 1015, "until": 1030},
                    ],
                })
        code, text, _ = self.result(rules, failures, series, as_json=False)
        self.assertEqual(code, 1)
        self.assertIn("새 울림 2회", text)
        self.assertIn("울린 시간 0분 20초", text)
        self.assertIn("판정 보류", text)
        self.assertIn(RECORD, text)
        self.assertNotIn("장애 중 울림 없음", text)

    def test_failure_in_unused_recording_group_preserves_full_output(self):
        direct = checkout_rule("http")
        series = [alert_samples("CheckoutFailure", "firing", [1010], **direct["labels"])]
        for as_json in (True, False):
            with self.subTest(as_json=as_json):
                healthy = self.result([direct], {}, series, as_json=as_json)
                unused = self.result([direct], {RECORD: 1015}, series, as_json=as_json)
                self.assertEqual(healthy, unused)
                self.assertEqual(unused[0], 0)
                if as_json:
                    self.assertEqual(json.loads(unused[1])["schema_version"], 1)

    def test_rewired_and_restored_alert_uses_every_graph_in_the_failure_bracket(self):
        control = checkout_rule("http")
        original = [checkout_rule("orders"), control]
        rewired = [checkout_rule("orders", RECORD), control]
        series = [alert_samples("CheckoutFailure", "firing", [1010, 1015], **control["labels"])]
        failures = {RECORD: 1015}  # Both config changes fit between the 1000 and 1015 self-scrapes.
        code, output, _ = self.result(original, failures, series, reloads=(1003, 1008),
                                      journal=[(1003, rewired), (1008, original)])
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["evaluation_status"], "partial")
        rows = {r["labels"]["source"]: r for r in report["alerts"]}
        self.assertEqual(rows["orders"]["evaluation_status"], "withheld")
        self.assertNotIn("new_firing_count", rows["orders"])
        self.assertEqual((rows["http"]["new_firing_count"], rows["http"]["firing_seconds"]), (1, 10))

        code, output, errors = self.result(original, failures, reloads=(1003, 1008), journal=[(1003, rewired)])
        self.assertEqual((code, output), (1, ""))  # The 1008 gauge has no matching saved graph.
        self.assertIn(RECORD, errors)

        # A later range selector can still read the missing samples. A post-run edit cannot.
        code, text, _ = self.result(original, failures, series, reloads=(1024,), journal=[(1024, rewired)])
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(text)["evaluation_status"], "partial")
        result = self.result(original, failures, series, reloads=(1067,), journal=[(1067, rewired)])
        self.assertEqual(result, self.result(original, {}, series))

    def test_historical_only_and_missing_dependency_rows_are_withheld_individually(self):
        unknown = checkout_rule("legacy")
        del unknown["evaluation_groups"]
        direct = checkout_rule("http")
        series = [
            alert_samples("DeletedAlert", "firing", [1010, 1015], service="jobs"),
            alert_samples("CheckoutFailure", "firing", [1010], **direct["labels"]),
        ]
        code, output, _ = self.result([unknown, direct], {RECORD: 1015}, series)
        self.assertEqual(code, 1)
        rows = json.loads(output)["alerts"]
        self.assertEqual(len(rows), 3)
        historical = next(r for r in rows if r["name"] == "DeletedAlert")
        self.assertEqual(historical["observed_labels"], {"service": "jobs"})
        legacy = next(r for r in rows if r.get("labels") == unknown["labels"])
        for withheld in (historical, legacy):
            self.assertEqual(withheld["evaluation_status"], "withheld")
            self.assertNotIn("new_firing_count", withheld)
            self.assertNotIn("firing_seconds", withheld)
        self.assertEqual(next(r for r in rows if r.get("labels") == direct["labels"])["firing_seconds"], 5)

    def test_first_relevant_failure_is_selected_for_each_alert(self):
        control = checkout_rule("http")
        initial = [checkout_rule("always", RECORD), checkout_rule("switched"), control]
        updated = [initial[0], checkout_rule("switched", RECORD), control]
        _, text, _ = self.result(initial, {RECORD: (1015, 1030, 1045)}, [],
                                 reloads=(1034,), journal=[(1034, updated)])
        by_source = {r["labels"]["source"]: r for r in json.loads(text)["alerts"]}
        for source, bounds in (("always", (1000, 1015)), ("switched", (1030, 1045))):
            gap, = by_source[source]["evaluation_gaps"]
            self.assertEqual((gap["timestamp"], gap["until"]), bounds)
        self.assertEqual(by_source["http"]["new_firing_count"], 0)

    def test_reload_needs_counter_continuity_and_every_witnessed_graph(self):
        base = [checkout_rule("A", RECORD), checkout_rule("B", RECORD)]
        for r in base:
            r["evaluation_rules"] = {RECORD: [r["labels"]["source"]], ALERT_GROUP: [r["name"]]}
        receipt = {"event": "rule_failures", "run_id": "chosen", "ts": 1012, "group": RECORD, "process_start": 100,
                   "reload_ts": 1004, "first_failure": 4, "last_failure": 4, "rules": ["B"],
                   "evaluation_ts": 1011, "evaluation_end": 1011.1}
        bridge = {"event": "rule_counter_continuity", "run_id": "chosen", "ts": 1004.8, "group": RECORD,
                  "process_start": 100, "previous_reload_ts": 200, "reload_ts": 1004, "failures": 3}
        kwargs = {"reloads": (1004,), "journal": [(1004, base)]}
        # The source group can disappear and return with the same counter values.
        for counts in ({RECORD: 1011}, {}):
            code, output, errors = self.result(base, counts, receipts=[receipt], **kwargs)
            self.assertEqual((code, output), (1, ""))
            self.assertIn(RECORD, errors)
        code, output, _ = self.result(base, {RECORD: 1011}, [], receipts=[bridge, receipt], **kwargs)
        self.assertEqual(code, 1)
        rows = {r["labels"]["source"]: r for r in json.loads(output)["alerts"]}
        self.assertEqual(rows["A"]["new_firing_count"], 0)
        self.assertEqual(rows["B"]["evaluation_gaps"][0]["rule"], "B")
        # The counters span two reloads between scrapes; the failed evaluation used the middle graph.
        next_bridge = {**bridge, "previous_reload_ts": 1004, "reload_ts": 1013, "ts": 1013.7, "failures": 4}
        code, output, _ = self.result(base, {RECORD: 1011}, reloads=(1004, 1013), journal=[(1013, base)],
                                      receipts=[bridge, receipt, next_bridge])
        self.assertEqual((code, output), (1, ""))

    def test_failed_rule_stays_a_candidate_and_keeps_both_reasons(self):
        failed = checkout_rule("derived", RECORD)
        other = {**checkout_rule("raw"), "labels": {"service": "checkout"}}
        control = {**checkout_rule("control"), "name": "Direct"}
        shared = alert_samples("CheckoutFailure", "firing", [1010, 1015], **failed["labels"])
        direct = alert_samples("Direct", "firing", [1010, 1015], **control["labels"])

        code, output, _ = self.result([failed, other, control], {RECORD: 1015}, [shared, direct])
        self.assertEqual(code, 1)
        reports = json.loads(output)["alerts"]
        self.assertEqual(next(row for row in reports if row["name"] == "Direct")["firing_seconds"], 10)
        for rule in (failed, other):
            row = next(r for r in reports if r.get("labels") == rule["labels"])
            self.assertNotIn("new_firing_count", row)
            reasons = {g["reason"] for g in row["evaluation_gaps"]}
            self.assertEqual(reasons, {"rule_failure", "alert_ambiguous"} if rule == failed else {"alert_ambiguous"})

        code, output, errors = self.result([failed, other], {RECORD: 1015}, [shared])
        self.assertEqual((code, output), (1, ""))
        self.assertIn(RECORD, errors)
        self.assertEqual(errors.count("관측 라벨"), 1)

    def test_ambiguity_between_withheld_rules_does_not_hide_unrelated_firing(self):
        first = checkout_rule("record", RECORD)
        second = {**first, "labels": {"team": "payments"}}
        direct = {**checkout_rule("raw"), "name": "Direct"}
        samples = [
            alert_samples("CheckoutFailure", "pending", [1010], **first["labels"], team="payments"),
            alert_samples("Direct", "firing", [1010, 1015], **direct["labels"]),
        ]
        code, output, _ = self.result([first, second, direct], {RECORD: 1015}, samples)
        self.assertEqual(code, 1)
        rows = json.loads(output)["alerts"]
        self.assertEqual([r.get("evaluation_status") for r in rows], ["withheld", "withheld", None])
        self.assertEqual(rows[-1]["firing_seconds"], 10)

    def test_unavailable_dependencies_and_global_gap_withhold_the_whole_result(self):
        old = checkout_rule("legacy")
        del old["evaluation_groups"]
        for rules, failures in ((None, {RECORD: 1015}), ([old], {RECORD: 1015}),
                                ([checkout_rule("http")], None)):
            for now, as_json in ((1030, False), (1200, True)):
                with self.subTest(rules=rules, failures=failures, now=now):
                    code, output, errors = self.result(rules, failures, now=now, as_json=as_json)
                    self.assertEqual(code, 1)
                    self.assertIn("판정할 수 없음", errors if as_json else output)
                    if failures:
                        self.assertIn(RECORD, errors if as_json else output)
                    if as_json:
                        self.assertEqual(output, "")
        code, output, _ = self.result([old], {RECORD: 1080}, [])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["alerts"][0]["new_firing_count"], 0)
