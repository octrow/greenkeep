# Logic map

How one run of greenkeep turns the tended repos into merged fix PRs and a Telegram digest.
The map describes the code as it is today, step by step.
Each step says what it decides, where the flow branches, and which module does it.

Read `CONTEXT.md` first for the terms (tended repo, finding, gate, attempt, parked, budget).
Known gaps and fixes in progress are in `PLAN.md`.

Rule: if you change a step or a branch, update this file in the same commit.
A step with a `Proved:` line has a Lean model: changing the step means revisiting its statements and `lean/Frozen.lean`, with the author's consent.
`tests/test_logic_map.py` checks that every `Module:` line points to a real module and every `Proved:` path exists.
The Russian mirror is `docs/logic-map.ru.md`; this file is the source of truth.

## The flow at a glance

```
systemd timer (hourly) / CLI / dashboard button
  │
  ├─ 1  Pause .............. is ~/.config/greenkeep/PAUSE there?
  ├─ 2  Once a day ......... did a scheduled run already finish today (boost: ignored)?
  ├─ 3  Sweep .............. which leftover clones are older than a day?
  ├─ 4  Targets ............ which repos, which budget, is a boost on?
  ├─ 5  Options ............ which models write, review and plan?
  ├─ 6  Repo order ......... Focus first, then last run's unreached, then the least recently merged
  │   per repo:
  ├─ 7  Cool-down .......... resting after two parked findings? → security and Dependabot only
  ├─ 8  Clone .............. fresh clone; boost adds extra ruff rules
  ├─ 9  Revert check ....... a greenkeep merge reverted, or CI on main red after it? → revert, cool-down
  ├─ 10 Baseline tests ..... is the suite green in a clean clone, and what does it cover? red → agent
  ├─ 11 Findings ........... ruff, coverage, pip-audit, outdated, readiness, PLAN.md items
  ├─ 12 Owner notes ........ what only the owner can settle (license, README)
  ├─ 13 Work order ......... security, plan items, lint bugs, tests, upgrades, readiness, style
  ├─ 14 Candidates ......... workable, not vendored, attemptable; first 10
  ├─ 15 Bug hunt ........... only when no plan item or bug is a candidate; its bugs go first
  │   per candidate, until one merges:
  ├─ 16 Budget ............. does the day's budget still allow it?
  ├─ 17 Plan issue ......... open one GitHub issue per finding (push only)
  ├─ 18 Produce ............ ruff --fix, uv lock, a template, or Claude (with an Opus plan)
  ├─ 19 Gate ............... scope, no suppressions, no new lint, suite green, kind check
  ├─ 20 Review ............. Opus reads the diff in the clone (LLM changes only)
  ├─ 21 Land ............... commit, push, PR, squash-merge
  ├─ 22 Failure ............ count the attempt, park, agent, give up, cool the repo down
  │   after the repo's own work:
  ├─ 23 Dependabot ......... merge its PRs on a green local suite; red → agent
  │
  ├─ 24 Run-level stops .... Claude unavailable, a broken repo
  └─ 25 Digest ............. Telegram text; mark the day done
  │
merged PRs on GitHub, issues, state.db, the digest
```

The dashboard (`greenkeep-ui`) never enters the main path: it reads state.db and the log, deletes PAUSE, and starts a dry run.

## Where the flow splits by finding kind

One registry decides most of it: `kinds.KINDS` maps `Finding.kind` to a `Kind` with priority, produce, scope and after-checks.
A few splits live outside the registry, decided by rule-code prefixes and fingerprint prefixes.

| Kind / variant | Switched on by | Steps it changes | What changes |
|---|---|---|---|
| `vuln` | pip-audit finds a fixed release for every advisory | 13, 16, 18, 19, 22 | first in order; budget-exempt; `uv lock --upgrade-package`; only `uv.lock` may change; parks on first failure |
| `outdated` | `uv tree --outdated`, no Dependabot for uv/pip | 11, 13, 14, 18, 22 | after tests in order; needs the budget; skipped below 60% total coverage; `uv lock`; parks on first failure |
| `ruff` S/F/B (rank ≤ 2) | rule-code letter prefix | 13, 21 | ordered as bugs; commit type `fix` |
| `ruff` other | rule-code prefix | 13 | style, last; commit type `chore` |
| `ruff` safe-fixable, any rank | ruff's `fix.applicability == "safe"` | 18, 20 | `ruff --fix`, no LLM, no review |
| `ruff` C901/PLR0912/PLR0915 | `kinds.HARD_RULES` | 18 | boost: Opus plans first |
| `untested` | module < 50% covered, ≥ 5 statements | 14, 18, 19 | new test file only, within a line budget; coverage must grow; boost: Opus plans |
| `ready` | readiness check fails | 18, 19 | template fix for readme-field/urls/ci-badge, Claude for words; one file, one `[project]` field |
| `plan` | an open PLAN.md item names a tracked `.py` file | 11, 13, 14, 18, 19, 21 | right after security; fixed like a bug (test first, hard); line or file must be covered; `PLAN.md` may not be edited by the change, greenkeep ticks the item in the same commit |
| `bug` | the hunt (step 15) | 14, 18, 19 | skips step 14; source fix plus an added test that fails on the unfixed code; boost: Opus plans |
| boost | `boost_until` in the future | 2, 4, 5, 8, 15 | hourly runs, budget 15, extra ruff rules, `hunt` on for every repo, Opus planner |

