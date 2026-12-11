"""Fixture checks for tools/release_queue.py, the per-release merge queue.

Run: python3 -m unittest discover -s tests -v

No network. The API is a fake that serves ruleset responses recorded from
repo-context-optimizer (tests/fixtures/release_queue) and records every
write, so each test can say exactly which calls were made.
"""
from __future__ import annotations

import copy
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))
import release_queue as rq  # noqa: E402

FX = ROOT / "tests" / "fixtures" / "release_queue"
REPO = "si4ai/repo-context-optimizer"


def load(name: str):
    return json.loads((FX / name).read_text(encoding="utf-8"))


class FakeApi:
    """Serves the recorded list and details; records every write call."""

    def __init__(self, details: dict | None = None, listing: list | None = None):
        self.listing = copy.deepcopy(listing if listing is not None else load("rulesets_list.json"))
        self.details = {}
        for p in FX.glob("ruleset_*.json"):
            d = json.loads(p.read_text(encoding="utf-8"))
            self.details[d["id"]] = d
        if details:
            self.details.update(details)
        self.writes: list[tuple[str, str, object]] = []
        self.reads: list[str] = []

    def __call__(self, method: str, path: str, body):
        if method == "GET":
            self.reads.append(path)
            if path.startswith(f"/repos/{REPO}/rulesets?"):
                return self.listing if "page=1" in path else []
            m = re.fullmatch(rf"/repos/{REPO}/rulesets/(\d+)", path)
            if m:
                return self.details[int(m.group(1))]
            raise AssertionError(path)
        self.writes.append((method, path, body))
        return {"id": 99} if method == "POST" else None


def logs():
    out: list[str] = []
    return out, out.append


def event(**kw):
    return kw


def pr_event(merged=True, base="main", head="release/0.2.3", head_repo=REPO, action="closed"):
    return {"action": action, "pull_request": {
        "merged": merged,
        "base": {"ref": base},
        "head": {"ref": head, "repo": {"full_name": head_repo}},
    }}


class PlanTests(unittest.TestCase):
    def plan(self, name, ev):
        return rq.plan(name, ev, REPO)[:2]

    def test_create_release_branch_ensures(self):
        self.assertEqual(self.plan("create", {"ref_type": "branch", "ref": "release/0.2.5"}), ("ensure", "release/0.2.5"))

    def test_create_ignores_tags_and_other_branches(self):
        for ev in (
            {"ref_type": "tag", "ref": "release/0.2.5"},
            {"ref_type": "branch", "ref": "main"},
            {"ref_type": "branch", "ref": "releases/0.2.5"},
            {"ref_type": "branch", "ref": "release/"},
            {"ref_type": "branch", "ref": "release/0.2/x"},
            {"ref_type": "branch", "ref": "release/**"},
            {"ref_type": "branch", "ref": "release/0.2.*"},
            {"ref_type": "branch", "ref": "release/ 0.2"},
            {"ref_type": "branch", "ref": "release/0.2\n"},
        ):
            self.assertEqual(self.plan("create", ev)[0], "none", ev)

    def test_delete_release_branch_cleans_up(self):
        self.assertEqual(self.plan("delete", {"ref_type": "branch", "ref": "release/0.2.3"}), ("cleanup", "release/0.2.3"))
        self.assertEqual(self.plan("delete", {"ref_type": "tag", "ref": "release/0.2.3"})[0], "none")

    def test_fold_is_a_merged_release_pr_into_main(self):
        self.assertEqual(self.plan("pull_request", pr_event()), ("cleanup", "release/0.2.3"))

    def test_fold_needs_merged_main_release_head_same_repo(self):
        for ev in (
            pr_event(merged=False),
            pr_event(base="release/0.2.4"),
            pr_event(base="develop"),
            pr_event(head="card/1485"),
            pr_event(head="release/0.2.*"),
            pr_event(head_repo="someone/fork"),
            pr_event(action="opened"),
            {"action": "closed"},
        ):
            self.assertEqual(self.plan("pull_request", ev)[0], "none", ev)

    def test_other_events_do_nothing(self):
        for name in ("push", "schedule", "merge_group", "workflow_dispatch"):
            self.assertEqual(self.plan(name, {"ref_type": "branch", "ref": "release/0.2.5"})[0], "none")


