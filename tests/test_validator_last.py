"""The validator runs last, after every applicable fold CI check is green."""
from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import gate_plan as gp  # noqa: E402
import validator_preflight as vpre  # noqa: E402
import workflow_common as wc  # noqa: E402

CORE = ROOT / ".github" / "workflows" / "ci-core.yml"
REUSABLE = (
    "pytest", "pytest_py311", "pytest_py313", "pytest_windows",
    "codeql_python", "codeql_actions", "pack",
)
UPSTREAM = (
    "select", "hygiene", "hidden_code", "reuse", *REUSABLE,
    "actionlint", "protocol_conformance",
)


def workflow_jobs() -> dict[str, dict[str, Any]]:
    text = CORE.read_text(encoding="utf-8")
    body = text.split("\njobs:\n", 1)[1]
    jobs: dict[str, dict[str, Any]] = {}
    matches = list(re.finditer(r"^  ([A-Za-z0-9_-]+):\s*$", body, re.M))
    for i, match in enumerate(matches):
        block = body[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(body)]
        header = block.split("\n    steps:", 1)[0]
        job: dict[str, Any] = {"needs": [], "if": ""}
        lines = header.splitlines()
        for n, line in enumerate(lines):
            m = re.match(r"^    (needs|if):\s*(.*)$", line)
            if not m:
                continue
            key, value = m.groups()
            follow = []
            for extra in lines[n + 1:]:
                if extra.startswith("      "):
                    follow.append(extra.strip())
                elif extra.strip():
                    break
            if key == "needs":
                if value.startswith("["):
                    job[key] = [x.strip() for x in value.strip("[]").split(",") if x.strip()]
                elif value:
                    job[key] = [value]
                else:
                    job[key] = [x[2:].strip() for x in follow if x.startswith("- ")]
            else:
                job[key] = " ".join(follow) if value in (">-", ">", "|", "|-") else value
        jobs[match.group(1)] = job
    return jobs


class Node:
    def __init__(self, data: dict[str, Any]):
        self._data = data

    def __getattr__(self, name: str) -> Any:
        return wrap(self._data.get(name))


def wrap(value: Any) -> Any:
    return Node(value) if isinstance(value, dict) else value


def github_equal(left: Any, right: Any) -> bool:
    # GitHub converts values of different types to numbers. Missing map
    # entries are null, and both null and the empty string become zero.
    if left is None or right is None:
        other = right if left is None else left
        if other is None or other == "":
            return True
        return False
    return left == right


def evaluate(expression: str, needs: dict[str, Any], cancelled: bool = False) -> bool:
    tokens = re.findall(
        r"'(?:[^']*)'|\s+|&&|\|\||!=|==|[!(),.]|[A-Za-z_][A-Za-z0-9_]*|.",
        expression,
    )
    def eq(a: Any, b: Any) -> bool:
        return github_equal(a, b)

    # Route comparisons through GitHub-compatible equality.
    code = "".join(
        " and " if t == "&&" else " or " if t == "||" else " not " if t == "!" else
        " None " if t == "null" else t
        for t in tokens
    )
    class Compare(ast.NodeTransformer):
        def visit_Compare(self, node: ast.Compare) -> ast.AST:
            node = self.generic_visit(node)
            assert isinstance(node, ast.Compare) and len(node.ops) == 1
            call = ast.Call(
                func=ast.Name(id="eq", ctx=ast.Load()),
                args=[node.left, node.comparators[0]],
                keywords=[],
            )
            if isinstance(node.ops[0], ast.NotEq):
                return ast.copy_location(ast.UnaryOp(op=ast.Not(), operand=call), node)
            assert isinstance(node.ops[0], ast.Eq)
            return ast.copy_location(call, node)

    tree = ast.fix_missing_locations(Compare().visit(ast.parse(code.strip(), mode="eval")))
    env = {
        "__builtins__": {},
        "needs": Node(needs),
        "fromJSON": lambda s: wrap(json.loads(s)),
        "contains": lambda haystack, needle: needle in (haystack._data if isinstance(haystack, Node) else haystack),
        "always": lambda: True,
        "cancelled": lambda: cancelled,
        "eq": eq,
    }
    return bool(eval(compile(tree, str(CORE), "eval"), env))


