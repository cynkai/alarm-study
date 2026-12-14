import io
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from payments import rule_evidence as evidence

try:
    from payments import payments
except ModuleNotFoundError as error:
    if error.name not in {"flask", "fcntl"}:
        raise
    payments = None


GROUP = '/etc/prometheus/rules/checkout.yml;checkout'
START = evidence.Group(epoch=12, process=10, total=40, failures=4, size=2, started=100, duration=.01)


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def sample(rules, frame, previous=None, final=None):
    group = {"file": "/etc/prometheus/rules/checkout.yml", "name": "checkout", "lastEvaluation": iso(frame.started),
             "evaluationTime": frame.duration, "rules": rules}
    payload = {"status": "success", "data": {"groups": [group]}}
    previous = previous or evidence.Checkpoint(START, 101, True)
    readings = [(106, {GROUP: frame}, 106.01), (106.1, {GROUP: final or frame}, 106.11)]
    with (
        patch.object(evidence, "read_counters", side_effect=readings),
        patch.object(evidence.urllib.request, "urlopen", return_value=io.BytesIO(json.dumps(payload).encode())),
    ):
        return evidence.observe("http://prometheus:9090", {GROUP: previous})[1]


def recording(name, health, ts):
    return {"name": name, "type": "recording", "health": health, "lastEvaluation": iso(ts)}


