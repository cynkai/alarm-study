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
        self.enterContext(patch.object(payments, "_active", None))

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