class EnsureTests(unittest.TestCase):
    def test_creates_the_queue_ruleset_for_a_new_release(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.ensure(api, REPO, "release/0.2.5", False, log), "created")
        self.assertEqual(len(api.writes), 1)
        method, path, body = api.writes[0]
        self.assertEqual((method, path), ("POST", f"/repos/{REPO}/rulesets"))
        self.assertEqual(body["name"], "merge queue release/0.2.5")
        self.assertEqual(body["conditions"], {"ref_name": {"include": ["refs/heads/release/0.2.5"], "exclude": []}})
        self.assertEqual(body["target"], "branch")
        self.assertEqual(body["enforcement"], "active")
        self.assertTrue(any(line.startswith("created:") for line in out))

    def test_body_matches_the_hand_made_release_0_2_3_ruleset(self):
        body = rq.build_ruleset("release/0.2.3")
        ref = load("ruleset_28800429.json")
        self.assertEqual(body["rules"], ref["rules"])
        self.assertEqual(body["bypass_actors"], ref["bypass_actors"])
        self.assertEqual(body["conditions"], ref["conditions"])
        self.assertEqual((body["name"], body["target"], body["enforcement"]), (ref["name"], ref["target"], ref["enforcement"]))

    def test_existing_name_is_a_skip_with_no_write(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.ensure(api, REPO, "release/0.2.4", False, log), "exists")
        self.assertEqual(api.writes, [])
        self.assertTrue(out[0].startswith("skip:") and "29211486" in out[0])

    def test_a_ruleset_with_another_name_on_the_same_ref_is_a_skip(self):
        other = copy.deepcopy(load("ruleset_29211486.json"))
        other.update(id=555, name="my own queue")
        listing = load("rulesets_list.json")
        listing = [r for r in listing if r["id"] != 29211486]
        listing.append({"id": 555, "name": "my own queue", "target": "branch"})
        api = FakeApi({555: other}, listing)
        out, log = logs()
        self.assertEqual(rq.ensure(api, REPO, "release/0.2.4", False, log), "exists")
        self.assertEqual(api.writes, [])
        self.assertIn("555", out[0])

    def test_twice_in_a_row_writes_once(self):
        api = FakeApi()
        rq.ensure(api, REPO, "release/0.2.5", False, lambda m: None)
        made = api.writes[0][2]
        api.listing.append({"id": 99, "name": made["name"], "target": "branch"})
        api.details[99] = dict(made, id=99)
        rq.ensure(api, REPO, "release/0.2.5", False, lambda m: None)
        self.assertEqual(len(api.writes), 1)

    def test_dry_run_prints_the_call_and_writes_nothing(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.ensure(api, REPO, "release/0.2.5", True, log), "would-create")
        self.assertEqual(api.writes, [])
        self.assertIn(f"dry-run: would POST /repos/{REPO}/rulesets", out[0])
        self.assertIn("merge queue release/0.2.5", out[1])

    def test_refuses_a_name_that_is_not_one_release_branch(self):
        for bad in ("main", "release/**", "release/0.2/x", "release/", "refs/heads/release/0.2.5"):
            with self.assertRaises(ValueError):
                rq.ensure(FakeApi(), REPO, bad, False, lambda m: None)


class CleanupTests(unittest.TestCase):
    def test_deletes_exactly_the_matching_queue_ruleset(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, log), "deleted")
        self.assertEqual(api.writes, [("DELETE", f"/repos/{REPO}/rulesets/28800429", None)])
        self.assertTrue(out[0].startswith("deleted:"))

    def test_never_deletes_a_wildcard_default_or_other_release_ruleset(self):
        for branch in ("release/0.1.9", "release/0.2.0", "release/0.2.1", "release/0.2.2", "release/0.2.3", "release/0.2.4"):
            api = FakeApi()
            rq.cleanup(api, REPO, branch, False, lambda m: None)
            ids = [int(p.rsplit("/", 1)[1]) for _, p, _ in api.writes]
            self.assertEqual(len(ids), 1, branch)
            self.assertNotIn(ids[0], (27083226, 28377994))

    def test_no_ruleset_for_the_branch_is_a_skip(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.cleanup(api, REPO, "release/9.9.9", False, log), "absent")
        self.assertEqual(api.writes, [])
        self.assertTrue(out[0].startswith("skip:"))

    def test_name_match_with_an_extra_rule_is_left_alone(self):
        d = copy.deepcopy(load("ruleset_28800429.json"))
        d["rules"].append({"type": "deletion"})
        api = FakeApi({28800429: d})
        out, log = logs()
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, log), "kept")
        self.assertEqual(api.writes, [])
        self.assertIn("left alone", out[0])

    def test_name_match_with_a_different_rule_type_is_left_alone(self):
        d = copy.deepcopy(load("ruleset_28800429.json"))
        d["rules"] = [{"type": "deletion"}]
        api = FakeApi({28800429: d})
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, lambda m: None), "kept")
        self.assertEqual(api.writes, [])

    def test_name_match_on_a_different_ref_is_left_alone(self):
        d = copy.deepcopy(load("ruleset_28800429.json"))
        d["conditions"]["ref_name"]["include"] = ["refs/heads/release/**"]
        api = FakeApi({28800429: d})
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, lambda m: None), "kept")
        self.assertEqual(api.writes, [])

    def test_name_match_that_is_not_a_branch_ruleset_is_left_alone(self):
        for target in ("tag", "push", None):
            d = copy.deepcopy(load("ruleset_28800429.json"))
            if target is None:
                d.pop("target")
            else:
                d["target"] = target
            api = FakeApi({28800429: d})
            self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, lambda m: None), "kept", target)
            self.assertEqual(api.writes, [], target)

    def test_name_match_from_the_organization_is_left_alone(self):
        for source_type in ("Organization", None):
            d = copy.deepcopy(load("ruleset_28800429.json"))
            if source_type is None:
                d.pop("source_type")
            else:
                d["source_type"] = source_type
            api = FakeApi({28800429: d})
            self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, lambda m: None), "kept", source_type)
            self.assertEqual(api.writes, [], source_type)

    def test_a_similar_name_is_not_a_match(self):
        listing = load("rulesets_list.json")
        for r in listing:
            if r["id"] == 28800429:
                r["name"] = "merge queue release/0.2.3 "
        api = FakeApi(listing=listing)
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", False, lambda m: None), "absent")
        self.assertEqual(api.writes, [])

    def test_dry_run_prints_the_delete_and_makes_none(self):
        api = FakeApi()
        out, log = logs()
        self.assertEqual(rq.cleanup(api, REPO, "release/0.2.3", True, log), "would-delete")
        self.assertEqual(api.writes, [])
        self.assertIn("would DELETE", out[0])

    def test_refuses_a_name_that_is_not_one_release_branch(self):
        for bad in ("main", "release/**", "release/0.2.*"):
            with self.assertRaises(ValueError):
                rq.cleanup(FakeApi(), REPO, bad, False, lambda m: None)


