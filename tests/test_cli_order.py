from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_cli import ClaudeCliError, NotLoggedInError, UsageLimitError

from greenkeep import cli, run
from greenkeep.config import Target
from greenkeep.core import Options
from greenkeep.digest import Digest
from greenkeep.state import State


def test_focus_repos_run_first_then_least_recently_merged(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "run_repo", lambda t, *_: seen.append(t.name))
    state = State(Path(":memory:"))
    targets = [Target("octrow/a"), Target("octrow/f", focus=True), Target("octrow/b")]
    monkeypatch.setattr(
        state, "last_merge", lambda n: {"a": "2026-10-01", "f": "2026-10-15"}.get(n, "")
    )
    cli._run_all(targets, Options(False, 3, None, False, None), state)
    assert seen == ["f", "b", "a"]


def test_past_the_deadline_no_new_repo_starts_and_the_rest_go_first_next_run(monkeypatch):
    # first run: start, a, b (past the deadline), end; second run: start, b, c, a, end
    late = cli.RUN_DEADLINE.total_seconds() + 1
    seen, clock = [], iter([0, 0, late, 0, 0, 0, 0, 0, 0])
    monkeypatch.setattr(cli, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cli, "run_repo", lambda t, *_: seen.append(t.name))
    state = State(Path(":memory:"))
    targets = [Target("octrow/a"), Target("octrow/b"), Target("octrow/c")]
    digest = cli._run_all(targets, Options(False, 3, None, False, None), state)
    assert seen == ["a"]
    assert digest.problems == ["run stopped after 3 h, not reached: b, c"]
    seen.clear()
    cli._run_all(targets, Options(False, 3, None, False, None), state)
    assert seen == ["b", "c", "a"]


def test_the_digest_says_how_long_the_run_took(monkeypatch):
    clock = iter([0, 0, 0, 3780])
    monkeypatch.setattr(cli, "monotonic", lambda: next(clock))
    monkeypatch.setattr(cli, "run_repo", lambda *_: None)
    digest = cli._run_all(
        [Target("octrow/a"), Target("octrow/b")],
        Options(False, 3, None, False, None),
        State(Path(":memory:")),
    )
    assert digest.minutes == 63
    assert digest.text(budget_left=1).startswith(
        "greenkeep: 0 merged, 0 parked, 0 problems; budget left today: 1; took 63 min"
    )


def test_spent_budget_still_visits_every_repo_for_security(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "run_repo", lambda t, *_: seen.append(t.name))
    cli._run_all(
        [Target("octrow/a"), Target("octrow/b")],
        Options(False, 0, None, False, None),
        State(Path(":memory:")),
    )
    assert seen == ["a", "b"]


def test_a_named_repo_keeps_its_config_entry_test_root_and_hunt(monkeypatch, tmp_path):
    (tmp_path / "jobs").mkdir()
    entry = Target(str(tmp_path / "jobs"), tests="pipeline", hunt=True)
    monkeypatch.setattr(
        cli,
        "load",
        lambda: SimpleNamespace(
            repos=[entry], boosting=lambda _now: False, budget_at=lambda _now: 3
        ),
    )
    a = cli._parse_args([str(tmp_path / "jobs"), "octrow/other"])
    targets, _ = cli._targets(a)
    assert targets[0].tests == "pipeline" and targets[0].hunt
    assert targets[1] == Target("octrow/other")


@pytest.mark.parametrize(
    "error",
    [
        UsageLimitError("claude hit a usage/rate limit"),
        NotLoggedInError("claude reports 'Not logged in'"),
        ClaudeCliError('claude exited 1: API Error: 529 {"type":"overloaded_error"}'),
    ],
)
def test_claude_unavailable_stops_the_run_and_leaves_the_day_open(monkeypatch, error):
    seen = []

    def limited(t, *_):
        seen.append(t.name)
        raise error

    monkeypatch.setattr(cli, "run_repo", limited)
    digest = cli._run_all(
        [Target("octrow/a"), Target("octrow/b")],
        Options(False, 3, None, False, None),
        State(Path(":memory:")),
    )
    assert seen == ["a"]
    assert digest.limited and len(digest.problems) + len(digest.owner) == 1


