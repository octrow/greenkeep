"""One repo's run: baseline, findings, then each finding through the gate to a merge."""

from __future__ import annotations

import hashlib
import logging
import tomllib
from dataclasses import dataclass, replace
from datetime import date
from textwrap import shorten

from claude_cli import ClaudeCliError

from . import dependabot, deps, github, hunt, llm, plan, ready, repair, reverts
from .config import Target
from .core import (
    AGENT_MODEL,
    CACHES,
    MAX_ESCALATIONS,
    TRAILER,
    Baseline,
    Change,
    GateFailure,
    Job,
    Options,
    lint,
)
from .digest import Digest
from .edits import EditError
from .events import RUN_ID, add, append, bump, wide
from .findings import Finding, _digest, added_lint, is_vendored, untested_findings
from .gate import suppressions
from .kinds import BUGS, kind_of, waiting
from .logsetup import register_log_secrets
from .state import MAX_ATTEMPTS, State
from .workspace import (
    BOOST_RULES,
    TestRun,
    Workspace,
    WorkspaceError,
    baseline_tests,
    clone,
    discard,
    remote_head,
    run_tests,
    sh,
    summary,
    sync,
    tool_head,
)

log = logging.getLogger("greenkeep")

MAX_FINDINGS_PER_REPO = 10
MAX_PARKED_IN_A_ROW = 2
CLAIM_KINDS = ("bug", "plan")  # unverified claims: a park says the claim was wrong
MAX_PARKED_CLAIMS = 2  # parked claims after which a run leaves the repo's other claims alone
BOOST_ONLY_CLOSE = (
    "Only greenkeep's boost rules find this, and this repo's ruff config does not select "
    "them; greenkeep works it only during a boost. Closing until then."
)
FEEDBACK_CHARS = 1500
SUBJECT_MAX = 72

# anything that sinks one attempt; it is counted, so a poison finding parks instead of
# failing every run. Claude not answering at all is not counted (`llm.unavailable`)
ATTEMPT_FAILURES = (
    GateFailure,
    EditError,
    WorkspaceError,
    ClaudeCliError,
    OSError,
    UnicodeError,
    tomllib.TOMLDecodeError,
)


def _measured(tests: TestRun) -> bool:
    """A green suite that covers nothing at all means coverage did not see it run: then
    every module would look untested and no new test could ever raise its number."""
    total = tests.cov.get("totals", {}).get("percent_covered", 0.0)
    return tests.no_tests or total > 0


def baseline(ws: Workspace, tests: TestRun) -> Baseline:
    """All findings, in the work order their kinds define."""
    ruff = lint(ws)
    found = [
        *ruff,
        *(untested_findings(tests.cov) if _measured(tests) else []),
        *deps.collect(ws),
        *ready.collect(ws.root, github.web_url(ws.origin)),
        *plan.collect(ws),
    ]
    ordered = sorted(found, key=lambda f: kind_of(f).priority(f))  # stable within a kind
    return Baseline(tests, frozenset(f.fingerprint for f in ruff), ordered)


def close_vanished(job: Job) -> None:
    """Close the issues of findings the baseline no longer reports: the owner fixed the
    code, the line changed, or a newer advisory or release replaced the finding."""
    current = {f.fingerprint for f in job.base.findings}
    # outside a boost its rules are not linted and their findings are not worked: an issue
    # for one would stay open until the next boost, so it is closed; the finding stays open
    boosted = {a.fingerprint for a in lint(replace(job.ws, extra_rules=BOOST_RULES))} - current
    packages = {fp.rsplit(":", 1)[0] for fp in current}
    for fp, issue in job.state.open_issues(job.ws.name):
        if fp in current:
            continue
        if fp in boosted:
            why = BOOST_ONLY_CLOSE
        elif _vanished(job, fp, packages):
            why = "greenkeep no longer finds this, closing."
        else:
            continue
        if not _settle_branch(job, fp):
            continue  # gh failed: the merge may exist, leave it and the issue for the next run
        if github.close_issue(job.ws, issue, why):
            bump("closed_issues")
            job.state.set(job.ws.name, fp, issue=None)


