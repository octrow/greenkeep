"""Finding kinds: how each kind is fixed, what its change may touch, what its PR says.

The run loop and the shared gate checks (no suppressions, no new lint, suite green, LLM
review) are the same for every kind; only what lives here differs.
"""

from __future__ import annotations

import ast
import glob
import logging
import re
import tomllib
from abc import ABC, abstractmethod
from dataclasses import replace
from datetime import date
from pathlib import Path

from packaging.utils import canonicalize_name

from . import deps, llm, plan, ready
from .core import Change, GateFailure, Job, lint
from .edits import EditError, apply_edits, parse_edits, python_block
from .findings import Finding, added_lint, rank
from .gate import coverage_violations, is_test_path, line_is_covered, uncovered_lines
from .github import web_url
from .state import MAX_ATTEMPTS
from .workspace import (
    PYTEST_FAILED,
    TestRun,
    Workspace,
    WorkspaceError,
    ruff_fix,
    ruff_fix_new_test,
    sync,
    test_file_exit,
)

log = logging.getLogger("greenkeep")

URGENT_RANK = 2  # S/F/B ruff rules are bugs: "fix:", and they go before tests
OUTDATED_MIN_COVERAGE = 60.0  # below it a green suite says too little about an upgrade
TEST_LINES_RATIO = 1.5  # new tests: at most 1.5x the module, but never below the floor
# the patcher overshoots a line budget by 5-20%: it is asked for less than the gate allows
PROMPT_BUDGET_SHARE = 0.85
MIN_TEST_LINES = 120
CONTEXT_LINES = 200  # per file shown to the patcher
MAX_CONTEXT_FILES = 4
# work order: security, plan items, lint bugs, missing tests, upgrades, readiness, lint style
SECURITY, PLAN, BUGS, MISSING_TESTS, UPGRADES, READINESS, STYLE = range(7)
# clients of services a clone does not run: tests for such a module only mock them
MAX_PARKED_TESTS = 3  # parked test findings after which a repo gets no more
SERVICE_CLIENTS = frozenset(
    {
        "psycopg",
        "psycopg2",
        "asyncpg",
        "pymysql",
        "aiomysql",
        "redis",
        "pymongo",
        "motor",
        "pika",
        "aio_pika",
        "aiokafka",
        "kafka",
        "elasticsearch",
        "clickhouse_driver",
        "boto3",
    }
)


def _percent(cov: dict, path: str) -> float:
    return cov.get("files", {}).get(path, {}).get("summary", {}).get("percent_covered", 0.0)


# where the patcher fails most: new tests for untested code, bug fixes, complexity refactors
HARD_KINDS = frozenset({"untested", "bug"})
HARD_RULES = frozenset({"C901", "PLR0912", "PLR0915"})


def is_hard(f: Finding) -> bool:
    return f.kind in HARD_KINDS or f.rule in HARD_RULES


def patch(job: Job, system: str, prompt: str, hard: bool) -> llm.Reply:
    """The patcher's reply; during a boost a hard change gets the planner's plan first."""
    if not (hard and job.opts.planner):
        return llm.ask(system, prompt, job.opts.model, job.ws.root)
    steps = llm.plan(f"{system}\n{prompt}", job.opts.planner, job.ws.root)
    log.debug("  plan by %s:\n%s", job.opts.planner, steps)
    reply = llm.ask(
        system,
        f"{prompt}\n\nFollow this plan from a senior engineer who read the repository:\n{steps}",
        job.opts.model,
        job.ws.root,
    )
    return replace(reply, model=f"{reply.model} + plan by {job.opts.planner}")


