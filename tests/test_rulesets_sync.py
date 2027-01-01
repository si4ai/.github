"""Fixture checks for tools/rulesets_sync.py, the shared repo rulesets.

Run: python3 -m unittest discover -s tests -v

No network. The API is a small in-memory GitHub: it serves the rulesets
recorded from the-mill, repo-context-optimizer and md2xarticle
(tests/fixtures/rulesets_sync), stores what a POST or PUT writes, and records
every write, so a test can say exactly which calls were made and that a
second run has nothing left to do.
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
import rulesets_sync as rs  # noqa: E402

FX = ROOT / "tests" / "fixtures" / "rulesets_sync"
OWNER = "si4ai"
ALL = ["the-mill", "repo-context-optimizer", "md2xarticle"]
MANAGED = ALL + ["hybrid-classifier", "agent-efficiency-dashboard"]


def fixture_state() -> dict[str, dict[int, dict]]:
    state: dict[str, dict[int, dict]] = {r: {} for r in ALL}
    for p in sorted(FX.glob("*.json")):
        repo = p.name.split(".")[0]
        d = json.loads(p.read_text(encoding="utf-8"))
        state[repo][d["id"]] = d
    return state


class FakeGithub:
    """Repos hold rulesets by id. Records writes. Optionally hides bypass_actors."""

    def __init__(self, state=None, hide_bypass=False, extra=None):
        self.state = copy.deepcopy(state if state is not None else fixture_state())
        self.hide_bypass = hide_bypass
        self.writes: list[tuple[str, str]] = []
        self.next_id = 900
        for repo, items in (extra or {}).items():
            for d in items:
                self.state[repo][d["id"]] = d

    def __call__(self, method, path, body):
        m = re.fullmatch(r"/repos/si4ai/([\w.-]+)/rulesets(?:/(\d+))?(?:\?per_page=\d+&page=(\d+))?", path)
        if not m:
            raise AssertionError(path)
        repo, rid, page = m.group(1), m.group(2), m.group(3)
        items = self.state[repo]
        if method == "GET" and rid is None:
            if page != "1":
                return []
            return [{"id": i, "name": d["name"], "target": d["target"], "source_type": d.get("source_type", "Repository")}
                    for i, d in items.items()]
        if method == "GET":
            d = copy.deepcopy(items[int(rid)])
            if self.hide_bypass:
                d.pop("bypass_actors", None)
            return d
        self.writes.append((method, path))
        if method == "POST":
            self.next_id += 1
            items[self.next_id] = {**copy.deepcopy(body), "id": self.next_id, "source_type": "Repository"}
            return {"id": self.next_id}
        if method == "PUT":
            items[int(rid)] = {**copy.deepcopy(body), "id": int(rid), "source_type": "Repository"}
            return {"id": int(rid)}
        raise AssertionError(f"unexpected {method} {path}")


def run_cli(args, gh):
    out: list[str] = []
    code = rs.run(args, api=gh, out=out.append)
    return code, out


def rule(body, rtype):
    return next(r for r in body["rules"] if r["type"] == rtype)


class TemplateFiles(unittest.TestCase):
    def test_templates_are_well_formed(self):
        t = rs.load_templates()
        self.assertEqual(set(t), {"release", "main", "tags"})
        self.assertEqual(t["release"]["conditions"]["ref_name"]["include"], ["refs/heads/release/**"])
        self.assertEqual(t["tags"]["target"], "tag")
        for body in t.values():
            self.assertEqual(body["enforcement"], "active")
            types = [r["type"] for r in body["rules"]]
            self.assertEqual(len(types), len(set(types)), "one rule per type")

    def test_policy_in_the_templates(self):
        t = rs.load_templates()
        rel = rule(t["release"], "required_status_checks")["parameters"]
        self.assertEqual(rel["required_status_checks"], [
            {"context": "ci_gate", "integration_id": 15368},
            {"context": "pr_text / event"},
        ])
        self.assertTrue(rel["do_not_enforce_on_create"])
        self.assertNotIn("validator", [c["context"] for c in rel["required_status_checks"]])
        self.assertEqual(rule(t["release"], "pull_request")["parameters"]["required_approving_review_count"], 0)
        main = rule(t["main"], "required_status_checks")["parameters"]
        self.assertEqual(main["required_status_checks"], [{"context": "ci_gate", "integration_id": 15368}])
        self.assertTrue(main["strict_required_status_checks_policy"])
        self.assertIn("merge_queue", [r["type"] for r in t["main"]["rules"]])
        for body in t.values():
            types = {r["type"] for r in body["rules"]}
            if body["target"] == "branch" and body is not t["main"]:
                self.assertTrue({"deletion", "non_fast_forward"} <= types)
        self.assertEqual({r["type"] for r in t["tags"]["rules"]}, {"update", "deletion", "non_fast_forward"})

    def test_every_managed_repo_has_a_valid_override_with_a_why(self):
        self.assertEqual({p.stem for p in (ROOT / "tools" / "rulesets" / "overrides").glob("*.json")}, set(MANAGED))
        for repo in MANAGED:
            data = rs.load_override(repo)
            for key, section in data.items():
                self.assertIn(key, rs.KEYS)
                self.assertTrue(section["why"].strip())
            rs.desired_for(repo)

    def test_overrides_only_touch_main(self):
        for repo in MANAGED:
            self.assertLessEqual(set(rs.load_override(repo)), {"main"}, repo)

    def test_unmanaged_repo_is_refused(self):
        with self.assertRaisesRegex(rs.SyncError, "not managed"):
            rs.load_override("some-other-repo")
        with self.assertRaisesRegex(rs.SyncError, "not a repo name"):
            rs.load_override("../x")

    def test_override_without_why_or_with_unknown_key_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "overrides").mkdir()
            (root / "overrides" / "r.json").write_text(json.dumps({"main": {"enforcement": "evaluate"}}))
            with self.assertRaisesRegex(rs.SyncError, "needs a why"):
                rs.load_override("r", root)
            (root / "overrides" / "r.json").write_text(json.dumps({"nope": {"why": "x"}}))
            with self.assertRaisesRegex(rs.SyncError, "unknown ruleset key"):
                rs.load_override("r", root)
            (root / "overrides" / "r.json").write_text(json.dumps({"main": {"why": "x", "rulez": {}}}))
            with self.assertRaisesRegex(rs.SyncError, "unknown field"):
                rs.load_override("r", root)


class MergeOverride(unittest.TestCase):
    def setUp(self):
        self.t = rs.load_templates()["main"]

    def test_no_section_is_the_template_and_does_not_alias_it(self):
        got = rs.desired_ruleset(self.t, None)
        self.assertEqual(got, self.t)
        got["rules"].clear()
        self.assertTrue(self.t["rules"])

    def test_list_parameter_is_replaced_and_others_kept(self):
        sec = {"why": "x", "rules": {"required_status_checks": {"required_status_checks": [{"context": "a", "integration_id": 1}]}}}
        got = rule(rs.desired_ruleset(self.t, sec), "required_status_checks")["parameters"]
        self.assertEqual(got["required_status_checks"], [{"context": "a", "integration_id": 1}])
        self.assertTrue(got["strict_required_status_checks_policy"])
        before = rule(self.t, "required_status_checks")["parameters"]["required_status_checks"]
        self.assertEqual(before, [{"context": "ci_gate", "integration_id": 15368}], "template untouched")

    def test_null_drops_a_rule_and_a_new_type_adds_one(self):
        sec = {"why": "x", "rules": {"merge_queue": None, "required_linear_history": {}}}
        types = [r["type"] for r in rs.desired_ruleset(self.t, sec)["rules"]]
        self.assertNotIn("merge_queue", types)
        self.assertIn("required_linear_history", types)

    def test_bypass_and_enforcement_replace(self):
        sec = {"why": "x", "enforcement": "evaluate",
               "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}]}
        got = rs.desired_ruleset(self.t, sec)
        self.assertEqual(got["enforcement"], "evaluate")
        self.assertEqual(got["bypass_actors"][0]["bypass_mode"], "pull_request")
        self.assertEqual(self.t["bypass_actors"], [])

    def test_the_overrides_that_ship_use_the_shared_templates(self):
        for repo in MANAGED:
            with self.subTest(repo=repo):
                self.assertEqual(rs.load_override(repo), {})
                self.assertEqual(rs.desired_for(repo), rs.load_templates())


class Compare(unittest.TestCase):
    def setUp(self):
        self.want = rs.load_templates()["main"]
        self.have = fixture_state()["repo-context-optimizer"][27083226]
        # Start the comparison cases from the current main policy.
        rule(self.have, "required_status_checks")["parameters"]["required_status_checks"] = [
            {"context": "ci_gate", "integration_id": 15368}
        ]

    def test_equal_ignoring_order_and_unnamed_fields(self):
        have = copy.deepcopy(self.have)
        have["rules"].reverse()
        rule(have, "pull_request")["parameters"]["allowed_merge_methods"].reverse()
        rule(have, "pull_request")["parameters"]["some_new_github_default"] = True
        self.assertEqual(rs.compare(self.want, have), [])

    def test_direction_of_each_kind_of_change(self):
        have = copy.deepcopy(self.have)
        rule(have, "required_status_checks")["parameters"]["strict_required_status_checks_policy"] = False
        rule(have, "pull_request")["parameters"]["allowed_merge_methods"].append("rebase")
        rule(have, "required_status_checks")["parameters"]["required_status_checks"].pop()
        have["rules"] = [r for r in have["rules"] if r["type"] != "merge_queue"]
        have["rules"].append({"type": "required_linear_history"})
        have["bypass_actors"] = [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]
        text = "\n".join(rs.compare(self.want, have))
        self.assertIn("[tightens] rules.required_status_checks.strict_required_status_checks_policy: False -> True", text)
        self.assertIn("[tightens] rules.pull_request.allowed_merge_methods: disallow rebase", text)
        self.assertIn("[tightens] rules.required_status_checks.required_status_checks: add ci_gate@15368", text)
        self.assertIn("[tightens] add rule merge_queue", text)
        self.assertIn("[loosens] remove rule required_linear_history", text)
        self.assertIn("[tightens] bypass_actors: remove RepositoryRole#5:always", text)

    def test_loosening_directions(self):
        want = copy.deepcopy(self.want)
        rule(want, "required_status_checks")["parameters"]["strict_required_status_checks_policy"] = False
        rule(want, "pull_request")["parameters"]["allowed_merge_methods"].append("rebase")
        rule(want, "required_status_checks")["parameters"]["required_status_checks"].pop()
        want["bypass_actors"] = [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}]
        text = "\n".join(rs.compare(want, self.have))
        self.assertIn("[loosens] rules.required_status_checks.strict_required_status_checks_policy: True -> False", text)
        self.assertIn("[loosens] rules.pull_request.allowed_merge_methods: allow rebase", text)
        self.assertIn("[loosens] rules.required_status_checks.required_status_checks: remove ci_gate@15368", text)
        self.assertIn("[loosens] bypass_actors: add RepositoryRole#5:always", text)

    def test_a_check_with_another_integration_is_a_change(self):
        have = copy.deepcopy(self.have)
        rule(have, "required_status_checks")["parameters"]["required_status_checks"][0]["integration_id"] = 1
        text = "\n".join(rs.compare(self.want, have))
        self.assertIn("[changes] rules.required_status_checks.required_status_checks: add ci_gate@15368; remove ci_gate@1", text)

    def test_unreadable_bypass_actors_are_reported_not_guessed(self):
        have = copy.deepcopy(self.have)
        del have["bypass_actors"]
        lines = rs.compare(self.want, have)
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("[unknown] bypass_actors: not readable"))

    def test_ref_conditions_and_name_and_enforcement(self):
        have = copy.deepcopy(self.have)
        have["conditions"]["ref_name"]["include"] = ["refs/heads/other"]
        have["name"] = "old"
        have["enforcement"] = "disabled"
        text = "\n".join(rs.compare(self.want, have))
        self.assertIn("conditions.include", text)
        self.assertIn("name: 'old' -> 'main'", text)
        self.assertIn("[tightens] enforcement: 'disabled' -> 'active'", text)


EXPECTED_PLAN = """\
== si4ai/the-mill
  release: 'release' would be UPDATED (ruleset 28377996)
    [tightens] rules.required_status_checks.required_status_checks: add pr_text / event@None
  main: 'main' would be UPDATED (ruleset 25370341)
    [tightens] bypass_actors: remove RepositoryRole#5:pull_request
    [changes] rules.required_status_checks.required_status_checks: add ci_gate@15368; remove analyze / analyze (actions)@15368, analyze / analyze (python)@15368, build_pack@15368, check_pack@15368, mill_cli_smoke@15368, pytest_no_sql@15368, pytest_sql@15368, pytest_windows@15368, validator@5431726
  tags: 'release tags' matches the template (plus the repo override)