def _settle_branch(job: Job, fp: str) -> bool:
    """A run killed mid-PR left one of two things: GitHub merged it before the state was
    written (record the merge, so it is watched and spends the budget), or the PR is open or
    only the branch is pushed (close and delete: nobody comes back to it)."""
    branch = _branch_of(fp)
    try:
        pr = github.merged_pr(job.ws, branch)
    except WorkspaceError as exc:
        log.warning("%s: cannot ask GitHub about %s: %s", job.ws.name, branch, exc)
        return False
    if pr:
        _record_merge(job, fp, pr, "unknown (run killed)")
    else:
        github.abandon(job.ws, branch)
        if job.state.status(job.ws.name, fp) == "proposed":
            job.state.set(job.ws.name, fp, status="parked")
    return True


def _record_merge(job: Job, fp: str, pr: int, model: str) -> None:
    """A merge this run did not make itself: recorded, so it is watched and spends the budget."""
    try:
        sha = github.merge_sha(job.ws, pr)
    except WorkspaceError:
        sha = ""  # the revert check backfills it from the PR
    job.state.set(job.ws.name, fp, status="merged", pr=pr, sha=sha)
    append("merged", {"finding": fp, "model": model, "pr": pr, "sha": sha})


def settle_proposals(job: Job) -> None:
    """A plan PR the owner settled while its item is still open. Closed without merging: the
    finding is parked (rewrite the item to bring it back). Merged (then reverted, or the item
    is there twice): the merge is recorded, so the next revert check sees it and the repo's
    other items go on. A failed gh changes nothing this run."""
    current = {f.fingerprint for f in job.base.findings}
    for fp, pr, _ in job.state.proposed(job.ws.name):
        if fp not in current or pr is None:
            continue  # close_vanished settles it
        try:
            pr_state = github.pr_state(job.ws, pr)
        except WorkspaceError as exc:
            log.warning("%s: cannot ask GitHub about PR #%s: %s", job.ws.name, pr, exc)
            continue
        if pr_state == "CLOSED":
            job.state.set(job.ws.name, fp, status="parked")
        elif pr_state == "MERGED":
            _record_merge(job, fp, pr, "unknown (owner merged)")


def close_parked(job: Job) -> None:
    """Close the issues still open for parked findings: those parked before ADR 0004, and
    those whose closing failed (offline). The finding stays parked."""
    for fp, issue in job.state.parked_issues(job.ws.name):
        if github.give_up(job.ws, issue, ["parked earlier; nobody comes back to it"]):
            bump("closed_issues")
            job.state.set(job.ws.name, fp, issue=None)


def revive_parked(job: Job) -> None:
    """A parked finding the baseline still reports gets three new attempts once a commit
    changes its file: the code it failed on is gone."""
    head = job.ws.git("rev-parse", "HEAD").strip()
    parked = job.state.parked_heads(job.ws.name, head)
    for f in job.base.findings:
        since = parked.get(f.fingerprint)
        if not since or since == head:
            continue
        # exit 1: the file differs; 128: `since` is not in this clone, nothing to compare
        diff = ["git", "diff", "--quiet", since, head, "--", f.path]
        if sh(diff, job.ws.root, check=False).returncode == 1:
            bump("revived")
            job.state.revive(job.ws.name, f.fingerprint)


def _vanished(job: Job, fp: str, packages: set[str]) -> bool:
    """Whether a finding missing from the baseline is really gone, by its kind."""
    kind = fp.split(":", 1)[0]
    if kind in ("vuln", "outdated"):  # a failed pip-audit or PyPI call reports nothing
        return fp.rsplit(":", 1)[0] in packages
    if kind == "untested":
        return _measured(job.base.tests)
    return kind != "bug"  # bugs come from a hunt, never from a baseline


def _check_no_new_lint(job: Job, paths: list[str]) -> None:
    if silenced := suppressions(job.ws.git("diff", "-U0", "HEAD")):
        raise GateFailure(f"the change silences tools instead of fixing code: {silenced}")
    new = added_lint(_lint_changed(job, paths), job.base.lint)
    if new:
        raise GateFailure(
            "the change adds lint findings: "
            + "; ".join(f"{a.path}:{a.line} {a.rule} {a.message}" for a in new)
        )


