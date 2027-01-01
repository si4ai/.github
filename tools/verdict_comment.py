#!/usr/bin/env python3
"""Fixed-schema validator verdict comment and its public-safe pre-post gate.

The verdict comment is the durable, public evidence for a validator Pass
or Fail on a PR (docs/validator-pass.md, "Verdict comment"). It has a
compact fixed 4-line schema:

    verdict: PASS | PASS WITH WARNINGS | FAIL
    head_sha: <40-char sha>
    checks: CI: ...; targeted tests: ...; mutants: ...; hygiene: ...
    warnings: none | ...

PublicCommentGate runs before anything is posted. It is recall-biased
and fails closed: a false positive only blocks a comment until the
validator rewords it, while a false negative would publish a personal
name, local path, hostname, IP, email, secret, or internal mill letter
or card ID on a public PR. So every uncertain match is rejected, and a
gate that cannot load its scanner refuses to pass any text.

Standard library only.
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

import workflow_common as wc

TOOLS_DIR = Path(__file__).resolve().parent

VERDICTS = ("PASS", "PASS WITH WARNINGS", "FAIL")
STATE_VERDICTS = {
    "success": ("PASS", "PASS WITH WARNINGS"),
    "failure": ("FAIL",),
}
SCHEMA_KEYS = ("verdict", "head_sha", "checks", "warnings")
MAX_FIELD_CHARS = 400


class CommentRejected(wc.WorkflowError):
    """The comment text failed the public-safe pre-post gate."""


def default_verdict(state: str) -> str:
    return "PASS" if state == "success" else "FAIL"


def _one_line(name: str, value: str) -> str:
    text = " ".join(str(value).split())
    if not text:
        raise wc.WorkflowError(f"verdict comment field {name} is empty")
    if len(text) > MAX_FIELD_CHARS:
        raise wc.WorkflowError(
            f"verdict comment field {name} is longer than {MAX_FIELD_CHARS} characters"
        )
    return text


@dataclass(frozen=True)
class VerdictComment:
    """The four schema fields of one verdict comment."""

    verdict: str
    head_sha: str
    ci: str
    targeted_tests: str
    mutants: str
    hygiene: str
    warnings: str = "none"

    def validate(self, state: str) -> None:
        if self.verdict not in VERDICTS:
            raise wc.WorkflowError(
                f"--verdict must be one of {', '.join(VERDICTS)}, got: {self.verdict}"
            )
        allowed = STATE_VERDICTS.get(state, ())
        if self.verdict not in allowed:
            raise wc.WorkflowError(
                f"--verdict {self.verdict} does not match --state {state}"
            )
        if not wc.SHA_RE.match(self.head_sha):
            raise wc.WorkflowError("verdict comment head_sha must be a 40-char hex SHA")

    def render(self) -> str:
        checks = "; ".join(
            (
                f"CI: {_one_line('ci', self.ci)}",
                f"targeted tests: {_one_line('targeted_tests', self.targeted_tests)}",
                f"mutants: {_one_line('mutants', self.mutants)}",
                f"hygiene: {_one_line('hygiene', self.hygiene)}",
            )
        )
        lines = (
            f"verdict: {self.verdict}",
            f"head_sha: {self.head_sha.lower()}",
            f"checks: {checks}",
            f"warnings: {_one_line('warnings', self.warnings or 'none')}",
        )
        return "\n".join(lines) + "\n"


def parse_comment(body: str) -> dict[str, str] | None:
    """Return the schema fields if body is exactly one verdict comment."""
    lines = [ln.rstrip() for ln in body.strip().splitlines()]
    if len(lines) != len(SCHEMA_KEYS):
        return None
    fields: dict[str, str] = {}
    for key, line in zip(SCHEMA_KEYS, lines):
        prefix = f"{key}: "
        if not line.startswith(prefix):
            return None
        fields[key] = line[len(prefix):]
    if fields["verdict"] not in VERDICTS or not wc.SHA_RE.match(fields["head_sha"]):
        return None
    return fields


@dataclass(frozen=True)
class Finding:
    category: str
    detail: str

    def __str__(self) -> str:
        return f"{self.category} ({self.detail})" if self.detail else self.category


class Rule(Protocol):
    category: str

    def find(self, text: str) -> list[str]: ...


@dataclass(frozen=True)
class PatternRule:
    """Reject every match of any pattern (recall-biased)."""

    category: str
    patterns: tuple[re.Pattern[str], ...]

    def find(self, text: str) -> list[str]:
        hits: list[str] = []
        for rx in self.patterns:
            hits.extend(m.group(0) for m in rx.finditer(text))
        return hits


class HygieneScanner(Protocol):
    def kinds(self, text: str) -> list[str]: ...


class RepoHygieneScanner:
    """Reuse tools/check_hygiene.py detectors and this repo's word lists."""

    def __init__(self, root: Path = TOOLS_DIR.parent) -> None:
        if str(TOOLS_DIR) not in sys.path:
            sys.path.insert(0, str(TOOLS_DIR))
        import check_hygiene  # noqa: PLC0415  (loaded lazily so a missing scanner fails closed)

        self._hy = check_hygiene
        cfg = check_hygiene.load_hygiene_config(root)
        words_file = root / (cfg.words_file or check_hygiene.DEFAULT_WORDS_REL)
        self._allow, self._vocab = check_hygiene.ordinary_words(root, words_file, cfg.extra_words)
        self._allow |= set(cfg.roles) | set(check_hygiene.DEFAULT_ROLES) | {"release"}
        self._deny = check_hygiene.deny_words(root, cfg)

    def kinds(self, text: str) -> list[str]:
        hy = self._hy
        out = hy.kinds_in_text(text, self._allow, self._vocab, title=True, deny=self._deny)
        # Mid-sentence name rule everywhere, including line and sentence
        # starts, so a name that opens a line is not excused as a word.
        if "personal name token" not in out and hy.text_has_personal_name_token(
            "x " + text.replace("\n", " "), self._allow, self._vocab
        ):
            out.append("personal name token")
        return out

    def case_variant_names(self, text: str) -> list[str]:
        """Find lowercase or all-caps words that are not ordinary words.

        The Title Case name rule cannot see a personal name written in
        lower case or all caps. A lowercase or all-caps word of 3 to 21
        letters is reported when its lower-case form is not an allowed
        word, role, ordinary vocabulary word, simple inflection of one,
        or known technical word. Recall-biased like the rest of the gate:
        an unknown ordinary word only blocks the comment until reworded.
        """
        known = self._allow | self._vocab | CASE_VARIANT_TECH_WORDS
        hits: list[str] = []
        for m in _CASE_VARIANT_WORD_RE.finditer(text):
            word = m.group(0)
            if not (word.islower() or word.isupper()):
                continue
            folded = word.casefold()
            if folded in known or _is_inflection_of_known(folded, known):
                continue
            if word not in hits:
                hits.append(word)
        return hits


