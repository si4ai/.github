#!/usr/bin/env python3
"""Hygiene report for a git commit range, a work tree, head message, and PR text.

flags personal identifiers, secrets, home paths, non-documentation
addresses, emails outside placeholder domains, title-case name tokens
that are not ordinary words, typographic marks, byte-order marks, and
junk files, carriage-return line endings (CRLF or bare CR) in text
blobs, and shlex.split calls without posix=. The default is a range scan: added diff lines, added paths
(including a byte-order-mark prefix check on those blobs), each commit
message in the range, and, when an event file is given, the
pull-request title and body. --staged scans index blobs the same way.
--tree scans the work tree (and, with --base, commit messages in the
range too). --selftest runs a planted fixture in the caller and exits
0 only when the expected kinds are reported.

Findings name the kind and path:line or commit, never the matched text.
This is a visible report, not a merge gate; --strict exits 1 when any
are found.

Options come from flags or from ci/hygiene.toml (optional). There are
no product-specific defaults. File-scan word lists stay per repo
(words_file and words), plus technical entries marked for check_hygiene
in tools/common_allow.txt. exclude, marks_allowed, deny_list and
selftest_fixture are optional caller config.

git only, no network. standard library only.

  python3 tools/check_hygiene.py --base REV [--head REV] [--root DIR]
      [--event PATH] [--config PATH] [--words-file PATH] [--json] [--strict]
  python3 tools/check_hygiene.py --staged [--root DIR] [--strict]
  python3 tools/check_hygiene.py --tree [--base REV] [--root DIR] [--strict]
  python3 tools/check_hygiene.py --selftest [--root DIR] [--config PATH]

Optional shadow logging: --shadow-log PATH (or HYGIENE_SHADOW_LOG) appends
redacted JSONL candidate records to a local file. --shadow-model PATH (or
HYGIENE_SHADOW_MODEL) names a hygiene_personal_names artifact directory for
optional scoring. --shadow-cycle-id ID (or HYGIENE_SHADOW_CYCLE_ID) overrides the
cycle recorded in shadow records; otherwise the cycle comes from the model.
Shadow logging is off by default and never changes findings or exits.

exits 0 by default even with findings; --strict exits 1 when any are found.
--selftest exits 0 on a clean proof, 1 when a form is wrong, 2 when the
fixture is missing. a git failure or bad config exits 2.
"""
from __future__ import annotations

import argparse
import bisect
import ipaddress
import json
import re
import subprocess
import sys
import sys as _sys
from pathlib import Path as _Path
_tools_dir = str(_Path(__file__).resolve().parent)
if _tools_dir not in _sys.path:
    _sys.path.insert(0, _tools_dir)
import _toml_compat as tomllib  # noqa: E402
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import common_allow  # noqa: E402
import os_bytes  # noqa: E402

DEFAULT_CONFIG_REL = "ci/hygiene.toml"
DEFAULT_WORDS_REL = "tools/hygiene_words.txt"
DEFAULT_ROLES = ("auditor", "builder", "validator", "desk")
DEFAULT_PLANT_REL = "tools/testdata/hygiene_plant.txt"
MAX_BYTES = 2_000_000
SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
    }
)
SKIP_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".eot",
        ".zip",
        ".gz",
        ".bz2",
        ".xz",
        ".whl",
        ".so",
        ".dylib",
        ".dll",
        ".exe",
        ".pyc",
        ".pyo",
        ".pyd",
    }
)

EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
_DOC_V4 = (
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
)
_DOC_V6 = ipaddress.ip_network("2001:db8::/32")
_IPV4_RE = re.compile(r"(?<!\d)(\d{1,3}(?:\.\d{1,3}){3})(?!\d)")
_IPV6_RE = re.compile(
    r"(?<![0-9A-Za-z])((?:[0-9A-Fa-f]{0,4}:){2,7}(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9A-Fa-f]{1,4}))(?![0-9A-Za-z:])"
)
_TEXT_MARKS = frozenset(
    {
        0x00A0,
        0x00B1,
        0x00B7,
        0x0394,
        0x200B,
        0x200C,
        0x200D,
        0x2013,
        0x2014,
        0x2018,
        0x2019,
        0x201C,
        0x201D,
        0x2026,
        0x2190,
        0x2191,
        0x2192,
        0x2193,
        0x2264,
        0x2713,
        0xFEFF,
    }
)
_BOM_PREFIXES = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")
_HOME_PLACEHOLDERS = frozenset(
    {"", "*", "...", "\u2026", "example", "user", "username", "you", "name"}
)
# WSL forms: a wsl$ or wsl.localhost UNC share (backslash or forward-slash
# form; the segment checked is the distro), and Windows user folders seen
# from WSL as /mnt/<drive>/Users/<login>.
_HOME_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])[A-Za-z]:(?:\\\\|\\|/)+[Uu][Ss][Ee][Rr][Ss](?:\\\\|\\|/)+"
    r"|(?<![\w.~-])/(?:home|Users)/"
    r"|(?<![\w.~-])/mnt/[A-Za-z]/[Uu][Ss][Ee][Rr][Ss]/"
    r"|(?<![\w$.~-])(?:\\\\|\\|/){2,}[Ww][Ss][Ll](?:\$|\.[Ll][Oo][Cc][Aa][Ll][Hh][Oo][Ss][Tt])(?:\\\\|\\|/)+)"
    r"([^\\/\s\"'`<>()\[\]{}:;,|]*)"
)
_PLACEHOLDER_EMAIL_DOMAINS = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "users.noreply.gitlab.com",
        "noreply.gitlab.com",
        "users.noreply.github.com",
    }
)
_PLACEHOLDER_EMAIL_TLDS = frozenset({"example", "test", "invalid", "localhost"})
_ASSET_TLDS = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "svg",
        "webp",
        "ico",
        "js",
        "mjs",
        "css",
        "py",
        "md",
        "txt",
        "json",
        "whl",
        "gz",
        "swift",
    }
)
_NAME_TOKEN_RE = re.compile(r"\b[A-Z][a-z]{2,20}\b")
_LINE_START_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+>]|\d+[.)]|#\d+:?)[ \t]+(?:\[[ xX]\][ \t]+)?)*\*{0,3}([A-Z][a-z]{2,20})\b",
    re.MULTILINE,
)
_SENTENCE_START_RE = re.compile(
    r"(?<=[.!?])[\"')\]*]*[ \t]+\*{0,3}([A-Z][a-z]{2,20})\b"
)
_LOWER_WORD_RE = re.compile(r"\b[a-z]{3,21}\b")

# Markdown heading and table header lines. Sentence case and Title Case both
# put capitals there, so each Title Case token on such a line takes the same
# ordinary-word (vocab) test as a line start: an ATX heading ("# " to
# "###### "), the text line above a setext underline ("===" or "---"), and a
# table header row (the line above a "| --- | --- |" separator). Fenced code
# blocks (mermaid labels too) are skipped. Data rows, a capital after a
# colon, definition lists, link-reference labels and HTML headings are not
# start lines and keep the allow-list rule.
_ATX_HEADING_RE = re.compile(r"^[ \t]{0,3}\+?[ \t]{0,3}#{1,6}[ \t]+\S")
_SETEXT_UNDERLINE_RE = re.compile(r"^[ \t]{0,3}\+?[ \t]{0,3}(?:=+|-+)[ \t]*\r?$")
_TABLE_SEP_RE = re.compile(
    r"^[ \t]*\+?[ \t]*\|?[ \t]*:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)+\|?[ \t]*\r?$"
)
_FENCE_RE = re.compile(r"^[ \t]{0,3}\+?[ \t]{0,3}(`{3,}|~{3,})")