Examples:
- `F401` in a covered line → step 18 `ruff --fix`, no review; commit `fix: F401: …`, PR titled `F401: …`.
- `SIM103` during a boost → Claude patch, gate, Opus review; a changed line the tests never ran fails the gate.
- `vuln:certifi:PYSEC-…` with the budget spent → still worked, merged, not counted.

Budget exemption is read twice: `Kind.exempt_from_budget` and `state.BUDGET_FREE` (`vuln:`) in `State.merged_today`; `state` cannot import `kinds`, so a test keeps them equal.

Module: `kinds`, `findings`, `state`

## Entry points

All entry points call `cli.main`. They differ in defaults.

| Entry | Repos | Push | Budget | Boost | Notes |
|---|---|---|---|---|---|
| systemd `greenkeep.service`, hourly timer | config | yes | config (defaults 3, weekend 1, boost 15) | from config | runs `greenkeep --push`: a scheduled run |
| CLI `greenkeep --push` | config | yes | config | from config | also a scheduled run: once-a-day guard, `record_run` |
| CLI `greenkeep` | config | no (dry run) | config | from config | see "Dry run" below |
| CLI `greenkeep owner/name …` | named; config entry kept if listed | flag | `--budget` or the config's; **3** if the config does not load | from config, if it loads | no once-a-day guard; push mode counts today's merges of every repo against the budget |
| CLI `greenkeep --boost HH:MM [--budget N]` | none | no run here | n/a | writes the BOOST file | step 0 |
| CLI `greenkeep --stop` | none | no run here | n/a | leaves BOOST alone | step 0 |
| dashboard "Dry run now" | config | no | config | from config | `uv run --project <checkout> greenkeep`; does nothing while PAUSE exists |
| dashboard "Run with options…" | dialog (empty: config) | dialog switch (a push asks for confirmation first) | dialog (empty: config) | from config | the same command with the CLI flags; models prefilled with the CLI defaults; `--keep` is a checkbox; push with no repos is a scheduled run: after the day's run it exits with a DEBUG line only, so the dialog shows a notice for it (#26) |

Dry run: an in-memory state, so it starts with no merges, attempts, cool-downs, hunt, heal or Dependabot marks, or reverts, and may "merge" a full budget whatever the real day did; it never writes state.db.
It still spends the subscription (patcher, planner, review, hunt, and the agent for escalations and heal), sweeps old clones, clones and syncs, calls PyPI, pip-audit, `gh api` (CI checks) and `gh pr list`, and writes the shared log.

`--model` (default `claude-sonnet-5-6`) writes patches, README and description text, and hunts; `--review-model` (default `claude-opus-5-6`) reviews, doubts hunt claims and, in a boost, plans.
Every Claude call is `claude -p` with no user settings; all but the agent's (step 22) get read-only tools `Read,Grep,Glob`. Without `login_hours` in the config, or inside them (local time, whole hours within one week), it is direct and the account Claude Code is logged in to pays; outside them it goes through `omniroute run claude` with the model as `claude/<model>`, so OmniRoute's `claude` connection pays (`llm.on_login`).

Module: `cli`, `ui`, `config`

## Steps

### 0. Start now, stop now

