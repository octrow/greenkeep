"""The patcher, reviewer and bug hunt roles: fixed prompts, one finding per call, on Claude Code.

Both run inside the clone with read-only tools. The patcher reads what the module it tests
leans on (without that it wrote tool calls as text and no code); the reviewer judges the
change against the repo itself (existing tests, style, fixtures), not the diff alone. Predictability comes from the
pinned models and prompts.
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from claude_cli import ClaudeCliError, NotLoggedInError, UsageLimitError, run_claude
from claude_cli.parsing import extract_json_or_none

from .events import add_call
from .findings import Finding

LLM_TIMEOUT = 600  # claude -p on a 20k-char prompt has hit 300s
REVIEW_TIMEOUT = 900
# a hunt is optional work on a clean repo: a slow one is dropped, not waited for
# (effort high and no source in the prompt ran 15 min on one 300-line module)
HUNT_TIMEOUT = 300
# One call's own caps, under its timeout: a role looping on a tool stops by turns, one
# burning tokens by the CLI's list-price count (it counts on a subscription login too).
# First guesses (2026-12-03), wide enough that only a runaway hits them: tune them from
# the `turns` and `cost` every call leaves in the repo's event.
MAX_TURNS = 40
MAX_BUDGET_USD = 3.0
READ_TOOLS = "Read,Grep,Glob"  # neither role may write: greenkeep applies the reply
# none of the owner's Claude Code settings: their hooks, plugins and CLAUDE.md would make a
# role's prompt depend on the machine it runs on (and cost a third more time and tokens)
SETTING_SOURCES = ""

# Claude Code's own words when the API, not the prompt, failed: 5xx, overload, no network.
# Not a 4xx ("prompt is too long"): that one finding would stop every run, so it counts
NO_ANSWER = re.compile(
    r"API Error: (?:5\d\d|Connection|Request timed out)|overloaded_error"
    r"|ECONNRESET|ETIMEDOUT|ENOTFOUND|EAI_AGAIN",
    re.IGNORECASE,
)

# `login_hours` from the config: the weekly hours the Claude Code login pays, as
# ((weekday, hour), (weekday, hour)); outside them OmniRoute's `claude` connection pays, the
# `claude/` prefix pinning it (a bare id goes to a free combo). None: the login always pays.
# ponytail: a module setting the CLI fills once; pass it down if a second caller appears
LOGIN_HOURS: tuple[tuple[int, int], tuple[int, int]] | None = None
VIA_OMNIROUTE = "claude/"


def _now() -> datetime:
    return datetime.now()  # the service's TZ: the owner's clock


def on_login(now: datetime) -> bool:
    if LOGIN_HOURS is None:
        return True
    start, end = LOGIN_HOURS
    return start <= (now.weekday(), now.hour) < end


def unavailable(exc: Exception) -> bool:
    """Claude did not answer (limit, logged out, API down): that says nothing about the
    change, and every later call would fail the same way, so it stops the run uncounted."""
    return (
        isinstance(exc, (UsageLimitError, NotLoggedInError))
        or isinstance(exc, ClaudeCliError)
        and bool(NO_ANSWER.search(str(exc)))
    )


def _claude(
    prompt: str,
    model: str,
    effort: str,
    root: Path,
    timeout: int,
    tools: str = READ_TOOLS,
    allowed: str | None = None,
    max_turns: int = MAX_TURNS,
    max_budget_usd: float = MAX_BUDGET_USD,
):
    """One Claude Code call in the clone, read-only unless `tools` says otherwise; its
    duration, turns and cost go into the repo's event."""
    start, login, ok, spent = time.monotonic(), on_login(_now()), False, {}
    try:
        reply = run_claude(
            prompt,
            model=model if login else VIA_OMNIROUTE + model,
            effort=effort,
            tools=tools,
            allowed_tools=allowed,
            cwd=root,
            backend="cli",
            timeout=timeout,
            setting_sources=SETTING_SOURCES,
            direct=login,
            max_turns=max_turns,
            max_budget_usd=max_budget_usd,
        )
        ok = True
        spent = {**getattr(reply, "raw", {}), "total_cost_usd": getattr(reply, "cost_usd", None)}
        return reply
    except ClaudeCliError as exc:
        # a call stopped by its cap still prints what it spent: what the caps are tuned from
        envelope = extract_json_or_none(exc.stdout)
        spent = envelope if isinstance(envelope, dict) else {}
        raise
    finally:
        add_call(
            service="claude",
            model=model,
            effort=effort,
            login=login,
            ok=ok,
            ms=round((time.monotonic() - start) * 1000),
            turns=spent.get("num_turns"),
            cost=spent.get("total_cost_usd"),
        )


