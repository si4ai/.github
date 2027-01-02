import contextlib
import datetime as dt
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import mine_ux_logs as miner

SNAPSHOT = """import shlex
from pathlib import Path

def local_runs(root, desk, t0, t1):
    d = Path(root) / desk
    commands = dict(line.split("=", 1) for line in (d / "route").read_text().splitlines())
    return [dict(watch_id=p.name[len("route.tw."):-4], t=p.stat().st_mtime - 60,
                 argv=commands[p.name[len("route.tw."):-4]], log=str(p),
                 bytes_out=p.stat().st_size)
            for p in sorted(d.glob("route.tw.tw-*.log"))]

def split_argv(s):
    return shlex.split(s)

def command_word(argv):
    return " ".join(argv[:2])

def read_log(r):
    return Path(r["log"]).read_text()

def backchannel(t0, t1):
    return {}, {d: {"calls": 1} for d in DESKS}

def history_runs(desk, since):
    with open(Path(__file__).with_name("online.txt"), "a") as f:
        f.write(desk + chr(10))
    return [], None
"""


class MineUxLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "project"
        self.home = self.root / "home"
        self.mill = self.home / ".mill"
        self.work.mkdir()
        self.mill.mkdir(parents=True)
        self.snapshot = self.root / "snapshot.py"
        self.snapshot.write_text(SNAPSHOT, encoding="utf-8")
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("UX_MINER_", "GARDENER_", "RCO_", "XDG_CACHE_"))}
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(miner, "HOME", self.home),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        old = os.getcwd()
        os.chdir(self.work)
        self.addCleanup(os.chdir, old)
        self.now = time.time()
        for desk, name in (("gardener", "PermissionError"), ("builder", "ValueError"),
                           ("release", "KeyError")):
            d = self.mill / "office" / desk
            d.mkdir(parents=True)
            (d / "route").write_text("tw-a=rco tests --unknown-option\ntw-b=rco tests\n")
            (d / "route.tw.tw-a.log").write_text(name + ": failed")
            (d / "route.tw.tw-b.log").write_text("ok")
            stamp = dt.datetime.fromtimestamp(self.now - 120, dt.timezone.utc).isoformat()
            (d / "route.tw.runs.json").write_text(json.dumps({
                "tw-a": {"exit_code": 2, "start": stamp},
                "tw-b": {"exit_code": 0, "start": stamp},
            }))
        stamp = dt.datetime.fromtimestamp(self.now - 120, dt.timezone.utc).isoformat()
        (self.mill / "mill-backchannel.log").write_text(
            f"{stamp} desk=gardener verb=todo err=PermissionError\n"
            f"{stamp} desk=builder verb=todo err=ValueError\n")
        shadow = self.work / ".rco" / "shadow"
        shadow.mkdir(parents=True)
        (shadow / "rco_concepts.jsonl").write_text("\n".join(json.dumps(r) for r in (
            {"desk": "gardener", "ts": stamp},
            {"agent": "builder", "ts": stamp},
            {"desk": "release", "ts": stamp},
            {"command": "map"},
            {"desk": "builder", "ts": self.now - 30 * 86400},
        )) + "\n")

    def invoke(self, *args, defaults=True):
        argv = ["--snapshot", str(self.snapshot), "--no-aed"] if defaults else []
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = miner.main(argv + list(args))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def report(self, *args):
        code, out, err = self.invoke("--json", *args)
        self.assertEqual(code, 0, err)
        return json.loads(out)

    def test_defaults_environment_and_cli_precedence(self):
        a = miner.parser().parse_args([])
        self.assertIsNone(a.snapshot)
        self.assertIsNone(a.aed_config)
        self.assertEqual(a.workspace, ".")
        self.assertEqual(Path(a.mill_home), self.mill)
        os.environ.update({
            "GARDENER_SNAPSHOT": str(self.snapshot),
            "UX_MINER_WORKSPACE": str(self.work),
            "UX_MINER_MILL_HOME": str(self.mill),
            "UX_MINER_AED_CONFIG": "custom.toml",
        })
        a = miner.parser().parse_args([])
        self.assertEqual((a.snapshot, a.workspace, a.mill_home, a.aed_config),
                         (str(self.snapshot), str(self.work), str(self.mill), "custom.toml"))
        a = miner.parser().parse_args(["--snapshot", "s", "--workspace", "w",
                                      "--mill-home", "m", "--aed-config", "a"])
        self.assertEqual((a.snapshot, a.workspace, a.mill_home, a.aed_config), ("s", "w", "m", "a"))

    def test_default_run_and_missing_parser(self):
        d = self.report()
        self.assertEqual(d["coverage"]["runs"]["rco"], 6)
        self.assertEqual(d["coverage"]["failures"]["rco"], 3)
        self.assertEqual(d["rco_shadow"]["rows"], 4)
        self.assertEqual(d["rco_shadow"]["untimed_rows"], 1)
        code, _, err = self.invoke(defaults=False)
        self.assertEqual(code, 2)
        self.assertIn("--snapshot PATH", err)
        code, out, _ = self.invoke("--help", defaults=False)
        self.assertEqual(code, 0)
        self.assertIn("--exclude-desk DESK", out)

    def test_excludes_multiple_desks_across_sources(self):
        d = self.report("--exclude-desk", "Gardener", "--exclude-desk", "release", "--online")
        self.assertEqual(d["coverage"]["desks"], {"builder": 2})
        self.assertEqual(d["coverage"]["failures"]["rco"], 1)
        self.assertEqual(d["coverage"]["backchannel_errors"], {"ValueError": 1})
        self.assertEqual(d["coverage"]["mill_backchannel_calls"], 1)
        self.assertEqual(d["rco_shadow"]["rows"], 2)
        self.assertEqual(d["rco_shadow"]["unattributed_rows"], 1)
        self.assertEqual((self.root / "online.txt").read_text().split(), ["builder"])
        code, out, _ = self.invoke("--exclude-desk", "gardener")
        self.assertEqual(code, 0)
        self.assertIn("Excluded desks: gardener", out)

    def test_filters_mixed_and_returned_transcript_runs(self):
        config = self.work / "aed.toml"
        config.write_text("")
        worker = mock.create_autospec(miner.subprocess.Popen, instance=True)
        worker.stdin = mock.create_autospec(io.StringIO(), instance=True)
        worker.returncode = 0
        def record(desk):
            return miner.run(desk, "mill send", self.now - 30, "aed", "aed:" + desk,
                             "mill send: error: required --body-file", 1, ident=desk) | {"wrapped": False}
        stdin = worker.stdin
        worker.communicate.return_value = (json.dumps(
            {"runs": [record("gardener"), record("builder")], "files": 2, "warnings": 0}), "")
        with mock.patch.object(miner, "aed_python", return_value=Path(sys.executable)), \
             mock.patch.object(miner.subprocess, "Popen", return_value=worker):
            code, out, err = self.invoke("--snapshot", str(self.snapshot),
                                        "--exclude-desk", "gardener", "--json", defaults=False)
        self.assertEqual(code, 0, err)
        d = json.loads(out)
        self.assertEqual(d["coverage"]["sources"]["aed"]["mill"], 1)
        self.assertNotIn("gardener", d["coverage"]["desks"])
        request = json.loads(stdin.write.call_args[0][0])
        self.assertEqual(request["exclude_desk"], ["gardener"])
        self.assertEqual(request["config"], "aed.toml")

    def test_live_untimed_shadow_rows_with_filesystem_clock_skew(self):
        shadow = self.work / ".rco" / "shadow" / "rco_concepts.jsonl"
        data = shadow.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        shadow.write_bytes(data)
        now = self.now
        later = now + 0.016
        os.utime(shadow, (later, later))
        with mock.patch.object(miner.time, "time", return_value=now):
            d = self.report()
            self.assertEqual(d["rco_shadow"]["rows"], 4)
            self.assertEqual(d["rco_shadow"]["untimed_rows"], 1)
            excluded = self.report("--exclude-desk", "gardener", "--exclude-desk", "release")
            self.assertEqual(excluded["rco_shadow"]["rows"], 2)
            self.assertEqual(excluded["rco_shadow"]["untimed_rows"], 1)

            until = dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat()
            bounded = self.report("--until", until)
            self.assertEqual(bounded["rco_shadow"]["rows"], 3)
            self.assertEqual(bounded["rco_shadow"]["untimed_rows"], 0)

            old = now - 30 * 86400
            os.utime(shadow, (old, old))
            self.assertEqual(self.report()["rco_shadow"]["rows"], 0)

    def test_preserves_windows_command_paths(self):
        cases = [
            (r"C:\Tools\rco.exe tests", [r"C:\Tools\rco.exe", "tests"]),
            ('"C:\\Program Files\\rco.exe" tests', [r"C:\Program Files\rco.exe", "tests"]),
            (r"'C:\Program Files\rco.exe' tests", [r"C:\Program Files\rco.exe", "tests"]),
            (r"\\server\share\rco.exe tests", [r"\\server\share\rco.exe", "tests"]),
            (r".\rco.exe tests", [r".\rco.exe", "tests"]),
            (r'rco tests --file=C:\Tools\data', ["rco", "tests", r"--file=C:\Tools\data"]),
            (r"rco two\ words", ["rco", "two words"]),
            ('rco "two words"', ["rco", "two words"]),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(miner.split(command), expected)
        for command in (r"C:\Tools\rco.exe tests", '"C:\\Program Files\\rco.exe" tests'):
            self.assertEqual(miner.direct(miner.split(command)), ("rco tests", False))
            self.assertEqual(miner.shell_command(command), ("rco tests", False))

    def test_redacts_secrets_and_personal_data(self):
        private = [
            "person@" + "example.org",
            "/home/" + "person/file",
            "/Users/" + "person/file",
            "C:\\Users\\" + "person\\file",
            ".".join(["192", "0", "2", "10"]),
            "2001:db8::1",
            "hidden-password",
            "hidden-token",
            "hidden-cookie",
            "ghp_" + "a" * 20,
        ]
        message = (
            f"ValueError: {private[0]} {private[1]} {private[2]} {private[3]} "
            f"{private[4]} {private[5]} password={private[6]} token={private[7]} {private[9]}"
        )
        (self.mill / "office" / "builder" / "route.tw.tw-a.log").write_text(message)
        for flag in ([], ["--json"]):
            code, out, err = self.invoke(*flag)
            self.assertEqual(code, 0, err)
            for value in private:
                self.assertNotIn(value, out)
        self.assertNotIn(private[8], miner.scrub("cookie: session=" + private[8]))
        self.assertNotIn("hidden", miner.scrub(
            "-----" + "BEGIN PRIVATE KEY-----" + chr(10) + "hidden" + chr(10) + "-----" + "END PRIVATE KEY-----"))
        self.assertEqual(miner.scrub("rco: unrecognized arguments: --base"),
                         "rco: unrecognized arguments: --base")
        self.assertEqual(miner.scrub("2027-01-01T12:30:40+00:00"), "2027-01-01T12:30:40+00:00")

    def test_markdown_stays_compact(self):
        d = self.mill / "office" / "builder"
        routes = (d / "route").read_text()
        meta = json.loads((d / "route.tw.runs.json").read_text())
        for i in range(40):
            wid = f"tw-{i+10:x}"
            routes += f"{wid}=mill unknown-{chr(97+i%26)}{chr(97+i//26)}\n"
            (d / f"route.tw.{wid}.log").write_text("ValueError: " + "failure " * 100)
            meta[wid] = {"exit_code": 1}
        (d / "route").write_text(routes)
        (d / "route.tw.runs.json").write_text(json.dumps(meta))
        code, out, err = self.invoke("--top", "100")
        self.assertEqual(code, 0, err)
        self.assertLessEqual(len(out.splitlines()), 80)
        self.assertLessEqual(len(out.encode()), 4000)


if __name__ == "__main__":
    unittest.main()
