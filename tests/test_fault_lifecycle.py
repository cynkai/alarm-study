import base64
import hashlib
import io
import json
import tempfile
import threading
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import call, patch
from urllib.error import HTTPError

from fault import fault

payments = None
if fault.fcntl is not None:
    try:
        from payments import payments
    except ModuleNotFoundError as error:
        if error.name != "flask":
            raise


class LifecycleFixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(directory, "active.json")
        self.log = Path(directory, "fault.log")
        self.enterContext(patch.object(fault, "STATE", str(self.state)))
        self.enterContext(patch.object(fault, "LOG", str(self.log)))
        self.clock = self.enterContext(patch.object(fault.time, "time", return_value=1000))
        self.enterContext(redirect_stdout(io.StringIO()))

    def start(self, at: str = "now", *, parts=None) -> str:
        scenario = {
            "at": at, "duration_s": 60,
            "parts": parts if parts is not None else [{"type": "error", "path": "/pay", "rate": 1}],
        }
        code = base64.urlsafe_b64encode(json.dumps(scenario).encode()).decode()
        fault.start(code)
        state = json.loads(self.state.read_text())
        self.assertTrue(state.get("run_id"), "each accepted start needs a run ID")
        return state["run_id"]

    def transitions(self) -> list[tuple[str, str]]:
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [(record["event"], record["run_id"]) for record in records]


@unittest.skipIf(fault.fcntl is None, "lifecycle tests require POSIX file locking")
class FaultLifecycleTests(LifecycleFixture):
    def test_identical_scenario_and_schedule_receive_distinct_run_ids(self) -> None:
        first = self.start()
        first_state = json.loads(self.state.read_text())

        second = self.start()

        second_state = json.loads(self.state.read_text())
        self.assertNotEqual(first, second)
        self.assertEqual(first_state["sha256"], second_state["sha256"])
        self.assertEqual(first_state["start"], second_state["start"])
        self.assertEqual(self.transitions(), [
            ("armed", first), ("replaced", first), ("armed", second),
        ])

    def test_stop_closes_only_current_run_and_repeated_stop_is_idle(self) -> None:
        first = self.start()
        second = self.start()

        fault.stop()
        fault.stop()

        self.assertFalse(self.state.exists())
        self.assertEqual(self.transitions(), [
            ("armed", first), ("replaced", first), ("armed", second),
            ("stopped", second),
        ])

    def test_failed_replace_or_stop_preserves_previous_run(self) -> None:
        first = self.start()
        previous_state = self.state.read_bytes()
        for method, operation in (("replace", self.start), ("remove", fault.stop)):
            with self.subTest(method=method):
                with patch.object(fault.os, method, side_effect=OSError("write failed")):
                    with self.assertRaises(OSError):
                        operation()
                self.assertEqual(self.state.read_bytes(), previous_state)
                self.assertEqual(self.transitions(), [("armed", first)])
                self.assertFalse(self.state.with_suffix(".json.tmp").exists())