def heading_line_indexes(lines: list[str]) -> set[int]:
    """the indexes of markdown heading and table header lines in lines.

    Read on file text and on a commit's added lines (the "+" prefix is
    stripped; a merge commit can still leave one, so an optional leading
    "+" is accepted).
    """
    in_fence = ""
    fenced = [False] * len(lines)
    for i, line in enumerate(lines):
        m = _FENCE_RE.match(line)
        if in_fence:
            fenced[i] = True
            if m and m.group(1)[0] == in_fence[0] and len(m.group(1)) >= len(in_fence):
                in_fence = ""
            continue
        if m:
            fenced[i] = True
            in_fence = m.group(1)
    out: set[int] = set()
    for i, line in enumerate(lines):
        if fenced[i] or not line.strip():
            continue
        nxt = lines[i + 1] if i + 1 < len(lines) and not fenced[i + 1] else ""
        if _ATX_HEADING_RE.match(line):
            out.add(i)
        elif nxt and _TABLE_SEP_RE.match(nxt) and "|" in line:
            out.add(i)
        elif nxt and _SETEXT_UNDERLINE_RE.match(nxt) and not _TABLE_SEP_RE.match(line):
            out.add(i)
    return out


def _heading_token_starts(text: str) -> set[int]:
    """Offsets of Title Case tokens on Markdown heading and table header lines."""
    lines = text.split("\n")
    heads = heading_line_indexes(lines)
    starts: set[int] = set()
    pos = 0
    for i, line in enumerate(lines):
        if i in heads:
            for tok in _NAME_TOKEN_RE.finditer(line):
                starts.add(pos + tok.start())
        pos += len(line) + 1
    return starts

_PEM_BEGIN_RE = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----")
_AWS_ID_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Za-z0-9_-])"
)
_AWS_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9/+=])[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])"
)
_GITHUB_PAT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})(?![A-Za-z0-9_-])"
)
_PYPI_RE = re.compile(
    r"(?<![A-Za-z0-9_-])pypi-AgE[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_SLACK_RE = re.compile(
    r"(?<![A-Za-z0-9_-])xox[abprs]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9_-])"
)
_SK_RE = re.compile(
    r"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-[a-z0-9]{2,8}-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
)
_ASSIGN_RE = re.compile(
    r"(?i)(?:(?:const|let|var|export)\s+)?"
    r"[\"']?"
    r"(?:[A-Za-z_][A-Za-z0-9_]*)?"
    r"(?:KEY|TOKEN|SECRET)"
    r"[\"']?"
    r"\s*[=:]\s*"
    r"[\"']?"
    r"([A-Za-z0-9/_+=\-]{20,})"
    r"[\"']?"
)
_KEBAB_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


@dataclass(frozen=True)
class Finding:
    kind: str
    where: str


@dataclass(frozen=True)
class HygieneConfig:
    roles: tuple[str, ...] = DEFAULT_ROLES
    words_file: str = DEFAULT_WORDS_REL
    extra_words: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    marks_allowed: tuple[str, ...] = ()
    deny_list: str | None = None
    selftest_fixture: str = DEFAULT_PLANT_REL
    addresses: tuple[str, ...] = ()
    os_bytes_allow: tuple[str, ...] = ()


def _ipv4_allowed(text: str, extra: tuple[str, ...] = ()) -> bool:
    if text in common_allow.ADDRESS or text in extra:
        return True
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return True
    if not isinstance(ip, ipaddress.IPv4Address):
        return True
    if ip.is_loopback or ip.is_unspecified:
        return True
    return any(ip in net for net in _DOC_V4)


def _ipv6_allowed(token: str, extra: tuple[str, ...] = ()) -> bool:
    if token in extra:
        return True
    if "::" not in token and not any(c in "abcdefABCDEF" for c in token):
        return True
    try:
        ip = ipaddress.ip_address(token)
    except ValueError:
        return True
    if not isinstance(ip, ipaddress.IPv6Address):
        return True
    if ip.is_loopback or ip.is_unspecified:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and (mapped.is_loopback or mapped.is_unspecified):
        return True
    return bool(ip in _DOC_V6)



# Four-part dotted numbers that cite something other than a host: a spec
# section, a version, or an OID. A match in network context is never excused.
_SPEC_CITE_RE = re.compile(
    r"(?i)\b(?:RFC\s*\d+|sections?|clauses?|ISO|IEEE|FIPS|NIST|OIDs?)\b"
)
_VERSION_BEFORE_RE = re.compile(
    r"(?i)(?:(?<![A-Za-z0-9_])v|(?<![A-Za-z0-9_])(?:version|ver|release|build)\s*|(?:==|>=|<=|~=|!=)\s*)$"
)
_NET_BEFORE_RE = re.compile(
    r"(?i)(?:://|(?<![A-Za-z0-9_])(?:ssh|scp|ping|telnet|nc)\s+|(?<![A-Za-z0-9_])(?:host|hostname|addr|address|ip|server)\s*[=:]\s*)$"
)
_PORT_AFTER_RE = re.compile(r"^:\d")
_CIDR_AFTER_RE = re.compile(r"^/\d{1,2}(?![\d.])")


def _ipv4_citation_context(text: str, start: int, end: int) -> bool:
    """True when the IPv4-shaped match text[start:end] is a non-IP citation.

    A dotted number that is part of a longer dotted chain (an OID such as
    five or more parts) is not an address. Otherwise a match in network
    context (after ://, before :port, after ssh or host=, or a CIDR /NN
    suffix) is always an address. Otherwise it is a citation when a version
    marker sits right before it, or when a spec or OID keyword comes earlier
    on the same line (so slash or comma pairs after RFC N are covered too).
    """
    if start >= 2 and text[start - 1] == "." and text[start - 2].isdigit():
        return True
    if end + 1 < len(text) and text[end] == "." and text[end + 1].isdigit():
        return True
    line_start = text.rfind("\n", 0, start) + 1
    before = text[line_start:start]
    after = text[end:]
    nl = after.find("\n")
    if nl >= 0:
        after = after[:nl]
    if (
        _NET_BEFORE_RE.search(before)
        or _PORT_AFTER_RE.match(after)
        or _CIDR_AFTER_RE.match(after)
    ):
        return False
    if _VERSION_BEFORE_RE.search(before):
        return True
    return bool(_SPEC_CITE_RE.search(before))


def text_has_forbidden_address(text: str, extra: tuple[str, ...] = ()) -> bool:
    if not text:
        return False
    for match in _IPV4_RE.finditer(text):
        if not _ipv4_allowed(match.group(1), extra):
            if _ipv4_citation_context(text, match.start(1), match.end(1)):
                continue
            return True
    for match in _IPV6_RE.finditer(text):
        if not _ipv6_allowed(match.group(1), extra):
            return True
    return False


