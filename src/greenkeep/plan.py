"""Plan items: open bug checkboxes in the tended repo's own PLAN.md that name a tracked
Python source file.

The claim is prose nobody verified, so it is fixed like a hunted bug (docs/adr/0002): a new
test that fails before the fix and passes after it is the proof. Only items under a bugs
heading qualify: a test that fails before cannot judge an idea or a feature. Greenkeep ticks
the item itself once the fix is committed.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from textwrap import shorten

from .findings import Finding, _digest
from .gate import is_test_path
from .hunt import TITLE_MAX
from .workspace import Workspace

PLAN_FILES = ("PLAN.md", "docs/PLAN.md")
# ponytail: only `- [ ]` checkbox lines are parsed; tables and numbered lists are not.
# Add them when a tended repo keeps its open items there
OPEN_ITEM = re.compile(r"^(?P<lead>\s*-\s+)\[ \]\s+(?P<text>.*)$")
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
BUG_HEADING = ("bug", "баг")
FENCE = re.compile(r"^\s*(```|~~~)")
ISSUE_NUMBER = re.compile(r"#\d+")
TOKEN = re.compile(r"`([^`]+)`")
LINE_SUFFIX = re.compile(r":~?(\d+)(?:[-,]~?\d+)*$")
# what the owner settles, not a bug a test can show
OWNER_WORDS = (
    "владел",
    "вопрос",
    "не подтвержд",
    "owner",
    "question",
    "unconfirmed",
    "not confirmed",
)
HALF_DONE = "✅"


def plan_file(root: Path) -> str | None:
    return next((p for p in PLAN_FILES if (root / p).is_file()), None)


def _fingerprint(text: str) -> str:
    return f"plan:{_digest(' '.join(text.split()))}"


def _resolve(name: str, tracked: frozenset[str]) -> str | None:
    """The tracked source file a token names: exactly, else the one file that ends with
    `/name`. A test file never counts: a plan fix changes one source file and only adds
    tests. Uniqueness is judged over all files, so a test twin makes the token ambiguous."""
    if not name.endswith(".py"):
        return None
    tails = [name] if name in tracked else [p for p in tracked if p.endswith(f"/{name}")]
    return tails[0] if len(tails) == 1 and not is_test_path(tails[0]) else None


def _targets(text: str, tracked: frozenset[str]) -> list[tuple[str, int]]:
    """The source files the backticked tokens name, each with its line (0 if none)."""
    found = []
    for token in TOKEN.findall(text):
        if path := _resolve(LINE_SUFFIX.sub("", token), tracked):
            m = LINE_SUFFIX.search(token)
            found.append((path, int(m.group(1)) if m else 0))
    return found


def _open_items(lines: list[bytes]) -> Iterator[tuple[int, re.Match[str]]]:
    """The open `- [ ]` items under a bugs heading, outside code fences, with their index.
    A line is decoded only to be matched; a stray byte must not break the file."""
    bugs_level, fence = 0, ""  # 0: not inside a bugs section
    for i, raw in enumerate(lines):
        line = raw.decode(errors="replace").rstrip("\r")
        if f := FENCE.match(line):
            fence = "" if fence == f[1] else fence or f[1]
        elif fence:
            continue
        elif h := HEADING.match(line):
            level = len(h[1])
            if bugs_level and level <= bugs_level:
                bugs_level = 0
            if not bugs_level and any(w in h[2].lower() for w in BUG_HEADING):
                bugs_level = level
        elif bugs_level and (m := OPEN_ITEM.match(line)):
            yield i, m


def _one_bug(text: str, targets: list[tuple[str, int]]) -> bool:
    """One tick means one fixed bug: not half done, one file, one issue number."""
    return (
        HALF_DONE not in text
        and len({path for path, _ in targets}) == 1
        and len(set(ISSUE_NUMBER.findall(text))) <= 1
        and not any(w in text.lower() for w in OWNER_WORDS)
    )


def collect(ws: Workspace) -> list[Finding]:
    """One finding per open bug item that names a tracked Python source file, in document
    order."""
    name = plan_file(ws.root)
    if name is None:
        return []
    tracked, found, seen = ws.tracked(), [], set()
    for _, m in _open_items((ws.root / name).read_bytes().split(b"\n")):
        targets = _targets(m["text"], tracked)
        fp = _fingerprint(m["text"])
        if not _one_bug(m["text"], targets) or fp in seen:
            continue
        seen.add(fp)
        path, line = targets[0]
        where = f"{path}:{line}" if line else path
        text = " ".join(m["text"].split())
        title = f"{shorten(text, TITLE_MAX, placeholder='…')} ({where})"
        found.append(Finding("plan", "plan", path, line, text, fp, title=title))
    return found


def tick(root: Path, fingerprint: str, day: str) -> str | None:
    """Mark the item with this fingerprint done; the changed file, None if the item is gone.
    Found by its text, not its line: the file may have moved since the baseline. Every other
    byte of the file stays as it was (line endings, stray bytes)."""
    name = plan_file(root)
    if name is None:
        return None
    lines = (root / name).read_bytes().split(b"\n")
    for i, m in _open_items(lines):
        if _fingerprint(m["text"]) == fingerprint:
            cr = b"\r" if lines[i].endswith(b"\r") else b""
            lines[i] = f"{m['lead']}[x] ✅ {day} {m['text']}".encode() + cr
            (root / name).write_bytes(b"\n".join(lines))
            return name
    return None
