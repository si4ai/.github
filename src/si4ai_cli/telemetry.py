"""Local, fail-open JSONL telemetry for the si4ai CLI."""
from __future__ import annotations

import functools
import json
import os
import socket
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DISABLED = {"off", "0", "false", "none"}
COMMANDS = {
    "ship": (),
    "changelog": (),
    "validate": ("preflight", "post"),
    "ci": ("triage", "check-drift", "canary", "wait", "bump-pin"),
    "pr": ("status",),
}


def telemetry_path() -> Path | None:
    """Resolve the destination, or return None when recording is disabled."""
    value = os.environ.get("AED_TELEMETRY_PATH", "")
    normalized = value.strip().lower()
    if normalized in DISABLED:
        return None
    if normalized:
        for entry in value.split(os.pathsep):
            if entry.strip():
                return Path(os.path.expanduser(entry.strip()))
        return None
    key = "LOCALAPPDATA" if os.name == "nt" else "XDG_STATE_HOME"
    base = os.environ.get(key) or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "aed" / "telemetry.jsonl"


def normalized_command(argv: list[str]) -> str:
    """Keep only known command names; never record arguments or options."""
    if not argv or argv[0] not in COMMANDS:
        return "si4ai"
    parts = ["si4ai", argv[0]]
    if len(argv) > 1 and argv[1] in COMMANDS[argv[0]]:
        parts.append(argv[1])
    return " ".join(parts)


class _Counter:
    """pass stdout writes through and count encoded bytes."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self.count = 0
        self.captured = True

    def write(self, value: str) -> int:
        result = self._stream.write(value)
        try:
            encoding = getattr(self._stream, "encoding", None) or "utf-8"
            errors = getattr(self._stream, "errors", None) or "strict"
            encoded = value
            if os.name == "nt" and self._stream is sys.__stdout__:
                # default Windows stdout translates each newline to CRLF.
                encoded = value.replace("\n", "\r\n")
            self.count += len(encoded.encode(encoding, errors))
        except Exception:
            self.captured = False
        return result

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _restore(counter: _Counter | None) -> None:
    try:
        if counter is not None and sys.stdout is counter:
            sys.stdout = counter._stream
    except Exception:
        pass


def emit(path: Path, *, version: str, argv: list[str], exit_code: int,
         duration_ms: float, shown_bytes: int = 0, raw_bytes: int | None = None) -> None:
    try:
        event = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "tool": "si4ai",
            "tool_version": version,
            "cmd": normalized_command(argv),
            "exit_code": int(exit_code),
            "duration_ms": round(float(duration_ms), 2),
            "shown_bytes": int(shown_bytes),
            "raw_bytes": int(shown_bytes if raw_bytes is None else raw_bytes),
            "agent": os.environ.get("AED_AGENT") or os.environ.get("MILL_DESK") or "",
            "host": socket.gethostname(),
        }
        data = (json.dumps(event, ensure_ascii=True, separators=(",", ":")) + "\n").encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = (os.O_WRONLY | os.O_APPEND | os.O_CREAT
                 | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
        fd = os.open(str(path), flags, 0o600)
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("telemetry write made no progress")
                view = view[written:]
        finally:
            os.close(fd)
    except Exception:
        pass


def recorded(version: str) -> Callable[[Callable[..., int]], Callable[..., int]]:
    """Append one event per invocation without changing the CLI result."""
    def decorate(fn: Callable[..., int]) -> Callable[..., int]:
        @functools.wraps(fn)
        def wrapper(argv: list[str] | None = None) -> int:
            path = None
            counter = None
            args: list[str] = []
            start = 0.0
            try:
                path = telemetry_path()
                if path is not None:
                    args = list(sys.argv[1:] if argv is None else argv)
                    start = time.perf_counter()
                    if sys.stdout is not None:
                        counter = _Counter(sys.stdout)
                        sys.stdout = counter
            except Exception:
                _restore(counter)
                path = None
            if path is None:
                return fn(argv)

            code = 1
            try:
                result = fn(argv)
                code = int(result) if isinstance(result, int) else 0
                return result
            except SystemExit as exc:
                code = 0 if exc.code is None else (exc.code if isinstance(exc.code, int) else 1)
                raise
            except KeyboardInterrupt:
                code = 130
                raise
            finally:
                _restore(counter)
                try:
                    emit(path, version=version, argv=args, exit_code=code,
                         duration_ms=(time.perf_counter() - start) * 1000,
                         shown_bytes=counter.count if counter is not None and counter.captured else 0)
                except Exception:
                    pass
        return wrapper
    return decorate