def _lint_changed(job: Job, paths: list[str]) -> list[Finding]:
    py = [p for p in paths if p.endswith(".py")]
    # a file greenkeep wrote (a new test) is held to the repo's own rules: a boost's extra
    # rules are for improving existing code, and ruff_fix_new_test fixes by the repo's config
    new_files = set(job.ws.git("diff", "--name-only", "--diff-filter=A", "-z", "HEAD").split("\0"))
    added = [p for p in py if p in new_files]
    old = [p for p in py if p not in new_files]
    return [
        *(lint(job.ws, *old) if old else []),
        *(lint(replace(job.ws, extra_rules=()), *added) if added else []),
    ]


def _check_tests(job: Job, f: Finding) -> None:
    after = run_tests(job.ws)
    if not after.ok:
        raise GateFailure(f"test suite failed: {summary(after.output)}\n{after.output}")
    if after.no_tests and not job.base.tests.no_tests:
        raise GateFailure("pytest collected no tests, but the baseline had some")
    kind_of(f).check_after(job, f, after)


def gate(job: Job, f: Finding) -> list[str]:
    """Raise GateFailure unless the change is safe to merge; return the changed paths."""
    paths = job.ws.changed()
    if not paths:
        raise GateFailure("the change is empty")
    kind_of(f).check_scope(job, f, paths)
    _check_no_new_lint(job, paths)
    _check_tests(job, f)
    return paths


def _branch_of(fingerprint: str) -> str:
    return "greenkeep/" + hashlib.sha1(fingerprint.encode()).hexdigest()[:10]


def _branch(f: Finding) -> str:
    return _branch_of(f.fingerprint)


@dataclass(frozen=True)
class Fix:
    """A gated change ready to commit, and the plan issue it closes (push mode only)."""

    finding: Finding
    change: Change
    paths: list[str]
    issue: int | None

    def describe(self) -> str:
        f, c = self.finding, self.change
        where = f"`{f.path}:{f.line}`" if f.line else f"`{f.path}`"
        lines = [
            f"Finding: `{f.rule}` at {where}: {f.message}",
            f"Patched by: `{c.model}` (prompt `{c.prompt_sha}`)"
            + (f", reviewed by: `{c.reviewer}`" if c.reviewer else ""),
            "Gate: " + kind_of(f).gate_note,
        ]
        if self.issue:
            lines.append(f"\nCloses #{self.issue}")
        return "\n".join(lines)


def commit(ws: Workspace, fix: Fix) -> str:
    branch = _branch(fix.finding)
    ws.git("checkout", "-q", "-B", branch)  # -B: a failed publish may have left it
    ws.git("add", "--", *fix.paths)
    title = shorten(
        f"{kind_of(fix.finding).commit_type(fix.finding)}: {fix.finding.title}",
        SUBJECT_MAX,
        placeholder="…",
    )
    ws.git("commit", "-q", "-m", title, "-m", fix.describe(), "-m", TRAILER)
    return branch


def _ensure_issue(job: Job, f: Finding) -> int | None:
    if not job.opts.push:
        return None
    issue = job.state.issue(job.ws.name, f.fingerprint)
    if issue is None:
        body = f"`{f.rule}` at `{f.path}`\n\n{f.message}\n\nFound by greenkeep."
        issue = github.open_issue(job.ws, f.title, body)
        job.state.set(job.ws.name, f.fingerprint, issue=issue)
    return issue


def _attempt(job: Job, f: Finding, feedback: str) -> tuple[Change, list[str]]:
    job.ws.reset()
    change = kind_of(f).produce(job, f, feedback)
    paths = gate(job, f)
    return _review(job, f, change), paths


def _review(job: Job, f: Finding, change: Change) -> Change:
    """The last, most expensive check: a second model reads the diff that passed the gate."""
    if change.deterministic:
        return change
    verdict = llm.review(f, job.ws.git("diff", "HEAD"), job.opts.review_model, job.ws.root)
    if not verdict.approve:
        raise GateFailure(f"reviewer ({verdict.model}) rejected the change: {verdict.reason}")
    return replace(change, reviewer=verdict.model)


def _record_failure(job: Job, f: Finding, reason: str) -> None:
    """Count the attempt; the last one parks the finding."""
    retries = kind_of(f).retries
    job.state.add_attempt(job.ws.name, f.fingerprint, last=not retries)
    n = job.state.attempts(job.ws.name, f.fingerprint)
    append(
        "failures",
        {
            "finding": f.title,
            "step": "attempt",
            "n": f"{n}/{MAX_ATTEMPTS if retries else 1}",
            "reason": reason,
        },
    )