def run_stopped_by(monkeypatch, error) -> Digest:
    monkeypatch.setattr(cli, "run_repo", lambda *_: (_ for _ in ()).throw(error))
    return cli._run_all(
        [Target("octrow/a")], Options(False, 3, None, False, None), State(Path(":memory:"))
    )


def test_a_logged_out_claude_needs_the_owner_but_a_usage_limit_passes_by_itself(monkeypatch):
    out = run_stopped_by(monkeypatch, NotLoggedInError("Not logged in"))
    assert out.limited and out.problems == [] and "log in; Not logged in" in out.owner[0]
    limit = run_stopped_by(monkeypatch, UsageLimitError("claude hit a usage/rate limit"))
    assert limit.limited and limit.owner == [] and "Claude unavailable at a" in limit.problems[0]


def test_a_boost_runs_again_on_a_day_already_done(monkeypatch, tmp_path):
    runs = []
    state = State(tmp_path / "state.db")
    state.record_run()
    monkeypatch.setattr(cli, "State", lambda *_: state)
    monkeypatch.setattr(cli, "paused", lambda: False)
    monkeypatch.setattr(cli, "sweep", lambda: None)
    monkeypatch.setattr(cli, "send", lambda text: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda *_: None)
    monkeypatch.setattr(cli, "_run_all", lambda *_: runs.append(1) or Digest())
    for boost in (False, True):
        cfg = SimpleNamespace(
            repos=[],
            boosting=lambda _now, b=boost: b,
            budget_at=lambda _now: 3,
            login_hours=None,
            backup=None,
        )
        monkeypatch.setattr(cli, "load", lambda cfg=cfg: cfg)
        cli.main(["--push"])
    assert runs == [1]


def test_a_boost_hunts_and_lints_more_in_every_repo(monkeypatch, tmp_path):
    cfg = SimpleNamespace(
        repos=[Target("octrow/a"), Target("octrow/b", hunt=True)],
        boosting=lambda _now: True,
        budget_at=lambda _now: 15,
    )
    monkeypatch.setattr(cli, "load", lambda: cfg)
    targets, budget = cli._targets(cli._parse_args([]))
    assert [t.hunt for t in targets] == [True, True] and budget == 15
    assert all(t.boost for t in targets)


def test_named_repos_take_the_budget_and_the_boost_from_the_config(monkeypatch):
    cfg = SimpleNamespace(
        repos=[Target("octrow/a")], boosting=lambda _now: True, budget_at=lambda _now: 15
    )
    monkeypatch.setattr(cli, "load", lambda: cfg)
    targets, budget = cli._targets(cli._parse_args(["octrow/other"]))
    assert budget == 15 and targets[0].hunt and targets[0].boost
    assert cli._targets(cli._parse_args(["octrow/other", "--budget", "2"]))[1] == 2
    assert cli._targets(cli._parse_args(["octrow/other", "--budget", "0"]))[1] == 0


def test_named_repos_without_a_config_get_the_default_budget(monkeypatch):
    def broken():
        raise cli.ConfigError("no config")

    monkeypatch.setattr(cli, "load", broken)
    targets, budget = cli._targets(cli._parse_args(["octrow/other"]))
    assert budget == cli.DEFAULT_BUDGET and targets == [Target("octrow/other")]


