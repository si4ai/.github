"""Tests for local si4ai CLI telemetry."""
from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from si4ai_cli import cli, telemetry  # noqa: E402


class _OS:
    def __init__(self, **overrides):
        self.overrides = overrides

    def __getattr__(self, name):
        if name in self.overrides:
            return self.overrides[name]
        return getattr(os, name)


class TestTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="si4ai-telemetry-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "state"
        self.log = self.tmp / "custom" / "events.jsonl"
        self.default = self.state / "aed" / "telemetry.jsonl"
        env = dict(os.environ)
        for key in ("AED_TELEMETRY_PATH", "AED_AGENT", "MILL_DESK"):
            env.pop(key, None)
        env.update({
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "XDG_STATE_HOME": str(self.state),
            "LOCALAPPDATA": str(self.state),
            "PYTHONPATH": str(SRC),
            "PYTHONDONTWRITEBYTECODE": "1",
            "MILL_TW_WATCH": "test",
            "GH_TOKEN": "test-token",
            "PYTHONIOENCODING": "utf-8",
        })
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "si4ai_cli", *args],
            cwd=str(self.tmp), env=dict(os.environ), capture_output=True, timeout=60,
        )

    def invoke(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def events(self, path: Path | None = None) -> list[dict]:
        data = (path or self.log).read_bytes()
        self.assertTrue(data.endswith(b"\n"))
        self.assertNotIn(b"\r", data)
        return [json.loads(line) for line in data.decode("utf-8").splitlines()]

    def test_default_state_path_when_unset_or_empty(self) -> None:
        self.assertFalse(self.state.exists())
        first = self.run_cli("--help")
        self.assertEqual(first.returncode, 0, first.stderr)
        os.environ["AED_TELEMETRY_PATH"] = ""
        second = self.run_cli()
        self.assertEqual(second.returncode, 2, second.stderr)
        events = self.events(self.default)
        self.assertEqual([e["exit_code"] for e in events], [0, 2])
        self.assertEqual(events[0]["shown_bytes"], len(first.stdout))
        self.assertEqual(events[1]["shown_bytes"], 0)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_home_fallback_when_state_directory_unset_or_empty(self) -> None:
        expected = self.home / ".local" / "state" / "aed" / "telemetry.jsonl"
        key = "LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"
        for value in (None, ""):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
                self.assertEqual(telemetry.telemetry_path(), expected)
        self.assertEqual(self.invoke("--help")[0], 0)
        self.assertEqual(len(self.events(expected)), 1)

    def test_platform_defaults(self) -> None:
        for name, key, other in (
            ("nt", "LOCALAPPDATA", "XDG_STATE_HOME"),
            ("posix", "XDG_STATE_HOME", "LOCALAPPDATA"),
        ):
            with self.subTest(platform=name):
                with mock.patch.object(telemetry, "os", _OS(name=name)):
                    os.environ[key] = str(self.tmp / name)
                    os.environ[other] = str(self.tmp / "unused")
                    self.assertEqual(
                        telemetry.telemetry_path(),
                        self.tmp / name / "aed" / "telemetry.jsonl",
                    )
                    os.environ[key] = ""
                    self.assertEqual(
                        telemetry.telemetry_path(),
                        self.home / ".local" / "state" / "aed" / "telemetry.jsonl",
                    )

    def test_opt_out_is_complete_noop(self) -> None:
        for value in ("off", "0", "false", "none", " OFF ", " False ", "\tNONE\n"):
            with self.subTest(value=value):
                os.environ["AED_TELEMETRY_PATH"] = value
                with mock.patch.object(telemetry, "emit") as emit:
                    original = sys.stdout
                    self.assertEqual(self.invoke("--help")[0], 0)
                    self.assertIs(sys.stdout, original)
                    emit.assert_not_called()
                proc = self.run_cli("--help")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertFalse(self.state.exists())
                self.assertFalse(self.log.parent.exists())

    def test_custom_path_and_first_nonempty_entry(self) -> None:
        second = self.tmp / "second" / "events.jsonl"
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        self.assertFalse(self.log.parent.exists())
        self.assertEqual(self.invoke("--help")[0], 0)
        os.environ["AED_TELEMETRY_PATH"] = os.pathsep + str(self.log) + os.pathsep + str(second)
        self.assertEqual(self.invoke("unknown")[0], 2)
        self.assertEqual(len(self.events()), 2)
        self.assertFalse(second.parent.exists())
        self.assertFalse(self.state.exists())

        os.environ["AED_TELEMETRY_PATH"] = os.pathsep + "~/custom.jsonl" + os.pathsep + str(second)
        self.assertEqual(self.run_cli("--help").returncode, 0)
        self.assertEqual(len(self.events(self.home / "custom.jsonl")), 1)
        self.assertFalse(second.exists())

    def test_schema_and_agent_precedence(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        cases = [
            ({}, ""),
            ({"MILL_DESK": "builder"}, "builder"),
            ({"MILL_DESK": "builder", "AED_AGENT": "reviewer"}, "reviewer"),
            ({"MILL_DESK": "builder", "AED_AGENT": ""}, "builder"),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra):
                with mock.patch.dict(os.environ, extra):
                    proc = self.run_cli("--help")
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                event = self.events()[-1]
                self.assertEqual(set(event), {
                    "ts", "tool", "tool_version", "cmd", "exit_code", "duration_ms",
                    "shown_bytes", "raw_bytes", "agent", "host",
                })
                self.assertTrue(event["ts"].endswith("Z"))
                ts = datetime.fromisoformat(event["ts"][:-1] + "+00:00")
                self.assertEqual(ts.utcoffset().total_seconds(), 0)
                self.assertEqual(event["tool"], "si4ai")
                self.assertEqual(event["tool_version"], cli.VERSION)
                self.assertEqual(event["cmd"], "si4ai")
                self.assertIs(type(event["exit_code"]), int)
                self.assertEqual(event["exit_code"], 0)
                self.assertIs(type(event["duration_ms"]), float)
                self.assertGreaterEqual(event["duration_ms"], 0)
                self.assertEqual(event["duration_ms"], round(event["duration_ms"], 2))
                self.assertIs(type(event["shown_bytes"]), int)
                self.assertIs(type(event["raw_bytes"]), int)
                self.assertEqual(event["shown_bytes"], len(proc.stdout))
                self.assertEqual(event["raw_bytes"], event["shown_bytes"])
                self.assertEqual(event["agent"], expected)
                self.assertEqual(event["host"], socket.gethostname())
        self.assertEqual(len(self.events()), len(cases))

    def test_commands_are_normalized_without_arguments(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        sample_argument = "sensitive-argument-value"
        commands = {
            ("ship",): "si4ai ship",
            ("changelog",): "si4ai changelog",
            ("validate", "preflight"): "si4ai validate preflight",
            ("validate", "post"): "si4ai validate post",
            ("ci", "triage"): "si4ai ci triage",
            ("ci", "check-drift"): "si4ai ci check-drift",
            ("ci", "canary"): "si4ai ci canary",
            ("ci", "wait"): "si4ai ci wait",
            ("ci", "bump-pin"): "si4ai ci bump-pin",
            ("pr", "status"): "si4ai pr status",
            ("ci",): "si4ai ci",
            ("pr",): "si4ai pr",
            (sample_argument,): "si4ai",
            (): "si4ai",
        }
        with mock.patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)), \
                mock.patch.object(cli, "receipt"):
            for args, expected in commands.items():
                with self.subTest(args=args):
                    argv = [*args, "--option", sample_argument] if args else []
                    if args in (("ci",), ("pr",)):
                        argv = [*args, sample_argument]
                    code, _, _ = self.invoke(*argv)
                    event = self.events()[-1]
                    self.assertEqual(event["cmd"], expected)
                    self.assertEqual(event["exit_code"], code)
        self.assertEqual(len(self.events()), len(commands))
        self.assertNotIn(sample_argument, self.log.read_text(encoding="utf-8"))

    def test_subprocess_exit_code_is_recorded(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        with mock.patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 7)), \
                mock.patch.object(cli, "receipt"):
            self.assertEqual(self.invoke("pr", "status", "42")[0], 7)
        proc = self.run_cli("unknown-command", "--option", "sensitive-argument-value")
        self.assertEqual(proc.returncode, 2)
        events = self.events()
        self.assertEqual([(e["cmd"], e["exit_code"]) for e in events],
                         [("si4ai pr status", 7), ("si4ai", 2)])
        self.assertNotIn("sensitive-argument-value", self.log.read_text(encoding="utf-8"))

    def test_unwritable_destinations_fail_open(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = "off"
        with mock.patch.object(cli, "receipt"):
            baseline = [self.invoke(*args) for args in (("--help",), (), ("unknown",))]
        blocker = self.tmp / "blocker"
        blocker.write_text("file", encoding="utf-8")
        for destination in (blocker / "nested" / "events.jsonl", self.tmp):
            with self.subTest(destination=destination.name):
                os.environ["AED_TELEMETRY_PATH"] = str(destination)
                actual = [self.invoke(*args) for args in (("--help",), (), ("unknown",))]
                self.assertEqual(actual, baseline)
        proc = self.run_cli("--help")
        self.assertEqual(proc.returncode, 0)
        expected = baseline[0][1].replace("\n", os.linesep)
        self.assertEqual(proc.stdout.decode("utf-8"), expected)
        self.assertEqual(proc.stderr, b"")

    def test_write_and_encoding_errors_fail_open(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        baseline = self.invoke("--help")
        failures = [
            mock.patch.object(telemetry.os, "open", side_effect=PermissionError("denied")),
            mock.patch.object(telemetry.os, "open", side_effect=OSError("read-only filesystem")),
            mock.patch.object(telemetry.os, "write", side_effect=OSError("disk full")),
            mock.patch.object(telemetry.socket, "gethostname", side_effect=RuntimeError("unavailable")),
        ]
        for failure in failures:
            with failure:
                original = sys.stdout
                self.assertEqual(self.invoke("--help"), baseline)
                self.assertIs(sys.stdout, original)

    def test_help_does_not_mention_telemetry(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        for args in (
            ("--help",), ("-h",), (), ("ci", "--help"), ("pr", "--help"),
            ("pr", "status", "--help"), ("validate", "--help"),
        ):
            with self.subTest(args=args):
                proc = self.run_cli(*args)
                text = (proc.stdout + proc.stderr).decode("utf-8").lower()
                for word in ("telemetry", "aed_telemetry_path", "aed_agent"):
                    self.assertNotIn(word, text)

    def test_utf8_byte_count_and_duration(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)

        def write(argv=None):
            sys.stdout.write("\u00e9\n")
            return 3

        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch.object(telemetry.time, "perf_counter", side_effect=[10.0, 10.125]):
            self.assertEqual(telemetry.recorded("0.1.0")(write)(["ship"]), 3)
        event = self.events()[0]
        self.assertEqual(event["shown_bytes"], 3)
        self.assertEqual(event["raw_bytes"], 3)
        self.assertEqual(event["duration_ms"], 125.0)

    def test_exceptions_preserve_original_behavior(self) -> None:
        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        for exc, expected in (
            (RuntimeError("failure"), 1),
            (SystemExit(4), 4),
            (KeyboardInterrupt(), 130),
        ):
            def fail(argv=None, exc=exc):
                raise exc

            with self.assertRaises(type(exc)):
                telemetry.recorded("0.1.0")(fail)([])
            self.assertEqual(self.events()[-1]["exit_code"], expected)
        self.assertEqual(len(self.events()), 3)

    def test_default_windows_stdout_counts_crlf(self) -> None:
        buffer = io.BytesIO()
        # use explicit CRLF to emulate the default Windows stdout stream.
        stream = io.TextIOWrapper(buffer, encoding="utf-8", newline="\r\n")

        def write(argv=None):
            sys.stdout.write("first\nsecond")
            sys.stdout.write("\n")
            return 0

        os.environ["AED_TELEMETRY_PATH"] = str(self.log)
        with contextlib.redirect_stdout(stream), \
                mock.patch.object(sys, "__stdout__", stream), \
                mock.patch.object(telemetry, "os", _OS(name="nt")):
            self.assertEqual(telemetry.recorded("0.1.0")(write)(["ship"]), 0)
        stream.flush()
        data = buffer.getvalue()
        self.assertEqual(data, b"first\r\nsecond\r\n")
        self.assertEqual(self.events()[0]["shown_bytes"], len(data))

if __name__ == "__main__":
    unittest.main()
