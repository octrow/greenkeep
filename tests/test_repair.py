from pathlib import Path
from types import SimpleNamespace

import pytest

from greenkeep import github, repair
from greenkeep.core import Options
from greenkeep.digest import Digest
from greenkeep.state import State
from greenkeep.workspace import TestRun as SuiteRun
from greenkeep.workspace import Workspace, WorkspaceError

RED = SuiteRun(False, {}, "=== 1 failed, 4 passed in 0.5s ===")


def heal_fixture(monkeypatch, tmp_path):
    ws = Workspace("demo", tmp_path, tmp_path, "main", "https://github.com/o/demo")
    calls = []
    monkeypatch.setattr(ws, "git", lambda *a, **kw: calls.append(a) or "head")
    monkeypatch.setattr(ws, "reset", lambda: calls.append(("reset",)))
    monkeypatch.setattr(repair, "_fix", lambda *a: ["a.py"])
    return ws, calls


def test_a_hung_suite_is_not_healed(monkeypatch, tmp_path):
    ws, _ = heal_fixture(monkeypatch, tmp_path)
    fixed = []
    monkeypatch.setattr(repair, "_fix", lambda *a: fixed.append(1) or ["a.py"])
    hung = SuiteRun(False, {}, "pytest timed out after 600s")
    opts = Options(True, 3, None, False, None)
    assert repair.heal(ws, hung, opts, State(Path(":memory:")), Digest()) == repair.HUNG
    assert not fixed


def test_a_refused_heal_merge_closes_its_pr_and_returns_the_clone_to_base(monkeypatch, tmp_path):
    ws, calls = heal_fixture(monkeypatch, tmp_path)
    closed = []

    def refuse(ws, branch, title, body):
        raise WorkspaceError("gh pr merge 5 exit 1: blocked")

    monkeypatch.setattr(github, "publish", refuse)
    monkeypatch.setattr(github, "abandon", lambda ws, branch: closed.append(branch))
    digest = Digest()
    opts = Options(True, 3, SimpleNamespace(), False, None)
    assert repair.heal(ws, RED, opts, State(Path(":memory:")), digest) == repair.FAILED
    assert closed == ["greenkeep/heal-head"] and calls[-1] == ("reset",) and not digest.merged


def test_a_heal_without_a_slot_or_after_a_crash_says_so_and_marks_nothing(monkeypatch, tmp_path):
    ws, _ = heal_fixture(monkeypatch, tmp_path)
    opts, state = Options(True, 3, None, False, None), State(Path(":memory:"))
    full = Digest(escalated=["a", "b"])
    assert repair.heal(ws, RED, opts, state, full) == repair.NO_SLOT
    crashed = SuiteRun(False, {}, "Fatal Python error", crashed=True)
    assert repair.heal(ws, crashed, opts, state, Digest()) == repair.CRASHED
    assert state.mark("heal:demo") == ""


def test_a_heal_whose_land_raises_something_unexpected_is_still_marked_but_a_kill_is_not(
    monkeypatch, tmp_path
):
    ws, _ = heal_fixture(monkeypatch, tmp_path)
    opts = Options(True, 3, SimpleNamespace(), False, None)

    def land(error):
        def raise_(*a):
            raise error

        monkeypatch.setattr(repair, "_land", raise_)

    land(ValueError("no issue/PR number in gh output"))
    state = State(Path(":memory:"))
    with pytest.raises(ValueError):
        repair.heal(ws, RED, opts, state, Digest())
    assert state.mark("heal:demo") == "head"
    land(KeyboardInterrupt())  # what a kill is to the run: no mark
    state = State(Path(":memory:"))
    with pytest.raises(KeyboardInterrupt):
        repair.heal(ws, RED, opts, state, Digest())
    assert state.mark("heal:demo") == ""


def test_a_heal_whose_pr_output_cannot_be_parsed_still_abandons_its_branch(monkeypatch, tmp_path):
    ws, _ = heal_fixture(monkeypatch, tmp_path)
    closed = []

    def publish(ws, branch, title, body):
        raise ValueError("no issue/PR number in gh output")

    monkeypatch.setattr(github, "publish", publish)
    monkeypatch.setattr(github, "abandon", lambda ws, branch: closed.append(branch))
    opts = Options(True, 3, SimpleNamespace(), False, None)
    state = State(Path(":memory:"))
    with pytest.raises(ValueError):
        repair.heal(ws, RED, opts, state, Digest())
    assert closed == ["greenkeep/heal-head"] and state.mark("heal:demo") == "head"