== si4ai/repo-context-optimizer
  release: 'release' would be UPDATED (ruleset 28377994)
    [loosens] rules.required_status_checks.do_not_enforce_on_create: False -> True
    [tightens] rules.required_status_checks.required_status_checks: add pr_text / event@None
  main: 'main' would be UPDATED (ruleset 27083226)
    [loosens] rules.required_status_checks.required_status_checks: remove validator@5431726
  tags: 'release tags' matches the template (plus the repo override)
== si4ai/md2xarticle
  release: 'release' would be UPDATED (ruleset 28378068)
    [loosens] rules.required_status_checks.do_not_enforce_on_create: False -> True
    [tightens] rules.required_status_checks.required_status_checks: add pr_text / event@None
  main: 'main' would be UPDATED (ruleset 27713459)
    [tightens] add rule merge_queue
    [tightens] rules.pull_request.allowed_merge_methods: disallow rebase
    [tightens] rules.required_status_checks.strict_required_status_checks_policy: False -> True
  tags: 'release tags' would be UPDATED (ruleset 27769575)
    note: adopted ruleset 27769575 ('release-tags') by its target and ref list
    [changes] name: 'release-tags' -> 'release tags'
dry run: 7 ruleset change(s) planned, none made"""


class PlanAndApply(unittest.TestCase):
    def test_dry_run_prints_the_per_repo_plan_and_writes_nothing(self):
        gh = FakeGithub()
        code, out = run_cli(["plan", "--repos", ",".join(ALL)], gh)
        self.assertEqual(code, 0)
        self.assertEqual("\n".join(out), EXPECTED_PLAN)
        self.assertEqual(gh.writes, [])

    def test_apply_puts_only_what_differs_and_never_deletes(self):
        gh = FakeGithub()
        code, out = run_cli(["apply", "--repos", ",".join(ALL)], gh)
        self.assertEqual(code, 0)
        self.assertEqual(sorted(gh.writes), sorted([
            ("PUT", "/repos/si4ai/repo-context-optimizer/rulesets/28377994"),
            ("PUT", "/repos/si4ai/md2xarticle/rulesets/28378068"),
            ("PUT", "/repos/si4ai/md2xarticle/rulesets/27713459"),
            ("PUT", "/repos/si4ai/md2xarticle/rulesets/27769575"),
            ("PUT", "/repos/si4ai/repo-context-optimizer/rulesets/27083226"),
            ("PUT", "/repos/si4ai/the-mill/rulesets/25370341"),
            ("PUT", "/repos/si4ai/the-mill/rulesets/28377996"),
        ]))
        self.assertEqual(out[-1], "applied: 7 ruleset change(s)")

    def test_second_apply_finds_nothing_to_do(self):
        gh = FakeGithub()
        run_cli(["apply", "--repos", ",".join(ALL)], gh)
        gh.writes.clear()
        code, out = run_cli(["apply", "--repos", ",".join(ALL)], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.writes, [])
        self.assertEqual(out[-1], "applied: 0 ruleset change(s)")
        code, out = run_cli(["plan", "--repos", ",".join(ALL)], gh)
        self.assertEqual(out[-1], "dry run: 0 ruleset change(s) planned, none made")

    def test_applied_state_is_the_template_plus_override(self):
        gh = FakeGithub()
        run_cli(["apply", "--repos", "md2xarticle"], gh)
        want = rs.desired_for("md2xarticle")
        live = {d["name"]: d for d in gh.state["md2xarticle"].values()}
        for key in rs.KEYS:
            self.assertEqual(rs.compare(want[key], live[want[key]["name"]]), [], key)

    def test_missing_ruleset_is_created(self):
        state = fixture_state()
        del state["repo-context-optimizer"][29257406]
        gh = FakeGithub(state)
        code, out = run_cli(["apply", "--repos", "repo-context-optimizer"], gh)
        self.assertIn("  tags: 'release tags' would be CREATED", out)
        self.assertIn(("POST", "/repos/si4ai/repo-context-optimizer/rulesets"), gh.writes)
        self.assertEqual(len([w for w in gh.writes if w[0] == "POST"]), 1)
        body_keys = {"name", "target", "enforcement", "conditions", "bypass_actors", "rules"}
        created = [d for d in gh.state["repo-context-optimizer"].values() if d["name"] == "release tags"][0]
        self.assertEqual(body_keys - set(created), set())

    def test_agent_efficiency_dashboard_syncs_to_shared_templates(self):
        repo = "agent-efficiency-dashboard"
        path = f"/repos/si4ai/{repo}/rulesets"
        gh = FakeGithub(state={repo: {}})
        code, out = run_cli(["plan", "--repos", repo], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.writes, [])
        for key, body in rs.load_templates().items():
            self.assertIn(f"  {key}: '{body['name']}' would be CREATED", out)
        code, out = run_cli(["apply", "--repos", repo], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.writes, [("POST", path)] * 3)
        live = {d["name"]: d for d in gh.state[repo].values()}
        for body in rs.load_templates().values():
            self.assertEqual(rs.compare(body, live[body["name"]]), [])
        gh.writes.clear()
        code, out = run_cli(["apply", "--repos", repo], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.writes, [])
        self.assertEqual(out[-1], "applied: 0 ruleset change(s)")

    def test_other_rulesets_are_listed_and_left_alone(self):
        queue = {"id": 7, "name": "merge queue release/9.9", "target": "branch", "source_type": "Repository",
                 "enforcement": "active", "bypass_actors": [],
                 "conditions": {"ref_name": {"include": ["refs/heads/release/9.9"], "exclude": []}},
                 "rules": [{"type": "merge_queue", "parameters": {}}]}
        inherited = {"id": 8, "name": "main", "target": "branch", "source_type": "Organization",
                     "enforcement": "active", "bypass_actors": [], "rules": [],
                     "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}}}
        # first sync the managed rulesets; leave the other ones untouched.
        synced = FakeGithub()
        run_cli(["apply", "--repos", "the-mill"], synced)
        gh = FakeGithub(state=synced.state, extra={"the-mill": [queue, inherited]})
        code, out = run_cli(["apply", "--repos", "the-mill"], gh)
        self.assertEqual(code, 0)
        self.assertIn("  left alone: 7 'merge queue release/9.9' (branch)", out)
        self.assertIn("  left alone: 8 'main' (branch)", out)
        self.assertEqual(gh.writes, [])

    def test_two_rulesets_with_one_name_are_refused(self):
        dup = copy.deepcopy(fixture_state()["the-mill"][28377996])
        dup["id"] = 55
        gh = FakeGithub(extra={"the-mill": [dup]})
        code, out = run_cli(["apply", "--repos", "the-mill"], gh)
        self.assertEqual(code, 1)
        self.assertRegex(out[-1], "2 rulesets are named 'release'")
        self.assertEqual(gh.writes, [])

    def test_unreadable_bypass_actors_show_as_unknown_in_the_plan(self):
        gh = FakeGithub(hide_bypass=True)
        code, out = run_cli(["plan", "--repos", "the-mill"], gh)
        self.assertEqual(code, 0)
        self.assertEqual(len([l for l in out if "[unknown] bypass_actors" in l]), 3)

    def test_unmanaged_repo_fails_before_any_call(self):
        gh = FakeGithub()
        code, out = run_cli(["apply", "--repos", "the-mill,not-managed"], gh)
        self.assertEqual(code, 1)
        self.assertIn("not managed", out[-1])
        self.assertEqual(gh.writes, [])

    def test_no_repos_is_a_usage_error(self):
        code, out = run_cli(["plan", "--repos", " , "], FakeGithub())
        self.assertEqual(code, 2)


class Errors(unittest.TestCase):
    def test_rate_limit_text_says_so_and_when_it_resets(self):
        msg = rs.http_error_text("GET", "/repos/x", 403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1800000000"})
        self.assertIn("rate limit", msg)
        self.assertIn("resets at 2027-01-15 08:00:00 UTC", msg)
        msg = rs.http_error_text("GET", "/repos/x", 429, {"Retry-After": "60"})
        self.assertIn("rate limit", msg)
        self.assertIn("retry after 60 seconds", msg)

    def test_plain_403_is_a_permission_hint_not_a_rate_limit(self):
        msg = rs.http_error_text("PUT", "/repos/x", 403, {"X-RateLimit-Remaining": "4000"})
        self.assertNotIn("rate limit", msg)
        self.assertIn("Administration", msg)

    def test_an_api_error_is_a_nonzero_exit_and_no_writes(self):
        def boom(method, path, body):
            raise rs.SyncError(rs.http_error_text(method, path, 403, {"X-RateLimit-Remaining": "0"}))
        out: list[str] = []
        self.assertEqual(rs.run(["apply", "--repos", "the-mill"], api=boom, out=out.append), 1)
        self.assertIn("rate limit", out[-1])


class Workflows(unittest.TestCase):
    def test_apply_is_refused_off_main_and_default_is_dry_run(self):
        text = (ROOT / ".github" / "workflows" / "rulesets_sync.yml").read_text(encoding="utf-8")
        self.assertIn("inputs.apply && github.ref != 'refs/heads/main'", text)
        self.assertRegex(text, r"apply:\n(?:.*\n)*?\s+default: false")
        self.assertIn("MODE: ${{ inputs.apply && 'apply' || 'plan' }}", text)
        self.assertIn("permission-administration: write", text)
        self.assertIn("REPOS: ${{ inputs.repos }}", text)

    def test_self_caller_defaults_to_plan(self):
        text = (ROOT / ".github" / "workflows" / "rulesets_sync_self.yml").read_text(encoding="utf-8")
        self.assertRegex(text, r"apply:\n(?:.*\n)*?\s+default: false")
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("push:", text)
        self.assertNotIn("pull_request:", text)

    def test_self_caller_covers_managed_repos_and_is_manual_only(self):
        text = (ROOT / ".github" / "workflows" / "rulesets_sync_self.yml").read_text(encoding="utf-8")
        triggers = text.split("\non:\n", 1)[1].split("\npermissions:\n", 1)[0]
        events = re.findall(r"^  ([\w-]+):", triggers, re.MULTILINE)
        self.assertEqual(events, ["workflow_dispatch"])
        match = re.search(r'^      repos:\n(?:        .*\n)*?        default: "([^"]*)"', triggers, re.MULTILINE)
        self.assertIsNotNone(match)
        repos = match.group(1).split(",")
        self.assertEqual(repos, MANAGED)
        self.assertEqual(set(repos), {p.stem for p in (ROOT / "tools" / "rulesets" / "overrides").glob("*.json")})
        for repo in (".github", "hc-registry"):
            self.assertNotIn(repo, repos)
            with self.assertRaisesRegex(rs.SyncError, "not managed"):
                rs.load_override(repo)


if __name__ == "__main__":
    unittest.main()