class Kind(ABC):
    """Defaults: an LLM-reviewed change with no extra rules. Kinds override what differs."""

    gate_note = ""
    exempt_from_budget = False
    retries = True  # False: the same input gives the same failure, a retry only costs time
    escalates = True  # parked: the agent gets one more try before greenkeep gives up
    merges = True  # False: in push mode the PR is opened and the owner merges it

    @abstractmethod
    def priority(self, f: Finding) -> int:
        """Work order across kinds, lowest first."""

    def agent_note(self, job: Job, f: Finding) -> str:
        """The gate as the escalation agent is told it."""
        return self.gate_note

    def commit_type(self, f: Finding) -> str:
        return "chore"

    def attemptable(self, job: Job, f: Finding) -> bool:
        return True

    @abstractmethod
    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        """Make the change in the clean clone, or raise GateFailure / EditError."""

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        """Called before the suite runs; raise GateFailure for a change out of bounds."""

    def check_after(self, job: Job, f: Finding, after: TestRun) -> None:
        """Called after a green suite, with its coverage."""

    def finish(self, job: Job, f: Finding) -> list[str]:
        """Called after the gate and review, before the commit: paths greenkeep itself
        changed that belong in the same commit."""
        return []


class Lint(Kind):
    gate_note = (
        "full test suite green; every changed line was covered before the change; "
        "no new lint findings."
    )

    def commit_type(self, f: Finding) -> str:
        return "fix" if rank(f.rule) <= URGENT_RANK else "chore"

    def priority(self, f: Finding) -> int:
        return BUGS if rank(f.rule) <= URGENT_RANK else STYLE

    def attemptable(self, job: Job, f: Finding) -> bool:
        # an uncovered line is not attempted: it becomes workable once tests cover it
        return all(
            line_is_covered(job.base.tests.cov, f.path, n)
            for n in range(f.line, _last_line(job.ws.root, f) + 1)
        )

    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        if f.fixable and not feedback:
            ruff_fix(job.ws, f.path, f.rule)
            # the fix may leave lint of its own (UP035 -> unsorted imports): fix only that,
            # never what was there before, so the PR still resolves one finding
            new = {a.rule for a in added_lint(lint(job.ws, f.path), job.base.lint) if a.fixable}
            for rule in sorted(new):
                ruff_fix(job.ws, f.path, rule)
            return Change([f.path], "ruff --fix", deterministic=True)
        source = (job.ws.root / f.path).read_text()
        reply = patch(job, llm.FIX_SYSTEM, llm.fix_prompt(f, source, feedback), is_hard(f))
        edited = apply_edits(job.ws.root, parse_edits(reply.text), job.ws.tracked())
        return Change(edited, reply.model, reply.prompt_sha)

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        if paths != [f.path]:
            raise GateFailure(f"a lint fix may change only {f.path}: {paths}")
        if bad := coverage_violations(job.ws.git("diff", "-U0"), job.base.tests.cov):
            raise GateFailure(f"changed lines were not covered before the change: {bad}")
        # identical lines renumber once one is fixed (#1 becomes the plain one): count them
        before = sum(_copies(fp) == _copies(f.fingerprint) for fp in job.base.lint)
        after = sum(_copies(a.fingerprint) == _copies(f.fingerprint) for a in lint(job.ws, f.path))
        if after >= before:
            raise GateFailure("ruff still reports the finding")


def _copies(fingerprint: str) -> str:
    """The fingerprint all identical lines share (without their `#n`)."""
    return fingerprint.split("#")[0]


def _last_line(root: Path, f: Finding) -> int:
    """The last line a fix may change: a complexity refactor rewrites the whole function,
    while ruff reports it on the name only."""
    if is_hard(f):
        for node in ast.walk(ast.parse((root / f.path).read_text())):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.lineno == f.line:
                return node.end_lineno or f.line
    return max(f.end_line, f.line)


