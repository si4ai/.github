"""opt-in local shadow logging and standard-library scoring for hygiene names.

Nothing here changes hygiene findings. Records never include a scanned unit
that trips a hard hygiene rule.
"""
from __future__ import annotations

import bisect
import hashlib
import ipaddress
import json
import math
import os
import re
import stat
import subprocess
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath

SCHEMA = "hygiene_personal_names_shadow/1"
LIMIT = 160
TOK_RE = re.compile(r"[A-Za-z][A-Za-z'\-]*|[^\sA-Za-z]")
ATTRIB_PREV = {
    "asked", "ask", "by", "from", "with", "per", "cc", "thanks", "thank", "ping",
    "to", "via", "tell", "told", "notify", "contact", "credit", "loop", "sync",
    "pair", "handed", "following", "waiting", "reported", "reviewed", "approved",
    "suggested", "confirmed", "authored", "written", "talk", "mentioned",
}
HUMAN_VERB_NEXT = {
    "said", "says", "wrote", "merged", "approved", "reviewed", "flagged",
    "pointed", "mentioned", "noted", "asked", "suggested", "reported", "fixed",
    "added", "walked", "shared", "confirmed", "noticed", "found", "proposed",
}
HUMAN_NOUN_NEXT = {"note", "notes", "suggestion", "suggestions", "comment", "comments", "review", "feedback", "patch", "idea", "approval"}
TECH_NEXT = {"period", "access", "series", "coding", "permissions", "layout", "timeout", "interval", "pointer", "window", "algorithm", "order", "hashing", "thread"}
SIGNAL_KEYS = (
    "prev_attrib", "prev_by_from", "prev_at_mention", "next_possessive",
    "next_human_verb", "next_human_noun", "adj_title_pair_right",
    "adj_title_pair_left", "in_backticks", "code_syntax", "call_syntax",
    "hyphen_joined", "tok_in_english", "tok_len", "kind_diff", "kind_commit",
    "kind_pr", "kind_doc", "kind_comment", "prev_det_or_adj", "starts_clause",
    "ends_clause", "next_tech_noun",
)
CYCLE4_SIGNAL_KEYS = (
    "quoted_token", "markdown_heading", "html_markup", "next_tech_role", "prev_loop_in",
)
ALL_SIGNAL_KEYS = SIGNAL_KEYS + CYCLE4_SIGNAL_KEYS
TECH_ROLE_NEXT = {
    "method", "instance", "codebase", "pointer", "series", "coding", "hashing",
    "editors", "versions", "section", "trailer",
}
TITLE_RE = re.compile(r"^[A-Z][a-z]{2,20}(?:'s)?$")
DOC_EXT = frozenset({".md", ".rst", ".txt", ".markdown"})
CODE_EXT = frozenset({".py", ".go", ".rs", ".ts", ".js", ".c", ".h", ".cpp", ".cc"})
COMMENT_RE = re.compile(r"^\s*(#|//|/\*|\*|--)\s?")
INLINE_COMMENT_RE = re.compile(r"\s(#|//|/\*)\s?")
NULL_SCORE = {
    "cycle_id": "",
    "hc_prob": None,
    "hc_decision": None,
    "hc_artifact_version": None,
    "latency_ms": None,
}


def context(line: str, token: str, start: int | None = None):
    if start is None:
        match = re.search(r"\b" + re.escape(token) + r"\b", line)
        s, e = match.span() if match else (0, 0)
    else:
        s, e = start, start + len(token)
    toks = [(m.group(0), m.start(), m.end()) for m in TOK_RE.finditer(line)]
    idx = None
    for i, (_, a, b) in enumerate(toks):
        if a <= s < b:
            idx = i
            break
    prev = [t for t, _, _ in toks[:idx]] if idx is not None else []
    nxt = [t for t, _, _ in toks[idx + 1:]] if idx is not None else []
    return s, e, prev, nxt