def home_segment_is_placeholder(segment: str) -> bool:
    seg = segment.strip().casefold()
    if seg in _HOME_PLACEHOLDERS:
        return True
    return seg[:1] in ("$", "%", "<", "{", "*", ".")


def text_has_personal_home_path(text: str) -> bool:
    if not text:
        return False
    for match in _HOME_PATH_RE.finditer(text):
        if not home_segment_is_placeholder(match.group(1)):
            return True
    return False


def email_is_placeholder(addr: str) -> bool:
    local, _, domain = addr.rpartition("@")
    domain = domain.casefold().rstrip(".")
    if local == "git":
        return True
    if domain in _PLACEHOLDER_EMAIL_DOMAINS:
        return True
    if any(domain.endswith("." + d) for d in _PLACEHOLDER_EMAIL_DOMAINS):
        return True
    tld = domain.rsplit(".", 1)[-1]
    return tld in _PLACEHOLDER_EMAIL_TLDS or tld in _ASSET_TLDS


def text_has_personal_email(text: str) -> bool:
    if not text:
        return False
    return any(not email_is_placeholder(em) for em in EMAIL_RE.findall(text))


def text_mark(text: str) -> int | None:
    if not text:
        return None
    for ch in text:
        point = ord(ch)
        if point in _TEXT_MARKS:
            return point
    return None


def blob_has_bom(data: bytes) -> bool:
    return bool(data) and data.startswith(_BOM_PREFIXES)


def _is_bak(name: str) -> bool:
    base = name.rsplit("/", 1)[-1]
    if base.endswith(".bak") or base == ".bak":
        return True
    if ".bak-" in base or base.startswith(".bak-"):
        return True
    return False


def junk_kind(path: str) -> str | None:
    parts = path.replace("\\", "/").split("/")
    for part in parts:
        if part == "__pycache__" or part.endswith(".pyc") or part == ".pyc":
            return "bytecode/cache"
        if part in {".DS_Store"} or part.casefold() == "thumbs.db":
            return "os-junk"
        if part.endswith("~") or part.endswith(".swp") or part.endswith(".orig"):
            return "backup"
        if _is_bak(part):
            return "backup"
    return None


def _high_entropy(val: str) -> bool:
    if len(val) < 20:
        return False
    if _KEBAB_RE.fullmatch(val):
        return False
    if len(val) in (40, 64) and _HEX_RE.fullmatch(val):
        return True
    classes = sum(
        (
            any(c.islower() for c in val),
            any(c.isupper() for c in val),
            any(c.isdigit() for c in val),
            any(c in "/+_=" for c in val),
        )
    )
    return classes >= 3


def credential_kinds(text: str) -> list[str]:
    if not text:
        return []
    kinds: list[str] = []

    def add(kind: str) -> None:
        if kind not in kinds:
            kinds.append(kind)

    if _PEM_BEGIN_RE.search(text):
        add("pem-private-key")
    if _AWS_ID_RE.search(text):
        add("aws-access-key-id")
    if _GITHUB_PAT_RE.search(text):
        add("github-pat")
    if _PYPI_RE.search(text):
        add("pypi-token")
    if _SLACK_RE.search(text):
        add("slack-token")
    if _SK_RE.search(text):
        add("sk-api-key")
    for match in _ASSIGN_RE.finditer(text):
        if _high_entropy(match.group(1)):
            add("high-entropy-secret-assign")
            break
    for line in text.splitlines():
        if _AWS_ID_RE.search(line) or line.rstrip().endswith("EXAMPLEKEY"):
            for match in _AWS_SECRET_RE.finditer(line):
                if not _AWS_ID_RE.fullmatch(match.group(0)):
                    add("aws-secret-access-key")
                    break
    return kinds


def load_word_file(path: Path) -> set[str]:
    words: set[str] = set()
    try:
        for ln in path.read_text(encoding="utf-8").splitlines():
            ln = ln.split("#", 1)[0].strip()
            if ln:
                words.add(ln.casefold())
    except OSError:
        pass
    return words


def ordinary_words(
    root: Path, words_file: Path, extra: tuple[str, ...] = ()
) -> tuple[set[str], set[str]]:
    """Return (allow, vocab).

    allow is this repo's words file plus config extras, used for mid-line
    tokens. vocab is allow plus lower-case words in the tree, used at
    line and sentence starts, together with the bundled English words in
    tools/english_words.txt. Shared technical entries marked for
    check_hygiene in tools/common_allow.txt also apply to this list.
    """
    allow = load_word_file(words_file)
    allow.update(w.casefold() for w in extra if w)
    allow.update(common_allow.TECHNICAL)
    vocab = set(allow)
    try:
        raw = subprocess.check_output(
            ["git", "grep", "-h", "-o", "-w", "-I", "-E", "[a-z]{3,21}", "HEAD", "--", "."],
            cwd=root,
            stderr=subprocess.DEVNULL,
        )
        vocab.update(_LOWER_WORD_RE.findall(raw.decode("utf-8", "replace")))
    except (OSError, subprocess.CalledProcessError):
        pass
    # Bundled English words count as ordinary words at start positions too,
    # so an ordinary word the tree never uses in lower case (an inflected
    # form such as a past tense) is not read as a name there.
    vocab.update(common_allow.ENGLISH)
    return allow, vocab


def _personal_name_offsets(
    text: str, allow: set[str], vocab: set[str], *, title: bool = False
) -> list[int]:
    """title=True: the first line is a title (a PR title or a commit subject),
    Title Case by convention, so each of its tokens takes the vocab test."""
    if not text:
        return []
    starts = {
        m.start(1)
        for rx in (_LINE_START_RE, _SENTENCE_START_RE)
        for m in rx.finditer(text)
        if m.group(1).casefold() in vocab
    }
    heading = _heading_token_starts(text)
    if title:
        first = text.split("\n", 1)[0]
        heading |= {m.start() for m in _NAME_TOKEN_RE.finditer(first)}
    offsets: list[int] = []
    for match in _NAME_TOKEN_RE.finditer(text):
        word = match.group(0).casefold()
        if match.start() in starts:
            continue
        if match.start() in heading and word in vocab:
            continue
        if word not in allow:
            offsets.append(match.start())
    return offsets


def text_has_personal_name_token(
    text: str, allow: set[str], vocab: set[str], *, title: bool = False
) -> bool:
    return bool(_personal_name_offsets(text, allow, vocab, title=title))


def kinds_in_text(
    text: str,
    allow: set[str],
    vocab: set[str],
    *,
    title: bool = False,
    deny: tuple[str, ...] = (),
    addresses: tuple[str, ...] = (),
) -> list[str]:
    out: list[str] = []
    if text_has_forbidden_address(text, addresses):
        out.append("non-documentation address")
    if text_has_personal_home_path(text):
        out.append("home path with a login name")
    if text_has_personal_email(text):
        out.append("email outside placeholder domains")
    for cred in credential_kinds(text):
        out.append(f"credential shape ({cred})")
    if text_has_personal_name_token(text, allow, vocab, title=title):
        out.append("personal name token")
    if deny:
        folded = text.casefold()
        for word in deny:
            if word and word in folded:
                out.append("deny-list")
                break
    mark = text_mark(text)
    if mark is not None:
        out.append(f"typographic mark U+{mark:04X}")
    return out


def _string_list(data: dict, key: str) -> tuple[str, ...] | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise OSError(f"config {key} must be a list of strings")
    return tuple(item.strip() for item in val if item.strip())


