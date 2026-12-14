import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from check import check


def series(name, state, timestamps, **labels):
    return {
        "metric": {"alertname": name, "alertstate": state, **labels},
        "values": [[ts, "1"] for ts in timestamps],
    }


def recorded_rule(name, duration, **labels):
    return {"file": "lab.yml", "group": "lab", "name": name, "labels": labels, "duration": duration}


def snapshot(run_id, ts, rules):
    return {"event": "rule_snapshot", "run_id": run_id, "ts": ts, "rules": rules}


def app_scrapes(start, until, *, restart=None, silent=None):
    timestamps = range(start - 30, until + 1, 15)

    def metric(name, values, **labels):
        return {
            "metric": {"job": "app", "instance": "app:8000", "__name__": name, **labels},
            "values": values,
        }

    requests = []
    epochs = []
    count = 100
    epoch = 10
    for ts in timestamps:
        if restart is not None and ts - 15 < restart <= ts:
            count = 0
            epoch = restart
        if silent is None or not silent[0] < ts <= silent[1]:
            count += 15
        epochs.append([ts, str(epoch)])
        requests.append([ts, str(count)])
    return {"result": [
        metric("up", [[ts, "1"] for ts in timestamps]),
        metric("process_start_time_seconds", epochs),
        metric("http_requests_total", requests, endpoint="/", method="GET", status="200"),
        metric("http_requests_total", [[ts, "0"] for ts in timestamps],
               endpoint="/checkout", method="POST", status="502"),
    ]}


