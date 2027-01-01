"""Regression checks for the authentication supplied to shared validator jobs."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import check_validator_pass as cvp  # noqa: E402


class ValidatorTokenTests(unittest.TestCase):
    def invoke(self, workflow: str, event_name: str, statuses: list[dict]):
        data = yaml.safe_load((ROOT / ".github" / "workflows" / workflow).read_text())
        steps = [
            (job, step)
            for job in data["jobs"].values()
            for step in job.get("steps", [])
            if "tools/check_validator_pass.py" in step.get("run", "")
        ]
        self.assertEqual(len(steps), 1)
        job, step = steps[0]
        env = {**(data.get("env") or {}), **(job.get("env") or {}), **(step.get("env") or {})}
        head = "a" * 40
        if event_name == "pull_request":
            event = {"pull_request": {"number": 5, "head": {"sha": head}}}
        else:
            event = {"merge_group": {
                "head_ref": "refs/heads/gh-readonly-queue/main/pr-5-" + "c" * 40,
                "base_sha": "b" * 40,
                "base_ref": "refs/heads/main",
                "head_sha": "c" * 40,
            }}
        requests = []

        def urlopen(req, timeout=30):
            self.assertEqual(req.get_header("Authorization"), "Bearer test-token")
            requests.append(req.full_url)
            if "/pulls/5" in req.full_url:
                body = {"head": {"sha": head}, "base": {"ref": "main"}}
            elif "/compare/" in req.full_url:
                body = {"commits": []}
            else:
                body = statuses
            return io.BytesIO(json.dumps(body).encode())

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "event.json"
            path.write_text(json.dumps(event))
            resolved = {
                key: ("test-token" if str(value).replace(" ", "") == "${{github.token}}" else str(value))
                for key, value in env.items()
            }
            resolved.update({
                "GITHUB_EVENT_PATH": str(path),
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_REPOSITORY": "si4ai/example",
            })
            with mock.patch.dict(os.environ, resolved, clear=True), \
                    mock.patch.object(cvp.urllib.request, "urlopen", side_effect=urlopen), \
                    mock.patch("sys.stdout", new=io.StringIO()):
                rc = cvp.main()
        self.assertTrue(requests)
        return rc

    def test_pull_request_uses_authenticated_request(self):
        for workflow in ("ci-core.yml", "validator.yml"):
            with self.subTest(workflow=workflow):
                self.assertEqual(self.invoke(workflow, "pull_request", []), 0)

    def test_merge_group_still_requires_validator_pass(self):
        passed = [{
            "id": 1,
            "context": "validator",
            "state": "success",
            "creator": {"login": cvp.VALIDATOR_LOGIN, "type": cvp.VALIDATOR_TYPE},
        }]
        for workflow in ("ci-core.yml", "validator.yml"):
            with self.subTest(workflow=workflow):
                self.assertEqual(self.invoke(workflow, "merge_group", []), 1)
                self.assertEqual(self.invoke(workflow, "merge_group", passed), 0)


if __name__ == "__main__":
    unittest.main()