class ValidatorWorkflowOrder(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = workflow_jobs()
        self.validator = self.jobs["validator"]

    def scenario(
        self,
        changes: dict[str, str] | None = None,
        unplanned: tuple[str, ...] = (),
        reused: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        plan = [j for j in UPSTREAM if j not in unplanned and j != "protocol_conformance"]
        plan.append("validator")
        needs: dict[str, Any] = {j: {"result": "success", "outputs": {}} for j in UPSTREAM}
        for j in (*unplanned, *reused):
            needs[j]["result"] = "skipped"
        needs["select"]["outputs"]["plan"] = json.dumps(plan)
        needs["reuse"]["outputs"]["passed"] = json.dumps(
            {j: (f"https://example.invalid/jobs/{j}" if j in reused else "") for j in REUSABLE}
        )
        for j, result in (changes or {}).items():
            needs[j]["result"] = result
        return needs

    def runs(self, needs: dict[str, Any], cancelled: bool = False) -> bool:
        expression = self.validator["if"]
        # Without a status function GitHub skips a job when any dependency
        # did not succeed.
        if "always()" not in expression and any(
            needs[j]["result"] != "success" for j in self.validator["needs"]
        ):
            return False
        return evaluate(expression, needs, cancelled)

    def test_validator_depends_on_every_other_core_job(self) -> None:
        self.assertEqual(set(self.validator["needs"]), set(self.jobs) - {"validator", "core_gate"})
        self.assertEqual(set(self.validator["needs"]), set(UPSTREAM))
        self.assertEqual(set(self.jobs["core_gate"]["needs"]), set(self.jobs) - {"core_gate"})
        self.assertEqual(self.jobs["core_gate"]["if"], "always()")
        for name, job in self.jobs.items():
            if name != "core_gate":
                self.assertNotIn("validator", job["needs"], name)

    def test_green_core_runs_validator(self) -> None:
        self.assertTrue(self.runs(self.scenario()))

    def test_failed_cancelled_or_unfinished_upstream_job_skips_validator(self) -> None:
        for job in UPSTREAM:
            for result in ("failure", "cancelled", "", "in_progress"):
                with self.subTest(job=job, result=result):
                    self.assertFalse(self.runs(self.scenario({job: result})))

    def test_unplanned_skips_and_reused_passes_run_validator(self) -> None:
        unplanned = ("reuse", "pytest_py311", "pytest_py313", "pytest_windows", "actionlint")
        needs = self.scenario(unplanned=unplanned)
        needs["reuse"]["outputs"] = {}
        self.assertTrue(self.runs(needs))
        self.assertTrue(self.runs(self.scenario(reused=REUSABLE)))

    def test_unexpected_planned_skip_skips_validator(self) -> None:
        for job in UPSTREAM[1:]:
            with self.subTest(job=job):
                self.assertFalse(self.runs(self.scenario({job: "skipped"})))

    def test_reuse_requires_successful_reuse_job(self) -> None:
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                needs = self.scenario({"reuse": result}, reused=("pytest_windows",))
                self.assertFalse(self.runs(needs))

    def test_missing_reuse_evidence_skips_validator(self) -> None:
        needs = self.scenario(reused=("pytest",))
        needs["reuse"]["outputs"]["passed"] = "{}"
        self.assertFalse(self.runs(needs))

    def test_unplanned_validator_or_cancelled_workflow_does_not_run(self) -> None:
        needs = self.scenario()
        self.assertFalse(self.runs(needs, cancelled=True))
        plan = json.loads(needs["select"]["outputs"]["plan"])
        needs["select"]["outputs"]["plan"] = json.dumps([j for j in plan if j != "validator"])
        self.assertFalse(self.runs(needs))
        needs["select"]["outputs"] = {}
        self.assertFalse(self.runs(needs))

    def test_core_gate_still_rejects_failed_or_missing_validator(self) -> None:
        planned = [j for j in UPSTREAM if j != "protocol_conformance"] + ["validator"]
        needs = self.scenario()
        needs["validator"] = {"result": "success"}
        self.assertEqual(gp.judge(needs, planned + ["protocol_conformance"]), [])
        for result in ("failure", "cancelled", "skipped"):
            with self.subTest(result=result):
                needs["validator"] = {"result": result}
                self.assertTrue(gp.judge(needs, planned + ["protocol_conformance"]))


REPO = "si4ai/example"
SHA = "a" * 40


class FoldPreflight(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.logs = Path(self.tmp.name)
        self.target = {
            "sha": SHA, "head_ref": "release/1.0.0", "base_ref": "main",
        }
        self.runs = [
            self.workflow(10, "ci"),
            self.workflow(11, "pr_text"),
        ]
        self.jobs: dict[int, list[dict[str, Any]]] = {
            10: [
                self.job("core / pytest"),
                self.job("core / pytest_py311"),
                self.job("core / pytest_py313"),
                self.job("core / pytest_windows (3.10)"),
                self.job("core / pack"),
                self.job("ci_gate"),
            ],
            11: [self.job("pr_text / event")],
        }
        self.statuses: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []

    @staticmethod
    def job(name: str, conclusion: str | None = "success", status: str = "completed") -> dict[str, Any]:
        return {"name": name, "status": status, "conclusion": conclusion}

    @staticmethod
    def workflow(run_id: int, name: str, **fields: Any) -> dict[str, Any]:
        data = {
            "id": run_id,
            "workflow_id": 1 if name == "ci" else 2,
            "name": name,
            "path": f".github/workflows/{name}.yml",
            "event": "pull_request",
            "head_sha": SHA,
            "head_branch": "release/1.0.0",
            "pull_requests": [{"number": 12}],
            "status": "completed",
            "conclusion": "success",
        }
        data.update(fields)
        return data

    def runner(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        endpoint = argv[-1]
        if endpoint == f"repos/{REPO}/pulls/12":
            data: Any = {
                "head": {"sha": SHA, "ref": "release/1.0.0"},
                "base": {"ref": "main"},
                "title": "fold",
                "state": "open",
            }
        elif "/actions/runs?" in endpoint:
            data = {"workflow_runs": self.runs}
        elif "/actions/runs/" in endpoint:
            run_id = int(endpoint.split("/actions/runs/", 1)[1].split("/", 1)[0])
            data = {"jobs": self.jobs.get(run_id, [])}
        elif "/statuses" in endpoint:
            data = self.statuses
        elif "/check-runs" in endpoint:
            data = {"check_runs": self.checks}
        else:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, json.dumps(data), "")

    def check(self) -> None:
        vpre.require_fold_ci(
            REPO, 12, self.target, self.statuses, self.checks, self.logs, runner=self.runner
        )

    def refused(self, code: int = 2, text: str = "") -> None:
        with self.assertRaises(wc.WorkflowError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.exit_code, code, str(ctx.exception))
        if text:
            self.assertIn(text, str(ctx.exception))

    def test_green_fold_ci_allows_review(self) -> None:
        self.jobs[10][1] = self.job("core / pytest_py311", "skipped")
        self.check()

    def test_each_failed_job_refuses_review(self) -> None:
        for index in range(len(self.jobs[10])):
            original = self.jobs[10][index]
            for conclusion in ("failure", "cancelled", "timed_out"):
                with self.subTest(job=original["name"], conclusion=conclusion):
                    self.jobs[10][index] = dict(original, conclusion=conclusion)
                    self.runs[0]["conclusion"] = "failure"
                    self.refused(text=original["name"])
                    self.jobs[10][index] = original
                    self.runs[0]["conclusion"] = "success"

    def test_pending_or_missing_ci_refuses_review(self) -> None:
        self.runs[0].update(status="in_progress", conclusion=None)
        self.refused(3, "pending")
        self.runs = [self.workflow(11, "pr_text")]
        self.refused(3, "no pull request workflow run")

    def test_other_workflow_failure_refuses_review(self) -> None:
        self.runs[1]["conclusion"] = "failure"
        self.jobs[11] = [self.job("pr_text / event", "failure")]
        self.refused(text="pr_text")

    def test_missing_or_skipped_caller_gate_refuses_review(self) -> None:
        self.jobs[10][-1] = self.job("ci_gate", "skipped")
        self.refused(text="ci_gate")
        self.jobs[10].pop()
        self.refused(text="ci_gate")

    def test_earlier_green_runs_do_not_replace_fold_ci(self) -> None:
        self.runs[0]["conclusion"] = "failure"
        self.runs.append(self.workflow(20, "ci", event="merge_group"))
        self.runs.append(self.workflow(21, "ci", event="push"))
        self.runs.append(self.workflow(22, "ci", pull_requests=[{"number": 99}]))
        self.refused(text="ci: failure")

    def test_latest_run_decides(self) -> None:
        self.runs[0]["conclusion"] = "failure"
        self.runs.append(self.workflow(30, "ci"))
        self.jobs[30] = list(self.jobs[10])
        self.check()
        self.runs.append(self.workflow(31, "ci", status="queued", conclusion=None))
        self.refused(3)

    def test_external_checks_and_statuses(self) -> None:
        self.checks = [dict(self.job("external", "failure"), id=1, app={"slug": "external-app"})]
        self.refused(text="external")
        self.checks[0]["conclusion"] = "success"
        self.statuses = [{"context": "license", "state": "pending"}]
        self.refused(3, "license")
        self.statuses = [
            {"context": "license", "state": "success"},
            {"context": "validator", "state": "failure"},
        ]
        self.check()

    def test_preflight_stops_before_starting_review(self) -> None:
        from unittest import mock

        self.runs[0]["conclusion"] = "failure"
        self.jobs[10][3] = self.job("core / pytest_windows (3.10)", "failure")
        inflight = self.logs / "inflight.txt"
        args = vpre.build_parser().parse_args([
            "--repo", REPO, "--pr", "12", "--base", "release/other",
            "--workdir", str(self.logs / "work"), "--inflight", str(inflight),
        ])
        with mock.patch.object(vpre.vg, "check_not_self", return_value={"acting_role": "validator"}), \
                mock.patch.object(wc, "ensure_clean_checkout") as checkout:
            with self.assertRaises(wc.WorkflowError) as ctx:
                vpre.run_preflight(args, runner=self.runner, which_fn=lambda _: None)
        self.assertIn("core / pytest_windows", str(ctx.exception))
        self.assertFalse(inflight.exists())
        checkout.assert_not_called()


if __name__ == "__main__":
    unittest.main()
