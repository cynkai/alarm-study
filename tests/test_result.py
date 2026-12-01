import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from check import check


def series(name, state, timestamps):
    return {
        "metric": {"alertname": name, "alertstate": state},
        "values": [[ts, "1"] for ts in timestamps],
    }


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
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            {"result": [
                series("Restarted", "firing", [990, 995, 1000, 1005, 1025, 1030, 1035]),
                series("Continuing", "firing", [995, 1000, 1005]),
                series("AtStop", "firing", [1040]),
            ]},
            {"groups": []},
        ])

        self.assertEqual(code, 0)
        self.assertIn("총 0분 40초", output)
        self.assertIn("첫 새 울림: 장애 시작 후 0분 25초", output)
        self.assertIn("새 울림 1회 · 장애 중 울린 시간 0분 25초 / 0분 40초", output)
        self.assertIn("장애 시작 전부터 이어진 울림 있음", output)
        self.assertIn("새 울림 0회 · 장애 중 울린 시간 0분 10초 / 0분 40초", output)
        self.assertNotIn("AtStop", output)
        self.assertEqual(calls[0].args[1]["start"], 400)
        self.assertEqual(calls[0].args[1]["end"], 1040)
        self.assertEqual(calls[1].args[1]["start"], 400)
        self.assertEqual(calls[1].args[1]["end"], 1040)

    def test_in_progress_metrics_use_elapsed_time(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1200, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        code, output, calls = self.run_result(events, 1017, [
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1017, 5)]}]},
            {"result": [
                series("Current", "firing", [1005, 1010, 1015]),
                series("Earlier", "firing", [900, 905]),
                series("PendingOnly", "pending", [1010, 1015]),
            ]},
            {"groups": []},
        ])

        self.assertEqual(code, 0)
        self.assertIn("중간 결과", output)
        self.assertIn("울린 시간 0분 12초 / 0분 17초 (71%)", output)
        self.assertIn("장애 중 울림 없음 · Pending 기록만 있음", output)
        self.assertIn("가장 길게 0분 7초", output)
        self.assertIn("Earlier\n      장애 전에도 울림 관측", output)
        self.assertEqual(output.count("장애 중 울림 없음"), 2)
        self.assertEqual(calls[0].args[1]["end"], 1017)

    def test_missing_prometheus_samples_late_in_run_prevent_verdict(self):
        events = [
            {"event": "armed", "start": 1000, "end": 1200, "ts": 999},
            {"event": "on", "ts": 1000},
        ]
        for has_failed_sample in (False, True):
            with self.subTest(has_failed_sample=has_failed_sample):
                values = [[ts, "1"] for ts in range(400, 1200, 5) if ts != 1120]
                if has_failed_sample:
                    values.append([1120, "0"])
                code, output, calls = self.run_result(events, 1210, [
                    {"result": [{"values": values}]},
                ])

                self.assertEqual(code, 1)
                self.assertIn("판정할 수 없음", output)
                self.assertIn("장애 중", output)
                self.assertNotIn("장애 전 10분", output)
                self.assertEqual(len(calls), 1)
                self.assertIn('timestamp(up{job="prometheus"})', calls[0].args[1]["query"])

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
            {"event": "armed", "start": 998, "end": 1040, "ts": 997},
            {"event": "on", "ts": 1000, "late_by_s": 2},
        ]
        code, output, _ = self.run_result(events, 1013, [
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1013, 5)]}]},
            {"result": [
                series("Example", "firing", [995, 1005, 1010]),
                series("Example", "pending", [990, 1000]),
            ]},
            {"groups": [{
                "file": "/rules/kit.yml", "name": "kit",
                "rules": [{"type": "alerting", "name": "Example", "duration": 30},
                          {"type": "alerting", "name": "Quiet", "duration": 0}],
            }]},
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
            "status": "in_progress",
            "fault_on_ts": 1000,
            "fault_start_late_seconds": 2,
            "fault_end_ts": 1040,
            "observed_end_ts": 1013,
            "observed_seconds": 13,
            "sample_step_seconds": 5,
        })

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
                    values = [[ts, "1"] for ts in range(400, 1040, 5) if ts != 995]
                    if has_failed_sample:
                        values.append([995, "0"])
                    responses = [
                        {"result": [{"values": values}]},
                        {"result": [series("Ambiguous", "firing", range(1000, 1040, 5))]},
                        {"groups": []},
                    ]
                    errors = io.StringIO()
                    with redirect_stderr(errors):
                        code, output, calls = self.run_result(events, 1050, responses, as_json=as_json)
                    self.assertEqual(code, 1)
                    diagnostic = errors.getvalue() if as_json else output
                    self.assertIn(f"장애 전 10분 {check.kst(995)}", diagnostic)
                    self.assertIn("판정할 수 없음", diagnostic)
                    if as_json:
                        self.assertEqual(output, "")
                    self.assertEqual(len(calls), 1)

    def test_coverage_excludes_only_samples_at_or_after_observation_end(self):
        response = {"result": [{"values": [[1019.005, "1"]]}]}
        with patch.object(check, "api", return_value=response):
            self.assertIsNone(check.first_prometheus_gap(1019.005, 1024.005))
            self.assertEqual(check.first_prometheus_gap(1019.005, 1024.0054), 1024.005)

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
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            {"result": [series("Later", "firing", [1040, 1045])]},
            {"groups": []},
        ], as_json=True, run_id="old")
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["run_id"], "old")
        self.assertEqual(report["fault_on_ts"], 1000)
        self.assertEqual(report["fault_end_ts"], 1040)
        self.assertEqual(report["observed_seconds"], 40)
        self.assertEqual(report["alerts"], [])
        self.assertEqual(calls[1].args[1]["end"], 1040)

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
                    {"result": [{"values": [[ts, "1"] for ts in range(405, 1040, 5)]}]},
                    {"result": []}, {"groups": []},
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
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            {"result": []}, {"groups": []},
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
            {"result": [{"values": [[ts, "1"] for ts in range(400, 1040, 5)]}]},
            {"result": []}, {"groups": []},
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
