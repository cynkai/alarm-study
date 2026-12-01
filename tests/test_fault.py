import base64
import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Final


SCENARIO: Final = '{"at":"now","duration_s":60,"parts":[{"type":"error","path":"/sample","rate":0.1}]}'


class FaultEncodeTests(unittest.TestCase):
    def encode_command(self, project_name: str | None) -> list[str]:
        environment = os.environ.copy()
        environment.pop("COMPOSE_PROJECT_NAME", None)
        if project_name is not None:
            environment["COMPOSE_PROJECT_NAME"] = project_name

        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve().parents[1] / "fault" / "fault.py"), "encode"],
            input=SCENARIO,
            text=True,
            capture_output=True,
            env=environment,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return shlex.split(completed.stdout.splitlines()[-1])

    def test_encode_preserves_explicit_compose_project(self) -> None:
        project_name = "alarm-study-test"

        command = self.encode_command(project_name)

        self.assertEqual(command[:-1], [
            "docker", "compose", "-p", project_name, "run", "--rm", "fault", "start",
        ])
        self.assertEqual(json.loads(base64.urlsafe_b64decode(command[-1])), json.loads(SCENARIO))

    def test_encode_without_project_keeps_default_compose_command(self) -> None:
        command = self.encode_command(None)

        self.assertEqual(command[:-1], ["docker", "compose", "run", "--rm", "fault", "start"])
        self.assertEqual(json.loads(base64.urlsafe_b64decode(command[-1])), json.loads(SCENARIO))
