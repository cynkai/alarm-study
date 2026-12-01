import base64
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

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

    def start(self, at: str = "now") -> str:
        scenario = {
            "at": at, "duration_s": 60,
            "parts": [{"type": "error", "path": "/pay", "rate": 1}],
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

    def test_active_replacement_observes_new_run_without_idle(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts())

        second = self.start()
        self.assertTrue(payments.active_parts())
        self.assertTrue(payments.active_parts())

        self.assertNotEqual(first, second)
        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("replaced", first),
            ("armed", second), ("on", second),
        ])

    def test_immediate_restart_observes_new_run_without_idle(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts())

        fault.stop()
        second = self.start()
        self.assertTrue(payments.active_parts())

        self.assertNotEqual(first, second)
        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("stopped", first),
            ("armed", second), ("on", second),
        ])

    def test_natural_expiry_closes_observed_run_once(self) -> None:
        run_id = self.start()
        self.assertTrue(payments.active_parts())

        self.clock.return_value = 1060
        self.assertEqual(payments.active_parts(), [])
        self.assertEqual(payments.active_parts(), [])

        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_future_replacement_never_emits_stale_off_for_new_run(self) -> None:
        first = self.start()
        self.assertTrue(payments.active_parts())

        second = self.start("1970-01-01T00:18:20+00:00")
        self.assertEqual(payments.active_parts(), [])
        self.clock.return_value = 1100
        self.assertTrue(payments.active_parts())
        self.clock.return_value = 1160
        self.assertEqual(payments.active_parts(), [])

        self.assertEqual(self.transitions(), [
            ("armed", first), ("on", first), ("replaced", first),
            ("armed", second), ("on", second), ("off", second),
        ])

    def test_restart_preserves_on_and_closes_expiry_once(self) -> None:
        run_id = self.start()
        self.assertTrue(payments.active_parts())
        payments._observation = None
        self.assertTrue(payments.active_parts())
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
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
                self.assertEqual(bool(payments.active_parts()), timestamp < 1060)
                self.assertEqual([event for event, rid in self.transitions() if rid == run_id], expected)

    def test_independent_workers_refresh_on_and_off_before_writing(self) -> None:
        run_id = self.start("1970-01-01T00:18:20+00:00")
        self.assertEqual(payments.active_parts(), [])
        waiting_worker = payments._observation
        self.clock.return_value = 1100
        self.assertTrue(payments.active_parts())
        active_worker = payments._observation
        payments._observation = waiting_worker
        self.assertTrue(payments.active_parts())
        self.clock.return_value = 1160
        self.assertEqual(payments.active_parts(), [])
        payments._observation = active_worker
        self.assertEqual(payments.active_parts(), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id),
        ])

    def test_terminal_observation_cannot_resurrect_after_clock_moves_back(self) -> None:
        run_id = self.start()
        payments.active_parts()
        self.clock.return_value = 1060
        payments.active_parts()
        self.clock.return_value = 1001
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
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
        self.assertTrue(payments.active_parts())
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
        records = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([record["event"] for record in records], ["armed", "on", "off"])

    def test_unchanged_requests_do_not_rescan_journal(self) -> None:
        self.start()
        payments.active_parts()
        with patch.object(payments, "observed_event", side_effect=AssertionError("rescanned")):
            self.assertTrue(payments.active_parts())
            self.assertTrue(payments.active_parts())

    def test_restart_after_stop_does_not_emit_stale_observation(self) -> None:
        run_id = self.start()
        payments.active_parts()
        fault.stop()
        payments._observation = None
        self.clock.return_value = 1060
        self.assertEqual(payments.active_parts(), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("stopped", run_id),
        ])

    def test_new_run_does_not_inherit_legacy_or_other_run_observations(self) -> None:
        first = self.start()
        payments.active_parts()
        with self.log.open("a") as log:
            log.write(json.dumps({"event": "off", "ts": 1000}) + "\n")
        second = self.start()
        payments._observation = None
        self.assertTrue(payments.active_parts())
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
        self.assertTrue(payments.active_parts())
        self.clock.return_value = 1060
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
        events = [json.loads(line)["event"] for line in self.log.read_text().splitlines() if line.strip()]
        self.assertEqual(events, ["armed", "off", "on", "off"])

    def test_recovery_ignores_activation_after_terminal_record(self) -> None:
        run_id = self.start()
        payments.active_parts()
        with self.log.open("a") as log:
            for event in ("off", "on"):
                log.write(json.dumps({"event": event, "ts": 1000, "run_id": run_id}) + "\n")
        payments._observation = None
        self.assertEqual(payments.active_parts(), [])
        self.assertEqual(self.transitions(), [
            ("armed", run_id), ("on", run_id), ("off", run_id), ("on", run_id),
        ])
