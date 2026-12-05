"""Read tools/common_allow.txt, the shared allow-list data file.

Sections: [anywhere] (Title-case words allowed mid-line), [line_start]
(words that pass only at a line or sentence start, a heading or a title)
and [address] (exact IP-shaped product versions). Standard library only.
A missing file or an unknown section raises: a check with no allow list
must fail, not pass quietly.
"""
from __future__ import annotations

from pathlib import Path

PATH = Path(__file__).resolve().parent / "common_allow.txt"
SECTIONS = ("anywhere", "line_start", "address")


def load(path: Path = PATH) -> dict[str, frozenset[str]]:
    """Every section of path as a frozenset; words are casefolded."""
    found: dict[str, set[str]] = {name: set() for name in SECTIONS}
    current = ""
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip()
            if current not in found:
                raise ValueError(f"{path.name}:{n}: unknown section [{current}]")
            continue
        if not current:
            raise ValueError(f"{path.name}:{n}: entry before any section")
        found[current].add(line if current == "address" else line.casefold())
    return {name: frozenset(words) for name, words in found.items()}


COMMON = load()
ANYWHERE = COMMON["anywhere"]
LINE_START = COMMON["line_start"]
ADDRESS = COMMON["address"]
