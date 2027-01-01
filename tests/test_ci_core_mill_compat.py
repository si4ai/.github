"""unit tests for central ci-core.yml / gate_plan / check_drift / check_pack
compatibility fixes for repos with Python >= 3.11, custom service-backed test suites,
and repo-declared ci/hygiene.toml allowlists.
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(TOOLS))

import check_drift as cd  # noqa: E402
import check_pack as cp  # noqa: E402
import common_allow  # noqa: E402
import gate_plan as gp  # noqa: E402

PIN = "a" * 40


def _write_repo(tmp: Path, *, run_pytest_false: bool, with_custom_test: bool) -> None:
    wf = tmp / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    (tmp / "ci").mkdir(parents=True, exist_ok=True)
    (tmp / ".github" / "si4ai-pin").write_text(PIN + "\n", encoding="utf-8")

    with_block = "      run_pytest: false\n      run_windows: false\n" if run_pytest_false else ""
    custom_job = (
        "  pytest_sql_run:\n"
        "    needs: [core]\n"
        "    runs-on: ubuntu-24.04\n"
        "    steps:\n"
        "      - run: pytest\n"
        if with_custom_test
        else ""
    )
    gate_needs = "[core, pytest_sql_run]" if with_custom_test else "[core]"
    (wf / "ci.yml").write_text(
        "name: ci\n"
        "on:\n"
        "  pull_request:\n"
        "    types: [opened, synchronize, reopened]\n"
        "jobs:\n"
        "  core:\n"
        f"    uses: si4ai/.github/.github/workflows/ci-core.yml@{PIN}\n"
        "    with:\n"
        "      dist_name: demo\n"
        '      python_version: "3.12"\n'
        + with_block
        + custom_job
        + "  ci_gate:\n"
        f"    needs: {gate_needs}\n"
        "    runs-on: ubuntu-24.04\n"
        "    steps:\n"
        "      - run: echo ok\n",
        encoding="utf-8",
    )
    (wf / "pr_text.yml").write_text(
        "name: pr-text\n"
        "on:\n"
        "  pull_request:\n"
        "    types: [opened, edited, synchronize, reopened]\n"
        "  merge_group:\n"
        "jobs:\n"
        "  pr_text:\n"
        f"    uses: si4ai/.github/.github/workflows/pr_text.yml@{PIN}\n",
        encoding="utf-8",
    )
    (wf / "pytest-os.yml").write_text(
        "name: pytest-os\n"
        "on:\n"
        "  schedule:\n"
        "    - cron: '20 11 * * *'\n"
        "  workflow_dispatch:\n"
        "jobs:\n"
        "  os:\n"
        f"    uses: si4ai/.github/.github/workflows/pytest_os.yml@{PIN}\n"
        "    with:\n"
        "      daily_os_check: true\n"
        "      force_full: true\n"
        "      defer_unavailable: true\n"
        "      run_macos: true\n"
        "      run_linux_arm64: true\n",
        encoding="utf-8",
    )
    always_extra = ', "pytest_sql_run"' if with_custom_test else ""
    (tmp / "ci" / "gate.toml").write_text(
        f'always = ["reuse", "hygiene", "hidden_code", "actionlint"{always_extra}]\n'
        'flagged = ["pytest", "pytest_py311", "pytest_py313", "pack"]\n'
        'into_main = ["pytest_windows"]\n',
        encoding="utf-8",
    )


class TestCiCorePythonVersionConfig(unittest.TestCase):
    def test_ci_core_exposes_configurable_python_version_and_wires_jobs(self) -> None:
        text = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("python_version:", text)
        self.assertIn('default: "3.10"', text)
        self.assertNotIn('python-version: "3.10"', text)
        # reuse, pytest, codeql_python, codeql_actions, pack all use inputs.python_version
        self.assertGreaterEqual(
            text.count("python-version: $" + "{{ inputs.python_version }}"),
            5,
        )
        # reuse dynamically builds REUSE_JOB_PYTHON_VERSIONS from PYTHON_VERSION
        self.assertIn("PYTHON_VERSION: $" + "{{ inputs.python_version }}", text)
        self.assertIn("REUSE_JOB_PYTHON_VERSIONS=", text)


class TestCustomTestSuiteOptOut(unittest.TestCase):
    def test_ci_core_exposes_run_pytest_and_guards_linux_pytest_jobs(self) -> None:
        text = (ROOT / ".github" / "workflows" / "ci-core.yml").read_text(encoding="utf-8")
        self.assertIn("run_pytest:", text)
        self.assertIn("RUN_PYTEST: $" + "{{ inputs.run_pytest }}", text)
        self.assertIn("RUN_WINDOWS: $" + "{{ inputs.run_windows }}", text)
        for job in ("pytest", "pytest_py311", "pytest_py313"):
            idx = text.index(f"\n  {job}:\n")
            block = text[idx:idx + 350]
            self.assertIn("inputs.run_pytest &&", block, job)

    def test_gate_plan_drops_opted_out_pytest_jobs_and_keeps_by_default(self) -> None:
        cfg = {
            "always": ["hygiene", "hidden_code", "actionlint"],
            "flagged": ["pytest", "pytest_py311", "pytest_py313", "pack"],
            "into_main": ["pytest_windows"],
        }
        flags = {"pytest": "true", "pack": "true", "python_matrix": "true"}
        base_env = {"EVENT_NAME": "pull_request", "PR_BASE_REF": "main", "PR_HEAD_REF": "release/1.0"}

        # Default (unset): all pytest jobs planned
        default_plan = gp.plan(flags, base_env, cfg, core_matrix=True)
        for j in ("pytest", "pytest_py311", "pytest_py313", "pytest_windows", "pack"):
            self.assertIn(j, default_plan)

        # opted out of linux pytest + Windows pytest: dropped cleanly, pack/hygiene kept
        opt_out_env = dict(base_env, RUN_PYTEST="false", RUN_WINDOWS="false")
        opt_out_plan = gp.plan(flags, opt_out_env, cfg, core_matrix=True)
        for j in ("pytest", "pytest_py311", "pytest_py313", "pytest_windows"):
            self.assertNotIn(j, opt_out_plan)
        for j in ("hygiene", "hidden_code", "actionlint", "pack"):
            self.assertIn(j, opt_out_plan)

    def test_check_drift_requires_custom_test_job_when_run_pytest_false(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_repo(tmp, run_pytest_false=True, with_custom_test=True)
            rep_ok = cd.check(tmp)
            self.assertTrue(rep_ok["ok"], rep_ok["findings"])

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _write_repo(tmp, run_pytest_false=True, with_custom_test=False)
            rep_bad = cd.check(tmp)
            self.assertFalse(rep_bad["ok"])
            self.assertTrue(
                any("run_pytest: false" in f for f in rep_bad["findings"]),
                rep_bad["findings"],
            )


class TestNeutralWordsAndHygieneTomlInPack(unittest.TestCase):
    def test_neutral_words_allowed_in_common_allow_and_pack(self) -> None:
        for word in ("link", "nothing", "popen", "ruleset"):
            self.assertIn(word, common_allow.ANYWHERE)
            self.assertIn(word, common_allow.TECHNICAL)
        for msg in (
            "fix: close Popen handles cleanly",
            "docs: explain Nothing left in queue",
            "ci: sync Ruleset branch protection",
            "docs: add Link to issue tracker",
        ):
            with self.subTest(msg):
                self.assertFalse(cp.text_has_personal_name_token(msg))

    def test_check_pack_respects_repo_ci_hygiene_toml_words(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "ci").mkdir(parents=True)
            (root / "tools").mkdir(parents=True)
            (root / "tools" / "custom_words.txt").write_text("zephyrtoken\n", encoding="utf-8")
            (root / "ci" / "hygiene.toml").write_text(
                'words_file = "tools/custom_words.txt"\n'
                'words = ["quasarword"]\n',
                encoding="utf-8",
            )
            allow = cp.repo_allow_words(root)
            self.assertIn("zephyrtoken", allow)
            self.assertIn("quasarword", allow)
            tok_a = "zephyrtoken".capitalize()
            tok_b = "quasarword".capitalize()
            tok_c = "unlistedname".capitalize()
            # without repo allow, mid-line unknown title-case token is flagged
            self.assertTrue(cp.text_has_personal_name_token(f"fix: handle {tok_a} cleanly"))
            self.assertTrue(cp.text_has_personal_name_token(f"fix: handle {tok_b} cleanly"))
            # with repo allow from ci/hygiene.toml, both pass
            self.assertFalse(cp.text_has_personal_name_token(f"fix: handle {tok_a} cleanly", allow=allow))
            self.assertFalse(cp.text_has_personal_name_token(f"fix: handle {tok_b} cleanly", allow=allow))
            # unlisted title-case token still fails closed
            self.assertTrue(cp.text_has_personal_name_token(f"fix: ask {tok_c} later", allow=allow))


if __name__ == "__main__":
    unittest.main()