EXCERPT_RADIUS = 40
WHOLE_FILE_LINES = 300
MAX_CLAIMS = 3  # per hunt: the Skeptic and the patcher pay for every one

FIX_SYSTEM = """You fix exactly one lint finding in a Python repository.
Rules:
- Change as little code as possible. Never change behaviour, public names or formatting
  elsewhere in the file. Keep the surrounding indentation and layout.
- Use the fix the rule's documentation recommends (S110 for an exception that is expected:
  `contextlib.suppress`). Never add a logger or helper only to satisfy the rule; add only
  the imports that documented fix itself needs.
- Never delete comment text that explains code; when removing a `noqa`, keep its
  explanation as a plain comment.
- You may read the repository with the read-only tools first.
- Reply ONLY with one or more SEARCH/REPLACE blocks in this exact format:
path/to/file.py
<<<<<<< SEARCH
exact lines copied from the file
=======
replacement lines
>>>>>>> REPLACE
- SEARCH must copy the current lines character for character and be unique in the file.
"""

TEST_SYSTEM = """You write characterization tests: pytest tests that pin down what the
code does today, so it can be changed safely later.
Rules:
- Test the current behaviour as it is. Do not modify the code. Where the output looks
  like a bug (a stray `\r`, a malformed message), leave that detail unasserted: a test
  must not make fixing it look like a regression.
- Pure, fast, deterministic tests: no network, no real external services, no sleeping,
  no writing outside pytest's tmp_path. Mock subprocess, HTTP clients and clocks.
- Import the module the way the repo's existing tests import its modules; without any,
  use the import path given.
- Match the repo's existing tests (shown when there are any): their style, fixtures,
  conftest, async style and pytest settings. Do not repeat what they already cover.
- Few, meaningful tests: the main behaviours and edge cases, within the line budget given.
  No tests that restate constants or re-implement the code under test to compare with it.
  Do not pin accidental crashes (ZeroDivisionError, KeyError, IndexError on bad input);
  test raised exceptions only when the code raises them on purpose.
- Do not mock the unit under test or replace a database fixture the repo already has
  with mocks; mock only the outside world.
- A plain test file: no section banners, no "characterization" wording.
- You may read the repository with the read-only tools first.
- Reply ONLY with one ```python block containing the complete test file.
"""


@dataclass(frozen=True)
class Reply:
    text: str
    model: str
    prompt_sha: str