def features(
    line: str, token: str, kind: str, file_ext: str, english, start: int | None = None,
    *, cycle_4: bool = False,
):
    """reproduce the hygiene_personal_names v0001 featurizer."""
    ext = file_ext or "none"
    s, e, prev, nxt = context(line, token, start)
    p1 = prev[-1].lower() if prev else ""
    n1 = nxt[0] if nxt else ""
    n1l = n1.lower()
    after = line[e:e + 2]
    before = line[s - 1] if s > 0 else ""
    possessive = after.startswith("'s") or after.startswith("\u2019s")
    sig = {
        "prev_attrib": float(p1 in ATTRIB_PREV),
        "prev_by_from": float(p1 in {"by", "from", "with"}),
        "prev_at_mention": float(before == "@"),
        "next_possessive": float(possessive),
        "next_human_verb": float(n1l in HUMAN_VERB_NEXT),
        "next_human_noun": float(possessive and n1l in HUMAN_NOUN_NEXT),
        "adj_title_pair_right": float(bool(n1) and bool(TITLE_RE.match(n1))),
        "adj_title_pair_left": float(bool(prev) and bool(TITLE_RE.match(prev[-1]))),
        "in_backticks": float(before == chr(96) or line[e:e + 1] == chr(96)),
        "code_syntax": float(before in "_." or (line[e:e + 1] == "." and line[e + 1:e + 2].isalpha())),
        "call_syntax": float(line[e:e + 1] == "("),
        "hyphen_joined": float(before == "-" or line[e:e + 1] == "-"),
        "tok_in_english": float(token.casefold() in english),
        "tok_len": float(len(token)) / 10.0,
        "kind_diff": float(kind == "diff_line"),
        "kind_commit": float(kind == "commit_msg"),
        "kind_pr": float(kind == "pr_body"),
        "kind_doc": float(kind == "doc_line"),
        "kind_comment": float(kind == "code_comment"),
        "prev_det_or_adj": float(p1 in {"the", "a", "an", "this", "that", "each", "every", "its", "their"}),
        "starts_clause": float(len(prev) == 0 or prev[-1] in {".", "!", "?", ":", ";"}),
        "ends_clause": float(len(nxt) == 0 or n1 in {".", "!", "?", ",", ";", ":"}),
        "next_tech_noun": float(n1l in TECH_NEXT),
    }
    text = (
        f"[KIND={kind}] [EXT={ext.lstrip('.') or 'none'}] [PREV] "
        + " ".join(prev[-6:]) + " [TOK] " + token + " [/TOK] [NEXT] "
        + " ".join(nxt[:6])
    )
    if cycle_4:
        tick = chr(96)
        after = line[e:e + 1]
        p2 = prev[-2].lower() if len(prev) > 1 else ""
        quotes = {'"', "'", tick}
        sig.update({
            "quoted_token": float(
                (before in quotes and after in quotes)
                or line[max(0, s - 2):s].endswith(tick + tick)
                or line[e:e + 2] == tick + tick
            ),
            "markdown_heading": float(line.lstrip().startswith("#")),
            "html_markup": float("<" in line and ">" in line),
            "next_tech_role": float(n1l in TECH_ROLE_NEXT),
            "prev_loop_in": float(p2 == "loop" and p1 == "in"),
        })
    return text, sig


