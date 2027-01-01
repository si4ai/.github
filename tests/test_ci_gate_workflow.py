"""ci.yml: one workflow, one needs-based ci_gate (card 1485)."""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import gate_plan as gp  # noqa: E402

WF = ROOT / ".github" / "workflows"
CFG = gp.load_config(ROOT)
PR = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "release/0.2.3", "PR_HEAD_REF": "card/x"}


def _jobs() -> dict[str, str]:
    jobs: dict[str, list[str]] = {}
    name = None
    for line in (WF / "ci.yml").read_text(encoding="utf-8").splitlines():
        m = re.match(r"^  ([a-z_]+):$", line)
        if m and name is not None or (m and "jobs" in jobs):
            name = m.group(1)
            jobs[name] = [line]
        elif line == "jobs:":
            name = ""
            jobs["jobs"] = []
        elif name:
            jobs[name].append(line)
    jobs.pop("jobs", None)
    return {k: "\n".join(v) for k, v in jobs.items()}


def _needs(jobs: list[str], planned: list[str], override: dict | None = None) -> dict:
    out = {j: {"result": "success" if j == "select" or j in planned else "skipped"} for j in jobs}
    out.update(override or {})
    return out


class GateWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = _jobs()
        text = self.jobs["ci_gate"]
        block = text.split("needs:\n", 1)[1].split("    if:", 1)[0]
        self.needs = re.findall(r"^      - ([a-z_]+)$", block, re.M)

    def test_ci_gate_needs_every_job_and_always_runs(self) -> None:
        self.assertEqual(set(self.needs), set(self.jobs) - {"ci_gate"})
        self.assertIn("    if: always()\n", self.jobs["ci_gate"])
        self.assertIn("python3 tools/gate_plan.py judge", self.jobs["ci_gate"])
        self.assertIn("NEEDS: ${{ toJSON(needs) }}", self.jobs["ci_gate"])

    def test_every_job_the_config_names_is_a_job(self) -> None:
        named = set(CFG.get("always", ())) | set(CFG.get("flagged", ())) | set(CFG.get("into_main", ()))
        for jobs in (CFG.get("event_jobs") or {}).values():
            named |= set(jobs)
        self.assertLessEqual(named, set(self.jobs))

    def test_called_workflow_jobs_run_only_when_planned(self) -> None:
        for name in ("hidden_code", "codeql", "validator"):
            self.assertIn(f"if: contains(fromJSON(needs.select.outputs.plan || '[]'), '{name}')", self.jobs[name])
            self.assertIn("needs: select", self.jobs[name])

    def test_pull_request_edits_run_only_separate_text_check(self) -> None:
        text = (WF / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("types: [opened, synchronize, reopened]", text)
        separate = (WF / "pr_text_pr.yml").read_text(encoding="utf-8")
        self.assertIn("types: [opened, synchronize, reopened, edited, ready_for_review]", separate)

    def test_plans(self) -> None:
        card = gp.plan({}, PR, CFG)
        self.assertEqual(card, ["codeql", "core_fixture", "hidden_code", "hygiene", "role_trailer"])
        main = gp.plan({"fixtures": "true"}, dict(PR, PR_BASE_REF="main"), CFG)
        for job in ("fixtures", "fixtures_windows"):
            self.assertIn(job, main)
        # si4ai/.github merges into main on green CI, with no Validator Pass.
        self.assertNotIn("validator", main)
        queue = gp.plan({}, {"EVENT_NAME": "merge_group", "MQ_BASE_REF": "refs/heads/main"}, CFG)
        self.assertEqual(queue, ["codeql", "core_fixture", "fixtures_windows", "hidden_code", "hygiene", "role_trailer"])
        push = gp.plan({}, {"EVENT_NAME": "push"}, CFG)
        self.assertEqual(push, ["codeql", "core_fixture", "hidden_code", "hygiene", "role_trailer"])

    def test_green_only_when_results_match_the_plan(self) -> None:
        planned = gp.plan({"fixtures": "true"}, PR, CFG)
        self.assertEqual(gp.judge(_needs(self.needs + ["select"], planned), planned), [])
        for result in ("failure", "cancelled", "skipped"):
            bad = _needs(self.needs + ["select"], planned, {"fixtures": {"result": result}})
            self.assertTrue(gp.judge(bad, planned), result)
        extra = _needs(self.needs + ["select"], planned, {"fixtures_windows": {"result": "success"}})
        self.assertTrue(gp.judge(extra, planned))

    def test_a_crashed_select_is_red_not_green_with_skips(self) -> None:
        needs = _needs(self.needs + ["select"], [])
        needs["select"] = {"result": "failure"}
        self.assertTrue(gp.judge(needs, None))

    def test_the_old_signal_workflows_are_gone(self) -> None:
        for name in ("hidden_code_self.yml", "validator_self.yml"):
            self.assertFalse((WF / name).exists(), name)
        for name in ("pr_text_self.yml", "codeql_self.yml"):
            on = (WF / name).read_text(encoding="utf-8").split("\non:\n", 1)[1].split("\n\n", 1)[0]
            self.assertNotIn("pull_request", on, name)
            self.assertNotIn("merge_group", on, name)


if __name__ == "__main__":
    unittest.main()