AGENT_TIMEOUT = 1800  # it runs the suite itself, several times
AGENT_MAX_TURNS = 150  # first guesses too: see MAX_TURNS
AGENT_MAX_BUDGET_USD = 15.0
AGENT_EFFORT = "medium"  # owner, 2026-11-05: Opus medium
AGENT_TOOLS = "Read,Grep,Glob,Edit,Write,Bash"
# Bash only for checking its own work; anything else is denied without asking (-p mode)
AGENT_ALLOWED = (
    "Read,Grep,Glob,Edit,Write,Bash(uv run pytest:*),Bash(uv run ruff:*),"
    "Bash(git diff:*),Bash(git status:*)"
)
AGENT_SYSTEM = """You fix one problem in a Python repository: a finding a cheaper model failed
on, a test suite that is red, or code a dependency upgrade broke. What went wrong so far is
below. You work in a throwaway clone: edit the files directly, and check
your work with `uv run pytest`, `uv run ruff check` and `git diff`. An automated gate and
one reviewer model judge this change, and usually no person looks at it again, so a change
you are not sure of is worse than none.

Rules:
- Change only what the problem needs: no drive-by edits, no new dependency, no new config.
- Never silence a tool: no noqa, type: ignore, pragma: no cover, or per-file ignores.
- Never delete, skip or xfail a test or loosen an assertion to get green: fix the code, or
  a test only where it plainly asserts something wrong.
- Follow the repository's own conventions: where tests live, how they are named, the
  fixtures and helpers it already has; extend an existing test file when one fits.
- Run pytest with at most 2 xdist workers (`-n 2`): the host has 2 cores.
- If it cannot be fixed within these rules, or the cause is outside the code (a missing
  system package, the network, a secret), change nothing.
Finish with one line: what you changed, or why you changed nothing."""


def agent_prompt(f: Finding, gate_note: str, reasons: list[str]) -> str:
    """The finding, how the gate will judge the change, and every failed attempt so far."""
    failed = "\n\n".join(f"Attempt {i}:\n{r}" for i, r in enumerate(reasons, 1))
    where = f"{f.path}:{f.line}" if f.line else f.path
    return (
        f"Finding: {f.title}\nKind: {f.kind}, rule {f.rule}, at {where}\n"
        f"Detail: {f.message}\n\nThe gate accepts the change only if: {gate_note}\n\n"
        f"What went wrong before:\n{failed}"
    )


def agent(prompt: str, model: str, root: Path) -> Reply:
    """The escalation agent: it edits the clone itself; its reply is only a summary."""
    res = _claude(
        f"{AGENT_SYSTEM}\n\n{prompt}",
        model,
        AGENT_EFFORT,
        root,
        AGENT_TIMEOUT,
        tools=AGENT_TOOLS,
        allowed=AGENT_ALLOWED,
        max_turns=AGENT_MAX_TURNS,
        max_budget_usd=AGENT_MAX_BUDGET_USD,
    )
    sha = hashlib.sha1((AGENT_SYSTEM + prompt).encode()).hexdigest()[:12]
    return Reply(res.text, model, sha)


def ask(system: str, prompt: str, model: str, root: Path) -> Reply:
    """The patcher, in the clone at `root`: it may read the repo, its reply is the change."""
    res = _claude(f"{system}\n{prompt}", model, "medium", root, LLM_TIMEOUT)
    sha = hashlib.sha1((system + prompt).encode()).hexdigest()[:12]
    return Reply(res.text, model, sha)


PLAN_SYSTEM = """You plan one change in a Python repository; another model will write it
from your plan. Do not write the change itself.
Read the repository with the read-only tools first: the code involved, the tests next to it,
conftest.py files, pytest and ruff settings, and how the repo's own tests look.
Reply with a short plan (at most 25 lines):
- the conventions the change must follow (test location and naming, imports, fixtures,
  docstring language and style, assert style), with the file you took each from;
- exactly what to change or which behaviours to test, and the order;
- what to avoid: duplicating existing tests, imports only an optional extra installs,
  asserting output that looks like a bug, touching lines no test covers.
If the task below includes a failure from a previous attempt, plan around that failure.
"""


def plan(task: str, model: str, root: Path) -> str:
    """The planner, before the patcher on a hard change: it reads the repo, not the change."""
    return _claude(
        f"{PLAN_SYSTEM}\nThe task the writer will get:\n{task}", model, "high", root, LLM_TIMEOUT
    ).text