Decides: nothing about a run; it is the owner's switch for the scheduled run, outside the flow. `--boost` and `--stop` stand alone: with each other, repos or `--push` → argparse error.
Branches:
- `--boost HH:MM [--budget N]` → the next such time (local time of this shell, or the offset typed: `02:59+05:00`; today if still ahead, else tomorrow; a boost over 23 hours long prints a warning) and the budget (`--budget`, else the config's `boost_budget`, else 15) go into `~/.config/greenkeep/BOOST` as one line, `<ISO time with offset> <budget>`; PAUSE is removed if there; `systemctl --user start --no-block greenkeep.service` starts the scheduled run at once. greenkeep does not run in this process and takes no lock. The file is written atomically. A scheduled run reads BOOST in `config.load`: its time still ahead overrides `boost_until` and `boost_budget` of config.toml (which greenkeep never rewrites); an expired file is ignored, an unreadable one is ignored with a warning;
- `--stop` → PAUSE is created first (or the hourly timer would start the run again), then `systemctl --user stop greenkeep.service` (waits until stopped); BOOST stays (it expires by itself); one line says how to resume: remove PAUSE or run `--boost`.
Fails: systemctl missing or failing → the command to run by hand on stderr, exit 1; the files stay as written.
A `--stop` sends SIGTERM to a run that may be anywhere; what the next run does is in step 21 ("Killed in the middle").
Module: `cli`, `config`

### 1. Pause

Decides: whether this run does anything at all.
Branches:
- `~/.config/greenkeep/PAUSE` exists → log "paused", exit 0, no digest;
- `--push` while another `--push` run holds `~/.local/share/greenkeep/run.lock` (`flock`, `msvcrt.locking` on Windows; held for the whole run) → log a warning, exit 0, no digest; a dry run takes no lock;
- otherwise → go on.
Only the owner writes the file (`--stop` does it for them); the owner, `--boost` or the dashboard deletes it. greenkeep never pauses itself (ADR 0004): a bad merge cools its repo down instead (step 9).
Module: `cli`, `config`

### 2. Once a day

Decides: whether a scheduled run already did today's work.
Branches:
- scheduled (`--push`, no repos named) and mark `run` = today and no boost → exit 0;
- a boost is on → run every hour regardless;
- named repos or a dry run → never skipped.
The mark holds the date the run started, the same date the guard checks.
Fails: a broken config during the boost check → treated as no boost.
Module: `cli`, `state`

### 3. Sweep

Decides: which clones in `~/.cache/greenkeep/run-*` are left over from a killed run.
Branches: mtime older than 24 h → removed; others kept (another run may own them).
Side effect: runs in dry runs too.
Module: `workspace`

### 4. Targets

Decides: the repo list and the day's merge budget.
In: argv, `config.toml`. Out: `list[Target]`, budget.
Branches:
- repos named → those, with their config entry (test root, hunt) if listed; budget `--budget`, else the config's `budget_at(now)`, else 3 if the config does not load;
- none named → config `repos`; budget `--budget` or `budget_at(now)`;
- boost (`now < boost_until`, named repos too when the config loads) → every target gets `hunt=True, boost=True`; budget `boost_budget` (15);
- weekday ≥ Saturday → `weekend_budget` (1); else `budget` (3).
Fails: missing or bad config with no repos named (with repos named it is ignored) → `ConfigError`, exit 1; push → a one-line digest once a day (mark `config-error`, set once it was delivered); `boost_until` without an offset is a config error.
Module: `cli`, `config`

### 5. Options

Decides: which model writes, reviews and plans.
Branches: boost → `planner = review_model` (Opus plans hard changes, step 18); else no planner.
The boost is read from the config again here, also for named-repo runs.
Module: `cli`, `core`

### 6. Repo order

Decides: which repos get the budget first.
Order: Focus repos first, then the repos the last run did not reach (mark `unreached`), then by `last_merge` ascending (never merged first).
A spent budget still visits every repo: security findings and Dependabot merges do not need it.
A cooling repo still gets security fixes and Dependabot merges (step 7).
Module: `cli`, `state`

### 7. Cool-down

Decides: whether the repo gets its full run or only what cannot wait.
Branches:
- no cool-down mark → work it;
- `today < until` and origin HEAD unchanged (or unreachable) and greenkeep's own HEAD unchanged → count "in cool-down", clone it anyway: only budget-exempt findings (`vuln`) are worked, no hunt, then Dependabot (step 23);
- otherwise → lift the mark, work it.
A cooling repo still gets the revert check (step 9), heal on a red suite (step 10), revival and issue closing (step 17).
Cost: one `git ls-remote` per cooling repo, plus the clone, sync and baseline suite.
Module: `run`, `state`, `workspace`

### 8. Clone

Decides: the throwaway workspace the run may change.
In: `Target`. Out: `Workspace`.
Branches:
- local checkout → its `origin` URL, `--reference-if-able` the checkout, copy its `.env`;
- `owner/name` → clone `https://github.com/owner/name.git`;
- boost → `extra_rules` = C901, PLR0912, PLR0915, SIM, PERF, UP, RUF (minus RUF001-003, RUF100) for every ruff call in this repo, the no-new-lint check included, except on files the change adds (step 19).
Fails: no origin or clone error → `WorkspaceError`, the repo is a problem line (step 24).
The owner's checkout is never written.
CI check (GitHub origin): the first failed check run on the clone's HEAD finished within 3 days (`BILLING_FRESH`: minutes come back with the new month, CI reruns only on a commit) and has the annotation "spending limit" → the repo joins the digest's billing line (GitHub did not start CI, greenkeep's gate is the only check); a gh error → nothing.
Module: `workspace`, `config`, `github`

### 9. Revert check

Decides: whether the gate let something wrong through.
Branches:
- a commit on the base branch says "This reverts commit <sha>" for a recorded greenkeep merge → mark it `reverted`;
- a merge from the last 3 days (`CI_WATCH`) whose commit has a failed check run, while the commit before it has none (no CI run there counts the same) and GitHub did start CI (not billing) → push: `git revert` it (`-m 1` for a merge commit, which an owner's merge of a plan PR can be) on `greenkeep/revert-<sha>`, publish and merge that PR (no model), mark it `reverted`; dry run: a "would revert" line only; such a red merge that is no longer on the base branch (force-push), or whose `git revert` changes nothing (undone without the "This reverts commit" text) → no PR, mark it `reverted`;
- a merge without a stored sha (push) → fetch it from GitHub first (backfill);
- any of the above → one digest problem line each, cool-down of the repo from its remote HEAD (ends early on the next commit or a greenkeep update), the repo is not worked this run. A `reverted` finding is never tried again.
CI still running, or red only because the commit before was red too → nothing; the next run looks again.
Only merges stored as `finding` rows (step 21) are watched and recognised as reverted; the heal commit (step 10), adapted Dependabot PRs and plain Dependabot merges (step 23) are not, by decision: a red main after them is the owner's to read (#22, decided: no auto-revert of merges nobody reviewed).
Fails: the revert conflicts with later commits → `WorkspaceError`, a problem line (step 24); the next run tries again while the merge is in the 3 days.
Dry run: the in-memory state has no merges, so the check never fires.
Module: `reverts`, `state`, `github`

### 10. Baseline tests

Decides: whether the repo can be worked on, and the coverage every gate compares against.
In: clone. Out: `TestRun` (ok, coverage JSON, output, no_tests).
Branches:
- no `pyproject.toml` → `WorkspaceError` (revival is not built);
- `uv sync --all-extras --all-packages`; a test root with its own pyproject syncs there too;
- suite crashed (`Fatal Python error`, a flaky segfault in Qt tests; or killed by SIGKILL, exit 137 or -9: the unit's `MemoryMax`) → run once more; the log keeps the crash header and the repo's own frames, not library frames;
- suite red or hangs 30 min, not a crash, a red output with a test count (a hung suite has none: not healed, #27), this HEAD not tried before (mark `heal:<repo>`) and an agent slot left (`MAX_ESCALATIONS`, shared with step 22) → the agent (step 22's model, tools and cleanup) gets the end of the red output. Gate (`repair`): a change exists, no suppressions, no new lint in the changed files, full suite green with at least as many passing tests as passed plus failed before (no deleted or skipped test), the reviewer approves. Passed → commit "fix: make the test suite green again" on `greenkeep/heal-<head>`, publish and merge (push), "Merged" line, the repo stops here and the next run works it green; a refused merge → the PR is closed and its branch deleted (push), the clone goes back to the base branch, the repo falls through (#25). Failed (not unavailable) → HEAD marked, fall through; the mark is set only once the merge returned or failed, so a run killed while the merge waited tries again and reuses the open PR (`heal` says why it did not merge: merged, failed, hung, no slot, crashed);
- suite still red → the repo stops here, and the line depends on why: the heal tried and failed (here or on an earlier run of this HEAD) → "Needs you" "baseline tests are red in a clean clone, and the heal did not fix them"; a hang → "Needs you" "baseline tests are red and hang"; no agent slot left this run, or the suite crashed or was killed → "Problems" (the next run tries) (no Dependabot either);
- exit 5 (no tests) → green; coverage still reports never-imported modules at 0% (`--source=.`), which yields `untested` findings.
Coverage: `coverage run --source=. --omit=tests/*,.venv/*`, pytest-cov and xdist options dropped from the repo's addopts.
Module: `run`, `workspace`, `repair`

### 11. Findings

Decides: the full list of problems in the repo.
In: clone, baseline. Out: `Baseline` (tests, lint fingerprints, ordered findings).
Push mode first: `gh label create greenkeep / greenkeep-gave-up --force` (fails on a non-GitHub origin).
Sources:
- ruff JSON with the repo's own config (+ boost rules); fingerprint `ruff:<code>:<path>:<digest of the line text>`, no line number; identical lines in a file get `#1`, `#2`… in line order, the first keeps the plain one; the last line of ruff's range is kept (`end_line`);
- `untested`: modules < 50% covered with ≥ 5 statements, if coverage measured anything or there are no tests; test code is never a target (`gate.is_test_path`: a `tests`/`test` folder or a variant like `tests_e2e`, `integration_tests`, a `test_*.py` file, `conftest.py`);
- `vuln`: `uv export` → `pip-audit`, only with a tracked `uv.lock`; target = lowest version fixing every advisory that has a fixed release, same line preferred; advisories with none go to the message ("no fix yet"); fingerprint holds the fixable advisory ids;
- `outdated`: also only with a tracked `uv.lock`; `uv tree --outdated --depth 1` + PyPI, newest stable on the same major (minor for 0.x) that the specifiers in `pyproject.toml` and its uv workspace members allow (an `==` pin → no finding); skipped when `.github/dependabot.yml` (not `.yaml`) has a `uv`/`pip` ecosystem;
- `plan`: open `- [ ]` items of `PLAN.md` (else `docs/PLAN.md`) in the tended repo, only under a heading that starts with the bugs word (`Bugs`, `Known bugs`, `Open bugs`, `Баги`; `Debugging notes` and `Ideas (not bugs)` do not count), at any level, up to the next heading of any level (ATX or setext), outside code fences and HTML comment blocks, whose first backticked token, minus a `:line`, `:line-line`, `:~line` or `:line,line` suffix (the line is the first number), names a tracked non-test `.py` file: exactly, else a path tail or basename that exactly one tracked `.py` file ends with (judged over all files, tests included, then a test file is rejected; a rejected or ambiguous token is passed over, the next token may match). One tick must mean one fixed bug: an item with `✅`, with tokens naming two or more files, or with more than one `#N` is skipped; fingerprint `plan:<digest of the whitespace-normalised item text>`, so a reworded item is a new finding; items with «владел», «вопрос», «не подтвержд», owner, question or unconfirmed, not confirmed, risk, риск, harmless, безвред, recheck, false positive are the owner's or marked harmless and skipped. Tables and numbered lists are not parsed (`plan`). The file is read and ticked as bytes (a line is decoded only to match it), so the tick changes only the `[ ]` of its line (to `[x] ✅ <date>`) and every other byte survives;
- `ready`: pyproject `description`/`readme`/`urls`, README install/usage heading (a usage heading may also say Run, Running, Use or Using; a code block that imports or runs the package, install lines aside, counts as usage), CI badge.
Fails: PyPI errors → no target, no finding; empty pip-audit output → no `vuln` findings, no log line; `uv export`/`uv tree` failure or non-JSON pip-audit output → the repo is a problem line (no fixes, no Dependabot).
Module: `run`, `core`, `findings`, `deps`, `ready`, `plan`, `workspace`

### 12. Owner notes

Decides: what goes to the owner once instead of becoming a finding.
Notes: no LICENSE-like file; no `README.md`.
Branches: push → once per note (mark `told:<repo>:<note>`, kept in `Digest.told` and set only after the digest was delivered: a killed run or a failed Telegram says it again next run); dry run → every time.
After the repo's work (push), each `proposed` plan PR is said once the same way: "<repo>: PR #N waits for your merge: <title>" in "Needs you", and `new_notes` is set.
Module: `run`, `ready`

### 13. Work order

Decides: which finding is tried first.
Order by kind priority: security (vuln) → plan items → lint bugs (ruff S/F/B) and hunted bugs → untested → outdated → readiness → lint style. Stable inside a kind; ruff is pre-sorted S, F, B, then C/PLR, other, E, W.
Rank uses the whole letter prefix: `SIM` is not `S`.
Module: `kinds`, `findings`

### 14. Candidates

Decides: what this repo may work on now.
Kept: state `open` or unseen; not vendored (vendor dir or a `VENDORED.md` above it); `attemptable`:
- ruff: every line from the finding's first to its last could pass the coverage rule; for C901/PLR0912/PLR0915 the last line is the function's end (`ast`); always in test files;
- untested: no test file at the target path yet, fewer than 3 failed `untested:` findings (parked, or `open` with attempts used up and waiting for an agent slot) the baseline still reports in the repo (`MAX_PARKED_TESTS`; a module tested or deleted since does not count; a waiting finding is itself never blocked by the cap), no database/broker client import, and no import of a package that only a non-test optional extra of the nearest `pyproject.toml` installs (`dev`/`test` extras and the `dev` group count as installed);
- plan: with a line, that line could pass the coverage rule; without one, the file has some coverage (an item on uncovered code only burns attempts; it becomes workable once tests cover it);
- outdated: suite exists and total coverage ≥ 60%;
- vuln, ready: always.
Cut: the first 10, applied to the list that includes the hunted bugs (step 15).
Module: `run`, `kinds`, `gate`, `findings`

### 15. Bug hunt

Decides: whether to look for bugs, and in which module.
Branches:
- a security, plan item, urgent-lint or other bug-priority candidate exists, or `hunt` off, or budget spent → no hunt;
- both agent slots of this run are spent and a hunted bug of the repo waits for one (step 22; its line still reads as its fingerprint says, else the bug no longer counts) → no hunt: it is still a bug left;
- else (also when only tests, upgrades, readiness or style candidates exist) pick the biggest module ≥ 50% covered, ≥ 5 statements, not hunted empty twice as it is now (mark `hunt:<repo>:<path>` = sha + count).
Hunter (`--model`, 5 min) gets the module and the lines no test runs, claims ≤ 3 bugs as JSON; Skeptic (`--review-model`) keeps what it cannot refute; each kept claim on a real line that could pass the coverage rule (on a `def` line, the line after it too: the body must have run) is a `bug` finding. The hunted bugs go in front of the missing-tests and style candidates, so under a boost, where style lint always exists, the hunt still runs. The order holds inside one repo: the budget is shared, so a style fix in an early repo can still take it before a plan item in a later one.
Fails: timeout, CLI error or unreadable JSON → warning, no findings, module not marked; Claude unavailable (`llm.unavailable`) → raised (step 24).
Module: `hunt`, `llm`, `run`

### 16. Budget

Decides: whether this candidate may be worked today.
Branches: `vuln` → always; else `merged_today` (all repos, local day) `< budget`; over → skip, the repo may end in "waiting for budget".
Module: `run`, `kinds`, `state`

### 17. Plan issue

Decides: the public record for the finding.
Branches: push and no issue in state → `gh issue create` with label `greenkeep`; else reuse; dry run → none.
Closing (push, right after the baseline, before the cool-down filter): an open or parked finding with an issue that the baseline no longer reports → `gh issue close` with a comment, the issue is cleared in state; a merged PR of its branch (a killed run) is recorded as the finding's merge (a failed `gh` call leaves the finding and its issue alone this run; a failed sha lookup stores an empty sha, which step 9 backfills); otherwise the open PR, if a killed run left one, is closed and the branch deleted. Outside a boost, a finding only the boost rules report (the repo's config does not select them) is closed too, with its own comment: it is not worked until the next boost; the finding stays in state and gets a new issue then. A `plan:` finding comes from the baseline, so it is closed once its item is ticked, removed or reworded. Kept: `bug:` (never in a baseline); `untested:` when coverage was not measured; `vuln:`/`outdated:` unless the same package has a newer finding (a failed pip-audit or PyPI call reports nothing). Otherwise the merged PR's "Closes #N" closes it. A `proposed` finding is settled the same way: its PR merged by the owner → `merged` with PR and sha; the item vanished with the PR open → the PR is closed, the branch deleted and the finding is `parked`. A `proposed` finding the baseline still reports whose PR the owner closed unmerged → `parked` (one `gh pr view` of the recorded PR per proposed finding, parked only on `CLOSED`; a failed call changes nothing this run; rewording the item brings it back). One whose PR is `MERGED` while its item is still open (reverted before this run, or the item is there twice) → `merged` with PR and sha, so other `plan` items go on and step 9 sees the revert next run (`settle_proposals`.
Then a parked finding whose issue is still open (parked before ADR 0004, or its closing failed) → label `greenkeep-gave-up`, `gh issue close` with a comment, the issue is cleared, the finding stays parked (`close_parked`).

Before closing (push and dry run): a parked finding the baseline still reports, whose file a commit changed since the HEAD it was parked at (`git diff --quiet <parked_head> HEAD -- <path>` exits 1) → status `open`, attempts 0 (`revive_parked`). A finding parked before heads were kept is stamped with today's HEAD. A head missing from the clone (exit 128) → stays parked.
Module: `run`, `github`, `state`

### 18. Produce

Decides: the change for one attempt, made after `git reset --hard` + `clean -fdx` (keeps `.env`, `.venv`).
Branches by kind:
- ruff, safe-fixable, first attempt of this run → `ruff --fix --select <rule>` on the file (every occurrence of the rule), then the new fixable lint it caused; no LLM;
- ruff otherwise → Claude (`FIX_SYSTEM`, file or ±40 lines around it) → SEARCH/REPLACE on tracked files (a bare file name that names one tracked file, or a path written as `# path`, counts as that file);
- untested → Claude (`TEST_SYSTEM`, module, related tests, conftests, settings, line budget × 0.85, this run's previous file on retry) → one python block (a closing heredoc `EOF` line dropped) → test file, then the repo's safe fixes and unused-name fixes;
- bug, plan → Claude (`BUG_SYSTEM`, module, related tests, settings, the lines no test runs, the module's test file or where to create it) → source edit + new or appended test;
- vuln/outdated → `uv lock --upgrade-package name==version`;
- ready → template fix (readme-field, urls, ci-badge) or Claude (`READY_SYSTEM`).
Boost and a hard change (untested, bug, plan, C901/PLR0912/PLR0915) → the planner (Opus, effort high) gets the patcher's rules and task and writes a ≤ 25-line plan first; the patcher gets it appended; the PR says `<model> + plan by <planner>`.
Retry inside a run: the last failure, redacted (`.env` values), first line plus its last 1500 chars, is appended to the prompt. A new run starts without it.
Fails: no blocks, SEARCH not unique, path not tracked → `EditError` (an attempt).
Module: `kinds`, `llm`, `edits`, `deps`, `ready`, `workspace`

### 19. Gate

Decides: whether the change is safe to merge without a human.
Checks in order:
1. something changed;
2. kind scope: lint → only its file, changed lines covered before, ruff reports fewer copies of its line than the baseline did; untested → only test files, within the line budget; bug, plan → its file + added test lines only (an edit of `PLAN.md` fails here), source lines covered, each new test fails on the unfixed code (exit 1); dependency → only `uv.lock`; ready → only its file and `[project]` field, the check passes;
3. no added `noqa`, `type: ignore`, `pragma: no cover`, `ruff:`, `pylint: disable`;
4. no new ruff finding: one whose fingerprint was not in the baseline, in a file that now has more findings of that rule than the baseline had (a rewritten line keeps the finding it already had; boost rules included; a file the change adds gets the repo's own rules only). Step 18's "new fixable lint" after `ruff --fix` counts the same way;
5. full suite green (`uv run`; a dependency kind runs `uv sync --all-extras --all-packages` after `uv lock`, or `uv run` would keep a package only an extra needs at its old version), not "no tests" where the baseline had tests;
6. untested → module coverage grew.
Reading `git diff -U0` (`gate`): a line ends only at `\n`; `---`/`+++` are headers only before a file's first `@@` (inside a hunk `+++x` is an added line); a hunk belongs to the new path, a deleted file's to its old one (`--- a/`); the tab git appends to a path with a space is dropped.
Covered (2): a changed line is a baseline line a hunk replaces, a pure insertion counts the line it lands after; it is covered when the statements at or before it and at or after it both ran in the baseline (coverage lists only a statement's first line); a file the baseline did not measure fails whole. Test files are exempt, the suite checks them: a folder `tests`, `test`, `tests_*`, `tests-*`, `*_tests` or `*-tests`, a `test_*` name or `conftest.py` (`pkg/x_test.py` is not one).
Markers (3): any case, any spaces around `:`; `pragma no cover` and `pragma:nocover` count too, coverage.py excludes a line for them.
Fails: `GateFailure` with the reason (an attempt).
Module: `run`, `gate`, `kinds`, `workspace`
Proved: `lean/Spec/Gate` (6 theorems: changed lines covered, suppression markers, test files), checked against `gate` by `tests/test_spec_oracle.py`.

### 20. Review

Decides: the last word on an LLM change.
Branches: deterministic change (ruff --fix, uv lock, template) → no review; else `--review-model`, effort high, 15 min, inside the clone with the change applied.
A rejection names every problem to fix: its reason is all the next attempt sees. The reviewer is told which files each kind may change and does not ask for others.
Fails closed: anything but `{"approve": true}` → `GateFailure("reviewer rejected …")`.
Module: `run`, `llm`

### 21. Land

Decides: how the change reaches the base branch.
Before the commit a kind may add paths greenkeep itself changed (`Kind.finish`): a `plan` item is ticked, found by recomputing its fingerprint, `- [ ] text` → `- [x] ✅ <date> text`, and `PLAN.md` goes in the same commit (the dry run's `git show` shows it). Commit on `greenkeep/<sha1(fingerprint)[:10]>`: `<type>: <title>` ≤ 72 chars, body with finding, model, reviewer, gate note, `Closes #N`. PR title: the finding's title.
Branches:
- push → force-push, reuse an open PR on that branch or create one, `gh pr merge --squash --delete-branch`; refused → poll `mergeStateStatus` while UNKNOWN (10 × 3 s); BLOCKED → `gh pr checks --watch --required --fail-fast` (30 min), asked again every 3 s (10 times) while gh says "no required checks reported" (a ruleset's checks appear seconds after the PR); then merge once more; still refused but `gh pr view` says MERGED → merged;
- dry run → local commit only, diff to the log.
State: `merged`, PR, merge sha. One merge per repo per run: the baseline is stale after it.
A `plan` finding (`Plan.merges = False`) in push mode stops after the PR: no merge, state `proposed` with the PR, no "Merged" line, no budget spent; the owner merges (ADR 0006). While one is `proposed`, no other `plan` finding of the repo is attempted.
Fails: a merge still refused (conflict, behind, a required review, red CI) or a gh/git error → an attempt, the change is made again next attempt; the clone's HEAD stays on the fix commit until the next reset, and the PR and its branch stay open, also once the finding parks (#23, #25); a `ValueError` from gh output → run-level (step 24), nothing counted.
Killed in the middle (`--stop`, a reboot): the branch is `greenkeep/<sha1 of the fingerprint>`, one per finding, and state records nothing until the merge is done, so the next run starts the finding over:
- after the push and PR creation, before the merge → the finding is still open, its plan issue is reused (state), the branch is force-pushed, the open PR on that branch is reused (no second one), merged, recorded once;
- after GitHub merged, before state was written → the finding is gone from the baseline: step 17 asks GitHub for a merged PR on that branch, records `merged` with its PR and merge sha (so step 9 watches it and the budget counts it) and closes the issue; nothing is worked twice;
- a PR left open and the finding gone for another reason (the owner fixed it) → step 17 also closes that branch's PR and deletes the branch (`github.abandon`); a branch pushed but with no PR yet is deleted on its own.
Module: `run`, `github`, `state`

### 22. Failure

Decides: what a failed attempt costs.
Branches:
- Claude unavailable (`llm.unavailable`: `UsageLimitError`, `NotLoggedInError`, or a Claude error with an API 5xx, overload or connection failure) → not counted, raised (step 24);
- any other Claude error (timeout, a call out of turns or budget, API 4xx such as "prompt is too long", unreadable reply) → counted like a bad change;
- counted: attempts + 1, next attempt at once; dependency kinds park at once (`retries = False`); others park at 3;
- parked, kind escalates (all but dependency kinds) and fewer than 2 escalations this run (`MAX_ESCALATIONS`, counted in `Digest.escalated`, which the digest text does not show) → the agent: `AGENT_MODEL` (Opus 5.6) at medium effort, 30 min, 150 turns, $15 (`AGENT_MAX_TURNS`, `AGENT_MAX_BUDGET_USD`), Claude Code with `Read,Grep,Glob,Edit,Write` and Bash only for `uv run pytest`, `uv run ruff`, `git diff`, `git status`, in the reset clone; its prompt has the finding, the kind's gate note (`Kind.agent_note`: for `untested` with the line budget as a number) and every failure of this run. Then its caches and an untracked `uv.lock` are cleaned; no change → failure "the agent changed nothing: <its last line>"; otherwise the same gate (step 19), review (step 20) and land (step 21). Merged → done. Failed (not unavailable) → its reason joins the list;
- parked, kind escalates, but both agent slots of this run are spent → the clone is reset, the finding goes back to `open` with its attempts kept: the next run gives it one patcher attempt, and the agent if that fails (it is not given up before the agent tried). While both slots are spent, such a finding (kind escalates, `open`, attempts used up) is not worked at all, no model call, and takes no place among the 10 candidates; a repo with nothing else to work gets the Problems line "findings wait for an agent slot, the next run tries again" instead of counting as clean (a waiting hunted bug counts only when this run would hunt the repo);
- parked and not merged by the agent → digest "Gave up", the clone is reset to the base branch (a refused merge left it on the fix commit), the PR of that branch closed and the branch deleted (push, #23, #25), the base HEAD kept as `parked_head`, issue labelled `greenkeep-gave-up` and closed with this run's one-line reasons (the agent's last), issue cleared in state;
- timeout, or a call stopped by its own cap (every other role: 40 turns, $3 by the CLI's list-price count, `MAX_TURNS`, `MAX_BUDGET_USD`) → counted, then stop this finding for the run (to the agent if that was the last attempt), try the next candidate;
- 2 parked in this repo in this run (a finding that has just used up its attempts and waits for a slot counts like a park; a parked `bug` or `plan` finding does not count and does not reset the count: it says the claim was wrong, not that the repo is broken; but after 2 of them in one run the run skips the remaining `bug`/`plan` candidates, `MAX_PARKED_CLAIMS`, and goes on with the others. A hunt whose every bug ended parked is recorded as an empty hunt of its module, so an unchanged module is left alone after two of them. `plan` findings and baseline claims already waiting from earlier runs count toward `MAX_PARKED_CLAIMS` too) → if any of the 2 only waits for a slot: no more findings this run, no cool-down (it would hold the agent's queue for a week); else cool-down 7 days (step 7) from the clone's HEAD, problem line "N findings parked in a row, cool-down until <date>", no more findings; Dependabot still runs.
Module: `run`, `state`, `github`

### 23. Dependabot

Decides: which open Dependabot PRs greenkeep merges for the owner.
Runs after the repo's own work, only on a green baseline, only for GitHub origins.
Branches per PR:
- conflicting, or red on this head before (mark `dependabot:<repo>:<n>`) → skip;
- no `from X to Y` outside `<details>`, or one that is not a version (a sha, a docker tag) → skip;
- only `.github/` files → merge on CI's own green checks; no checks → wait;
- else, up to 3 per run → check out the PR head, sync, full suite:
  - a major (any pair leaves its major line; the minor line for 0.x) or a red suite, with total coverage under 60% (`OUTDATED_MIN_COVERAGE`) → mark the head; a red run reports no coverage, so a red PR is judged by the repo's green baseline coverage;
  - green → merge with `--match-head-commit`;
  - red, the baseline covers enough, an agent slot left → `repair.adapt`: the agent adapts the code at the PR head under step 10's gate; passed → its commit is pushed (no force) onto the PR's own branch and the PR merged at that commit, "adapted by the agent" in the digest; failed or no slot → mark the head.
A refused merge waits up to 30 min for required checks; a failure leaves no mark, so the PR is tested again next run.
Dry run: logs "would merge", no suite run, no agent. No budget, no finding, no issue.
Module: `dependabot`, `deps`, `github`, `repair`

### 24. Run-level stops

Decides: what one repo's exception does to the rest of the run.
Branches:
- Claude unavailable (step 22) → `limited`, stop; the line is "Claude unavailable at <repo>, run stopped: <reason>" in "Problems" (a usage limit, an outage: they pass by themselves), but "Claude is logged out (seen at <repo>): log in; <first line of the error>" (an OmniRoute 401 asks for a different fix than `claude` login) in "Needs you" for `NotLoggedInError` (only the owner can log in); the digest is sent, the day is not marked, the next hourly run tries again; a stopped run with nothing merged and nothing parked is told once a day (mark `unavailable-told`, step 25); the `unreached` mark names this repo and every later one (#21);
- anything else → log the traceback, first line to "Problems", next repo;
- 3 h into the run (`RUN_DEADLINE`; systemd kills it at 4 h, and a killed run would start over every hour) → no further repo starts: problem line "run stopped after 3 h, not reached: <repos>", mark `unreached` (they go first next run), the day is still marked done.
Only a scheduled run (push, no repos named) rewrites the `unreached` mark; a run on named repos leaves it, and a dry run writes only its in-memory state (#21).
The clone is deleted after each repo unless `--keep`.
Module: `cli`, `run`

### 25. Digest

Decides: what the owner hears and whether the day counts as done.
Text, in this order: a header with the counts (`N need you` only when there are any), how long the run took (`took N min`) and the budget left; then Needs you, Merged (own and Dependabot), Gave up (parked), Problems, Quiet (clean, waiting, cooling).
Routing, by one rule (can greenkeep, a later run or time fix it without the owner? then it is a Problem): "Needs you" holds the readiness notes (step 12), the line naming the repos whose CI GitHub did not start for billing, "baseline tests are red in a clean clone, and the heal did not fix them" or "red and hang" (step 10) and "Claude is logged out" (step 24). "Problems" holds cool-downs and reverts (steps 7, 9, 22), "run stopped after 3 h", a usage limit or outage, a repo's crash, "state backup failed". A Dependabot PR that conflicts or fails its checks is not reported in the digest at all (it only reaches the log).
Branches:
- push, `limited` (a usage limit, an outage or a dead login: the "Needs you" login line does not change this), nothing merged, nothing parked and nothing said only once (a readiness note told for the first time, or a revert, which turns its finding `reverted`; a dropped digest would lose it), and mark `unavailable-told` is already today → nothing is sent (a dead login lasts for days; the hourly runs would repeat the same line); otherwise the digest goes out as below, and that mark is set to today once it was delivered;
- push → Telegram if `GREENKEEP_TG_BOT_TOKEN`/`CHAT_ID` are set and the send succeeds, else a desktop notification with the first line only; delivered = Telegram took it, or Telegram is not set up; not delivered → no `told`, `unavailable-told` or `config-error` mark is set; scheduled, not `limited`, and at least one repo cloned (or no repos) → mark `run` = the day the run started;
- dry run → the log only.
A run that cloned no repo (network down after boot or sleep) leaves the day open: the next hourly run tries again.
Before the digest, a scheduled run with `backup` in the config writes state.db's SQL dump (`state.sql`) into that checkout, commits it if it changed and pushes; a git failure → problem line "state backup failed", the run is otherwise unaffected.
Module: `digest`, `cli`, `state`, `backup`

### Output

GitHub: plan issues, squash-merged fix PRs, merged Dependabot PRs, `greenkeep-gave-up` labels on closed issues.
`~/.local/share/greenkeep/state.db`: `finding` rows (status open/proposed/merged/parked/reverted, attempts, issue, PR, sha, parked_head) and `mark` rows (run, unreached, config-error, unavailable-told, cool-down, hunt, heal, told, dependabot).
`~/.local/state/greenkeep/greenkeep.log`: INFO story plus DEBUG full failures and plans, 5 MB × 4 files.
Module: `state`, `digest`, `cli`

## Side flows

### Dashboard

`greenkeep-ui` serves on 127.0.0.1:8095 (next free port; restarts a running dashboard or opens it in the browser).
Opens state.db read-write (runs the schema and migrations); reads it and the log tail every 30 s; "Resume" deletes PAUSE; "Dry run now" starts `greenkeep` with a live log; "Run with options…" opens a form with every CLI option (repos, push, budget, models, keep) and starts the same command, asking to confirm first when push is on. A full run queue (20 runs) → a notice instead; stopping the dashboard kills a run still going.
It shows the budget of the moment (a boost's included) and says the timer fires hourly with one run a day.
Feeds: step 1 (resume), the dry-run entry point.
Module: `ui`, `port`

## Known gaps

None open. The Lean check of step 19 «Gate» (L1–L7) is fixed; earlier findings are fixed or decided (#6, the hunt during a boost: the owner changed the order on 2026-12-10, the hunt now goes before tests and style, and it costs one Hunter and one Skeptic call per repo per run until every eligible module has had its empty hunts at the current sha; #22, no auto-revert of heal and Dependabot merges).