def _string_opt(data: dict, key: str) -> str | None:
    val = data.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise OSError(f"config {key} must be a string")
    return val.strip() or None


def load_hygiene_config(
    root: Path,
    config_path: Path | None = None,
    *,
    roles: list[str] | None = None,
    words_file: str | None = None,
) -> HygieneConfig:
    cfg = HygieneConfig()
    path = config_path if config_path is not None else root / DEFAULT_CONFIG_REL
    if path.is_file():
        try:
            raw = path.read_text(encoding="utf-8")
            data = tomllib.loads(raw)
        except tomllib.TOMLDecodeError as exc:
            raise OSError(f"config is not valid toml: {exc}") from exc
        except OSError as exc:
            raise OSError(f"cannot read config {path}: {exc}") from exc
        file_roles = data.get("roles")
        if file_roles is not None:
            if not isinstance(file_roles, list) or not all(
                isinstance(item, str) and item.strip() for item in file_roles
            ):
                raise OSError("config roles must be a list of strings")
            cfg = replace(cfg, roles=tuple(item.strip() for item in file_roles))
        file_words = data.get("words_file")
        if file_words is not None:
            if not isinstance(file_words, str) or not file_words.strip():
                raise OSError("config words_file must be a string")
            cfg = replace(cfg, words_file=file_words.strip())
        extra = data.get("words")
        if extra is not None:
            if not isinstance(extra, list) or not all(isinstance(item, str) for item in extra):
                raise OSError("config words must be a list of strings")
            cfg = replace(
                cfg,
                extra_words=tuple(item.strip() for item in extra if item.strip()),
            )
        exclude = _string_list(data, "exclude")
        if exclude is not None:
            cfg = replace(cfg, exclude=exclude)
        marks = _string_list(data, "marks_allowed")
        if marks is not None:
            cfg = replace(cfg, marks_allowed=marks)
        deny = data.get("deny_list")
        if deny is not None:
            if not isinstance(deny, str):
                raise OSError("config deny_list must be a string")
            cfg = replace(cfg, deny_list=deny.strip() or None)
        plant = _string_opt(data, "selftest_fixture")
        if plant is not None:
            cfg = replace(cfg, selftest_fixture=plant)
        addresses = _string_list(data, "addresses")
        if addresses is not None:
            cfg = replace(cfg, addresses=addresses)
        os_allow = _string_list(data, "os_bytes_allow")
        if os_allow is not None:
            cfg = replace(cfg, os_bytes_allow=os_allow)
    if roles:
        cfg = replace(cfg, roles=tuple(item.strip() for item in roles if item.strip()))
    if words_file:
        cfg = replace(cfg, words_file=words_file)
    return cfg

def _git(root: Path, *args: str) -> bytes:
    try:
        return subprocess.check_output(
            ["git", *args], cwd=root, stderr=subprocess.PIPE
        )
    except subprocess.CalledProcessError as exc:
        err = exc.stderr.decode("utf-8", "replace").strip() if exc.stderr else ""
        raise OSError(err or f"git {' '.join(args)} failed") from exc
    except OSError as exc:
        raise OSError(f"git failed: {exc}") from exc


def _rev_list(root: Path, base: str, head: str) -> list[str]:
    raw = _git(root, "rev-list", "--reverse", f"{base}..{head}")
    return [ln.strip() for ln in raw.decode().splitlines() if ln.strip()]


# Dependabot's exact identity, assembled so this file passes its own scan.
# Its commits end with a sign-off trailer carrying the platform support
# address; the PR body quotes upstream release notes with people's names.
# Only these exact forms are skipped (card: dependabot exemption).
_DEPENDABOT_ADDR = "49699333+dependabot[bot]" + "@" + "users.noreply.github.com"
_DEPENDABOT_TRAILER = "Signed-off-by: dependabot[bot] <" + "support" + "@" + "github.com>"
_NAME_KIND = "personal name token"
_SHADOW = None


def drop_dependabot_trailer(email: str, body: str) -> str:
    """The commit body without Dependabot's sign-off line, for its own commits only."""
    if email.strip() != _DEPENDABOT_ADDR:
        return body
    return "\n".join(ln for ln in body.splitlines() if ln.strip() != _DEPENDABOT_TRAILER)


def event_is_dependabot(pr: dict) -> bool:
    """True when the PR was opened by the dependabot[bot] Bot account (exact login)."""
    user = pr.get("user") or {}
    return user.get("type") == "Bot" and user.get("login") == "dependabot[bot]"


def _commit_meta(root: Path, rev: str) -> tuple[str, str, str]:
    raw = _git(root, "log", "-1", "--format=%an%x1f%ae%x1e%B", rev)
    head, _, body = raw.decode("utf-8", "replace").partition("\x1e")
    name, _, email = head.strip().partition("\x1f")
    return name, email, body


@dataclass(frozen=True)
class _RawEntry:
    path: str
    mode: str
    oid: str


def _entries_from_raw_z(raw: bytes) -> list[_RawEntry]:
    """New-side paths from `git diff-tree` / `git diff` `--raw -z` output."""
    entries: list[_RawEntry] = []
    parts = raw.split(b"\0")
    i = 0
    n = len(parts)
    while i < n:
        meta = parts[i]
        i += 1
        if not meta.startswith(b":"):
            continue
        fields = meta.decode("ascii", "replace").split()
        if len(fields) < 5:
            continue
        new_mode = fields[1]
        new_oid = fields[3]
        status = fields[4]
        if i >= n:
            break
        path = parts[i].decode("utf-8", "replace")
        i += 1
        if status[:1] in ("R", "C"):
            if i >= n:
                break
            path = parts[i].decode("utf-8", "replace")
            i += 1
        if path:
            entries.append(_RawEntry(path=path, mode=new_mode, oid=new_oid))
    return entries


_HUNK_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _decode_diff_path(value: str) -> str | None:
    """decode the new-side path from a git diff +++ header."""
    value = value.split("\t", 1)[0] if not value.startswith('"') else value.rstrip("\t")
    if value == "/dev/null":
        return None
    if value.startswith('"') and value.endswith('"'):
        raw = value[1:-1]
        data = bytearray()
        escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13}
        i = 0
        while i < len(raw):
            c = raw[i]
            if c == "\\" and i + 1 < len(raw):
                nxt = raw[i + 1]
                octal = raw[i + 1:i + 4]
                if len(octal) == 3 and all(ch in "01234567" for ch in octal):
                    data.append(int(octal, 8))
                    i += 4
                    continue
                if nxt in escapes:
                    data.append(escapes[nxt])
                else:
                    data.extend(nxt.encode("utf-8"))
                i += 2
                continue
            data.extend(c.encode("utf-8"))
            i += 1
        value = data.decode("utf-8", "replace")
    return value[2:] if value.startswith("b/") else value