def _excerpt(path: str, source: str, line: int) -> tuple[str, str]:
    """What is shown of the file, and a heading that says so when it is not all of it."""
    lines = source.splitlines()
    if len(lines) <= WHOLE_FILE_LINES:
        return f"Current contents of {path}:", source
    lo, hi = max(line - EXCERPT_RADIUS, 1), min(line + EXCERPT_RADIUS, len(lines))
    heading = f"Lines {lo}-{hi} of {path} ({len(lines)} lines; read the file for the rest):"
    return heading, "\n".join(lines[lo - 1 : hi])


def _with_feedback(parts: list[str], feedback: str) -> str:
    """The prompt, plus why the previous attempt failed: the only thing that differs
    between attempts, so a retry is a correction rather than a re-roll."""
    return "\n".join(
        [*parts, "", f"Your previous attempt failed: {feedback}"] if feedback else parts
    )


def fix_prompt(f: Finding, source: str, feedback: str) -> str:
    lines = source.splitlines()
    line_text = lines[f.line - 1] if 0 < f.line <= len(lines) else ""
    heading, shown = _excerpt(f.path, source, f.line)
    parts = [
        f"Finding: {f.rule} {f.message}",
        f"File: {f.path}, line {f.line}:",
        f"    {line_text.strip()}",
        "",
        heading,
        "```python",
        shown,
        "```",
    ]
    return _with_feedback(parts, feedback)


def module_name(path: str, test_root: str = "") -> str:
    """The dotted name tests import: relative to the test root the suite runs from."""
    if test_root:
        path = path.removeprefix(f"{test_root}/")
    parts = path.removesuffix(".py").split("/")
    if parts[0] == "src":
        parts = parts[1:]
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def characterization_prompt(
    f: Finding,
    source: str,
    context: dict[str, str],
    budget: int,
    feedback: str,
    test_root: str = "",
    previous: str = "",
) -> str:
    """`context`: path -> text of the repo's related tests, conftest and pytest settings.
    `previous`: the file the failed attempt wrote, so a retry corrects it, not re-rolls."""
    name = module_name(f.path, test_root)
    parts = [
        f"Module {f.path} (import as `{name}`) is {f.message}.",
        f"Write tests for its public functions and classes, at most {budget} lines.",
        "",
        "```python",
        source,
        "```",
    ]
    for path, text in context.items():
        parts += ["", f"Existing {path}:", "```", text, "```"]
    if previous:
        parts += [
            "",
            "Your previous test file:",
            "```python",
            previous,
            "```",
            (
                "Correct it: keep the tests that passed, fix or drop the ones the failure "
                "names, and stay within the line budget."
            ),
        ]
    return _with_feedback(parts, feedback)


BUG_SYSTEM = """You fix exactly one bug in a Python repository, test first.
Rules:
- Add one pytest test that fails on the current code because of the stated bug and
  passes once it is fixed. Put it where the repo keeps the module's tests: append it to
  that test file, next to related tests and reusing its fixtures; never change or remove
  existing lines, never touch conftest.py. Only if the module has no test file, create
  one, at the path given below. Write a file's path exactly as the repo has it: tests may
  live outside a tests/ folder.
- Fix the bug in the stated file with the smallest change. Do not touch other code,
  public names or formatting. Change only source lines the existing tests already run (the
  ones they do not run are listed below): the gate rejects a fix on any other line, and the
  test you add does not count.
- Pure, fast, deterministic test: no network, no real external services, no sleeping.
- You may read the repository with the read-only tools first.
- Reply ONLY with SEARCH/REPLACE blocks in this exact format:
path/to/file.py
<<<<<<< SEARCH
exact lines copied from the file
=======
replacement lines
>>>>>>> REPLACE
- SEARCH must copy the current lines character for character and be unique in the file.
  To append, SEARCH the last lines of the spot and repeat them in REPLACE before the new
  test. For a new test file leave SEARCH empty and put the whole file in the replacement.
"""


