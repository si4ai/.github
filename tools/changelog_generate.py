"""Shared CHANGELOG.md generator with per-v* security & provenance block.

Generates or updates a deterministic "## <version> - <YYYY-MM-DD>" entry in
CHANGELOG.md across all si4ai repositories, including:

- Release bullets from PR "## Changelog" sections, --notes-file, or the git
  commit range since the previous v* tag.
- A "### security & provenance" block recording:
  1. rco security scan version, outcome, finding counts, and the exact
     classifier artifacts (name, artifact_id, manifest_sha256, mode) used by
     the scan.
  2. hc / hc-runtime version, bundle signature/manifest verification
     status, and shipped/referenced classifier bundles (name, artifact_id,
     manifest_sha256, mode).

Missing provenance fields are always rendered explicitly as "not recorded"
or "none" rather than fabricated.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.metadata
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

CATEGORIES = ("added", "changed", "fixed", "security")
CATEGORY_ALIASES = {
    "added": "added",
    "add": "added",
    "feat": "added",
    "feature": "added",
    "features": "added",
    "changed": "changed",
    "change": "changed",
    "refactor": "changed",
    "perf": "changed",
    "docs": "changed",
    "doc": "changed",
    "chore": "changed",
    "ci": "changed",
    "build": "changed",
    "test": "changed",
    "tests": "changed",
    "fixed": "fixed",
    "fix": "fixed",
    "bugfix": "fixed",
    "hotfix": "fixed",
    "security": "security",
    "sec": "security",
}

BUMP_SUBJECT_RE = re.compile(
    r"^(?:release:\s*bump\s+version|chore\(release\):|bump\s+version\s+to\b)",
    re.IGNORECASE,
)
CONVENTIONAL_RE = re.compile(
    r"^(?P<kind>[A-Za-z][A-Za-z0-9_-]*)(?:\((?P<scope>[^)]+)\))?(?P<bang>!)?:\s*(?P<desc>.+)$"
)
PR_NUM_RE = re.compile(r"\(#(\d+)\)")
HEADING_H2_RE = re.compile(r"^##\s+(.+?)\s*$")
UNRELEASED_H2_RE = re.compile(
    r"^##\s+(?:unreleased|tbd\s*\(upcoming\))(?:\s|$)",
    re.IGNORECASE,
)
SECURITY_PROVENANCE_H3_RE = re.compile(
    r"^###\s+security\s*&\s*provenance\s*$",
    re.IGNORECASE,
)
VERSION_TOKEN_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[a-zA-Z0-9._-]*)?)\b")

SKIP_SCAN_DIRS = {
    ".git",
    ".hc",
    ".rco",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    "artifacts",
    "dist",
    "build",
    "tests",
    "test",
    "fixtures",
    "fixture",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
MANIFEST_MARKER_KEYS = {
    "classifier",
    "pack",
    "head_type",
    "encoder_id",
    "bundle_id",
    "artifact_id",
    "manifest_sha256",
    "profiles",
}

NOT_RECORDED = "not recorded"
BT = chr(96)


def normalize_version(version: str) -> str:
    cleaned = version.strip()
    if cleaned.startswith(("v", "V")):
        cleaned = cleaned[1:].strip()
    if not cleaned:
        raise ValueError("version must not be empty")
    return cleaned


def _run_git(repo_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def detect_previous_tag(repo_dir: Path, to_ref: str, target_version: str) -> str | None:
    proc = _run_git(repo_dir, ["tag", "--merged", to_ref, "--sort=-version:refname"])
    if proc.returncode != 0:
        return None
    norm_target = normalize_version(target_version)
    for line in proc.stdout.splitlines():
        tag = line.strip()
        if not tag or not tag.startswith(("v", "V")):
            continue
        if normalize_version(tag) == norm_target:
            continue
        return tag
    return None


def collect_commits(
    repo_dir: Path,
    from_tag: str | None,
    to_ref: str = "HEAD",
) -> list[dict[str, Any]]:
    rev_range = f"{from_tag}..{to_ref}" if from_tag else to_ref
    proc = _run_git(repo_dir, ["log", "--no-merges", "--format=%H%x1f%s", rev_range])
    if proc.returncode != 0:
        return []
    commits: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        if "\x1f" not in line:
            continue
        sha, subject = line.split("\x1f", 1)
        subject = subject.strip()
        if not subject or BUMP_SUBJECT_RE.match(subject):
            continue
        pr_nums = [int(m.group(1)) for m in PR_NUM_RE.finditer(subject)]
        commits.append({"sha": sha.strip(), "subject": subject, "prs": pr_nums})
    return commits


def classify_commit_subject(subject: str) -> tuple[str, str]:
    text = subject.strip()
    match = CONVENTIONAL_RE.match(text)
    if match:
        kind = match.group("kind").lower()
        scope = (match.group("scope") or "").strip()
        desc = match.group("desc").strip()
        category = CATEGORY_ALIASES.get(kind, "changed")
        formatted = f"{scope}: {desc}" if scope else desc
        return category, formatted
    return "changed", text


def extract_changelog_bullets_from_pr_body(body: str) -> list[tuple[str, str]]:
    if not body:
        return []
    lines = body.replace("\r\n", "\n").splitlines()
    in_section = False
    current_cat = "changed"
    out: list[tuple[str, str]] = []
    for raw in lines:
        stripped = raw.strip()
        if re.match(r"^#{2,3}\s+changelog\s*$", stripped, re.IGNORECASE):
            in_section = True
            current_cat = "changed"
            continue
        if not in_section:
            continue
        if re.match(r"^##\s+", stripped):
            break
        sub = re.match(r"^###\s+([A-Za-z][A-Za-z0-9 _-]*)\s*$", stripped)
        if sub:
            key = sub.group(1).strip().lower()
            current_cat = CATEGORY_ALIASES.get(key, "changed")
            continue
        bullet = re.match(r"^[-*]\s+(.+)$", stripped)
        if bullet:
            item = bullet.group(1).strip()
            if not item or item.lower() in ("none", "n/a", "tbd"):
                continue
            prefix_match = re.match(r"^([A-Za-z]+):\s+(.+)$", item)
            if prefix_match and prefix_match.group(1).lower() in CATEGORY_ALIASES:
                cat = CATEGORY_ALIASES[prefix_match.group(1).lower()]
                out.append((cat, prefix_match.group(2).strip()))
            else:
                out.append((current_cat, item))
    return out


def fetch_pr_bodies(
    repo_dir: Path,
    pr_numbers: list[int],
    *,
    repo_slug: str | None = None,
) -> dict[int, str]:
    bodies: dict[int, str] = {}
    seen: set[int] = set()
    for num in pr_numbers:
        if num in seen:
            continue
        seen.add(num)
        cmd = ["gh", "pr", "view", str(num), "--json", "body"]
        if repo_slug:
            cmd.extend(["--repo", repo_slug])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_dir),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            continue
        body = payload.get("body")
        if isinstance(body, str) and body.strip():
            bodies[num] = body
    return bodies


def parse_notes_file(path: Path) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {c: [] for c in CATEGORIES}
    current_cat = "changed"
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        sub = re.match(r"^#{2,3}\s+([A-Za-z][A-Za-z0-9 _-]*)\s*$", stripped)
        if sub:
            current_cat = CATEGORY_ALIASES.get(sub.group(1).strip().lower(), "changed")
            continue
        bullet = re.match(r"^[-*]\s+(.+)$", stripped)
        if bullet:
            item = bullet.group(1).strip()
            if item:
                grouped[current_cat].append(item)
    return grouped


def gather_release_bullets(
    repo_dir: Path,
    *,
    from_tag: str | None,
    to_ref: str,
    notes_file: Path | None = None,
    pr_bodies: dict[int, str] | None = None,
    fetch_prs: bool = False,
    repo_slug: str | None = None,
) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {c: [] for c in CATEGORIES}
    seen: set[tuple[str, str]] = set()

    def add(cat: str, text: str) -> None:
        cat_norm = cat if cat in grouped else "changed"
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return
        key = (cat_norm, cleaned.lower())
        if key in seen:
            return
        seen.add(key)
        grouped[cat_norm].append(cleaned)

    if notes_file is not None:
        for cat, items in parse_notes_file(notes_file).items():
            for item in items:
                add(cat, item)

    commits = collect_commits(repo_dir, from_tag, to_ref)
    resolved_bodies: dict[int, str] = dict(pr_bodies or {})
    if fetch_prs and commits:
        all_prs = [num for c in commits for num in c["prs"] if num not in resolved_bodies]
        if all_prs:
            resolved_bodies.update(fetch_pr_bodies(repo_dir, all_prs, repo_slug=repo_slug))

    used_pr_nums: set[int] = set()
    for commit in commits:
        matched_pr_bullets = False
        for pr_num in commit["prs"]:
            body = resolved_bodies.get(pr_num)
            if not body:
                continue
            bullets = extract_changelog_bullets_from_pr_body(body)
            if bullets:
                matched_pr_bullets = True
                if pr_num not in used_pr_nums:
                    used_pr_nums.add(pr_num)
                    for cat, item in bullets:
                        if f"(#{pr_num})" not in item:
                            item = f"{item} (#{pr_num})"
                        add(cat, item)
        if not matched_pr_bullets:
            cat, desc = classify_commit_subject(commit["subject"])
            add(cat, desc)

    return grouped


def _str_or_not_recorded(value: Any) -> str:
    if value is None:
        return NOT_RECORDED
    text = str(value).strip()
    return text if text else NOT_RECORDED


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _normalize_classifier_entry(raw: dict[str, Any]) -> dict[str, str]:
    name = (
        raw.get("name")
        or raw.get("classifier")
        or raw.get("pack")
        or NOT_RECORDED
    )
    artifact_id = (
        raw.get("artifact_id")
        or raw.get("bundle_id")
        or raw.get("id")
        or raw.get("version")
        or NOT_RECORDED
    )
    manifest_sha = (
        raw.get("manifest_sha256")
        or raw.get("sha256")
        or raw.get("manifest_sha")
        or NOT_RECORDED
    )
    mode = raw.get("mode") or raw.get("rollout") or NOT_RECORDED
    return {
        "name": _str_or_not_recorded(name),
        "artifact_id": _str_or_not_recorded(artifact_id),
        "manifest_sha256": _str_or_not_recorded(manifest_sha),
        "mode": _str_or_not_recorded(mode),
    }


def parse_rco_suspects_json(data: dict[str, Any]) -> dict[str, Any]:
    counts_raw = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    by_conf = (
        counts_raw.get("by_confidence")
        if isinstance(counts_raw.get("by_confidence"), dict)
        else {}
    )
    total = _int_or_none(counts_raw.get("findings"))
    if total is None:
        total = _int_or_none(counts_raw.get("total"))
    if total is None and isinstance(data.get("findings"), list):
        total = len(data["findings"])

    critical = _int_or_none(by_conf.get("critical"))
    if critical is None:
        critical = _int_or_none(counts_raw.get("critical"))
    if critical is None and total is not None:
        critical = 0

    high = _int_or_none(by_conf.get("high"))
    if high is None:
        high = _int_or_none(counts_raw.get("high"))
    medium = _int_or_none(by_conf.get("medium"))
    if medium is None:
        medium = _int_or_none(counts_raw.get("medium"))
    low = _int_or_none(by_conf.get("low"))
    if low is None:
        low = _int_or_none(counts_raw.get("low"))

    scanned_files = _int_or_none(data.get("scanned"))
    if scanned_files is None:
        scanned_files = _int_or_none(data.get("scanned_files"))

    outcome = data.get("outcome")
    if not isinstance(outcome, str) or not outcome.strip():
        if total is None:
            outcome = NOT_RECORDED
        elif total == 0:
            outcome = "passed"
        elif (critical or 0) > 0 or (high or 0) > 0:
            outcome = "failed"
        else:
            outcome = "passed-with-findings"
    else:
        outcome = outcome.strip()

    classifiers_raw = data.get("classifiers")
    classifiers: list[dict[str, str]] = []
    if isinstance(classifiers_raw, list):
        for item in classifiers_raw:
            if isinstance(item, dict):
                classifiers.append(_normalize_classifier_entry(item))

    out: dict[str, Any] = {
        "outcome": outcome,
        "counts": {
            "total": total,
            "critical": critical,
            "high": high,
            "medium": medium,
            "low": low,
        },
        "scanned_files": scanned_files,
        "classifiers": classifiers,
    }
    rco_ver = data.get("rco_version") or data.get("version")
    if isinstance(rco_ver, str) and rco_ver.strip():
        out["rco_version"] = rco_ver.strip()
    return out


def detect_tool_version(cmd: list[str], dist_name: str) -> str | None:
    try:
        return importlib.metadata.version(dist_name)
    except importlib.metadata.PackageNotFoundError:
        pass
    try:
        proc = subprocess.run(
            [*cmd, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    combined = (proc.stdout + " " + proc.stderr).strip()
    match = VERSION_TOKEN_RE.search(combined)
    return match.group(1) if match else None


def _skip_manifest_dir(name: str) -> bool:
    return name in SKIP_SCAN_DIRS or name.startswith(".") or name.endswith(".egg-info")


def scan_repo_classifier_manifests(repo_dir: Path) -> list[dict[str, str]]:
    """discover classifier manifests only in src/ and repo-root python packages."""
    found: list[dict[str, str]] = []
    if not repo_dir.is_dir():
        return found
    try:
        roots = sorted(
            p for p in repo_dir.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and not _skip_manifest_dir(p.name)
            and (p.name == "src" or (p / "__init__.py").is_file())
        )
    except OSError:
        return found
    for scan_root in roots:
        for root, dirs, files in os.walk(scan_root):
            dirs[:] = sorted(d for d in dirs if not _skip_manifest_dir(d))
            for fname in sorted(files):
                lower = fname.lower()
                if not (lower.endswith(".json") and "manifest" in lower):
                    continue
                fpath = Path(root) / fname
                try:
                    raw_bytes = fpath.read_bytes()
                    data = json.loads(raw_bytes.decode("utf-8"))
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if not isinstance(data, dict):
                    continue
                if not (MANIFEST_MARKER_KEYS & set(data.keys())):
                    continue
                sha = data.get("manifest_sha256")
                if not isinstance(sha, str) or not sha.strip():
                    sha = hashlib.sha256(raw_bytes).hexdigest()
                entry = _normalize_classifier_entry(
                    {
                        "name": data.get("classifier") or data.get("pack") or data.get("name"),
                        "artifact_id": data.get("artifact_id") or data.get("bundle_id") or data.get("version"),
                        "manifest_sha256": sha,
                        "mode": data.get("mode") or data.get("classifier_mode"),
                    }
                )
                found.append(entry)
    return found


def build_security_provenance(
    repo_dir: Path,
    *,
    security_json: dict[str, Any] | None = None,
    rco_scan_json: dict[str, Any] | None = None,
    auto_collect: bool = True,
) -> dict[str, Any]:
    sec = security_json if isinstance(security_json, dict) else {}
    rco_in = sec.get("rco_scan") if isinstance(sec.get("rco_scan"), dict) else {}
    hc_in = sec.get("hc") if isinstance(sec.get("hc"), dict) else {}

    parsed_scan = parse_rco_suspects_json(rco_scan_json) if isinstance(rco_scan_json, dict) else None

    rco_version = rco_in.get("rco_version") or rco_in.get("version")
    if not rco_version and parsed_scan:
        rco_version = parsed_scan.get("rco_version")
    if not rco_version and auto_collect:
        rco_version = detect_tool_version(["rco"], "repo-context-optimizer")

    outcome = rco_in.get("outcome")
    if not outcome and parsed_scan:
        outcome = parsed_scan.get("outcome")

    counts_in = rco_in.get("counts") if isinstance(rco_in.get("counts"), dict) else {}
    scan_counts = parsed_scan["counts"] if parsed_scan else {}
    counts = {
        "total": _int_or_none(counts_in.get("total"))
        if counts_in.get("total") is not None
        else scan_counts.get("total"),
        "critical": _int_or_none(counts_in.get("critical"))
        if counts_in.get("critical") is not None
        else scan_counts.get("critical"),
        "high": _int_or_none(counts_in.get("high"))
        if counts_in.get("high") is not None
        else scan_counts.get("high"),
        "medium": _int_or_none(counts_in.get("medium"))
        if counts_in.get("medium") is not None
        else scan_counts.get("medium"),
        "low": _int_or_none(counts_in.get("low"))
        if counts_in.get("low") is not None
        else scan_counts.get("low"),
    }
    scanned_files = _int_or_none(rco_in.get("scanned_files"))
    if scanned_files is None and parsed_scan:
        scanned_files = parsed_scan.get("scanned_files")

    scan_classifiers: list[dict[str, str]] = []
    if isinstance(rco_in.get("classifiers"), list):
        for item in rco_in["classifiers"]:
            if isinstance(item, dict):
                scan_classifiers.append(_normalize_classifier_entry(item))
    elif parsed_scan and parsed_scan.get("classifiers"):
        scan_classifiers.extend(parsed_scan["classifiers"])

    hc_version = hc_in.get("version") or hc_in.get("hc_version")
    hc_runtime_version = hc_in.get("runtime_version") or hc_in.get("hc_runtime_version")
    if auto_collect:
        if not hc_version:
            hc_version = detect_tool_version(["hc"], "hybrid-classifier")
        if not hc_runtime_version:
            hc_runtime_version = detect_tool_version(["hc-runtime"], "hc-runtime")

    verification = hc_in.get("verification") or hc_in.get("verification_status")

    shipped_bundles: list[dict[str, str]] = []
    if isinstance(hc_in.get("bundles"), list):
        for item in hc_in["bundles"]:
            if isinstance(item, dict):
                shipped_bundles.append(_normalize_classifier_entry(item))
    elif auto_collect:
        shipped_bundles = scan_repo_classifier_manifests(repo_dir)

    return {
        "rco_scan": {
            "rco_version": _str_or_not_recorded(rco_version),
            "outcome": _str_or_not_recorded(outcome),
            "counts": counts,
            "scanned_files": scanned_files,
            "classifiers": scan_classifiers,
        },
        "hc": {
            "version": _str_or_not_recorded(hc_version),
            "runtime_version": _str_or_not_recorded(hc_runtime_version),
            "verification": _str_or_not_recorded(verification),
            "bundles": shipped_bundles,
        },
    }


def _format_classifier_list(items: list[dict[str, str]]) -> str:
    if not items:
        return "none"
    parts = []
    for item in items:
        parts.append(
            f"{BT}{item['name']}{BT} (id={BT}{item['artifact_id']}{BT}, "
            f"manifest_sha256={BT}{item['manifest_sha256']}{BT}, mode={BT}{item['mode']}{BT})"
        )
    return "; ".join(parts)


def _format_hc_versions(hc: dict[str, Any]) -> str:
    hc_v = hc.get("version", NOT_RECORDED)
    rt_v = hc.get("runtime_version", NOT_RECORDED)
    parts = []
    if hc_v != NOT_RECORDED:
        parts.append(f"hc {hc_v}")
    if rt_v != NOT_RECORDED:
        parts.append(f"hc-runtime {rt_v}")
    return ", ".join(parts) if parts else NOT_RECORDED


def render_security_provenance(provenance: dict[str, Any]) -> str:
    rco = provenance["rco_scan"]
    hc = provenance["hc"]
    counts = rco["counts"]
    has_counts = any(counts.get(k) is not None for k in ("total", "critical", "high", "medium", "low"))
    if has_counts:
        count_parts = []
        for k in ("total", "critical", "high", "medium", "low"):
            v = counts.get(k)
            count_parts.append(f"{k}={v if v is not None else NOT_RECORDED}")
        if rco.get("scanned_files") is not None:
            count_detail = ", ".join(count_parts) + f"; scanned={rco['scanned_files']}"
        else:
            count_detail = ", ".join(count_parts)
    else:
        count_detail = f"findings: {NOT_RECORDED}"

    lines = [
        "### security & provenance",
        "",
        f"- **rco security scan:** version {BT}{rco['rco_version']}{BT}; "
        f"outcome {BT}{rco['outcome']}{BT} ({count_detail})",
        f"- **scan classifiers:** {_format_classifier_list(rco['classifiers'])}",
        f"- **hc / hc-runtime:** version {BT}{_format_hc_versions(hc)}{BT}; "
        f"verification {BT}{hc['verification']}{BT}",
        f"- **shipped classifier bundles:** {_format_classifier_list(hc['bundles'])}",
    ]
    return "\n".join(lines)


def render_version_section(
    version: str,
    release_date: str,
    grouped_bullets: dict[str, list[str]],
    provenance: dict[str, Any],
) -> str:
    norm_ver = normalize_version(version)
    lines = [f"## {norm_ver} - {release_date}", ""]
    any_bullets = False
    for cat in CATEGORIES:
        items = grouped_bullets.get(cat) or []
        if not items:
            continue
        any_bullets = True
        lines.append(f"### {cat}")
        lines.append("")
        for item in items:
            lines.append(f"- {item}")
        lines.append("")
    if not any_bullets:
        lines.extend(["### changed", "", "- maintenance release.", ""])
    lines.append(render_security_provenance(provenance))
    return "\n".join(lines).rstrip() + "\n"


def _find_h2_spans(lines: list[str]) -> list[tuple[int, int, str]]:
    indices = [i for i, ln in enumerate(lines) if HEADING_H2_RE.match(ln)]
    spans: list[tuple[int, int, str]] = []
    for pos, start in enumerate(indices):
        end = indices[pos + 1] if pos + 1 < len(indices) else len(lines)
        spans.append((start, end, lines[start]))
    return spans


def merge_changelog_text(
    existing: str | None,
    version: str,
    new_section: str,
) -> str:
    norm_ver = normalize_version(version)
    section_block = new_section.replace("\r\n", "\n").strip()
    if existing is None or not existing.strip():
        return f"# Changelog\n\n{section_block}\n"

    text = existing.replace("\r\n", "\n")
    lines = text.splitlines()
    spans = _find_h2_spans(lines)
    ver_re = re.compile(
        rf"^##\s+v?{re.escape(norm_ver)}(?:\s|$)",
        re.IGNORECASE,
    )

    def _replace_span(start: int, end: int) -> str:
        prefix = "\n".join(lines[:start]).rstrip()
        suffix = "\n".join(lines[end:]).lstrip("\n").rstrip()
        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(section_block)
        if suffix:
            parts.append(suffix)
        return "\n\n".join(parts) + "\n"

    for start, end, heading in spans:
        if ver_re.match(heading):
            return _replace_span(start, end)

    for start, end, heading in spans:
        if UNRELEASED_H2_RE.match(heading):
            return _replace_span(start, end)

    if spans:
        first_start = spans[0][0]
        prefix = "\n".join(lines[:first_start]).rstrip()
        suffix = "\n".join(lines[first_start:]).lstrip("\n").rstrip()
        parts = []
        if prefix:
            parts.append(prefix)
        parts.append(section_block)
        if suffix:
            parts.append(suffix)
        return "\n\n".join(parts) + "\n"

    return f"{text.rstrip()}\n\n{section_block}\n"


PROVENANCE_LABELS = (
    "rco security scan",
    "scan classifiers",
    "hc / hc-runtime",
    "shipped classifier bundles",
)


def _visible_lines(lines: list[str]) -> list[str]:
    """exclude fenced examples and html comments from provenance checks."""
    out: list[str] = []
    fence = ""
    comment = False
    for line in lines:
        if fence:
            m = re.match(r"^ {0,3}(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = ""
            continue
        if comment:
            if "-->" in line:
                comment = False
            continue
        m = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if m:
            fence = m.group(1)
            continue
        if re.match(r"^\s*<!--", line):
            comment = "-->" not in line
            continue
        out.append(line)
    return out


def _provenance_block(section: list[str]) -> list[str] | None:
    visible = _visible_lines(section)
    for i, line in enumerate(visible):
        if SECURITY_PROVENANCE_H3_RE.match(line.strip()):
            block: list[str] = []
            for following in visible[i + 1:]:
                if re.match(r"^#{1,3}\s", following):
                    break
                block.append(following)
            return block
    return None


def _provenance_fields(block: list[str] | None) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in block or []:
        for label in PROVENANCE_LABELS:
            prefix = f"- **{label}:**"
            if line.startswith(prefix):
                value = line[len(prefix):].strip()
                if value:
                    fields[label] = value
    return fields


def _has_complete_provenance(section: list[str]) -> bool:
    fields = _provenance_fields(_provenance_block(section))
    return all(label in fields for label in PROVENANCE_LABELS)


def _existing_version_section(existing: str | None, version: str) -> list[str]:
    if not existing:
        return []
    lines = existing.replace("\r\n", "\n").splitlines()
    ver_re = re.compile(rf"^##\s+v?{re.escape(normalize_version(version))}(?:\s|$)", re.IGNORECASE)
    for start, end, heading in _find_h2_spans(lines):
        if ver_re.match(heading):
            return lines[start:end]
    return []


def _parse_classifier_list(text: str) -> list[dict[str, str]]:
    if text == "none":
        return []
    q = re.escape(BT)
    item = (
        q + "(.*?)" + q
        + r" \(id=" + q + "(.*?)" + q
        + ", manifest_sha256=" + q + "(.*?)" + q
        + ", mode=" + q + "(.*?)" + q + r"\)"
    )
    pattern = re.compile("(?:" + item + r")(?:; |\Z)")
    out: list[dict[str, str]] = []
    pos = 0
    while pos < len(text):
        m = pattern.match(text, pos)
        if not m or m.end() == pos:
            raise ValueError("cannot parse an existing classifier list")
        out.append({
            "name": m.group(1),
            "artifact_id": m.group(2),
            "manifest_sha256": m.group(3),
            "mode": m.group(4),
        })
        pos = m.end()
    if not out:
        raise ValueError("cannot parse an existing classifier list")
    return out


def parse_existing_provenance(section: list[str]) -> dict[str, Any] | None:
    block = _provenance_block(section)
    if block is None:
        return None
    fields = _provenance_fields(block)
    try:
        if not all(label in fields for label in PROVENANCE_LABELS):
            raise ValueError("incomplete provenance")
        q = re.escape(BT)
        scan = re.fullmatch(
            "version " + q + "(.*?)" + q + "; outcome " + q + "(.*?)" + q + r" \((.*)\)",
            fields["rco security scan"],
        )
        hc = re.fullmatch(
            "version " + q + "(.*?)" + q + "; verification " + q + "(.*)" + q,
            fields["hc / hc-runtime"],
        )
        if not scan or not hc:
            raise ValueError("unrecognized provenance")
        detail = scan.group(3)
        counts: dict[str, int | None] = {k: None for k in ("total", "critical", "high", "medium", "low")}
        scanned: int | None = None
        if detail != f"findings: {NOT_RECORDED}":
            parts = detail.split("; scanned=")
            if len(parts) > 2:
                raise ValueError("unrecognized scan counts")
            for part in parts[0].split(", "):
                key, sep, value = part.partition("=")
                if not sep or key not in counts:
                    raise ValueError("unrecognized scan counts")
                counts[key] = None if value == NOT_RECORDED else int(value)
            if len(parts) == 2:
                scanned = int(parts[1])
        hc_version = NOT_RECORDED
        runtime_version = NOT_RECORDED
        versions = hc.group(1)
        if versions != NOT_RECORDED:
            if versions.startswith("hc-runtime "):
                runtime_version = versions[len("hc-runtime "):]
            elif ", hc-runtime " in versions and versions.startswith("hc "):
                hc_version, runtime_version = versions[3:].split(", hc-runtime ", 1)
            elif versions.startswith("hc "):
                hc_version = versions[3:]
            else:
                raise ValueError("unrecognized hc version")
        return {
            "rco_scan": {
                "rco_version": scan.group(1),
                "outcome": scan.group(2),
                "counts": counts,
                "scanned_files": scanned,
                "classifiers": _parse_classifier_list(fields["scan classifiers"]),
            },
            "hc": {
                "version": hc_version,
                "runtime_version": runtime_version,
                "verification": hc.group(2),
                "bundles": _parse_classifier_list(fields["shipped classifier bundles"]),
            },
        }
    except ValueError as exc:
        raise ValueError(
            "existing security & provenance block is incomplete or unrecognized; "
            "fix that block or remove it before regenerating this version"
        ) from exc


def update_existing_provenance(
    repo_dir: Path,
    previous: dict[str, Any],
    *,
    security_json: dict[str, Any] | None,
    rco_scan_json: dict[str, Any] | None,
    auto_collect: bool,
) -> dict[str, Any]:
    merged = json.loads(json.dumps(previous))
    sec = security_json or {}
    rco_in = sec.get("rco_scan")
    hc_in = sec.get("hc")
    rco_in = rco_in if isinstance(rco_in, dict) else {}
    hc_in = hc_in if isinstance(hc_in, dict) else {}

    if rco_scan_json is not None:
        # a new scan replaces the whole previous scan result so counts from
        # different scans are never combined.
        merged["rco_scan"] = build_security_provenance(
            repo_dir,
            security_json={"rco_scan": rco_in},
            rco_scan_json=rco_scan_json,
            auto_collect=auto_collect,
        )["rco_scan"]
    else:
        rco = merged["rco_scan"]
        version = rco_in.get("rco_version") or rco_in.get("version")
        if version:
            rco["rco_version"] = _str_or_not_recorded(version)
        if rco_in.get("outcome"):
            rco["outcome"] = _str_or_not_recorded(rco_in["outcome"])
        counts = rco_in.get("counts")
        if isinstance(counts, dict):
            for key in rco["counts"]:
                if key in counts:
                    rco["counts"][key] = _int_or_none(counts[key])
        if "scanned_files" in rco_in:
            rco["scanned_files"] = _int_or_none(rco_in["scanned_files"])
        if isinstance(rco_in.get("classifiers"), list):
            rco["classifiers"] = [
                _normalize_classifier_entry(item)
                for item in rco_in["classifiers"] if isinstance(item, dict)
            ]

    hc = merged["hc"]
    for target, aliases in (
        ("version", ("version", "hc_version")),
        ("runtime_version", ("runtime_version", "hc_runtime_version")),
        ("verification", ("verification", "verification_status")),
    ):
        for alias in aliases:
            if hc_in.get(alias):
                hc[target] = _str_or_not_recorded(hc_in[alias])
                break
    if isinstance(hc_in.get("bundles"), list):
        hc["bundles"] = [
            _normalize_classifier_entry(item)
            for item in hc_in["bundles"] if isinstance(item, dict)
        ]
    return merged


def inspect_changelog(changelog_path: Path, version: str | None = None) -> dict[str, Any]:
    exists = changelog_path.is_file()
    result: dict[str, Any] = {
        "exists": exists,
        "path": str(changelog_path),
        "version": normalize_version(version) if version else None,
        "has_version": False,
        "has_security_provenance": False,
    }
    if not exists:
        return result
    lines = changelog_path.read_text(encoding="utf-8").replace("\r\n", "\n").splitlines()
    spans = _find_h2_spans(lines)
    if version:
        norm_ver = normalize_version(version)
        ver_re = re.compile(rf"^##\s+v?{re.escape(norm_ver)}(?:\s|$)", re.IGNORECASE)
        for start, end, heading in spans:
            if ver_re.match(heading):
                result["has_version"] = True
                result["has_security_provenance"] = _has_complete_provenance(lines[start:end])
                break
    elif spans:
        start, end, _ = spans[0]
        result["has_version"] = True
        result["has_security_provenance"] = _has_complete_provenance(lines[start:end])
    return result


def _load_json_file(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="si4ai changelog",
        description=(
            "generate, update, or verify a stamped CHANGELOG.md entry with "
            "per-v* rco security scan and hc classifier artifact provenance."
        ),
        epilog=(
            "examples:\n"
            "  si4ai changelog --repo . --version 0.3.1 --write\n"
            "  si4ai changelog --repo . --version 0.3.1 --security-json provenance.json --write\n"
            "  si4ai changelog --repo . --version 0.3.1 --rco-scan-json rco.json --format json\n"
            "  si4ai changelog --repo . --version 0.3.1 --check\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--repo", default=".", help="Path to the target git repository (default: .)")
    parser.add_argument("--version", required=True, help="Release version to stamp (e.g. 0.3.1 or v0.3.1)")
    parser.add_argument(
        "--date",
        default=None,
        help="Release date YYYY-MM-DD (default: existing stamped date, or today for a new entry)",
    )
    parser.add_argument(
        "--changelog",
        help="Path to CHANGELOG.md (default: <repo>/CHANGELOG.md)",
    )
    parser.add_argument("--from-tag", help="starting git tag/ref (default: latest reachable v* tag)")
    parser.add_argument("--to-ref", default="HEAD", help="ending git ref (default: HEAD)")
    parser.add_argument("--notes-file", help="Optional Markdown file with release bullets")
    parser.add_argument(
        "--pr-bodies-json",
        help="Optional JSON file mapping PR number strings to PR body text",
    )
    parser.add_argument(
        "--fetch-prs",
        action="store_true",
        help="Fetch PR bodies via gh to extract ## Changelog sections",
    )
    parser.add_argument(
        "--repo-slug",
        help="Optional OWNER/REPO passed to gh when --fetch-prs is set",
    )
    parser.add_argument(
        "--security-json",
        help="structured JSON file with rco_scan and hc provenance fields",
    )
    parser.add_argument(
        "--rco-scan-json",
        help="raw rco suspects --json report file to merge into provenance",
    )
    parser.add_argument(
        "--auto-collect",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="auto-collect missing rco/hc versions and classifier manifests from src/ and repo-root packages (default: on)",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="Write the updated CHANGELOG.md to disk (default: preview only)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify CHANGELOG.md already has ## <version> and ### security & provenance",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument(
        "--format",
        choices=("md", "markdown", "json"),
        default="md",
        help="Output format (default: md)",
    )
    fmt.add_argument("--md", dest="format", action="store_const", const="md", help="shorthand for --format md")
    fmt.add_argument("--json", dest="format", action="store_const", const="json", help="shorthand for --format json")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    repo_dir = Path(args.repo).resolve()
    changelog_path = Path(args.changelog).resolve() if args.changelog else repo_dir / "CHANGELOG.md"
    norm_ver = normalize_version(args.version)

    if args.check:
        status = inspect_changelog(changelog_path, norm_ver)
        ok = status["exists"] and status["has_version"] and status["has_security_provenance"]
        payload = {"ok": ok, **status}
        if args.format == "json":
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            state = "ok" if ok else "FAIL"
            print(
                f"[{state}] changelog: path={changelog_path} version={norm_ver} "
                f"exists={status['exists']} has_version={status['has_version']} "
                f"has_security_provenance={status['has_security_provenance']}"
            )
        return 0 if ok else 1

    from_tag = args.from_tag or detect_previous_tag(repo_dir, args.to_ref, norm_ver)
    pr_bodies: dict[int, str] = {}
    if args.pr_bodies_json:
        raw_map = _load_json_file(Path(args.pr_bodies_json))
        for k, v in raw_map.items():
            if isinstance(v, str):
                pr_bodies[int(k)] = v

    security_data = _load_json_file(Path(args.security_json)) if args.security_json else None
    rco_scan_data = _load_json_file(Path(args.rco_scan_json)) if args.rco_scan_json else None

    grouped = gather_release_bullets(
        repo_dir,
        from_tag=from_tag,
        to_ref=args.to_ref,
        notes_file=Path(args.notes_file) if args.notes_file else None,
        pr_bodies=pr_bodies,
        fetch_prs=args.fetch_prs,
        repo_slug=args.repo_slug,
    )
    existing = changelog_path.read_text(encoding="utf-8") if changelog_path.is_file() else None
    previous_section = _existing_version_section(existing, norm_ver)
    try:
        previous = parse_existing_provenance(previous_section)
    except ValueError as exc:
        parser.error(str(exc))
    if args.date is None:
        previous_date = (
            re.match(r"^##\s+\S+\s+-\s+(\d{4}-\d{2}-\d{2})\s*$", previous_section[0])
            if previous_section else None
        )
        args.date = previous_date.group(1) if previous_date else dt.date.today().isoformat()
    if previous is not None:
        provenance = update_existing_provenance(
            repo_dir,
            previous,
            security_json=security_data,
            rco_scan_json=rco_scan_data,
            auto_collect=args.auto_collect,
        )
    else:
        provenance = build_security_provenance(
            repo_dir,
            security_json=security_data,
            rco_scan_json=rco_scan_data,
            auto_collect=args.auto_collect,
        )
    section = render_version_section(norm_ver, args.date, grouped, provenance)
    updated = merge_changelog_text(existing, norm_ver, section)

    wrote = False
    if args.write:
        changelog_path.parent.mkdir(parents=True, exist_ok=True)
        changelog_path.write_text(updated, encoding="utf-8")
        wrote = True

    if args.format == "json":
        payload = {
            "version": norm_ver,
            "date": args.date,
            "from_tag": from_tag,
            "to_ref": args.to_ref,
            "changelog_path": str(changelog_path),
            "wrote": wrote,
            "bullets": grouped,
            "security_provenance": provenance,
            "section": section,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(section, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
