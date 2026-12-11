"""tools/check_pack.py pack profile: the-mill by default, another product by env.

The shared pack.yml and release_verify.yml set SI4AI_PACK_* from their
inputs. These pin what each profile allows in the wheel and the sdist and
how a pack member maps back to a tracked repo path.
"""
from __future__ import annotations

import io
import os
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tools"))

import check_pack as cp  # noqa: E402


def _wheel(path: Path, names: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for n, b in names.items():
            zf.writestr(n, b)
    return path


def _sdist(path: Path, names: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for n, b in names.items():
            info = tarfile.TarInfo(n)
            info.size = len(b)
            tf.addfile(info, io.BytesIO(b))
    return path


class Profile(unittest.TestCase):
    def tearDown(self) -> None:
        cp.configure("", (), "", ())

    def test_default_is_the_mill(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            for k in (cp.PACK_DIST_ENV, cp.PACK_PACKAGES_ENV, cp.PACK_SRC_ENV, cp.PACK_SDIST_EXTRA_ENV):
                os.environ.pop(k, None)
            cp.configure()
        self.assertTrue(cp.IS_MILL)
        self.assertEqual(cp.PACK_PACKAGES, ("agent_coord",))
        self.assertTrue(cp._allowlisted("agent_coord/x.py", "wheel"))
        self.assertTrue(cp._allowlisted("the_mill-1.0.dist-info/METADATA", "wheel"))
        self.assertTrue(cp._allowlisted("the_mill-1.0.data/data/share/the-mill/docs/a.md", "wheel"))
        self.assertFalse(cp._allowlisted("rco/x.py", "wheel"))
        self.assertTrue(cp._allowlisted("the_mill-1.0/build_backend/mill_build.py", "sdist"))
        self.assertTrue(cp._allowlisted("the_mill-1.0/the_mill.egg-info/PKG-INFO", "sdist"))
        self.assertFalse(cp._allowlisted("the_mill-1.0/tools/x.py", "sdist"))
        self.assertEqual(cp.pack_member_repo_path("agent_coord/x.py", "wheel"), "agent_coord/x.py")
        self.assertIsNone(cp.pack_member_repo_path("the_mill-1.0/the_mill.egg-info/PKG-INFO", "sdist"))
        self.assertTrue(cp._under_agent_coord("the_mill-1.0/agent_coord/a.py", "sdist"))

    def test_env_sets_a_src_layout_product(self) -> None:
        env = {
            cp.PACK_DIST_ENV: "repo-context-optimizer",
            cp.PACK_PACKAGES_ENV: "rco",
            cp.PACK_SRC_ENV: "src",
            cp.PACK_SDIST_EXTRA_ENV: ".gitignore, ci/",
        }
        with mock.patch.dict(os.environ, env):
            cp.configure()
        self.assertFalse(cp.IS_MILL)
        self.assertEqual(cp.PACK_DIST, "repo_context_optimizer")
        self.assertTrue(cp._allowlisted("rco/cli.py", "wheel"))
        self.assertTrue(cp._allowlisted("repo_context_optimizer-0.2.5.dist-info/RECORD", "wheel"))
        self.assertFalse(cp._allowlisted("agent_coord/x.py", "wheel"))
        root = "repo_context_optimizer-0.2.5/"
        for ok in ("src/rco/cli.py", "src", "src/repo_context_optimizer.egg-info/PKG-INFO",
                   "tests/test_cli.py", "docs/a.md", "LICENSE", ".gitignore", "ci/gate.toml"):
            with self.subTest(ok=ok):
                self.assertTrue(cp._allowlisted(root + ok, "sdist"))
        for bad in ("tools/x.py", "build_backend/mill_build.py", "src/other/x.py", "agent_coord/a.py"):
            with self.subTest(bad=bad):
                self.assertFalse(cp._allowlisted(root + bad, "sdist"))
        self.assertEqual(cp.pack_member_repo_path("rco/cli.py", "wheel"), "src/rco/cli.py")
        self.assertEqual(cp.pack_member_repo_path(root + "src/rco/cli.py", "sdist"), "src/rco/cli.py")
        self.assertIsNone(cp.pack_member_repo_path(root + "src/repo_context_optimizer.egg-info/SOURCES.txt", "sdist"))
        self.assertTrue(cp._packaged_path("src/rco/cli.py"))
        self.assertFalse(cp._packaged_path("build_backend/x.py"))
        self.assertEqual(cp._package_of(root + "src/rco/a.py", "sdist"), "rco")
        self.assertIsNone(cp._package_of(root + "tests/a.py", "sdist"))

    def test_packages_default_to_the_dist_name(self) -> None:
        cp.configure("md2xarticle", (), "src", ())
        self.assertEqual(cp.PACK_PACKAGES, ("md2xarticle",))
        self.assertTrue(cp._allowlisted("md2xarticle-0.1.2/src/md2xarticle/cli.py", "sdist"))
        self.assertFalse(cp._allowlisted("md2xarticle-0.1.2/.gitignore", "sdist"))

    def test_scan_artifact_flags_by_profile(self) -> None:
        cp.configure("md2xarticle", (), "src", (".gitignore",))
        with tempfile.TemporaryDirectory() as d:
            whl = _wheel(Path(d) / "md2xarticle-0.1.2-py3-none-any.whl", {
                "md2xarticle/__init__.py": b"__version__ = '0.1.2'\n",
                "md2xarticle/blob.dll": b"MZ",
                "md2xarticle-0.1.2.dist-info/METADATA": b"Name: md2xarticle\n",
                "stray/x.py": b"",
            })
            fails, _ = cp.scan_artifact(whl, "wheel")
            self.assertIn("surprise binary under md2xarticle/: md2xarticle/blob.dll", fails)
            self.assertIn("path outside allowlist: stray/x.py", fails)
            self.assertEqual(len(fails), 2)
            sd = _sdist(Path(d) / "md2xarticle-0.1.2.tar.gz", {
                "md2xarticle-0.1.2/.gitignore": b"dist/\n",
                "md2xarticle-0.1.2/src/md2xarticle/__init__.py": b"",
                "md2xarticle-0.1.2/src/md2xarticle/__pycache__/a.pyc": b"",
            })
            fails, _ = cp.scan_artifact(sd, "sdist")
            self.assertEqual(fails, ["bytecode/cache path: md2xarticle-0.1.2/src/md2xarticle/__pycache__/a.pyc"])


if __name__ == "__main__":
    unittest.main()
