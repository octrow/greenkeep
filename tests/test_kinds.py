from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from greenkeep import kinds
from greenkeep.core import GateFailure
from greenkeep.findings import Finding
from greenkeep.kinds import (
    Kind,
    characterization_path,
    kind_of,
    line_budget,
    needs_service,
    related_context,
)
from greenkeep.state import State


def finding(kind: str, rule: str) -> Finding:
    return Finding(kind, rule, "a.py", 1, "m", f"{kind}:{rule}")


def test_work_order_is_security_bugs_tests_upgrades_style():
    found = [
        finding("ruff", "E501"),
        finding("outdated", "x==2"),
        finding("untested", "cov"),
        finding("ruff", "F401"),
        finding("vuln", "y==3"),
    ]
    ordered = sorted(found, key=lambda f: kind_of(f).priority(f))
    assert [f.rule for f in ordered] == ["y==3", "F401", "cov", "x==2", "E501"]


def test_kind_base_cannot_be_instantiated():
    with pytest.raises(TypeError):
        Kind()


def untested(path: str) -> Finding:
    return Finding("untested", "coverage", path, 1, "0% covered", f"untested:{path}")


def test_new_tests_go_where_the_repo_keeps_them(tmp_path):
    (tmp_path / "tests/db").mkdir(parents=True)
    assert (
        characterization_path(untested("src/pkg/db/repo.py"), tmp_path) == "tests/db/test_repo.py"
    )
    assert characterization_path(untested("pkg/util.py"), tmp_path) == "tests/test_util.py"
    (tmp_path / "tests/db/test_repo.py").write_text("")
    assert (
        characterization_path(untested("src/pkg/db/repo.py"), tmp_path)
        == "tests/db/test_pkg_db_repo.py"
    )


