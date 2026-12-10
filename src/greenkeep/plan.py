"""Plan items: open checkboxes in the tended repo's own PLAN.md that name a tracked Python file.

The claim is prose nobody verified, so it is fixed like a hunted bug (docs/adr/0002): a new
test that fails before the fix and passes after it is the proof. Greenkeep ticks the item
itself once the fix is committed.
"""

from __future__ import annotations

import re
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


def plan_file(root: Path) -> str | None:
    return next((p for p in PLAN_FILES if (root / p).is_file()), None)


def _fingerprint(text: str) -> str:
    return f"plan:{_digest(' '.join(text.split()))}"


def _resolve(name: str, tracked: frozenset[str]) -> str | None:
    """The tracked source file a token names: exactly, else the one that ends with `/name`.
    A test file never counts: a plan fix changes one source file and only adds tests."""
    if not name.endswith(".py"):
        return None
    if name in tracked:
        return None if is_test_path(name) else name
    tails = [p for p in tracked if p.endswith(f"/{name}") and not is_test_path(p)]
    return tails[0] if len(tails) == 1 else None


def _target(text: str, tracked: frozenset[str]) -> tuple[str, int] | None:
    """The first backticked token naming a source file, and its line (0 if none)."""
    for token in TOKEN.findall(text):
        if path := _resolve(LINE_SUFFIX.sub("", token), tracked):
            m = LINE_SUFFIX.search(token)
            return path, int(m.group(1)) if m else 0
    return None


def collect(ws: Workspace) -> list[Finding]:
    """One finding per open item that names a tracked Python source file, in document order."""
    name = plan_file(ws.root)
    if name is None:
        return []
    tracked, found, seen = ws.tracked(), [], set()
    for raw in (ws.root / name).read_text(errors="replace").splitlines():
        m = OPEN_ITEM.match(raw)
        if not m or any(w in m["text"].lower() for w in OWNER_WORDS):
            continue
        target = _target(m["text"], tracked)
        fp = _fingerprint(m["text"])
        if target is None or fp in seen:
            continue
        seen.add(fp)
        path, line = target
        where = f"{path}:{line}" if line else path
        text = " ".join(m["text"].split())
        title = f"{shorten(text, TITLE_MAX, placeholder='…')} ({where})"
        found.append(Finding("plan", "plan", path, line, text, fp, title=title))
    return found


def tick(root: Path, fingerprint: str, day: str) -> str | None:
    """Mark the item with this fingerprint done; the changed file, None if the item is gone.
    Found by its text, not its line: the file may have moved since the baseline."""
    name = plan_file(root)
    if name is None:
        return None
    lines = (root / name).read_text().split("\n")
    for i, raw in enumerate(lines):
        m = OPEN_ITEM.match(raw)
        if m and _fingerprint(m["text"]) == fingerprint:
            lines[i] = f"{m['lead']}[x] ✅ {day} {m['text']}"
            (root / name).write_text("\n".join(lines))
            return name
    return None
