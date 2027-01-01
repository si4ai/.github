"""permanent contract tests for the shared CI stack inherited by every product repo."""
from __future__ import annotations

import itertools
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import check_drift  # noqa: E402

SHA = "a" * 40


def template(name: str) -> str:
    text = (ROOT / "workflow-templates" / name).read_text(encoding="utf-8")
    return text.replace("<PINNED_SHA>", SHA)


def expand(text: str) -> str:
    return text.replace("EXPR{{", chr(36) + "{{")


class DailyOsCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wf = self.root / ".github" / "workflows"
        self.wf.mkdir(parents=True)
        (self.root / "ci").mkdir()
        (self.root / "ci" / "gate.toml").write_text('always = ["hygiene", "pytest"]\n', encoding="utf-8")
        for name in ("ci.yml", "pr_text.yml", "pytest-os.yml"):
            (self.wf / name).write_text(template(name), encoding="utf-8")

    def report(self) -> dict:
        return check_drift.check(self.root)

    def change(self, filename: str, old: str, new: str) -> None:
        path = self.wf / filename
        text = path.read_text(encoding="utf-8")
        old, new = expand(old), expand(new)
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def test_new_repo_templates_provide_the_full_shared_stack(self) -> None:
        report = self.report()
        self.assertTrue(report["ok"], report["findings"])
        self.assertEqual(report["pin"], SHA)
        ci = check_drift.parse_ci_workflow(template("ci.yml"))["jobs"]
        self.assertEqual(ci["core"]["uses"], f"si4ai/.github/.github/workflows/ci-core.yml@{SHA}")
        self.assertEqual(ci["ci_gate"]["needs"], ["core"])
        self.assertIn(f"pr_text.yml@{SHA}", template("pr_text.yml"))

        shared = (ROOT / ".github/workflows/pytest_os.yml").read_text(encoding="utf-8")
        jobs = check_drift._mapping(check_drift._mapping(shared.splitlines())["jobs"][1])
        for job, runner in (("pytest_macos", "macos-latest"), ("pytest_linux_arm64", "ubuntu-24.04-arm")):
            props = check_drift._mapping(jobs[job][1])
            self.assertEqual(props["runs-on"][0], runner)
            self.assertEqual(props["needs"][0], "select")

        for name in ("ci", "pr_text", "pytest-os"):
            props = json.loads((ROOT / "workflow-templates" / f"{name}.properties.json").read_text(encoding="utf-8"))
            self.assertTrue(props["name"])
            self.assertTrue(props["description"])
            self.assertIn("pyproject.toml$", props["filePatterns"])
        self.assertIn("workflow-templates/pr_text.yml", template("ci.yml"))
        self.assertIn("workflow-templates/pytest-os.yml", template("ci.yml"))

    def test_each_companion_workflow_is_required(self) -> None:
        for name in ("pr_text.yml", "pytest-os.yml"):
            with self.subTest(name=name):
                path = self.wf / name
                path.unlink()
                report = self.report()
                self.assertFalse(report["ok"])
                self.assertIn(name, "\n".join(report["findings"]))
                path.write_text(template(name), encoding="utf-8")

    def test_existing_macos_check_filename_can_host_migrated_daily_check(self) -> None:
        old = self.wf / "pytest-os.yml"
        new = self.wf / "macos-check.yml"
        old.rename(new)
        self.assertTrue(self.report()["ok"], self.report()["findings"])
        self.change("macos-check.yml", "run_linux_arm64: EXPR{{ github.event_name == 'schedule' || inputs.os == 'all' || inputs.os == 'linux_arm64' }}", "run_linux_arm64: false")
        report = self.report()
        self.assertFalse(report["ok"])
        self.assertIn("must run linux_arm64", "\n".join(report["findings"]))

    def test_daily_check_rejects_missing_platforms_and_blocking_triggers(self) -> None:
        cases = [
            (
                "run_macos: EXPR{{ github.event_name == 'schedule' || inputs.os == 'all' || inputs.os == 'macos' }}",
                "run_macos: false",
                "must run macos",
            ),
            (
                "run_linux_arm64: EXPR{{ github.event_name == 'schedule' || inputs.os == 'all' || inputs.os == 'linux_arm64' }}",
                "run_linux_arm64: false",
                "must run linux_arm64",
            ),
            ("  workflow_dispatch:\n", "  ignored_dispatch:\n", "must trigger only"),
            ("on:\n  schedule:", "on:\n  pull_request:\n  schedule:", "must trigger only"),
            ('- cron: "0 10 * * *"', '- cron: "0 18 * * *"', "daily off-peak"),
            ('- cron: "0 10 * * *"', '- cron: "0 10 * * 1"', "daily off-peak"),
            ("  pytest_os:\n", "  pytest_os:\n    if: false\n", "is conditional"),
            ("      daily_os_check: true", "      daily_os_check: true\n      preselected: true", "preselected"),
            ("default: all", "default: macos", "must default to all"),
        ]
        path = self.wf / "pytest-os.yml"
        original = path.read_text(encoding="utf-8")
        for old, new, expected in cases:
            with self.subTest(expected=expected, new=new):
                path.write_text(original, encoding="utf-8")
                self.change("pytest-os.yml", old, new)
                report = self.report()
                self.assertFalse(report["ok"])
                self.assertIn(expected, "\n".join(report["findings"]))

    def test_ci_cannot_run_shared_os_or_arm64_jobs(self) -> None:
        path = self.wf / "ci.yml"
        original = path.read_text(encoding="utf-8")
        for job, expected in (
            (f"  daily:\n    uses: si4ai/.github/.github/workflows/pytest_os.yml@{SHA}\n", "calls pytest_os.yml"),
            ("  architecture:\n    runs-on: ubuntu-24.04-arm\n", "blocking Linux ARM64"),
            (f"  text:\n    uses: si4ai/.github/.github/workflows/pr_text.yml@{SHA}\n", "calls pr_text.yml"),
        ):
            with self.subTest(expected=expected):
                path.write_text(original.replace("\njobs:\n", "\njobs:\n" + job, 1), encoding="utf-8")
                report = self.report()
                self.assertFalse(report["ok"])
                self.assertIn(expected, "\n".join(report["findings"]))

    def test_pr_text_must_remain_a_shared_edited_event_check(self) -> None:
        self.change("pr_text.yml", "[opened, synchronize, reopened, edited, ready_for_review]", "[opened, synchronize, reopened]")
        self.assertIn("pr_text.yml must listen", "\n".join(self.report()["findings"]))
        self.change("pr_text.yml", f"si4ai/.github/.github/workflows/pr_text.yml@{SHA}", "./.github/workflows/other.yml")
        self.assertIn("must be a separate caller", "\n".join(self.report()["findings"]))

    def test_same_indent_yaml_lists_are_supported(self) -> None:
        self.change("pytest-os.yml", '    - cron: "0 10 * * *"', '  - cron: "20 11 * * *"')
        self.change("pr_text.yml", "    types: [opened, synchronize, reopened, edited, ready_for_review]",
                    "    types:\n    - opened\n    - synchronize\n    - reopened\n    - edited")
        self.assertTrue(self.report()["ok"], self.report()["findings"])