@unittest.skipIf(payments is None, "payments lifecycle tests require Flask and POSIX file locking")
class PaymentsLifecycleTests(LifecycleFixture):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.object(payments, "STATE", str(self.state)))
        self.enterContext(patch.object(payments, "LOG", str(self.log)))
        self.enterContext(patch.object(payments, "_observation", None))
        self.enterContext(patch.object(payments, "_watched_run", None))
        self.threads = self.enterContext(patch.object(payments, "Thread"))
        self.watch = payments.watch_rule_dependencies
        self.watch_mock = self.enterContext(patch.object(payments, "watch_rule_dependencies"))
        self.rules = {"status": "success", "data": {"groups": []}}
        self.parsed = {}
        self.metrics = (b"prometheus_config_last_reload_success_timestamp_seconds 900\n"
                        b"prometheus_config_last_reload_successful 1\n")
        self.rules_api = self.enterContext(patch("urllib.request.urlopen", side_effect=self.prometheus_response))

    def prometheus_response(self, url, timeout):
        if url == payments.PROM + "/metrics":
            return io.BytesIO(self.metrics)
        if urllib.parse.urlsplit(url).path == "/api/v1/parse_query":
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0]
            return io.BytesIO(json.dumps({"status": "success", "data": self.parsed[query]}).encode())
        self.assertEqual(url, payments.PROM + "/api/v1/rules?exclude_alerts=true")
        return io.BytesIO(json.dumps(self.rules).encode())

    def run_worker(self):
        kwargs = self.threads.call_args.kwargs
        kwargs["target"](*kwargs["args"])

    def test_other_routes_and_probability_misses_never_activate_an_expired_run(self):
        run = self.start(parts=[{"type": "error", "path": "/pay", "rate": 0.1}])
        with patch.object(payments.random, "random", return_value=0.1) as draw:
            self.assertFalse(payments.injected_error("/stock"))
            draw.assert_not_called()
            self.assertFalse(payments.injected_error("/pay"))
            self.clock.return_value = 1060
            self.assertFalse(payments.injected_error("/pay"))
            draw.assert_called_once()
        self.assertEqual(self.transitions(), [("armed", run)])
        self.threads.assert_not_called()

    def test_first_selected_request_sets_activation_time_and_rule_snapshot(self):
        run = self.start(parts=[{"type": "error", "path": "/pay", "rate": 0.5}])
        with patch.object(payments.random, "random", side_effect=[0.7, 0.3, 0.8]) as draw:
            self.assertFalse(payments.injected_error("/stock"))
            self.assertFalse(payments.injected_error("/pay"))
            self.assertEqual(self.transitions(), [("armed", run)])
            self.clock.return_value = 1025
            self.assertTrue(payments.injected_error("/pay"))
            self.assertFalse(payments.injected_error("/pay"))
            self.assertEqual(draw.call_count, 3)
        self.threads.assert_called_once_with(target=payments.record_rule_snapshot, args=(run, 1025), daemon=True)
        on = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((on["ts"], on["activated_at"], on["late_by_s"]), (1025, 1025, 25))
        self.assertEqual((on["path"], on["types"]), ("/pay", ["error"]))
        self.run_worker()
        self.assertEqual(self.transitions(), [("armed", run), ("on", run), ("rule_snapshot", run)])

    def test_latency_activates_before_sleep_and_error_stops_further_selection(self):
        run = self.start(parts=[
            {"type": "latency", "path": "/stock", "ms": 50},
            {"type": "error", "path": "/stock", "rate": 0.5},
            {"type": "latency", "path": "/stock", "ms": 200},
        ])

        def check_delay(seconds):
            self.assertFalse(payments._lock.locked())
            self.assertEqual(self.transitions(), [("armed", run), ("on", run)])

        with (patch.object(payments.random, "random", side_effect=[0, 0.9, 0, 0, 0.1]) as draw,
              patch.object(payments.time, "sleep", side_effect=check_delay) as sleep):
            self.assertFalse(payments.injected_error("/stock"))
            self.assertTrue(payments.injected_error("/stock"))
        self.assertEqual(sleep.call_args_list, [call(0.05), call(0.2), call(0.05)])
        self.assertEqual(draw.call_count, 5)
        self.threads.assert_called_once()
        on = json.loads(self.log.read_text().splitlines()[-1])
        self.assertEqual((on["path"], on["types"]), ("/stock", ["latency", "latency"]))

    def test_replacement_and_concurrent_requests_activate_only_the_matching_run_once(self):
        first = self.start()
        self.assertFalse(payments.injected_error("/stock"))
        second = self.start(parts=[{"type": "error", "path": "/stock"}])
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(payments.injected_error, ["/pay", "/stock"] * 4))
        self.assertEqual(results, [False, True] * 4)
        self.assertEqual(self.transitions(), [
            ("armed", first), ("replaced", first), ("armed", second), ("on", second),
        ])
        self.threads.assert_called_once_with(target=payments.record_rule_snapshot, args=(second, 1000), daemon=True)

    def test_unrelated_requests_resume_an_activated_watch_and_close_expiry(self):
        run = self.start()
        self.assertTrue(payments.injected_error("/pay"))
        payments._observation = payments._watched_run = None
        self.clock.return_value = 1010
        self.assertFalse(payments.injected_error("/stock"))
        self.threads.assert_called_with(target=payments.resume_rule_watch, args=(run, 1010), daemon=True)
        self.clock.return_value = 1060
        self.assertFalse(payments.injected_error("/stock"))
        self.assertEqual(self.transitions(), [("armed", run), ("on", run), ("off", run)])

    def test_each_activation_records_the_loaded_settings_once(self) -> None:
        run = self.start("1970-01-01T00:18:20+00:00")
        self.assertEqual(payments.active_parts("/pay"), [])
        self.rules_api.assert_not_called()
        group = {"file": "/etc/prometheus/rules/shop.yml", "name": "shop", "rules": [
            {"type": "alerting", "name": "Checkout", "query": "up", "duration": hold, "labels": {"variant": label},
             "alerts": [{"state": "pending"}]}
            for label, hold in (("fast", 20), ("slow", 180))
        ]}
        self.rules["data"]["groups"].append(group)
        self.parsed["up"] = {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": "up"}]}
        self.clock.return_value = 1100
        self.assertTrue(payments.active_parts("/pay"))
        self.threads.assert_called_once_with(target=payments.record_rule_snapshot, args=(run, 1100), daemon=True)
        self.run_worker()
        group["rules"][0]["duration"] = 60
        payments._observation = None
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1160
        self.assertEqual(payments.active_parts("/pay"), [])
        self.threads.assert_called_once()
        self.assertEqual(self.rules_api.call_args_list, [
            call(payments.PROM + "/api/v1/rules?exclude_alerts=true", timeout=1),
            call(payments.PROM + "/api/v1/parse_query?query=up", timeout=1),
            call(payments.PROM + "/metrics", timeout=1),
        ])

        later = self.start()
        self.assertTrue(payments.active_parts("/pay"))
        self.assertEqual(self.threads.call_count, 2)
        self.run_worker()
        snapshots = {record["run_id"]: record["rules"] for record in map(json.loads, self.log.read_text().splitlines())
                     if record["event"] == "rule_snapshot"}
        self.assertEqual(snapshots[run], [
            {"file": "shop.yml", "group": "shop", "name": "Checkout", "duration": hold, "labels": {"variant": label},
             "query_sha256": hashlib.sha256(b"up").hexdigest(),
             "inputs_sha256": hashlib.sha256(b"").hexdigest(),
             "evaluation_groups": ["/etc/prometheus/rules/shop.yml;shop"],
             "evaluation_rules": {"/etc/prometheus/rules/shop.yml;shop": ["Checkout"]}}
            for label, hold in (("fast", 20), ("slow", 180))
        ])
        self.assertEqual([r["duration"] for r in snapshots[later]], [60, 180])

    def test_snapshot_hashes_only_available_queries_even_when_parsing_fails(self):
        query = 'up{service="결제"}'
        self.parsed[query] = {"type": "unknownNode"}
        self.rules["data"]["groups"] = [{"file": "shop.yml", "name": "shop", "rules": [
            {"type": "alerting", "name": name, "duration": 0, **fields}
            for name, fields in (("Missing", {}), ("Invalid", {"query": 42}), ("Blank", {"query": "  "}),
                                 ("Unparsed", {"query": query}))
        ]}]
        _, rules = payments.rule_snapshot(1000)
        self.assertEqual({r["name"]: r["query_sha256"] for r in rules if "query_sha256" in r},
                         {"Unparsed": hashlib.sha256(query.encode()).hexdigest()})

    def test_snapshot_tracks_transitive_producers_and_only_marks_unproven_alerts_unknown(self) -> None:
        def selector(name, op="="):
            return {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": op, "value": name}]}

        def record(name, query):
            return {"type": "recording", "name": name, "query": query}

        def alert(name, query):
            return {"type": "alerting", "name": name, "query": query, "duration": 3}

        def group(file, rules):
            return {"file": file, "name": "same", "rules": rules}

        self.rules["data"]["groups"] = [
            group("/a.yml", [alert("Chain", "derived"), alert("Direct", "requests"), alert("Uncertain", "broken"),
                             alert("Regex", "by_name"), alert("Synthetic", "reads_alerts"),
                             {**alert("Template", "requests"), "labels": {"x": '{{ query "derived" | first | value }}'}}]),
            group("/b.yml", [record("derived", "upstream")]),
            group("/c.yml", [record("upstream", "derived")]),  # Circular recording names.
            group("/d.yml", [record("upstream", "requests")]),  # Another possible producer.
            group("/e.yml", [record("broken", "future syntax")]),
        ]
        self.parsed = {name: selector(name) for name in ("derived", "upstream", "requests", "broken")}
        self.parsed.update({
            "by_name": {"type": "binaryExpr", "lhs": selector("derive.*|upstream", "=~"),
                        "rhs": {"type": "numberLiteral", "val": "1"}},
            "reads_alerts": selector("ALERTS_FOR_STATE"),
            "future syntax": {"type": "unknownNode"},
        })
        reload_ts, rules = payments.rule_snapshot(1000)
        self.assertEqual(reload_ts, 900)
        rows = {row["name"]: row for row in rules}
        for name in ("Chain", "Regex"):
            self.assertEqual(rows[name]["evaluation_groups"], [p + ";same" for p in ("/a.yml", "/b.yml", "/c.yml", "/d.yml")])
            self.assertEqual(rows[name]["evaluation_rules"], {
                "/a.yml;same": [name], "/b.yml;same": ["derived"],
                "/c.yml;same": ["upstream"], "/d.yml;same": ["upstream"],
            })
        self.assertEqual(rows["Direct"]["evaluation_groups"], ["/a.yml;same"])
        for name in ("Uncertain", "Synthetic", "Template"):
            self.assertNotIn("evaluation_groups", rows[name])
            self.assertNotIn("evaluation_rules", rows[name])
            self.assertEqual(rows[name]["duration"], 3)
        parsed_queries = [call.args[0] for call in self.rules_api.call_args_list if "/parse_query?" in call.args[0]]
        self.assertEqual(len(parsed_queries), len(set(parsed_queries)))

    def test_selectors_distinguish_fixed_record_labels_and_retain_inherited_labels(self):
        def select(metric, op=None, value=None):
            matchers = [{"name": "__name__", "type": "=", "value": metric}]
            if op:
                matchers.append({"name": "zone", "type": op, "value": value})
            return {"type": "vectorSelector", "matchers": matchers}

        self.parsed = {
            "source": select("requests"),
            "east": select("rec", "=", "east"),
            "others": select("rec", "!~", "east|fr.*"),
            "nonempty": select("rec", "!=", ""),
            "empty": select("rec", "=", ""),
            "both": {"type": "binaryExpr", "lhs": select("rec", "=", "east"), "rhs": select("rec", "=~", "eu.*")},
            "chain": select("east_record"),
        }
        cases = {
            "east": ["east", "inherited"],
            "others": ["eu", "empty", "inherited"],
            "nonempty": ["east", "eu", "inherited"],
            "empty": ["empty", "inherited"],
            "both": ["east", "eu", "inherited"],
            "chain": ["alias", "east", "inherited"],
        }
        groups = self.rules["data"]["groups"]
        for group, value in (("east", "east"), ("eu", "europe"), ("empty", ""), ("inherited", None)):
            labels = {} if value is None else {"zone": value}
            groups.append({"file": "/r", "name": group, "interval": 1, "rules": [
                {"type": "recording", "name": "rec", "query": "source", "labels": labels},
            ]})
        groups.append({"file": "/r", "name": "alias", "rules": [
            {"type": "recording", "name": "east_record", "query": "east"},
        ]})
        groups.append({"file": "/r", "name": "alerts", "rules": [
            {"type": "alerting", "name": query, "query": query, "duration": 0} for query in cases
        ]})
        _, rules = payments.rule_snapshot(1000)
        for rule in rules:
            with self.subTest(rule=rule["name"]):
                expected = ["alerts", *cases[rule["name"]]]
                self.assertEqual(rule["evaluation_groups"], sorted("/r;" + group for group in expected))

        original = {r["name"]: r["inputs_sha256"] for r in rules}
        groups[0]["interval"] = 10  # Only the east producer changes, including through east_record.
        _, reloaded = payments.rule_snapshot(1000)
        changed = {r["name"] for r in reloaded if r["inputs_sha256"] != original[r["name"]]}
        self.assertEqual(changed, {"east", "nonempty", "both", "chain"})

    def test_input_hashes_follow_only_matching_recording_and_alert_variants(self):
        def select(metric, **labels):
            return {"type": "vectorSelector", "matchers": [
                {"name": key, "type": "=", "value": value} for key, value in {"__name__": metric, **labels}.items()]}

        self.parsed = {
            "raw": select("raw"), "changed_raw": select("changed_raw"),
            "east": select("errors", zone="east"), "west": select("errors", zone="west"),
            "alias": select("alias"), "all_zones": select("errors"),
            "firing": select("ALERTS", alertname="Shared", variant="fast", alertstate="firing"),
            "pending": select("ALERTS", alertname="Shared", variant="slow", alertstate="pending"),
            "held": select("ALERTS_FOR_STATE", alertname="Shared", variant="fast"),
        }
        east, west = [{"type": "recording", "name": "errors", "labels": {"zone": zone}, "query": "raw"}
                      for zone in ("east", "west")]
        fast, slow = [{"type": "alerting", "name": "Shared", "labels": {"variant": variant},
                       "duration": 5, "query": "raw"} for variant in ("fast", "slow")]
        consumers = ("east", "west", "alias", "all_zones", "firing", "pending", "held")
        rules = [east, west, {"type": "recording", "name": "alias", "query": "east"}, fast, slow]
        rules.extend({"type": "alerting", "name": name, "query": name, "duration": 0} for name in consumers)
        self.rules["data"]["groups"] = [{"file": "/shop", "name": "shared", "rules": rules}]

        def hashes():
            _, alerts = payments.rule_snapshot(1000)
            self.assertNotIn("changed_raw", json.dumps(alerts))
            return {r["name"]: r["inputs_sha256"] for r in alerts if r["name"] in consumers}

        original = hashes()
        rules.reverse()
        self.assertEqual(hashes(), original)
        for producer, affected in ((east, {"east", "alias", "all_zones"}), (fast, {"firing", "held"})):
            with self.subTest(producer=producer["name"]):
                producer["query"] = "changed_raw"
                changed = hashes()
                self.assertEqual({k for k in consumers if changed[k] != original[k]}, affected)
                producer["query"] = "raw"
                self.assertEqual(hashes(), original)

        rules.remove(east)
        removed = hashes()
        self.assertEqual(removed["east"], hashlib.sha256(b"").hexdigest())
        self.assertNotEqual(removed["alias"], original["alias"])
        self.assertEqual(removed["west"], original["west"])

        fast["labels"]["variant"] = "{{ $labels.variant }}"
        dynamic = hashes()
        fast["query"] = "changed_raw"
        changed = hashes()
        for name in ("firing", "pending", "held"):
            self.assertNotEqual(changed[name], dynamic[name])

    def test_recorded_alert_state_tracks_source_timing_without_narrowing_failure_scope(self):
        source = {"type": "alerting", "name": "Source", "query": "up", "duration": 5, "keepFiringFor": 0}
        self.rules["data"]["groups"] = [{"file": "/shop", "name": "alerts", "rules": [
            source, {"type": "recording", "name": "state", "query": "source_state"},
            {"type": "alerting", "name": "Consumer", "query": "state", "duration": 0},
        ]}]
        self.parsed = {metric: {"type": "vectorSelector", "matchers": [
            {"name": "__name__", "type": "=", "value": metric}]} for metric in ("up", "state")}
        self.parsed["source_state"] = {"type": "matrixSelector", "matchers": [
            {"name": "__name__", "type": "=", "value": "ALERTS"},
            {"name": "alertname", "type": "=", "value": "Source"},
        ]}

        def consumer_hash():
            _, (_, consumer) = payments.rule_snapshot(1000)
            self.assertNotIn("evaluation_groups", consumer)
            return consumer["inputs_sha256"]

        original = consumer_hash()
        for field in ("duration", "keepFiringFor"):
            with self.subTest(field=field), patch.dict(source, {field: 30}):
                self.assertNotEqual(consumer_hash(), original)

    def test_two_recording_rules_in_one_group_are_tracked_by_name(self):
        self.rules["data"]["groups"] = [{"file": "/r", "name": "shared", "rules": [
            {"type": "recording", "name": "errors_a", "query": "raw"},
            {"type": "recording", "name": "errors_b", "query": "raw"},
            {"type": "recording", "name": "alias_b", "query": "errors_b"},
            {"type": "alerting", "name": "ViaA", "query": "errors_a", "duration": 0},
            {"type": "alerting", "name": "ViaB", "query": "alias_b", "duration": 0},
            {"type": "alerting", "name": "Both", "query": "either", "duration": 0},
        ]}]
        self.parsed = {name: {"type": "vectorSelector", "matchers": [
            {"name": "__name__", "type": "=", "value": name},
        ]} for name in ("raw", "errors_a", "errors_b", "alias_b")}
        self.parsed["either"] = {"type": "binaryExpr", "lhs": self.parsed["errors_a"], "rhs": self.parsed["errors_b"]}
        _, rows = payments.rule_snapshot(1000)
        self.assertEqual({r["name"]: r["evaluation_rules"] for r in rows}, {
            "ViaA": {"/r;shared": ["ViaA", "errors_a"]},
            "ViaB": {"/r;shared": ["ViaB", "alias_b", "errors_b"]},
            "Both": {"/r;shared": ["Both", "errors_a", "errors_b"]},
        })

    def test_watcher_records_changed_and_restored_graphs_under_their_validated_reload_epochs(self):
        alert = {"type": "alerting", "name": "Checkout", "query": "requests", "duration": 3, "keepFiringFor": 0}
        group = {"name": "alerts", "file": "/a", "rules": [alert], "interval": 1}
        self.rules["data"]["groups"] = [
            group,
            {"name": "record", "file": "/r", "rules": [{"name": "rec", "type": "recording", "query": "requests"}]},
        ]
        for name in ("requests", "rec"):
            self.parsed[name] = {"type": "vectorSelector", "matchers": [{"name": "__name__", "type": "=", "value": name}]}
        run = self.start()
        payments.active_parts("/pay")
        self.run_worker()

        def epoch(ts):
            self.metrics = (f"prometheus_config_last_reload_success_timestamp_seconds {ts}\n"
                            "prometheus_config_last_reload_successful 1\n").encode()

        def tick(seconds):
            self.clock.return_value += seconds
            now = self.clock.return_value
            if now == 1008:
                epoch(1007)
                alert["query"] = "rec"
                alert["keepFiringFor"] = 30
                group["interval"] = 2.5
            if now == 1016:
                epoch(1015)
                alert["query"] = "requests"
                alert["keepFiringFor"] = 0
                group["interval"] = 1
            if now >= 1024:
                fault.stop()

        def response(url, timeout):
            if "/api/v1/rules?" in url and self.clock.return_value == 1016:
                epoch(1016)  # A second reload races the graph read; 1015 cannot be certified.
            return self.prometheus_response(url, timeout)

        self.rules_api.side_effect = response
        with patch.object(payments, "Event") as wake, self.assertLogs(payments.app.logger):
            wake.return_value.wait.side_effect = tick
            self.watch(run, 1000, 900)
        captures = [r for r in map(json.loads, self.log.read_text().splitlines()) if "reload_ts" in r]
        self.assertEqual([(r["event"], r["reload_ts"]) for r in captures],
                         [("rule_snapshot", 900), ("rule_dependencies", 1007), ("rule_dependencies", 1016)])
        self.assertEqual([r["rules"][0]["evaluation_groups"] for r in captures],
                         [["/a;alerts"], ["/a;alerts", "/r;record"], ["/a;alerts"]])
        self.assertEqual([r["rules"][0]["query_sha256"] for r in captures],
                         [hashlib.sha256(q).hexdigest() for q in (b"requests", b"rec", b"requests")])
        self.assertEqual([r["rules"][0]["keep_firing_for"] for r in captures], [0, 30, 0])
        self.assertEqual([r["rules"][0]["interval"] for r in captures], [1, 2.5, 1])
        for capture in captures:
            self.assertNotIn("query", capture["rules"][0])

    def test_counter_observer_wakes_capture_for_brief_change_and_retries_failed_read(self):
        alert = {"type": "alerting", "name": "Checkout", "query": "requests", "duration": 6}
        self.rules["data"]["groups"] = [{"name": "alerts", "file": "/a", "rules": [alert]}]
        for query in ("requests", "errors"):
            self.parsed[query] = {"type": "vectorSelector", "matchers": [
                {"name": "__name__", "type": "=", "value": query}]}
        run = self.start()
        payments.active_parts("/pay")
        self.run_worker()

        def response(url, timeout):
            if "/api/v1/rules?" in url and self.clock.return_value == 1001:
                raise TimeoutError("first inventory read failed")
            return self.prometheus_response(url, timeout)

        wake = threading.Event()

        def sample(timeout):
            self.assertFalse(wake.is_set())
            observe_epoch = self.threads.call_args.kwargs["args"][2]
            self.clock.return_value += 1
            now = self.clock.return_value
            if now == 1004:
                observe_epoch(1002.75)
                self.assertFalse(wake.is_set())  # The restored epoch was already saved.
                fault.stop()
                return
            epoch = 1000.75 if now < 1003 else 1002.75
            alert["query"] = "errors" if now < 1003 else "requests"
            self.metrics = (f"prometheus_config_last_reload_success_timestamp_seconds {epoch}\n"
                            "prometheus_config_last_reload_successful 1\n").encode()
            observe_epoch(epoch)
            self.assertTrue(wake.is_set())

        self.rules_api.side_effect = response
        with patch.object(payments, "Event", return_value=wake), patch.object(wake, "wait", side_effect=sample):
            self.watch(run, 1000, 900)
        captures = [r for r in map(json.loads, self.log.read_text().splitlines()) if "reload_ts" in r]
        self.assertEqual([r["reload_ts"] for r in captures], [900, 1000.75, 1002.75])
        self.assertEqual([r["rules"][0]["query_sha256"] for r in captures],
                         [hashlib.sha256(q).hexdigest() for q in (b"requests", b"errors", b"requests")])

    def test_restart_resumes_the_latest_epoch_once_and_late_workers_cannot_append(self):
        run = self.start()
        payments.active_parts("/pay")
        self.run_worker()
        self.clock.return_value = 1010
        self.assertTrue(payments.save_rule_snapshot(run, 1000, "rule_dependencies", (1005, [])))
        self.assertTrue(payments.save_rule_snapshot(run, 1000, "rule_dependencies", (1005, [])))
        payments._watched_run = payments._observation = None
        payments.active_parts("/pay")
        self.assertEqual(self.threads.call_args.kwargs["target"], payments.resume_rule_watch)
        self.run_worker()
        self.watch_mock.assert_called_with(run, 1010, 1005)
        self.start()
        self.assertFalse(payments.save_rule_snapshot(run, 1000, "rule_dependencies", (1009, [])))
        self.assertEqual(self.transitions().count(("rule_dependencies", run)), 1)

    def test_transient_capture_failure_retries_in_background_until_recovery(self) -> None:
        self.rules["data"]["groups"] = [{"name": "shop", "file": "shop.yml", "rules": [
            {"type": "alerting", "name": "Quiet", "duration": 37}]}]
        for failed_path in ("/api/v1/rules", "/metrics"):
            with self.subTest(failed_path=failed_path):
                def unavailable(url, timeout):
                    if urllib.parse.urlsplit(url).path == failed_path:
                        raise HTTPError(url, 503, "unavailable", {}, None)
                    return self.prometheus_response(url, timeout)

                def recover(seconds):
                    self.assertGreater(seconds, 0)
                    self.clock.return_value += seconds
                    self.assertTrue(payments.active_parts("/pay"))
                    self.rules_api.side_effect = self.prometheus_response

                self.threads.reset_mock()
                self.rules_api.side_effect = unavailable
                run = self.start()
                activated_at = self.clock.return_value
                self.assertTrue(payments.active_parts("/pay"))
                with patch.object(payments.time, "sleep", side_effect=recover), self.assertLogs(payments.app.logger):
                    self.run_worker()
                self.threads.assert_called_once()
                self.assertEqual([event for event, rid in self.transitions() if rid == run],
                                 ["armed", "on", "rule_snapshot"])
                saved = json.loads(self.log.read_text().splitlines()[-1])
                rule, = saved["rules"]
                self.assertEqual((saved["reload_ts"], rule["name"], rule["duration"]), (900, "Quiet", 37))
                self.watch_mock.assert_called_with(run, activated_at, 900)

    def test_retry_stops_with_the_selected_run(self) -> None:
        for action in ("stop", "replace", "expire"):
            with self.subTest(action=action):
                run = self.start()
                self.assertTrue(payments.active_parts("/pay"))
                self.rules_api.reset_mock()
                self.rules_api.side_effect = TimeoutError("timeout")

                def close_run(seconds):
                    self.clock.return_value += seconds
                    if action == "stop":
                        fault.stop()
                    elif action == "replace":
                        self.start()
                    else:
                        self.clock.return_value = json.loads(self.state.read_text())["end"]
                    self.rules_api.side_effect = self.prometheus_response

                with patch.object(payments.time, "sleep", side_effect=close_run) as wait, self.assertLogs(payments.app.logger):
                    self.run_worker()
                wait.assert_called_once()
                self.rules_api.assert_called_once()
                self.assertNotIn(("rule_snapshot", run), self.transitions())
        self.watch_mock.assert_not_called()

    def test_retry_rejects_a_reload_after_activation_in_the_same_millisecond(self) -> None:
        self.clock.return_value = 1000.12355
        run = self.start()
        payments.active_parts("/pay")
        self.rules_api.side_effect = TimeoutError("timeout")

        def reload_and_recover(seconds):
            self.clock.return_value += seconds
            self.metrics = self.metrics.replace(b"900", b"1000.12359")
            self.rules_api.side_effect = self.prometheus_response

        with patch.object(payments.time, "sleep", side_effect=reload_and_recover) as wait, self.assertLogs(payments.app.logger):
            self.run_worker()
        wait.assert_called_once()
        self.assertNotIn(("rule_snapshot", run), self.transitions())
        self.watch_mock.assert_not_called()

    def test_restart_before_initial_capture_uses_the_original_activation_cutoff(self) -> None:
        for legacy, epoch, captured in (
            (False, b"1000.12351", True), (False, b"1000.12359", False),
            (True, b"1000.12", True), (True, b"1000.12359", False),
        ):
            with self.subTest(legacy=legacy, epoch=epoch):
                self.clock.return_value = 1000
                run = self.start()
                self.clock.return_value = 1000.12355
                self.assertTrue(payments.active_parts("/pay"))
                if legacy:
                    records = [json.loads(line) for line in self.log.read_text().splitlines()]
                    records[-1].pop("activated_at", None)  # Older on events contain only rounded ts.
                    self.log.write_text("".join(json.dumps(r) + "\n" for r in records))
                payments._watched_run = payments._observation = None
                self.clock.return_value = 1010
                self.metrics = (b"prometheus_config_last_reload_success_timestamp_seconds " + epoch
                                + b"\nprometheus_config_last_reload_successful 1\n")
                self.assertTrue(payments.active_parts("/pay"))
                if captured:
                    self.run_worker()
                else:
                    with self.assertLogs(payments.app.logger):
                        self.run_worker()
                self.assertEqual(self.transitions().count(("on", run)), 1)
                self.assertEqual(self.transitions().count(("rule_snapshot", run)), int(captured))

    def test_two_workers_capturing_the_same_activation_write_one_snapshot(self) -> None:
        run = self.start()
        self.assertTrue(payments.active_parts("/pay"))
        initial = self.threads.call_args.kwargs
        payments._watched_run = payments._observation = None
        self.clock.return_value = 1010
        self.assertTrue(payments.active_parts("/pay"))
        resumed = self.threads.call_args.kwargs
        both_reading = threading.Barrier(2, timeout=3)

        def concurrent_response(url, timeout):
            if "/api/v1/rules?" in url:
                both_reading.wait()
            return self.prometheus_response(url, timeout)

        self.rules_api.side_effect = concurrent_response
        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = [workers.submit(job["target"], *job["args"]) for job in (initial, resumed)]
            for job in jobs:
                job.result(timeout=5)
        self.assertEqual(self.transitions(), [("armed", run), ("on", run), ("rule_snapshot", run)])

    def test_existing_snapshot_without_reload_timestamp_is_preserved(self) -> None:
        run = self.start()
        payments.active_parts("/pay")
        legacy = {"event": "rule_snapshot", "run_id": run, "ts": 1000, "rules": []}
        with self.log.open("a") as log:
            log.write(json.dumps(legacy) + "\n")
        original = self.log.read_bytes()
        self.clock.return_value = 1005
        payments.resume_rule_watch(run, 1005)
        self.rules_api.assert_not_called()
        self.watch_mock.assert_not_called()
        self.assertTrue(payments.save_rule_snapshot(run, 1000, "rule_snapshot", (900, [])))
        self.assertFalse(payments.save_rule_snapshot(run, 1000, "rule_dependencies", (1001, [])))
        self.assertEqual(self.log.read_bytes(), original)

    def test_permanent_http_error_leaves_snapshot_unavailable_without_retry(self) -> None:
        self.rules_api.side_effect = HTTPError(payments.PROM, 404, "missing", {}, None)
        run = self.start()
        payments.active_parts("/pay")
        with patch.object(payments.time, "sleep", side_effect=AssertionError("retried 404")), self.assertLogs(payments.app.logger):
            self.run_worker()
        self.rules_api.assert_called_once()
        self.assertNotIn(("rule_snapshot", run), self.transitions())

    def test_worker_start_failure_allows_next_request_to_resume_capture(self) -> None:
        self.threads.return_value.start.side_effect = [RuntimeError("can't start new thread"), None]
        run = self.start()
        with self.assertLogs(payments.app.logger, level="WARNING"):
            self.assertTrue(payments.active_parts("/pay"))
        self.assertTrue(payments.active_parts("/pay"))
        self.assertEqual(self.threads.call_count, 2)
        self.run_worker()
        self.assertEqual(self.transitions(), [("armed", run), ("on", run), ("rule_snapshot", run)])

    def test_incomplete_snapshot_write_preserves_readable_run_history(self) -> None:
        class ShortWrite(io.FileIO):
            def write(self, data):
                return super().write(data[:8])

        def open_for_capture(path, mode="r", **kwargs):
            if path == payments.LOG:
                return ShortWrite(path, mode)
            return open(path, mode, **kwargs)

        run = self.start()
        self.assertTrue(payments.active_parts("/pay"))
        with patch.object(payments, "open", open_for_capture, create=True), self.assertLogs(payments.app.logger):
            self.run_worker()
        fault.stop()
        self.assertEqual(self.transitions(), [("armed", run), ("on", run), ("stopped", run)])

    def test_requests_and_run_transitions_continue_during_a_slow_capture(self) -> None:
        for action in ("active", "stop", "replace", "expire"):
            with self.subTest(action=action):
                entered, release = threading.Event(), threading.Event()
                workers = []

                def worker(**kwargs):
                    thread = threading.Thread(**kwargs)
                    workers.append(thread)
                    return thread

                def slow_response(*args, **kwargs):
                    entered.set()
                    if not release.wait(timeout=5):
                        raise TimeoutError("capture held up a request or transition")
                    return self.prometheus_response(*args, **kwargs)

                self.threads.side_effect = worker
                self.rules_api.side_effect = slow_response
                run = self.start()
                with ThreadPoolExecutor(max_workers=2) as requests:
                    try:
                        activating = requests.submit(payments.active_parts, "/pay")
                        self.assertTrue(entered.wait(timeout=2))
                        self.assertTrue(activating.result(timeout=2))
                        self.assertTrue(requests.submit(payments.active_parts, "/pay").result(timeout=2))
                        if action == "stop":
                            requests.submit(fault.stop).result(timeout=2)
                        elif action == "replace":
                            requests.submit(self.start).result(timeout=2)
                        elif action == "expire":
                            self.clock.return_value += 60
                    finally:
                        release.set()
                        for thread in workers:
                            thread.join(timeout=2)
                self.assertEqual(len(workers), 1)
                self.assertFalse(workers[0].is_alive())
                self.assertEqual(self.transitions().count(("rule_snapshot", run)), int(action == "active"))

    def test_invalid_alert_hold_or_group_interval_rejects_the_snapshot(self):
        rule = {"type": "alerting", "name": "Checkout", "duration": 0}
        group = {"name": "shop", "file": "shop.yml", "rules": [rule]}
        self.rules["data"]["groups"] = [group]
        invalid = (None, True, -1, float("inf"), float("nan"))
        for target, field, values in ((rule, "keepFiringFor", invalid), (group, "interval", (*invalid, 0))):
            for value in values:
                with self.subTest(field=field, value=value), patch.dict(target, {field: value}):
                    with self.assertLogs(payments.app.logger, level="WARNING"):
                        self.assertIsNone(payments.rule_snapshot(1000))

    def test_invalid_response_cannot_be_recorded_as_empty_or_partial(self) -> None:
        good = {"type": "alerting", "name": "A", "duration": 0, "labels": {}}

        def with_rules(rules):
            return {"status": "success", "data": {"groups": [{"name": "shop", "file": "shop.yml", "rules": rules}]}}

        for response in (
            {"status": "error", "data": {"groups": []}}, {"status": "success", "data": {"groups": {}}},
            {"status": "success", "data": {"groups": [], "groupNextToken": "more"}},
            with_rules([good, {**good, "duration": None}]), with_rules([good, {**good, "duration": float("nan")}]),
            with_rules([good, {**good, "labels": {"variant": 7}}]),
        ):
            with self.subTest(response=response):
                self.rules = response
                run = self.start()
                self.assertTrue(payments.active_parts("/pay"))
                with self.assertLogs(payments.app.logger, level="WARNING"):
                    self.run_worker()
                self.assertNotIn(("rule_snapshot", run), self.transitions())

    def test_delayed_worker_verifies_the_last_reload_against_unrounded_activation(self) -> None:
        cases = [
            ("1000.12351", 1, True), ("1000.12359", 1, False), ("900", 0, False),
            ("nan", 1, False), ("0", 1, False), (None, 1, False), ("900", None, False),
        ]
        for value, successful, captured in cases:
            with self.subTest(value=value, successful=successful):
                self.clock.return_value = 1000.12355
                run = self.start()
                self.assertTrue(payments.active_parts("/pay"))
                self.clock.return_value = 1010
                self.metrics = b"another_metric 1\n"
                if successful is not None:
                    self.metrics += f"prometheus_config_last_reload_successful {successful}\n".encode()
                if value is not None:
                    self.metrics += f"prometheus_config_last_reload_success_timestamp_seconds {value}\n".encode()
                if captured:
                    self.run_worker()
                else:
                    with self.assertLogs(payments.app.logger, level="WARNING"):
                        self.run_worker()
                self.assertEqual(("rule_snapshot", run) in self.transitions(), captured)

    def test_capture_clock_earlier_than_activation_is_discarded(self) -> None:
        run = self.start()
        self.clock.return_value = 1005
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1004
        self.run_worker()
        self.assertEqual(self.transitions(), [("armed", run), ("on", run)])

    def test_active_replacement_observes_new_run_without_idle(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts("/pay"))

        second = self.start()
        self.assertTrue(payments.active_parts("/pay"))
        self.assertTrue(payments.active_parts("/pay"))

        self.assertNotEqual(first, second)
        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("replaced", first),
            ("armed", second), ("on", second),
        ])

    def test_immediate_restart_observes_new_run_without_idle(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts("/pay"))

        fault.stop()
        second = self.start()
        self.assertTrue(payments.active_parts("/pay"))

        self.assertNotEqual(first, second)
        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("stopped", first),
            ("armed", second), ("on", second),
        ])

    def test_natural_expiry_closes_observed_run_once(self) -> None:
        run_id = self.start()
        self.assertTrue(payments.active_parts("/pay"))

        self.clock.return_value = 1060
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(payments.active_parts("/pay"), [])

        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_future_replacement_never_emits_stale_off_for_new_run(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts("/pay"))

        second = self.start("1970-01-01T00:18:20+00:00")
        self.assertEqual(payments.active_parts("/pay"), [])
        self.clock.return_value = 1100
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1160
        self.assertEqual(payments.active_parts("/pay"), [])

        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("replaced", first),
            ("armed", second), ("on", second), ("off", second),
        ])

    def test_restart_preserves_on_and_closes_expiry_once(self) -> None:
        run_id = self.start()
        self.assertTrue(payments.active_parts("/pay"))
        payments._observation = None
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_restart_first_observation_depends_on_live_window(self) -> None:
        for timestamp, expected in ((1001, ["armed", "on"]), (1060, ["armed"])):
            with self.subTest(timestamp=timestamp):
                self.clock.return_value = 1000
                run_id = self.start()
                payments._observation = None
                self.clock.return_value = timestamp
                self.assertEqual(bool(payments.active_parts("/pay")), timestamp < 1060)
                self.assertEqual([event for event, rid in self.transitions() if rid == run_id], expected)

    def test_independent_workers_refresh_on_and_off_before_writing(self) -> None:
        run_id = self.start("1970-01-01T00:18:20+00:00")
        self.assertEqual(payments.active_parts("/pay"), [])
        waiting_worker = payments._observation
        self.clock.return_value = 1100
        self.assertTrue(payments.active_parts("/pay"))
        active_worker = payments._observation
        payments._observation = waiting_worker
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1160
        self.assertEqual(payments.active_parts("/pay"), [])
        payments._observation = active_worker
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_terminal_observation_cannot_resurrect_after_clock_moves_back(self) -> None:
        run_id = self.start()
        payments.active_parts("/pay")
        self.clock.return_value = 1060
        payments.active_parts("/pay")
        self.clock.return_value = 1001
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_legacy_observation_is_recovered_only_for_matching_armed_segment(self) -> None:
        self.start()
        state = json.loads(self.state.read_text())
        del state["run_id"]
        self.state.write_text(json.dumps(state))
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        del records[0]["run_id"]
        records.append({"ts": 1000, "event": "on"})
        self.log.write_text("".join(json.dumps(record) + "\n" for record in records))
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([record["event"] for record in records], ["armed", "on", "off"])

    def test_unchanged_requests_do_not_rescan_journal(self) -> None:
        self.start()
        payments.active_parts("/pay")
        with patch.object(payments, "observed_event", side_effect=AssertionError("rescanned")):
            self.assertTrue(payments.active_parts("/pay"))
            self.assertTrue(payments.active_parts("/pay"))

    def test_restart_after_stop_does_not_emit_stale_observation(self) -> None:
        run_id = self.start()
        payments.active_parts("/pay")
        fault.stop()
        payments._observation = None
        self.clock.return_value = 1060
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("stopped", run_id),
        ])

    def test_new_run_does_not_inherit_legacy_or_other_run_observations(self) -> None:
        first = self.start()
        payments.active_parts("/pay")
        with self.log.open("a") as log:
            log.write(json.dumps({"event": "off", "ts": 1000}) + "\n")
        second = self.start()
        payments._observation = None
        self.assertTrue(payments.active_parts("/pay"))
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([record["event"] for record in records if record.get("run_id") == second],
                         ["armed", "on"])
        self.assertNotEqual(first, second)

    def test_legacy_delayed_off_and_blank_lines_do_not_hide_activation(self) -> None:
        self.start()
        state = json.loads(self.state.read_text())
        del state["run_id"]
        self.state.write_text(json.dumps(state))
        armed = json.loads(self.log.read_text())
        del armed["run_id"]
        records = [armed, {"event": "off", "ts": 1000}, {"event": "on", "ts": 1001}]
        self.log.write_text("\n" + "\n\n".join(json.dumps(record) for record in records) + "\n")
        self.assertTrue(payments.active_parts("/pay"))
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        events = [json.loads(line)["event"] for line in self.log.read_text().splitlines() if line.strip()]
        self.assertEqual(events, ["armed", "off", "on", "off"])

    def test_recovery_ignores_activation_after_terminal_record(self) -> None:
        run_id = self.start()
        payments.active_parts("/pay")
        with self.log.open("a") as log:
            for event in ("off", "on"):
                log.write(json.dumps({"event": event, "ts": 1000, "run_id": run_id}) + "\n")
        payments._observation = None
        self.assertEqual(payments.active_parts("/pay"), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id), ("on", run_id),
        ])
