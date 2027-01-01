"""opt-in hygiene shadow logging: privacy, invariance, redaction and parity."""
from __future__ import annotations

import contextlib
import hashlib
import io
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
sys.path.insert(0, str(ROOT / "tools"))

import check_hygiene as h  # noqa: E402
import hygiene_shadow as s  # noqa: E402

FIXTURES = ROOT / "tests" / "fixtures" / "hygiene_shadow"
MODEL = FIXTURES / "v0001"
MODEL4 = FIXTURES / "cycle4"
CANDIDATE = "quer" + "lix"
CANDIDATE = CANDIDATE.capitalize()
OTHER = "zav" + "rin"
OTHER = OTHER.capitalize()

FIELDS = {
    "schema_version", "ts_utc", "source_kind", "file_ext", "token",
    "prev_tokens", "next_tokens", "line_template", "static_heuristic_flag",
    "hc_prob", "hc_decision", "hc_artifact_version", "cycle_id", "latency_ms",
}
SCORE_FIELDS = ("hc_prob", "hc_decision", "hc_artifact_version", "latency_ms")


class ShadowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.log = self.tmp / "shadow.jsonl"
        self.env = {
            "GIT_AUTHOR_NAME": "builder",
            "GIT_AUTHOR_EMAIL": "builder@example.com",
            "GIT_COMMITTER_NAME": "builder",
            "GIT_COMMITTER_EMAIL": "builder@example.com",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("HYGIENE_SHADOW_LOG", None)
        os.environ.pop("HYGIENE_SHADOW_MODEL", None)
        os.environ.pop("HYGIENE_SHADOW_CYCLE_ID", None)
        self.git("init", "-q")
        self.write("base.txt", "initial content\n")
        (self.root / "ci").mkdir()
        self.write("ci/hygiene.toml", 'words = ["scanner"]\ndeny_list = "deny.txt"\n')
        self.write("deny.txt", "")
        self.git("add", ".")
        self.git("commit", "-qm", "initial content")
        self.base = self.git("rev-parse", "HEAD")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True
        ).stdout.strip()

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    def run_cli(self, *args, mode=("--tree",)):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = h.main(["--root", str(self.root), *mode, "--json", *map(str, args)])
        return code, out.getvalue(), err.getvalue()

    def rows(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

    def logged(self, *args, mode=("--tree",)):
        if self.log.exists():
            self.log.unlink()
        result = self.run_cli("--shadow-log", self.log, *args, mode=mode)
        return self.rows(), result

    def candidates(self, rows):
        return [r for r in rows if r["token"] in (CANDIDATE, OTHER)]

    def assert_null(self, row):
        for key in SCORE_FIELDS:
            self.assertIsNone(row[key], key)

    def test_off_by_default_even_with_model(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        before = sorted(p.relative_to(self.tmp) for p in self.tmp.rglob("*") if ".git" not in p.parts)
        self.run_cli("--shadow-model", MODEL)
        with mock.patch.dict(os.environ, {"HYGIENE_SHADOW_MODEL": str(MODEL)}):
            self.run_cli()
        after = sorted(p.relative_to(self.tmp) for p in self.tmp.rglob("*") if ".git" not in p.parts)
        self.assertEqual(before, after)
        self.assertFalse(self.log.exists())
        self.assertIsNone(h._SHADOW)

    def test_disabled_run_does_not_load_shadow_module(self):
        probe = self.tmp / "probe.py"
        probe.write_text(
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import importlib.util\n"
            "import check_hygiene\n"
            "def fail(*args, **kwargs):\n"
            "    raise AssertionError('shadow module loaded')\n"
            "importlib.util.spec_from_file_location = fail\n"
            "raise SystemExit(check_hygiene.main(['--root', sys.argv[2], '--tree', '--json']))\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [sys.executable, "-S", str(probe), str(ROOT / "tools"), str(self.root)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_schema_context_and_allow_list(self):
        self.write(
            "note.md",
            f"one two three four five six seven {CANDIDATE} a b c d e f g\n"
            "use the scanner here\n"
            "use the Scanner here\n"
            "Scanner starts this line.\n",
        )
        rows, _ = self.logged()
        self.assertEqual([r["token"] for r in rows], [CANDIDATE, "Scanner"])
        first, allowed = rows
        for row in rows:
            self.assertEqual(set(row), FIELDS)
            self.assertEqual(row["schema_version"], "hygiene_personal_names_shadow/1")
            self.assertTrue(row["ts_utc"].endswith("Z"))
            self.assertEqual(row["source_kind"], "doc_line")
            self.assertEqual(row["file_ext"], ".md")
            self.assertIsInstance(row["static_heuristic_flag"], bool)
            self.assertLessEqual(len(row["line_template"]), 160)
            self.assert_null(row)
        self.assertEqual(first["prev_tokens"], ["two", "three", "four", "five", "six", "seven"])
        self.assertEqual(first["next_tokens"], ["a", "b", "c", "d", "e", "f"])
        self.assertTrue(first["static_heuristic_flag"])
        self.assertFalse(allowed["static_heuristic_flag"])

    def test_environment_and_cli_precedence_append(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        other = self.tmp / "other.jsonl"
        with mock.patch.dict(os.environ, {
            "HYGIENE_SHADOW_LOG": str(self.log),
            "HYGIENE_SHADOW_MODEL": str(MODEL),
        }):
            self.run_cli()
            self.run_cli()
            self.assertEqual(len(self.rows()), 2)
            self.assertEqual(self.rows()[0]["hc_artifact_version"], "v0001")
            self.run_cli("--shadow-log", other, "--shadow-model", "")
        self.assertEqual(len(self.rows()), 2)
        row = json.loads(other.read_text(encoding="utf-8"))
        self.assert_null(row)

    def hard_forms(self):
        return {
            "github": "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2",
            "aws": "AKIA" + "0PLANTED0FIND001",
            "email": "planted" + "@" + "must-fail.biz",
            "home": "/" + "home/" + "planted-user/article.md",
            "windows": "C:\\" + "Users\\planted-user\\article.md",
            "ipv4": ".".join(["10", "12", "13", "14"]),
            "ipv6": ":".join(["fd00", "", "1234"]),
            "deny": "forbiddenentry",
        }

    def test_hard_rule_units_are_never_logged(self):
        self.write("deny.txt", "forbiddenentry\n")
        self.write("clean.md", f"use {OTHER} in a clean file\n")
        for name, value in self.hard_forms().items():
            with self.subTest(name=name):
                self.write("bad.md", f"ask {CANDIDATE} about {value}\n")
                for mode in (("--tree",), ("--staged",)):
                    self.git("add", ".")
                    rows, result = self.logged("--strict", "--shadow-model", MODEL, mode=mode)
                    self.assertEqual(result[0], 1, result)
                    self.assertEqual([r["token"] for r in self.candidates(rows)], [OTHER])
                    encoded = self.log.read_text(encoding="utf-8")
                    self.assertNotIn(value, encoded)
                    self.assertNotIn(CANDIDATE, encoded)
    def test_hard_rule_anywhere_in_file_excludes_that_file(self):
        self.write("deny.txt", "first denied\n")
        pem = (
            "-----BEGIN " + "PRIVATE KEY-----\n"
            + f"ask {CANDIDATE} about key material\n"
            + "-----END " + "PRIVATE KEY-----\n"
        )
        multiline = "API_" + "TOKEN =\n" + "Ab3" * 12 + f"\nask {CANDIDATE} about this\n"
        for text in (
            pem,
            multiline,
            f"ask {CANDIDATE} about this\nfirst denied\n",
        ):
            with self.subTest(text=text[:12]):
                self.write("bad.md", text)
                rows, result = self.logged("--strict")
                self.assertEqual(result[0], 1, result)
                self.assertEqual(self.candidates(rows), [])

    def test_sensitive_file_path_excludes_its_content(self):
        name = "planted" + "@" + "must-fail.biz.md"
        if os.name == "nt":
            self.skipTest("unsupported file name")
        self.write(name, f"ask {CANDIDATE} about this\n")
        rows, _ = self.logged()
        self.assertEqual(self.candidates(rows), [])

    def test_redaction_and_bounded_window(self):
        email = "someone" + "@" + "example.com"
        address = ".".join(["192", "0", "2", "10"])
        ipv6 = "2001:db8" + "::1"
        home = "/" + "home/<user>/article.md"
        values = [email, address, ipv6, home, "docs/guide.md", "password=shortvalue"]
        self.write("note.md", f"ask {CANDIDATE} " + " ".join(values) + f" then {OTHER}\n")
        rows, _ = self.logged()
        candidates = self.candidates(rows)
        self.assertEqual(len(candidates), 2)
        row = candidates[0]
        for placeholder in ("<email>", "<ip>", "<path>", "<secret>"):
            self.assertIn(placeholder, row["line_template"])
        encoded = self.log.read_text(encoding="utf-8")
        for value in (email, address, ipv6, "article.md", "guide.md", "shortvalue"):
            self.assertNotIn(value, encoded)

        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
        aws = "AKIA" + "0PLANTED0FIND001"
        private = ".".join(["10", "1", "2", "3"])
        for value, placeholder in (
            (secret, "<secret>"),
            (aws, "<secret>"),
            ("planted" + "@" + "must-fail.biz", "<email>"),
            ("/" + "home/planted-user/x", "<path>"),
            (private, "<ip>"),
            (":".join(["fd00", "", "1234"]), "<ip>"),
        ):
            with self.subTest(placeholder=placeholder):
                redacted, _ = s.redact(h, f"ask {CANDIDATE} {value} now")
                self.assertNotIn(value, redacted)
                self.assertIn(placeholder, redacted)

        for line in (
            f"ask {CANDIDATE} " + ("word " * 100),
            ("word " * 100) + f"{CANDIDATE} " + ("word " * 100),
            ("word " * 100) + f"{CANDIDATE}",
            ("word " * 28) + f"{email} {CANDIDATE} " + ("word " * 100),
        ):
            self.write("note.md", line + "\n")
            rows, _ = self.logged()
            row = self.candidates(rows)[0]
            self.assertLessEqual(len(row["line_template"]), 160)
            self.assertIn(CANDIDATE, row["line_template"])

    def test_candidate_inside_redacted_path_is_not_logged(self):
        self.write("note.md", f"see docs/{CANDIDATE}/guide and ask {OTHER}\n")
        rows, _ = self.logged()
        self.assertEqual([r["token"] for r in self.candidates(rows)], [OTHER])

    def test_source_kinds_across_scan_modes(self):
        self.write("doc.md", f"ask {CANDIDATE} about docs\n")
        self.write("code.py", f"# ask {CANDIDATE} about comments\nvalue = use({OTHER})\n")
        self.git("add", ".")
        rows, _ = self.logged(mode=("--staged",))
        self.assertEqual(
            {(r["source_kind"], r["file_ext"]) for r in self.candidates(rows)},
            {("doc_line", ".md"), ("code_comment", ".py"), ("diff_line", ".py")},
        )
        diff = next(r for r in self.candidates(rows) if r["source_kind"] == "diff_line")
        self.assertEqual(diff["prev_tokens"], ["+", "value", "=", "use", "("])

        self.git("commit", "-qm", "update content", "-m", f"ask {CANDIDATE} in the commit")
        event = self.tmp / "event.json"
        event.write_text(json.dumps({"pull_request": {
            "title": "update content",
            "body": f"ask {CANDIDATE} in the description",
        }}), encoding="utf-8")
        mode = ("--base", self.base, "--event", str(event))
        rows, result = self.logged(mode=mode)
        self.assertEqual(result[0], 0, result)
        self.assertEqual(
            {r["source_kind"] for r in self.candidates(rows)},
            {"doc_line", "code_comment", "diff_line", "commit_msg", "pr_body"},
        )
        for row in self.candidates(rows):
            if row["source_kind"] in ("commit_msg", "pr_body"):
                self.assertEqual(row["file_ext"], "")

        self.write("deny.txt", "forbiddenentry\n")
        self.git("commit", "-q", "--allow-empty", "-m", "update content", "-m",
                 f"ask {OTHER} about forbiddenentry")
        event.write_text(json.dumps({"pull_request": {
            "title": "",
            "body": f"ask {OTHER} about forbiddenentry",
        }}), encoding="utf-8")
        rows, _ = self.logged(mode=mode)
        self.assertFalse(any(r["token"] == OTHER and r["source_kind"] in ("commit_msg", "pr_body") for r in rows))
        tree_rows, _ = self.logged(mode=("--tree", "--base", self.base))
        self.assertTrue(any(r["source_kind"] == "commit_msg" for r in tree_rows))

    def test_exit_code_and_output_are_unchanged(self):
        cases = [
            "plain content\n",
            f"ask {CANDIDATE} about this\n",
            f"ask {CANDIDATE} about " + self.hard_forms()["email"] + "\n",
        ]
        for text in cases:
            self.write("note.md", text)
            for strict in ((), ("--strict",)):
                with self.subTest(text=text[:10], strict=strict):
                    baseline = self.run_cli(*strict)
                    enabled = self.run_cli("--shadow-log", self.log, "--shadow-model", MODEL, *strict)
                    self.assertEqual(enabled, baseline)

    def test_unwritable_and_unsafe_log_destinations_fail_open(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        unrelated = self.tmp / "unrelated.txt"
        unrelated.write_text("keep this content\n", encoding="utf-8")
        destinations = [
            self.tmp / "missing" / "shadow.jsonl",
            self.tmp,
            "-",
            unrelated,
            self.root / "would-be-committed.jsonl",
        ]
        baseline = self.run_cli("--strict")
        self.assertEqual(baseline[0], 1)
        for destination in destinations:
            with self.subTest(destination=str(destination)):
                self.assertEqual(self.run_cli("--strict", "--shadow-log", destination), baseline)
        self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep this content\n")
        self.assertFalse((self.root / "would-be-committed.jsonl").exists())
        with mock.patch.object(s.os, "open", side_effect=PermissionError("read only")):
            self.assertEqual(self.run_cli("--strict", "--shadow-log", self.log), baseline)

    def test_missing_or_broken_scorer_fails_open(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        baseline = self.run_cli("--strict")
        broken = self.tmp / "broken"
        shutil.copytree(MODEL, broken)
        (broken / "head.json").write_text("{}", encoding="utf-8")
        for model in (self.tmp / "absent", broken):
            rows, result = self.logged("--strict", "--shadow-model", model)
            self.assertEqual(result, baseline)
            self.assertEqual(len(self.candidates(rows)), 1)
            self.assert_null(self.candidates(rows)[0])

        collector = s.ShadowLog(h, str(self.log), str(MODEL))
        collector.collect("note.md", f"ask {CANDIDATE} about this", ["note.md:1"],
                          set(), set(), False, (), (), "tree")
        with mock.patch.object(s.ShadowModel, "score", side_effect=RuntimeError("scoring failed")):
            rows = list(collector.records())
            self.assertEqual(len(rows), 1)
            self.assert_null(rows[0])

    def test_collection_error_does_not_change_findings(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        collector = mock.create_autospec(s.ShadowLog)
        collector.collect.side_effect = RuntimeError("collect failed")
        baseline = h._scan_text("note.md", f"ask {CANDIDATE}", set(), set())
        with mock.patch.object(h, "_SHADOW", collector):
            self.assertEqual(h._scan_text("note.md", f"ask {CANDIDATE}", set(), set()), baseline)

    def test_selftest_does_not_write_shadow_log(self):
        with mock.patch.dict(os.environ, {"HYGIENE_SHADOW_LOG": str(self.log)}):
            self.run_cli(mode=("--selftest",))
        self.assertFalse(self.log.exists())

    def test_parity_fixtures(self):
        fixtures = json.loads((FIXTURES / "parity.json").read_text(encoding="utf-8"))
        self.assertEqual(len(fixtures), 20)
        model = s.ShadowModel(str(MODEL))
        for fixture in fixtures:
            with self.subTest(fixture=fixture["id"]):
                text, signals = s.features(
                    fixture["line"], fixture["token"], fixture["source_kind"],
                    fixture["file_ext"], h.common_allow.ENGLISH,
                )
                self.assertEqual(text, fixture["text"])
                self.assertEqual(signals, fixture["signals"])
                probability, decision = model.score(text, signals)
                self.assertAlmostEqual(probability, fixture["probability"], places=9)
                self.assertEqual(decision, fixture["decision"])

    def test_model_checksum_accepts_crlf_only(self):
        copied = self.tmp / "crlf"
        shutil.copytree(MODEL, copied)
        for name in ("head.json", "calibrator.json", "profiles.json"):
            path = copied / name
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
        self.assertEqual(s.ShadowModel(str(copied)).version, "v0001")
        path = copied / "calibrator.json"
        path.write_bytes(path.read_bytes() + b" ")
        with self.assertRaises(ValueError):
            s.ShadowModel(str(copied))

    def test_cli_scores_records_with_parity(self):
        fixtures = json.loads((FIXTURES / "parity.json").read_text(encoding="utf-8"))
        fixture = next(f for f in fixtures if f["source_kind"] == "doc_line" and f["line"].startswith("the "))
        self.write("note" + fixture["file_ext"], fixture["line"] + "\n")
        rows, _ = self.logged("--shadow-model", MODEL)
        row = next(r for r in rows if r["token"] == fixture["token"])
        self.assertIsInstance(row["hc_prob"], float)
        self.assertAlmostEqual(row["hc_prob"], fixture["probability"], places=9)
        self.assertEqual(row["hc_decision"], fixture["decision"])
        self.assertEqual(row["hc_artifact_version"], "v0001")
        self.assertGreaterEqual(row["latency_ms"], 0.0)

    def test_scoring_runs_without_site_packages(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        result = subprocess.run(
            [sys.executable, "-S", str(ROOT / "tools" / "check_hygiene.py"),
             "--root", str(self.root), "--tree", "--json",
             "--shadow-log", str(self.log), "--shadow-model", str(MODEL)],
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        row = self.candidates(self.rows())[0]
        self.assertEqual(row["hc_artifact_version"], "v0001")

    def test_gray_decision(self):
        copied = self.tmp / "gray"
        shutil.copytree(MODEL, copied)
        path = copied / "profiles.json"
        profiles = json.loads(path.read_text(encoding="utf-8"))
        profiles["precision"]["default_band"].update({"low": 0.0, "high": 1.0})
        profiles["precision"]["gray_fallback"] = "undecided"
        path.write_text(json.dumps(profiles), encoding="utf-8")
        manifest_path = copied / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["files"]["profiles.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        rows, _ = self.logged("--shadow-model", copied)
        self.assertEqual(self.candidates(rows)[0]["hc_decision"], "gray")


    def test_cycle4_parity_fixtures(self):
        model = s.ShadowModel(str(MODEL4))
        self.assertEqual(model.cycle_id, "cycle_4")
        self.assertEqual(model.version, "v0001")
        original = json.loads((FIXTURES / "parity_cycle4.json").read_text(encoding="utf-8"))
        additional = json.loads((FIXTURES / "signals_cycle4.json").read_text(encoding="utf-8"))
        self.assertEqual(len(original), 20)
        for key in s.CYCLE4_SIGNAL_KEYS:
            self.assertEqual({f["signals"][key] for f in original + additional}, {0.0, 1.0})
        for fixture in original + additional:
            with self.subTest(fixture=fixture["id"]):
                text, signals = s.features(
                    fixture["line"], fixture["token"], fixture["source_kind"],
                    fixture["file_ext"], h.common_allow.ENGLISH, cycle_4=True,
                )
                self.assertEqual(text, fixture["text"])
                self.assertEqual(signals, fixture["signals"])
                probability, decision = model.score(text, signals)
                self.assertLess(abs(probability - fixture["probability"]), 1e-12)
                self.assertEqual(decision, fixture["decision"])

    def test_cycle4_signal_boundaries(self):
        token = CANDIDATE
        tick = chr(96)
        cases = [
            ("quoted_token", f'use "{token}" here', f'use "{token} here'),
            ("quoted_token", f"use '{token}' here", f"use {token}'s value"),
            ("quoted_token", f"use {tick * 2}{token} value here", f"use {tick}{token} value here"),
            ("quoted_token", f"use value{token}{tick * 2} here", "use " + token),
            ("markdown_heading", f"  ## use {token} here", f"use {token} # here"),
            ("html_markup", f"use <b>{token}</b> here", f"use < {token} here"),
            ("html_markup", f"use > {token} < here", f"use {token} > here"),
            ("next_tech_role", f"use {token} METHOD here", f"use {token}, method here"),
            ("prev_loop_in", f"please LOOP IN {token} now", f"please loop, in {token} now"),
        ]
        for signal, positive, negative in cases:
            with self.subTest(signal=signal, line=positive):
                for line, expected in ((positive, 1.0), (negative, 0.0)):
                    _, signals = s.features(line, token, "doc_line", ".md", set(), line.index(token), cycle_4=True)
                    self.assertEqual(signals[signal], expected)
        for role in ("method", "instance", "codebase", "pointer", "series", "coding",
                     "hashing", "editors", "versions", "section", "trailer"):
            _, signals = s.features(f"use {token} {role}", token, "doc_line", ".md", set(), cycle_4=True)
            self.assertEqual(signals["next_tech_role"], 1.0)
        _, legacy = s.features(f"loop in {token}", token, "doc_line", ".md", set())
        self.assertEqual(tuple(legacy), s.SIGNAL_KEYS)

    def modify_model(self, source, name, changes):
        copied = self.tmp / name
        shutil.copytree(source, copied)
        path = copied / "manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest.pop("cycle", None)
        for key, value in changes.items():
            if value is not None:
                manifest[key] = value
        path.write_text(json.dumps(manifest), encoding="utf-8")
        return copied

    def test_cycle_id_logging_and_overrides(self):
        additional = json.loads((FIXTURES / "signals_cycle4.json").read_text(encoding="utf-8"))
        baseline = None
        for model, expected in ((MODEL, "cycle_1"), (MODEL4, "cycle_4")):
            fixture = additional[0]
            if model == MODEL4:
                self.write("note.md", fixture["line"] + "\n")
            else:
                self.write("note.md", f"ask {CANDIDATE} about this\n")
            baseline = self.run_cli("--strict")
            rows, result = self.logged("--strict", "--shadow-model", model)
            self.assertEqual(result, baseline)
            self.assertTrue(rows)
            for row in rows:
                self.assertEqual(set(row), FIELDS)
                self.assertEqual(row["cycle_id"], expected)
                self.assertEqual(row["hc_artifact_version"], "v0001")
            if model == MODEL4:
                row = next(r for r in rows if r["token"] == fixture["token"])
                self.assertLess(abs(row["hc_prob"] - fixture["probability"]), 1e-12)
                self.assertEqual(row["hc_decision"], fixture["decision"])

            with mock.patch.dict(os.environ, {"HYGIENE_SHADOW_CYCLE_ID": "cycle_env"}):
                rows, result = self.logged("--strict", "--shadow-model", model)
                self.assertEqual(result, baseline)
                self.assertEqual({r["cycle_id"] for r in rows}, {"cycle_env"})
                env_probs = [r["hc_prob"] for r in rows]
                rows, result = self.logged("--strict", "--shadow-model", model, "--shadow-cycle-id", "cycle_cli")
                self.assertEqual(result, baseline)
                self.assertEqual({r["cycle_id"] for r in rows}, {"cycle_cli"})
                self.assertEqual([r["hc_prob"] for r in rows], env_probs)

        rows, _ = self.logged()
        self.assertEqual({r["cycle_id"] for r in rows}, {""})
        rows, _ = self.logged("--shadow-model", self.tmp / "absent", "--shadow-cycle-id", "cycle_4")
        self.assertEqual({r["cycle_id"] for r in rows}, {""})
        for row in rows:
            self.assert_null(row)

    def test_cycle_id_fallback_from_model_metadata(self):
        cases = [
            (MODEL, {}, "", s.SIGNAL_KEYS),
            (MODEL, {"signal_keys": list(s.SIGNAL_KEYS)}, "cycle_1", s.SIGNAL_KEYS),
            (MODEL4, {"signal_keys": list(s.ALL_SIGNAL_KEYS)}, "cycle_4", s.ALL_SIGNAL_KEYS),
            (MODEL4, {"cycle_id": "cycle_4"}, "cycle_4", s.ALL_SIGNAL_KEYS),
            (MODEL4, {"metadata": {"cycle": 4}}, "cycle_4", s.ALL_SIGNAL_KEYS),
            (MODEL4, {"metadata": {"features": "unused", "signal_keys": list(s.ALL_SIGNAL_KEYS)}}, "cycle_4", s.ALL_SIGNAL_KEYS),
            (MODEL, {"cycle": {"invalid": True}}, "", s.SIGNAL_KEYS),
        ]
        self.write("note.md", f"please loop in {CANDIDATE} method\n")
        for i, (source, changes, expected, keys) in enumerate(cases):
            with self.subTest(case=i):
                copied = self.modify_model(source, f"model-{i}", changes)
                model = s.ShadowModel(str(copied))
                self.assertEqual(model.signal_keys, keys)
                rows, _ = self.logged("--shadow-model", copied)
                row = self.candidates(rows)[0]
                self.assertEqual(row["cycle_id"], expected)
                self.assertEqual(row["hc_artifact_version"], "v0001")
                text, signals = s.features(
                    f"please loop in {CANDIDATE} method", CANDIDATE, "doc_line", ".md",
                    h.common_allow.ENGLISH, cycle_4=keys == s.ALL_SIGNAL_KEYS,
                )
                self.assertLess(abs(row["hc_prob"] - model.score(text, signals)[0]), 1e-12)

        copied = self.modify_model(MODEL4, "explicit", {})
        rows, _ = self.logged("--shadow-model", copied, "--shadow-cycle-id", "4")
        self.assertEqual(self.candidates(rows)[0]["cycle_id"], "cycle_4")
        expected_model = s.ShadowModel(str(MODEL4))
        text, signals = s.features(
            f"please loop in {CANDIDATE} method", CANDIDATE, "doc_line", ".md",
            h.common_allow.ENGLISH, cycle_4=True,
        )
        self.assertLess(abs(self.candidates(rows)[0]["hc_prob"] - expected_model.score(text, signals)[0]), 1e-12)

    def test_append_to_legacy_shadow_log(self):
        self.write("note.md", f"ask {CANDIDATE} about this\n")
        legacy = {key: None for key in FIELDS if key != "cycle_id"}
        legacy["schema_version"] = s.SCHEMA
        self.log.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        code, _, err = self.run_cli("--shadow-log", self.log, "--shadow-model", MODEL4)
        self.assertEqual(code, 0, err)
        rows = self.rows()
        self.assertEqual(rows[0], legacy)
        self.assertEqual(rows[1]["cycle_id"], "cycle_4")


if __name__ == "__main__":
    unittest.main()
