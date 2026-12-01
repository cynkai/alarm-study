import io
import unittest
from contextlib import redirect_stdout
from subprocess import CompletedProcess
from unittest.mock import patch

from check import check


class RuleTests(unittest.TestCase):
    def test_metric_names_in_nested_selectors(self):
        parsed = {
            "type": "binaryExpr",
            "lhs": {
                "type": "call",
                "func": {"name": "rate"},
                "args": [{
                    "type": "matrixSelector",
                    "name": "http_requests_total",
                    "matchers": [{"name": "__name__", "type": "=", "value": "http_requests_total"}],
                    "offset": 3600000,
                }],
            },
            "rhs": {
                "type": "binaryExpr",
                "lhs": {
                    "type": "vectorSelector",
                    "name": "",
                    "matchers": [{"name": "__name__", "type": "=", "value": "up"}],
                },
                "rhs": {
                    "type": "vectorSelector",
                    "name": "",
                    "matchers": [
                        {"name": "__name__", "type": "=~", "value": "http_.*"},
                        {"name": "job", "type": "=", "value": "app"},
                    ],
                },
            },
        }

        self.assertEqual(set(check.metric_names(parsed)), {"http_requests_total", "up"})

    def test_recording_only_setup_fails_before_reloading(self):
        with (
            patch.object(check, "rule_files", return_value=["recording.yaml"]),
            patch.object(check, "alert_rules", return_value=[]),
            patch.object(check.subprocess, "run", return_value=CompletedProcess([], 0)),
            patch.object(check, "reload_prometheus") as reload,
            redirect_stdout(io.StringIO()) as output,
        ):
            self.assertEqual(check.check_rules(), 1)

        self.assertIn("알람 룰이 없음", output.getvalue())
        reload.assert_not_called()

    def check_shared_rules(self, *snapshots):
        expected = [("lab", "Shared", "vector(1)"), ("lab", "Shared", "vector(2)")]
        elapsed = 0
        polls = 0

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            self.assertLessEqual(elapsed, 60)

        def api(path, params=None):
            nonlocal polls
            if path == "/api/v1/rules":
                rules = snapshots[min(polls, len(snapshots) - 1)]
                polls += 1
                return {"groups": [{"file": "/rules/lab.yml", "name": "lab", "rules": rules}]}
            if path == "/api/v1/parse_query":
                return {"type": "call", "func": {"name": "vector"}}
            self.assertEqual(path, "/api/v1/label/__name__/values")
            return []

        with (
            patch.object(check, "rule_files", return_value=["/rules/lab.yml"]),
            patch.object(check, "alert_rules", return_value=expected),
            patch.object(check.subprocess, "run", return_value=CompletedProcess([], 0)),
            patch.object(check, "reload_prometheus"),
            patch.object(check, "api", side_effect=api),
            patch.object(check.time, "time", side_effect=lambda: elapsed),
            patch.object(check.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(check.time, "sleep", side_effect=sleep),
            redirect_stdout(io.StringIO()) as output,
        ):
            code = check.check_rules()
        return code, output.getvalue(), polls

    @staticmethod
    def rule(variant, health="ok"):
        return {"type": "alerting", "name": "Shared", "health": health, "labels": {"variant": variant},
                "lastError": "many-to-many matching not allowed" if health == "err" else ""}

    def test_unhealthy_shared_rule_is_reported_once_in_either_order(self):
        bad, good = self.rule("broken", "err"), self.rule("healthy")
        for rows in ([bad, good], [good, bad]):
            with self.subTest(rows=rows):
                code, output, _ = self.check_shared_rules(rows)
                self.assertEqual(code, 1)
                self.assertEqual(output.count(bad["lastError"]), 1)
                self.assertIn("broken", output)

    def test_two_healthy_shared_rules_pass(self):
        code, _, polls = self.check_shared_rules([self.rule("first"), self.rule("second")])
        self.assertEqual((code, polls), (0, 1))

    def test_missing_shared_rule_is_not_replaced_by_healthy_sibling(self):
        code, output, _ = self.check_shared_rules([self.rule("first")])
        self.assertEqual(code, 1)
        self.assertIn("파일에 2개, Prometheus에 1개", output)

    def test_shared_rule_with_unknown_health_is_polled_until_evaluated(self):
        good = self.rule("second")
        code, output, polls = self.check_shared_rules(
            [self.rule("first", "unknown"), good], [self.rule("first", "err"), good],
        )
        self.assertEqual((code, polls), (1, 2))
        self.assertIn("many-to-many matching not allowed", output)