class RuleEvidenceTests(unittest.TestCase):
    def test_identifies_one_failed_sibling_by_exact_counter_ordinal(self):
        frame = replace(START, total=42, failures=5, started=105)
        rules = [recording("good", "ok", 105.001), recording("bad", "err", 105.004)]
        self.assertEqual(sample(rules, frame), [{
            "event": "rule_failures", "group": GROUP, "process_start": 10, "reload_ts": 12, "first_failure": 5, "last_failure": 5,
            "rules": ["bad"], "evaluation_ts": 105, "evaluation_end": 105.01,
        }])
        # A single poll cannot establish ordering between two failed evaluations in the same round.
        second = [recording("good", "err", 105.001), rules[1]]
        event, = sample(second, replace(frame, failures=6))
        self.assertEqual((event["first_failure"], event["last_failure"], event["rules"]), (5, 6, ["bad", "good"]))

    def test_unknown_coverage_does_not_assign_counter_increases_to_current_health(self):
        frame = replace(START, total=42, failures=5, started=105)
        rules = [recording("good", "ok", 105), recording("bad", "err", 105)]
        cases = [
            (rules, replace(frame, total=44), None, None),  # A whole round was missed.
            (rules, replace(frame, failures=6), None, None),
            (rules, replace(frame, process=11), None, None),
            (rules, replace(frame, epoch=100.5), None, None),
            (rules, frame, evidence.Checkpoint(START, 101, False), None),
            (rules, frame, None, replace(frame, total=43)),  # Another rule started while reading health.
            ([rules[0], recording("bad", "err", 100)], frame, None, None),
            ([rules[0], recording("bad", "unknown", 105)], frame, None, None),
            ([rules[1]], frame, None, None),
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(sample(*case), [])

    def test_waits_out_in_flight_evaluations_and_recalibrates_after_missed_round(self):
        initial, _, _ = evidence.advance({}, (101, {GROUP: START}, 101.1))
        ready = replace(START, total=42, started=105)
        sealed, _, _ = evidence.advance(initial, (106, {GROUP: ready}, 106.1))
        self.assertTrue(sealed[GROUP].complete)
        running = replace(ready, total=43, failures=5)
        ongoing, candidates, events = evidence.advance(sealed, (109, {GROUP: running}, 109.1))
        self.assertEqual((ongoing, candidates), (sealed, {}))
        complete = replace(running, total=44, started=109)
        _, candidates, events = evidence.advance(ongoing, (110, {GROUP: complete}, 110.1))
        self.assertEqual(candidates, {GROUP: 5})
        missed = replace(complete, total=48, failures=7, started=119)
        anchor, candidates, events = evidence.advance(ongoing, (120, {GROUP: missed}, 120.1))
        self.assertFalse(anchor[GROUP].complete)
        self.assertEqual(candidates, {})

    def test_metrics_parser_keeps_full_escaped_group_and_requires_all_markers(self):
        label = r'"/rules/x.yml;g\n\"test"'
        lines = [b"process_start_time_seconds 10\n",
                 b"prometheus_config_last_reload_success_timestamp_seconds 12\n",
                 b"prometheus_config_last_reload_successful 1\n"]
        metrics = {"evaluations_total": 40, "evaluation_failures_total": 4, "group_rules": 2,
                   "group_last_evaluation_timestamp_seconds": 100, "group_last_duration_seconds": 0.01}
        for k, v in metrics.items():
            lines.append(f"prometheus_rule_{k}{{rule_group={label}}} {v}\n".encode())
        self.assertEqual(evidence.groups_from_metrics(lines), {json.loads(label): START})
        self.assertEqual(evidence.groups_from_metrics(lines[:-1]), {})
        with self.assertRaises(ValueError):
            evidence.groups_from_metrics(lines[1:])

    def test_retain_proven_round_if_reload_is_observed_before_next_rule_starts(self):
        prev = {GROUP: evidence.Checkpoint(START, 101, True)}
        current = replace(START, epoch=102)
        retained, _, events = evidence.advance(prev, (102.1, {GROUP: current}, 102.11))
        self.assertEqual(events, [{"event": "rule_counter_continuity", "group": GROUP, "process_start": 10,
                                   "previous_reload_ts": 12, "reload_ts": 102, "failures": 4}])
        _, _, repeated = evidence.advance(retained, (102.2, {GROUP: current}, 102.21))
        self.assertEqual(repeated, [])
        self.assertTrue(retained[GROUP].complete)
        failed = replace(current, total=42, failures=5, started=105)
        _, candidates, events = evidence.advance(retained, (106, {GROUP: failed}, 106.01))
        self.assertEqual(candidates, {GROUP: 5})
        for changed in (failed, replace(current, size=1), replace(current, total=1, failures=0)):
            with self.subTest(changed=changed):
                uncertain, candidates, events = evidence.advance(prev, (106, {GROUP: changed}, 106.01))
                self.assertEqual(events, [])
                self.assertFalse(uncertain[GROUP].complete)
                self.assertEqual(candidates, {})

    def test_reset_can_reuse_ordinals_but_cannot_bridge_a_recreated_group(self):
        before = {GROUP: evidence.Checkpoint(START, 101, True)}
        # Counts and even cardinality may converge again on the other side of a reload.
        after = replace(START, epoch=102, started=103)
        reset, _, bridges = evidence.advance(before, (104, {GROUP: after}, 104.01))
        self.assertEqual(bridges, [])
        self.assertFalse(reset[GROUP].complete)
        disappeared, _, _ = evidence.advance(before, (102, {}, 102.01))
        restored, _, bridges = evidence.advance(disappeared, (104, {GROUP: after}, 104.01))
        self.assertEqual(bridges, [])
        self.assertFalse(restored[GROUP].complete)

    @unittest.skipIf(payments is None, "journal writes require Flask and POSIX file locking")
    def test_repeated_receipts_share_request_state_cache_until_external_transition(self):
        with tempfile.TemporaryDirectory() as directory:
            state, log = Path(directory, "active.json"), Path(directory, "fault.log")
            state.write_text(json.dumps({"run_id": "run", "end": 120}))
            log.write_text('{"event":"on","run_id":"run","ts":90}\n')
            with (
                patch.object(payments, "STATE", state), patch.object(payments, "LOG", log),
                patch.object(payments, "_observation", None), patch.object(payments.time, "time", return_value=100),
                patch.object(payments, "observed_event", wraps=payments.observed_event) as scan,
            ):
                for _ in range(3):
                    self.assertTrue(payments.save_rule_event("run", 90, {"event": "rule_failures"}))
                self.assertEqual(scan.call_count, 1)
                with log.open("a") as f:
                    f.write('{"event":"stopped","run_id":"run","ts":100}\n')
                self.assertFalse(payments.save_rule_event("run", 90, {"event": "rule_failures"}))
                self.assertEqual(scan.call_count, 2)

    @unittest.skipIf(payments is None, "journal writes require Flask and POSIX file locking")
    def test_healthy_counter_scrape_reports_reload_without_fetching_rule_inventory(self):
        epochs = []
        with (
            patch.object(payments, "load_state", side_effect=[{"run_id": "run", "end": 120}, None]),
            patch.object(payments.time, "time", return_value=101),
            patch.object(payments.time, "sleep"),
            patch.object(evidence, "read_counters", return_value=(101, {GROUP: START}, 101.1)),
            patch.object(evidence.urllib.request, "urlopen") as inventory,
        ):
            payments.watch_rule_failures("run", 90, epochs.append)
        self.assertEqual(epochs, [START.epoch])
        inventory.assert_not_called()

    @unittest.skipIf(payments is None, "journal writes require Flask and POSIX file locking")
    def test_run_fence_rechecked_after_slow_probe_and_no_duplicate_activation(self):
        details = {"event": "rule_failures", "group": GROUP, "reload_ts": 12, "first_failure": 5, "last_failure": 5, "rules": ["bad"]}
        for replaced in (False, True):
            with self.subTest(replaced=replaced), tempfile.TemporaryDirectory() as directory:
                state = Path(directory, "active.json")
                log = Path(directory, "fault.log")
                state.write_text(json.dumps({"run_id": "old", "end": 120}))
                log.write_text('{"event":"on","run_id":"old","ts":90}\n')

                def observe(prom, checkpoints):
                    if replaced:
                        state.write_text(json.dumps({"run_id": "new", "end": 130}))
                    return {}, [details]

                with (
                    patch.object(payments, "STATE", state),
                    patch.object(payments, "LOG", log),
                    patch.object(payments.time, "time", return_value=100),
                    patch.object(payments.time, "sleep", side_effect=lambda _: state.unlink()),
                    patch.object(evidence, "observe", side_effect=observe),
                ):
                    payments.watch_rule_failures("old", 90, lambda epoch: None)
                events = list(map(json.loads, log.read_text().splitlines()))
                self.assertEqual([r["event"] for r in events], ["on"] if replaced else ["on", "rule_failures"])
                if not replaced:
                    self.assertEqual(events[-1], {"event": "rule_failures", "run_id": "old", "ts": 100, **details})


if __name__ == "__main__":
    unittest.main()
