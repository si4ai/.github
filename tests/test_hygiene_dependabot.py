"""Dependabot exemption in the shared hygiene scan: exact identity only.

Run: python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent.parent / "tools"
sys.path.insert(0, str(TOOLS))

import check_hygiene  # noqa: E402

ADDR = "49699333+dependabot[bot]" + "@" + "users.noreply.github.com"
TRAILER = "Signed-off-by: dependabot[bot] <" + "support" + "@" + "github.com>"
STRANGER = "Signed-off-by: dependabot[bot] <" + "someone" + "@" + "corp.example.org>"
NAME_BODY = "Release notes: thanks to " + "Zorvath" + " Quillen for the fix."


def git(root: Path, *args: str, env: dict | None = None) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, env=env)


class TrailerTests(unittest.TestCase):
    def test_trailer_dropped_only_for_the_exact_dependabot_author(self) -> None:
        body = f"Bump x\n\n{TRAILER}\n"
        self.assertNotIn(TRAILER, check_hygiene.drop_dependabot_trailer(ADDR, body))
        self.assertIn(TRAILER, check_hygiene.drop_dependabot_trailer("dev@example.org", body))
        self.assertIn(TRAILER, check_hygiene.drop_dependabot_trailer(ADDR.replace("49699333", "1"), body))

    def test_other_signoff_lines_are_kept_even_from_dependabot(self) -> None:
        body = f"Bump x\n\n{STRANGER}\n"
        self.assertEqual(body.strip(), check_hygiene.drop_dependabot_trailer(ADDR, body).strip())

    def test_range_scan_passes_a_dependabot_commit_and_flags_a_lookalike(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            git(root, "init", "-q", "-b", "main")
            git(root, "config", "user.email", "t@example.org")
            git(root, "config", "user.name", "t")
            (root / "a.txt").write_text("a\n")
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "base")
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
            for who, addr in (("dependabot[bot]", ADDR), ("dependabot[bot]", "x@corp.example.org")):
                git(root, "reset", "-q", "--hard", base)
                (root / "a.txt").write_text(who + addr + "\n")
                git(root, "add", "-A")
                git(root, "commit", "-q", "-m", f"bump x\n\n{TRAILER}", "--author", f"{who} <{addr}>")
                head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
                cfg = check_hygiene.load_hygiene_config(root)
                kinds = [f.kind for f in check_hygiene.scan_range(root, base, head, cfg) if f.where.startswith("git commit") and not f.where.endswith("diff")]
                if addr == ADDR:
                    self.assertEqual([], kinds)
                else:
                    self.assertIn("email outside placeholder domains", kinds)


class EventTests(unittest.TestCase):
    def _scan(self, user: dict, body: str) -> list[str]:
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d) / "event.json"
            ev.write_text(json.dumps({"pull_request": {"title": "Bump x", "body": body, "user": user}}))
            return [f.kind for f in check_hygiene.scan_event(ev, set(), {"bump", "x", "release", "notes", "thanks", "for", "the", "fix", "to"})]

    def test_dependabot_body_names_are_skipped(self) -> None:
        self.assertEqual([], self._scan({"login": "dependabot[bot]", "type": "Bot"}, NAME_BODY))

    def test_other_authors_and_lookalikes_are_scanned(self) -> None:
        self.assertIn("personal name token", self._scan({"login": "someone", "type": "User"}, NAME_BODY))
        self.assertIn("personal name token", self._scan({"login": "dependabot-preview[bot]", "type": "Bot"}, NAME_BODY))
        self.assertIn("personal name token", self._scan({"login": "dependabot[bot]", "type": "User"}, NAME_BODY))

    def test_dependabot_body_still_fails_other_rules(self) -> None:
        bad = "see " + "/home/" + "alice" + "/x"
        self.assertTrue(self._scan({"login": "dependabot[bot]", "type": "Bot"}, bad))


if __name__ == "__main__":
    unittest.main()


class WorkflowTests(unittest.TestCase):
    def test_rco_reports_are_an_opt_in_job_of_the_shared_hygiene_workflow(self) -> None:
        text = (TOOLS.parent / ".github" / "workflows" / "hygiene.yml").read_text(encoding="utf-8")
        self.assertIn("      rco_reports:\n", text)
        inputs = text.split("      rco_reports:\n", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("default: false", inputs)
        job = text.split("\n  rco_reports:\n", 1)[1]
        self.assertIn("    if: inputs.rco_reports\n", job)
        self.assertIn("      pull-requests: read\n", job)


if __name__ == "__main__":
    unittest.main()
