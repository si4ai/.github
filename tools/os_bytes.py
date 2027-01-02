"""OS byte and Windows portability checks for tools/check_hygiene.py.

Imported by check_hygiene, so every caller of the shared hygiene step
inherits these checks without a workflow change. Standard library only.

Blocking checks (reported as ordinary hygiene findings, so --strict
fails on them):
- carriage-return line endings: a CRLF pair or a bare CR in a tracked
  text blob. Skipped for binary blobs (NUL byte in the first 8 KiB),
  for Windows scripts (.bat, .cmd, .ps1, .psm1, .psd1), for paths in
  the caller's ci/hygiene.toml os_bytes_allow list, and for blobs that
  carry the marker "hygiene: allow-crlf" (intentional CRLF fixtures).
- shlex.split(...) without posix=: on Windows the default posix=True
  treats a backslash as an escape, so a Windows path loses its
  separators. Pass posix= explicitly (posix=False keeps backslashes).
  Checked in source and test files alike; paths in os_bytes_allow are skipped.

In a range scan, a historical portability finding is cleared when the final
head no longer has that kind of finding at the same path (or the file is
deleted). This permits forward fixes without rewriting history. Other
hygiene findings in history are unchanged.

Byte-order marks are already reported by check_hygiene itself.

Not blocking: text open()/read_text()/write_text() without encoding=.
scan_python_advisory counts those for review; check_hygiene does not
report them, because the current trees hold hundreds of such calls.
"""
from __future__ import annotations

import ast
from pathlib import PurePosixPath

CRLF_KIND = "carriage-return line ending (CRLF)"
BARE_CR_KIND = "carriage-return line ending (bare CR)"
SHLEX_KIND = "shlex.split without posix="
CRLF_MARKER = b"hygiene: allow-crlf"
WINDOWS_SCRIPT_SUFFIXES = frozenset({".bat", ".cmd", ".ps1", ".psm1", ".psd1"})


def _norm(path: str) -> str:
    return path.replace("\\", "/").lstrip("./")


def path_allowed(path: str, allow: tuple[str, ...]) -> bool:
    """True when path equals an allow entry or sits under an entry prefix."""
    norm = _norm(path)
    for raw in allow:
        prefix = _norm(raw).rstrip("/")
        if prefix and (norm == prefix or norm.startswith(prefix + "/")):
            return True
    return False


def is_binary(data: bytes) -> bool:
    return b"\0" in data[:8192]


def is_windows_script(path: str) -> bool:
    return PurePosixPath(_norm(path)).suffix.lower() in WINDOWS_SCRIPT_SUFFIXES


def is_test_path(path: str) -> bool:
    parts = _norm(path).split("/")
    base = parts[-1]
    return (
        "tests" in parts[:-1]
        or "test" in parts[:-1]
        or base.startswith("test_")
        or base.endswith("_test.py")
        or base == "conftest.py"
    )


def _line_of(data: bytes, index: int) -> int:
    return data.count(b"\n", 0, index) + 1


def line_ending_findings(path: str, data: bytes, allow: tuple[str, ...] = ()) -> list[tuple[str, int]]:
    """(kind, line) for the first CRLF and the first bare CR in a text blob."""
    if not data or is_binary(data) or b"\r" not in data:
        return []
    if is_windows_script(path) or path_allowed(path, allow) or CRLF_MARKER in data:
        return []
    out: list[tuple[str, int]] = []
    crlf = data.find(b"\r\n")
    if crlf >= 0:
        out.append((CRLF_KIND, _line_of(data, crlf)))
    bare = -1
    start = 0
    while True:
        pos = data.find(b"\r", start)
        if pos < 0:
            break
        if pos + 1 >= len(data) or data[pos + 1] != 0x0A:
            bare = pos
            break
        start = pos + 2
    if bare >= 0:
        out.append((BARE_CR_KIND, _line_of(data, bare)))
    return out


def _shlex_names(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Module aliases for shlex, and names bound by 'from shlex import split'."""
    modules: set[str] = set()
    funcs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "shlex":
                    modules.add(alias.asname or "shlex")
        elif isinstance(node, ast.ImportFrom) and node.module == "shlex" and node.level == 0:
            for alias in node.names:
                if alias.name == "split":
                    funcs.add(alias.asname or "split")
    return modules, funcs


def _posix_passed(call: ast.Call) -> bool:
    if len(call.args) >= 3:
        return True
    return any(k.arg == "posix" or k.arg is None for k in call.keywords)


def shlex_findings(path: str, data: bytes, allow: tuple[str, ...] = ()) -> list[tuple[str, int]]:
    """(kind, line) for shlex.split calls without posix= in a Python blob."""
    if not _norm(path).endswith(".py") or path_allowed(path, allow):
        return []
    if is_binary(data):
        return []
    try:
        tree = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return []
    modules, funcs = _shlex_names(tree)
    if not modules and not funcs:
        return []
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        hit = (
            isinstance(func, ast.Attribute)
            and func.attr == "split"
            and isinstance(func.value, ast.Name)
            and func.value.id in modules
        ) or (isinstance(func, ast.Name) and func.id in funcs)
        if hit and not _posix_passed(node):
            out.append((SHLEX_KIND, node.lineno))
    return sorted(out, key=lambda item: item[1])


def blob_findings(path: str, data: bytes, allow: tuple[str, ...] = ()) -> list[tuple[str, int]]:
    """All blocking OS byte findings for one blob."""
    return line_ending_findings(path, data, allow) + shlex_findings(path, data, allow)


def _mode_is_binary(call: ast.Call, index: int) -> bool:
    mode: object = None
    if len(call.args) > index:
        arg = call.args[index]
        mode = arg.value if isinstance(arg, ast.Constant) else "?"
    else:
        for k in call.keywords:
            if k.arg == "mode":
                mode = k.value.value if isinstance(k.value, ast.Constant) else "?"
    return isinstance(mode, str) and "b" in mode


def scan_python_advisory(path: str, data: bytes) -> list[tuple[str, int]]:
    """Review only: text open()/read_text()/write_text() without encoding=.

    Counts builtin open() and io.open() in text mode, and read_text() or
    write_text() calls, that pass no encoding=. Method calls such as
    os.open, ZipFile.open or opener.open are not file text opens.
    """
    try:
        tree = ast.parse(data.decode("utf-8-sig"))
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return []
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        has_encoding = any(k.arg == "encoding" for k in node.keywords)
        if has_encoding:
            continue
        if isinstance(func, ast.Name) and func.id == "open":
            if not _mode_is_binary(node, 1):
                out.append(("open without encoding", node.lineno))
        elif isinstance(func, ast.Attribute) and func.attr == "open" and isinstance(func.value, ast.Name) and func.value.id == "io":
            if not _mode_is_binary(node, 1):
                out.append(("open without encoding", node.lineno))
        elif isinstance(func, ast.Attribute) and func.attr in ("read_text", "write_text"):
            out.append((f"{func.attr} without encoding", node.lineno))
    return sorted(out, key=lambda item: item[1])