class ResultTests(unittest.TestCase):
    def test_episode_ends_at_first_missing_step(self):
        self.assertEqual(check.episodes([995.123, 1005.123]), [
            (995.123, 1000.123),
            (1005.123, 1010.123),
        ])

    def run_result(self, events, now, responses, *, as_json=False, run_id=None):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "fault.log")
            path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            output = io.StringIO()
            with (
                redirect_stdout(output),
                patch.object(check, "LOG", path),
                patch.object(check.time, "time", return_value=now),
                patch.object(check, "rule_evaluation_gaps", return_value=[]),
                patch.object(check, "api", side_effect=responses) as api,
            ):
                code = check.result(as_json=as_json, run_id=run_id)
        return code, output.getvalue(), api.call_args_list

    def test_stopped_run_counts_continuing_and_new_fires_separately(self):
        events = [
            {"event": "armed", "start": 800, "end": 850, "ts": 795},
            {"event": "on", "ts": 800},
            {"event": "off", "ts": 851},
            {"event": "armed", "start": 990, "end": 1200, "ts": 988},
            {"event": "on", "ts": 1000, "late_by_s": 10},
            {"event": "stopped", "ts": 1040},
            {"event": "off", "ts": 1045},
        ]
        code, output, calls = self.run_result(events, 1210, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            app_scrapes(400, 1070),
            {"result": [
                series("Restarted", "firing", [990, 995, 1000, 1005, 1025, 1030, 1035]),
                series("Continuing", "firing", [995, 1000, 1005]),
                series("AtStop", "firing", [1040]),
            ]},
        ])

        self.assertEqual(code, 0)
        self.assertIn("총 0분 40초", output)
        self.assertIn("첫 새 울림: 장애 시작 후 0분 25초", output)
        self.assertIn("새 울림 1회 · 장애 중 울린 시간 0분 25초 / 0분 40초", output)
        self.assertIn("장애 시작 전부터 이어진 울림 있음", output)
        self.assertIn("새 울림 0회 · 장애 중 울린 시간 0분 10초 / 0분 40초", output)
        self.assertNotIn("AtStop", output)
        self.assertEqual(calls[0].args[0], "/api/v1/query")
        self.assertEqual(calls[0].args[1]["time"], 1070)
        self.assertEqual(calls[2].args[1]["start"], 400)
        self.assertEqual(calls[2].args[1]["end"], 1040)

    def test_in_progress_metrics_use_elapsed_time(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1200, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        code, output, calls = self.run_result(events, 1017, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1017, 5)]}]},
            app_scrapes(402, 1017),
            {"result": [
                series("Current", "firing", [1005, 1010, 1015]),
                series("Earlier", "firing", [900, 905]),
                series("PendingOnly", "pending", [1010, 1015]),
            ]},
        ])

        self.assertEqual(code, 0)
        self.assertIn("중간 결과", output)
        self.assertIn("울린 시간 0분 12초 / 0분 17초 (71%)", output)
        self.assertIn("장애 중 울림 없음 · Pending 기록만 있음", output)
        self.assertIn("가장 길게 0분 7초", output)
        self.assertIn("Earlier\n      장애 전에도 울림 관측", output)
        self.assertEqual(output.count("장애 중 울림 없음"), 2)
        self.assertEqual(calls[0].args[1]["time"], 1017)

    def test_long_run_keeps_alerts_on_one_grid_across_range_queries(self):
        fault_on = 1000.125
        start = fault_on - 600
        chunk_seconds = 11000 * 5
        split = start + 3 * chunk_seconds
        end = split + 11.75
        events = [{"event": "armed", "start": fault_on, "end": end},
                  {"event": "on", "ts": fault_on}]
        history = [
            series("Checkout", "firing", [split - 5, split, split + 5], variant="fast"),
            series("Checkout", "pending", [split - 5, split, split + 5], variant="slow"),
            series("Intermittent", "firing", [split - 10, split]),
            series("Early", "firing", [fault_on]),
            series("Late", "firing", [split + 10]),
        ]

        def query_range(path, params):
            self.assertEqual((path, params["query"], params["step"]), ("/api/v1/query_range", "ALERTS", 5))
            first, last = params["start"], params["end"]
            self.assertLessEqual((last - first) // 5 + 1, 11000)
            self.assertEqual((first - start) % 5, 0)
            result = []
            for row in history:
                values = [v for v in row["values"] if first <= v[0] <= last]
                if values:
                    result.append({"metric": row["metric"], "values": values})
            return {"result": result}

        with (
            patch.object(check, "first_prometheus_gap", return_value=None),
            patch.object(check, "first_workload_gap", return_value=None),
        ):
            code, output, calls = self.run_result(events, end + 60, query_range, as_json=True)
        self.assertEqual(code, 0)
        # The second query has no ALERTS samples. Later firings must still be read.
        self.assertEqual([call.args[1]["start"] for call in calls],
                         [start + i * chunk_seconds for i in range(4)])
        rows = {(r["name"], r.get("observed_labels", {}).get("variant")): r
                for r in json.loads(output)["alerts"]}
        fast, slow = rows["Checkout", "fast"], rows["Checkout", "slow"]
        self.assertEqual((fast["new_firing_count"], fast["first_new_firing_ts"], fast["firing_seconds"]),
                         (1, split - 5, 15))
        self.assertEqual((slow["new_pending_count"], slow["longest_new_pending_seconds"]), (1, 15))
        intermittent = rows["Intermittent", None]
        self.assertEqual((intermittent["new_firing_count"], intermittent["firing_seconds"]), (2, 10))
        self.assertEqual(rows["Early", None]["first_new_firing_ts"], fault_on)
        self.assertEqual(rows["Late", None]["firing_seconds"], 1.75)

    def quiet_rule_api(self, app, end):
        def respond(path, params=None):
            if path == "/api/v1/query":
                if 'job="app"' in params["query"]:
                    return app
                self.assertIn('job="prometheus"', params["query"])
                return {"result": [{"metric": {"__name__": "up", "job": "prometheus"},
                                    "values": [[ts, "1"] for ts in range(400, end + 1, 15)]}]}
            if path == "/api/v1/query_range" and params["query"] == "ALERTS":
                return {"result": []}
            self.fail(f"unexpected Prometheus request {path} {params}")
        return respond

    def test_healthy_prometheus_with_interrupted_app_or_traffic_withholds_verdict(self):
        events = [{"event": "armed", "start": 1000, "end": 1105}, {"event": "on", "ts": 1000}]
        for now in (1060, 1200):
            cutoff = min(now, 1105 + 30)
            for kwargs, reason, period in [
                ({"restart": 1010}, "app 재시작", "장애 중"),
                ({"silent": (1015, 1060)}, "요청 증가가 없음", "장애 중"),
                ({"silent": (910, 970)}, "요청 증가가 없음", "장애 전 10분"),
            ]:
                app = app_scrapes(400, cutoff, **kwargs)
                for as_json in (False, True):
                    with self.subTest(now=now, kwargs=kwargs, as_json=as_json):
                        with redirect_stderr(io.StringIO()) as errors:
                            code, output, calls = self.run_result(
                                events, now, self.quiet_rule_api(app, cutoff), as_json=as_json,
                            )
                        self.assertEqual(code, 1)
                        diagnostic = errors.getvalue() if as_json else output
                        self.assertIn(reason, diagnostic)
                        self.assertIn(period, diagnostic)
                        self.assertNotIn("장애 중 울림 없음", diagnostic)
                        if as_json:
                            self.assertEqual(output, "")
                        self.assertFalse(any(c.args[0] == "/api/v1/query_range" for c in calls))

    def test_replacement_app_cannot_certify_a_quiet_historical_result(self):
        events = [{"event": "armed", "run_id": "run", "start": 1000, "end": 1045},
                  {"event": "on", "run_id": "run", "ts": 1000},
                  snapshot("run", 1001, [recorded_rule("AppErrorRateHigh", 300)])]
        app = app_scrapes(400, 1030)
        replacement = app_scrapes(1075, 1075)
        for row in replacement["result"]:
            row["metric"]["instance"] = "replacement:8000"
        app["result"].extend(replacement["result"])
        with redirect_stderr(io.StringIO()) as errors:
            code, output, calls = self.run_result(
                events, 1200, self.quiet_rule_api(app, 1075), as_json=True, run_id="run",
            )
        self.assertEqual((code, output), (1, ""))
        self.assertIn("집계 종료 시각", errors.getvalue())
        self.assertFalse(any(c.args[0] == "/api/v1/query_range" for c in calls))

    def test_post_run_app_restart_and_silence_preserve_quiet_historical_verdict(self):
        events = [{"event": "armed", "run_id": "run", "start": 1000, "end": 1045},
                  {"event": "on", "run_id": "run", "ts": 1000},
                  snapshot("run", 1001, [recorded_rule("AppErrorRateHigh", 300)])]
        cases = [{}, {"restart": 1055}, {"silent": (1045, 1075)}]
        for kwargs in cases:
            app = app_scrapes(400, 1075, **kwargs)
            for as_json in (False, True):
                with self.subTest(kwargs=kwargs, as_json=as_json):
                    code, output, calls = self.run_result(
                        events, 1200, self.quiet_rule_api(app, 1075), as_json=as_json,
                    )
                    self.assertEqual(code, 0)
                    if as_json:
                        report = json.loads(output)
                        self.assertEqual(report["status"], "complete")
                        self.assertEqual(report["observed_end_ts"], 1045)
                        self.assertEqual(report["alerts"][0]["new_firing_count"], 0)
                    else:
                        self.assertIn("장애 중 울림 없음", output)
                    target = calls[1].args[1]
                    self.assertEqual(calls[1].args[0], "/api/v1/query")
                    self.assertIn('job="app"', target["query"])
                    self.assertIn("http_requests_total", target["query"])
                    self.assertLessEqual(target["time"], 1075)

    def test_missing_prometheus_samples_late_in_run_prevent_verdict(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1200, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        for has_failed_sample in (False, True):
            with self.subTest(has_failed_sample=has_failed_sample):
                values = [[ts, "1"] for ts in range(400, 1200, 5) if not 1120 <= ts <= 1150]
                if has_failed_sample:
                    values.append([1120, "0"])
                code, output, calls = self.run_result(events, 1210, [
                    {"result": [{"metric": {"__name__": "up"}, "values": values}]},
                ])

                self.assertEqual(code, 1)
                self.assertIn("판정할 수 없음", output)
                self.assertIn("장애 중", output)
                self.assertNotIn("장애 전 10분", output)
                self.assertEqual(len(calls), 1)
                self.assertIn('up|process_start_time_seconds', calls[0].args[1]["query"])

    def test_unactivated_latest_reservation_reports_its_state_without_queries(self) -> None:
        previous = [
            {"event": "armed", "start": 800, "end": 850, "ts": 795},
            {"event": "on", "ts": 800},
            {"event": "off", "ts": 850},
        ]
        cases = [
            (999, None, "예약 시작 전"),
            (1000, None, "활성화 기록을 기다리는 중"),
            (1199, None, "활성화 기록을 기다리는 중"),
            (1200, None, "활성화 기록 없이 예약 구간이 끝남"),
            (1210, None, "활성화 기록 없이 예약 구간이 끝남"),
            (999, 995, "활성화 기록 없이 예약이 취소됨"),
            (1210, 1100, "활성화 기록 없이 예약이 취소됨"),
            (1200, 1200, "활성화 기록 없이 예약 구간이 끝남"),
            (1210, 1201, "활성화 기록 없이 예약 구간이 끝남"),
        ]
        for now, stopped, expected in cases:
            events = [*previous, {"event": "armed", "start": 1000, "end": 1200, "ts": 990}]
            if stopped is not None:
                events.append({"event": "stopped", "ts": stopped})
            for as_json in (False, True):
                with self.subTest(now=now, stopped=stopped, as_json=as_json):
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        code, output, calls = self.run_result(events, now, [], as_json=as_json)

                    self.assertEqual(code, 1)
                    self.assertEqual(calls, [])
                    self.assertIn(expected, errors.getvalue() if as_json else output)
                    self.assertEqual(output if as_json else errors.getvalue(), "")

    def test_cleanup_and_expiry_in_same_recorded_millisecond(self):
        events = [
            {"event": "armed", "start": 1000.0004, "end": 1200.0004, "ts": 990},
            {"event": "stopped", "ts": 1200.000},
        ]
        code, output, calls = self.run_result(events, 1210, [])
        self.assertEqual(code, 1)
        self.assertIn("활성화 기록 없이 예약 구간이 끝남", output)
        self.assertEqual(calls, [])

    def test_json_report_uses_observed_duration_and_keeps_non_firing_rules(self):
        events = [
            {"event": "armed", "run_id": "run", "start": 998, "end": 1040, "ts": 997},
            {"event": "on", "run_id": "run", "ts": 1000, "late_by_s": 2},
            snapshot("run", 1001, [recorded_rule("Example", 30), recorded_rule("Quiet", 0)]),
        ]
        code, output, _ = self.run_result(events, 1013, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1013, 5)]}]},
            app_scrapes(398, 1013),
            {"result": [
                series("Example", "firing", [995, 1005, 1010]),
                series("Example", "pending", [990, 1000]),
            ]},
        ], as_json=True)

        self.assertEqual(code, 0)
        parsed = json.loads(output)
        self.assertEqual(parsed.pop("alerts"), [
            {
                "name": "Example",
                "baseline_first_firing_ts": 995,
                "continuing_firing": False,
                "new_firing_count": 1,
                "first_new_firing_ts": 1005,
                "firing_seconds": 8,
                "baseline_pending_count": 1,
                "new_pending_count": 1,
                "longest_new_pending_seconds": 5,
                "configured_for_seconds": 30,
            },
            {
                "name": "Quiet",
                "baseline_first_firing_ts": None,
                "continuing_firing": False,
                "new_firing_count": 0,
                "first_new_firing_ts": None,
                "firing_seconds": 0,
                "baseline_pending_count": 0,
                "new_pending_count": 0,
                "longest_new_pending_seconds": 0,
                "configured_for_seconds": 0,
            },
        ])
        self.assertEqual(parsed, {
            "schema_version": 1,
            "run_id": "run",
            "status": "in_progress",
            "rule_snapshot_status": "captured",
            "fault_on_ts": 1000,
            "fault_start_late_seconds": 2,
            "fault_end_ts": 1040,
            "observed_end_ts": 1013,
            "observed_seconds": 13,
            "sample_step_seconds": 5,
        })

    def run_rule_report(self, rules, history, *, as_json=True):
        events = [{"event": "armed", "run_id": "run", "start": 1000, "end": 1040},
                  {"event": "on", "run_id": "run", "ts": 1000},
                  snapshot("run", 1001, rules)]
        return self.run_result(events, 1100, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 15)]}]},
            app_scrapes(400, 1070),
            {"result": history},
        ], as_json=as_json)

    def test_pending_does_not_bridge_instances_when_one_hands_off_to_another(self):
        rules = [recorded_rule("Checkout", 30)]
        history = [
            series("Checkout", "pending", [1000, 1005, 1010], instance="east"),
            series("Checkout", "pending", [1015, 1020, 1025], instance="west"),
        ]
        code, output, _ = self.run_rule_report(rules, history)
        self.assertEqual(code, 0)
        row, = json.loads(output)["alerts"]
        self.assertEqual((row["new_pending_count"], row["longest_new_pending_seconds"]), (2, 15))
        self.assertEqual(row["new_firing_count"], 0)
        code, output, _ = self.run_rule_report(rules, history, as_json=False)
        self.assertEqual(code, 0)
        self.assertIn("Pending 2회 · 가장 길게 0분 15초 (설정 for 0분 30초)", output)

    def test_overlapping_pending_counts_each_label_set_across_fault_start(self):
        history = [
            series("Checkout", "pending", [990, 995, 1000], instance="east", endpoint="/pay"),
            series("Checkout", "pending", [995, 1000, 1005], instance="east", endpoint="/stock"),
            series("Checkout", "pending", [1000, 1005], instance="west", endpoint="/pay"),
            series("Checkout", "pending", [1005, 1010, 1015], instance="west", endpoint="/stock"),
        ]
        code, output, _ = self.run_rule_report([recorded_rule("Checkout", 30)], history)
        self.assertEqual(code, 0)
        row, = json.loads(output)["alerts"]
        self.assertEqual((row["baseline_pending_count"], row["new_pending_count"],
                          row["longest_new_pending_seconds"]), (2, 2, 15))

    def test_pending_joins_pages_by_label_values_and_clips_the_last_sample(self):
        first = series("Checkout", "pending", [1000, 1005], instance="east", endpoint="/pay")
        last = series("Checkout", "pending", [1010, 1015], endpoint="/pay", instance="east")
        with (
            patch.object(check, "MAX_POINTS_PER_QUERY", 2),
            patch.object(check, "api", side_effect=[{"result": [first]}, {"result": [last, last]}]),
        ):
            history = check.alert_history(1000, 1017.5)
            row, = check.summarize_rules([recorded_rule("Checkout", 30)], history, 1000, 1017.5)
        self.assertEqual((row["new_pending_count"], row["longest_new_pending_seconds"]), (1, 17.5))

    def test_same_name_reports_each_rules_pending_firing_and_hold(self):
        name = "CheckoutFault"
        fast = {"variant": "fast", "owner": "payments"}
        slow = {"variant": "slow", "owner": "payments"}
        rules = [
            recorded_rule(name, 180, **slow),
            recorded_rule(name, 10, **fast),
        ]
        history = [
            series(name, "pending", [1000, 1005], endpoint="/a", **fast),
            series(name, "firing", [1010, 1015], endpoint="/a", **fast),
            series(name, "firing", [1015, 1020, 1025], endpoint="/b", **fast),
            series(name, "pending", range(1000, 1040, 5), endpoint="/a", **slow),
            series(name, "firing", [1040], endpoint="/a", **slow),
        ]

        code, output, _ = self.run_rule_report(rules, history)
        self.assertEqual(code, 0)
        alerts = json.loads(output)["alerts"]
        self.assertEqual(len(alerts), 2)
        fields = ("configured_for_seconds", "new_pending_count", "longest_new_pending_seconds",
                  "new_firing_count", "first_new_firing_ts", "firing_seconds")
        expected = {"fast": (10, 1, 10, 1, 1010, 20), "slow": (180, 1, 40, 0, None, 0)}
        for row in alerts:
            variant = row["labels"]["variant"]
            self.assertEqual((row["rule_file"], row["rule_group"]), ("lab.yml", "lab"))
            self.assertEqual(row["labels"], {"owner": "payments", "variant": variant})
            self.assertEqual(tuple(row[field] for field in fields), expected[variant])
        self.assertEqual({row["labels"]["variant"] for row in alerts}, set(expected))

        code, output, _ = self.run_rule_report(rules, history, as_json=False)
        self.assertEqual(code, 0)
        rows = output.split("\n   " + name)[1:]
        self.assertEqual(len(rows), 2)
        fast_text = next(row for row in rows if "fast" in row.splitlines()[0])
        slow_text = next(row for row in rows if "slow" in row.splitlines()[0])
        self.assertIn("새 울림 1회 · 장애 중 울린 시간 0분 20초", fast_text)
        self.assertIn("Pending 1회 · 가장 길게 0분 10초 (설정 for 0분 10초)", fast_text)
        self.assertIn("장애 중 울림 없음 · Pending 기록만 있음", slow_text)
        self.assertIn("Pending 1회 · 가장 길게 0분 40초 (설정 for 3분 0초)", slow_text)

    def test_same_name_rule_without_history_is_kept_quiet(self):
        rules = [
            recorded_rule("Shared", hold, variant=variant)
            for variant, hold in (("quiet", 120), ("observed", 5))
        ]
        code, output, _ = self.run_rule_report(rules, [series("Shared", "firing", [1010], variant="observed")])
        self.assertEqual(code, 0)
        rows = json.loads(output)["alerts"]
        self.assertEqual(len(rows), 2)
        quiet = next(row for row in rows if row["labels"] == {"variant": "quiet"})
        self.assertEqual((quiet["new_pending_count"], quiet["new_firing_count"], quiet["firing_seconds"],
                          quiet["configured_for_seconds"]), (0, 0, 0, 120))

    def test_sibling_pending_does_not_bridge_separate_episodes(self):
        rules = [
            recorded_rule("Shared", hold, variant=variant)
            for variant, hold in (("fast", 5), ("slow", 60))
        ]
        history = [
            series("Shared", "pending", [985, 1000, 1020], variant="fast"),
            series("Shared", "firing", [990, 1005, 1025], variant="fast"),
            series("Shared", "pending", range(1000, 1030, 5), variant="slow"),
        ]
        code, output, _ = self.run_rule_report(rules, history)
        self.assertEqual(code, 0)
        alerts = {row["labels"]["variant"]: row for row in json.loads(output)["alerts"]}
        fields = ("baseline_pending_count", "baseline_first_firing_ts", "new_pending_count",
                  "longest_new_pending_seconds", "new_firing_count", "firing_seconds")
        self.assertEqual(tuple(alerts["fast"][key] for key in fields), (1, 990, 2, 5, 2, 10))
        self.assertEqual(tuple(alerts["slow"][key] for key in fields), (0, None, 1, 30, 0, 0))

    def test_ambiguous_series_only_withholds_matching_candidates(self):
        observed = {"team": "pay", "tier": "api"}
        rules = [
            recorded_rule("Shared", 10, team="pay"),
            recorded_rule("Shared", 30, **observed),
            recorded_rule("Shared", 5, team="stock"),
            recorded_rule("Direct", 10),
        ]
        history = [
            series("Shared", "pending", [1000, 1005], **observed),
            series("Shared", "pending", [1000], **observed, zone="west"),
            series("Shared", "firing", [1015, 1020], **observed),
            series("Shared", "firing", [1010], team="pay"),
            series("Shared", "pending", [1005], team="stock"),
            series("Shared", "firing", [1010, 1015], team="stock"),
            series("Direct", "pending", [1010, 1015]),
            series("Direct", "firing", [1020, 1025, 1030]),
        ]
        for samples in (history, history[::-1]):
            with redirect_stderr(io.StringIO()) as errors:
                code, output, _ = self.run_rule_report(rules, samples)
            self.assertEqual(code, 1)
            self.assertTrue(output, errors.getvalue())
            report = json.loads(output)
            self.assertEqual((report["schema_version"], report["evaluation_status"]), (2, "partial"))
            rows = report["alerts"]
            self.assertEqual(len(rows), 4)
            fields = ("new_pending_count", "longest_new_pending_seconds", "new_firing_count", "firing_seconds")
            direct, = [r for r in rows if r["name"] == "Direct"]
            stock, = [r for r in rows if r.get("labels") == {"team": "stock"}]
            self.assertEqual(tuple(direct[k] for k in fields), (1, 10, 1, 15))
            self.assertEqual(tuple(stock[k] for k in fields), (1, 5, 1, 10))
            withheld = [r for r in rows if r.get("evaluation_status") == "withheld"]
            self.assertCountEqual([r["configured_for_seconds"] for r in withheld], [10, 30])
            for row in withheld:
                self.assertTrue(row.keys().isdisjoint(fields))
                gap, = row["evaluation_gaps"]
                self.assertEqual((gap["reason"], gap["observed_labels"], gap["timestamp"]),
                                 ("alert_ambiguous", observed, 1000))

        code, output, _ = self.run_rule_report(rules, history, as_json=False)
        self.assertEqual(code, 1)
        self.assertIn("관측 라벨", output)
        self.assertIn("판정 보류", output)
        self.assertIn("새 울림 1회 · 장애 중 울린 시간 0분 15초", output)

    def test_unmatched_baseline_series_withholds_only_its_own_name(self):
        rules = [recorded_rule("Shared", 5, variant="fast"), recorded_rule("Shared", 60, variant="slow"),
                 recorded_rule("Direct", 0)]
        history = [series("Shared", "pending", [995], variant="old"),
                   series("Shared", "firing", [1010], variant="fast"),
                   series("Direct", "firing", [1015, 1020])]
        with redirect_stderr(io.StringIO()) as errors:
            code, output, _ = self.run_rule_report(rules, history)
        self.assertEqual(code, 1)
        self.assertTrue(output, errors.getvalue())
        direct, fast, slow = json.loads(output)["alerts"]
        self.assertEqual((direct["name"], direct["firing_seconds"]), ("Direct", 10))
        for row in (fast, slow):
            self.assertEqual(row["evaluation_status"], "withheld")
            self.assertNotIn("new_firing_count", row)
            gap, = row["evaluation_gaps"]
            self.assertEqual((gap["reason"], gap["observed_labels"], gap["timestamp"]),
                             ("alert_unmatched", {"variant": "old"}, 995))

    def test_uncertain_rule_identity_withholds_results(self):
        cases = [
            ([{"team": "pay"}, {"team": "pay", "tier": "api"}], {"team": "pay", "tier": "api"}),
            ([{"variant": "fast"}, {"variant": "slow"}], {"variant": "retired"}),
            ([{"variant": "current"}], {"variant": "retired"}),
            ([{"tier": "{{ $labels.owner }}"}, {"tier": "{{ $labels.team }}"}], {"tier": "shared"}),
        ]
        for labels, observed in cases:
            rules = [recorded_rule("Ambiguous", 30, **item) for item in labels]
            for as_json in (False, True):
                with self.subTest(labels=labels, as_json=as_json), redirect_stderr(io.StringIO()) as errors:
                    code, output, _ = self.run_rule_report(
                        rules, [series("Ambiguous", "pending", [1010], **observed)], as_json=as_json,
                    )
                    self.assertEqual(code, 1)
                    self.assertIn("Ambiguous", errors.getvalue() if as_json else output)
                    if as_json:
                        self.assertEqual(output, "")

    def test_removed_rules_use_observed_labels_and_unknown_hold(self):
        history = [
            series("Retired", "pending", [1000, 1005], variant="fast", endpoint="/checkout"),
            series("Retired", "firing", [1010], variant="fast", endpoint="/checkout"),
            series("Retired", "pending", [1010, 1015], variant="slow", endpoint="/checkout"),
            series("Retired", "firing", [1040], variant="outside"),
        ]
        code, output, _ = self.run_rule_report([], history)
        self.assertEqual(code, 0)
        rows = json.loads(output)["alerts"]
        self.assertEqual(len(rows), 2)
        observed = {}
        for row in rows:
            self.assertIsNone(row["configured_for_seconds"])
            self.assertEqual(row["observed_labels"]["endpoint"], "/checkout")
            observed[row["observed_labels"]["variant"]] = (row["longest_new_pending_seconds"],
                                                          row["new_firing_count"], row["firing_seconds"])
        self.assertEqual(observed, {"fast": (10, 1, 5), "slow": (10, 0, 0)})

    def test_series_beyond_end_cannot_block_unobserved_sibling_rules(self):
        rules = [
            recorded_rule("Shared", 5, team="pay"),
            recorded_rule("Shared", 30, team="pay", tier="api"),
        ]
        history = [series("Shared", "firing", [1040], team="pay", tier="api")]
        code, output, _ = self.run_rule_report(rules, history)
        self.assertEqual(code, 0)
        rows = json.loads(output)["alerts"]
        self.assertCountEqual([(r["configured_for_seconds"], r["new_firing_count"]) for r in rows], [(5, 0), (30, 0)])

    def test_first_replay_after_reload_reads_selected_activation(self):
        original = [recorded_rule("Shared", 10, variant="fast"), recorded_rule("Shared", 90, variant="slow")]
        reloaded = [recorded_rule("Shared", 60, variant="fast"), original[1]]
        events = [
            {"event": "armed", "run_id": "first", "start": 999.5, "end": 1040},
            snapshot("first", 1000, reloaded),
            {"event": "on", "run_id": "first", "ts": 1000},
            snapshot("other", 1000, reloaded),
            snapshot("first", 999.9999, original),
            snapshot("first", 1001, reloaded),
            {"event": "armed", "run_id": "second", "start": 1100, "end": 1140},
            {"event": "on", "run_id": "second", "ts": 1100},
            snapshot("first", 1100, original),
            snapshot("second", 1101, reloaded),
        ]
        for run_id, start, fast_hold in (("first", 1000, 10), (None, 1100, 60)):
            with self.subTest(run_id=run_id):
                history = [series("Shared", "pending", [start, start + 5], variant="fast"),
                           series("Shared", "pending", range(start, start + 40, 5), variant="slow")]
                if run_id == "first":
                    history.append(series("Shared", "firing", [1010, 1015], variant="fast"))
                responses = [
                    {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(start - 600, start + 40, 15)]}]},
                    app_scrapes(start - 600, start + 70),
                    {"result": history},
                    {"groups": [{"file": "lab.yml", "name": "lab", "rules": [
                        {**rule, "type": "alerting"} for rule in reloaded
                    ]}]},
                ]
                code, output, calls = self.run_result(events, 1300, responses, run_id=run_id, as_json=True)
                self.assertEqual(code, 0)
                report = json.loads(output)
                rows = {r["labels"]["variant"]: r for r in report["alerts"]}
                fast, slow = rows["fast"], rows["slow"]
                self.assertEqual(fast["configured_for_seconds"], fast_hold)
                self.assertEqual(slow["configured_for_seconds"], 90)
                self.assertEqual((slow["new_pending_count"], slow["longest_new_pending_seconds"],
                                  slow["new_firing_count"], slow["firing_seconds"]), (1, 40, 0, 0))
                self.assertEqual(fast["new_pending_count"], 1)
                self.assertEqual(fast["longest_new_pending_seconds"], 10)
                self.assertEqual(fast["new_firing_count"], int(run_id == "first"))
                self.assertEqual(fast["firing_seconds"], 10 if run_id == "first" else 0)
                self.assertEqual(report["rule_snapshot_status"], "captured")
                self.assertNotIn("/api/v1/rules", [c.args[0] for c in calls])
                if run_id == "first":
                    # A later reload can rename the observed label and remove its sibling entirely.
                    changed_labels = {"groups": [{"file": "lab.yml", "name": "lab", "rules": [
                        {"type": "alerting", "name": "Shared", "labels": {"variant": "renamed"}, "duration": 60},
                    ]}]}
                    code, again, _ = self.run_result(events, 1300, [*responses[:3], changed_labels],
                                                     run_id=run_id, as_json=True)
                    self.assertEqual(code, 0)
                    self.assertEqual(json.loads(again), report)

    def test_unavailable_snapshot_preserves_only_observations_and_marks_unknown_for(self):
        quiet = [recorded_rule("QuietNow", 10)]
        stopped = {"event": "stopped", "run_id": "run", "ts": 1039.9}
        for run_id, captures, unavailable in (
            (None, [], True),
            (None, [snapshot(None, 1001, quiet)], True),
            ("run", [], True),
            ("run", [snapshot("foreign", 1001, quiet)], True),
            ("run", [snapshot("run", 1040, quiet)], True),
            ("run", [stopped, snapshot("run", 1039.8999, quiet)], True),
            ("run", [snapshot("run", 1039.9001, []), stopped], False),
            ("run", [snapshot("run", 1000, [])], False),
        ):
            with self.subTest(run_id=run_id, captures=captures):
                identity = {"run_id": run_id} if run_id else {}
                events = [{"event": "armed", "start": 1000, "end": 1040, **identity},
                          {"event": "on", "ts": 1000, **identity}, *captures]
                responses = [
                    {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 15)]}]},
                    app_scrapes(400, 1070),
                    {"result": [series("Seen", "pending", [1010, 1015], variant="old")]},
                    {"groups": [{"file": "lab.yml", "name": "lab", "rules": [
                        {"type": "alerting", "name": "Seen", "duration": 120},
                        {"type": "alerting", "name": "QuietNow", "duration": 10},
                    ]}]},
                ]
                code, output, calls = self.run_result(events, 1200, responses, as_json=True)
                self.assertEqual(code, 0)
                report = json.loads(output)
                self.assertEqual([row["name"] for row in report["alerts"]], ["Seen"])
                row = report["alerts"][0]
                self.assertEqual(row["observed_labels"], {"variant": "old"})
                self.assertEqual((row["configured_for_seconds"], row["longest_new_pending_seconds"]), (None, 10))
                self.assertEqual(report["rule_snapshot_status"], "unavailable" if unavailable else "captured")
                self.assertNotIn("/api/v1/rules", [c.args[0] for c in calls])
                code, output, _ = self.run_result(events, 1200, responses)
                self.assertEqual(code, 0)
                self.assertEqual("활성화 시점의 룰 설정 기록이 없어" in output, unavailable)

    def test_json_report_is_not_emitted_when_coverage_is_missing(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        errors = io.StringIO()
        with redirect_stderr(errors):
            code, output, calls = self.run_result(events, 1050, [{"result": []}], as_json=True)
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertIn("판정할 수 없음", errors.getvalue())
        self.assertEqual(len(calls), 1)

    def test_baseline_gap_prevents_new_firing_verdict(self) -> None:
        events = [
            {"event": "armed", "start": 1000, "end": 1040, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        for as_json in (False, True):
            for has_failed_sample in (False, True):
                with self.subTest(as_json=as_json, has_failed_sample=has_failed_sample):
                    values = [[ts, "1"] for ts in range(400, 1040, 5) if not 965 <= ts <= 995]
                    if has_failed_sample:
                        values.append([995, "0"])
                    responses = [
                        {"result": [{"metric": {"__name__": "up"}, "values": values}]},
                        {"result": [series("Ambiguous", "firing", range(1000, 1040, 5))]},
                    ]
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        code, output, calls = self.run_result(events, 1050, responses, as_json=as_json)
                    self.assertEqual(code, 1)
                    diagnostic = errors.getvalue() if as_json else output
                    self.assertIn(f"장애 전 10분 {check.kst(990)}", diagnostic)
                    self.assertIn("판정할 수 없음", diagnostic)
                    if as_json:
                        self.assertEqual(output, "")
                    self.assertEqual(len(calls), 1)

    def test_raw_coverage_boundaries(self):
        cases = [
            ([(1019.005, "1")], 1019.005, 1049.005, None),
            ([(1019.005, "1"), (1049.005, "1")], 1049.005, 1050, None),
            ([(1019.005, "1"), (1049.005, "1")], 1020, 1050, None),
            ([(70, "1")], 100, 100.001, 100),
            ([(70, "1"), (100, "1")], 100, 130, None),
            ([(70, "1"), (100, "1")], 100, 130.0004, 130),
            ([(99, "1"), (101, "0"), (102, "1")], 100, 110, 101),
            ([(99, "1"), (100, "0")], 100, 110, 100),
            ([(95, "1"), (99, "0"), (101, "1")], 100, 110, 100),
            ([(101, "1")], 100, 110, 100),
            ([(69.999, "1"), (101, "1")], 100, 110, 100),
            ([(99, "1"), (129.001, "1")], 100, 130, 129),
            ([(99, "1"), (129, "1")], 100, 130, None),
            ([(100, "1"), (130, "1")], 100, 130.0004, None),
            ([(100, "1"), (130, "0")], 100, 130, None),
            ([(100, "1"), (130, "0")], 100, 130.0004, 130),
            ([(100, "1"), (131, "1")], 100, 131, 130),
        ]
        for samples, start, end, expected in cases:
            with self.subTest(samples=samples, end=end):
                response = {"result": [{"metric": {"__name__": "up"}, "values": samples}]}
                with patch.object(check, "api", return_value=response):
                    gap = check.first_prometheus_gap(start, end)
                self.assertEqual(None if gap is None else gap.timestamp, expected)

    def test_restart_evidence_is_bounded_by_window_and_query_time(self):
        cases = [
            (99, 110, 150, False),
            (100, 110, 150, True),
            (109.9999, 125, 150, True),
            (110, 125, 150, False),
            (105, 141, 150, False),
            (105, 120, 115, False),
            (105, 115, 115, True),
        ]
        for process_start, scraped, now, interrupted in cases:
            with self.subTest(process_start=process_start, scraped=scraped, now=now):
                response = {"result": [
                    {"metric": {"__name__": "up"}, "values": [[100, "1"]]},
                    {"metric": {"__name__": "process_start_time_seconds"},
                     "values": [[scraped, str(process_start)]]},
                ]}
                with patch.object(check, "api", return_value=response) as api, patch.object(check.time, "time", return_value=now):
                    gap = check.first_prometheus_gap(100, 110)
                self.assertEqual(gap is not None and gap.reason == "restart", interrupted)
                self.assertLessEqual(api.call_args.args[1]["time"], now)
                self.assertLessEqual(api.call_args.args[1]["time"], 140)

    def test_recent_runtime_fallback_before_first_post_restart_scrape(self):
        response = {"result": [
            {"metric": {"__name__": "up"}, "values": [[100, "1"]]},
            {"metric": {"__name__": "process_start_time_seconds"}, "values": [[100, "50"]]},
        ]}
        cases = [
            ({"startTime": "1970-01-01T00:01:45Z"}, "restart"),
            ({"startTime": "1970-01-01T00:01:50Z"}, None),
            ({"startTime": "1970-01-01T00:00:50Z"}, None),
            ({"startTime": None}, "unknown"),
            (OSError("unavailable"), "unknown"),
        ]
        for runtime, expected in cases:
            with self.subTest(runtime=runtime):
                with patch.object(check, "api", side_effect=[response, runtime]) as api, patch.object(check.time, "time", return_value=115):
                    gap = check.first_prometheus_gap(100, 110)
                self.assertEqual(None if gap is None else gap.reason, expected)
                self.assertEqual(api.call_args.args[0], "/api/v1/status/runtimeinfo")

    def test_historical_process_samples_do_not_query_current_runtime(self):
        response = {"result": [
            {"metric": {"__name__": "up"}, "values": [[100, "1"]]},
            {"metric": {"__name__": "process_start_time_seconds"}, "values": [[100, "50"]]},
        ]}
        with patch.object(check, "api", return_value=response) as api, patch.object(check.time, "time", return_value=200):
            gap = check.first_prometheus_gap(100, 110)
        self.assertIsNone(gap)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(api.call_args.args[1]["time"], 140)
        self.assertEqual(api.call_args.args[1]["query"], '{job="prometheus",__name__=~"up|process_start_time_seconds"}[70001ms]')

    def test_jittered_process_epoch_respects_proven_old_process_sample(self):
        old_sample = 1796153655.793
        new_sample = 1796153670.798
        raw_epoch = 1796153655.68
        cases = [
            (raw_epoch - 1, raw_epoch, None),
            (raw_epoch - 1, old_sample, None),
            (raw_epoch, old_sample, None),
            (raw_epoch, old_sample + 0.0001, old_sample),
            (old_sample, new_sample, old_sample),
            (old_sample + 0.0001, new_sample, old_sample + 0.0001),
            (new_sample, new_sample + 1, new_sample),
            (new_sample + 0.0001, new_sample + 1, None),
        ]
        for start, end, expected in cases:
            with self.subTest(start=start, end=end):
                response = {"result": [
                    {"metric": {"__name__": "up"}, "values": [[old_sample - 15, "1"], [old_sample, "1"], [new_sample, "1"]]},
                    {"metric": {"__name__": "process_start_time_seconds"},
                     "values": [[old_sample, "1796152685.62"], [new_sample, str(raw_epoch)], [new_sample + 15, str(raw_epoch)]]},
                ]}
                with patch.object(check, "api", return_value=response), patch.object(check.time, "time", return_value=new_sample + 100):
                    gap = check.first_prometheus_gap(start, end)
                self.assertEqual(gap, None if expected is None else check.ObservationGap(expected, "restart"))

    def test_process_epoch_bounds_do_not_cross_series(self):
        response = {"result": [
            {"metric": {"__name__": "up"}, "values": [[100, "1"]]},
            {"metric": {"__name__": "process_start_time_seconds", "instance": "a"}, "values": [[105, "50"]]},
            {"metric": {"__name__": "process_start_time_seconds", "instance": "b"}, "values": [[110, "101"]]},
        ]}
        with patch.object(check, "api", return_value=response), patch.object(check.time, "time", return_value=200):
            gap = check.first_prometheus_gap(100, 104)
        self.assertEqual(gap, check.ObservationGap(101, "restart"))

    def test_coexisting_restart_and_gap_report_earliest_interruption(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040},
            {"event": "on", "ts": 1000},
        ]
        cases = [
            (950, 1010, 950, "coverage", "장애 전 10분"),
            (1010, 950, 950, "restart", "장애 전 10분"),
            (1010, 1020, 1010, "coverage", "장애 중"),
            (1020, 1010, 1010, "restart", "장애 중"),
            (1010, 1010, 1010, "restart", "장애 중"),
        ]
        for gap_at, restarted, expected, reason, period in cases:
            with self.subTest(gap_at=gap_at, restarted=restarted):
                # A prolonged missing-scrape interval begins at gap_at, before recovery.
                response = {"result": [
                    {"metric": {"__name__": "up"},
                     "values": [[ts, "1"] for ts in range(400, gap_at - 29, 5)]},
                    {"metric": {"__name__": "process_start_time_seconds"},
                     "values": [[1045, str(restarted)]]},
                ]}
                with patch.object(check, "api", return_value=response), patch.object(check.time, "time", return_value=1050):
                    issue = check.first_prometheus_gap(400, 1040)
                self.assertEqual(issue, check.ObservationGap(expected, reason))
                code, output, _ = self.run_result(events, 1050, [response])
                self.assertEqual(code, 1)
                self.assertIn(f"{period} {check.kst(expected)}", output)
                self.assertEqual("재시작" in output, reason == "restart")

    def test_restart_failure_emits_no_json(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040},
            {"event": "on", "ts": 1000},
        ]
        response = {"result": [
            {"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 15)]},
            {"metric": {"__name__": "process_start_time_seconds"}, "values": [[1045, "1039"]]},
        ]}
        errors = io.StringIO()
        with redirect_stderr(errors):
            code, output, calls = self.run_result(events, 1050, [response], as_json=True)
        self.assertEqual((code, output, len(calls)), (1, "", 1))
        self.assertIn("재시작", errors.getvalue())

    def test_historical_run_ignores_foreign_events_and_repeated_observations(self):
        events = [
            {"event": "armed", "run_id": "old", "sha256": "same", "start": 1000, "end": 1200},
            {"event": "on", "run_id": "foreign", "ts": 990},
            {"event": "on", "run_id": "old", "ts": 1000},
            {"event": "off", "run_id": "foreign", "ts": 1005},
            {"event": "off", "ts": 1010},
            {"event": "replaced", "run_id": "old", "ts": 1040},
            {"event": "armed", "run_id": "new", "sha256": "same", "start": 1040, "end": 1300},
            {"event": "on", "run_id": "new", "ts": 1040},
            {"event": "on", "run_id": "old", "ts": 1050},
            {"event": "off", "run_id": "old", "ts": 1100},
            {"event": "stopped", "run_id": "new", "ts": 1120},
        ]
        code, output, calls = self.run_result(events, 1400, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            app_scrapes(400, 1070),
            {"result": [series("Later", "firing", [1040, 1045])]},
        ], as_json=True, run_id="old")
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["run_id"], "old")
        self.assertEqual(report["fault_on_ts"], 1000)
        self.assertEqual(report["fault_end_ts"], 1040)
        self.assertEqual(report["observed_seconds"], 40)
        self.assertEqual(report["alerts"], [])
        self.assertEqual(calls[2].args[1]["end"], 1040)

    def test_latest_run_ignores_delayed_predecessor_events(self):
        events = [
            {"event": "armed", "run_id": "old", "start": 800, "end": 1200},
            {"event": "armed", "run_id": "new", "start": 1000, "end": 1040},
            {"event": "stopped", "run_id": "old", "ts": 1001},
            {"event": "on", "run_id": "new", "ts": 1005},
            {"event": "off", "run_id": "old", "ts": 1010},
            {"event": "off", "run_id": "new", "ts": 1041},
        ]
        for as_json in (False, True):
            with self.subTest(as_json=as_json):
                code, output, _ = self.run_result(events, 1100, [
                    {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(405, 1040, 5)]}]},
                    app_scrapes(405, 1070),
                    {"result": []},
                ], as_json=as_json)
                self.assertEqual(code, 0)
                if as_json:
                    report = json.loads(output)
                    self.assertEqual(report["run_id"], "new")
                    self.assertEqual(report["observed_seconds"], 35)
                else:
                    self.assertIn("실행 ID: new", output)
                    self.assertIn("총 0분 35초", output)

    def test_cancelled_and_replaced_runs_emit_no_json_or_queries(self):
        for terminal in ("stopped", "replaced"):
            with self.subTest(terminal=terminal):
                events = [
                    {"event": "armed", "run_id": "old", "start": 1000, "end": 1200},
                    {"event": terminal, "run_id": "old", "ts": 999},
                    {"event": "armed", "run_id": "new", "start": 1000, "end": 1200},
                    {"event": "on", "run_id": "new", "ts": 1000},
                    {"event": "on", "run_id": "old", "ts": 1001},
                ]
                errors = io.StringIO()
                with redirect_stderr(errors):
                    code, output, calls = self.run_result(events, 1300, [], as_json=True, run_id="old")
                self.assertEqual(code, 1)
                self.assertEqual(output, "")
                self.assertEqual(calls, [])
                self.assertIn("교체됨" if terminal == "replaced" else "취소됨", errors.getvalue())

    def test_unknown_run_does_not_fall_back_to_legacy_or_latest(self):
        events = [
            {"event": "armed", "start": 900, "end": 950},
            {"event": "on", "ts": 900},
            {"event": "armed", "run_id": "known", "start": 1000, "end": 1100},
            {"event": "on", "run_id": "known", "ts": 1000},
        ]
        errors = io.StringIO()
        with redirect_stderr(errors):
            code, output, calls = self.run_result(events, 1200, [], as_json=True, run_id="unknown")
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertEqual(calls, [])
        self.assertIn("unknown", errors.getvalue())

    def test_legacy_latest_ignores_tagged_foreign_transitions(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040},
            {"event": "stopped", "run_id": "foreign", "ts": 999},
            {"event": "on", "ts": 1000},
            {"event": "off", "run_id": "foreign", "ts": 1010},
        ]
        code, output, _ = self.run_result(events, 1100, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            app_scrapes(400, 1070),
            {"result": []},
        ], as_json=True)
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertNotIn("run_id", report)
        self.assertEqual(report["observed_seconds"], 40)

    def test_result_cli_accepts_both_run_json_flag_orders(self):
        for options in (["--run", "chosen", "--json"], ["--json", "--run", "chosen"]):
            with (
                self.subTest(options=options),
                patch.object(check.sys, "argv", ["check", "result", *options]),
                patch.object(check, "result", return_value=0) as result,
                self.assertRaises(SystemExit) as exit_result,
            ):
                check.main()
            self.assertEqual(exit_result.exception.code, 0)
            result.assert_called_once_with(as_json=True, run_id="chosen")

    def test_result_cli_rejects_missing_run_and_duplicate_flags(self):
        for options in (["--run"], ["--run", "--json"], ["--json", "--json"],
                        ["--run", "a", "--run", "b"]):
            with (
                self.subTest(options=options),
                patch.object(check.sys, "argv", ["check", "result", *options]),
                patch.object(check, "result") as result,
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as exit_result,
            ):
                check.main()
            self.assertEqual(exit_result.exception.code, 1)
            result.assert_not_called()

    def test_legacy_delayed_off_before_on_does_not_cancel_reservation(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040},
            {"event": "off", "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        code, output, _ = self.run_result(events, 1100, [
            {"result": [{"metric": {"__name__": "up"}, "values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            app_scrapes(400, 1070),
            {"result": []},
        ], as_json=True)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["observed_seconds"], 40)

    def test_legacy_delayed_off_without_on_keeps_waiting_for_activation(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1040},
            {"event": "off", "ts": 999},
        ]
        code, output, calls = self.run_result(events, 1010, [])
        self.assertEqual(code, 1)
        self.assertIn("활성화 기록을 기다리는 중", output)
        self.assertEqual(calls, [])