def _parse_added(raw: bytes, fallback: str) -> tuple[str, list[str]]:
    """Return the same added text as before and one file:line location per line."""
    added: list[str] = []
    locations: list[str] = []
    path: str | None = None
    line_no = 0
    old_left = new_left = 0
    git_line_reported = 0

    def separator(part: str) -> str:
        if part.endswith("\r\n"):
            return "\r\n"
        if part and part[-1] in "\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029":
            return part[-1]
        return ""

    physical_continuation = False
    for part in raw.decode("utf-8", "replace").splitlines(keepends=True):
        sep = separator(part)
        ln = part[:-len(sep)] if sep else part
        continuation = physical_continuation
        physical_continuation = bool(sep and sep != "\n" and sep != "\r\n")

        if not continuation:
            in_hunk = old_left > 0 or new_left > 0
            if in_hunk and ln.startswith("+"):
                git_line_reported = line_no
                line_no += 1
                new_left -= 1
            elif in_hunk and ln.startswith("-"):
                old_left -= 1
                git_line_reported = line_no
            elif in_hunk and ln.startswith(" "):
                git_line_reported = line_no
                line_no += 1
                old_left -= 1
                new_left -= 1
            elif ln.startswith("\\"):
                git_line_reported = line_no
            else:
                git_line_reported = 0
                hunk = _HUNK_RE.match(ln)
                if hunk:
                    old_left = int(hunk.group(1)) if hunk.group(1) is not None else 1
                    line_no = int(hunk.group(2))
                    new_left = int(hunk.group(3)) if hunk.group(3) is not None else 1
                elif ln.startswith("+++ "):
                    path = _decode_diff_path(ln[4:])
                    old_left = new_left = 0
                elif ln.startswith(("diff --git ", "diff --cc ", "diff --combined ")):
                    path = None
                    old_left = new_left = 0
        if ln.startswith("+") and not ln.startswith("+++"):
            added.append(ln[1:])
            if path and git_line_reported > 0:
                locations.append(f"{path}:{git_line_reported}")
            else:
                locations.append(fallback)
    return "\n".join(added), locations


def _commit_added(root: Path, rev: str) -> tuple[list[_RawEntry], str]:
    paths, added, _locations = _commit_added_locations(root, rev)
    return paths, added


def _commit_added_locations(root: Path, rev: str) -> tuple[list[_RawEntry], str, list[str]]:
    names = _git(
        root,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "-r",
        "--diff-filter=ACM",
        "--raw",
        "-z",
        rev,
    )
    paths = _entries_from_raw_z(names)
    raw = _git(
        root, "show", "--format=", "--unified=0", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "--no-color", "--no-ext-diff", rev,
    )
    added, locations = _parse_added(raw, f"git commit {rev[:12]} diff")
    return paths, added, locations


def _personal_name_lines(text: str, allow: set[str], vocab: set[str], title: bool = False) -> set[int]:
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    return {
        bisect.bisect_right(starts, offset) - 1
        for offset in _personal_name_offsets(text, allow, vocab, title=title)
    }


def _located_findings(
    fallback: str,
    text: str,
    locations: list[str],
    allow: set[str],
    vocab: set[str],
    *,
    title: bool = False,
    deny: tuple[str, ...] = (),
    addresses: tuple[str, ...] = (),
    shadow_source: str = "tree",
) -> list[Finding]:
    """locate findings without changing which kinds the original scan detects."""
    if _SHADOW is not None:
        try:
            _SHADOW.collect(fallback, text, locations, allow, vocab, title, deny, addresses, shadow_source)
        except Exception:
            pass
    original = kinds_in_text(text, allow, vocab, title=title, deny=deny, addresses=addresses)
    if not original:
        return []
    wanted = set(original)
    lines = text.split("\n")
    located: dict[str, list[Finding]] = {kind: [] for kind in original}
    name_lines = _personal_name_lines(text, allow, vocab, title) if _NAME_KIND in wanted else set()

    def location(i: int) -> str:
        if i < len(locations) and locations[i]:
            return locations[i]
        return fallback

    seen: set[tuple[str, str]] = set()

    def append(kind: str, i: int) -> None:
        where = location(i)
        key = (kind, where)
        if key not in seen:
            seen.add(key)
            located[kind].append(Finding(kind=kind, where=where))

    for i, line in enumerate(lines):
        if not line and i not in name_lines:
            continue
        if i in name_lines:
            append(_NAME_KIND, i)
        # Only inspect rules that the aggregate scan found; never echo content.
        found: list[str] = []
        if "non-documentation address" in wanted and text_has_forbidden_address(line, addresses):
            found.append("non-documentation address")
        if "home path with a login name" in wanted and text_has_personal_home_path(line):
            found.append("home path with a login name")
        if "email outside placeholder domains" in wanted and text_has_personal_email(line):
            found.append("email outside placeholder domains")
        if any(k.startswith("credential shape (") for k in wanted):
            found.extend(f"credential shape ({c})" for c in credential_kinds(line))
        if "deny-list" in wanted:
            folded = line.casefold()
            if any(word and word in folded for word in deny):
                found.append("deny-list")
        for kind in wanted:
            if kind.startswith("typographic mark U+"):
                mark = int(kind.rsplit("U+", 1)[1], 16)
                if chr(mark) in line:
                    found.append(kind)
        for kind in found:
            if kind in wanted:
                append(kind, i)

    # Some assignments and deny-list entries span more than one line.
    if "credential shape (high-entropy-secret-assign)" in wanted:
        kind = "credential shape (high-entropy-secret-assign)"
        for m in _ASSIGN_RE.finditer(text):
            if _high_entropy(m.group(1)) and "\n" in m.group(0):
                match_start = m.start()
                while match_start < m.end() and text[match_start].isspace():
                    match_start += 1
                append(kind, text.count("\n", 0, match_start))
    if "deny-list" in wanted:
        folded_text = text.casefold()
        for word in deny:
            if word and "\n" in word:
                pos = folded_text.find(word)
                while pos >= 0:
                    # casefold can change length; use a line-by-line mapping.
                    mapped = _fold_offset_line(text, pos)
                    append("deny-list", mapped)
                    pos = folded_text.find(word, pos + max(1, len(word)))

    result: list[Finding] = []
    for kind in original:
        result.extend(located[kind] or [Finding(kind=kind, where=fallback)])
    return result


def _fold_offset_line(text: str, pos: int) -> int:
    count = 0
    for i, line in enumerate(text.split("\n")):
        count += len(line.casefold()) + 1
        if pos < count:
            return i
    return 0


def _scan_text(
    where: str,
    text: str,
    allow: set[str],
    vocab: set[str],
    *,
    title: bool = False,
    deny: tuple[str, ...] = (),
    addresses: tuple[str, ...] = (),
    shadow_source: str = "tree",
) -> list[Finding]:
    locations = [f"{where}:{i}" for i, _ in enumerate(text.split("\n"), 1)]
    return _located_findings(
        where, text, locations, allow, vocab, title=title, deny=deny, addresses=addresses,
        shadow_source=shadow_source,
    )


def _word_sets(root: Path, cfg: HygieneConfig) -> tuple[set[str], set[str]]:
    words_path = Path(cfg.words_file)
    if not words_path.is_absolute():
        words_path = root / words_path
    return ordinary_words(root, words_path, cfg.extra_words)