_CASE_VARIANT_WORD_RE = re.compile(r"(?<![\w'-])[A-Za-z]{3,21}(?![\w'-])")

# Known technical words and abbreviations common in verdict summaries that the
# ordinary-word lists do not carry. Never a personal name.
CASE_VARIANT_TECH_WORDS = frozenset({
    "aka", "ansi", "approx", "bom", "calc", "codecov", "cov", "cpu", "crlf",
    "dns", "eol", "etc", "fixme", "fmt", "func", "funcs", "impl", "incl",
    "iso", "kwarg", "kwargs", "lint", "misc", "mypy", "nbsp", "num", "pid",
    "prod", "pty", "regex", "rpc", "ruff", "sdk", "ssh", "ssl", "stdin",
    "tcp", "tls", "tty", "uid", "unicode", "util", "utils", "uuid", "wip", "www",
})


def _is_inflection_of_known(word: str, known: set[str] | frozenset[str]) -> bool:
    """True when a simple plural or verb form of word is an ordinary word."""
    bases: set[str] = set()
    for suffix, endings in (
        ("s", ("",)), ("es", ("",)), ("ed", ("", "e")), ("d", ("",)),
        ("ing", ("", "e")), ("ly", ("",)), ("er", ("", "e")), ("est", ("", "e")),
    ):
        if word.endswith(suffix) and len(word) - len(suffix) >= 2:
            stem = word[: -len(suffix)]
            bases.update(stem + end for end in endings)
            if len(stem) >= 2 and stem[-1] == stem[-2]:
                bases.add(stem[:-1])
    if word.endswith("ies") and len(word) > 4:
        bases.add(word[:-3] + "y")
    return any(base in known for base in bases)


class ScannerRule:
    """Report check_hygiene finding kinds (names, emails, IPs, paths, secrets)."""

    category = "hygiene scanner"

    def __init__(self, loader: Callable[[], HygieneScanner] = RepoHygieneScanner) -> None:
        self._loader = loader
        self._scanner: HygieneScanner | None = None

    def find(self, text: str) -> list[str]:
        if self._scanner is None:
            try:
                self._scanner = self._loader()
            except Exception as exc:  # noqa: BLE001  (any load failure must block posting)
                raise CommentRejected(
                    f"public-safe gate cannot load the hygiene scanner: {exc}"
                ) from exc
        found = [
            f"secret: {kind}" if kind.startswith("credential shape") else kind
            for kind in self._scanner.kinds(text)
        ]
        variants = getattr(self._scanner, "case_variant_names", None)
        if variants is not None:
            found.extend(f"personal name token (case variant): {w}" for w in variants(text))
        return found


LOCAL_PATH_PATTERNS = (
    re.compile(r"(?<![\w.~-])/(?:workspace|home|Users|root|tmp|private|mnt|media|opt|srv)(?:/|\b)"),
    re.compile(r"(?<![\w])~[/\\]"),
    re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]"),
    re.compile(r"\\\\[A-Za-z0-9._-]+[\\/]"),
    # //host/ is a UNC-style path unless it is the // of an http:// or https:// URL.
    re.compile(r"(?<!http:)(?<!https:)(?<!HTTP:)(?<!HTTPS:)//[A-Za-z0-9._-]+[\\/]"),
    re.compile(r"\$HOME\b|%USERPROFILE%", re.IGNORECASE),
)

