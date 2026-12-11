#!/usr/bin/env python3
"""Repo rulesets from one place: templates here, per-repo overrides here.

si4ai/.github holds the release, main and tag rulesets that the-mill,
repo-context-optimizer and md2xarticle share. This script compares each
repo's live rulesets with the template (plus that repo's override) and
prints the change plan; with apply it makes the changes through the GitHub
rulesets API. Standard library only.

  rulesets_sync.py plan  --repos the-mill,md2xarticle [--owner si4ai]
  rulesets_sync.py apply --repos the-mill,md2xarticle [--owner si4ai]

plan is the dry run: it reads (GET) and prints, and never writes. apply
does the same read, prints the same plan, then POSTs a missing ruleset and
PUTs one that differs. It never deletes a ruleset. A second apply finds
nothing to do.

Files, all under tools/rulesets/:
  release.json   branch rules for release/**   (ruleset name "release")
  main.json      branch rules for the default branch   ("main")
  tags.json      tag rules for v*   ("release tags")
  overrides/<repo>.json   one file per managed repo, "{}" if it has none.
                 A repo with no file is not managed and is refused.

An override names a template key (release, main or tags) and may set:
  why            a required sentence: why this repo differs
  bypass_actors  replaces the template's list
  enforcement    replaces the template's value
  rules          {rule type: null | {parameter: value}}; null drops the rule,
                 an object is merged into that rule's parameters (a list
                 replaces the template's list), a type the template lacks
                 adds that rule.

A live ruleset is matched by name; failing that, by the same target and the
same include list (so "release-tags" is adopted and renamed). Rulesets that
match no template, such as "merge queue release/X" (release_queue.py owns
those) and rulesets inherited from the organization, are listed and left
alone. A field the template does not name is not compared (GitHub adds
defaults over time); a field it names must match.

Reads GITHUB_TOKEN (or GH_TOKEN). plan needs Administration read; apply
needs repository Administration write, which the built-in workflow token
cannot have (see docs/rulesets-sync.md). A rate limit is an error that says
when it resets; it is never skipped.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Optional

HERE = Path(__file__).resolve().parent / "rulesets"
KEYS = ("release", "main", "tags")
OVERRIDE_FIELDS = {"why", "bypass_actors", "enforcement", "rules"}
OWNER = "si4ai"
PER_PAGE = 100
MAX_PAGES = 20
API = "https://api.github.com"
REPO_RE = re.compile(r"[\w.-]+")

Api = Callable[[str, str, Optional[dict]], object]


class SyncError(Exception):
    pass


# ---- templates and overrides -------------------------------------------

def load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_templates(root: Path = HERE) -> dict[str, dict]:
    return {k: load_json(root / f"{k}.json") for k in KEYS}


def load_override(repo: str, root: Path = HERE) -> dict:
    """The repo's override file; refuses a repo that has none."""
    if not REPO_RE.fullmatch(repo):
        raise SyncError(f"not a repo name: {repo!r}")
    path = root / "overrides" / f"{repo}.json"
    if not path.is_file():
        raise SyncError(f"{repo} is not managed: no {path.name} in tools/rulesets/overrides")
    data = load_json(path)
    for key, section in data.items():
        if key not in KEYS:
            raise SyncError(f"{path.name}: unknown ruleset key {key!r} (use {', '.join(KEYS)})")
        extra = set(section) - OVERRIDE_FIELDS
        if extra:
            raise SyncError(f"{path.name}: {key}: unknown field {sorted(extra)}")
        if not str(section.get("why", "")).strip():
            raise SyncError(f"{path.name}: {key}: an override needs a why")
    return data


def desired_ruleset(template: dict, section: Optional[dict]) -> dict:
    """The template with one repo's override section applied."""
    body = copy.deepcopy(template)
    if not section:
        return body
    for field in ("bypass_actors", "enforcement"):
        if field in section:
            body[field] = copy.deepcopy(section[field])
    for rtype, change in (section.get("rules") or {}).items():
        rules = body["rules"]
        idx = next((i for i, r in enumerate(rules) if r["type"] == rtype), None)
        if change is None:
            if idx is not None:
                del rules[idx]
        elif idx is None:
            rules.append({"type": rtype, "parameters": copy.deepcopy(change)})
        else:
            params = rules[idx].setdefault("parameters", {})
            params.update(copy.deepcopy(change))
    return body