def _commit_findings(
    root: Path, rev: str, allow: set[str], vocab: set[str], deny: tuple[str, ...], cfg: HygieneConfig
) -> list[Finding]:
    short = rev[:12]
    _name, email, original = _commit_meta(root, rev)
    body = drop_dependabot_trailer(email, original)
    if email.strip() == _DEPENDABOT_ADDR:
        message = []
        git_line = 1
        for part in original.splitlines(keepends=True):
            content = part.splitlines()
            line = content[0] if content else ""
            if line.strip() != _DEPENDABOT_TRAILER:
                message.append(f"git commit {short} message:{git_line}")
            if part.endswith("\n"):
                git_line += 1
    else:
        message = [f"git commit {short} message:{i}" for i, _ in enumerate(original.split("\n"), 1)]
    return _located_findings(
        f"git commit {short}", body, message, allow, vocab,
        title=True, deny=deny, addresses=cfg.addresses, shadow_source="commit",
    )


def _historical(location: str, short: str) -> str:
    if location.startswith(f"git commit {short}"):
        return location
    return f"git commit {short}: {location}"


def scan_range(root: Path, base: str, head: str, cfg: HygieneConfig) -> list[Finding]:
    allow, vocab = _word_sets(root, cfg)
    deny = deny_words(root, cfg)
    findings: list[Finding] = []
    portability: list[tuple[int, str]] = []
    for rev in _rev_list(root, base, head):
        short = rev[:12]
        findings.extend(_commit_findings(root, rev, allow, vocab, deny, cfg))
        paths, added, locations = _commit_added_locations(root, rev)
        for entry in paths:
            kind = junk_kind(entry.path)
            if kind:
                findings.append(Finding(kind=f"junk file ({kind})", where=f"git commit {short}: {entry.path}:1"))
            if not entry.mode.startswith("100"):
                continue
            try:
                blob = _git(root, "cat-file", "blob", entry.oid)
            except OSError as exc:
                raise OSError(f"cannot read blob {entry.oid}: {exc}") from exc
            if blob_has_bom(blob):
                findings.append(Finding(kind="byte-order mark", where=f"git commit {short}: {entry.path}:1"))
            if not path_is_under(entry.path, cfg.exclude):
                for kind, line in os_bytes.blob_findings(entry.path, blob, cfg.os_bytes_allow):
                    portability.append((len(findings), entry.path))
                    findings.append(Finding(kind=kind, where=f"git commit {short}: {entry.path}:{line}"))
        findings.extend(_located_findings(
            f"git commit {short} diff", added, [_historical(loc, short) for loc in locations],
            allow, vocab, deny=deny, addresses=cfg.addresses, shadow_source="range",
        ))
    # Portability depends on the resulting tree. Allow a forward commit to
    # correct CRLF or shlex issues; secrets and personal data in history
    # remain blocking regardless of later changes.
    if not portability:
        return findings
    final: dict[str, set[str]] = {}
    corrected: set[int] = set()
    for index, path in portability:
        if path not in final:
            raw = _git(root, "--literal-pathspecs", "ls-tree", "-z", head, "--", path)
            current: set[str] = set()
            for record in raw.split(b"\0"):
                if not record:
                    continue
                meta, _ = record.split(b"\t", 1)
                mode, _, oid = meta.decode("ascii").split(" ", 2)
                if mode.startswith("100"):
                    blob = _git(root, "cat-file", "blob", oid)
                    current.update(kind for kind, _ in os_bytes.blob_findings(path, blob, cfg.os_bytes_allow))
            final[path] = current
        if findings[index].kind not in final[path]:
            corrected.add(index)
    return [item for index, item in enumerate(findings) if index not in corrected]


def _staged_paths(root: Path) -> list[_RawEntry]:
    raw = _git(root, "diff", "--cached", "--diff-filter=ACM", "--raw", "-z")
    return _entries_from_raw_z(raw)


def _staged_added(root: Path) -> tuple[str, list[str]]:
    raw = _git(
        root, "diff", "--cached", "--unified=0", "--no-renames",
        "--src-prefix=a/", "--dst-prefix=b/", "--no-color", "--no-ext-diff",
    )
    return _parse_added(raw, "staged diff")


def _staged_added_text(root: Path) -> str:
    return _staged_added(root)[0]


def _mark_line(text: str, mark: int) -> int:
    return text.count("\n", 0, text.index(chr(mark))) + 1


def scan_staged(root: Path, cfg: HygieneConfig) -> list[Finding]:
    """BOM and typographic marks on each staged blob; other rules on added lines.

    Name-token and identifier rules follow the range scan: they look at
    added diff lines, not unchanged prose already on the branch. A
    byte-order mark or typographic mark on an unchanged line of a
    staged file still fails, because those are read from the blob.
    Paths in exclude are skipped. Typographic marks under marks_allowed
    are skipped.
    """
    allow, vocab = _word_sets(root, cfg)
    deny = deny_words(root, cfg)
    findings: list[Finding] = []
    for entry in _staged_paths(root):
        if path_is_under(entry.path, cfg.exclude):
            continue
        kind = junk_kind(entry.path)
        if kind:
            findings.append(Finding(kind=f"junk file ({kind})", where=f"{entry.path}:1"))
        if not entry.mode.startswith("100"):
            continue
        try:
            blob = _git(root, "cat-file", "blob", entry.oid)
        except OSError as exc:
            raise OSError(f"cannot read staged blob {entry.oid}: {exc}") from exc
        if blob_has_bom(blob):
            findings.append(Finding(kind="byte-order mark", where=f"{entry.path}:1"))
        for kind, line in os_bytes.blob_findings(entry.path, blob, cfg.os_bytes_allow):
            findings.append(Finding(kind=kind, where=f"{entry.path}:{line}"))
        if b"\0" in blob[:8000]:
            continue
        if path_is_under(entry.path, cfg.marks_allowed):
            mark = None
        else:
            decoded = blob.decode("utf-8", "replace")
            mark = text_mark(decoded)
        if mark is not None:
            findings.append(Finding(kind=f"typographic mark U+{mark:04X}", where=f"{entry.path}:{_mark_line(decoded, mark)}"))
    added, locations = _staged_added(root)
    for item in _located_findings("staged diff", added, locations, allow, vocab, deny=deny, addresses=cfg.addresses, shadow_source="staged"):
        if item.kind.startswith("typographic mark"):
            continue
        findings.append(item)
    return findings


