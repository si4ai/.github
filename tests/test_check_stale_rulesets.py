"""Unit tests for tools/check_stale_rulesets.py."""
from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import check_stale_rulesets as csr  # noqa: E402

REPO = "si4ai/example"


class FakeApi:
    def __init__(
        self,
        *,
        rulesets: list[dict],
        branches: set[str] | None = None,
        closed_folds: dict[str, list[dict]] | None = None,
        open_prs: dict[str, list[dict]] | None = None,
        tags: set[str] | None = None,
        compares: dict[str, dict] | None = None,
    ) -> None:
        self.rulesets = rulesets
        self.branches = branches or set()
        self.closed_folds = closed_folds or {}
        self.open_prs = open_prs or {}
        self.tags = tags or set()
        self.compares = compares or {}

    def __call__(self, method: str, path: str, body: dict | None) -> object:
        assert method == "GET", method
        if "/rulesets?" in path:
            return list(self.rulesets)
        if "/branches/" in path:
            branch = path.split("/branches/", 1)[1].replace("%2F", "/")
            if branch not in self.branches:
                raise csr.NotFoundError(path)
            return {"name": branch}
        if "/pulls?state=closed" in path:
            head = path.split("head=", 1)[1].split("&", 1)[0].replace("%3A", ":").replace("%2F", "/")
            branch = head.split(":", 1)[1]
            return list(self.closed_folds.get(branch, []))
        if "/pulls?state=open" in path:
            branch = path.split("base=", 1)[1].split("&", 1)[0].replace("%2F", "/")
            return list(self.open_prs.get(branch, []))
        if "/git/ref/tags/" in path:
            tag = path.split("/git/ref/tags/", 1)[1]
            if tag not in self.tags:
                raise csr.NotFoundError(path)
            return {"ref": "refs/tags/" + tag}
        if "/compare/main..." in path:
            branch = path.split("/compare/main...", 1)[1].replace("%2F", "/")
            return dict(self.compares.get(branch, {"ahead_by": 0, "behind_by": 0}))
        raise AssertionError(path)


class StaleRulesets(unittest.TestCase):
    def test_detects_deleted_folded_tagged_and_behind_rulesets(self) -> None:
        api = FakeApi(
            rulesets=[
                {"id": 1, "name": "main protection", "target": "branch"},
                {"id": 10, "name": "merge queue release/0.2.0", "target": "branch"},
                {"id": 11, "name": "merge queue release/0.2.4", "target": "branch"},
                {"id": 12, "name": "merge queue release/0.2.6", "target": "branch"},
                {"id": 13, "name": "merge queue release/0.3.3", "target": "branch"},
                {"id": 14, "name": "merge queue release/0.3.4", "target": "branch"},
                {"id": 15, "name": "merge queue release/0.3.5", "target": "branch"},
            ],
            branches={"release/0.2.4", "release/0.2.6", "release/0.3.3", "release/0.3.4", "release/0.3.5"},
            closed_folds={"release/0.2.6": [{"number": 99, "merged_at": "2026-12-18T00:00:00Z"}]},
            open_prs={"release/0.3.5": [{"number": 105}]},
            tags={"v0.3.3"},
            compares={
                "release/0.2.4": {"ahead_by": 0, "behind_by": 163},
                "release/0.3.4": {"ahead_by": 0, "behind_by": 0},
            },
        )
        stale = csr.find_stale_rulesets(api, REPO)
        by_id = {item["id"]: item for item in stale}
        self.assertEqual(set(by_id), {10, 11, 12, 13})
        self.assertIn("does not exist", by_id[10]["reason"])
        self.assertIn("behind_by=163", by_id[11]["reason"])
        self.assertIn("fold PR #99", by_id[12]["reason"])
        self.assertIn("tag v0.3.3", by_id[13]["reason"])

    def test_cli_exit_codes_and_json_output(self) -> None:
        clean_api = FakeApi(
            rulesets=[{"id": 20, "name": "merge queue release/0.3.4", "target": "branch"}],
            branches={"release/0.3.4"},
            compares={"release/0.3.4": {"ahead_by": 0, "behind_by": 0}},
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = csr.main(["--repo", REPO], api=clean_api, env={})
        self.assertEqual(rc, 0)
        self.assertIn("0 across 1 repo", buf.getvalue())

        stale_api = FakeApi(
            rulesets=[{"id": 21, "name": "merge queue release/0.2.4", "target": "branch"}],
            branches=set(),
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = csr.main(["--repo", REPO, "--json"], api=stale_api, env={})
        self.assertEqual(rc, 1)
        data = json.loads(buf.getvalue())
        self.assertEqual(len(data), 1)
        self.assertEqual(data[0]["id"], 21)


if __name__ == "__main__":
    unittest.main()