class CliTests(unittest.TestCase):
    def test_plan_writes_the_step_outputs(self):
        with tempfile.TemporaryDirectory() as d:
            ev = Path(d, "event.json")
            ev.write_text(json.dumps(pr_event()), encoding="utf-8")
            out = Path(d, "out")
            rc = rq.main(["plan", "--event-name", "pull_request", "--event-path", str(ev),
                          "--repo", REPO, "--github-output", str(out)])
            self.assertEqual(rc, 0)
            self.assertEqual(out.read_text(encoding="utf-8"), "action=cleanup\nbranch=release/0.2.3\n")
            ev.write_text(json.dumps({"ref_type": "branch", "ref": "feature/x"}), encoding="utf-8")
            out.unlink()
            rq.main(["plan", "--event-name", "create", "--event-path", str(ev),
                     "--repo", REPO, "--github-output", str(out)])
            self.assertEqual(out.read_text(encoding="utf-8"), "action=none\nbranch=\n")

    def test_apply_dry_run_on_an_existing_release_skips(self):
        api = FakeApi()
        rc = rq.main(["apply", "--repo", REPO, "--action", "ensure", "--branch", "release/0.2.4", "--dry-run"], api=api)
        self.assertEqual(rc, 0)
        self.assertEqual(api.writes, [])

    def test_an_api_failure_exits_1(self):
        def boom(method, path, body):
            raise RuntimeError("GET failed: HTTP 403")
        self.assertEqual(rq.main(["ensure", "--repo", REPO, "--branch", "release/0.2.5"], api=boom), 1)

    def test_a_bad_branch_exits_1_without_calls(self):
        api = FakeApi()
        self.assertEqual(rq.main(["cleanup", "--repo", REPO, "--branch", "release/**"], api=api), 1)
        self.assertEqual((api.reads, api.writes), ([], []))


class WorkflowTests(unittest.TestCase):
    def text(self, name):
        return (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")

    def test_every_external_action_is_pinned_to_a_sha(self):
        for name in ("release_queue.yml", "release_queue_self.yml"):
            for use in re.findall(r"^\s*(?:-\s*)?uses:\s*(\S+)", self.text(name), re.M):
                if use.startswith("./"):
                    continue
                self.assertRegex(use, r"@[0-9a-f]{40}$", use)

    def test_the_job_token_stays_read_only_and_admin_comes_from_the_app(self):
        wf = self.text("release_queue.yml")
        self.assertNotRegex(wf, r"(?m)^\s+(contents|pull-requests|issues|actions): write")
        self.assertIn("permission-administration: write", wf)
        self.assertIn("secrets.RELEASE_RULESET_APP_KEY", wf)

    def test_the_caller_triggers(self):
        wf = self.text("release_queue_self.yml")
        for needle in ("create:", "delete:", "types: [closed]", "branches: [main]"):
            self.assertIn(needle, wf)

    def test_template_has_one_merge_queue_rule_and_no_bypass(self):
        t = json.loads(rq.TEMPLATE.read_text(encoding="utf-8"))
        self.assertEqual([r["type"] for r in t["rules"]], ["merge_queue"])
        self.assertEqual(t["bypass_actors"], [])


if __name__ == "__main__":
    unittest.main()
