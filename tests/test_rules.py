import io
import importlib.util
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from check import check


class RuleTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("yaml"), "requires the check service's PyYAML dependency")
    def test_reads_prometheus_scalar_values_and_yaml_merges(self):
        text = """\
groups:
  - name: lab
    labels: &shared
      yes: no
      sequence: 0012
      team: platform
    rules:
      - alert: null
        record: derived
        expr: 010
      - alert: Shared
        expr: derived
        labels: {team: null}
        annotations: {<<: *shared, team: payments, detail: !!binary T0s=}
"""
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "lab.yml")
            path.write_text(text, encoding="utf-8")
            (record_key, record), (_, alert) = check.file_rules(path)
        self.assertEqual(record_key, ("lab.yml", "lab", "recording", "derived"))
        self.assertEqual(record["query"], "010")
        self.assertEqual(record["labels"], {"yes": "no", "sequence": "0012", "team": "platform"})
        self.assertEqual(alert["labels"], {**record["labels"], "team": ""})
        self.assertEqual(alert["annotations"], {**record["labels"], "team": "payments", "detail": "OK"})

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

    def check_lab_rules(self, declared, *snapshots, known=(), group_labels=None, other_groups=()):
        document = {"groups": [{"name": "lab", "labels": group_labels or {}, "rules": declared}]}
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
                return {"groups": [{"file": "/etc/prometheus/rules/lab.yml", "name": "lab", "rules": rules}, *other_groups]}
            if path in ("/api/v1/format_query", "/api/v1/parse_query"):
                expr = params["query"].strip()
                if expr.startswith("vector("):
                    expr = expr.replace(" ", "")
                if path == "/api/v1/format_query":
                    return expr
                if expr.startswith("vector("):
                    arg = {"type": "numberLiteral", "val": expr.removeprefix("vector(").removesuffix(")")}
                    return {"type": "call", "func": {"name": "vector"}, "args": [arg]}
                if expr == "up + on() up":
                    up = {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": "up"}]}
                    return {"type": "binaryExpr", "lhs": up, "rhs": up}
                return {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": expr}]}
            self.assertEqual(path, "/api/v1/label/__name__/values")
            return list(known)

        with (
            patch.object(check, "rule_files", return_value=["/rules/lab.yml"]),
            patch.object(check, "read_rule_file", return_value=document),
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
        declared = [{"alert": "Shared", "expr": "up", "labels": {"variant": name}} for name in ("first", "second")]
        return self.check_lab_rules(declared, *snapshots, known=("up",))

    def test_recording_only_setup_fails_before_reloading(self):
        code, output, polls = self.check_lab_rules([{"record": "derived", "expr": "up"}])
        self.assertEqual((code, polls), (1, 0))
        self.assertIn("알람 룰이 없음", output)

    @staticmethod
    def rule(variant=None, health="ok", *, query="up", duration=0):
        return {"type": "alerting", "name": "Shared", "query": query, "duration": duration, "health": health,
                "labels": {"variant": variant} if variant is not None else {},
                "keepFiringFor": 0, "annotations": {},
                "lastError": "many-to-many matching not allowed" if health == "err" else ""}

    def test_unhealthy_shared_rule_is_reported_once_in_either_order(self):
        bad, good = self.rule("first", "err"), self.rule("second")
        for rows in ([bad, good], [good, bad]):
            with self.subTest(rows=rows):
                code, output, _ = self.check_shared_rules(rows)
                self.assertEqual(code, 1)
                self.assertEqual(output.count(bad["lastError"]), 1)
                self.assertIn("first", output)

    def test_two_healthy_shared_rules_pass(self):
        code, _, polls = self.check_shared_rules([self.rule("first"), self.rule("second")])
        self.assertEqual((code, polls), (0, 1))

    def test_compares_effective_rule_definitions_even_when_names_counts_and_health_match(self):
        declared = [
            {"alert": "Shared", "labels": {"variant": "fast", "team": "payments"}, "for": "1m30s",
             "expr": "vector( 1 )", "keep_firing_for": "2m30s", "annotations": {"summary": "check {{ $labels.team }}"}},
            {"alert": "Shared", "labels": {"variant": "slow"}, "for": "5m", "expr": "vector(2)"},
        ]
        group_labels = {"team": "platform"}
        fast = {**self.rule("fast", duration=90, query="vector(1)"), "keepFiringFor": 150,
                "annotations": {"summary": "check {{ $labels.team }}"},
                "labels": {"team": "payments", "variant": "fast"}}
        slow = {**self.rule("slow", duration=300, query="vector(2)"),
                "labels": {"team": "platform", "variant": "slow"}}
        code, _, polls = self.check_lab_rules(declared, [slow, fast], group_labels=group_labels)
        self.assertEqual((code, polls), (0, 1))

        for change, rows in (
            ("wrong labels", [slow, {**fast, "labels": slow["labels"]}]),
            ("lost group label", [fast, {**slow, "labels": {"variant": "slow"}}]),
            ("swapped durations", [{**fast, "duration": 300}, {**slow, "duration": 90}]),
            ("swapped queries", [{**fast, "query": slow["query"]}, {**slow, "query": fast["query"]}]),
            ("wrong keep_firing_for", [{**fast, "keepFiringFor": 151}, slow]),
            ("stale annotation", [{**fast, "annotations": {"summary": "old summary"}}, slow]),
        ):
            with self.subTest(change=change):
                code, output, _ = self.check_lab_rules(declared, rows, group_labels=group_labels)
                self.assertEqual(code, 1, output)
                self.assertIn("Shared", output)

    def test_compares_alert_durations_at_rule_file_precision(self):
        declared = [{"alert": "Shared", "expr": "up", "for": "1118ms", "keep_firing_for": "1s118ms"}]
        # Go reports seconds as the whole seconds plus the nanosecond remainder.
        api_seconds = 1 + 118_000_000 / 1_000_000_000
        live = {**self.rule(duration=api_seconds), "keepFiringFor": api_seconds}
        for delta, expected_code in ((0, 0), (0.001, 1)):
            with self.subTest(delta=delta):
                code, _, _ = self.check_lab_rules(declared, [{**live, "duration": api_seconds + delta}], known=("up",))
                self.assertEqual(code, expected_code)

    def test_unexpected_loaded_rule_in_the_checked_file_fails_verification(self):
        declared = [{"alert": "Shared", "expr": "up"}]
        extra = {**self.rule(), "name": "RetiredRule"}
        code, output, _ = self.check_lab_rules(declared, [self.rule(), extra], known=("up",))
        self.assertEqual(code, 1, output)
        self.assertIn("RetiredRule", output)

    def test_rules_from_an_unchecked_file_are_ignored(self):
        declared = [{"alert": "Shared", "expr": "up"}]
        for path in ("/etc/prometheus/rules/unrelated.yml", "/other/lab.yml"):
            with self.subTest(path=path):
                other = {"file": path, "name": "lab", "rules": [self.rule(health="err")]}
                code, output, _ = self.check_lab_rules(declared, [self.rule()], known=("up",), other_groups=[other])
                self.assertEqual(code, 0, output)
                self.assertNotIn("many-to-many", output)

        copy = {"file": "/other/lab.yml", "name": "lab", "rules": [self.rule()]}
        code, output, _ = self.check_lab_rules(declared, [], known=("up",), other_groups=[copy])
        self.assertEqual(code, 1, output)
        self.assertIn("파일에 1개, Prometheus에 0개", output)

    def test_healthy_recording_rule_with_stale_expression_is_rejected(self):
        declared = [{"record": "derived", "expr": "vector(1)"}, {"alert": "Shared", "expr": "derived"}]
        stale = {"type": "recording", "name": "derived", "health": "ok", "query": "vector(2)", "labels": {}}
        code, output, _ = self.check_lab_rules(declared, [stale, self.rule(query="derived")], known=("derived",))
        self.assertEqual(code, 1, output)
        self.assertIn("record derived (lab.yml, lab)", output)
        self.assertRegex(output, r"파일에만 1개[^\n]*vector\(1\)")
        self.assertRegex(output, r"Prometheus에만 1개[^\n]*vector\(2\)")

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
        alert = self.rule(query="derived")
        for health, expected_code in (("err", 1), ("ok", 0)):
            with self.subTest(health=health):
                error = "many-to-many matching not allowed" if health == "err" else ""
                expr = "up + on() up" if health == "err" else "up"
                declared = [{"record": "derived", "expr": expr}, {"alert": "Shared", "expr": "derived"}]
                evaluated = {**recording, "query": expr, "health": health, "lastError": error}
                code, output, polls = self.check_lab_rules(
                    declared, [{**recording, "query": expr}, alert], [evaluated, alert], known=("up", "derived"),
                )
                self.assertEqual((code, polls), (expected_code, 2))
                if error:
                    self.assertIn(error, output)
                    self.assertTrue(any("derived" in line and error in line for line in output.splitlines()))

    def test_recording_input_typo_is_reported_even_when_alert_sees_old_output(self):
        declared = [{"record": "derived", "expr": "typo_total"}, {"alert": "Shared", "expr": "derived"}]
        loaded = [{"type": "recording", "name": "derived", "query": "typo_total", "health": "ok"},
                  self.rule(query="derived")]
        code, output, _ = self.check_lab_rules(declared, loaded, known=("derived",))
        self.assertEqual(code, 1)
        self.assertIn("없는 지표 typo_total", output)

    def test_same_name_alert_cannot_cover_missing_recording_rule(self):
        declared = [{"record": "Shared", "expr": "up"}, {"alert": "Shared", "expr": "up"}]
        for loaded in ([self.rule()], [self.rule(), self.rule("two")]):
            with self.subTest(loaded=loaded):
                code, output, _ = self.check_lab_rules(declared, loaded, known=("up",))
                self.assertEqual(code, 1)
                self.assertIn("파일에 1개, Prometheus에 0개", output)