def characterization_path(f: Finding, root: Path, test_root: str = "") -> str:
    """Where the repo would put it: tests/<subpackage>/test_<module>.py under the test root
    when that folder exists, else tests/, or the test root itself when the repo has no
    tests/ but keeps test files there; the full dotted name if a test file anywhere in the
    repo has the short one (pytest's default import mode fails on two same-named files)."""
    parts = llm.module_name(f.path, test_root).split(".")
    folder = Path(test_root, "tests", *parts[1:-1])
    if not (root / folder).is_dir():
        folder = Path(test_root, "tests")
    if not (root / folder).is_dir() and any((root / test_root).glob("test_*.py")):
        folder = Path(test_root)  # the repo keeps its tests at the test root, not in tests/
    name = f"test_{parts[-1]}.py"
    if glob.glob(f"**/{name}", root_dir=root, recursive=True):  # skips .venv, .git
        name = f"test_{'_'.join(parts)}.py"
    return str(folder / name)


def line_budget(source: str) -> int:
    return max(MIN_TEST_LINES, int(len(source.splitlines()) * TEST_LINES_RATIO))


def _head(text: str) -> str:
    lines = text.splitlines()
    if len(lines) <= CONTEXT_LINES:
        return text
    cut = f"# ... cut at line {CONTEXT_LINES} of {len(lines)}: read the file for the rest"
    return "\n".join([*lines[:CONTEXT_LINES], cut])


def related_context(ws: Workspace, f: Finding) -> dict[str, str]:
    """What the patcher needs to write tests like the repo's own: the tests that already
    import the module, the conftests on the way to its test file, pytest/ruff settings."""
    return {**_related_tests(ws, f), **_tool_settings(ws.root)}


def _related_tests(ws: Workspace, f: Finding) -> dict[str, str]:
    dotted = llm.module_name(f.path, ws.tests)
    parent, _, leaf = dotted.rpartition(".")
    imports = re.compile(rf"\b{re.escape(dotted)}\b|from {re.escape(parent)} import .*\b{leaf}\b")
    on_the_way = Path(characterization_path(f, ws.root, ws.tests)).parents
    found = {}
    for path in sorted(p for p in ws.tracked() if is_test_path(p)):
        if len(found) >= MAX_CONTEXT_FILES:
            break
        text = (ws.root / path).read_text(errors="replace")
        if Path(path).name == "conftest.py":
            wanted = Path(path).parent in on_the_way
        else:
            wanted = bool(imports.search(text))
        if wanted:
            found[path] = _head(text)
    return found


def _tool_settings(root: Path) -> dict[str, str]:
    try:
        tool = tomllib.loads((root / "pyproject.toml").read_text()).get("tool", {})
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    settings = {k: tool[k] for k in ("pytest", "ruff") if k in tool}
    return {"pyproject.toml [tool.pytest] / [tool.ruff]": repr(settings)} if settings else {}