def _escalate(job: Job, f: Finding, issue: int | None, reasons: list[str]) -> bool:
    """One try by the agent before greenkeep gives up (ADR 0004): it edits the clone itself,
    and its change passes the same gate and review. True once merged."""
    if not kind_of(f).escalates or _slots_spent(job):
        return False
    job.digest.escalated.append(f"{job.ws.name}: {f.title}")
    bump("escalations")
    try:
        job.ws.reset()
        prompt = llm.agent_prompt(f, kind_of(f).agent_note(job, f), reasons)
        reply = llm.agent(prompt, AGENT_MODEL, job.ws.root)
        job.ws.git("clean", "-fdxq", "--", *CACHES)
        if not job.ws.changed():
            said = (reply.text.strip().splitlines() or ["no reason given"])[-1]
            raise GateFailure(f"the agent changed nothing: {said}")
        paths = gate(job, f)
        change = _review(job, f, Change(paths, f"{reply.model} (agent)", reply.prompt_sha))
        _land(job, Fix(f, change, paths, issue))
        return True
    except ATTEMPT_FAILURES as exc:
        if llm.unavailable(exc):
            raise
        reason = clip(redact(str(exc), job.ws.secrets()))
        reasons.append(f"agent: {reason}")
        append("failures", {"finding": f.title, "step": "agent", "reason": reason})
        return False


def _slots_spent(job: Job) -> bool:
    return len(job.digest.escalated) >= MAX_ESCALATIONS


def _waits_for_agent(job: Job, f: Finding) -> bool:
    """Attempts used up, yet open: no agent slot was left for it (see `work`)."""
    return kind_of(f).escalates and waiting(job, f)


def _held(job: Job, f: Finding) -> bool:
    """Not worked this run, no model call: it waits for the agent and no slot is left."""
    return _slots_spent(job) and _waits_for_agent(job, f)


def _bug_held(job: Job) -> bool:
    """A hunted bug is held. It is no baseline finding, so only the state knows of it."""
    return _slots_spent(job) and any(
        r["repo"] == job.ws.name
        and r["fp"].startswith("bug:")
        and r["status"] == "open"
        and r["attempts"] >= MAX_ATTEMPTS
        and _bug_line_there(job.ws, r["fp"])
        for r in job.state.rows()
    )


def _bug_line_there(ws: Workspace, fp: str) -> bool:
    """A bug row outlives its code: it counts only while the line it names still reads so."""
    path, line, digest = fp.removeprefix("bug:").rsplit(":", 2)
    return (ws.root / path).is_file() and _digest(ws.read_line(path, int(line)).strip()) == digest


def _give_up(job: Job, f: Finding, issue: int | None, reasons: list[str]) -> None:
    """Parked for good until its file changes: nobody comes back to it (ADR 0004)."""
    job.digest.parked.append(f"{job.ws.name}: {f.title}" + (f" (issue #{issue})" if issue else ""))
    # a refused merge leaves the clone on the fix commit: park the base head, not that one
    job.ws.reset()
    if job.opts.push:  # the PR of a refused merge and its branch would hang for ever
        github.abandon(job.ws, _branch(f))
    job.state.set(job.ws.name, f.fingerprint, parked_head=job.ws.git("rev-parse", "HEAD").strip())
    if issue and github.give_up(job.ws, issue, reasons):
        job.state.set(job.ws.name, f.fingerprint, issue=None)


def _land(job: Job, fix: Fix) -> None:
    """Commit; in push mode also publish and merge. Records the merge either way."""
    # what greenkeep itself changed (a ticked plan item) goes in the same commit
    extra = kind_of(fix.finding).finish(job, fix.finding)
    branch = commit(job.ws, replace(fix, paths=[*fix.paths, *extra]))
    kind = kind_of(fix.finding)
    if job.opts.push and not kind.merges:  # the owner merges (ADR 0006)
        pr = github.publish(job.ws, branch, fix.finding.title, fix.describe(), merge_it=False)
        job.state.set(job.ws.name, fix.finding.fingerprint, status="proposed", pr=pr)
        append("proposed", {"finding": fix.finding.title, "model": fix.change.model, "pr": pr})
        return
    if job.opts.push:
        pr = github.publish(job.ws, branch, fix.finding.title, fix.describe())
        try:
            sha = github.merge_sha(job.ws, pr)
        except WorkspaceError:  # the PR is merged already: the revert check backfills the sha
            sha = ""
    else:
        pr, sha = None, job.ws.git("rev-parse", "HEAD").strip()
    job.state.set(job.ws.name, fix.finding.fingerprint, status="merged", pr=pr, sha=sha)
    append(
        "merged", {"finding": fix.finding.title, "model": fix.change.model, "pr": pr, "sha": sha}
    )
    job.digest.merged.append(f"{job.ws.name}: {fix.finding.title}" + (f" (PR #{pr})" if pr else ""))
    if not job.opts.push:
        log.info("%s", job.ws.git("show", "--stat", "--patch", "HEAD"))