def desired_for(repo: str, root: Path = HERE) -> dict[str, dict]:
    templates = load_templates(root)
    override = load_override(repo, root)
    return {k: desired_ruleset(templates[k], override.get(k)) for k in KEYS}


# ---- comparing ---------------------------------------------------------

def _sort_key(v: object) -> str:
    return json.dumps(v, sort_keys=True)


def norm(value: object) -> object:
    """Order-insensitive form: lists of scalars and of objects are sorted."""
    if isinstance(value, dict):
        return {k: norm(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((norm(v) for v in value), key=_sort_key)
    return value


def include_refs(rs: dict) -> list:
    return sorted(((rs.get("conditions") or {}).get("ref_name") or {}).get("include") or [])


def exclude_refs(rs: dict) -> list:
    return sorted(((rs.get("conditions") or {}).get("ref_name") or {}).get("exclude") or [])


def subset_diff(want: object, have: object, path: str) -> list[tuple[str, object, object]]:
    """Fields the desired object names that the live one does not match."""
    if isinstance(want, dict):
        if not isinstance(have, dict):
            return [(path, want, have)]
        out: list[tuple[str, object, object]] = []
        for k, v in want.items():
            out.extend(subset_diff(v, have.get(k), f"{path}.{k}" if path else k))
        return out
    if norm(want) != norm(have):
        return [(path, want, have)]
    return []


def check_label(c: dict) -> str:
    return f"{c.get('context')}@{c.get('integration_id')}"


def describe(path: str, want: object, have: object) -> str:
    """One readable line, with the direction when the field has an obvious one."""
    leaf = path.rsplit(".", 1)[-1]
    if leaf == "required_status_checks" and isinstance(want, list):
        w = {check_label(c) for c in want}
        h = {check_label(c) for c in (have or [])}
        parts = []
        if w - h:
            parts.append("add " + ", ".join(sorted(w - h)))
        if h - w:
            parts.append("remove " + ", ".join(sorted(h - w)))
        tag = "tightens" if (w - h) and not (h - w) else "loosens" if (h - w) and not (w - h) else "changes"
        return f"[{tag}] {path}: " + "; ".join(parts)
    if leaf == "allowed_merge_methods" and isinstance(want, list):
        w, h = set(want), set(have or [])
        parts = []
        if w - h:
            parts.append("allow " + ", ".join(sorted(w - h)))
        if h - w:
            parts.append("disallow " + ", ".join(sorted(h - w)))
        tag = "loosens" if (w - h) and not (h - w) else "tightens" if (h - w) and not (w - h) else "changes"
        return f"[{tag}] {path}: " + "; ".join(parts)
    tight_true = {"strict_required_status_checks_policy", "dismiss_stale_reviews_on_push",
                  "require_code_owner_review", "require_last_push_approval",
                  "required_review_thread_resolution"}
    if leaf in tight_true and isinstance(want, bool):
        return f"[{'tightens' if want else 'loosens'}] {path}: {have!r} -> {want!r}"
    if leaf == "do_not_enforce_on_create" and isinstance(want, bool):
        return f"[{'loosens' if want else 'tightens'}] {path}: {have!r} -> {want!r}"
    if leaf == "required_approving_review_count" and isinstance(want, int) and isinstance(have, int):
        return f"[{'tightens' if want > have else 'loosens'}] {path}: {have!r} -> {want!r}"
    if leaf == "enforcement":
        return f"[{'tightens' if want == 'active' else 'loosens'}] {path}: {have!r} -> {want!r}"
    return f"[changes] {path}: {json.dumps(have, sort_keys=True)} -> {json.dumps(want, sort_keys=True)}"


def bypass_key(a: dict) -> tuple:
    return (a.get("actor_type"), a.get("actor_id"), a.get("bypass_mode"))


def compare(want: dict, have: dict) -> list[str]:
    """Plan lines for one ruleset; empty when live already matches."""
    lines: list[str] = []
    if have.get("name") != want["name"]:
        lines.append(f"[changes] name: {have.get('name')!r} -> {want['name']!r}")
    if have.get("target") != want["target"]:
        lines.append(f"[changes] target: {have.get('target')!r} -> {want['target']!r}")
    if have.get("enforcement") != want["enforcement"]:
        lines.append(describe("enforcement", want["enforcement"], have.get("enforcement")))
    if include_refs(have) != include_refs(want):
        lines.append(f"[changes] conditions.include: {include_refs(have)} -> {include_refs(want)}")
    if exclude_refs(have) != exclude_refs(want):
        lines.append(f"[changes] conditions.exclude: {exclude_refs(have)} -> {exclude_refs(want)}")
    if "bypass_actors" not in have:
        lines.append("[unknown] bypass_actors: not readable with this token, not compared "
                     "(apply would set it to the template value)")
    else:
        w = {bypass_key(a) for a in want["bypass_actors"]}
        h = {bypass_key(a) for a in have["bypass_actors"]}
        if w != h:
            parts = []
            if w - h:
                parts.append("add " + ", ".join(f"{t}#{i}:{m}" for t, i, m in sorted(w - h, key=str)))
            if h - w:
                parts.append("remove " + ", ".join(f"{t}#{i}:{m}" for t, i, m in sorted(h - w, key=str)))
            tag = "tightens" if (h - w) and not (w - h) else "loosens" if (w - h) and not (h - w) else "changes"
            lines.append(f"[{tag}] bypass_actors: " + "; ".join(parts))
    want_rules = {r["type"]: r for r in want["rules"]}
    have_rules = {r["type"]: r for r in have.get("rules") or []}
    for rtype in sorted(want_rules.keys() - have_rules.keys()):
        lines.append(f"[tightens] add rule {rtype}")
    for rtype in sorted(have_rules.keys() - want_rules.keys()):
        lines.append(f"[loosens] remove rule {rtype}")
    for rtype in sorted(want_rules.keys() & have_rules.keys()):
        for path, w, h in subset_diff(want_rules[rtype].get("parameters") or {},
                                      have_rules[rtype].get("parameters") or {}, ""):
            lines.append(describe(f"rules.{rtype}.{path}", w, h))
    return lines


# ---- plan --------------------------------------------------------------

def list_rulesets(api: Api, repo: str) -> list[dict]:
    out: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        batch = api("GET", f"/repos/{repo}/rulesets?per_page={PER_PAGE}&page={page}", None)
        if not isinstance(batch, list):
            raise SyncError("rulesets list is not a list")
        out.extend(batch)
        if len(batch) < PER_PAGE:
            return out
    raise SyncError("more than %d rulesets; refusing to guess" % (PER_PAGE * MAX_PAGES))


class Step:
    """One ruleset in one repo: create it, update it, or leave it."""

    def __init__(self, repo: str, key: str, action: str, want: dict, live_id: Optional[int],
                 lines: list[str], note: str = ""):
        self.repo, self.key, self.action = repo, key, action
        self.want, self.live_id, self.lines, self.note = want, live_id, lines, note


def plan_repo(api: Api, owner: str, repo: str, root: Path = HERE) -> tuple[list[Step], list[str]]:
    """(steps, left alone) for one repo. Reads only."""
    full = f"{owner}/{repo}"
    wanted = desired_for(repo, root)
    listing = [r for r in list_rulesets(api, full)]
    details: dict[int, dict] = {}

    def detail(rid: int) -> dict:
        if rid not in details:
            d = api("GET", f"/repos/{full}/rulesets/{rid}", None)
            if not isinstance(d, dict):
                raise SyncError(f"ruleset {rid} detail is not an object")
            details[rid] = d
        return details[rid]

    steps: list[Step] = []
    claimed: set[int] = set()
    for key in KEYS:
        want = wanted[key]
        by_name = [r for r in listing if r.get("name") == want["name"] and r.get("source_type", "Repository") == "Repository"]
        match = None
        note = ""
        if len(by_name) > 1:
            raise SyncError(f"{full}: {len(by_name)} rulesets are named {want['name']!r}; refusing to guess")
        if by_name:
            match = detail(by_name[0]["id"])
        else:
            for r in listing:
                if r["id"] in claimed or r.get("target") != want["target"] or r.get("source_type", "Repository") != "Repository":
                    continue
                if r.get("name", "").startswith("merge queue "):
                    continue
                d = detail(r["id"])
                if include_refs(d) == include_refs(want):
                    match, note = d, f"adopted ruleset {r['id']} ({r['name']!r}) by its target and ref list"
                    break
        if match is None:
            steps.append(Step(repo, key, "create", want, None, ["new ruleset: " + want["name"]]))
            continue
        claimed.add(match["id"])
        lines = compare(want, match)
        steps.append(Step(repo, key, "update" if lines else "ok", want, match["id"], lines, note))
    left = [f"{r.get('id')} {r.get('name')!r} ({r.get('target')})" for r in listing if r["id"] not in claimed]
    return steps, left


def render(owner: str, repo: str, steps: list[Step], left: list[str]) -> list[str]:
    out = [f"== {owner}/{repo}"]
    for s in steps:
        head = f"  {s.key}: {s.want['name']!r} " + {
            "ok": "matches the template (plus the repo override)",
            "create": "would be CREATED",
            "update": f"would be UPDATED (ruleset {s.live_id})",
        }[s.action]
        out.append(head)
        if s.note:
            out.append("    note: " + s.note)
        for line in s.lines:
            out.append("    " + line)
    for item in left:
        out.append(f"  left alone: {item}")
    return out


# ---- apply -------------------------------------------------------------

def write_body(want: dict) -> dict:
    return {k: want[k] for k in ("name", "target", "enforcement", "conditions", "bypass_actors", "rules")}


def apply_steps(api: Api, owner: str, repo: str, steps: list[Step], log: Callable[[str], None]) -> int:
    changed = 0
    for s in steps:
        if s.action == "ok":
            continue
        if s.action == "create":
            made = api("POST", f"/repos/{owner}/{repo}/rulesets", write_body(s.want))
            rid = made.get("id") if isinstance(made, dict) else "?"
            log(f"created {s.want['name']!r} in {owner}/{repo} (ruleset {rid})")
        else:
            api("PUT", f"/repos/{owner}/{repo}/rulesets/{s.live_id}", write_body(s.want))
            log(f"updated {s.want['name']!r} in {owner}/{repo} (ruleset {s.live_id})")
        changed += 1
    return changed


# ---- http --------------------------------------------------------------

def http_api(method: str, path: str, body: Optional[dict]) -> object:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        os.environ.get("GITHUB_API_URL", API) + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 (https api host)
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise SyncError(http_error_text(method, path, e.code, dict(e.headers.items()))) from None
    return json.loads(raw) if raw else None


def http_error_text(method: str, path: str, code: int, headers: dict) -> str:
    h = {k.lower(): v for k, v in headers.items()}
    if code in (403, 429) and (h.get("x-ratelimit-remaining") == "0" or "retry-after" in h):
        reset = h.get("x-ratelimit-reset")
        when = ""
        if reset and reset.isdigit():
            when = " resets at " + time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(int(reset)))
        elif h.get("retry-after"):
            when = f" retry after {h['retry-after']} seconds"
        return f"{method} {path} failed: GitHub API rate limit;{when or ' reset time not given'}"
    hint = " (the token needs repository Administration read, or write to apply)" if code in (403, 404) else ""
    return f"{method} {path} failed: HTTP {code}{hint}"


# ---- cli ---------------------------------------------------------------

def say(msg: str) -> None:
    print(msg, flush=True)


def run(argv: Optional[list[str]] = None, api: Api = http_api, root: Path = HERE,
        out: Callable[[str], None] = say) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("cmd", choices=["plan", "apply"])
    ap.add_argument("--repos", required=True, help="comma-separated repo names under --owner")
    ap.add_argument("--owner", default=OWNER)
    a = ap.parse_args(argv)
    repos = [r.strip() for r in a.repos.split(",") if r.strip()]
    if not repos:
        out("rulesets_sync: no repos given")
        return 2
    try:
        planned = [(r, *plan_repo(api, a.owner, r, root)) for r in repos]
        for repo, steps, left in planned:
            for line in render(a.owner, repo, steps, left):
                out(line)
        todo = sum(1 for _, steps, _ in planned for s in steps if s.action != "ok")
        if a.cmd == "plan":
            out(f"dry run: {todo} ruleset change(s) planned, none made")
            return 0
        changed = 0
        for repo, steps, _ in planned:
            changed += apply_steps(api, a.owner, repo, steps, lambda m: out("rulesets_sync: " + m))
        out(f"applied: {changed} ruleset change(s)")
    except (SyncError, ValueError) as e:
        out("rulesets_sync: error: " + str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(run())
