"""Bug hunt: the Hunter suspects bugs in one module, the Skeptic keeps what it cannot refute.

What survives is a finding like any other; the gate's red-then-green test is the referee
(docs/adr/0002). One module per repo per run; an unchanged module is left alone after two empty hunts.
"""

from __future__ import annotations

import hashlib
import logging
from textwrap import shorten

from claude_cli import ClaudeCliError

from . import llm
from .core import Job
from .findings import UNTESTED_MIN_STATEMENTS, UNTESTED_PERCENT, Finding, _digest, is_vendored
from .gate import is_test_path, line_is_covered, uncovered_lines

log = logging.getLogger("greenkeep")

TITLE_MAX = 60
# the Hunter finds a real bug in about half its looks at one module: one empty look is not
# enough to leave an unchanged module alone
EMPTY_HUNTS = 2


def _sha(job: Job, path: str) -> str:
    return hashlib.sha1((job.ws.root / path).read_bytes()).hexdigest()


def _mark(job: Job, path: str) -> str:
    return f"hunt:{job.ws.name}:{path}"


def _empty_hunts(job: Job, path: str) -> int:
    """Empty hunts in a row on the module as it is now (a mark from before the count: done)."""
    sha, _, count = job.state.mark(_mark(job, path)).partition(" ")
    if sha != _sha(job, path):
        return 0
    return int(count) if count else EMPTY_HUNTS


def pick(job: Job) -> str | None:
    """The biggest covered module not yet left alone as it is now: its tests can show a bug,
    and the gate's coverage rule holds for a fix in it."""
    files = job.base.tests.cov.get("files", {})
    fit = [
        (data["summary"]["num_statements"], path)
        for path, data in files.items()
        if not is_test_path(path)
        and (job.ws.root / path).is_file()
        and not is_vendored(job.ws.root, path)
        and data["summary"]["num_statements"] >= UNTESTED_MIN_STATEMENTS
        and data["summary"]["percent_covered"] >= UNTESTED_PERCENT
        and _empty_hunts(job, path) < EMPTY_HUNTS
    ]
    return max(fit)[1] if fit else None


def _finding(job: Job, path: str, c: llm.Claim) -> Finding | None:
    """None for a claim on a line the module does not have, or one no test ran: the gate
    would reject every fix there. A `def` line runs at import, so a claim on it needs the
    function's body run too (`line + 1` reaches the body's first statement)."""
    text = job.ws.read_line(path, c.line)
    cov = job.base.tests.cov
    # ponytail: a one-line `def f(): ...` checks the next statement instead of its body
    is_def = text.lstrip().startswith(("def ", "async def "))
    if (
        not text.strip()
        or not line_is_covered(cov, path, c.line)
        or (is_def and not line_is_covered(cov, path, c.line + 1))
    ):
        return None
    title = shorten(c.title, TITLE_MAX, placeholder="…")
    # the line number too: two claims on identical lines (`return None`) are two bugs
    fp = f"bug:{path}:{c.line}:{_digest(text.strip())}"
    return Finding("bug", "hunt", path, c.line, c.why, fp, title=f"{title} ({path}:{c.line})")


def hunt(job: Job) -> list[Finding]:
    """Workable bug findings in one module. An empty hunt counts toward leaving the module
    alone; a bug still open (timed out) is found again next run and gets its next attempt."""
    path = pick(job)
    if path is None:
        return []
    log.info("%s: hunting bugs in %s", job.ws.name, path)
    kept = _surviving_claims(job, path)
    if kept is None:
        return []  # a failed hunt leaves the module unmarked: it is retried next run
    found = [
        f
        for f in (_finding(job, path, c) for c in kept)
        if f and job.state.is_workable(job.ws.name, f.fingerprint)
    ]
    if not found:
        record_empty_hunt(job, path)
    return found


def record_empty_hunt(job: Job, path: str) -> None:
    job.state.set_mark(_mark(job, path), f"{_sha(job, path)} {_empty_hunts(job, path) + 1}")


def _surviving_claims(job: Job, path: str) -> list[llm.Claim] | None:
    """The Hunter's claims the Skeptic kept; None when either call failed or its reply was
    unreadable."""
    try:
        total = len((job.ws.root / path).read_text(errors="replace").splitlines())
        uncovered = uncovered_lines(job.base.tests.cov, path, total)
        claims = llm.hunt(path, job.opts.model, job.ws.root, uncovered)
        kept = llm.doubt(path, claims, job.opts.review_model, job.ws.root) if claims else claims
    except (ClaudeCliError, TimeoutError) as exc:
        if llm.unavailable(exc):
            raise
        log.warning("%s: bug hunt failed: %s", job.ws.name, exc)
        return None
    if claims is None or kept is None:
        log.warning("%s: bug hunt reply unreadable", job.ws.name)
        return None
    log.info("  %d suspected, %d kept by the skeptic", len(claims), len(kept))
    return kept
