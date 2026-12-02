import io
import json
import unittest
from contextlib import redirect_stdout
from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import mock_open, patch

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

    def check_lab_rules(self, declared, *snapshots, known=()):
        document = {"groups": [{"name": "lab", "rules": declared}]}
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
                expr = params["query"]
                if expr.startswith("vector("):
                    return {"type": "call", "func": {"name": "vector"}}
                if expr == "up + on() up":
                    up = {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": "up"}]}
                    return {"type": "binaryExpr", "lhs": up, "rhs": up}
                return {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": expr}]}
            self.assertEqual(path, "/api/v1/label/__name__/values")
            return list(known)

        with (
            patch.object(check, "rule_files", return_value=["/rules/lab.yml"]),
            patch.object(check, "open", mock_open(read_data=json.dumps(document)), create=True),
            patch.dict("sys.modules", {"yaml": SimpleNamespace(safe_load=json.load)}),
            patch.object(check.subprocess, "run", return_value=CompletedProcess([], 0)),
            patch.object(check, "reload_prometheus") as reload,
            patch.object(check, "api", side_effect=api),
            patch.object(check.time, "time", side_effect=lambda: elapsed),
            patch.object(check.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(check.time, "sleep", side_effect=sleep),
            redirect_stdout(io.StringIO()) as output,
        ):
            code = check.check_rules()
        if snapshots:
            reload.assert_called_once()
        else:
            reload.assert_not_called()
        return code, output.getvalue(), polls

    def check_shared_rules(self, *snapshots):
        declared = [{"alert": "Shared", "expr": expr} for expr in ("vector(1)", "vector(2)")]
        return self.check_lab_rules(declared, *snapshots)

    def test_recording_only_setup_fails_before_reloading(self):
        code, output, polls = self.check_lab_rules([{"record": "derived", "expr": "up"}])
        self.assertEqual((code, polls), (1, 0))
        self.assertIn("알람 룰이 없음", output)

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

    def test_recording_rule_health_is_checked_even_if_its_output_exists(self):
        recording = {"type": "recording", "name": "derived", "health": "unknown"}
        alert = self.rule("healthy")
        for health, expected_code in (("err", 1), ("ok", 0)):
            with self.subTest(health=health):
                error = "many-to-many matching not allowed" if health == "err" else ""
                expr = "up + on() up" if health == "err" else "up"
                declared = [{"record": "derived", "expr": expr}, {"alert": "Shared", "expr": "derived"}]
                evaluated = {**recording, "health": health, "lastError": error}
                code, output, polls = self.check_lab_rules(
                    declared, [recording, alert], [evaluated, alert], known=("up", "derived"),
                )
                self.assertEqual((code, polls), (expected_code, 2))
                if error:
                    self.assertIn(error, output)
                    self.assertTrue(any("derived" in line and error in line for line in output.splitlines()))

    def test_recording_input_typo_is_reported_even_when_alert_sees_old_output(self):
        declared = [{"record": "derived", "expr": "typo_total"}, {"alert": "Shared", "expr": "derived"}]
        loaded = [{"type": "recording", "name": "derived", "health": "ok"}, self.rule("healthy")]
        code, output, _ = self.check_lab_rules(declared, loaded, known=("derived",))
        self.assertEqual(code, 1)
        self.assertIn("없는 지표 typo_total", output)

    def test_same_name_alert_cannot_cover_missing_recording_rule(self):
        declared = [{"record": "Shared", "expr": "up"}, {"alert": "Shared", "expr": "up"}]
        for loaded in ([self.rule("one")], [self.rule("one"), self.rule("two")]):
            with self.subTest(loaded=loaded):
                code, output, _ = self.check_lab_rules(declared, loaded, known=("up",))
                self.assertEqual(code, 1)
                self.assertIn("파일에 1개, Prometheus에 0개", output)