def test_context_has_the_tests_that_import_the_module_and_their_conftest(tmp_path):
    files = {
        "tests/conftest.py": "FIXTURE",
        "tests/test_a.py": "from pkg.db import repo",
        "tests/test_b.py": "import other",
        "tests/other/conftest.py": "NOPE",
        "pyproject.toml": "[tool.pytest.ini_options]\nasyncio_mode = 'auto'\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    ws = SimpleNamespace(root=tmp_path, tests="", tracked=lambda: set(files))
    ctx = related_context(ws, untested("src/pkg/db/repo.py"))
    assert set(ctx) == {
        "tests/conftest.py",
        "tests/test_a.py",
        "pyproject.toml [tool.pytest] / [tool.ruff]",
    }
    assert "asyncio_mode" in ctx["pyproject.toml [tool.pytest] / [tool.ruff]"]


def test_line_budget_scales_with_the_module_but_has_a_floor():
    assert line_budget("x\n" * 10) == 120
    assert line_budget("x\n" * 200) == 300


def test_a_new_test_file_never_shares_a_basename_with_another_test(tmp_path):
    # pytest's default import mode fails on two test_extract.py in folders without __init__
    (tmp_path / "tests").mkdir()
    (tmp_path / "test_extract.py").write_text("")
    assert (
        characterization_path(untested("src/cc_bench/extract.py"), tmp_path)
        == "tests/test_cc_bench_extract.py"
    )


def test_a_repo_with_its_tests_at_the_root_gets_the_new_one_there_too(tmp_path):
    (tmp_path / "test_session.py").write_text("")
    assert characterization_path(untested("src/cc_bench/arms.py"), tmp_path) == "test_arms.py"


def test_new_tests_go_under_the_test_root(tmp_path):
    assert (
        characterization_path(untested("app/gui/page.py"), tmp_path, "app")
        == "app/tests/test_page.py"
    )


def test_a_module_that_talks_to_a_service_gets_no_generated_tests():
    assert needs_service("import asyncpg\n")
    assert needs_service("from psycopg.rows import dict_row\n")
    assert needs_service("def f():\n    import redis\n")
    assert not needs_service("import json\nfrom pkg import redis_keys\n")
    assert not needs_service("def broken(:\n")


def test_a_lint_fix_may_change_only_the_file_of_its_finding():
    f = Finding("ruff", "S110", "tests/test_app.py", 88, "m", "ruff:S110:x")
    with pytest.raises(GateFailure, match="only"):
        kind_of(f).check_scope(None, f, ["tests/test_app.py", "src/app/core.py"])


@pytest.mark.parametrize(
    ("rule", "planned"), [("C901", True), ("PLR0915", True), ("SIM117", False), ("F401", False)]
)
def test_a_boost_plans_only_the_hard_changes_first(monkeypatch, tmp_path, rule, planned):
    asked = []
    monkeypatch.setattr(kinds.llm, "plan", lambda prompt, model, root: "THE PLAN")
    monkeypatch.setattr(
        kinds.llm,
        "ask",
        lambda system, prompt, model, root: (
            asked.append(prompt) or kinds.llm.Reply("r", model, "sha")
        ),
    )
    job = SimpleNamespace(
        opts=SimpleNamespace(model="sonnet", planner="opus"), ws=SimpleNamespace(root=tmp_path)
    )
    reply = kinds.patch(job, "SYS", "TASK", hard=kinds.is_hard(finding("ruff", rule)))
    assert ("THE PLAN" in asked[0]) == planned
    assert (reply.model == "sonnet + plan by opus") == planned


def test_without_a_planner_nothing_is_planned(monkeypatch, tmp_path):
    monkeypatch.setattr(kinds.llm, "plan", lambda *a: pytest.fail("planned"))
    monkeypatch.setattr(kinds.llm, "ask", lambda s, p, m, r: kinds.llm.Reply("r", m, "sha"))
    job = SimpleNamespace(
        opts=SimpleNamespace(model="sonnet", planner=""), ws=SimpleNamespace(root=tmp_path)
    )
    assert kinds.patch(job, "SYS", "TASK", hard=True).model == "sonnet"
    assert kinds.is_hard(finding("untested", "coverage")) and kinds.is_hard(finding("bug", "x"))


def lint_job(tmp_path, source: str, executed: list[int], missing: list[int]) -> SimpleNamespace:
    (tmp_path / "a.py").write_text(source)
    cov = {"files": {"a.py": {"executed_lines": executed, "missing_lines": missing}}}
    return SimpleNamespace(
        ws=SimpleNamespace(root=tmp_path), base=SimpleNamespace(tests=SimpleNamespace(cov=cov))
    )


def test_a_lint_finding_needs_every_line_it_spans_covered(tmp_path):
    # SIM103 in tiktok-lazy-follower: reported at 104, spans 105, which no test ran
    job = lint_job(tmp_path, "x = 1\nif x:\n    y = 2\n", executed=[1, 2], missing=[3])
    f = Finding("ruff", "SIM103", "a.py", 2, "m", "ruff:SIM103:a.py:d", end_line=3)
    assert not kind_of(f).attemptable(job, f)
    one_line = replace(f, end_line=2)
    assert kind_of(one_line).attemptable(job, one_line)


def test_a_complexity_finding_needs_the_whole_function_covered(tmp_path):
    # ruff puts C901 on the name, and `def` runs at import: the body is what changes
    source = "def f(x):\n    if x:\n        return 1\n    return 2\n"
    f = Finding("ruff", "C901", "a.py", 1, "m", "ruff:C901:a.py:d", end_line=1)
    assert not kind_of(f).attemptable(lint_job(tmp_path, source, [1, 2, 4], [3]), f)
    assert kind_of(f).attemptable(lint_job(tmp_path, source, [1, 2, 3, 4], []), f)


def test_fixing_one_of_several_identical_lines_passes_the_scope_check(monkeypatch):
    # tg-bot-template BLE001: eight identical `except Exception:` lines in one file
    fp = "ruff:BLE001:a.py:d"
    job = SimpleNamespace(
        ws=SimpleNamespace(git=lambda *a: ""),
        base=SimpleNamespace(lint=frozenset({fp, fp + "#1"}), tests=SimpleNamespace(cov={})),
    )
    f = Finding("ruff", "BLE001", "a.py", 3, "m", fp)
    monkeypatch.setattr(kinds, "lint", lambda ws, *p: [replace(f, line=9)])  # the other copy
    kind_of(f).check_scope(job, f, ["a.py"])
    monkeypatch.setattr(kinds, "lint", lambda ws, *p: [f, replace(f, fingerprint=fp + "#1")])
    with pytest.raises(GateFailure, match="still reports"):
        kind_of(f).check_scope(job, f, ["a.py"])


def test_a_dependency_upgrade_syncs_the_venv_before_the_suite(monkeypatch):
    # `uv run` leaves a package that only an extra needs at its old version
    calls = []
    monkeypatch.setattr(kinds.deps, "upgrade", lambda ws, spec: calls.append("lock"))
    monkeypatch.setattr(kinds, "sync", lambda ws: calls.append("sync"))
    f = Finding("vuln", "six==1.17.0", "uv.lock", 0, "m", "vuln:six:X")
    kind_of(f).produce(SimpleNamespace(ws=None), f, "")
    assert calls == ["lock", "sync"]


def test_the_state_budget_count_skips_exactly_the_budget_exempt_kinds():
    # state cannot import kinds (kinds -> core -> state): its prefix list must follow them
    from greenkeep.state import BUDGET_FREE

    exempt = {f"{name}:" for name, k in kinds.KINDS.items() if k.exempt_from_budget}
    assert set(BUDGET_FREE) == exempt


def untested_job(
    tmp_path, pyproject: str, source: str, parked: int = 0, gone: int = 0
) -> SimpleNamespace:
    """`parked` test findings, of which the last `gone` the baseline no longer reports."""
    (tmp_path / "pyproject.toml").write_text(pyproject)
    (tmp_path / "bot").mkdir(exist_ok=True)
    (tmp_path / "bot/client.py").write_text(source)
    state = State(Path(":memory:"))
    for i in range(parked):
        state.set("demo", f"untested:m{i}.py", status="parked")
    state.set("demo", "ruff:F401:x", status="parked")  # not a test: does not count
    found = [untested(f"m{i}.py") for i in range(parked - gone)] + [untested("bot/client.py")]
    return SimpleNamespace(
        ws=SimpleNamespace(root=tmp_path, tests="", name="demo"),
        state=state,
        base=SimpleNamespace(findings=found),
    )


PYPROJECT = (
    '[project]\nname = "bot"\ndependencies = ["httpx"]\n'
    '[project.optional-dependencies]\ne2e = ["Telethon>=1"]\ndev = ["pytest", "rich"]\n'
    'gui = ["rich"]\n[dependency-groups]\ndev = ["respx"]\n'
)


@pytest.mark.parametrize(
    ("source", "workable"),
    [
        ("import telethon\n", False),  # chat-watch: only the e2e extra installs it
        ("from telethon.tl import types\n", False),
        (
            "import httpx\nimport rich\nimport respx\n",
            True,
        ),  # a dependency, a dev extra, a dev group
        ("import json\n", True),
    ],
)
def test_a_module_needing_an_optional_extra_gets_no_generated_tests(tmp_path, source, workable):
    f = untested("bot/client.py")
    assert kind_of(f).attemptable(untested_job(tmp_path, PYPROJECT, source), f) == workable


def test_a_repo_with_three_parked_test_findings_gets_no_more(tmp_path):
    f = untested("bot/client.py")
    assert kind_of(f).attemptable(untested_job(tmp_path, PYPROJECT, "import json\n", 2), f)
    assert not kind_of(f).attemptable(untested_job(tmp_path, PYPROJECT, "import json\n", 3), f)


def test_parked_test_findings_the_repo_no_longer_has_do_not_count(tmp_path):
    # jobs: two parked modules got tests by hand, yet kept the repo near the cap
    f = untested("bot/client.py")
    job = untested_job(tmp_path, PYPROJECT, "import json\n", parked=3, gone=1)
    assert kind_of(f).attemptable(job, f)


def plan_finding(line: int = 3) -> Finding:
    return Finding("plan", "plan", "a.py", line, "m", "plan:x")


def job_with_cov(executed: list[int], missing: list[int]) -> SimpleNamespace:
    cov = {"files": {"a.py": {"executed_lines": executed, "missing_lines": missing}}}
    return SimpleNamespace(base=SimpleNamespace(tests=SimpleNamespace(cov=cov)))


def test_plan_goes_after_security_and_before_bugs():
    found = [
        finding("ruff", "F401"),
        finding("bug", "hunt"),
        finding("plan", "plan"),
        finding("vuln", "y==3"),
    ]
    ordered = sorted(found, key=lambda f: kind_of(f).priority(f))
    assert [f.kind for f in ordered] == ["vuln", "plan", "ruff", "bug"]


def test_plan_is_hard_and_fixed_like_a_bug():
    assert kind_of(plan_finding()).commit_type(plan_finding()) == "fix"
    assert "PLAN.md must not be edited" in kind_of(plan_finding()).gate_note


def test_plan_item_on_a_covered_line_is_attemptable_on_an_uncovered_one_not():
    kind = kind_of(plan_finding())
    job = job_with_cov([1, 2, 3], [9])
    assert kind.attemptable(job, plan_finding(3))
    assert not kind.attemptable(job, plan_finding(9))


def test_plan_item_without_a_line_needs_some_coverage_in_the_file():
    kind = kind_of(plan_finding(0))

    def job(percent: float) -> SimpleNamespace:
        cov = {"files": {"a.py": {"summary": {"percent_covered": percent}}}}
        return SimpleNamespace(base=SimpleNamespace(tests=SimpleNamespace(cov=cov)))

    assert kind.attemptable(job(40.0), plan_finding(0))
    assert not kind.attemptable(job(0.0), plan_finding(0))


def test_a_test_file_cut_for_the_prompt_says_so(tmp_path):
    # a bug fix appends after the file's last lines: the last line shown must not pass for it
    shown = "from pkg import a\n" + "x = 1\n" * kinds.CONTEXT_LINES
    (tmp_path / "test_a.py").write_text(shown)
    ws = SimpleNamespace(root=tmp_path, tests="", tracked=lambda: {"test_a.py"})
    text = related_context(ws, untested("src/pkg/a.py"))["test_a.py"]
    last = text.splitlines()[-1]
    assert f"cut at line {kinds.CONTEXT_LINES} of {kinds.CONTEXT_LINES + 1}" in last


def test_the_agent_is_told_the_line_budget_the_gate_holds_a_test_file_to(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n" * 200)
    job = SimpleNamespace(ws=SimpleNamespace(root=tmp_path))
    note = kind_of(untested("a.py")).agent_note(job, untested("a.py"))
    assert f"{line_budget('x = 1\n' * 200)} lines" in note
    lint = finding("ruff", "E501")
    assert kind_of(lint).agent_note(job, lint) == kind_of(lint).gate_note


def test_the_planner_sees_the_rules_the_patcher_works_under(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(kinds.llm, "plan", lambda task, *_: seen.update(task=task) or "steps")
    monkeypatch.setattr(kinds.llm, "ask", lambda *_: kinds.llm.Reply("", "m", "sha"))
    opts = SimpleNamespace(planner="opus", model="sonnet")
    job = SimpleNamespace(opts=opts, ws=SimpleNamespace(root=tmp_path))
    kinds.patch(job, "RULES", "TASK", hard=True)
    assert "RULES" in seen["task"] and "TASK" in seen["task"]


def bug_job(root: Path, files: dict[str, str]) -> SimpleNamespace:
    for name, text in {"src/pkg/a.py": "x = 1\ny = 2\n", **files}.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    cov = {"files": {"src/pkg/a.py": {"executed_lines": [1], "missing_lines": [2]}}}
    ws = SimpleNamespace(root=root, tests="", tracked=lambda: frozenset(files))
    return SimpleNamespace(ws=ws, base=SimpleNamespace(tests=SimpleNamespace(cov=cov)))


BUG = Finding("bug", "hunt", "src/pkg/a.py", 1, "m", "bug:a")


@pytest.mark.parametrize(
    ("files", "home"),
    [
        ({"test_a.py": "from pkg import a"}, "The module's test file: test_a.py."),
        ({"test_all.py": "from pkg import a"}, ""),  # shown to the patcher under its own path
        ({"test_b.py": "import other"}, "No test file of this module was found: create test_a.py"),
        (
            {"tests/conftest.py": ""},
            "No test file of this module was found: create tests/test_a.py",
        ),
    ],
)
def test_the_patcher_is_told_where_the_modules_tests_go(tmp_path, files, home):
    # cc-bench keeps its tests at the root: "the tests folder" made it edit tests/test_report.py
    job = bug_job(tmp_path, files)
    told = kinds._test_home(job.ws, BUG, related_context(job.ws, BUG))
    assert told.startswith(home) and bool(told) == bool(home)


def test_a_bug_fix_is_told_which_lines_no_test_runs(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(
        kinds, "patch", lambda job, system, prompt, hard: seen.update(prompt=prompt) or 1 / 0
    )
    job = bug_job(tmp_path, {"test_a.py": "from pkg import a"})
    with pytest.raises(ZeroDivisionError):
        kind_of(BUG).produce(job, BUG, "")
    assert "do not run: 2." in seen["prompt"] and "test file: test_a.py" in seen["prompt"]
    assert "do not run: 2." in kind_of(BUG).agent_note(job, BUG)