def work(job: Job, f: Finding) -> bool:
    """Up to the remaining attempts on one finding; True once its fix is merged."""
    job.state.set(job.ws.name, f.fingerprint, title=f.title, url=github.web_url(job.ws.origin))
    issue = _ensure_issue(job, f)
    feedback, reasons = "", []
    while job.state.is_workable(job.ws.name, f.fingerprint):
        try:
            change, paths = _attempt(job, f, feedback)
            _land(job, Fix(f, change, paths, issue))
            return True
        except ATTEMPT_FAILURES as exc:
            if llm.unavailable(exc):
                raise
            feedback = clip(redact(str(exc), job.ws.secrets()))
            reasons.append(feedback)
            _record_failure(job, f, feedback)
            if _timed_out(exc):
                break  # up to 10 minutes each: the next attempt waits for tomorrow
    if job.state.status(job.ws.name, f.fingerprint) != "parked":
        return False
    if kind_of(f).escalates and _slots_spent(job):
        # the agent's slots are spent: no giving up before it had its try. The next run's one
        # patcher attempt parks it again, with a slot free. ponytail: heals and Dependabot
        # share the slots; reserve one for findings if they starve the queue
        job.ws.reset()
        job.state.set(job.ws.name, f.fingerprint, status="open")
        return False
    if _escalate(job, f, issue, reasons):
        return True
    _give_up(job, f, issue, reasons)
    return False


def _timed_out(exc: Exception) -> bool:
    """Out of time, turns or budget: the same call at once would run out the same way."""
    text = str(exc)
    return isinstance(exc, TimeoutError) or "timed out after" in text or "claude stopped:" in text


def clip(text: str) -> str:
    """Keep the one-line reason (first line) and the end of long output (the traceback)."""
    if len(text) <= FEEDBACK_CHARS:
        return text
    return text.splitlines()[0] + "\n…\n" + text[-FEEDBACK_CHARS:]


def redact(text: str, secrets: list[str]) -> str:
    """Mask .env values: failure text goes to the LLM and, in short, to a public issue."""
    for value in secrets:
        text = text.replace(value, "***")
    return text


def _candidates(job: Job) -> list[Finding]:
    # one owner-merged PR at a time per repo: ticks collide in PLAN.md, no batch of PRs
    waiting = bool(job.state.proposed(job.ws.name))
    return [
        f
        for f in job.base.findings
        if job.state.is_workable(job.ws.name, f.fingerprint)
        and not (waiting and not kind_of(f).merges)
        and not is_vendored(job.ws.root, f.path)
        and kind_of(f).attemptable(job, f)
    ]


def _within_budget(job: Job, f: Finding) -> bool:
    return kind_of(f).exempt_from_budget or job.state.merged_today() < job.opts.budget


def _hunted(job: Job, enabled: bool) -> list[Finding]:
    """Bug hunt, once no plan item or bug is left and the budget can still take a fix."""
    if not enabled or job.state.merged_today() >= job.opts.budget:
        return []
    try:
        return hunt.hunt(job)
    except ATTEMPT_FAILURES as exc:
        if llm.unavailable(exc):
            raise
        append("failures", {"step": "hunt", "reason": str(exc)})
        return []


def _ordered(job: Job, hunting: bool) -> list[Finding]:
    """Plan items, then bugs (urgent lint, hunted), then missing tests, then the rest.
    The candidates are already in that order; the hunt fills the gap when none of them is
    a plan item or a bug, so it goes ahead of the tests and style ones. A bug waiting for an
    agent slot is still a bug left: no new hunt."""
    found = _candidates(job)
    if any(kind_of(f).priority(f) <= BUGS for f in found) or (hunting and _bug_held(job)):
        return found
    return [*_hunted(job, hunting), *found]