def imported(source: str) -> set[str]:
    """The top-level packages the module imports (absolute imports only)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level:
            names.add(node.module or "")
    return {n.split(".")[0] for n in names if n}


def needs_service(source: str) -> bool:
    """The module imports a database or broker client, so only a live service covers it."""
    return bool(imported(source) & SERVICE_CLIENTS)


def needs_extra(root: Path, path: str, source: str) -> bool:
    """The module imports a package only an optional extra installs (telethon in `e2e`)."""
    # ponytail: matches the import name to the distribution name, so `yaml` from an extra's
    # pyyaml slips through; read top_level.txt from the venv if that bites
    return bool({canonicalize_name(n) for n in imported(source)} & deps.extra_only(root, path))


def waiting(job: Job, f: Finding) -> bool:
    """Attempts used up, yet open: it waits for an agent slot (`run.work`)."""
    name, fp = job.ws.name, f.fingerprint
    return job.state.status(name, fp) == "open" and job.state.attempts(name, fp) >= MAX_ATTEMPTS


class Untested(Kind):
    gate_note = (
        "only test files added, within the line budget; full test suite green; "
        "module coverage grew; no new lint findings."
    )

    def agent_note(self, job: Job, f: Finding) -> str:
        budget = line_budget((job.ws.root / f.path).read_text())
        return (
            f"{self.gate_note} The budget is {budget} lines per changed test file, and the "
            "whole file counts, not only the lines you add."
        )

    def commit_type(self, f: Finding) -> str:
        return "test"

    def priority(self, f: Finding) -> int:
        return MISSING_TESTS

    def attemptable(self, job: Job, f: Finding) -> bool:
        if (job.ws.root / characterization_path(f, job.ws.root, job.ws.tests)).exists():
            return False
        # failed test findings the repo still has: a module tested or deleted since is gone
        failed = sum(
            job.state.status(job.ws.name, g.fingerprint) == "parked" or waiting(job, g)
            for g in job.base.findings
            if g.fingerprint.startswith("untested:")
        )
        # a waiting one is never blocked by the cap it counts toward: the agent is still due
        if failed >= MAX_PARKED_TESTS and not waiting(job, f):
            return False  # the repo's tests are what the patcher cannot match
        source = (job.ws.root / f.path).read_text()
        return not needs_service(source) and not needs_extra(job.ws.root, f.path, source)

    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        rel = characterization_path(f, job.ws.root, job.ws.tests)
        target = job.ws.root / rel
        if target.exists():
            raise GateFailure(f"{rel} already exists")
        source = (job.ws.root / f.path).read_text()
        context = related_context(job.ws, f)
        # the reset between attempts removes the file; scratch/ outlives it
        kept = job.ws.scratch / f"previous-{target.name}"
        previous = kept.read_text() if feedback and kept.is_file() else ""
        asked = int(line_budget(source) * PROMPT_BUDGET_SHARE)
        prompt = llm.characterization_prompt(
            f, source, context, asked, feedback, job.ws.tests, previous
        )
        reply = patch(job, llm.TEST_SYSTEM, prompt, hard=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            code = python_block(reply.text)
        except EditError:
            log.debug("  reply without a code block:\n%s", reply.text)
            raise
        target.write_text(code)
        ruff_fix_new_test(job.ws, rel)  # an unused import or variable must not cost an attempt
        kept.write_text(target.read_text())
        return Change([rel], reply.model, reply.prompt_sha)

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        if not all(is_test_path(p) for p in paths):
            raise GateFailure(f"characterization tests may only add test files: {paths}")
        budget = line_budget((job.ws.root / f.path).read_text())
        for p in paths:
            if (n := len((job.ws.root / p).read_text().splitlines())) > budget:
                raise GateFailure(
                    f"{p} has {n} lines, the budget is {budget}: keep only the tests that matter"
                )

    def check_after(self, job: Job, f: Finding, after: TestRun) -> None:
        if _percent(after.cov, f.path) <= _percent(job.base.tests.cov, f.path):
            raise GateFailure(f"coverage of {f.path} did not grow")


class Dependency(Kind):
    """A lockfile-only upgrade of one package; `uv lock` writes it, so nothing to review."""

    gate_note = "only uv.lock changed; full test suite green on the upgraded lock."
    # ponytail: a network error in `uv lock` parks it too; tell them apart if that bites
    retries = False
    # lockfile-only by its gate; code adapted to an upgrade comes only on Dependabot's
    # branch (repair.adapt)
    escalates = False

    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        deps.upgrade(job.ws, f.rule)
        sync(job.ws)  # `uv run` would leave a package only an extra needs at its old version
        return Change([deps.LOCK], "uv lock", deterministic=True)

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        if paths != [deps.LOCK]:
            raise GateFailure(f"an upgrade may only change {deps.LOCK}: {paths}")


class Vulnerability(Dependency):
    exempt_from_budget = True  # security does not wait for tomorrow's budget

    def commit_type(self, f: Finding) -> str:
        return "fix"

    def priority(self, f: Finding) -> int:
        return SECURITY


class Outdated(Dependency):
    def priority(self, f: Finding) -> int:
        return UPGRADES

    def attemptable(self, job: Job, f: Finding) -> bool:
        tests = job.base.tests
        total = tests.cov.get("totals", {}).get("percent_covered", 0.0)
        return not tests.no_tests and total >= OUTDATED_MIN_COVERAGE


class Bug(Kind):
    """A bug the hunt found: a test that fails before the fix and passes after it is the
    proof, so no model has the last word on whether the bug is real."""

    gate_note = (
        "the new test fails without the fix; full test suite green with it; every "
        "changed source line was covered before the change; no new lint findings."
    )

    def commit_type(self, f: Finding) -> str:
        return "fix"

    def priority(self, f: Finding) -> int:
        return BUGS

    def agent_note(self, job: Job, f: Finding) -> str:
        return f"{self.gate_note} {_uncovered_note(job, f)}".rstrip()

    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        source = (job.ws.root / f.path).read_text()
        context = related_context(job.ws, f)
        facts = [t for t in (_uncovered_note(job, f), _test_home(job.ws, f, context)) if t]
        prompt = llm.bug_prompt(f, source, context, feedback, job.ws.tests, facts)
        reply = patch(job, llm.BUG_SYSTEM, prompt, hard=True)
        tracked = job.ws.tracked()
        edited = apply_edits(job.ws.root, parse_edits(reply.text), tracked, new_tests=True)
        for path in set(edited) - tracked:  # the new test file
            ruff_fix_new_test(job.ws, path)
        return Change(edited, reply.model, reply.prompt_sha)

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        added = _added_tests(job, f, paths)
        if bad := coverage_violations(job.ws.git("diff", "-U0", "--", f.path), job.base.tests.cov):
            raise GateFailure(
                f"changed lines were not covered before the change: {bad}. Coverage is "
                "measured before the change, so tests it adds do not count: change only "
                "source lines the existing tests already run"
            )
        for test in added:
            if (code := _exit_without_fix(job, f, test)) != PYTEST_FAILED:
                raise GateFailure(
                    f"{test} does not fail on the unfixed code (pytest exit "
                    f"{code}; a collection error or a timeout is not a "
                    "failure): it does not show the bug"
                )


def _uncovered_note(job: Job, f: Finding) -> str:
    total = len((job.ws.root / f.path).read_text(errors="replace").splitlines())
    lines = uncovered_lines(job.base.tests.cov, f.path, total)
    return f"Lines of {f.path} the existing tests do not run: {lines}." if lines else ""


def _test_home(ws: Workspace, f: Finding, context: dict[str, str]) -> str:
    """The module's test file, or where to create it; empty when only other test files that
    import the module are known (the prompt shows those with their paths)."""
    name = f"test_{llm.module_name(f.path, ws.tests).split('.')[-1]}.py"
    named = [p for p in ws.tracked() if is_test_path(p) and Path(p).name == name]
    if len(named) == 1:
        return f"The module's test file: {named[0]}."
    if any(is_test_path(p) and Path(p).name != "conftest.py" for p in context):
        return ""
    new = characterization_path(f, ws.root, ws.tests)
    return f"No test file of this module was found: create {new}, with an empty SEARCH."


def _added_tests(job: Job, f: Finding, paths: list[str]) -> list[str]:
    """The tests a bug fix adds; raise unless it changes its file and only adds tests."""
    tests = [p for p in paths if p != f.path]
    # tests may only be added: an edited existing test or conftest could redefine
    # "correct", but a test appended where the repo keeps them is what a reviewer wants
    added = [
        p
        for p in tests
        if is_test_path(p) and Path(p).name != "conftest.py" and _only_added(job, p)
    ]
    if f.path not in paths or not tests or added != tests:
        raise GateFailure(
            f"a bug fix changes {f.path} and adds tests (new lines in test "
            f"files, never changed or removed ones), nothing else: {paths}"
        )
    return added


def _only_added(job: Job, path: str) -> bool:
    """A new file, or an existing one whose diff removes and changes no line."""
    diff = job.ws.git("diff", "-U0", "HEAD", "--", path)
    return not any(
        line.startswith("-") and not line.startswith("---") for line in diff.splitlines()
    )


def _exit_without_fix(job: Job, f: Finding, test: str) -> int:
    fixed = (job.ws.root / f.path).read_text()
    try:
        job.ws.git("checkout", "-q", "HEAD", "--", f.path)
        return test_file_exit(job.ws, test)
    except WorkspaceError:
        return -1  # a hang without the fix proves nothing
    finally:
        (job.ws.root / f.path).write_text(fixed)


class Plan(Bug):
    """An open item of the repo's own PLAN.md: fixed like a hunted bug, then ticked."""

    gate_note = (
        f"{Bug.gate_note} PLAN.md must not be edited by the change; "
        "greenkeep ticks the item itself."
    )
    merges = False  # ADR 0006: plan PRs wait for the owner; True brings auto-merge back

    def priority(self, f: Finding) -> int:
        return PLAN

    def attemptable(self, job: Job, f: Finding) -> bool:
        # code no test runs would only burn attempts at the gate: workable once tests cover it
        cov = job.base.tests.cov
        # ponytail: PLAN line numbers drift, so a stale line may hide a workable item;
        # re-find the line from the item's text if that bites
        if f.line:
            return line_is_covered(cov, f.path, f.line)
        return _percent(cov, f.path) > 0

    def finish(self, job: Job, f: Finding) -> list[str]:
        done = plan.tick(job.ws.root, f.fingerprint, date.today().isoformat())
        return [done] if done else []


