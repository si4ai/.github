"""Unit tests for the shared CHANGELOG.md generator (tools/changelog_generate.py)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
SRC = ROOT / "src"
sys.path.insert(0, str(TOOLS))

import changelog_generate as cg  # noqa: E402
import release_ship as rs  # noqa: E402

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "si4ai-builder[bot]",
    "GIT_AUTHOR_EMAIL": "355087556+si4ai-builder[bot]@users.noreply.github.com",
    "GIT_COMMITTER_NAME": "si4ai-builder[bot]",
    "GIT_COMMITTER_EMAIL": "355087556+si4ai-builder[bot]@users.noreply.github.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, **_GIT_ENV)
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_repo(base: Path) -> Path:
    repo = base / "sample-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat: initial release")
    _git(repo, "tag", "-a", "v0.1.0", "-m", "Release v0.1.0")

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "feat(cli): add compact summary (#101)")

    (repo / "app.py").write_text("x = 3\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "fix: handle empty manifest cleanly (#102)")

    (repo / "app.py").write_text("x = 4\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-m", "release: bump version to 0.1.1")
    return repo


class TestChangelogGenerate(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="si4ai-changelog-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def _run_tool(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOLS / "changelog_generate.py"), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_create_brand_new_changelog_and_idempotency(self) -> None:
        repo = _init_sample_repo(self.tmp)
        pr_bodies = self.tmp / "prs.json"
        pr_bodies.write_text(
            json.dumps(
                {
                    "101": "## summary\ndetails.\n\n## Changelog\n- added: compact summary output by default.\n",
                    "102": "## Changelog\n### fixed\n- Empty manifest no longer raises KeyError.\n",
                }
            ),
            encoding="utf-8",
        )
        sec_file = self.tmp / "security.json"
        sec_file.write_text(
            json.dumps(
                {
                    "rco_scan": {
                        "rco_version": "0.4.11",
                        "outcome": "passed",
                        "counts": {"total": 0, "critical": 0, "high": 0, "medium": 0, "low": 0},
                        "scanned_files": 42,
                        "classifiers": [
                            {
                                "name": "rco_suspects",
                                "artifact_id": "v0004",
                                "manifest_sha256": "5411d6fc9c8095c7884814ca15e371ea7abc61614c1949404809d907caddff71",
                                "mode": "shadow",
                            },
                            {
                                "name": "hygiene_personal_names",
                                "artifact_id": "v0001",
                                "manifest_sha256": "759247dac50d0963056b1196a68d9a813d99e6ae86ff58e008ca6e1907be9fa2",
                                "mode": "shadow",
                            },
                        ],
                    },
                    "hc": {
                        "version": "0.3.1",
                        "runtime_version": "0.3.1",
                        "verification": "Ed25519 + SHA-256 verified, pickle-free",
                        "bundles": [
                            {
                                "name": "aed_triage",
                                "artifact_id": "v0002",
                                "manifest_sha256": "abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
                                "mode": "shadow",
                            }
                        ],
                    },
                }
            ),
            encoding="utf-8",
        )

        proc1 = self._run_tool(
            "--repo", str(repo),
            "--version", "v0.1.1",
            "--date", "2026-12-31",
            "--pr-bodies-json", str(pr_bodies),
            "--security-json", str(sec_file),
            "--no-auto-collect",
            "--write",
        )
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        changelog = repo / "CHANGELOG.md"
        self.assertTrue(changelog.is_file())
        first_text = changelog.read_text(encoding="utf-8")

        self.assertTrue(first_text.startswith("# Changelog\n\n## 0.1.1 - 2026-12-31\n"))
        self.assertIn("- compact summary output by default. (#101)", first_text)
        self.assertIn("- Empty manifest no longer raises KeyError. (#102)", first_text)
        self.assertNotIn("bump version", first_text.lower())
        self.assertIn("### security & provenance", first_text)
        self.assertIn("version `0.4.11`; outcome `passed` (total=0, critical=0, high=0, medium=0, low=0; scanned=42)", first_text)
        self.assertIn("`rco_suspects` (id=`v0004`, manifest_sha256=`5411d6fc9c8095c7884814ca15e371ea7abc61614c1949404809d907caddff71`, mode=`shadow`)", first_text)
        self.assertIn("`hygiene_personal_names` (id=`v0001`, manifest_sha256=`759247dac50d0963056b1196a68d9a813d99e6ae86ff58e008ca6e1907be9fa2`, mode=`shadow`)", first_text)
        self.assertIn("version `hc 0.3.1, hc-runtime 0.3.1`; verification `Ed25519 + SHA-256 verified, pickle-free`", first_text)
        self.assertIn("`aed_triage` (id=`v0002`, manifest_sha256=`abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789`, mode=`shadow`)", first_text)

        # idempotent on re-run
        proc2 = self._run_tool(
            "--repo", str(repo),
            "--version", "0.1.1",
            "--date", "2026-12-31",
            "--pr-bodies-json", str(pr_bodies),
            "--security-json", str(sec_file),
            "--no-auto-collect",
            "--write",
        )
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        self.assertEqual(changelog.read_text(encoding="utf-8"), first_text)

        # --check passes for stamped version and fails for unstamped version
        chk_ok = self._run_tool("--repo", str(repo), "--version", "0.1.1", "--check")
        self.assertEqual(chk_ok.returncode, 0, chk_ok.stdout + chk_ok.stderr)
        self.assertIn("[ok] changelog:", chk_ok.stdout)

        chk_miss = self._run_tool("--repo", str(repo), "--version", "0.1.2", "--check")
        self.assertEqual(chk_miss.returncode, 1)
        self.assertIn("[FAIL] changelog:", chk_miss.stdout)

    def test_prepend_existing_rco_changelog(self) -> None:
        repo = _init_sample_repo(self.tmp)
        existing = (
            "# Changelog\n\n"
            "## 0.1.0 - 2026-12-27\n\n"
            "### added\n\n"
            "- initial release.\n"
        )
        (repo / "CHANGELOG.md").write_text(existing, encoding="utf-8")

        proc = self._run_tool(
            "--repo", str(repo),
            "--version", "0.1.1",
            "--date", "2026-12-31",
            "--no-auto-collect",
            "--write",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
        idx_new = text.index("## 0.1.1 - 2026-12-31")
        idx_old = text.index("## 0.1.0 - 2026-12-27")
        self.assertLess(idx_new, idx_old)
        self.assertIn("- initial release.", text)
        # missing fields must be explicit not recorded / none (never fabricated)
        self.assertIn("version `not recorded`; outcome `not recorded` (findings: not recorded)", text)
        self.assertIn("- **scan classifiers:** none", text)
        self.assertIn("version `not recorded`; verification `not recorded`", text)
        self.assertIn("- **shipped classifier bundles:** none", text)

    def test_replace_tbd_upcoming_and_unreleased(self) -> None:
        repo = _init_sample_repo(self.tmp)
        mill_style = (
            "# Changelog\n\n"
            "## TBD (upcoming)\n"
            "planned changes are our current plan.\n\n"
            "- planned item\n\n"
            "## New changes\n\n"
            "0.9.6 (2026-12-31)\n\n"
            "- prior entry\n"
        )
        (repo / "CHANGELOG.md").write_text(mill_style, encoding="utf-8")

        proc = self._run_tool(
            "--repo", str(repo),
            "--version", "0.9.7",
            "--date", "2026-12-31",
            "--no-auto-collect",
            "--write",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertNotIn("## TBD (upcoming)", text)
        self.assertIn("## 0.9.7 - 2026-12-31", text)
        self.assertIn("## New changes", text)
        self.assertIn("- prior entry", text)

        # Also test ## Unreleased replacement directly via merge_changelog_text
        merged = cg.merge_changelog_text(
            "# Changelog\n\n## Unreleased\n\n- draft\n\n## 0.1.0 - 2026-12-01\n\n- old\n",
            "0.2.0",
            "## 0.2.0 - 2026-12-31\n\n### changed\n\n- shipped\n",
        )
        self.assertNotIn("## Unreleased", merged)
        self.assertIn("## 0.2.0 - 2026-12-31", merged)
        self.assertIn("## 0.1.0 - 2026-12-01", merged)

    def test_rco_scan_json_and_auto_manifest_and_json_output(self) -> None:
        repo = _init_sample_repo(self.tmp)
        model_dir = repo / "src" / "rco" / "models" / "rco_suspects"
        model_dir.mkdir(parents=True)
        manifest_bytes = json.dumps(
            {
                "classifier": "rco_suspects",
                "version": "v0004",
                "mode": "shadow",
                "head_type": "linear_logistic",
            },
            sort_keys=True,
        ).encode("utf-8")
        manifest_path = model_dir / "manifest.json"
        manifest_path.write_bytes(manifest_bytes)
        expected_sha = hashlib.sha256(manifest_bytes).hexdigest()

        rco_scan = self.tmp / "rco-suspects.json"
        rco_scan.write_text(
            json.dumps(
                {
                    "schema": "rco.suspects/1",
                    "scanned": 120,
                    "counts": {
                        "findings": 2,
                        "by_confidence": {"high": 0, "medium": 2, "low": 0},
                    },
                }
            ),
            encoding="utf-8",
        )
        notes = self.tmp / "notes.md"
        notes.write_text("### security\n- enforce ed25519 manifest check.\n", encoding="utf-8")

        proc = self._run_tool(
            "--repo", str(repo),
            "--version", "0.1.1",
            "--date", "2026-12-31",
            "--notes-file", str(notes),
            "--rco-scan-json", str(rco_scan),
            "--format", "json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["version"], "0.1.1")
        self.assertFalse(data["wrote"])
        self.assertIn("enforce ed25519 manifest check.", data["bullets"]["security"])
        rco_sec = data["security_provenance"]["rco_scan"]
        self.assertEqual(rco_sec["outcome"], "passed-with-findings")
        self.assertEqual(rco_sec["counts"]["total"], 2)
        self.assertEqual(rco_sec["counts"]["critical"], 0)
        self.assertEqual(rco_sec["counts"]["high"], 0)
        self.assertEqual(rco_sec["counts"]["medium"], 2)
        self.assertEqual(rco_sec["scanned_files"], 120)
        bundles = data["security_provenance"]["hc"]["bundles"]
        self.assertEqual(len(bundles), 1)
        self.assertEqual(bundles[0]["name"], "rco_suspects")
        self.assertEqual(bundles[0]["artifact_id"], "v0004")
        self.assertEqual(bundles[0]["manifest_sha256"], expected_sha)
        self.assertEqual(bundles[0]["mode"], "shadow")

    def test_auto_manifest_discovery_only_scans_packaged_sources(self) -> None:
        repo = _init_sample_repo(self.tmp)

        def put(rel: str, name: str) -> None:
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"classifier": name, "version": "v0001", "mode": "shadow"}),
                encoding="utf-8",
            )

        put("src/sample_pkg/models/shipped/v0001/manifest.json", "shipped")
        put("flat_pkg/models/flat/v0001/manifest.json", "flat")
        (repo / "flat_pkg" / "__init__.py").write_text("", encoding="utf-8")

        ignored = (
            "tests", "test", "fixtures", ".hc", ".rco", "artifacts",
            "dist", "build", "node_modules", ".venv",
        )
        for directory in ignored:
            put(directory + "/sample/v0001/manifest.json", "ignored_" + directory)
            (repo / directory / "__init__.py").write_text("", encoding="utf-8")
            put("src/sample_pkg/" + directory + "/sample/manifest.json", "nested_" + directory)
            put("flat_pkg/" + directory + "/sample/manifest.json", "flat_ignored_" + directory)
        put("state/scratch/manifest.json", "scratch")
        put("models/loose/manifest.json", "loose")
        put("manifest.json", "root")

        bundles = cg.scan_repo_classifier_manifests(repo)
        self.assertEqual([b["name"] for b in bundles], ["flat", "shipped"])

    def test_si4ai_cli_changelog_dispatch_offline(self) -> None:
        repo = _init_sample_repo(self.tmp)
        env = dict(os.environ)
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "SI4AI_GH_APP_ROLE", "GH_APP_TOKEN_SCRIPT"):
            env.pop(key, None)
        env["PYTHONPATH"] = str(SRC)
        env["AED_TELEMETRY_PATH"] = "off"
        env["MILL_TW_WATCH"] = "test"
        proc = subprocess.run(
            [
                sys.executable, "-m", "si4ai_cli",
                "changelog",
                "--repo", str(repo),
                "--version", "0.1.1",
                "--date", "2026-12-31",
                "--no-auto-collect",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("## 0.1.1 - 2026-12-31", proc.stdout)
        self.assertIn("### security & provenance", proc.stdout)
        self.assertIn("tool=changelog ", proc.stderr)

    def test_ship_require_changelog_checks_version_and_provenance(self) -> None:
        repo = _init_sample_repo(self.tmp)
        changelog = repo / "CHANGELOG.md"
        provenance = cg.render_security_provenance(
            cg.build_security_provenance(repo, auto_collect=False)
        )
        entry = "# Changelog\n\n## 0.1.1 - 2026-12-31\n\n### changed\n\n- a change\n\n"
        fence = chr(96) * 3
        cases = {
            "missing file": None,
            "heading only": entry,
            "empty provenance": entry + "### security & provenance\n",
            "another version": entry + "## 0.1.0 - 2026-12-30\n\n" + provenance + "\n",
            "another subsection": entry + "### security & provenance\n\n### changed\n\n"
                + "\n".join(provenance.splitlines()[2:]) + "\n",
            "fenced example": entry + fence + "\n" + provenance + "\n" + fence + "\n",
            "wrong version": ("# Changelog\n\n## 0.1.0 - 2026-12-30\n\n" + provenance + "\n"),
        }

        def no_commands(*args: object, **kwargs: object) -> None:
            self.fail("dry-run or rejected bump must not push or create a pull request")

        def args_for(required: bool) -> object:
            argv = [
                "bump-pr", "--repo", "si4ai/example", "--version", "0.1.1",
                "--release-branch", "release/0.1.1", "--workdir", str(self.tmp / "work"),
                "--dry-run",
            ]
            if required:
                argv.append("--require-changelog")
            return rs.build_parser().parse_args(argv)

        bump = {"bump_sha": "a" * 40, "files": ["CHANGELOG.md"], "version_check": {"consistent": True}}
        with mock.patch.object(rs.wc, "ensure_clean_checkout", return_value=repo), \
                mock.patch.object(rs, "_verify_bump_commit", return_value=bump):
            for label, content in cases.items():
                with self.subTest(label=label):
                    if content is None:
                        changelog.unlink(missing_ok=True)
                    else:
                        changelog.write_text(content, encoding="utf-8")
                    with self.assertRaises(rs.wc.WorkflowError):
                        rs.cmd_bump_pr(args_for(True), runner=no_commands)
                    check = self._run_tool("--repo", str(repo), "--version", "0.1.1", "--check", "--json")
                    self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
                    self.assertFalse(json.loads(check.stdout)["has_security_provenance"])

            changelog.write_text(entry, encoding="utf-8")
            optional = rs.cmd_bump_pr(args_for(False), runner=no_commands)
            self.assertFalse(optional["changelog"]["has_security_provenance"])

            changelog.write_text(entry + provenance + "\n", encoding="utf-8")
            valid = rs.cmd_bump_pr(args_for(True), runner=no_commands)
            self.assertTrue(valid["changelog"]["has_version"])
            self.assertTrue(valid["changelog"]["has_security_provenance"])
            check = self._run_tool("--repo", str(repo), "--version", "0.1.1", "--check", "--json")
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_rewrite_preserves_date_and_provenance_unless_explicit(self) -> None:
        repo = _init_sample_repo(self.tmp)
        changelog = repo / "CHANGELOG.md"
        sec = self.tmp / "security.json"
        original = {
            "rco_scan": {
                "rco_version": "0.4.11",
                "outcome": "passed",
                "counts": {"total": 0, "critical": 0, "high": 0, "medium": 0, "low": 0},
                "scanned_files": 12,
                "classifiers": [{
                    "name": "rco_suspects", "artifact_id": "v0004",
                    "manifest_sha256": "a" * 64, "mode": "shadow",
                }],
            },
            "hc": {
                "version": "0.3.1",
                "runtime_version": "0.3.0",
                "verification": "Ed25519 + SHA-256 verified, pickle-free",
                "bundles": [{
                    "name": "hc_judge_router", "artifact_id": "v0001",
                    "manifest_sha256": "b" * 64, "mode": "shadow",
                }],
            },
        }
        sec.write_text(json.dumps(original), encoding="utf-8")
        common = ["--repo", str(repo), "--version", "0.1.1", "--write", "--json"]

        def run(*extra: str) -> dict:
            proc = self._run_tool(*common, *extra)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout)

        first = run("--date", "2026-12-01", "--security-json", str(sec), "--no-auto-collect")
        saved = changelog.read_text(encoding="utf-8")

        for flags in (("--no-auto-collect",), ("--auto-collect",)):
            with self.subTest(flags=flags):
                again = run(*flags)
                self.assertEqual(again["date"], "2026-12-01")
                self.assertEqual(again["security_provenance"], first["security_provenance"])
                self.assertEqual(changelog.read_text(encoding="utf-8"), saved)

        partial = run("--date", "2026-12-02", "--no-auto-collect")
        self.assertEqual(partial["date"], "2026-12-02")
        self.assertEqual(partial["security_provenance"], first["security_provenance"])

        sec.write_text(json.dumps({"hc": {"verification": "not recorded", "bundles": []}}), encoding="utf-8")
        changed = run("--security-json", str(sec), "--no-auto-collect")
        self.assertEqual(changed["date"], "2026-12-02")
        self.assertEqual(changed["security_provenance"]["rco_scan"], first["security_provenance"]["rco_scan"])
        self.assertEqual(changed["security_provenance"]["hc"]["version"], "0.3.1")
        self.assertEqual(changed["security_provenance"]["hc"]["runtime_version"], "0.3.0")
        self.assertEqual(changed["security_provenance"]["hc"]["verification"], "not recorded")
        self.assertEqual(changed["security_provenance"]["hc"]["bundles"], [])

        scan = self.tmp / "scan.json"
        scan.write_text(json.dumps({
            "rco_version": "0.4.12",
            "scanned": 20,
            "counts": {"findings": 1, "by_confidence": {"high": 1, "medium": 0, "low": 0}},
            "outcome": "failed",
        }), encoding="utf-8")
        rescanned = run("--rco-scan-json", str(scan), "--no-auto-collect")
        self.assertEqual(rescanned["security_provenance"]["rco_scan"]["rco_version"], "0.4.12")
        self.assertEqual(rescanned["security_provenance"]["rco_scan"]["outcome"], "failed")
        self.assertEqual(rescanned["security_provenance"]["rco_scan"]["counts"]["total"], 1)
        self.assertEqual(rescanned["security_provenance"]["rco_scan"]["classifiers"], [])
        self.assertEqual(rescanned["security_provenance"]["hc"], changed["security_provenance"]["hc"])

        # explicit provenance can also be round-tripped when only one hc version is recorded
        for hc in ({"version": "0.3.1"}, {"runtime_version": "0.3.0"}, {}):
            with self.subTest(hc=hc):
                data = cg.build_security_provenance(repo, security_json={"hc": hc}, auto_collect=False)
                parsed = cg.parse_existing_provenance(cg.render_security_provenance(data).splitlines())
                self.assertEqual(parsed, data)


    def test_release_ship_preflight_compact_includes_changelog(self) -> None:
        base = {
            "subcommand": "preflight",
            "repo": "si4ai/example",
            "release_branch": "release/0.1.1",
            "head_sha": "a" * 40,
            "clean": True,
            "release_doc": {"path": "docs/release.md", "sha256": "1234"},
            "ruleset_present": True,
            "version": {"consistent": True},
            "ci_drift": {"checked": True, "ok": True, "findings": []},
            "changelog": {"exists": True, "has_version": True, "has_security_provenance": True},
        }
        self.assertIn("changelog=ok", rs.format_compact(base))
        base["changelog"] = {"exists": True, "has_version": False, "has_security_provenance": False}
        self.assertIn("changelog=unstamped", rs.format_compact(base))
        base["changelog"] = {"exists": False, "has_version": False, "has_security_provenance": False}
        self.assertIn("changelog=missing", rs.format_compact(base))


if __name__ == "__main__":
    unittest.main()