def scheduled_main(
    monkeypatch, tmp_path, sent: list[str], run_all=None, load=None, backup=None, delivered=True
) -> tuple[State, int]:
    """One scheduled `greenkeep --push` on a state.db in tmp_path (it persists between calls)."""
    state = State(tmp_path / "state.db")
    monkeypatch.setattr(cli, "State", lambda *_: state)
    monkeypatch.setattr(cli, "paused", lambda: False)
    monkeypatch.setattr(cli, "sweep", lambda: None)
    monkeypatch.setattr(cli, "send", lambda text: sent.append(text) or delivered)
    monkeypatch.setattr(cli, "_setup_logging", lambda *_: None)
    cfg = SimpleNamespace(
        repos=[Target("octrow/a")],
        boosting=lambda _now: False,
        budget_at=lambda _now: 3,
        login_hours=None,
        backup=backup,
    )
    monkeypatch.setattr(cli, "load", load or (lambda: cfg))
    if run_all:
        monkeypatch.setattr(cli, "_run_all", run_all)
    return state, cli.main(["--push"])


def test_a_run_that_cloned_no_repo_leaves_the_day_open(monkeypatch, tmp_path):
    # no network after boot or sleep: every clone failed, the next hourly run tries again
    state, _ = scheduled_main(monkeypatch, tmp_path, [], run_all=lambda *_: Digest())
    assert not state.ran_today()
    state, _ = scheduled_main(monkeypatch, tmp_path, [], run_all=lambda *_: Digest(reached=1))
    assert state.ran_today()


def test_a_broken_config_is_told_once_a_day(monkeypatch, tmp_path):
    def broken():
        raise cli.ConfigError("repos: expected a list")

    sent = []
    codes = [scheduled_main(monkeypatch, tmp_path, sent, load=broken)[1] for _ in range(2)]
    assert codes == [1, 1]
    assert len(sent) == 1 and "repos: expected a list" in sent[0]


def test_claude_out_for_the_day_is_told_once_not_every_hour(monkeypatch, tmp_path):
    # a dead login lasts until the owner logs in again: 24 runs a day would say the same
    stopped = Digest(limited=True, problems=["Claude unavailable at a, run stopped: 401"])
    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=lambda *_: stopped)
    assert len(sent) == 1 and "Claude unavailable" in sent[0]


def test_a_dead_login_is_told_once_a_day_too(monkeypatch, tmp_path):
    # the login item now sits in "Needs you"; the once-a-day rule still keys on `limited`
    stopped = Digest(
        limited=True,
        owner=["Claude is logged out (seen at a): log in"],
        problems=["a: baseline tests are red"],
    )
    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=lambda *_: stopped)
    assert len(sent) == 1 and sent[0].splitlines()[2] == "Needs you:"
    assert sent[0].index("Needs you:") < sent[0].index("Problems:")


def test_a_stopped_run_with_a_new_readiness_note_is_not_dropped(monkeypatch, tmp_path):
    # the note is marked told as it is added: a dropped digest would lose it for good
    stopped = Digest(
        limited=True,
        owner=["Claude is logged out (seen at a): log in", "a: has no README.md"],
        new_notes=True,
    )
    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=lambda *_: stopped)
    assert len(sent) == 2


def test_a_stopped_run_that_found_a_revert_is_not_dropped(monkeypatch, tmp_path):
    # the revert is said once (the finding becomes `reverted`): the digest must not be dropped
    monkeypatch.setattr(
        run.reverts, "check", lambda *_, **__: ["a: greenkeep merge #3 was reverted"]
    )
    monkeypatch.setattr(run, "remote_head", lambda _t: "h")
    monkeypatch.setattr(run, "tool_head", lambda: "t")
    state_stub = SimpleNamespace(cool_down=lambda *_: "2026-12-20")

    def stopped(*_):
        digest = Digest(limited=True)
        run._tend(
            SimpleNamespace(name="a"),
            Target("octrow/a"),
            False,
            Options(True, 3, "x", False),
            state_stub,
            digest,
        )
        return digest

    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=stopped)
    assert len(sent) == 2 and "was reverted" in sent[1]