def bug_prompt(
    f: Finding,
    source: str,
    context: dict[str, str],
    feedback: str,
    test_root: str = "",
    facts: Sequence[str] = (),
) -> str:
    """`facts`: what the gate knows and the source does not show (uncovered lines, where the
    module's tests go), one sentence each."""
    where = f", line {f.line}" if f.line else ""  # a plan item may name no line
    parts = [
        f"Bug in {f.path} (import as `{module_name(f.path, test_root)}`){where}:",
        f.message,
        *facts,
        "",
        f"Current contents of {f.path}:",
        "```python",
        source,
        "```",
    ]
    for path, text in context.items():
        parts += ["", f"Existing {path}:", "```", text, "```"]
    return _with_feedback(parts, feedback)


HUNT_SYSTEM = """You look for real bugs in one module of a Python repository.
A bug is code that gives a wrong result, raises, or corrupts data on an input or state
its callers can really produce. Not a bug: style, naming, missing type hints, performance,
missing validation of inputs no caller passes, behaviour the docstring or tests intend.
Not reportable here: races, timing and ordering between threads, tasks or processes,
signals, and anything else a test can only show with sleeps or luck.
Report only bugs a short, deterministic pytest test can show through the module's own
functions, without network or external services. The module is below; read only what you need to
decide (its tests, a caller or two) with the read-only tools. Report at most 3; none is a
fine answer.
Reply ONLY with JSON: {"bugs": [{"line": <int>, "title": "<under 60 chars>",
"why": "<the input, what happens, what should happen>"}]}
"""

SKEPTIC_SYSTEM = """Another model claims these bugs in one module of a Python repository.
Try to refute each claim: the module is below; read only what you need (its tests, a
caller or two) with the read-only tools. A claim stands only if you can name a concrete input a caller can really pass,
what the code does with it, and why that is wrong rather than intended. Reject anything
speculative, stylistic or already handled. Reject a claim when a comment, docstring,
test or the surrounding code suggests the behaviour is a choice (a cancel that wins over
a clean exit, a default that drops data on purpose). Reject races and timing claims: no
short deterministic test can show them.
Reply ONLY with JSON: {"keep": [<indexes of the claims that stand>]}
"""


@dataclass(frozen=True)
class Claim:
    line: int
    title: str
    why: str


def _hunt_json(system: str, path: str, extra: str, model: str, root: Path) -> object:
    source = (root / path).read_text(errors="replace")
    prompt = f"{system}\nModule {path}:\n```python\n{source}\n```\n{extra}"
    return extract_json_or_none(_claude(prompt, model, "medium", root, HUNT_TIMEOUT).text)


def hunt(path: str, model: str, root: Path, uncovered: str = "") -> list[Claim] | None:
    """The Hunter: suspected bugs in one module; None for a reply it cannot read.
    `uncovered`: the lines a fix may not change (`gate.uncovered_lines`)."""
    extra = (
        f"The existing tests do not run these lines: {uncovered}. A fix may not change them: "
        "do not report a bug that can only be fixed there."
        if uncovered
        else ""
    )
    data = _hunt_json(HUNT_SYSTEM, path, extra, model, root)
    bugs = data.get("bugs") if isinstance(data, dict) else None
    if not isinstance(bugs, list):
        return None
    return [
        Claim(b["line"], str(b["title"]), str(b["why"]))
        for b in bugs
        if isinstance(b, dict)
        and isinstance(b.get("line"), int)
        and b.get("title")
        and b.get("why")
    ][:MAX_CLAIMS]


def doubt(path: str, claims: list[Claim], model: str, root: Path) -> list[Claim] | None:
    """The Skeptic: only the claims it could not refute; None for a reply it cannot read."""
    listed = "\n".join(f"{i}. line {c.line}: {c.title}: {c.why}" for i, c in enumerate(claims))
    data = _hunt_json(SKEPTIC_SYSTEM, path, f"Claims:\n{listed}", model, root)
    keep = data.get("keep") if isinstance(data, dict) else None
    if not isinstance(keep, list):
        return None
    return [c for i, c in enumerate(claims) if i in keep]


