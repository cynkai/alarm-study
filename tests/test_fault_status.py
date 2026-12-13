import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from fault import fault


class FaultStatusTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.state = Path(directory, "active.json")
        self.log = Path(directory, "fault.log")
        self.enterContext(patch.object(fault, "STATE", self.state))
        self.enterContext(patch.object(fault, "LOG", self.log))
        self.schedule = {"start": 1000, "end": 1060, "run_id": "current",
                         "parts": [{"path": "/pay", "type": "error"}]}

    def status(self, now):
        with patch.object(fault.time, "time", return_value=now), redirect_stdout(io.StringIO()) as output:
            fault.status()
        text = output.getvalue()
        self.assertNotIn("/pay", text)
        return text

    def test_current_reservation_waits_then_expires_despite_other_activations(self):
        self.state.write_text(json.dumps(self.schedule))
        self.log.write_text('{"event":"armed","run_id":"current"}\n'
                            '{"event":"on","run_id":"prior","ts":1001}\n{"event":"on","ts":1002}\n')
        self.assertIn("예약 대기 중", self.status(999))
        self.assertIn("첫 장애 적용 대기 중", self.status(1005))
        self.assertIn("활성화 기록 없이 종료", self.status(1060))

    def test_status_reports_first_activation_after_expiry_too(self):
        self.state.write_text(json.dumps(self.schedule))
        self.log.write_text('{"event":"armed","run_id":"current"}\n'
                            '{"event":"on","run_id":"current","ts":1006,"activated_at":1005.9998}\n'
                            '{"event":"on","run_id":"current","ts":1015}\n')
        for now in (1020, 1060):
            text = self.status(now)
            self.assertIn("실행 ID: current", text)
            self.assertIn(f"최초 활성화: {fault.kst(1005)}", text)

    @unittest.skipIf(fault.fcntl is None, "requires POSIX file locking")
    def test_state_is_read_after_acquiring_the_journal_lock(self):
        self.state.write_text(json.dumps({**self.schedule, "run_id": "prior"}))
        self.log.write_text('{"event":"armed","run_id":"current"}\n'
                            '{"event":"on","run_id":"current","ts":1001}\n')

        def finish_replacement(log, mode):
            self.assertEqual(mode, fault.fcntl.LOCK_SH)
            self.state.write_text(json.dumps(self.schedule))

        with patch.object(fault.fcntl, "flock", side_effect=finish_replacement):
            text = self.status(1010)
        self.assertIn("실행 ID: current", text)
        self.assertIn(f"최초 활성화: {fault.kst(1001)}", text)

    def test_missing_history_and_legacy_state_do_not_borrow_an_activation(self):
        self.assertIn("켜진 장애 없음", self.status(1000))
        self.assertFalse(self.state.exists())
        self.state.write_text(json.dumps(self.schedule))
        self.assertIn("활성화 여부를 확인할 수 없음", self.status(1005))
        self.assertFalse(self.log.exists())
        self.log.write_text('{"event":"armed","run_id":"prior"}\n{"event":"on","ts":1001}\n')
        self.assertIn("활성화 여부를 확인할 수 없음", self.status(1005))
        del self.schedule["run_id"]
        self.state.write_text(json.dumps(self.schedule))
        text = self.status(1005)
        self.assertIn("예약 구간 진행 중", text)
        self.assertNotIn("최초 활성화", text)