def scan_event(event_path: Path, allow: set[str], vocab: set[str]) -> list[Finding]:
    try:
        event = json.loads(event_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OSError(f"cannot read event file ({type(exc).__name__})") from exc
    pr = event.get("pull_request") or {}
    if not pr:
        return []
    findings: list[Finding] = []
    title = str(pr.get("title") or "")
    body = str(pr.get("body") or "").replace("\r\n", "\n")
    findings.extend(_scan_text("PR title", title, allow, vocab, title=True, shadow_source="pr"))
    body_findings = _scan_text("PR body", body, allow, vocab, shadow_source="pr")
    if event_is_dependabot(pr):
        # Upstream release notes name people; every other rule still applies.
        body_findings = [f for f in body_findings if f.kind != _NAME_KIND]
    findings.extend(body_findings)
    return findings


def _path_has_email(where: str) -> bool:
    # A file extension can hide the email domain from the normal email rule.
    for match in EMAIL_RE.finditer(where):
        addr = match.group(1)
        at = addr.index("@")
        for i in range(at + 1, len(addr)):
            if addr[i] == "." and text_has_personal_email(addr[:i]):
                return True
    return False


def safe_findings(findings: list[Finding], deny: tuple[str, ...] = ()) -> list[Finding]:
    """escape control characters and hide sensitive data embedded in file paths."""
    safe: list[Finding] = []
    for item in findings:
        where = item.where
        folded = where.casefold()
        sensitive = (
            text_has_forbidden_address(where)
            or text_has_personal_home_path(where)
            or text_has_personal_email(where)
            or _path_has_email(where)
            or bool(credential_kinds(where))
            or any(word and word in folded for word in deny)
        )
        if sensitive:
            commit = re.match(r"git commit ([0-9a-f]+): ", where)
            line = re.search(r":(\d+)$", where)
            prefix = f"git commit {commit.group(1)}: " if commit else ""
            where = prefix + "<redacted path>" + (f":{line.group(1)}" if line else "")
        where = "".join(
            ch if 32 <= ord(ch) < 127 else ch.encode("unicode_escape").decode("ascii")
            for ch in where
        )
        safe.append(replace(item, where=where))
    return safe


def to_markdown(findings: list[Finding], base: str, head: str) -> str:
    lines = [f"hygiene report: {base[:12]}..{head[:12]}", ""]
    if not findings:
        lines.append("no findings.")
        lines.append("")
        return "\n".join(lines)
    lines.append(f"{len(findings)} finding(s):")
    for item in findings:
        lines.append(f"- {item.kind} in {item.where}")
    lines.append("")
    lines.append("the report names the kind and path:line or commit, never the matched text.")
    lines.append("")
    return "\n".join(lines)



def path_is_under(rel: str, prefixes: tuple[str, ...]) -> bool:
    """True when rel equals a prefix or is under it, using posix paths."""
    norm = rel.replace("\\", "/").lstrip("./")
    for raw in prefixes:
        prefix = raw.replace("\\", "/").lstrip("./").rstrip("/")
        if not prefix:
            continue
        if norm == prefix or norm.startswith(prefix + "/"):
            return True
    return False


def rel_where(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def load_deny_list(path: Path | None) -> tuple[str, ...]:
    if path is None:
        return ()
    if not path.is_file():
        raise OSError(f"deny-list not found: {path}")
    words: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        words.append(line.casefold())
    return tuple(words)


def deny_words(root: Path, cfg: HygieneConfig) -> tuple[str, ...]:
    if not cfg.deny_list:
        return ()
    path = Path(cfg.deny_list)
    if not path.is_absolute():
        path = root / path
    return load_deny_list(path)


def iter_tree_files(root: Path, excluded: set[Path]):
    root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            name
            for name in dirnames
            if name not in SKIP_DIR_NAMES and not name.endswith(".egg-info")
        ]
        for name in filenames:
            if name in SKIP_DIR_NAMES:
                continue
            path = Path(dirpath) / name
            if path.suffix.lower() in SKIP_SUFFIXES:
                continue
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in excluded:
                continue
            try:
                resolved.relative_to(root)
            except ValueError:
                continue
            yield resolved


def excluded_paths(root: Path, cfg: HygieneConfig) -> set[Path]:
    out: set[Path] = set()
    for rel in cfg.exclude:
        path = (root / rel).resolve()
        if path.exists():
            out.add(path)
    return out


def scan_tree(root: Path, cfg: HygieneConfig) -> list[Finding]:
    """Scan every text file in the work tree, honouring exclude and marks_allowed."""
    allow, vocab = _word_sets(root, cfg)
    deny = deny_words(root, cfg)
    excluded = excluded_paths(root, cfg)
    findings: list[Finding] = []
    for path in iter_tree_files(root, excluded):
        where = rel_where(path, root)
        if path_is_under(where, cfg.exclude):
            continue
        kind = junk_kind(where)
        if kind:
            findings.append(Finding(kind=f"junk file ({kind})", where=f"{where}:1"))
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if not data:
            continue
        if blob_has_bom(data):
            findings.append(Finding(kind="byte-order mark", where=f"{where}:1"))
        for kind, line in os_bytes.shlex_findings(where, data, cfg.os_bytes_allow):
            findings.append(Finding(kind=kind, where=f"{where}:{line}"))
        if len(data) > MAX_BYTES or b"\0" in data[:8192]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for item in _scan_text(where, text, allow, vocab, deny=deny, addresses=cfg.addresses):
            if item.kind.startswith("typographic mark") and path_is_under(where, cfg.marks_allowed):
                continue
            findings.append(item)
    findings.extend(_index_line_ending_findings(root, cfg))
    return findings


def _index_line_ending_findings(root: Path, cfg: HygieneConfig) -> list[Finding]:
    """Line endings of tracked files, read from index blobs, for --tree.

    The work tree is not used here: a Windows checkout may convert LF to
    CRLF on disk, and text writes in tests do the same, while the blob
    keeps the bytes that are committed. Outside a git work tree there is
    no index, so no line-ending finding is reported.
    """
    try:
        raw = _git(root, "ls-files", "-s", "-z")
    except OSError:
        return []
    findings: list[Finding] = []
    for record in raw.split(b"\0"):
        if not record or b"\t" not in record:
            continue
        meta, path_b = record.split(b"\t", 1)
        fields = meta.decode("ascii", "replace").split()
        if len(fields) < 3 or not fields[0].startswith("100") or fields[2] != "0":
            continue
        path = path_b.decode("utf-8", "replace")
        if path_is_under(path, cfg.exclude):
            continue
        try:
            blob = _git(root, "cat-file", "blob", fields[1])
        except OSError:
            continue
        for kind, line in os_bytes.line_ending_findings(path, blob, cfg.os_bytes_allow):
            findings.append(Finding(kind=kind, where=f"{path}:{line}"))
    return findings


def scan_commit_messages(
    root: Path, base: str, head: str, cfg: HygieneConfig
) -> list[Finding]:
    """Scan commit messages in BASE..HEAD, not the diffs (the --tree range)."""
    allow, vocab = _word_sets(root, cfg)
    deny = deny_words(root, cfg)
    findings: list[Finding] = []
    for rev in _rev_list(root, base, head):
        findings.extend(_commit_findings(root, rev, allow, vocab, deny, cfg))
    return findings


# Each planted form, keyed by its label in the fixture, and the kind it
# must report. A form is the labelled line plus any lines up to the next
# blank line, so a multi-line PEM block counts as one form. Kinds are this
# scanner's names. Name-token findings are ignored: the fixture proves
# email, home path, secret and mark rules, not the word list.
PLANT_FORMS: dict[str, str] = {
    "email": "email outside placeholder domains",
    "windows home": "home path with a login name",
    "posix home": "home path with a login name",
    "macos home": "home path with a login name",
    "wsl share": "home path with a login name",
    "wsl share forward slashes": "home path with a login name",
    "wsl localhost share": "home path with a login name",
    "wsl localhost share forward slashes": "home path with a login name",
    "wsl mnt windows home": "home path with a login name",
    "pem": "credential shape (pem-private-key)",
    "github token shape": "credential shape (github-pat)",
    "aws key shape": "credential shape (aws-access-key-id)",
    "pypi token shape": "credential shape (pypi-token)",
    "sk key shape": "credential shape (sk-api-key)",
    "sk project key shape": "credential shape (sk-api-key)",
}
PLANT_CLEAN_PREFIX = "clean "


def plant_forms(text: str) -> dict[str, str]:
    """Map each label in the fixture to the text of its form."""
    forms: dict[str, str] = {}
    label: str | None = None
    lines: list[str] = []
    for raw in text.splitlines() + [""]:
        if not raw.strip():
            if label is not None:
                forms[label] = "\n".join(lines)
            label, lines = None, []
            continue
        if label is None:
            head, sep, _ = raw.partition(":")
            if not sep:
                continue
            label = head.strip()
        lines.append(raw)
    return forms


def _selftest_kinds(text: str) -> list[str]:
    return [k for k in kinds_in_text(text, set(), set()) if k != "personal name token"]


def run_selftest(root: Path, cfg: HygieneConfig) -> int:
    plant = Path(cfg.selftest_fixture)
    if not plant.is_absolute():
        plant = root / plant
    if not plant.is_file():
        print(
            f"hygiene self-test: planted fixture missing: {cfg.selftest_fixture}",
            file=sys.stderr,
        )
        return 2
    try:
        text = plant.read_text(encoding="utf-8")
    except OSError:
        print("hygiene self-test: planted fixture could not be read", file=sys.stderr)
        return 2
    forms = plant_forms(text)
    failures: list[str] = []
    for label, kind in PLANT_FORMS.items():
        if label not in forms:
            failures.append(f"form missing from fixture: {label}")
        elif kind not in _selftest_kinds(forms[label]):
            failures.append(f"form not reported as {kind}: {label}")
    clean = [label for label in forms if label.startswith(PLANT_CLEAN_PREFIX)]
    for label in clean:
        kinds = _selftest_kinds(forms[label])
        if kinds:
            failures.append(f"near miss reported as {', '.join(kinds)}: {label}")
    if failures:
        print("hygiene self-test failed:", file=sys.stderr)
        for line in failures:
            print(f"- {line}", file=sys.stderr)
        return 1
    print(
        f"hygiene self-test ok: {len(PLANT_FORMS)} planted forms reported, "
        f"{len(clean)} near misses clean."
    )
    return 0



def _start_shadow(args, root: Path, cfg: HygieneConfig) -> None:
    global _SHADOW
    try:
        log_path = args.shadow_log if args.shadow_log is not None else os.environ.get("HYGIENE_SHADOW_LOG")
        if not log_path:
            return
        import importlib.util

        model_path = args.shadow_model if args.shadow_model is not None else os.environ.get("HYGIENE_SHADOW_MODEL")
        path = Path(__file__).resolve().with_name("hygiene_shadow.py")
        spec = importlib.util.spec_from_file_location("_check_hygiene_shadow", path)
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import types

        checker = sys.modules.get(__name__) or types.SimpleNamespace(**globals())
        cycle_id = getattr(args, "shadow_cycle_id", None)
        collector = module.ShadowLog(checker, log_path, model_path, cycle_id)
        collector.deny = deny_words(root, cfg)
        collector.addresses = cfg.addresses
        _SHADOW = collector
    except Exception:
        _SHADOW = None


def main(argv: list[str] | None = None) -> int:
    global _SHADOW
    previous = _SHADOW
    _SHADOW = None
    try:
        return _main(argv)
    finally:
        _SHADOW = previous


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="report hygiene findings in a PR or push range")
    ap.add_argument(
        "--base",
        default=None,
        help="diff base revision (required unless --staged, --tree or --selftest)",
    )
    ap.add_argument("--head", default="HEAD", help="diff head revision")
    ap.add_argument("--root", type=Path, default=Path.cwd(), help="git work tree to scan")
    ap.add_argument(
        "--event",
        type=Path,
        default=None,
        help="GitHub event json (PR title and body); default none",
    )
    ap.add_argument(
        "--config",
        type=Path,
        default=None,
        help="toml config (roles, words_file, words, exclude, marks_allowed, deny_list, selftest_fixture); default ci/hygiene.toml if present",
    )
    ap.add_argument("--words-file", default=None, help="ordinary-words file, default tools/hygiene_words.txt")
    ap.add_argument(
        "--deny-list",
        type=Path,
        default=None,
        help="optional deny-list file (overrides deny_list in the config)",
    )
    ap.add_argument("--json", action="store_true", help="print JSON instead of markdown")
    ap.add_argument("--strict", action="store_true", help="exit 1 when there are findings")
    ap.add_argument(
        "--staged",
        action="store_true",
        help="scan staged index blobs instead of a commit range",
    )
    ap.add_argument(
        "--tree",
        action="store_true",
        help="scan the work tree; with --base, also scan commit messages in the range",
    )
    ap.add_argument(
        "--selftest",
        action="store_true",
        help="prove the scanner against the planted fixture and exit",
    )
    ap.add_argument(
        "--shadow-log",
        default=None,
        metavar="PATH",
        help="append opt-in redacted personal-name candidate JSONL to a local file (default: HYGIENE_SHADOW_LOG, else off); never changes findings or exit code",
    )
    ap.add_argument(
        "--shadow-model",
        default=None,
        metavar="PATH",
        help="optional hygiene_personal_names artifact directory used only to score shadow records (default: HYGIENE_SHADOW_MODEL, else unscored)",
    )
    ap.add_argument(
        "--shadow-cycle-id",
        default=None,
        metavar="ID",
        help="cycle identifier recorded with scored shadow records, separately from the artifact version (default: HYGIENE_SHADOW_CYCLE_ID, else inferred from the model; e.g. cycle_1 or cycle_4)",
    )
    args = ap.parse_args(argv)
    if not args.staged and not args.tree and not args.selftest and not args.base:
        ap.error("--base is required unless --staged, --tree or --selftest")
    try:
        root = args.root
        cfg = load_hygiene_config(root, args.config, words_file=args.words_file)
        if args.deny_list is not None:
            cfg = replace(cfg, deny_list=str(args.deny_list))
        if args.selftest:
            return run_selftest(root, cfg)
        _start_shadow(args, root, cfg)
        if args.staged:
            base, head = "staged", "index"
            findings = scan_staged(root, cfg)
        elif args.tree:
            base, head = "tree", "worktree"
            findings = scan_tree(root, cfg)
            if args.base:
                base = _git(root, "rev-parse", "--verify", f"{args.base}^{{commit}}").decode().strip()
                head = _git(root, "rev-parse", "--verify", f"{args.head}^{{commit}}").decode().strip()
                findings.extend(scan_commit_messages(root, base, head, cfg))
        else:
            base = _git(root, "rev-parse", "--verify", f"{args.base}^{{commit}}").decode().strip()
            head = _git(root, "rev-parse", "--verify", f"{args.head}^{{commit}}").decode().strip()
            findings = scan_range(root, base, head, cfg)
        if args.event is not None:
            allow, vocab = _word_sets(root, cfg)
            findings.extend(scan_event(args.event, allow, vocab))
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"check_hygiene: {exc}", file=sys.stderr)
        return 2
    findings = safe_findings(findings, deny_words(root, cfg))
    if _SHADOW is not None:
        try:
            _SHADOW.flush(root)
        except Exception:
            pass
    if args.json:
        payload = {
            "base": base,
            "head": head,
            "findings": [asdict(item) for item in findings],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        sys.stdout.write(to_markdown(findings, base, head))
    return 1 if (args.strict and findings) else 0


if __name__ == "__main__":
    sys.exit(main())
