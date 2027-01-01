"""Read tools/common_allow.txt, the shared allow-list data file.

Sections: [anywhere] (Title-case words allowed mid-line), [line_start]
(words that pass only at a line or sentence start, a heading or a title)
and [address] (exact IP-shaped product versions). Standard library only.
[anywhere] entries marked # check_hygiene also apply to check_hygiene.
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


def load_technical(path: Path = PATH) -> frozenset[str]:
    out: set[str] = set()
    current = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        entry, _, comment = raw.partition("#")
        entry = entry.strip()
        if entry.startswith("[") and entry.endswith("]"):
            current = entry[1:-1].strip()
        elif entry and current == "anywhere" and (
            comment.strip() == "check_hygiene" or comment.strip().startswith("check_hygiene:")
        ):
            out.add(entry.casefold())
    return frozenset(out)


TECHNICAL = load_technical()
LINE_START = COMMON["line_start"]
ADDRESS = COMMON["address"]

ENGLISH_PATH = Path(__file__).resolve().parent / "english_words.txt"


def load_english(path: Path = ENGLISH_PATH) -> frozenset[str]:
    """Ordinary English words from english_words.txt (lower case, ASCII).

    Added to the ordinary-word set (vocab) of the name-token checks, never
    to the mid-line allow list. A missing file adds nothing, which is
    stricter, never looser.
    """
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeDecodeError):
        return frozenset()
    return frozenset(
        w for w in (ln.split("#", 1)[0].strip().casefold() for ln in lines) if w
    )


ENGLISH = load_english()