READY_SYSTEM = """You improve how one repository looks to a stranger: one change to one file.
Rules:
- Write only facts you checked in the repository with the read-only tools: the real
  install command, entry points from pyproject.toml, what the code does. Never invent
  features, badges, links or commands.
- Match the file's language (English or Russian), tone and heading style. Keep it short:
  a README section is a heading, one sentence and a code block; a description is one line.
- Touch nothing else in the file.
- Reply ONLY with SEARCH/REPLACE blocks in this exact format:
path/to/file
<<<<<<< SEARCH
exact lines copied from the file
=======
replacement lines
>>>>>>> REPLACE
- SEARCH must copy the current lines character for character and be unique in the file.
"""


def ready_prompt(f: Finding, text: str, feedback: str) -> str:
    return _with_feedback(
        [f"Finding: {f.message}", "", f"Current contents of {f.path}:", "```", text, "```"],
        feedback,
    )


REVIEW_SYSTEM = """You review one automated change to a Python repository before it is merged
without a human. The change already passed: full test suite green, no new lint findings,
no tool suppressions.
Approve only if ALL hold:
- It addresses the stated finding and nothing else (no drive-by edits). The gate lets a
  change touch only: a lint fix, the stated file; new tests, test files; a bug or plan fix,
  the stated file plus added test lines; a readiness fix, README.md or pyproject.toml.
  Only a repair of a red suite may touch others. Never ask for an edit in any other file (docs, a changelog, PLAN.md) and do not reject
  because one is missing: the next attempt could not make it.
- A lint fix keeps runtime behaviour identical and is the idiomatic fix for that rule, not
  a workaround that only satisfies the linter (a logger added just to log a swallowed
  exception, a string reflowed so it reads worse).
- A bug fix: the new test shows the stated bug through the module's real API, and the
  fix is the smallest change that makes it pass without changing other behaviour.
- New tests assert real current behaviour of the module: no tautologies (`assert True`,
  asserting a mock returns what it was told), the unit under test is not mocked away,
  and they are deterministic (no network, real clock, sleep, randomness without seed).
- New tests read like the repo's own: same place, naming, fixtures and style; they do
  not duplicate existing tests, restate constants, pin accidental crashes or bloat.
- A repair of a red suite or of code an upgrade broke fixes the cause: no test deleted,
  skipped or weakened, and a test changes only where it plainly asserted something wrong.
- A README or pyproject.toml change states only what is true of the repo (commands,
  entry points, features) and matches the file's language and style.
- The repo would look better to a senior reviewer with this change than without it.
You are inside the repository with the change applied: read the files you need (the
changed ones, the code they touch, neighbouring tests). Change nothing. Never open .env.
Reply ONLY with JSON: {"approve": true|false, "reason": "<text, on one line>"}
The reason is one sentence for an approval; for a rejection it names every problem that must
be fixed, with its file and line: the next attempt sees nothing else of your review.
"""


@dataclass(frozen=True)
class Verdict:
    approve: bool
    reason: str
    model: str


def review_prompt(f: Finding, diff: str) -> str:
    return "\n".join(
        [
            f"Finding: {f.rule} at {f.path}:{f.line}: {f.message}",
            "",
            "Change (git diff):",
            "```diff",
            diff,
            "```",
        ]
    )


def review(f: Finding, diff: str, model: str, root: Path) -> Verdict:
    """Claude Code in the clone at `root`. Fail closed: a reply that is not a clear
    approval is a rejection."""
    res = _claude(f"{REVIEW_SYSTEM}\n{review_prompt(f, diff)}", model, "high", root, REVIEW_TIMEOUT)
    data = extract_json_or_none(res.text)
    if not isinstance(data, dict):
        return Verdict(False, f"unreadable review reply: {res.text[:200]!r}", model)
    return Verdict(data.get("approve") is True, str(data.get("reason", "")), model)