def evaluate(expression: str, values: dict[str, object]) -> bool:
    """evaluate the boolean GitHub expressions used by the OS job conditions."""
    expression = expression.strip()
    if expression.startswith(chr(36) + "{{"):
        expression = expression[3:-2].strip()
    context = dict(values)
    context.update({"always()": True})

    pattern = re.compile(
        r"""'(?:[^']*)'|always\(\)|cancelled\(\)|[A-Za-z_][A-Za-z0-9_.]*|&&|\|\||!=|==|!|[()]|\s+"""
    )
    out: list[str] = []
    for token in pattern.findall(expression):
        if token.isspace():
            out.append(token)
        elif token.startswith("'") or token in ("!=", "==", "(", ")"):
            out.append(token)
        elif token == "&&":
            out.append(" and ")
        elif token == "||":
            out.append(" or ")
        elif token == "!":
            out.append(" not ")
        elif token in context:
            out.append(repr(context[token]))
        else:
            raise AssertionError(f"unknown expression token: {token}")
    return bool(eval("".join(out), {"__builtins__": {}}, {}))


class SharedDailyOsConditionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        text = (ROOT / ".github/workflows/pytest_os.yml").read_text(encoding="utf-8")
        cls.top = check_drift._mapping(text.splitlines())
        cls.jobs = check_drift._mapping(cls.top["jobs"][1])

    def condition(self, target: str) -> str:
        props = check_drift._mapping(self.jobs[f"pytest_{target}"][1])
        value, lines = props["if"]
        self.assertEqual(value, ">-")
        return " ".join(line.strip() for line in lines)

    def context(self, target: str, **changes: object) -> dict[str, object]:
        values: dict[str, object] = {
            "cancelled()": False,
            "github.event_name": "schedule",
            "inputs.daily_os_check": True,
            "inputs.preselected": False,
            f"inputs.run_{target}": True,
            f"inputs.pre_run_{target}": "",
            "needs.select.result": "success",
            f"needs.select.outputs.run_{target}": "true",
        }
        values.update(changes)
        return values

    def test_scheduled_daily_mode_forces_both_platforms(self) -> None:
        daily = check_drift._mapping(
            check_drift._mapping(
                check_drift._mapping(template("pytest-os.yml").splitlines())["jobs"][1]
            )["pytest_os"][1]
        )
        self.assertEqual(check_drift._mapping(daily["with"][1])["daily_os_check"][0], "true")

        select_text = "\n".join(self.jobs["select"][1])
        for target in ("macos", "linux_arm64"):
            match = re.search(rf"^\s+RUN_{target.upper()}: (.*)$", select_text, re.MULTILINE)
            self.assertIsNotNone(match)
            assert match is not None
            for requested, daily_mode, event in itertools.product(
                (False, True), (False, True), ("schedule", "workflow_dispatch")
            ):
                values = self.context(target, **{
                    f"inputs.run_{target}": requested,
                    "inputs.daily_os_check": daily_mode,
                    "github.event_name": event,
                })
                expected = requested or (daily_mode and event == "schedule")
                with self.subTest(target=target, requested=requested, daily=daily_mode, event=event):
                    self.assertEqual(evaluate(match.group(1), values), expected)
                    self.assertEqual(evaluate(self.condition(target), values), expected)

    def test_every_os_job_honors_disable_cancel_and_selection(self) -> None:
        for target, enabled, cancelled, preselected, selected, select_result in itertools.product(
            ("windows", "macos", "linux_arm64"),
            (False, True),
            (False, True),
            (False, True),
            (False, True),
            ("success", "failure"),
        ):
            flag = "true" if selected else "false"
            values = self.context(target, **{
                "inputs.daily_os_check": False,
                f"inputs.run_{target}": enabled,
                "cancelled()": cancelled,
                "inputs.preselected": preselected,
                f"inputs.pre_run_{target}": flag,
                f"needs.select.outputs.run_{target}": flag,
                "needs.select.result": select_result,
            })
            expected = enabled and not cancelled and (
                selected or (not preselected and select_result != "success")
            )
            with self.subTest(target=target, enabled=enabled, cancelled=cancelled,
                              preselected=preselected, selected=selected, select_result=select_result):
                self.assertEqual(evaluate(self.condition(target), values), expected)


if __name__ == "__main__":
    unittest.main()