def test_an_owner_line_that_comes_back_every_run_does_not_defeat_the_once_a_day_rule(
    monkeypatch, tmp_path
):
    again = Digest(
        limited=True,
        owner=["a: baseline tests are red in a clean clone, and the heal did not fix them"],
    )
    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=lambda *_: again)
    assert len(sent) == 1


def test_a_stopped_run_that_merged_something_is_still_told(monkeypatch, tmp_path):
    stopped = Digest(limited=True, merged=["a: fix (PR #1)"], problems=["Claude unavailable"])
    sent = []
    for _ in range(2):
        scheduled_main(monkeypatch, tmp_path, sent, run_all=lambda *_: stopped)
    assert len(sent) == 2


def test_a_scheduled_run_backs_the_state_up_and_reports_a_failed_backup(monkeypatch, tmp_path):
    saved, sent = [], []

    def save(state, checkout):
        saved.append(checkout)
        raise cli.WorkspaceError("git push exit 128: no network")

    monkeypatch.setattr(cli.backup, "save", save)
    scheduled_main(
        monkeypatch, tmp_path, sent, run_all=lambda *_: Digest(reached=1), backup=tmp_path
    )
    assert saved == [tmp_path] and "state backup failed: git push exit 128" in sent[0]


def test_a_claude_stop_keeps_the_unstarted_repos_first_and_named_runs_leave_the_mark(monkeypatch):
    from claude_cli import ClaudeCliError

    seen = []

    def run_repo(t, *_):
        seen.append(t.name)
        if t.name == "a" and len(seen) == 1:
            raise ClaudeCliError("Not logged in")

    monkeypatch.setattr(cli, "run_repo", run_repo)
    monkeypatch.setattr(cli, "unavailable", lambda exc: True)
    state = State(Path(":memory:"))
    targets = [Target("octrow/a"), Target("octrow/b"), Target("octrow/c")]
    opts = Options(False, 3, None, False, None)
    cli._run_all(targets, opts, state)
    assert state.mark(cli.UNREACHED) == "a,b,c"
    cli._run_all([Target("octrow/c")], opts, state, False)  # a named run: the mark stays
    assert state.mark(cli.UNREACHED) == "a,b,c"


def test_a_push_run_next_to_another_does_nothing_and_a_dry_run_is_not_held_back(
    monkeypatch, tmp_path
):
    sent: list[str] = []
    ran = []
    args = (monkeypatch, tmp_path, sent)
    with cli._run_lock() as free:  # the other run
        assert free
        assert scheduled_main(*args, run_all=lambda *_: ran.append(1) or Digest())[1] == 0
        assert not ran and not sent
        assert cli.main([]) == 0 and ran == [1]  # a dry run takes no lock
    scheduled_main(*args, run_all=lambda *_: ran.append(1) or Digest())
    assert ran == [1, 1]


def test_what_is_said_once_counts_as_told_only_when_the_digest_was_delivered(monkeypatch, tmp_path):
    key = "told:a:PR #1 waits for your merge"

    def run_all(*_):
        return Digest(reached=1, owner=["a: PR #1 waits for your merge: x"], told=[key])

    args = (monkeypatch, tmp_path, [])
    state, _ = scheduled_main(*args, run_all=run_all, delivered=False)
    assert not state.mark(key) and state.ran_today()  # the next day's run says it again
    state.set_mark("run", "")
    state, _ = scheduled_main(*args, run_all=run_all)
    assert state.mark(key)


def test_the_once_a_day_lines_are_repeated_until_one_is_delivered(monkeypatch, tmp_path):
    def broken():
        raise cli.ConfigError("repos: expected a list")

    for kwargs in (
        {"load": broken},
        {"run_all": lambda *_: Digest(limited=True, problems=["Claude unavailable"])},
    ):
        sent = []
        for delivered in (False, True, True):
            scheduled_main(monkeypatch, tmp_path, sent, delivered=delivered, **kwargs)
        assert len(sent) == 2
