"""Low-token diagnosis of failed GitHub Actions runs (stdlib only).

Usage:
  si4ai ci triage [<run-id> | --pr N] [--repo OWNER/REPO] [--job NAME_OR_ID]
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlencode

CACHE_VERSION = 1
FAILED = {"failure", "startup_failure"}
CANCELLED = {"cancelled"}
ERROR_RE = re.compile(r"^##\[error\](.*)$|^::error(?: [^:]*)?::(.*)$")
GENERIC_RE = re.compile(
    r"^(?:Process completed with exit code \d+\.?|The operation was canceled\.?|"
    r"exit code \d+|The action has timed out.*)$", re.I
)
ANSI_RE = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]"
)
TIME_RE = re.compile(r"^\ufeff?(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z) ?")
EXC_RE = re.compile(
    r"^(?:[A-Za-z_][\w.]*\.)?(?:[A-Za-z_]\w*(?:Error|Exception|Exit)|"
    r"Error|Exception|Failed|AssertionError|KeyboardInterrupt)(?::.*)?$"
)
LOC_RE = re.compile(
    r"^\s*((?:[A-Za-z]:)?[^:\n]+?\.(?:py|[A-Za-z0-9]+)):(\d+):(?:\s*(.*))?$"
)


class TriageError(Exception):
    """An actionable triage error."""


def short(text: str, limit: int = 220) -> str:
    text = " ".join(str(text).split())
    text = text.replace("\x60", "'")
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def strip_ansi(text: str) -> str:
    text = ANSI_RE.sub("", text)
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)


def redact(text: str) -> str:
    text = re.sub(
        r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?(?:-----END [A-Z0-9 ]+-----|\Z)",
        "[REDACTED PEM]", text,
    )
    patterns = [
        r"\bgithub_pat_[A-Za-z0-9_]{10,}",
        r"\bgh[pousr]_[A-Za-z0-9]{16,}",
        r"\b(?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}\b",
        r"\bxox[abposr]-[A-Za-z0-9-]{8,}",
        r"\bpypi-AgE[A-Za-z0-9_-]{16,}",
        r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{16,}",
        r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",
    ]
    for pattern in patterns:
        text = re.sub(pattern, "[REDACTED]", text)
    text = re.sub(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+", r"\1 [REDACTED]", text)
    text = re.sub(r"(?i)(authorization[\"']?\s*[:=]\s*[\"']?Basic)\s+[A-Za-z0-9._~+/=-]+",
                  r"\1 [REDACTED]", text)
    text = re.sub(r"(?i)(authorization[\"']?\s*[:=]\s*)(?:token|digest)?\s*([^\s,;]+)",
                  lambda m: m.group(0) if re.match(r"(?i)(bearer|basic)$", m.group(2))
                  else m.group(1) + "[REDACTED]", text)
    text = re.sub(r"(?i)(https?://)([^\s/@:]+):([^\s/@]+)@", r"\1[REDACTED]@", text)
    text = re.sub(
        r"""(?ix)
        (\b(?:[A-Za-z0-9_-]*(?:token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key)
        |aws_secret_access_key)\b["']?\s*[:=]\s*)
        ("[^"\n]*"|'[^'\n]*'|[^\s,;&]+)
        """,
        lambda m: m.group(1) + "[REDACTED]", text,
    )
    text = re.sub(r"(?i)([?&](?:sig|signature|access_token|key|token)=)[^&\s]+",
                  r"\1[REDACTED]", text)
    return text


def redact_tree(value):
    if isinstance(value, str):
        return redact(strip_ansi(value))
    if isinstance(value, list):
        return [redact_tree(v) for v in value]
    if isinstance(value, dict):
        return {k: redact_tree(v) for k, v in value.items()}
    return value


def error_text(line: str) -> str | None:
    m = ERROR_RE.match(line.strip())
    if not m:
        return None
    return (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()


def clean_log(text: str) -> list[tuple[str, str, str]]:
    """Return (timestamp, gh step name, cleaned text), redacted before parsing."""
    meta: list[tuple[str, str]] = []
    lines: list[str] = []
    text = strip_ansi(text).replace("\r\n", "\n").replace("\r", "\n")
    for line in text.split("\n"):
        step = ""
        parts = line.split("\t", 2)
        if len(parts) == 3 and TIME_RE.match(parts[2]):
            step, line = parts[1], parts[2]
        m = TIME_RE.match(line)
        stamp = m.group(1) if m else ""
        if m:
            line = line[m.end():]
        meta.append((stamp, step))
        lines.append(line)
    # Preserve line alignment when a secret spans several lines.
    joined = "\n".join(lines)
    joined = re.sub(
        r"-----BEGIN [A-Z0-9 ]+-----[\s\S]*?(?:-----END [A-Z0-9 ]+-----|\Z)",
        lambda m: "[REDACTED PEM]" + "\n" * m.group(0).count("\n"), joined,
    )
    out = [redact(line) for line in joined.split("\n")]
    return [(meta[i][0], meta[i][1], out[i]) for i in range(len(lines))]


def failed_steps(job: dict) -> list[dict]:
    return [s for s in (job.get("steps") or [])
            if s.get("conclusion") in ("failure", "timed_out", "startup_failure")]


def noise(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if s in ("##[endgroup]", "Post job cleanup.", "Cleaning up orphan processes"):
        return True
    if s.startswith(("##[group]", "##[debug]", "##[notice]", "##[section]")):
        return True
    e = error_text(s)
    return e is not None and bool(GENERIC_RE.match(e))


def split_segments(records: list[tuple[str, str, str]]) -> list[list[tuple[str, str, str]]]:
    segments: list[list[tuple[str, str, str]]] = []
    current: list[tuple[str, str, str]] = []
    for rec in records:
        s = rec[2]
        if s.startswith("##[group]Run ") or s == "Post job cleanup." or s == "Cleaning up orphan processes":
            if current:
                segments.append(current)
            current = []
        current.append(rec)
    if current:
        segments.append(current)
    return segments


def remove_echo(segment: list[tuple[str, str, str]]) -> list[str]:
    """Drop the workflow source and environment that GitHub echoes before a step runs."""
    lines = [r[2] for r in segment]
    if lines and lines[0].startswith("##[group]"):
        for i in range(1, len(lines)):
            if lines[i] == "##[endgroup]":
                return lines[i + 1:]
        return []
    return lines


def in_step(stamp: str, step: dict) -> bool:
    if not stamp:
        return False
    start, end = step.get("started_at") or "", step.get("completed_at") or ""
    sec = stamp[:19]
    return bool(start) and sec >= start[:19] and (not end or sec <= end[:19])


def failing_log(text: str, job: dict) -> list[str]:
    """Extract only the failed step(s), excluding echoed commands and later cleanup."""
    records = clean_log(text)
    steps = failed_steps(job)
    names = {s.get("name") for s in steps}
    tagged = [r for r in records if r[1] and r[1] in names]
    if tagged:
        records = tagged
    segments = split_segments(records)
    if not segments:
        return []

    def usable(seg):
        return bool(seg) and seg[0][2] not in ("Post job cleanup.", "Cleaning up orphan processes")

    segments = [s for s in segments if usable(s)]
    if not segments:
        return []
    selected: list[int] = []
    for step in steps:
        candidates = []
        for i, seg in enumerate(segments):
            if seg[0][1] and seg[0][1] == step.get("name"):
                candidates.append(i)
            elif in_step(seg[0][0], step):
                candidates.append(i)
            elif any(error_text(r[2]) is not None and in_step(r[0], step) for r in seg):
                candidates.append(i)
        marked = [i for i in candidates
                  if any(error_text(r[2]) is not None and
                         (not r[0] or not step.get("started_at") or in_step(r[0], step))
                         for r in segments[i])]
        if marked:
            terminal = [i for i in marked
                        if any((error_text(r[2]) or "").startswith("Process completed with exit code")
                               and (not r[0] or in_step(r[0], step))
                               for r in segments[i])]
            # Keep the segment containing the first terminal error and earlier
            # error-bearing segments within this step (for example composite actions).
            chosen = [i for i in marked if i <= terminal[0]] if terminal else marked
        else:
            chosen = candidates[-1:] if candidates else []
        for i in chosen:
            if i not in selected:
                selected.append(i)
    if not selected:
        marked = [i for i, seg in enumerate(segments)
                  if any(error_text(r[2]) is not None for r in seg)]
        if marked:
            terminal = [i for i in marked
                        if any((error_text(r[2]) or "").startswith("Process completed with exit code")
                               for r in segments[i])]
            first = terminal[0] if terminal else marked[-1]
            selected = [i for i in marked if i <= first]
        elif len(segments) == 1:
            selected = [0]
        else:
            selected = [len(segments) - 1]
    lines: list[str] = []
    for i in sorted(selected):
        lines.extend(remove_echo(segments[i]))
    # Ignore anything after the final process failure marker in the last segment.
    for i in range(len(lines) - 1, -1, -1):
        if (error_text(lines[i]) or "").startswith("Process completed with exit code"):
            lines = lines[: i + 1]
            break
    return lines


def norm_path(path: str) -> str:
    p = path.strip().replace("\\", "/")
    m = re.match(r"^(?:/[^/\s]+/runner/work/[^/]+/[^/]+|[A-Za-z]:/a/[^/]+/[^/]+|/github/workspace)/(.*)$", p)
    if m:
        return m.group(1)
    return p


def external(path: str) -> bool:
    p = path.replace("\\", "/").lower()
    if "site-packages/" in p or "dist-packages/" in p or "<frozen" in p:
        return True
    if re.search(r"(?:hostedtoolcache|/usr/(?:local/)?lib(?:64)?/python|/lib/python\d)", p):
        return True
    return False


def normalize(message: str) -> str:
    s = " ".join(message.split())
    s = re.sub(r"0x[0-9a-fA-F]+", "0xADDR", s)
    s = re.sub(r"(?:/[^/\s]+/runner/work/[^/\s]+/[^/\s]+|[A-Za-z]:\\+a\\+[^\\\s]+\\+[^\\\s]+)/?", "", s)
    s = re.sub(r"(?:/tmp|/var/folders|[A-Za-z]:\\[^ \n]*\\Temp)[/\\][^\s'\"]*pytest[^\s'\"]*",
               "<tmp>", s)
    s = re.sub(r"\b\d+(?:\.\d+)?s\b(?=\s*$)", "<time>", s)
    return s.strip()


def finding(kind: str, error: str, location: str = "", tests: list[str] | None = None,
            repro: str = "") -> dict:
    tests = list(tests or [])
    error = normalize(error)
    if not repro:
        if tests and kind == "pytest":
            repro = "python -m pytest -q " + shlex.quote(tests[0])
        elif kind == "unittest" and tests:
            repro = "python -m unittest " + shlex.quote(tests[0])
        else:
            repro = {
                "collection": "python -m pytest --collect-only -q",
                "install": "python -m pip check",
                "hygiene": "python tools/check_hygiene.py --root . --staged --strict",
                "pr_text": "python tools/check_pr_text.py file <saved-pr-text>",
                "codeql": "codeql database analyze <database> --format=sarif-latest",
                "gate": "check the planned jobs in ci/gate.toml and rerun the failed jobs",
            }.get(kind, "")
    return {"kind": kind, "error": short(error, 400), "location": norm_location(location),
            "tests": tests, "repro": repro}


def norm_location(location: str) -> str:
    m = re.match(r"^(.*):(\d+)$", location or "")
    if not m:
        return norm_path(location or "")
    return f"{norm_path(m.group(1))}:{m.group(2)}"


def locations(lines: list[str]) -> str:
    """Last repository location in a traceback; library frames are a last resort."""
    local, other = "", ""
    for line in lines:
        m = re.match(r'^\s*File "([^"]+)", line (\d+)', line)
        if m:
            path, num = m.group(1), m.group(2)
        else:
            m = re.match(r"^((?:[A-Za-z]:)?[^\s:]+\.(?:py|pyi|js|ts|yml|yaml|toml|sh)):(\d+)(?::|$)", line.strip())
            if not m:
                continue
            path, num = m.group(1), m.group(2)
        loc = f"{norm_path(path)}:{num}"
        other = loc
        if not external(path):
            local = loc
    return local or other


def split_test(rest: str) -> tuple[str, str]:
    depth = 0
    for i, ch in enumerate(rest):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth:
            depth -= 1
        elif depth == 0 and rest.startswith(" - ", i):
            return rest[:i].strip(), rest[i + 3:].strip()
    return rest.strip(), ""


def pytest_sections(lines: list[str]) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    active = False
    for line in lines:
        s = line.strip()
        banner = re.match(r"^={3,}\s*(.*?)\s*={3,}$", s)
        if banner:
            title = banner.group(1)
            if title in ("FAILURES", "ERRORS"):
                active = True
                current = None
                continue
            if active:
                active = False
                current = None
        m = re.match(r"^_{3,}\s+(.+?)\s+_{3,}$", s)
        if m and (active or not s.startswith("_ _")):
            current = []
            sections[m.group(1).strip()] = current
            continue
        if active and current is not None:
            current.append(line)
    return sections


def section_error(lines: list[str]) -> str:
    errors = [re.sub(r"^E\s+", "", l.strip()) for l in lines if re.match(r"^\s*E(?:\s|$)", l)]
    for e in errors:
        if EXC_RE.match(e.strip()) or e.strip().startswith(("assert ", "AssertionError")):
            return e.strip()
    for e in errors:
        if e.strip():
            return e.strip()
    for line in reversed(lines):
        if EXC_RE.match(line.strip()):
            return line.strip()
    return ""


def parse_pytest(lines: list[str]) -> list[dict]:
    sections = pytest_sections(lines)
    out: list[dict] = []
    used: set[str] = set()
    for line in lines:
        m = re.match(r"^\s*(FAILED|ERROR)\s+(.+?\.py(?:::.*)?)$", line)
        if not m:
            continue
        node, message = split_test(m.group(2))
        node = norm_path(node)
        parts = node.split("::")
        candidates = []
        if len(parts) > 1:
            candidates = [".".join(parts[1:]), parts[-1], "::".join(parts[1:]), node]
        else:
            candidates = [f"ERROR collecting {node}", f"ERROR at setup of {node}", node]
        key = next((c for c in candidates if c in sections), None)
        detail = sections.get(key, []) if key else []
        if key:
            used.add(key)
        err = message or section_error(detail) or "test failed"
        detail_err = section_error(detail)
        if detail_err and (err.endswith("...") or err.endswith("...[truncated]")):
            err = detail_err
        loc = locations(detail) or parts[0]
        kind = "collection" if m.group(1) == "ERROR" and len(parts) == 1 else "pytest"
        repro = ""
        if kind == "collection":
            repro = "python -m pytest --collect-only -q " + shlex.quote(parts[0])
        out.append(finding(kind, err, loc, [node], repro))

    # pytest -rN or interrupted runs may omit the short summary.
    if out:
        return out
    for key, detail in sections.items():
        if key in used:
            continue
        if key.startswith("ERROR collecting ") or key.startswith("ERROR at setup of ") or key.startswith("ERROR at teardown of "):
            target = key.split(" of ", 1)[-1] if " of " in key else key[len("ERROR collecting "):]
            collection = key.startswith("ERROR collecting ")
        else:
            target = key
            collection = False
        err = section_error(detail)
        if not err:
            continue
        loc = locations(detail)
        if "::" not in target and not collection:
            test_files = []
            for d in detail:
                m = re.match(r"^((?:[A-Za-z]:)?[^\s:]+\.py):\d+:", d.strip())
                if m and not external(m.group(1)):
                    test_files.append(norm_path(m.group(1)))
            if test_files:
                target = f"{test_files[0]}::{key}"
        repro = ""
        if collection:
            repro = "python -m pytest --collect-only -q " + shlex.quote(norm_path(target))
        out.append(finding("collection" if collection else "pytest", err, loc,
                           [norm_path(target)], repro))
    return out


def parse_unittest(lines: list[str]) -> list[dict]:
    out = []
    for i, line in enumerate(lines):
        m = re.match(r"^(FAIL|ERROR): (\w+) \(([^)]+)\)", line.strip())
        if not m:
            continue
        block = []
        for nxt in lines[i + 1:]:
            if re.match(r"^={20,}$", nxt.strip()) and block:
                break
            if re.match(r"^-{20,}$", nxt.strip()) and block and any(EXC_RE.match(x.strip()) for x in block):
                break
            if re.match(r"^(FAIL|ERROR): ", nxt.strip()):
                break
            block.append(nxt)
        err = ""
        for b in reversed(block):
            if EXC_RE.match(b.strip()):
                err = b.strip()
                break
        name = m.group(3)
        test = name if name.endswith("." + m.group(2)) else name + "." + m.group(2)
        out.append(finding("unittest", err or "test failed", locations(block), [test]))
    return out


def parse_hygiene(lines: list[str], job_name: str) -> list[dict]:
    out: list[dict] = []
    hygiene_report = any(l.strip().startswith("hygiene report:") for l in lines) or "hygiene" in job_name.lower()
    for i, line in enumerate(lines):
        s = line.strip()
        if hygiene_report and re.match(r"^\d+ finding\(s\):$", s):
            for nxt in lines[i + 1:]:
                t = nxt.strip()
                if not t.startswith("- "):
                    break
                body = t[2:].strip()
                kind, sep, where = body.partition(" in ")
                loc = where if sep else ""
                file_line = re.match(r"^(.+?):(\d+)(?::.*)?$", loc)
                if file_line and not loc.startswith(("PR ", "git commit ")):
                    loc = f"{file_line.group(1)}:{file_line.group(2)}"
                category = "pr_text" if loc.startswith(("PR title", "PR body")) else "hygiene"
                repro = ""
                if loc.startswith("git commit "):
                    repro = "python tools/check_hygiene.py --root . --base HEAD^ --head HEAD --strict"
                out.append(finding(category, kind if sep else body, loc, repro=repro))
        m = re.match(r"^pr[-_]text hygiene FAIL:\s*\d+ hit", s)
        if m:
            start = len(out)
            for nxt in lines[i + 1:]:
                if not nxt.startswith((" ", "\t")) or not nxt.strip():
                    break
                t = nxt.strip()
                fm = re.match(r"^(.+?:(\d+)):\s*(.+)$", t)
                if fm:
                    out.append(finding("pr_text", fm.group(3), fm.group(1)))
                else:
                    out.append(finding("pr_text", t))
            if len(out) == start:
                out.append(finding("pr_text", s))
        if s.startswith("pr-text ERROR:") or s.startswith("check_hygiene:"):
            out.append(finding("pr_text" if s.startswith("pr-text") else "hygiene", s))
        if re.search(r"scheduled pr_text sweep failed", s):
            out.append(finding("pr_text", error_text(s) or s))
    return out


def parse_log(lines: list[str], job: dict, annotations: list[dict]) -> tuple[list[dict], str]:
    name = str(job.get("name") or "")
    low = name.lower()
    steps = " ".join(str(s.get("name") or "") for s in failed_steps(job))
    context = (low + " " + steps).lower()
    errors = [e for e in (error_text(l) for l in lines) if e and not GENERIC_RE.match(e)]
    failure_annotations = []
    for a in annotations:
        if a.get("annotation_level") != "failure":
            continue
        msg = str(a.get("message") or "").strip()
        if not msg or GENERIC_RE.match(msg):
            continue
        path = str(a.get("path") or "")
        line = a.get("start_line")
        loc = f"{path}:{line}" if path and path not in (".github", ".") and line else ""
        title = str(a.get("title") or "").strip()
        if title and title not in msg:
            msg = f"{title}: {msg}"
        failure_annotations.append((msg, loc))

    out = parse_pytest(lines)
    if not out:
        out = parse_unittest(lines)
    hygiene = parse_hygiene(lines, name)
    if not out:
        out.extend(hygiene)

    if not out and ("codeql" in context or "code scanning" in context):
        for msg, loc in failure_annotations:
            out.append(finding("codeql", msg, loc))
        for i, line in enumerate(lines):
            s = line.strip()
            e = error_text(s)
            if e is None:
                m = re.match(r"^(?:ERROR|Error|error|A fatal error occurred):\s*(.+)$", s)
                if m:
                    e = m.group(1)
            if e and not GENERIC_RE.match(e):
                out.append(finding("codeql", e, locations(lines[max(0, i - 8):i + 1])))

    if not out and (is_gate(name) or re.search(r"(^|[\s/_\-])reuse($|[\s/_\-])", low)):
        for e in errors:
            out.append(finding("gate", e))
        if not out:
            for msg, loc in failure_annotations:
                out.append(finding("gate", msg, loc))
        if not out:
            for line in lines:
                if re.search(r"(?i)(reuse|fingerprint|gate).*(mismatch|refused|failed|invalid)|mismatch.*(reuse|fingerprint)", line):
                    out.append(finding("gate", line.strip()))

    if not out:
        for i, line in enumerate(lines):
            s = line.strip()
            if re.match(
                r"^(?:ERROR:\s*(?:Could not|No matching distribution|ResolutionImpossible|"
                r"Failed building|Failed to build|Cannot install|Cannot uninstall|"
                r"pip(?:'s)? dependency|Package .* not found|.*resolution)|"
                r"error:\s*(?:subprocess-exited-with-error|metadata-generation-failed|"
                r"externally-managed-environment|could not|No solution found)|"
                r"pip(?:3)?:.*error:)", s, re.I,
            ):
                out.append(finding("install", s, repro="python -m pip install -e ."))
            elif re.match(r"(?i)^.*(?:reuse|fingerprint).*(?:mismatch|does not match)", s):
                out.append(finding("gate", error_text(s) or s))

    if not out:
        for i, line in enumerate(lines):
            s = re.sub(r"^E\s+", "", line.strip())
            if re.match(r"^(?:ImportError|ModuleNotFoundError)(?::|\s|$)", s):
                m = re.search(r"No module named ['\"]([^'\"]+)", s)
                repro = f"python -m pip install {shlex.quote(m.group(1).split('.')[0])}" if m else ""
                out.append(finding("collection", s, locations(lines[max(0, i - 12):i + 2]), repro=repro))
        if not out and any("error" in l.lower() and "collect" in l.lower() for l in lines):
            for i, line in enumerate(lines):
                s = re.sub(r"^E\s+", "", line.strip())
                if s.startswith(("SyntaxError:", "IndentationError:", "ERROR collecting ")):
                    out.append(finding("collection", s, locations(lines)))

    # Missing modules also need an installation command before reproducing the test.
    for f in out:
        m = re.search(r"(?:No module named|ModuleNotFoundError:.*?named) ['\"]([\w.]+)['\"]", f["error"])
        if m:
            test_hint = f["repro"]
            install = "python -m pip install " + shlex.quote(m.group(1).split(".")[0])
            f["repro"] = f"{install} && {test_hint}" if test_hint and test_hint != install else install
    if out:
        return out, "structured"

    # Meaningful annotations are useful, but the explicit fallback remains a bounded tail.
    tail = [short(l, 300) for l in lines if not noise(l)][-15:]
    return [], "fallback" if tail or not failure_annotations else "annotation"


def is_gate(name: str) -> bool:
    leaf = re.sub(r"\s*\([^)]*\)\s*$", "", name.split(" / ")[-1]).strip().lower()
    return leaf in ("ci_gate", "os_gate", "ci-gate", "os-gate")


def leg_name(name: str) -> str:
    m = re.fullmatch(r"pytest_py(\d+)", name)
    if m:
        return "py" + m.group(1)
    leaf = name.split(" / ")[-1]
    m = re.fullmatch(r"pytest_(?:windows|macos|os|linux)\s*\((.+)\)", leaf)
    if m:
        return m.group(1).replace(", ", " ")
    return name


def classify(jobs: list[dict], run_conclusion: str | None = None) -> tuple[list[dict], list[dict]]:
    primary, secondary, gates = [], [], []
    for job in jobs:
        c = job.get("conclusion")
        if c in CANCELLED:
            secondary.append(dict(job, reason="cancelled"))
        elif c == "timed_out":
            secondary.append(dict(job, reason="timed_out"))
        elif c in FAILED and is_gate(str(job.get("name") or "")):
            gates.append(job)
        elif c in FAILED or c == "action_required":
            primary.append(job)
    # With no primary failed job, diagnose the gate itself (for example a skipped
    # job whose reuse evidence was refused), unless the whole run was cancelled.
    promote = not primary and (
        run_conclusion == "failure"
        or not any(item["reason"] in ("cancelled", "timed_out") for item in secondary)
    )
    for gate in gates:
        if promote:
            primary.append(gate)
        else:
            secondary.append(dict(gate, reason="gate"))
    return primary, secondary


def gh(args: list[str]) -> str:
    try:
        exe = shutil.which("gh")
        prefix = [exe or "gh"]
        if exe and os.name == "nt" and exe.lower().endswith((".cmd", ".bat")):
            prefix = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", exe]
        if len(prefix) > 1:  # cmd.exe splits on & in query strings unless quoted
            args = ['"' + a.replace('"', '\"') + '"' if any(c in a for c in '&|<>^()') else a
                    for a in args]
        p = subprocess.run([*prefix, *args], capture_output=True, check=False, timeout=90)
    except FileNotFoundError as exc:
        raise TriageError("gh is not installed; install GitHub CLI and set GH_TOKEN.") from exc
    except subprocess.TimeoutExpired as exc:
        raise TriageError("GitHub CLI timed out; check network access and retry.") from exc
    if p.returncode:
        raise TriageError(short(redact(strip_ansi(p.stderr.decode("utf-8", "replace"))), 500)
                          or f"gh exited {p.returncode}")
    return p.stdout.decode("utf-8", "replace")


def api(path: str):
    try:
        return json.loads(gh(["api", path]))
    except json.JSONDecodeError as exc:
        raise TriageError(f"GitHub returned invalid JSON for {path}; retry or check gh authentication.") from exc


def download_log(repo: str, job_id: int) -> str:
    path = f"repos/{repo}/actions/jobs/{job_id}/logs"
    try:
        return gh(["api", path])
    except TriageError as exc:
        if "--allow-escape-sequences" in str(exc):
            return gh(["api", path, "--allow-escape-sequences"])
        raise


def pages(path: str, key: str | None = None) -> list:
    out = []
    page = 1
    while True:
        sep = "&" if "?" in path else "?"
        data = api(f"{path}{sep}per_page=100&page={page}")
        items = (data.get(key) or []) if key else data
        if not isinstance(items, list):
            raise TriageError(f"unexpected GitHub response for {path}; check repository access.")
        out.extend(items)
        if len(items) < 100:
            return out
        page += 1


def number(value: str, label: str) -> str:
    if not re.fullmatch(r"[1-9]\d*", str(value)):
        raise TriageError(f"{label} must be a positive numeric id, got {short(str(value), 80)!r}; "
                          "run si4ai ci triage --help.")
    return str(value)


def is_ci(run: dict) -> bool:
    path = str(run.get("path") or "").split("@")[0]
    return str(run.get("name") or "").lower() == "ci" or path == ".github/workflows/ci.yml"


def choose_run(repo: str, args) -> dict:
    if args.run_id:
        return api(f"repos/{repo}/actions/runs/{number(args.run_id, 'run-id')}")
    params: dict[str, str] = {}
    if args.pr:
        pr = api(f"repos/{repo}/pulls/{number(args.pr, '--pr')}")
        params["head_sha"] = pr["head"]["sha"]
    else:
        p = subprocess.run(["git", "branch", "--show-current"], capture_output=True, text=True, check=False) \
            if shutil.which("git") else None
        branch = p.stdout.strip() if p and p.returncode == 0 else ""
        if branch:
            params["branch"] = branch
    query = dict(params, per_page="100")
    runs = api(f"repos/{repo}/actions/runs?{urlencode(query)}").get("workflow_runs") or []
    if not runs:
        target = f"PR {args.pr} head {params.get('head_sha', '')[:8]}" if args.pr else "the current branch"
        raise TriageError(f"no workflow runs found for {target} in {repo}; pass an explicit run id "
                          "or check --repo OWNER/REPO.")
    ci = [r for r in runs if is_ci(r)]
    runs = ci or runs
    runs = sorted(runs, key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0)), reverse=True)
    completed = [r for r in runs if r.get("status") == "completed" or r.get("conclusion") in FAILED]
    if completed:
        return completed[0]
    return runs[0]


def cache_path(repo: str, run: dict, selected: dict | None) -> Path:
    base = os.environ.get("XDG_CACHE_HOME", "").strip()
    root = Path(base) if base else Path.home() / ".cache"
    owner, name = repo.split("/", 1)
    # Encode leading dots so owner/name can never escape the cache directory.
    def encode(part: str) -> str:
        return part.replace(".", "%2E")
    suffix = f"job-{selected['id']}" if selected else "all"
    return root / "si4ai" / "ci-triage" / encode(owner.lower()) / encode(name.lower()) / \
        str(run["id"]) / str(run.get("run_attempt") or 1) / f"v{CACHE_VERSION}-{suffix}.json"


def select_job(jobs: list[dict], wanted: str) -> dict:
    for key in (str(wanted),):
        exact = [j for j in jobs if str(j.get("id")) == key or str(j.get("name")) == key]
        if len(exact) == 1:
            return exact[0]
    w = wanted.casefold()
    matches = [j for j in jobs if w in (str(j.get("name") or "").casefold(),
                                        leg_name(str(j.get("name") or "")).casefold())]
    if not matches:
        matches = [j for j in jobs if w in str(j.get("name") or "").casefold()]
    if len(matches) == 1:
        return matches[0]
    choices = matches or jobs
    listing = "; ".join(f"{j.get('id')}={short(str(j.get('name') or ''), 80)}" for j in choices[:12])
    reason = "matches several jobs" if matches else "matches no job"
    raise TriageError(f"--job {short(wanted, 80)!r} {reason}; pass one numeric job id or exact name. "
                      f"Jobs: {listing}")


def read_cache(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("version") == CACHE_VERSION and isinstance(data.get("report"), dict):
            return data["report"]
    except (OSError, ValueError):
        pass
    return None


def write_cache(path: Path, report: dict) -> None:
    temp = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, temp = tempfile.mkstemp(prefix=".triage-", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": CACHE_VERSION, "report": report}, fh, ensure_ascii=True)
        os.replace(temp, path)
    except OSError:
        if temp:
            try:
                os.unlink(temp)
            except OSError:
                pass


def job_info(job: dict) -> dict:
    return {"id": job.get("id"), "name": str(job.get("name") or ""),
            "conclusion": job.get("conclusion") or job.get("status"),
            "steps": [str(s.get("name") or "") for s in failed_steps(job)]}


def useful_annotations(annotations: list[dict]) -> list[dict]:
    out = []
    for a in annotations:
        if a.get("annotation_level") not in ("failure", "error"):
            continue
        msg = str(a.get("message") or "")
        if not msg or GENERIC_RE.match(msg):
            continue
        path = str(a.get("path") or "")
        line = a.get("start_line")
        loc = f"{path}:{line}" if path and path not in (".github", ".") and line else ""
        out.append({"message": short(msg, 400), "location": loc})
    return out


def inspect_job(repo: str, job: dict) -> dict:
    warnings = []
    annotations: list[dict] = []
    check_url = str(job.get("check_run_url") or "")
    m = re.search(r"/check-runs/(\d+)$", check_url)
    check_id = m.group(1) if m else str(job["id"])
    try:
        annotations = redact_tree(pages(f"repos/{repo}/check-runs/{check_id}/annotations"))
    except TriageError as exc:
        warnings.append(f"{job.get('name')}: annotations unavailable: {exc}")
    log = ""
    try:
        log = download_log(repo, int(job["id"]))
    except TriageError as exc:
        warnings.append(f"{job.get('name')}: log unavailable: {exc}")
    lines = failing_log(log, job) if log else []
    findings, mode = parse_log(lines, job, annotations)
    ann = useful_annotations(annotations)
    tail = [short(l.strip(), 300) for l in lines if not noise(l)][-15:]
    return {"job": job_info(job), "findings": findings, "mode": mode,
            "tail": tail, "annotations": ann[:10], "warnings": warnings}


def build_report(repo: str, run: dict, selected_jobs: list[dict], secondary: list[dict],
                 detail: bool) -> dict:
    if selected_jobs:
        with ThreadPoolExecutor(max_workers=min(8, len(selected_jobs))) as pool:
            inspected = list(pool.map(lambda j: inspect_job(repo, j), selected_jobs))
    else:
        inspected = []
    groups: dict[tuple, dict] = {}
    fallbacks = []
    warnings = []
    for item in inspected:
        job = item["job"]
        leg = leg_name(job["name"])
        warnings.extend(item["warnings"])
        for f in item["findings"]:
            kind = f["kind"]
            # Identical test failures share one group even when different tests hit them.
            # Hygiene findings remain distinct per affected location.
            loc_key = f["location"] if kind in ("hygiene", "pr_text") else ""
            key = (kind, f["error"], loc_key)
            if key not in groups:
                groups[key] = {"kind": kind, "error": f["error"], "location": f["location"],
                               "tests": [], "legs": [], "jobs": [], "steps": [], "repro": f["repro"]}
            g = groups[key]
            for t in f["tests"]:
                if t not in g["tests"]:
                    g["tests"].append(t)
            if leg not in g["legs"]:
                g["legs"].append(leg)
            if job["id"] not in g["jobs"]:
                g["jobs"].append(job["id"])
            for step in job["steps"]:
                if step not in g["steps"]:
                    g["steps"].append(step)
            if (not g["location"] or external(g["location"])) and f["location"]:
                g["location"] = f["location"]
        if item["mode"] != "structured":
            existing = next((x for x in fallbacks if x["tail"] == item["tail"]
                             and x["annotations"] == item["annotations"]), None)
            if existing:
                existing["legs"].append(leg)
            else:
                fallbacks.append({"job": job["name"], "id": job["id"], "steps": job["steps"],
                                  "legs": [leg], "tail": item["tail"], "annotations": item["annotations"]})
    def leg_order(leg: str):
        if leg == "pytest":
            return (0, 0, leg)
        m = re.fullmatch(r"py(\d+)", leg)
        if m:
            digits = m.group(1)
            return (1, int(digits[1:]) if digits.startswith("3") else int(digits), leg)
        return (2, 0, leg)

    for group in groups.values():
        group["legs"].sort(key=leg_order)

    report = {
        "repo": repo,
        "run_id": run.get("id"),
        "workflow": run.get("name") or "",
        "attempt": run.get("run_attempt") or 1,
        "branch": run.get("head_branch") or "",
        "sha": run.get("head_sha") or "",
        "status": run.get("status") or "",
        "conclusion": run.get("conclusion"),
        "detail": detail,
        "primary": [item["job"] for item in inspected],
        "failures": list(groups.values()),
        "fallbacks": fallbacks,
        "secondary": [dict(job_info(j), reason=j["reason"]) for j in secondary],
        "warnings": warnings,
    }
    if detail and inspected:
        report["context"] = {"tail": inspected[0]["tail"], "annotations": inspected[0]["annotations"]}
    return redact_tree(report)


def triage(args) -> dict:
    repo = args.repo
    if not repo:
        try:
            repo = json.loads(gh(["repo", "view", "--json", "nameWithOwner"]))["nameWithOwner"]
        except (ValueError, KeyError, TypeError, TriageError) as exc:
            raise TriageError("cannot infer repository from the current git remote; pass --repo OWNER/REPO "
                              f"or run inside the repository. ({short(str(exc), 180)})") from exc
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) or any(
        p in (".", "..") for p in repo.split("/")
    ):
        raise TriageError(f"invalid --repo {short(repo, 100)!r}; use --repo OWNER/REPO.")
    run = choose_run(repo, args)
    selected = None
    jobs = None
    attempts = int(run.get("run_attempt") or 1)

    def get_jobs():
        return pages(f"repos/{repo}/actions/runs/{run['id']}/attempts/{attempts}/jobs", "jobs")

    if args.job:
        jobs = get_jobs()
        selected = select_job(jobs, args.job)

    path = cache_path(repo, run, selected)
    completed = run.get("status") == "completed"
    if completed and not args.no_cache:
        cached = read_cache(path)
        if cached is not None:
            report = redact_tree(cached)
            report["cached"] = True
            return report

    if not completed and (selected is None or selected.get("status") != "completed"):
        return redact_tree({
            "repo": repo, "run_id": run.get("id"), "workflow": run.get("name") or "",
            "attempt": attempts, "branch": run.get("head_branch") or "", "sha": run.get("head_sha") or "",
            "status": run.get("status") or "unknown", "conclusion": run.get("conclusion"),
            "detail": selected is not None, "primary": [], "failures": [], "fallbacks": [],
            "secondary": [], "warnings": [], "cached": False,
        })

    if jobs is None:
        jobs = get_jobs()
    if selected is not None:
        if selected.get("conclusion") in ("success", "skipped", "neutral"):
            chosen, secondary = [], []
        else:
            chosen, secondary = [selected], []
    else:
        chosen, secondary = classify(jobs, run.get("conclusion"))
    report = build_report(repo, run, chosen, secondary, selected is not None)
    if selected is not None and not chosen:
        report["selected"] = job_info(selected)
    report["cached"] = False
    if completed and not args.no_cache and not report["warnings"]:
        write_cache(path, report)
    return report


def legs_text(legs: list[str], limit: int = 8) -> str:
    shown = ", ".join(short(x, 70) for x in legs[:limit])
    more = f", +{len(legs) - limit} more" if len(legs) > limit else ""
    count = f"{len(legs)} leg" + ("" if len(legs) == 1 else "s")
    return f"{count}: {shown}{more}"


def markdown(report: dict) -> str:
    state = report.get("conclusion") or report.get("status") or "unknown"
    attempt = report.get("attempt") or 1
    header = (f"**{short(report['repo'], 100)}** run {report['run_id']}"
              + (f" attempt {attempt}" if attempt != 1 else "")
              + f" | {short(report.get('branch') or '', 80)}@{str(report.get('sha') or '')[:8]} | {state}")
    out = [header]
    if report.get("status") != "completed" and not report.get("primary"):
        out.append("Run is not completed; check this run again later. No polling was performed.")
        return "\n".join(out)
    detail = bool(report.get("detail"))
    failures = report.get("failures") or []
    fallbacks = report.get("fallbacks") or []
    secondary = report.get("secondary") or []
    warnings = report.get("warnings") or []

    footer = []
    if report.get("selected"):
        j = report["selected"]
        out.append(f"Job {short(j['name'])}: {j['conclusion']}; no failure to diagnose.")
    if detail and report.get("primary"):
        j = report["primary"][0]
        steps = ", ".join(j.get("steps") or []) or "unknown step"
        out.append(f"Job {j['id']}: {short(j['name'], 120)} | step: {short(steps, 100)} | {j['conclusion']}")
    if secondary:
        counts = []
        for reason, label in (("gate", "gate"), ("cancelled", "cancelled"), ("timed_out", "timed out")):
            items = [s for s in secondary if s.get("reason") == reason]
            if items:
                names = ", ".join(short(s["name"], 65) for s in items[:3])
                if len(items) > 3:
                    names += f", +{len(items)-3} more"
                counts.append(f"{len(items)} {label} ({names})")
        footer.append(f"Secondary jobs: {len(secondary)}; " + "; ".join(counts) + ".")

    if warnings:
        footer.insert(0, "Warning: " + short(warnings[0], 240)
                      + (f" (+{len(warnings)-1} more)" if len(warnings) > 1 else ""))

    limit = 30 if detail else 20
    budget = limit - len(out) - len(footer)
    context_lines: list[str] = []
    if detail and failures:
        ctx = report.get("context") or {}
        for a in (ctx.get("annotations") or [])[:2]:
            context_lines.append("- annotation: " + short((a["location"] + " " if a["location"] else "")
                                                         + a["message"], 240))
        tail = [line for line in (ctx.get("tail") or [])
                if not re.match(r"^(FAILED|ERROR)\s+.+?\.py(?:::|\s+-|$)", line)]
        context_lines.extend("    " + short(l, 240) for l in tail[-10:])
        if context_lines:
            context_lines.insert(0, "Context (bounded tail of the failed step):")

    body: list[str] = []
    # Reserve space for a truncation notice and, when both exist, one fallback.
    failure_budget = budget - (1 if fallbacks and failures else 0)
    if detail and context_lines:
        failure_budget = min(failure_budget, max(6, budget - min(len(context_lines), 11)))
    if failures and fallbacks:
        failure_budget = min(failure_budget, max(4, budget // 2))

    shown = 0
    for idx, f in enumerate(failures):
        block = []
        err = short(f["error"], 260)
        loc = f" at {short(f['location'], 160)}" if f.get("location") else ""
        block.append(f"- [{f['kind']}] {err}{loc}")
        tests = f.get("tests") or []
        test_text = ""
        if tests:
            test_text = f"; {len(tests)} test{'s' if len(tests) != 1 else ''}, e.g. {short(tests[0], 160)}"
            if len(tests) == 1:
                test_text = f"; test: {short(tests[0], 160)}"
        block.append(f"  - {legs_text(f['legs'])}{test_text}")
        repro = f.get("repro") or ""
        if repro:
            block.append(f"  - repro: {short(repro, 280)}")
        remaining = failure_budget - len(body)
        needed_notice = 1 if idx < len(failures) - 1 else 0
        if len(block) + needed_notice > remaining:
            # Use a compact single line when only a little room remains.
            compact = (f"- [{f['kind']}] {short(f['error'], 150)}{loc} | {legs_text(f['legs'], 4)}"
                       + (f" | repro: {short(repro, 140)}" if repro else ""))
            if remaining >= 1 + needed_notice and remaining < 3 and not body:
                body.append(compact)
                shown += 1
            break
        body.extend(block)
        shown += 1
        if detail and len(tests) > 1:
            extra = [f"  - test: {short(t, 200)}" for t in tests[1:5]]
            room = failure_budget - len(body) - needed_notice
            body.extend(extra[:max(0, room)])

    if shown < len(failures):
        ids = []
        for f in failures[shown:]:
            for jid in f.get("jobs") or []:
                if jid not in ids:
                    ids.append(jid)
        hint = f"; drill down with --job {ids[0]}" if ids else ""
        body.append(f"- {len(failures)-shown} more failure group(s){hint}, or use --json.")

    if fallbacks:
        remaining = budget - len(body)
        if remaining >= 2:
            first = fallbacks[0]
            steps = ", ".join(first.get("steps") or []) or "unknown step"
            body.append(f"- {short(first['job'], 100)} / {short(steps, 100)}: "
                        "no structured parser matched; fell back to tail extraction.")
            remaining -= 1
            other = fallbacks[1:]
            other_notice = 1 if other else 0
            anns = first.get("annotations") or []
            if anns and remaining > 2:
                a = anns[0]
                body.append("  - annotation: " + short((a["location"] + " " if a["location"] else "")
                                                       + a["message"], 220))
                remaining -= 1
            tail = list(first.get("tail") or [])
            room = max(0, remaining - other_notice)
            if tail:
                if room:
                    body.extend("    " + short(l, 260) for l in tail[-room:])
            elif not anns and room:
                body.append("    No log lines were available for this failed step.")
            if other:
                body.append(f"- {len(other)} more fallback job(s); drill down with --job {other[0]['id']} or use --json.")
        elif remaining == 1:
            body.append(f"- Fell back to tail extraction; drill down with --job {fallbacks[0]['id']} or use --json.")

    if detail and context_lines:
        room = budget - len(body)
        if room > 1:
            # Keep the most recent context lines.
            if len(context_lines) > room:
                context_lines = [context_lines[0]] + context_lines[-(room - 1):]
            body.extend(context_lines)

    if not failures and not fallbacks and not report.get("selected"):
        if secondary:
            body.append("No primary failed jobs; see the secondary jobs below.")
        else:
            body.append("No failed jobs in this run.")
    out.extend(body[:max(0, budget)])
    out.extend(footer)
    return "\n".join(redact(line) for line in out[:limit])


class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise TriageError(f"{message}\nRun '{self.prog} --help' for usage and examples.")


CI_HELP = """usage: si4ai ci triage [<run-id> | --pr N] [--repo OWNER/REPO] [--job NAME_OR_ID]
                     [--format md|json | --json] [--no-cache]

Read-only CI diagnosis. Use this instead of dumping gh run view --log-failed.

commands:
  triage    summarize failed CI jobs as a short Markdown digest (about 20 lines)
            --job NAME_OR_ID shows more context for one job
            --json or --format json prints machine-readable output

examples:
  si4ai ci triage 123456789 --repo si4ai/hybrid-classifier
  si4ai ci triage --pr 42

Run 'si4ai ci triage --help' for every option, caching, and error behavior.
"""


def parser() -> Parser:
    p = Parser(
        prog="si4ai ci triage",
        description=(
            "Summarize a failed GitHub Actions run without printing raw logs. "
            "Requires GitHub CLI (gh) with read access to the repository. "
            "Groups repeated test, install, hygiene, PR-text, CodeQL, and gate errors across matrix legs. "
            "ci_gate/os_gate cascades, cancellations, and timeouts are listed as secondary. "
            "If no primary job failed, a failed gate is diagnosed directly. "
            "Common secrets are redacted."
        ),
        epilog="""examples:
  si4ai ci triage 123456789 --repo si4ai/hybrid-classifier
  si4ai ci triage --pr 42
  si4ai ci triage 123456789 --job pytest_py310
  si4ai ci triage 123456789 --json --no-cache

Without a run id or --pr, inspects the latest completed CI run on the current branch.
--pr selects the latest completed CI run on that pull request's current head.
Completed results are cached by repository, run, and attempt under
XDG_CACHE_HOME/si4ai/ci-triage (default ~/.cache/si4ai/ci-triage).
Pending runs return their status immediately and are not cached.
Exit codes: 0 = digest produced (including a failed or pending CI run);
2 = invalid arguments or GitHub access error; follow the error message to fix it.
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    p.add_argument("run_id", nargs="?", help="numeric workflow run id; omit when using --pr")
    p.add_argument("--pr", metavar="N", help="pull request number; inspect its current head SHA")
    p.add_argument("--repo", metavar="OWNER/REPO", help="repository; default: inferred from the current git remote")
    p.add_argument("--job", metavar="NAME_OR_ID",
                   help="drill into one job by numeric id, exact name, or unique name fragment; "
                        "also allows inspecting a gate, cancelled job, or timeout")
    formats = p.add_mutually_exclusive_group()
    formats.add_argument("--format", choices=("md", "json"), default="md",
                         help="output format: md (default, compact Markdown) or json (scripts)")
    formats.add_argument("--json", action="store_true", help="same as --format json")
    p.add_argument("--no-cache", action="store_true", help="ignore the local cache and fetch the run again")
    return p


def main(argv: list[str] | None = None) -> int:
    args_in = list(sys.argv[1:] if argv is None else argv)
    try:
        if not args_in or args_in[0] != "triage":
            if args_in and args_in[0] in ("-h", "--help", "help"):
                print(CI_HELP, end="")
                return 0
            if not args_in:
                print(CI_HELP, end="", file=sys.stderr)
                return 2
            # Direct execution also accepts a run id or triage options for convenience.
            if re.fullmatch(r"\d+", args_in[0]) or args_in[0].startswith("--"):
                args_in.insert(0, "triage")
            else:
                close = difflib.get_close_matches(args_in[0], ["triage"], n=1)
                hint = f" Did you mean '{close[0]}'?" if close else ""
                raise TriageError(f"si4ai ci: unknown command {short(args_in[0], 80)!r}.{hint}\n{CI_HELP}".rstrip())
        p = parser()
        rest = args_in[1:]
        try:
            args = p.parse_args(rest)
        except TriageError as exc:
            flags = [a.split("=")[0] for a in rest if a.startswith("--")]
            choices = ["--pr", "--repo", "--job", "--format", "--json", "--no-cache", "--help"]
            hints = []
            for flag in flags:
                if flag not in choices:
                    close = difflib.get_close_matches(flag, choices, n=1)
                    if close:
                        hints.append(f"Did you mean {close[0]} instead of {flag}?")
            raise TriageError(str(exc) + ("\n" + "\n".join(hints) if hints else "")) from exc
        if args.run_id and args.pr:
            raise TriageError("use either a run id or --pr N, not both; run 'si4ai ci triage --help'.")
        if args.run_id:
            number(args.run_id, "run-id")
        if args.pr:
            number(args.pr, "--pr")
        report = redact_tree(triage(args))
        if args.json or args.format == "json":
            print(json.dumps(report, ensure_ascii=True, separators=(",", ":")))
        else:
            print(markdown(report))
        return 0
    except TriageError as exc:
        print("si4ai ci triage: " + redact(strip_ansi(str(exc))), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