def _work_repo(job: Job, hunting: bool = False) -> None:
    # ponytail: the order holds inside one repo only; the budget is shared, so a style fix in
    # an early repo can still take it before a plan item in a later one. Upgrade path: two
    # passes over the repos (plan items and bugs first, the rest after)
    ordered = _ordered(job, hunting)
    held = [f for f in ordered if _held(job, f)]
    candidates = [f for f in ordered if f not in held][:MAX_FINDINGS_PER_REPO]
    parked_in_a_row, waiting_in_a_row, worked = 0, 0, False
    parked_claims = sum(f.kind in CLAIM_KINDS for f in held)
    for f in candidates:
        if f.kind in CLAIM_KINDS and parked_claims >= MAX_PARKED_CLAIMS:
            continue  # no cool-down for it, but a hunt that always parks must not cost every run
        if _held(job, f) or not _within_budget(job, f):  # an agent above may take the last slot
            continue  # a later finding may still be budget-exempt (security)
        worked = True
        bump("worked")
        if work(job, f):
            # ponytail: one merge per repo per run, the baseline is stale after it;
            # re-run the baseline here if one fix per repo per day proves too slow
            return
        waits = _waits_for_agent(job, f)  # as good as parked: it failed every attempt
        if not waits and job.state.status(job.ws.name, f.fingerprint) != "parked":
            continue  # timed out: it waits for the next run, the repo is not to blame
        if f.kind in CLAIM_KINDS:
            # a park says the claim was wrong, not that the repo is broken: it neither counts
            # toward the cool-down nor resets the count, or hunted bugs and plan items, which
            # now go first, would keep the repo's tests waiting a week
            parked_claims += 1
            continue
        parked_in_a_row += 1
        waiting_in_a_row += waits
        if parked_in_a_row >= MAX_PARKED_IN_A_ROW:
            if waiting_in_a_row:
                return  # enough for this run; a cool-down would hold the agent's queue a week
            # the repo, not the findings, is likely the problem: stop paying for it
            until = job.state.cool_down(
                job.ws.name, job.ws.git("rev-parse", "HEAD").strip(), tool_head()
            )
            job.digest.problems.append(
                f"{job.ws.name}: {parked_in_a_row} findings parked "
                f"in a row, cool-down until {until}"
            )
            return
    _note_parked_hunt(job, candidates)
    if not worked:
        _note_idle(job, candidates, bool(held) or (hunting and _bug_held(job)))


def _note_idle(job: Job, candidates: list[Finding], held: bool) -> None:
    """Why nothing was worked: the budget, findings waiting for the agent, or nothing to do."""
    if any(not _within_budget(job, f) for f in candidates):
        job.digest.waiting.append(job.ws.name)
    elif held:
        job.digest.problems.append(
            f"{job.ws.name}: findings wait for an agent slot, the next run tries again"
        )
    else:
        job.digest.clean += 1


def _note_parked_hunt(job: Job, candidates: list[Finding]) -> None:
    """A hunt whose every bug ended parked found nothing fixable: it counts as an empty hunt
    of its module, so an unchanged module is left alone after EMPTY_HUNTS of them."""
    bugs = [f for f in candidates if f.kind == "bug"]
    if bugs and all(job.state.status(job.ws.name, f.fingerprint) == "parked" for f in bugs):
        hunt.record_empty_hunt(job, bugs[0].path)


def _cooling(target: Target, state: State) -> bool:
    """In cool-down, unless it ran out or the repo or greenkeep changed since it began."""
    cd = state.cool_down_of(target.name)
    if cd is None:
        return False
    head = remote_head(target)
    if date.today() < cd.until and head in ("", cd.repo_head) and tool_head() == cd.tool_head:
        return True
    add(cooldown_lifted=True)
    state.lift_cool_down(target.name)
    return False


def _tell_owner(ws: Workspace, state: State, digest: Digest) -> None:
    """What only the owner can settle goes in the digest once, not every day: `Digest.told`
    is marked in the state after the digest was delivered."""
    for note in ready.owner_notes(ws.root):
        key = f"told:{ws.name}:{note}"
        if not state.mark(key):
            digest.owner.append(f"{ws.name}: {note}")
            digest.new_notes = True
            digest.told.append(key)