def normalize_cycle_id(value) -> str:
    """normalize a numeric cycle or a short cycle identifier."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return f"cycle_{value}" if 0 <= value <= 999999 else ""
    if isinstance(value, str):
        value = value.strip()
        if re.fullmatch(r"[0-9]{1,6}", value):
            return f"cycle_{int(value)}"
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", value):
            return value
    return ""


def _cycle_signals(cycle: str):
    match = re.fullmatch(r"cycle_([0-9]{1,6})(?:_[A-Za-z0-9_.-]+)?", cycle)
    if match:
        number = int(match.group(1))
        if number in (1, 2, 3):
            return SIGNAL_KEYS
        if number in (4, 5):
            return ALL_SIGNAL_KEYS
    return None


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-min(z, 60.0)))
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


@lru_cache(maxsize=8192)
def _hash(feature: str) -> int:
    return int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "little")


class ShadowModel:
    """linear logistic head over hashed word and character features."""

    def __init__(self, path: str, cycle_id: str | None = None):
        directory = Path(path)
        if directory.is_file() and directory.name == "manifest.json":
            directory = directory.parent
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("classifier") != "hygiene_personal_names":
            raise ValueError("unsupported shadow classifier")
        data = {}
        for name in ("head.json", "calibrator.json", "profiles.json"):
            raw = (directory / name).read_bytes()
            expected = manifest["files"][name]
            if hashlib.sha256(raw).hexdigest() != expected:
                # a checkout may convert LF line endings to CRLF.
                normalized = raw.replace(b"\r\n", b"\n")
                if hashlib.sha256(normalized).hexdigest() != expected:
                    raise ValueError("shadow artifact checksum mismatch")
            data[name] = json.loads(raw)
        head = data["head.json"]
        if head["type"] != "linear_logistic" or head["labels"] != ["personal_name"]:
            raise ValueError("unsupported shadow head")
        self.dims = int(head["dims"])
        self.weights = [float(w) for w in head["weights"]["personal_name"]]
        self.bias = float(head["biases"]["personal_name"])
        if self.dims <= 0 or len(self.weights) != self.dims:
            raise ValueError("invalid shadow head dimensions")
        calibration = data["calibrator.json"]
        if calibration.get("method") != "platt":
            raise ValueError("unsupported shadow calibration")
        self.slope = float(calibration["slope"])
        self.intercept = float(calibration["intercept"])
        profile = data["profiles.json"]["precision"]
        band = profile.get("class_bands", {}).get("personal_name") or profile["default_band"]
        self.low = float(band["low"])
        self.high = float(band["high"])
        self.gray_fallback = profile.get("gray_fallback", "undecided")
        tail = profile.get("tail_block_max_score")
        self.tail = None if tail is None else float(tail)
        self.version = str(manifest["version"])
        metadata = []
        for item in (manifest, head):
            metadata.append(item)
            for key in ("metadata", "features"):
                if isinstance(item.get(key), dict):
                    metadata.append(item[key])
        declared = None
        for item in metadata:
            keys = item.get("signal_keys")
            if isinstance(keys, list) and keys and all(isinstance(key, str) for key in keys):
                if any(key not in ALL_SIGNAL_KEYS for key in keys):
                    raise ValueError("unsupported shadow model signals")
                declared = tuple(keys)
                break
        bundle_cycle = ""
        for item in metadata:
            bundle_cycle = normalize_cycle_id(item.get("cycle_id")) or normalize_cycle_id(item.get("cycle"))
            if bundle_cycle:
                break
        override = normalize_cycle_id(cycle_id)
        inferred = ""
        if declared is not None:
            if set(declared) == set(ALL_SIGNAL_KEYS):
                inferred = "cycle_4"
            elif set(declared) == set(SIGNAL_KEYS):
                inferred = "cycle_1"
        self.cycle_id = override or bundle_cycle or inferred
        self.signal_keys = (
            declared
            or _cycle_signals(bundle_cycle)
            or _cycle_signals(override)
            or SIGNAL_KEYS
        )
        values = self.weights + [self.bias, self.slope, self.intercept, self.low, self.high]
        if not all(math.isfinite(v) for v in values):
            raise ValueError("invalid shadow model numbers")

    def score(self, text: str, signals: dict) -> tuple[float, str]:
        adapted = "\n".join([text] + [f"sig.{key}={signals[key]}" for key in self.signal_keys if key in signals])
        vec: dict[int, float] = {}

        def add(feature: str) -> None:
            raw = _hash(feature)
            idx = raw % self.dims
            vec[idx] = vec.get(idx, 0.0) + (1.0 if ((raw >> 63) & 1) == 0 else -1.0)

        for word in re.findall(r"[a-zA-Z0-9_]+", adapted.lower()):
            add(f"w:{word}")
            for i in range(len(word) - 2):
                add(f"c:{word[i:i + 3]}")
        ordered = sorted(vec.items())
        norm = math.sqrt(sum(v * v for _, v in ordered))
        if norm > 0.0:
            inv = 1.0 / norm
        else:
            inv = 1.0
        logit = self.bias + sum(self.weights[i] * (v * inv if norm > 0.0 else v) for i, v in ordered)
        raw_prob = _sigmoid(max(-60.0, min(60.0, logit)))
        clamped = min(max(raw_prob, 1e-6), 1.0 - 1e-6)
        prob = _sigmoid(self.slope * math.log(clamped / (1.0 - clamped)) + self.intercept)
        if not math.isfinite(prob):
            raise ValueError("invalid shadow probability")
        if self.tail is not None and prob <= self.tail:
            decision = "reject"
        elif prob > self.high:
            decision = "accept"
        elif prob < self.low:
            decision = "reject"
        else:
            decision = self.gray_fallback if self.gray_fallback in ("accept", "reject") else "gray"
        return prob, decision


_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_IDENT = re.compile(r"[\w.-]+")
_SECRET_NAME = re.compile(
    r"(?i)password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|credential|authorization"
)
_ASSIGN_VALUE = re.compile(r"""["']?\s*[:=]\s*(?:"[^"]*"|'[^']*'|[^\s,;]+)""")
_AUTH = re.compile(r"(?i)\b(?:bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_LONG = re.compile(r"[A-Za-z0-9_+/=-]{20,}")
_URL = re.compile(r'(?i)(?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^\s<>"\x27\x60]+')
_WINDOWS = re.compile(r"(?:[A-Za-z]:[\\/]|\\\\)[^\s<>\"'\x60]*")
_PATH_CHAR = r"(?:[^\s<>\"'\x60()\[\]{}=,;]|<[^<>\s]{1,40}>)"
_PATH = re.compile(_PATH_CHAR + r"+")
_PLACEHOLDER = re.compile(r"<(?:email|secret|path|ip)>")


def redact(h, line: str):
    """Return a redacted line and a mapping from original character offsets.

    The mapping is -1 for characters that were replaced.
    """
    spans: list[tuple[int, int, int, str]] = []

    def add(rx, label: str, priority: int, predicate=None):
        for m in rx.finditer(line):
            if m.end() > m.start() and (predicate is None or predicate(m.group(0))):
                spans.append((m.start(), m.end(), priority, label))

    add(_EMAIL, "<email>", 0)
    for name in (
        "_PEM_BEGIN_RE", "_AWS_ID_RE", "_GITHUB_PAT_RE", "_PYPI_RE",
        "_SLACK_RE", "_SK_RE", "_ASSIGN_RE",
    ):
        add(getattr(h, name), "<secret>", 1)
    for ident in _IDENT.finditer(line):
        if _SECRET_NAME.search(ident.group(0)):
            value = _ASSIGN_VALUE.match(line, ident.end())
            if value:
                spans.append((ident.start(), value.end(), 1, "<secret>"))
    add(_AUTH, "<secret>", 1)
    add(_JWT, "<secret>", 1)
    add(_LONG, "<secret>", 1, h._high_entropy)

    def valid_ip(value: str) -> bool:
        try:
            ipaddress.ip_address(value)
            return True
        except ValueError:
            return False

    add(h._IPV4_RE, "<ip>", 2, valid_ip)
    add(h._IPV6_RE, "<ip>", 2, valid_ip)
    add(re.compile(h._HOME_PATH_RE.pattern + r"[^\s<>\"'\x60]*"), "<path>", 3)
    add(_URL, "<path>", 3)
    add(_WINDOWS, "<path>", 3)
    add(_PATH, "<path>", 3, lambda value: ("/" in value or "\\" in value) and value not in {"/", "//"})

    spans.sort(key=lambda item: (item[0], -item[1]))
    merged: list[list] = []
    for start, end, priority, label in spans:
        if merged and start < merged[-1][1]:
            last = merged[-1]
            last[1] = max(last[1], end)
            if priority < last[2]:
                last[2], last[3] = priority, label
        else:
            merged.append([start, end, priority, label])

    out: list[str] = []
    mapping = [-1] * (len(line) + 1)
    size = 0
    pos = 0

    def copy(end: int) -> None:
        nonlocal size, pos
        while pos < end:
            mapping[pos] = size
            ch = line[pos]
            out.append(" " if ord(ch) < 32 or ord(ch) == 127 else ch)
            size += 1
            pos += 1

    for start, end, _, label in merged:
        copy(start)
        out.append(label)
        size += len(label)
        pos = end
    copy(len(line))
    mapping[len(line)] = size
    return "".join(out), mapping


def window(line: str, start: int, end: int) -> str:
    if len(line) <= LIMIT:
        return line
    left = max(0, (start + end) // 2 - LIMIT // 2)
    right = min(len(line), left + LIMIT)
    left = max(0, right - LIMIT)
    for m in _PLACEHOLDER.finditer(line):
        if m.start() < left < m.end():
            left = m.end()
        if m.start() < right < m.end():
            right = m.start()
    return line[left:right]


def hard_hit(h, text: str, deny: tuple[str, ...], addresses: tuple[str, ...], path: str = "") -> bool:
    if (
        h.text_has_forbidden_address(text, addresses)
        or h.text_has_personal_home_path(text)
        or h.text_has_personal_email(text)
        or h.credential_kinds(text)
    ):
        return True
    folded = text.casefold()
    if any(word and word in folded for word in deny):
        return True
    if path and h.safe_findings([h.Finding(kind="", where=path)], deny)[0].where != path:
        return True
    return False


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


class ShadowLog:
    def __init__(self, h, path: str, model: str | None, cycle_id: str | None = None):
        self.h = h
        self.path = path
        self.model_path = model
        self.cycle_id = normalize_cycle_id(cycle_id) or normalize_cycle_id(os.environ.get("HYGIENE_SHADOW_CYCLE_ID"))
        self.units: list[tuple] = []
        self.deny: tuple[str, ...] = ()
        self.addresses: tuple[str, ...] = ()

    def collect(self, fallback, text, locations, allow, vocab, title, deny, addresses, source):
        if text:
            self.units.append((fallback, text, list(locations), allow, vocab, title, deny, addresses, source))

    def _source(self, fallback: str, location: str, source: str, line: str, offset: int):
        if source == "commit":
            return "commit_msg", "", ""
        if source == "pr":
            return "pr_body", "", ""
        path = ""
        if location and location != fallback:
            value = location
            if source == "range":
                value = re.sub(r"^git commit [0-9a-f]+: ", "", value, count=1)
            m = re.match(r"(.*):(\d+)$", value, re.S)
            if m:
                path = m.group(1)
        ext = PurePosixPath(path.replace("\\", "/")).suffix.lower()
        if ext in DOC_EXT:
            kind = "doc_line"
        elif ext in CODE_EXT and (
            COMMENT_RE.match(line)
            or any(m.start() < offset for m in INLINE_COMMENT_RE.finditer(line))
        ):
            kind = "code_comment"
        else:
            kind = "diff_line"
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
            ext = ""
        return kind, ext, path

    def records(self):
        h = self.h
        model = None
        loaded = False
        english = h.common_allow.ENGLISH
        for fallback, text, locations, allow, vocab, title, deny, addresses, source in self.units:
            deny = tuple(dict.fromkeys(tuple(deny) + tuple(self.deny)))
            addresses = tuple(addresses) + tuple(self.addresses)
            lines = text.split("\n")
            line_starts = [0] + [m.end() for m in re.finditer("\n", text)]
            starts = {
                m.start(1)
                for rx in (h._LINE_START_RE, h._SENTENCE_START_RE)
                for m in rx.finditer(text)
                if m.group(1).casefold() in vocab
            }
            heading = h._heading_token_starts(text)
            if title:
                heading |= {m.start() for m in h._NAME_TOKEN_RE.finditer(lines[0])}

            def location(i: int) -> str:
                return locations[i] if i < len(locations) and locations[i] else fallback

            # A unit is one file's scanned lines, one commit message, or one PR field.
            paths: list[str] = []
            groups: dict[str, list[str]] = {}
            for i, line in enumerate(lines):
                _, _, path = self._source(fallback, location(i), source, line, 0)
                paths.append(path)
                groups.setdefault(path, []).append(line)
            blocked = {
                path
                for path, group in groups.items()
                if hard_hit(h, "\n".join(group), deny, addresses, path)
            }
            cache: dict[tuple[int, str], tuple] = {}
            for match in h._NAME_TOKEN_RE.finditer(text):
                token = match.group(0)
                if match.start() in starts:
                    continue
                if match.start() in heading and token.casefold() in vocab:
                    continue
                i = bisect.bisect_right(line_starts, match.start()) - 1
                if paths[i] in blocked:
                    continue
                try:
                    raw_line = lines[i].rstrip("\r")
                    offset = match.start() - line_starts[i]
                    kind, ext, _ = self._source(fallback, location(i), source, raw_line, offset)
                    # training diffs carry the added-line prefix; the scanner strips it.
                    prefix = "+ " if kind == "diff_line" and source in ("range", "staged") else ""
                    key = (i, prefix)
                    if key not in cache:
                        full = prefix + raw_line
                        redacted, mapping = redact(h, full)
                        cache[key] = (full, redacted, mapping)
                    full, redacted, mapping = cache[key]
                    s = offset + len(prefix)
                    e = s + len(token)
                    if any(mapping[j] < 0 for j in range(s, e)):
                        continue
                    rs, re_end = mapping[s], mapping[s] + len(token)
                    _, _, prev, nxt = context(redacted, token, rs)
                    record = {
                        "schema_version": SCHEMA,
                        "ts_utc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                        "source_kind": kind,
                        "file_ext": ext,
                        "token": token,
                        "prev_tokens": prev[-6:],
                        "next_tokens": nxt[:6],
                        "line_template": window(redacted, rs, re_end),
                        "static_heuristic_flag": token.casefold() not in allow,
                        **NULL_SCORE,
                    }
                    if not loaded:
                        loaded = True
                        if self.model_path:
                            try:
                                model = ShadowModel(self.model_path, self.cycle_id)
                            except Exception:
                                model = None
                    if model is not None:
                        try:
                            began = time.perf_counter()
                            # Use the first occurrence, as the training featurizer did,
                            # unless redaction changed the line or this is a repeat.
                            feature_line = full
                            first = re.search(r"\b" + re.escape(token) + r"\b", full)
                            position = None
                            if full != redacted:
                                feature_line = redacted
                                first = re.search(r"\b" + re.escape(token) + r"\b", redacted)
                                if first is None or first.start() != rs:
                                    position = rs
                            elif first is None or first.start() != s:
                                position = s
                            feature_text, signals = features(
                                feature_line, token, kind, ext, english, position,
                                cycle_4=any(key in CYCLE4_SIGNAL_KEYS for key in model.signal_keys),
                            )
                            prob, decision = model.score(feature_text, signals)
                            score = {
                                "cycle_id": model.cycle_id,
                                "hc_prob": float(prob),
                                "hc_decision": decision,
                                "hc_artifact_version": model.version,
                                "latency_ms": (time.perf_counter() - began) * 1000.0,
                            }
                            record.update(score)
                        except Exception:
                            pass
                    yield record
                except Exception:
                    continue

    def _destination(self, root: Path) -> Path:
        if not self.path or self.path == "-":
            raise ValueError("shadow log must be a local file")
        target = Path(self.path)
        if target.is_symlink():
            raise ValueError("shadow log must not be a symbolic link")
        resolved = target.resolve()
        root = root.resolve()
        if self.model_path:
            model = Path(self.model_path).resolve()
            if model.is_file():
                model = model.parent
            if _inside(resolved, model):
                raise ValueError("shadow log must be outside the model directory")
        # Keep telemetry out of tracked files. Outside the scanned root is preferred;
        # the root's .git directory and ignored files are also local.
        if _inside(resolved, root) and not _inside(resolved, root / ".git"):
            rel = str(resolved.relative_to(root))
            tracked = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", rel],
                cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            ignored = subprocess.run(
                ["git", "check-ignore", "-q", "--", rel],
                cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if tracked.returncode == 0 or ignored.returncode != 0:
                raise ValueError("shadow log must be outside tracked or unignored files")
        if resolved.exists() and resolved.is_file() and resolved.stat().st_size:
            with resolved.open("r", encoding="utf-8") as existing:
                first = json.loads(existing.readline())
                if not isinstance(first, dict) or first.get("schema_version") != SCHEMA:
                    raise ValueError("destination is not a shadow log")
        elif resolved.exists() and not resolved.is_file():
            raise ValueError("shadow log must be a regular file")
        return resolved

    def flush(self, root: Path) -> None:
        target = self._destination(root)
        payload = "".join(json.dumps(row, ensure_ascii=True, allow_nan=False) + "\n" for row in self.records())
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(target, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("shadow log must be a regular file")
            stream = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            os.close(fd)
            raise
        with stream:
            stream.write(payload)
