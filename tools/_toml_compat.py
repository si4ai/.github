"""pure-stdlib TOML compatibility shim for bare Python 3.10 runners.

Uses stdlib tomllib on Python 3.11+, tomli when installed on Python 3.10, and
falls back to a minimal pure-stdlib parser covering the TOML subset used by
si4ai CI config files (ci/gate.toml, ci/test-select.toml, pyproject.toml).
"""
from __future__ import annotations

import ast
import re
from typing import Any

try:
    import tomllib as _impl
    TOMLDecodeError = _impl.TOMLDecodeError
    loads = _impl.loads
    load = _impl.load
except ModuleNotFoundError:  # pragma: no cover - Python 3.10
    try:
        import tomli as _impl  # type: ignore[no-redef]
        TOMLDecodeError = _impl.TOMLDecodeError
        loads = _impl.loads
        load = _impl.load
    except ModuleNotFoundError:  # pragma: no cover - bare Python 3.10 runner
        class TOMLDecodeError(ValueError):  # type: ignore[no-redef]
            """raised when minimal TOML parsing fails."""

        def loads(text: str) -> dict[str, Any]:  # type: ignore[misc]
            return _fallback_loads(text)

        def load(fp: Any) -> dict[str, Any]:  # type: ignore[misc]
            data = fp.read()
            return _fallback_loads(data.decode("utf-8") if isinstance(data, bytes) else data)


_KEY_RE = re.compile(r"""^([A-Za-z0-9_.-]+|"[^"]+"|'[^']+')\s*=\s*(.*)$""")


def _strip_comment(line: str) -> str:
    in_s = False
    in_d = False
    esc = False
    for i, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and in_d:
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif ch == "#" and not in_s and not in_d:
            return line[:i]
    return line


def _split_top(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_s = False
    in_d = False
    esc = False
    for ch in text:
        if esc:
            buf.append(ch)
            esc = False
            continue
        if ch == "\\" and in_d:
            buf.append(ch)
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
            buf.append(ch)
        elif ch == '"' and not in_s:
            in_d = not in_d
            buf.append(ch)
        elif not in_s and not in_d and ch in "[{":
            depth += 1
            buf.append(ch)
        elif not in_s and not in_d and ch in "]}":
            depth -= 1
            buf.append(ch)
        elif not in_s and not in_d and depth == 0 and ch == sep:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_key(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_value(raw: str) -> Any:
    s = raw.strip()
    if not s:
        raise ValueError("empty TOML value")
    if s == "true":
        return True
    if s == "false":
        return False
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        return [_parse_value(item) for item in _split_top(inner, ",")] if inner else []
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        out: dict[str, Any] = {}
        if inner:
            for pair in _split_top(inner, ","):
                m = _KEY_RE.match(pair)
                if not m:
                    raise ValueError(f"invalid inline table entry: {pair!r}")
                out[_parse_key(m.group(1))] = _parse_value(m.group(2))
        return out
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        if s.startswith("'"):
            return s[1:-1]
        return ast.literal_eval(s)
    if re.fullmatch(r"[+-]?[0-9_]+", s):
        return int(s.replace("_", ""))
    if re.fullmatch(r"[+-]?[0-9_]+\.[0-9_]+", s):
        return float(s.replace("_", ""))
    return s


def _bracket_balance(text: str) -> int:
    bal = 0
    in_s = False
    in_d = False
    esc = False
    for ch in text:
        if esc:
            esc = False
            continue
        if ch == "\\" and in_d:
            esc = True
            continue
        if ch == "'" and not in_d:
            in_s = not in_s
        elif ch == '"' and not in_s:
            in_d = not in_d
        elif not in_s and not in_d:
            if ch in "[{":
                bal += 1
            elif ch in "]}":
                bal -= 1
    return bal


def _fallback_loads(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    cur: dict[str, Any] = root
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = _strip_comment(lines[i]).strip()
        i += 1
        if not line:
            continue
        if line.startswith("[[") and line.endswith("]]"):
            parts = [_parse_key(p) for p in line[2:-2].split(".")]
            target = root
            for p in parts[:-1]:
                target = target.setdefault(p, {})
            arr = target.setdefault(parts[-1], [])
            if not isinstance(arr, list):
                raise ValueError(f"expected list for {line}")
            cur = {}
            arr.append(cur)
            continue
        if line.startswith("[") and line.endswith("]"):
            parts = [_parse_key(p) for p in line[1:-1].split(".")]
            target = root
            for p in parts:
                nxt = target.setdefault(p, {})
                if isinstance(nxt, list):
                    nxt = nxt[-1]
                target = nxt
            cur = target
            continue
        m = _KEY_RE.match(line)
        if not m:
            continue
        raw_key, val_str = m.group(1), m.group(2).strip()
        while _bracket_balance(val_str) > 0 and i < len(lines):
            val_str += " " + _strip_comment(lines[i]).strip()
            i += 1
        parts = [_parse_key(p) for p in raw_key.split(".")] if not (raw_key.startswith('"') or raw_key.startswith("'")) else [_parse_key(raw_key)]
        target = cur
        for p in parts[:-1]:
            target = target.setdefault(p, {})
        target[parts[-1]] = _parse_value(val_str)
    return root