def _tell_proposed(ws: Workspace, state: State, digest: Digest) -> None:
    """A plan PR waiting for the owner's merge is said once, the day it is opened."""
    for _, pr, title in state.proposed(ws.name):
        key = f"told:{ws.name}:PR #{pr} waits for your merge"
        if not state.mark(key):
            digest.owner.append(f"{ws.name}: PR #{pr} waits for your merge: {title}")
            digest.new_notes = True
            digest.told.append(key)


def run_repo(target: Target, opts: Options, state: State, digest: Digest) -> None:
    """One repo's run: the unit of work, one wide event."""
    with wide("repo_run", ref=f"{RUN_ID}:{target.name}", repo=target.name, push=opts.push) as ev:
        n_merged, n_parked = len(digest.merged), len(digest.parked)
        ev["cooling"] = cooling = _cooling(target, state)
        if cooling:
            digest.cooling += 1
        ws = clone(target)
        register_log_secrets(*ws.secrets())  # the clone's .env values, by value
        digest.reached += 1
        if github.ci_not_started(ws, ws.git("rev-parse", "HEAD").strip()):
            digest.billing.append(ws.name)  # greenkeep's gate is then the only check its merges get
        try:
            _tend(ws, target, cooling, opts, state, digest)
        finally:
            ev["repo_head"] = ws.git("rev-parse", "--short", "HEAD").strip()
            if not opts.keep:
                discard(ws)
        ev["merged_n"] = len(digest.merged) - n_merged
        ev["parked_n"] = len(digest.parked) - n_parked
        ev.setdefault(
            "outcome", "merged" if ev["merged_n"] else "parked" if ev["parked_n"] else "ok"
        )


def _red_baseline(name: str, healed: str, digest: Digest) -> None:
    """Only the owner can fix a red suite the heal tried or cannot try (a hang); no slot
    this run or a crash passes with the next run."""
    if healed == repair.NO_SLOT:
        digest.problems.append(
            f"{name}: baseline tests are red; no agent slot left, the next run tries a heal"
        )
    elif healed == repair.CRASHED:
        digest.problems.append(
            f"{name}: baseline tests crashed or were killed (out of memory?) in a clean clone; "
            "the next run tries again"
        )
    elif healed == repair.HUNG:
        digest.owner.append(f"{name}: baseline tests are red and hang, so they cannot be healed")
    else:
        digest.owner.append(
            f"{name}: baseline tests are red in a clean clone, and the heal did not fix them"
        )


def _tend(
    ws: Workspace, target: Target, cooling: bool, opts: Options, state: State, digest: Digest
) -> None:
    if reverted := reverts.check(ws, state, push=opts.push):
        # the gate let something wrong through here: leave the repo alone for a while
        until = state.cool_down(ws.name, remote_head(target), tool_head())
        digest.problems += [f"{line}, cool-down until {until}" for line in reverted]
        digest.new_notes = True  # a revert is said once too: the digest must not be dropped
        return
    sync(ws)
    tests = baseline_tests(ws)
    if not tests.ok:
        healed = repair.heal(ws, tests, opts, state, digest)
        if healed == repair.MERGED:
            return  # the next run works the repo on a green suite
        add(outcome="baseline_red", tests_tail=tests.output[-FEEDBACK_CHARS:])
        _red_baseline(ws.name, healed, digest)
        return
    if opts.push:
        github.ensure_labels(ws)
    base = baseline(ws, tests)
    revive_parked(Job(ws, base, opts, state, digest))
    _upkeep(Job(ws, base, opts, state, digest))
    if cooling:  # security fixes and Dependabot do not wait out a cool-down
        base = replace(base, findings=[f for f in base.findings if kind_of(f).exempt_from_budget])
    if base.findings or not cooling:
        _work_repo(Job(ws, base, opts, state, digest), target.hunt and not cooling)
    if opts.push:
        _tell_proposed(ws, state, digest)
    dependabot.merge_safe(ws, opts, state, digest, base.tests.cov)  # greenkeep's own fixes go first


def _upkeep(job: Job) -> None:
    """Close the issues of what is gone and tell the owner what only they can settle."""
    if not job.opts.push:  # a dry run tells, but does not remember it told
        job.digest.owner += [f"{job.ws.name}: {note}" for note in ready.owner_notes(job.ws.root)]
        return
    settle_proposals(job)
    close_vanished(job)
    close_parked(job)
    _tell_owner(job.ws, job.state, job.digest)
