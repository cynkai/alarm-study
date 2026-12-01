import base64
import io
import json
import shlex
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fault import fault


def scenario(**fields):
    return {"duration_s": 60, "parts": [{"type": "error", "path": "/pay"}], **fields}


def code(raw):
    return base64.urlsafe_b64encode(raw.encode()).decode()


def invalid_inputs():
    yield "broken JSON", "{"
    yield "non-object scenario", "[]"
    yield "non-object part", json.dumps(scenario(parts=[None]))
    yield "invalid type", json.dumps(scenario(parts=[{"type": ["error"], "path": "/pay"}]))
    for duration in (True, 1.5, 10**12):
        yield f"duration={duration}", json.dumps(scenario(duration_s=duration))
    for rate in (True, "nan", 0, 2, {}):
        part = {"type": "error", "path": "/pay", "rate": rate}
        yield f"rate={rate}", json.dumps(scenario(parts=[part]))
    for ms in (-1, 0, True, "slow", "25", 10**16, float("inf")):
        part = {"type": "latency", "path": "/stock", "ms": ms}
        yield f"ms={ms}", json.dumps(scenario(parts=[part]))
    for at in ("later", "2030-06-15T08:00:00", "9999-12-31T23:59:59Z", None):
        yield f"at={at}", json.dumps(scenario(at=at))


class FaultValidationTests(unittest.TestCase):
    def assert_rejected(self, command, raw):
        output, errors = io.StringIO(), io.StringIO()
        with (
            patch.object(fault.sys, "stdin", io.StringIO(raw)),
            redirect_stdout(output), redirect_stderr(errors),
            self.assertRaises(SystemExit) as rejected,
        ):
            if command == "encode":
                fault.encode()
            else:
                fault.start(code(raw))
        self.assertEqual(rejected.exception.code, 1)
        self.assertEqual(output.getvalue(), "")
        self.assertIn("오류", errors.getvalue())

    def encode(self, value):
        output = io.StringIO()
        with patch.object(fault.sys, "stdin", io.StringIO(json.dumps(value))), redirect_stdout(output):
            fault.encode()
        return shlex.split(output.getvalue().splitlines()[-1])[-1]

    def test_encode_rejects_unusable_inputs_without_issuing_command(self):
        for label, raw in invalid_inputs():
            with self.subTest(label=label):
                self.assert_rejected("encode", raw)
        for at in ("+nope", "+" + "9" * 400):
            with self.subTest(at=at):
                self.assert_rejected("encode", json.dumps(scenario(at=at)))

    @unittest.skipIf(fault.fcntl is None, "requires POSIX file locking")
    def test_rejected_direct_start_preserves_active_run_and_journal(self):
        with tempfile.TemporaryDirectory() as directory:
            state, log = Path(directory, "active.json"), Path(directory, "fault.log")
            with (
                patch.object(fault, "STATE", str(state)), patch.object(fault, "LOG", str(log)),
                patch.object(fault.time, "time", return_value=1000), redirect_stdout(io.StringIO()),
            ):
                fault.start(code(json.dumps(scenario())))
                state_before, log_before = state.read_bytes(), log.read_bytes()
                for label, raw in invalid_inputs():
                    with self.subTest(label=label):
                        state.write_bytes(state_before)
                        log.write_bytes(log_before)
                        self.assert_rejected("start", raw)
                        self.assertEqual(state.read_bytes(), state_before)
                        self.assertEqual(log.read_bytes(), log_before)
                        self.assertFalse(state.with_suffix(".json.tmp").exists())

    @unittest.skipIf(fault.fcntl is None, "requires POSIX file locking")
    def test_valid_encoded_fields_and_schedules_are_still_executable(self):
        parts = [
            {"type": "error", "path": "/custom", "rate": "0.5"},
            {"type": "latency", "path": "/stock", "ms": 20},
            {"type": "latency", "path": "/pay", "ms": 0.25},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory, "active.json")
            with (
                patch.object(fault, "STATE", str(state)),
                patch.object(fault, "LOG", str(Path(directory, "fault.log"))),
                patch.object(fault.time, "time") as clock, redirect_stdout(io.StringIO()),
            ):
                for at, duration, expected in [
                    ("now", 60, 1010), ("now", 60.0, 1010), ("+30", "60", 1030),
                    ("1970-01-01T09:18:20+09:00", 60, 1100),
                ]:
                    with self.subTest(at=at, duration=duration):
                        clock.return_value = 1000
                        sealed = self.encode(scenario(at=at, duration_s=duration, parts=parts))
                        clock.return_value = 1010
                        fault.start(sealed)
                        active = json.loads(state.read_text())
                        self.assertEqual((active["start"], active["end"]), (expected, expected + 60))
                        self.assertEqual(active["parts"][0]["path"], "/custom")
                        self.assertEqual(float(active["parts"][0]["rate"]), 0.5)
                        self.assertEqual([p["ms"] for p in active["parts"][1:]], [20, 0.25])
                        self.assertEqual(float(active["parts"][1].get("rate", 1)), 1.0)