class Readiness(Kind):
    """A failed readiness check: README or pyproject.toml only, never code."""

    gate_note = (
        "only README.md or pyproject.toml's [project] changed; the check passes now; "
        "full test suite green."
    )

    def commit_type(self, f: Finding) -> str:
        return "docs"

    def priority(self, f: Finding) -> int:
        return READINESS

    def produce(self, job: Job, f: Finding, feedback: str) -> Change:
        if fix := ready.FIXES.get(f.rule):
            fix(job.ws.root, web_url(job.ws.origin))
            return Change([f.path], "greenkeep", deterministic=True)
        prompt = llm.ready_prompt(f, (job.ws.root / f.path).read_text(), feedback)
        reply = llm.ask(llm.READY_SYSTEM, prompt, job.opts.model, job.ws.root)
        edited = apply_edits(job.ws.root, parse_edits(reply.text), job.ws.tracked())
        return Change(edited, reply.model, reply.prompt_sha)

    def check_scope(self, job: Job, f: Finding, paths: list[str]) -> None:
        if paths != [f.path]:
            raise GateFailure(f"a readiness fix changes {f.path} only: {paths}")
        if field := ready.FIELDS.get(f.rule):
            _check_one_field(job, f.path, field)
        if any(
            a.fingerprint == f.fingerprint
            for a in ready.collect(job.ws.root, web_url(job.ws.origin))
        ):
            raise GateFailure(f"the check still fails: {f.message}")


def _check_one_field(job: Job, path: str, field: str) -> None:
    """pyproject.toml may change in the finding's own [project] field and nowhere else."""
    try:
        before = tomllib.loads(job.ws.git("show", f"HEAD:{path}"))
        after = tomllib.loads((job.ws.root / path).read_text())
    except tomllib.TOMLDecodeError as exc:
        raise GateFailure(f"{path} is no longer valid TOML: {exc}") from exc

    def rest(data: dict) -> dict:
        return {**data, "project": {**data.get("project", {}), field: None}}

    if rest(before) != rest(after):
        raise GateFailure(f"only [project] {field} of {path} may change")


KINDS: dict[str, Kind] = {
    "bug": Bug(),
    "plan": Plan(),
    "ready": Readiness(),
    "ruff": Lint(),
    "untested": Untested(),
    "vuln": Vulnerability(),
    "outdated": Outdated(),
}


def kind_of(f: Finding) -> Kind:
    return KINDS[f.kind]