HOSTNAME_PATTERNS = (
    re.compile(r"\blocalhost\b", re.IGNORECASE),
    re.compile(
        r"\b[a-z0-9-]+\.(?:local|internal|lan|localdomain|corp|home|intranet)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:ip|ec2)-\d{1,3}(?:-\d{1,3}){3}\b"),
    re.compile(r"\b[a-z0-9-]+\.compute(?:\.amazonaws\.com)?\b", re.IGNORECASE),
    re.compile(r"\b[a-z0-9-]+\.(?:tail[a-z0-9]*\.ts\.net|ngrok(?:-free)?\.(?:app|io))\b", re.IGNORECASE),
    re.compile(
        r"\b(?=[a-z0-9-]*[a-z])(?=[a-z0-9-]*\d)[a-z0-9]+(?:-[a-z0-9]+)*"
        r"\.(?:com|net|org|io|dev|cloud|app)\b",
        re.IGNORECASE,
    ),
)

IP_PATTERNS = (
    re.compile(r"(?<!\d)\d{1,3}(?:\.\d{1,3}){3}(?!\d)"),
    re.compile(r"(?<![0-9A-Za-z])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![0-9A-Za-z:])"),
)

EMAIL_PATTERNS = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
)

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE" + r" KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\bpypi-AgE[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-(?:proj-|ant-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)\b(?:password|passwd|secret|token|api[_-]?key)\b\s*[=:]\s*\S+"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{10,}"),
)

MILL_ID_PATTERNS = (
    re.compile(
        r"\b(?:mill\s+)?(?:letter|mail|todo|card|thread|room)s?\s*(?:id)?\s*[:#-]?\s*#?\d+\b",
        re.IGNORECASE,
    ),
    re.compile(r"\b(?:letter|mail|todo|card)[_-]?(?:id)?\s*[=:]\s*\d+\b", re.IGNORECASE),
    re.compile(r"(?<![\w/])#\d+\b"),
)

NON_ASCII_PATTERNS = (re.compile(r"[^\x00-\x7f]"),)


class PublicCommentGate:
    """Pre-post gate: collect every finding; any finding rejects the text."""

    def __init__(self, rules: Iterable[Rule] | None = None) -> None:
        self.rules: tuple[Rule, ...] = tuple(rules) if rules is not None else (
            ScannerRule(),
            PatternRule("local path", LOCAL_PATH_PATTERNS),
            PatternRule("hostname", HOSTNAME_PATTERNS),
            PatternRule("ip address", IP_PATTERNS),
            PatternRule("email", EMAIL_PATTERNS),
            PatternRule("secret", SECRET_PATTERNS),
            PatternRule("internal mill letter or card id", MILL_ID_PATTERNS),
            PatternRule("non-ascii character", NON_ASCII_PATTERNS),
        )

    def findings(self, text: str) -> list[Finding]:
        out: list[Finding] = []
        for rule in self.rules:
            for hit in rule.find(text):
                item = Finding(rule.category, hit)
                if item not in out:
                    out.append(item)
        return out

    def check(self, text: str) -> None:
        found = self.findings(text)
        if found:
            raise CommentRejected(
                "verdict comment blocked by the public-safe pre-post gate: "
                + "; ".join(str(f) for f in found)
            )


def _is_validator_bot(comment: dict[str, Any], login: str | None) -> bool:
    user = comment.get("user") or {}
    if not login:
        return True
    return str(user.get("login") or "") == login and str(user.get("type") or "") == "Bot"


def find_existing_comment(
    comments: Iterable[dict[str, Any]],
    *,
    sha: str,
    login: str | None,
) -> dict[str, Any] | None:
    """The newest verdict comment for this exact head sha by the validator bot."""
    found: dict[str, Any] | None = None
    for c in comments:
        fields = parse_comment(str(c.get("body") or ""))
        if not fields or fields["head_sha"].lower() != sha.lower():
            continue
        if not _is_validator_bot(c, login):
            continue
        found = c
    return found


def find_verdict_comments_for_sha(
    comments: Iterable[dict[str, Any]],
    *,
    sha: str,
    login: str | None,
) -> list[dict[str, Any]]:
    """Every validator-bot verdict comment for this exact head sha, oldest first.

    A verdict comment carries the sha on its head_sha line. A bot comment
    that quotes "head_sha: <sha>" but no longer fits the schema (edited by
    hand) still counts, so it is refreshed rather than left stale beside a
    new comment.
    """
    marker = re.compile(
        r"^head_sha:\s*" + re.escape(sha.lower()) + r"\s*$", re.IGNORECASE | re.MULTILINE
    )
    found: list[dict[str, Any]] = []
    for c in comments:
        body = str(c.get("body") or "")
        fields = parse_comment(body)
        if fields:
            if fields["head_sha"].lower() != sha.lower():
                continue
        elif not marker.search(body):
            continue
        if not _is_validator_bot(c, login):
            continue
        found.append(c)
    return found


def same_comment_body(existing: str, body: str) -> bool:
    """True when an existing comment already carries exactly this verdict body."""
    return existing.strip() == body.strip()
