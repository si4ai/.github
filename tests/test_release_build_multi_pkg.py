"""Optional multi-package inputs for the shared release build.

Standard library only, for the windows fixtures job.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_shared_release import BASH, BUILD, ROOT, block, keys_at, step_run, text  # noqa: E402


def steps():
    body = text(BUILD).split("    steps:\n", 1)[1]
    return [p for p in re.split(r"(?m)^(?=      - )", body) if p.startswith("      - ")]


def named(name):
    for step in steps():
        if step.splitlines()[0] == "      - name: " + name:
            return step
    raise AssertionError("no step named " + name)


def upload():
    found = [s for s in steps() if "actions/upload-artifact@" in s]
    assert len(found) == 1
    return found[0]


def expr(key):
    return "$" + "{{ inputs." + key + " }}"


class ReleaseBuildInputs(unittest.TestCase):
    def test_new_inputs_are_optional_strings_with_compatible_defaults(self):
        src = block(block(block(text(BUILD), "on", 0), "workflow_call", 2), "inputs", 4)
        for key, default in (("pre_build_command", '""'), ("build_dir", '"."'), ("artifact_name", '"dist"')):
            with self.subTest(key=key):
                self.assertIn(key, keys_at(src, 6))
                decl = block(src, key, 6)
                self.assertIn("        type: string", decl)
                self.assertIn("        required: false", decl)
                self.assertIn("        default: " + default, decl)

    def test_default_steps_keep_the_existing_build_and_checks(self):
        src = text(BUILD)
        build = named("Build sdist and wheel")
        self.assertIn("        if: inputs.dist_source == 'build' && inputs.build_dir == '.'", build)
        for name in ("Pre-build command", "Build sdist and wheel", "Build sdist and wheel from build_dir"):
            self.assertIn("        if: inputs.dist_source == 'build'", named(name))
        self.assertIn("        run: " + expr("build_command"), build)
        self.assertIn("        default: python -m build --outdir dist .", src)
        meta = named("Package metadata is present")
        self.assertIn("        if: inputs.require_pyproject && inputs.build_dir == '.'", meta)
        self.assertIn("if [ ! -f pyproject.toml ]; then", meta)
        self.assertIn("      - run: python -m twine check --strict dist/*", src)
        download = named("download the dist ci built")
        self.assertIn("          name: " + expr("dist_artifact"), download)
        self.assertIn("          path: dist/", download)

    def test_multi_package_inputs_use_env_and_named_artifact(self):
        all_steps = steps()
        pre = named("Pre-build command")
        meta = named("subdirectory package metadata is present")
        build = named("Build sdist and wheel from build_dir")
        self.assertIn("        if: inputs.dist_source == 'build' && inputs.pre_build_command != ''", pre)
        self.assertIn("          PRE_BUILD_COMMAND: " + expr("pre_build_command"), pre)
        self.assertIn('"$PRE_BUILD_COMMAND"', pre)
        self.assertIn("        if: inputs.require_pyproject && inputs.build_dir != '.'", meta)
        self.assertIn('"$BUILD_DIR/pyproject.toml"', meta)
        self.assertIn(
            "        if: inputs.dist_source == 'build' && inputs.build_dir != '.' && "
            "inputs.build_command == 'python -m build --outdir dist .'",
            build,
        )
        self.assertIn('python -m build --outdir dist "$BUILD_DIR"', build)
        for step in (pre, meta, build):
            self.assertIn("          BUILD_DIR: " + expr("build_dir"), step)
        self.assertLess(all_steps.index(pre), all_steps.index(meta))
        self.assertLess(all_steps.index(meta), all_steps.index(build))
        for step in all_steps:
            run = step.split("        run:", 1)[1] if "        run:" in step else ""
            for key in ("pre_build_command", "build_dir", "artifact_name"):
                self.assertNotIn(expr(key), run)
        up = upload()
        self.assertIn("          name: " + expr("artifact_name"), up)
        self.assertIn("          path: dist/", up)
        self.assertIn("          if-no-files-found: error", up)
        self.assertIn(
            "inputs.upload_artifact == 'always' || (inputs.upload_artifact == 'tag' && "
            "github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v'))",
            up,
        )

    @unittest.skipUnless(shutil.which("actionlint"), "actionlint not installed")
    def test_actionlint_release_build(self):
        proc = subprocess.run(
            ["actionlint", str(BUILD.relative_to(ROOT))],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        # older actionlint releases do not know these job context properties.
        diagnostics = [
            line for line in (proc.stdout + proc.stderr).splitlines()
            if re.search(r":[0-9]+:[0-9]+:", line)
        ]
        errors = [
            line for line in diagnostics
            if not re.search(r'property "workflow_(repository|sha)" is not defined', line)
        ]
        self.assertEqual(errors, [], proc.stdout + proc.stderr)
        if proc.returncode and not diagnostics:
            self.fail(proc.stdout + proc.stderr or "actionlint failed")


@unittest.skipUnless(BASH, "bash needed")
class ReleaseBuildExecution(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        fake = self.work / "fakebin"
        fake.mkdir()
        py = fake / "python"
        py.write_bytes(
            b'#!/usr/bin/env bash\n'
            b'printf "python" >> calls.log\n'
            b'printf " <%s>" "$@" >> calls.log\n'
            b'printf "\\n" >> calls.log\n'
            b'mkdir -p dist\n'
        )
        py.chmod(0o755)

    def run_script(self, script, **env):
        environment = dict(os.environ, BUILD_DIR=".", ARTIFACT_NAME="dist")
        environment.update(env)
        (self.work / "step.sh").write_bytes(
            ('export PATH="$PWD/fakebin:$PATH"' + "\n" + script).encode("utf-8")
        )
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-eo", "pipefail", "step.sh"],
            cwd=self.work, env=environment, capture_output=True, text=True,
        )

    def run_named(self, name, **env):
        return self.run_script(step_run(text(BUILD), name), **env)

    def calls(self):
        p = self.work / "calls.log"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def test_default_and_custom_build_commands(self):
        (self.work / "pyproject.toml").write_text("", encoding="utf-8")
        r = self.run_named("Package metadata is present")
        self.assertEqual(r.returncode, 0, r.stderr)
        src = block(block(block(text(BUILD), "on", 0), "workflow_call", 2), "inputs", 4)
        command = re.search(r"(?m)^        default: (.*)$", block(src, "build_command", 6)).group(1)
        r = self.run_script(command)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_script("python -m build --no-isolation")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            self.calls(),
            "python <-m> <build> <--outdir> <dist> <.>\npython <-m> <build> <--no-isolation>\n",
        )

    def test_missing_root_metadata_still_fails(self):
        self.assertEqual(self.run_named("Package metadata is present").returncode, 1)

    def test_prebuild_creates_subdirectory_then_builds_it_into_dist(self):
        pre = "printf 'pre\\n' >> calls.log\nmkdir -p \"$BUILD_DIR\"\ntouch \"$BUILD_DIR/pyproject.toml\"\n"
        r = self.run_named("validate multi-package inputs", BUILD_DIR="runtime_pkg", ARTIFACT_NAME="dist-runtime")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_named("Pre-build command", BUILD_DIR="runtime_pkg", PRE_BUILD_COMMAND=pre)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_named("subdirectory package metadata is present", BUILD_DIR="runtime_pkg")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.run_named("Build sdist and wheel from build_dir", BUILD_DIR="runtime_pkg")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.calls(), "pre\npython <-m> <build> <--outdir> <dist> <runtime_pkg>\n")
        self.assertTrue((self.work / "dist").is_dir())

    def test_directory_is_one_literal_argument(self):
        directory = "runtime pkg; touch injected"
        (self.work / directory).mkdir()
        r = self.run_named("validate multi-package inputs", BUILD_DIR=directory)
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_named("Build sdist and wheel from build_dir", BUILD_DIR=directory)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), "python <-m> <build> <--outdir> <dist> <" + directory + ">\n")
        self.assertFalse((self.work / "injected").exists())

    def test_failed_prebuild_returns_failure(self):
        r = self.run_named("Pre-build command", PRE_BUILD_COMMAND="false\nprintf 'later' >> calls.log")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.calls(), "")

    def test_subdirectory_metadata_does_not_fall_back_to_root(self):
        (self.work / "pyproject.toml").write_text("", encoding="utf-8")
        r = self.run_named("subdirectory package metadata is present", BUILD_DIR="runtime_pkg")
        self.assertEqual(r.returncode, 1)

    def test_invalid_names_and_directories_are_refused(self):
        for env in (
            {"ARTIFACT_NAME": ""}, {"ARTIFACT_NAME": "../dist"}, {"ARTIFACT_NAME": "a b"},
            {"BUILD_DIR": ""}, {"BUILD_DIR": "/absolute"}, {"BUILD_DIR": ".."},
            {"BUILD_DIR": "pkg/../.."}, {"BUILD_DIR": "--help"},
        ):
            with self.subTest(env=env):
                self.assertEqual(self.run_named("validate multi-package inputs", **env).returncode, 2)

    def test_conflicting_custom_build_is_refused(self):
        step = named("Refuse a custom build_command with build_dir")
        self.assertIn(
            "inputs.dist_source == 'build' && inputs.build_dir != '.' && "
            "inputs.build_command != 'python -m build --outdir dist .'",
            step,
        )
        self.assertEqual(self.run_named("Refuse a custom build_command with build_dir").returncode, 2)

    def test_both_version_checks_read_the_common_dist_directory(self):
        dist = self.work / "dist"
        dist.mkdir()
        for version in ("1.0.0", "2.0.0"):
            for p in dist.iterdir():
                p.unlink()
            with zipfile.ZipFile(dist / ("pkg-" + version + "-py3-none-any.whl"), "w") as z:
                z.writestr("pkg-" + version + ".dist-info/METADATA",
                           "Metadata-Version: 2.1\nName: pkg\nVersion: " + version + "\n")
            (dist / ("pkg-" + version + ".tar.gz")).write_bytes(b"")
            for mode in ("files", "metadata"):
                with self.subTest(version=version, mode=mode):
                    r = self.run_named("tag matches the built version", REF_NAME="v1.0.0",
                                       DIST_NAME="pkg", VERSION_CHECK=mode, BUILD_DIR="runtime_pkg")
                    if version == "1.0.0":
                        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                    else:
                        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
