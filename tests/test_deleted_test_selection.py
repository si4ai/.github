"""gate_plan.py select drops deleted test files from the pytest targets."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "gate_plan.py"


class DeletedTestSelection(unittest.TestCase):
    def select(self, changed, mapped=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_kept.py").write_text("def test_ok(): pass" + chr(10), encoding="utf-8")
            if mapped:
                (root / "ci").mkdir()
                (root / "ci" / "test-select.toml").write_text(
                    '[path_map]' + chr(10) + '"ci/**" = ' + json.dumps(mapped) + chr(10), encoding="utf-8")
            env = {k: v for k, v in os.environ.items()
                   if k not in ("GITHUB_OUTPUT", "CHANGED_FILES")}
            env["GATE_SELECT_RCO"] = "0"
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), "--root", str(root), "select", *changed],
                cwd=root, env=env, capture_output=True, text=True, check=True)
            out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
            return out["pytest_mode"], json.loads(out["selected_tests"]), json.loads(out["mapped_tests"])

    def test_deleted_test_is_dropped_and_remaining_test_runs(self):
        mode, tests, _ = self.select(["tests/test_deleted.py", "tests/test_kept.py"])
        self.assertEqual((mode, tests), ("selected", ["tests/test_kept.py"]))

    def test_only_deleted_tests_falls_back_to_full_suite(self):
        mode, tests, _ = self.select(["tests/test_deleted.py"])
        self.assertEqual((mode, tests), ("full", []))

    def test_deleted_mapped_test_is_dropped_but_unknown_mapping_remains(self):
        _, tests, mapped = self.select(
            ["ci/removed.py", "tests/test_deleted.py"],
            ["tests/test_deleted.py", "tests/test_misspelled.py"])
        self.assertEqual(tests, ["tests/test_misspelled.py"])
        self.assertEqual(mapped, ["tests/test_misspelled.py"])


if __name__ == "__main__":
    unittest.main()
