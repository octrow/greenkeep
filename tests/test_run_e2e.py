"""Whole dry runs on throwaway repos: real git, uv, ruff and pytest; only the LLM is faked."""

import subprocess
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_cli import NotLoggedInError

from greenkeep import dependabot, deps, github, llm, repair, run, workspace
from greenkeep.config import Target
from greenkeep.core import DEFAULT_REVIEW_MODEL
from greenkeep.digest import Digest
from greenkeep.findings import Finding

PYPROJECT = (
    '[project]\nname = "demo"\nversion = "0"\ndescription = "Demo"\nrequires-python = ">=3.12"\n'
)
CODE = "import os\n\n\ndef add(a, b):\n    return a + b\n"
TEST = "from demo import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
BIG = (
    "def a(x):\n    if x:\n        return 1\n    return 2\n\n\ndef b(y):\n    z = y * 2\n"
    "    return z + 1\n"
)
APPROVE = '{"approve": true, "reason": "fine"}'
REJECT = '{"approve": false, "reason": "tests assert nothing real"}'
CHAR_TEST = (
    "```python\nfrom demo import a, b\n\n\ndef test_a():\n    assert a(1) == 1\n"
    "    assert a(0) == 2\n\n\ndef test_b():\n    assert b(1) == 3\n```"
)


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def make_repo(tmp_path: Path, monkeypatch, files: dict[str, str]) -> Path:
    """A local checkout whose origin is a bare repo, like the owner's ~/dev clones."""
    monkeypatch.setattr(workspace, "CACHE", tmp_path / "cache")
    origin, src = tmp_path / "origin.git", tmp_path / "demo"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    for rel, text in {"pyproject.toml": PYPROJECT, **files}.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "."],
        ["commit", "-qm", "init"],
        ["remote", "add", "origin", str(origin)],
        ["push", "-q", "origin", "main"],
    ):
        git(src, *args)
    return src


class FakeLLM:
    """Patcher replies in order; the reviewer answers with `verdicts` in order, then approves."""

    def __init__(self, patches: list[str], verdicts: list[str] = ()) -> None:
        self.patches, self.verdicts = list(patches), list(verdicts)
        self.patch_prompts: list[str] = []
        self.reviews = 0

    def review(self, prompt: str, **kw) -> SimpleNamespace:
        self.reviews += 1
        return SimpleNamespace(text=self.verdicts.pop(0) if self.verdicts else APPROVE)

    def __call__(self, system: str, prompt: str, model: str, root: Path) -> llm.Reply:
        self.patch_prompts.append(prompt)
        text = self.patches[min(len(self.patch_prompts), len(self.patches)) - 1]
        return llm.Reply(text, "patcher", "sha")


def fake_llm(monkeypatch, patches: list[str], verdicts: list[str] = ()) -> FakeLLM:
    fake = FakeLLM(patches, verdicts)
    monkeypatch.setattr(llm, "ask", fake)
    monkeypatch.setattr(llm, "run_claude", fake.review)
    # the escalation agent changes nothing unless a test gives it files (fake_agent)
    monkeypatch.setattr(llm, "agent", lambda p, model, root: llm.Reply("nothing", model, "-"))
    return fake


def dry_run(src: Path) -> tuple[run.State, Path]:
    state = run.State(Path(":memory:"))
    opts = run.Options(push=False, budget=3, model="x", keep=True)
    run.run_repo(Target(str(src)), opts, state, Digest())
    return state, next(workspace.CACHE.glob("run-demo-*/demo"))


def test_covered_lint_finding_is_fixed_by_ruff_and_checkout_untouched(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    fake = fake_llm(monkeypatch, ["unused"])
    state, clone = dry_run(src)
    assert state.merged_today() == 1
    assert not fake.patch_prompts and fake.reviews == 0  # deterministic: no patcher, no review
    assert "import os" not in (clone / "demo.py").read_text()
    msg = git(clone, "log", "-1", "--format=%B")
    assert msg.startswith("fix: F401") and "(demo.py:1)" in msg and run.TRAILER in msg
    assert "import os" in (src / "demo.py").read_text()


def test_repo_without_tests_gets_characterization_tests(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake = fake_llm(monkeypatch, [CHAR_TEST])
    state, clone = dry_run(src)
    assert state.merged_today() == 1 and fake.reviews == 1
    assert git(clone, "log", "-1", "--format=%s").startswith("test: Add tests for")
    assert (clone / "tests/test_demo.py").is_file()


def test_bad_llm_reply_parks_finding_after_three_attempts(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake = fake_llm(monkeypatch, ["no"])
    state, _ = dry_run(src)
    assert state.merged_today() == 0
    assert len(fake.patch_prompts) == run.MAX_ATTEMPTS and fake.reviews == 0
    assert state.status("demo", "untested:demo.py") == "parked"


def test_patch_that_adds_lint_findings_is_rejected_then_retried(tmp_path, monkeypatch):
    pyproject = PYPROJECT + '[tool.ruff.lint]\nextend-select = ["E721"]\n'
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG, "pyproject.toml": pyproject})
    # E721's fix is unsafe and not one greenkeep applies, so only a new attempt can fix it
    dirty = CHAR_TEST.replace("def test_a():\n", "def test_a():\n    assert type(a(1)) == int\n")
    prompts = fake_llm(monkeypatch, [dirty, CHAR_TEST]).patch_prompts
    state, clone = dry_run(src)
    assert state.merged_today() == 1
    assert "adds lint findings" in prompts[1] and "E721" in prompts[1]
    assert "type(a(1))" not in (clone / "tests/test_demo.py").read_text()


UNUSED_VAR = "def add(a, b):\n    total = 0\n    return a + b\n"
NOQA_FIX = (
    "demo.py\n<<<<<<< SEARCH\n    total = 0\n=======\n    total = 0  # noqa: F841\n>>>>>>> REPLACE"
)
REAL_FIX = (
    "demo.py\n<<<<<<< SEARCH\n    total = 0\n    return\n=======\n    return\n>>>>>>> REPLACE"
)


def test_silencing_the_linter_is_not_a_fix(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": UNUSED_VAR, "tests/test_demo.py": TEST})
    prompts = fake_llm(monkeypatch, [NOQA_FIX, REAL_FIX]).patch_prompts
    state, clone = dry_run(src)
    assert state.merged_today() == 1
    assert "silences tools" in prompts[1]
    assert "total" not in (clone / "demo.py").read_text()


def test_redact_masks_env_values():
    assert run.redact("token=abcdef123 failed", ["abcdef123"]) == "token=*** failed"


def test_fixable_lint_in_generated_tests_is_fixed_without_an_attempt(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    # F401 has a safe fix, F841 only an unsafe one: both are fine on a brand-new test file
    dirty = CHAR_TEST.replace("```python\n", "```python\nimport os\n").replace(
        "def test_a():\n", "def test_a():\n    unused = a(1)\n"
    )
    fake = fake_llm(monkeypatch, [dirty])
    state, clone = dry_run(src)
    assert state.merged_today() == 1 and len(fake.patch_prompts) == 1
    assert "unused" not in (clone / "tests/test_demo.py").read_text()


def test_summary_picks_pytest_closing_line():
    out = "____ test_x ____\nassert 1 == 2\n==== 1 failed, 3 passed in 0.1s ====\n"
    assert workspace.summary(out) == "1 failed, 3 passed in 0.1s"


def test_summary_ignores_failed_inside_assertion_text():
    out = "E   assert {'failed': 1} == {}\nsome noise failed here\n1 failed, 2 passed in 3.40s\n"
    assert workspace.summary(out) == "1 failed, 2 passed in 3.40s"


def test_reviewer_rejection_is_fed_back_and_recorded(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake = fake_llm(monkeypatch, [CHAR_TEST], verdicts=[REJECT])
    state, clone = dry_run(src)
    assert state.merged_today() == 1 and fake.reviews == 2
    assert f"reviewer ({DEFAULT_REVIEW_MODEL}) rejected" in fake.patch_prompts[1]
    assert f"reviewed by: `{DEFAULT_REVIEW_MODEL}`" in git(clone, "log", "-1", "--format=%B")


def test_unreadable_review_is_a_rejection(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake_llm(monkeypatch, [CHAR_TEST], verdicts=["looks good to me"] * run.MAX_ATTEMPTS)
    state, _ = dry_run(src)
    assert state.merged_today() == 0
    assert state.status("demo", "untested:demo.py") == "parked"


def test_clip_keeps_reason_line_and_tail():
    text = "test suite failed: 1 failed in 2s\n" + "x" * 5000 + "\nE   assert 1 == 2"
    clipped = run.clip(text)
    assert clipped.startswith("test suite failed: 1 failed in 2s\n…\n")
    assert clipped.endswith("assert 1 == 2") and len(clipped) < 1600


def test_web_url_from_remotes():
    assert github.web_url("https://github.com/o/r.git") == "https://github.com/o/r"
    assert github.web_url("git@github.com:o/r.git") == "https://github.com/o/r"
    assert github.web_url("/tmp/origin.git") == ""


def test_in_a_boost_a_new_test_file_is_held_to_the_repo_rules_only(tmp_path, monkeypatch):
    # RUF005 is a boost rule outside ruff's defaults: the test file is new, nothing to improve
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake_llm(monkeypatch, [CHAR_TEST.replace("assert a(0) == 2", "assert [0] + [a(0)] == [0, 2]")])
    state = run.State(Path(":memory:"))
    run.run_repo(Target(str(src), boost=True), run.Options(False, 3, "x", True), state, Digest())
    assert state.merged_today() == 1


@pytest.mark.parametrize(
    "why", ["claude timed out after 600s", "claude stopped: Reached maximum number of turns (40)"]
)
def test_an_attempt_out_of_time_or_turns_counts_and_the_finding_waits_for_the_next_run(
    tmp_path, monkeypatch, why
):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    calls = []

    def hang(*_):
        calls.append(1)
        raise run.ClaudeCliError(why)

    monkeypatch.setattr(llm, "ask", hang)
    state, _ = dry_run(src)
    assert len(calls) == 1
    assert state.attempts("demo", "untested:demo.py") == 1
    assert state.status("demo", "untested:demo.py") == "open"


def test_a_logged_out_claude_stops_the_repo_without_counting_an_attempt(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})

    def logged_out(*_):
        raise NotLoggedInError("claude reports 'Not logged in'")

    monkeypatch.setattr(llm, "ask", logged_out)
    state = run.State(Path(":memory:"))
    with pytest.raises(NotLoggedInError):
        run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, Digest())
    assert state.attempts("demo", "untested:demo.py") == 0


def test_parked_findings_in_a_row_put_the_repo_in_cool_down(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG, "other.py": BIG})
    fake_llm(monkeypatch, ["no"])
    state, digest = run.State(Path(":memory:")), Digest()
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    assert state.cool_down_of("demo").repo_head == git(src, "rev-parse", "HEAD").strip()
    assert "cool-down until" in digest.problems[0]


def test_repo_in_cool_down_still_gets_security_fixes_and_dependabot(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    state, digest = run.State(Path(":memory:")), Digest()
    state.cool_down("demo", git(src, "rev-parse", "HEAD").strip(), workspace.tool_head())
    vuln = Finding(
        "vuln",
        "pillow==12.0",
        "uv.lock",
        0,
        "pillow 11: GHSA-1",
        "vuln:pillow:GHSA-1",
        title="Fix GHSA-1: bump pillow to 12.0",
    )
    monkeypatch.setattr(deps, "collect", lambda ws: [vuln])
    worked, dependabot_runs = [], []
    monkeypatch.setattr(run, "work", lambda job, f: worked.append(f.fingerprint) or False)
    monkeypatch.setattr(dependabot, "merge_safe", lambda *a: dependabot_runs.append(1))
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    assert worked == ["vuln:pillow:GHSA-1"] and dependabot_runs == [1]  # untested:demo.py waits
    assert digest.cooling == 1 and digest.clean == 0


def test_a_reverted_merge_cools_the_repo_down_without_working_it(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    sha = git(src, "rev-parse", "HEAD").strip()
    git(src, "commit", "-q", "--allow-empty", "-m", f"Revert\n\nThis reverts commit {sha}.")
    git(src, "push", "-q", "origin", "main")
    state, digest = run.State(Path(":memory:")), Digest()
    state.set("demo", "fp", status="merged", pr=7, sha=sha)
    monkeypatch.setattr(run, "work", lambda job, f: pytest.fail("a reverted repo is not worked"))
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    assert state.status("demo", "fp") == "reverted"
    assert state.cool_down_of("demo").repo_head == git(src, "rev-parse", "HEAD").strip()
    assert digest.problems == [
        f"demo: greenkeep merge #7 was reverted, cool-down until {state.cool_down_of('demo').until}"
    ]


def test_a_new_commit_in_the_repo_lifts_its_cool_down(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    state, digest = run.State(Path(":memory:")), Digest()
    state.cool_down("demo", "an-older-head", workspace.tool_head())
    fake_llm(monkeypatch, [CHAR_TEST])
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    assert state.cool_down_of("demo") is None and digest.cooling == 0


def test_an_updated_greenkeep_lifts_every_cool_down(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    state, digest = run.State(Path(":memory:")), Digest()
    state.cool_down("demo", git(src, "rev-parse", "HEAD").strip(), "an-older-greenkeep")
    fake_llm(monkeypatch, [CHAR_TEST])
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    assert state.cool_down_of("demo") is None


def test_test_root_runs_the_suite_from_its_folder(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"app/demo.py": CODE, "app/test_demo.py": TEST})
    ws = workspace.clone(Target(str(src), tests="app"))
    workspace.sync(ws)
    tests = workspace.run_tests(ws)
    assert tests.ok and "app/demo.py" in tests.cov["files"]  # paths stay repo-relative


def test_a_test_root_with_its_own_project_gets_its_extras(tmp_path, monkeypatch):
    # chat-watch's bot/: a separate uv project whose pytest plugins live in its own `dev` extra
    bot = (
        PYPROJECT.replace('"demo"', '"bot"')
        + '\n[project.optional-dependencies]\ndev = ["pytest-timeout"]\n'
    )
    plugin_test = "import pytest_timeout\n\n\ndef test_plugin():\n    assert pytest_timeout\n"
    src = make_repo(
        tmp_path, monkeypatch, {"bot/pyproject.toml": bot, "bot/tests/test_plugin.py": plugin_test}
    )
    ws = workspace.clone(Target(str(src), tests="bot"))
    workspace.sync(ws)
    assert workspace.run_tests(ws).ok


RUFF_UP_I = '\n[tool.ruff.lint]\nselect = ["UP", "I"]\n'
OLD_IMPORT = (
    "from os import sep\nfrom typing import Iterator\n\n\n"
    "def parts(p: str) -> Iterator[str]:\n    yield from p.split(sep)\n"
)
PARTS_TEST = "from demo import parts\n\n\ndef test_parts():\n    assert list(parts('a')) == ['a']\n"


def test_ruff_fix_also_fixes_the_lint_it_introduces(tmp_path, monkeypatch):
    # UP035 rewrites the import in place, which leaves the import block unsorted (I001)
    src = make_repo(
        tmp_path,
        monkeypatch,
        {
            "pyproject.toml": PYPROJECT + RUFF_UP_I,
            "demo.py": OLD_IMPORT,
            "tests/test_demo.py": PARTS_TEST,
        },
    )
    fake = fake_llm(monkeypatch, ["unused"])
    state, clone = dry_run(src)
    assert state.merged_today() == 1 and not fake.patch_prompts
    assert (
        (clone / "demo.py")
        .read_text()
        .startswith("from collections.abc import Iterator\nfrom os import sep\n")
    )


CLAMP = (
    "def clamp(x, lo, hi):\n    if x < lo:\n        return lo\n    if x > hi:\n"
    "        return lo\n    return x\n"
)
CLAMP_TEST = (
    "from demo import clamp\n\n\ndef test_clamp():\n    assert clamp(5, 0, 10) == 5\n"
    "    assert clamp(-1, 0, 10) == 0\n    assert clamp(11, 0, 10) is not None\n"
)
CLAIMS = (
    '{"bugs": [{"line": 5, "title": "clamp returns lo above hi", '
    '"why": "clamp(11, 0, 10) gives 0, should be 10"}]}'
)
FIX = (
    "demo.py\n<<<<<<< SEARCH\n    if x > hi:\n        return lo\n=======\n"
    "    if x > hi:\n        return hi\n>>>>>>> REPLACE\n"
)


def bug_test(body: str) -> str:
    return (
        "tests/test_clamp_above.py\n<<<<<<< SEARCH\n=======\nfrom demo import clamp\n\n\n"
        f"def test_clamp_above_hi():\n    {body}\n>>>>>>> REPLACE\n"
    )


def hunt_run(tmp_path, monkeypatch, patch: str) -> tuple[run.State, FakeLLM]:
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    fake = fake_llm(monkeypatch, [patch])
    replies = {llm.HUNT_SYSTEM: CLAIMS, llm.SKEPTIC_SYSTEM: '{"keep": [0]}'}

    def claude(prompt: str, **kw) -> SimpleNamespace:
        for system, text in replies.items():
            if prompt.startswith(system):
                return SimpleNamespace(text=text)
        return fake.review(prompt, **kw)

    monkeypatch.setattr(llm, "run_claude", claude)
    state = run.State(Path(":memory:"))
    opts = run.Options(push=False, budget=3, model="x", keep=True)
    run.run_repo(Target(str(src), hunt=True), opts, state, Digest())
    return state, fake


def test_hunted_bug_is_fixed_test_first(tmp_path, monkeypatch):
    state, fake = hunt_run(tmp_path, monkeypatch, FIX + bug_test("assert clamp(11, 0, 10) == 10"))
    assert state.merged_today() == 1 and fake.reviews == 1
    clone = next(workspace.CACHE.glob("run-demo-*/demo"))
    assert "return hi" in (clone / "demo.py").read_text()
    assert (clone / "tests/test_clamp_above.py").exists()


def test_a_test_that_passes_without_the_fix_does_not_prove_the_bug(tmp_path, monkeypatch):
    state, fake = hunt_run(tmp_path, monkeypatch, FIX + bug_test("assert clamp(5, 0, 10) == 5"))
    assert state.merged_today() == 0 and fake.reviews == 0
    assert "does not show the bug" in fake.patch_prompts[-1]


def test_nothing_hunted_when_the_skeptic_refutes_every_claim(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    fake = fake_llm(monkeypatch, ["unused"])
    calls = []

    def claude(prompt: str, **kw) -> SimpleNamespace:
        calls.append(prompt)
        return SimpleNamespace(
            text=CLAIMS if prompt.startswith(llm.HUNT_SYSTEM) else '{"keep": []}'
        )

    monkeypatch.setattr(llm, "run_claude", claude)
    state = run.State(Path(":memory:"))
    opts = run.Options(push=False, budget=3, model="x", keep=False)
    for _ in range(3):  # two empty hunts, then the unchanged module is left alone
        run.run_repo(Target(str(src), hunt=True), opts, state, Digest())
    assert len(calls) == 4 and not fake.patch_prompts


def test_a_bug_fix_may_not_edit_an_existing_test(tmp_path, monkeypatch):
    edit = (
        "tests/test_demo.py\n<<<<<<< SEARCH\n    assert clamp(11, 0, 10) is not None\n"
        "=======\n    assert clamp(11, 0, 10) == 10\n>>>>>>> REPLACE\n"
    )
    state, fake = hunt_run(tmp_path, monkeypatch, FIX + edit)
    assert state.merged_today() == 0
    assert "never changed or removed ones" in fake.patch_prompts[-1]


def test_an_unreadable_hunter_reply_leaves_the_module_for_the_next_run(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    fake_llm(monkeypatch, ["unused"])
    calls = []

    def claude(prompt: str, **kw) -> SimpleNamespace:
        calls.append(prompt)
        return SimpleNamespace(text="I could not decide.")

    monkeypatch.setattr(llm, "run_claude", claude)
    state = run.State(Path(":memory:"))
    opts = run.Options(push=False, budget=3, model="x", keep=False)
    for _ in range(2):
        run.run_repo(Target(str(src), hunt=True), opts, state, Digest())
    assert len(calls) == 2


def test_the_repos_addopts_still_apply_without_its_coverage_options(tmp_path, monkeypatch):
    pyproject = PYPROJECT + (
        '[tool.pytest.ini_options]\naddopts = "--cov=demo -m \'not slow\'"\nmarkers = ["slow"]\n'
    )
    slow = "import pytest\n\n\n@pytest.mark.slow\ndef test_needs_a_server():\n    assert False\n"
    src = make_repo(
        tmp_path,
        monkeypatch,
        {
            "demo.py": CODE,
            "tests/test_demo.py": TEST,
            "tests/test_slow.py": slow,
            "pyproject.toml": pyproject,
        },
    )
    fake_llm(monkeypatch, ["unused"])
    state, _ = dry_run(src)
    assert state.merged_today() == 1  # baseline green: the slow test stayed deselected


NO_DESCRIPTION = PYPROJECT.replace('description = "Demo"\n', "")
DESCRIBE = (
    'pyproject.toml\n<<<<<<< SEARCH\nversion = "0"\n=======\nversion = "0"\n'
    'description = "Adds numbers."\n>>>>>>> REPLACE\n'
)


def test_missing_description_is_written_reviewed_and_merged(tmp_path, monkeypatch):
    src = make_repo(
        tmp_path,
        monkeypatch,
        {
            "demo.py": CODE.replace("import os\n\n\n", ""),
            "tests/test_demo.py": TEST,
            "pyproject.toml": NO_DESCRIPTION,
        },
    )
    fake = fake_llm(monkeypatch, [DESCRIBE])
    state, clone = dry_run(src)
    assert state.merged_today() == 1 and fake.reviews == 1
    assert 'description = "Adds numbers."' in (clone / "pyproject.toml").read_text()


def test_a_readiness_fix_may_change_only_its_own_field(tmp_path, monkeypatch):
    src = make_repo(
        tmp_path,
        monkeypatch,
        {
            "demo.py": CODE.replace("import os\n\n\n", ""),
            "tests/test_demo.py": TEST,
            "pyproject.toml": NO_DESCRIPTION,
        },
    )
    # inside [project], but not the field the finding is about
    sneaky = DESCRIBE + (
        'pyproject.toml\n<<<<<<< SEARCH\nrequires-python = ">=3.12"\n=======\n'
        'requires-python = ">=3.11"\n>>>>>>> REPLACE\n'
    )
    fake = fake_llm(monkeypatch, [sneaky])
    state, _ = dry_run(src)
    assert state.merged_today() == 0
    assert "only [project] description" in fake.patch_prompts[-1]


def test_owner_hears_about_a_missing_license_once(tmp_path):
    ws = SimpleNamespace(name="demo", root=tmp_path)
    state = run.State(Path(":memory:"))
    digests = [Digest(), Digest()]
    for digest in digests:
        run._tell_owner(ws, state, digest)
        digest.mark_told(state)
    assert digests[0].owner == ["demo: has no LICENSE: pick one", "demo: has no README.md"]
    assert digests[1].owner == []


def test_a_bug_test_may_be_appended_where_the_repo_keeps_its_tests(tmp_path, monkeypatch):
    append = (
        "tests/test_demo.py\n<<<<<<< SEARCH\n    assert clamp(11, 0, 10) is not None\n"
        "=======\n    assert clamp(11, 0, 10) is not None\n\n\n"
        "def test_clamp_above_hi():\n    assert clamp(11, 0, 10) == 10\n>>>>>>> REPLACE\n"
    )
    state, _ = hunt_run(tmp_path, monkeypatch, FIX + append)
    assert state.merged_today() == 1


def test_issues_of_findings_no_longer_reported_are_closed(monkeypatch):
    state = run.State(Path(":memory:"))
    issues = {
        "ruff:F401:a.py:1": 1,  # the owner fixed it: closed
        "ruff:C901:a.py:2": 2,  # a boost rule outside a boost: closed until the next boost
        "bug:a.py:3:x": 3,  # bugs never show up in a baseline: kept
        "untested:b.py": 4,  # covered now: closed
        "vuln:pillow:GHSA-1": 5,  # superseded by a newer advisory: closed
        "vuln:requests:GHSA-9": 6,  # pip-audit may just have failed: kept
        "outdated:typer:0.27.3": 7,
    }  # still reported: kept
    for fp, issue in issues.items():
        state.set("demo", fp, issue=issue)
    current = [
        Finding("vuln", "r", "uv.lock", 0, "m", "vuln:pillow:GHSA-1+GHSA-2"),
        Finding("outdated", "r", "uv.lock", 0, "m", "outdated:typer:0.27.3"),
    ]
    boost_lint = [Finding("ruff", "C901", "a.py", 2, "m", "ruff:C901:a.py:2")]
    monkeypatch.setattr(run, "lint", lambda ws, *p: boost_lint if ws.extra_rules else [])
    # no real gh: CI has no token
    monkeypatch.setattr(github, "merged_pr", lambda ws, branch: None)
    monkeypatch.setattr(github, "abandon", lambda ws, branch: True)
    closed = []
    reasons = {}
    monkeypatch.setattr(
        github,
        "close_issue",
        lambda ws, n, why: closed.append(n) or reasons.update({n: why}) or True,
    )
    ws = workspace.Workspace("demo", Path("."), Path("."))
    tests = workspace.TestRun(True, {"totals": {"percent_covered": 50.0}}, "")
    job = SimpleNamespace(ws=ws, state=state, base=run.Baseline(tests, frozenset(), current))
    run.close_vanished(job)
    assert sorted(closed) == [1, 2, 4, 5]
    assert "boost" in reasons[2] and "boost" not in reasons[1]
    assert state.open_issues("demo") and state.issue("demo", "ruff:F401:a.py:1") is None


def test_issues_of_parked_findings_are_closed_as_given_up(monkeypatch):
    state = run.State(Path(":memory:"))
    for fp, issue, status in (
        ("untested:old.py", 1, "parked"),  # parked before ADR 0004 left it open: closed
        ("ruff:F401:a.py:1", 3, "parked"),  # any kind: closed
        ("untested:open.py", 4, "open"),  # still being worked: kept
    ):
        state.set("demo", fp, issue=issue, status=status)
    closed = []
    monkeypatch.setattr(github, "give_up", lambda ws, n, why: closed.append(n) or True)
    job = SimpleNamespace(ws=workspace.Workspace("demo", Path("."), Path(".")), state=state)
    run.close_parked(job)
    assert sorted(closed) == [1, 3]
    assert state.issue("demo", "untested:old.py") is None
    assert state.status("demo", "untested:old.py") == "parked"


def test_giving_up_closes_the_issue_with_every_reason(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    state = run.State(Path(":memory:"))
    f = Finding("untested", "coverage", "demo.py", 1, "m", "untested:demo.py", title="t")
    state.set("demo", f.fingerprint, issue=7, status="parked", attempts=run.MAX_ATTEMPTS)
    given = {}
    monkeypatch.setattr(github, "give_up", lambda ws, n, why: given.update({n: why}) or True)
    ws = workspace.Workspace("demo", src, tmp_path, "main")
    job = SimpleNamespace(ws=ws, state=state, digest=Digest(), opts=SimpleNamespace(push=False))
    run._give_up(job, f, 7, ["no SEARCH/REPLACE blocks", "test suite failed: 1 failed"])
    assert given == {7: ["no SEARCH/REPLACE blocks", "test suite failed: 1 failed"]}
    assert (
        state.status("demo", f.fingerprint) == "parked"
        and state.issue("demo", f.fingerprint) is None
    )


def test_a_parked_finding_is_tried_again_once_its_file_changes(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG, "other.py": "x = 1\n"})
    state = run.State(Path(":memory:"))
    f = Finding("untested", "coverage", "demo.py", 1, "m", "untested:demo.py")
    state.set("demo", f.fingerprint, status="parked", attempts=3)
    ws = workspace.Workspace("demo", src, tmp_path)
    tests = workspace.TestRun(True, {}, "")
    job = SimpleNamespace(ws=ws, state=state, base=run.Baseline(tests, frozenset(), [f]))
    run.revive_parked(job)  # parked before its head was kept: counted from now on
    for name, revived in (("other.py", False), ("demo.py", True)):
        (src / name).write_text((src / name).read_text() + "\n# changed\n")
        git(src, "commit", "-qam", f"change {name}")
        run.revive_parked(job)
        assert state.is_workable("demo", f.fingerprint) is revived
    assert state.attempts("demo", f.fingerprint) == 0


def fake_agent(monkeypatch, files: dict[str, str]) -> list[str]:
    """The escalation agent edits the clone itself; this one writes `files` there."""
    prompts = []

    def agent(prompt: str, model: str, root: Path) -> llm.Reply:
        prompts.append(prompt)
        for rel, text in files.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        return llm.Reply("wrote the tests", model, "sha")

    monkeypatch.setattr(llm, "agent", agent)
    return prompts


def test_a_finding_the_patcher_gave_up_on_gets_the_agent(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake = fake_llm(monkeypatch, ["no"])
    code = CHAR_TEST.removeprefix("```python\n").removesuffix("```")
    # what its own pytest and `uv run` leave behind must not count as its change
    junk = {"tests/__pycache__/x.pyc": "", "uv.lock": "version = 1\n"}
    prompts = fake_agent(monkeypatch, {"tests/test_demo.py": code, **junk})
    state, clone = dry_run(src)
    assert len(fake.patch_prompts) == run.MAX_ATTEMPTS and len(prompts) == 1
    assert "no SEARCH/REPLACE" in prompts[0] or "code block" in prompts[0]  # what failed
    assert state.status("demo", "untested:demo.py") == "merged" and fake.reviews == 1
    assert (clone / "tests/test_demo.py").is_file()


def test_an_agent_that_changes_nothing_leaves_the_finding_parked(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {})
    state, _ = dry_run(src)
    assert len(prompts) == 1 and state.status("demo", "untested:demo.py") == "parked"


def test_a_run_escalates_at_most_twice_and_the_next_finding_waits_for_its_turn(
    tmp_path, monkeypatch
):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    fake = fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {})
    state = run.State(Path(":memory:"))
    digest = Digest(escalated=["a: x", "b: y"])
    opts = run.Options(push=False, budget=3, model="x", keep=True)
    run.run_repo(Target(str(src)), opts, state, digest)
    # no slot left: not given up before the agent had its try
    assert not prompts and not digest.parked
    assert state.is_workable("demo", "untested:demo.py")
    assert state.attempts("demo", "untested:demo.py") == run.MAX_ATTEMPTS
    # the next run has a slot: one more patcher attempt, then the agent
    run.run_repo(Target(str(src)), opts, state, Digest())
    assert len(prompts) == 1 and len(fake.patch_prompts) == run.MAX_ATTEMPTS + 1
    assert state.status("demo", "untested:demo.py") == "parked"


RED = {
    "demo.py": "import os\n\n\ndef add(a, b):\n    return a - b\n\n\ndef one():\n    return 1\n",
    "tests/test_demo.py": (
        "from demo import add, one\n\n\ndef test_add():\n    assert add(1, 2) == 3\n\n\n"
        "def test_one():\n    assert one() == 1\n"
    ),
}


def red_run(src: Path, state: run.State) -> Digest:
    digest = Digest()
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", True), state, digest)
    return digest


def test_a_red_suite_gets_the_agent_and_its_fix_is_merged(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, RED)
    fake = fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {"demo.py": RED["demo.py"].replace("a - b", "a + b")})
    digest = red_run(src, run.State(Path(":memory:")))
    assert len(prompts) == 1 and "1 failed, 1 passed" in prompts[0] and fake.reviews == 1
    assert digest.merged == ["demo: the test suite is green again (agent)"] and not digest.problems
    clone = next(workspace.CACHE.glob("run-demo-*/demo"))
    assert "a + b" in git(clone, "show", "HEAD:demo.py")


def test_an_agent_that_drops_the_failing_test_is_rejected_once_per_commit(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, RED)
    fake = fake_llm(monkeypatch, ["no"])
    only_one = "from demo import one\n\n\ndef test_one():\n    assert one() == 1\n"
    prompts = fake_agent(monkeypatch, {"tests/test_demo.py": only_one})
    state = run.State(Path(":memory:"))
    digest = red_run(src, state)
    assert fake.reviews == 0 and digest.merged == []
    assert digest.owner == [
        "demo: baseline tests are red in a clean clone, and the heal did not fix them"
    ]
    assert digest.problems == []
    red_run(src, state)
    assert len(prompts) == 1  # the same commit gets no second try


def test_giving_up_after_a_refused_merge_parks_the_base_head_not_the_fix_commit(
    tmp_path, monkeypatch
):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": BIG})
    base_head = git(src, "rev-parse", "HEAD").strip()
    state = run.State(Path(":memory:"))
    f = Finding("untested", "coverage", "demo.py", 1, "m", "untested:demo.py", title="t")
    state.set("demo", f.fingerprint, status="parked")
    ws = workspace.Workspace("demo", src, tmp_path, "main")
    (src / "demo.py").write_text("fix = 1\n")
    ws.git("add", "-A")  # what run.commit leaves behind when the merge is then refused
    ws.git("checkout", "-q", "-B", "greenkeep/x")
    ws.git("commit", "-qam", "fix")
    abandoned = []
    monkeypatch.setattr(github, "abandon", lambda ws, branch: abandoned.append(branch))
    job = SimpleNamespace(ws=ws, state=state, digest=Digest(), opts=SimpleNamespace(push=True))
    run._give_up(job, f, None, ["merge refused"])
    assert abandoned == [run._branch(f)]  # the PR and its branch do not hang
    assert state.parked_heads("demo", "other") == {f.fingerprint: base_head}


TODAY_TICK = f"- [x] ✅ {date.today().isoformat()} "
PLAN_ITEM = "`demo.py:5` clamp returns lo above hi"


def plan_run(tmp_path, monkeypatch, patch: str) -> tuple[run.State, FakeLLM, Path]:
    files = {
        "demo.py": CLAMP,
        "tests/test_demo.py": CLAMP_TEST,
        "PLAN.md": f"## Bugs\n\n- [ ] {PLAN_ITEM}\n",
    }
    src = make_repo(tmp_path, monkeypatch, files)
    fake = fake_llm(monkeypatch, [patch])
    state, clone = dry_run(src)
    return state, fake, clone


def test_a_plan_item_is_fixed_test_first_and_ticked_in_the_same_commit(tmp_path, monkeypatch):
    state, _, clone = plan_run(
        tmp_path, monkeypatch, FIX + bug_test("assert clamp(11, 0, 10) == 10")
    )
    assert state.merged_today() == 1
    assert (clone / "PLAN.md").read_text() == f"## Bugs\n\n{TODAY_TICK}{PLAN_ITEM}\n"
    assert set(git(clone, "show", "--name-only", "--format=", "HEAD").split()) == {
        "PLAN.md",
        "demo.py",
        "tests/test_clamp_above.py",
    }
    assert git(clone, "log", "-1", "--format=%s").startswith("fix: ")


def test_a_model_edit_of_plan_md_is_rejected(tmp_path, monkeypatch):
    tick = (
        "PLAN.md\n<<<<<<< SEARCH\n- [ ] `demo.py:5`\n=======\n- [x] `demo.py:5`\n>>>>>>> REPLACE\n"
    )
    patch = FIX + bug_test("assert clamp(11, 0, 10) == 10") + tick
    state, fake, _ = plan_run(tmp_path, monkeypatch, patch)
    assert state.merged_today() == 0
    assert "nothing else" in fake.patch_prompts[-1]


def test_a_plan_item_that_is_gone_closes_its_issue():
    assert run._vanished(None, "plan:0123456789", set())


def work_order(monkeypatch, candidates, hunted, limit=10) -> tuple[list[str], list[bool]]:
    asked, worked = [], []
    monkeypatch.setattr(run, "_candidates", lambda job: candidates)
    monkeypatch.setattr(run, "_hunted", lambda job, on: asked.append(on) or hunted)
    monkeypatch.setattr(run, "_within_budget", lambda job, f: True)
    monkeypatch.setattr(run, "work", lambda job, f: worked.append(f.rule) or False)
    monkeypatch.setattr(run, "MAX_FINDINGS_PER_REPO", limit)
    job = SimpleNamespace(
        ws=SimpleNamespace(name="r"),
        state=SimpleNamespace(status=lambda *a: "open", attempts=lambda *a: 0, rows=list),
        digest=SimpleNamespace(clean=0, waiting=[], problems=[], escalated=[]),
    )
    run._work_repo(job, hunting=True)
    return worked, asked


def kind_finding(kind: str, rule: str) -> Finding:
    return Finding(kind, rule, "a.py", 1, "m", f"{kind}:{rule}")


STYLE = kind_finding("ruff", "E501")
TESTS = kind_finding("untested", "tests")
BUG = kind_finding("bug", "hunted")
PLANNED = kind_finding("plan", "planned")
URGENT = kind_finding("ruff", "F401")


def test_hunted_bugs_go_before_missing_tests_and_style(monkeypatch):
    worked, asked = work_order(monkeypatch, [TESTS, STYLE], [BUG])
    assert worked == ["hunted", "tests", "E501"] and asked == [True]


@pytest.mark.parametrize("urgent", [PLANNED, URGENT])
def test_no_hunt_while_a_plan_item_or_urgent_lint_waits(monkeypatch, urgent):
    worked, asked = work_order(monkeypatch, [urgent, TESTS], [BUG])
    assert worked == [urgent.rule, "tests"] and asked == []


def test_a_hunt_that_finds_nothing_leaves_the_order_as_it_was(monkeypatch):
    worked, _ = work_order(monkeypatch, [TESTS, STYLE], [])
    assert worked == ["tests", "E501"]


def test_the_cut_applies_to_the_list_with_the_hunted_bugs_in_it(monkeypatch):
    worked, _ = work_order(monkeypatch, [TESTS, STYLE], [BUG], limit=2)
    assert worked == ["hunted", "tests"]


def parked_run(
    monkeypatch, found: list[Finding], status: str = "parked", attempts=None, spent=False
) -> SimpleNamespace:
    """What `_work_repo` does when every finding it works gets this status."""
    out = SimpleNamespace(cooled=[], tried=[], marked=[])
    monkeypatch.setattr(run, "_ordered", lambda job, hunting: found)
    monkeypatch.setattr(run, "_within_budget", lambda job, f: True)
    monkeypatch.setattr(run, "work", lambda job, f: out.tried.append(f.rule) or False)
    monkeypatch.setattr(run, "tool_head", lambda: "t")
    monkeypatch.setattr(run.hunt, "record_empty_hunt", lambda job, path: out.marked.append(path))
    job = SimpleNamespace(
        ws=SimpleNamespace(name="r", git=lambda *a: "head"),
        state=SimpleNamespace(
            status=lambda *a: status,
            attempts=lambda repo, fp: (attempts or {}).get(fp.split(":", 1)[1], 0),
            rows=list,
            cool_down=lambda *a: out.cooled.append(1) or "soon",
        ),
        digest=SimpleNamespace(clean=0, waiting=[], problems=[], escalated=["a", "b"] * spent),
    )
    run._work_repo(job)
    return out


@pytest.mark.parametrize("kind", ["bug", "plan"])
def test_parked_bugs_and_plan_items_do_not_cool_the_repo_down(monkeypatch, kind):
    parked = [kind_finding(kind, "x"), kind_finding(kind, "y"), kind_finding(kind, "z")]
    assert parked_run(monkeypatch, parked).cooled == []
    mixed = [kind_finding(kind, "x"), kind_finding("ruff", "E1"), kind_finding(kind, "y")]
    assert parked_run(monkeypatch, [*mixed, kind_finding("ruff", "E2")]).cooled == [1]


def test_two_parked_lint_findings_still_cool_the_repo_down(monkeypatch):
    out = parked_run(monkeypatch, [kind_finding("ruff", "E1"), kind_finding("ruff", "E2")])
    assert out.cooled == [1]


@pytest.mark.parametrize("kind", ["bug", "plan"])
def test_after_two_parked_claims_a_run_skips_the_other_claims_but_not_the_rest(monkeypatch, kind):
    found = [kind_finding(kind, c) for c in "xyz"] + [TESTS, STYLE]
    out = parked_run(monkeypatch, found)
    assert out.tried == ["x", "y", "tests", "E501"] and out.cooled == [1]
    # the two lint findings parked in a row: that cool-down is the lint's own, not the claims'
    assert parked_run(monkeypatch, found[:3]).tried == ["x", "y"]


@pytest.mark.parametrize("kind", ["bug", "plan"])
def test_claims_waiting_for_a_slot_count_toward_the_claim_limit(monkeypatch, kind):
    found = [kind_finding(kind, c) for c in "xyz"] + [TESTS]
    # used up in this run
    out = parked_run(monkeypatch, found, status="open", attempts={"x": 3, "y": 3}, spent=False)
    assert out.tried == ["x", "y", "tests"] and out.cooled == []
    # waiting since an earlier run: not worked, and no other claim is
    out = parked_run(monkeypatch, found, status="open", attempts={"x": 3, "y": 3}, spent=True)
    assert out.tried == ["tests"] and out.cooled == []


def test_a_hunt_whose_bugs_all_parked_counts_as_an_empty_hunt(monkeypatch):
    bugs = [kind_finding("bug", "x"), kind_finding("bug", "y")]
    assert parked_run(monkeypatch, bugs).marked == ["a.py"]
    assert parked_run(monkeypatch, bugs, status="open").marked == []
    assert parked_run(monkeypatch, [PLANNED]).marked == []


def test_a_hunt_that_always_parks_is_left_alone_after_two_runs(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    fake = fake_llm(monkeypatch, ["no edits in this reply"])
    calls = []

    def claude(prompt: str, **kw) -> SimpleNamespace:
        calls.append(prompt)
        text = {llm.HUNT_SYSTEM: CLAIMS, llm.SKEPTIC_SYSTEM: '{"keep": [0]}'}
        for system, reply in text.items():
            if prompt.startswith(system):
                return SimpleNamespace(text=reply)
        return fake.review(prompt, **kw)

    monkeypatch.setattr(llm, "run_claude", claude)
    state = run.State(Path(":memory:"))
    opts = run.Options(push=False, budget=3, model="x", keep=False)
    for _ in range(4):
        run.run_repo(Target(str(src), hunt=True), opts, state, Digest())
    hunts = [c for c in calls if c.startswith(llm.HUNT_SYSTEM)]
    assert len(hunts) == 2  # each parked hunt counted as empty: the unchanged module is left alone


MODULES = {f"m{i}.py": BIG for i in range(4)}


def spent_run(target: Target, state: run.State) -> Digest:
    """A run whose agent slots went to earlier repos."""
    digest = Digest(escalated=["a: x", "b: y"])
    run.run_repo(target, run.Options(push=False, budget=3, model="x", keep=False), state, digest)
    return digest


def test_with_the_slots_spent_a_hopeless_repo_stops_costing_model_calls(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, MODULES)
    fake = fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {})
    state = run.State(Path(":memory:"))
    calls, digests = [], []
    for _ in range(3):
        digests.append(spent_run(Target(str(src)), state))
        calls.append(len(fake.patch_prompts))
    # two findings use up their attempts a run; once all four wait, nothing is called
    assert calls == [6, 12, 12]
    assert state.cool_down_of("demo") is None and not prompts
    assert digests[-1].clean == 0 and "wait for an agent slot" in digests[-1].problems[0]
    # a later run with free slots takes them to the agent
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", False), state, Digest())
    assert len(prompts) == 2 and len(fake.patch_prompts) == 14


def test_with_free_slots_two_parks_still_cool_the_repo_down(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, MODULES)
    fake = fake_llm(monkeypatch, ["no"])
    state = run.State(Path(":memory:"))
    calls = []
    for _ in range(3):
        run.run_repo(Target(str(src)), run.Options(False, 3, "x", False), state, Digest())
        calls.append(len(fake.patch_prompts))
    assert calls == [6, 6, 6] and state.cool_down_of("demo") is not None


def test_a_bug_waiting_for_a_slot_is_not_hunted_again(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    fake = fake_llm(monkeypatch, ["no edits in this reply"])
    prompts = fake_agent(monkeypatch, {})
    calls = []

    def claude(prompt: str, **kw) -> SimpleNamespace:
        calls.append(prompt)
        text = {llm.HUNT_SYSTEM: CLAIMS, llm.SKEPTIC_SYSTEM: '{"keep": [0]}'}
        for system, reply in text.items():
            if prompt.startswith(system):
                return SimpleNamespace(text=reply)
        return fake.review(prompt, **kw)

    monkeypatch.setattr(llm, "run_claude", claude)
    state = run.State(Path(":memory:"))
    for _ in range(3):
        digest = spent_run(Target(str(src), hunt=True), state)
    assert len(calls) == 2 and len(fake.patch_prompts) == run.MAX_ATTEMPTS
    assert digest.clean == 0 and "wait for an agent slot" in digest.problems[0]
    opts = run.Options(push=False, budget=3, model="x", keep=False)
    run.run_repo(Target(str(src), hunt=True), opts, state, Digest())
    assert len(prompts) == 1


def hopeless_hunter(monkeypatch) -> list[str]:
    """A hunt that claims a bug nobody can fix; returns the Hunter and Skeptic prompts."""
    fake = fake_llm(monkeypatch, ["no edits in this reply"])
    calls = []

    def claude(prompt: str, **kw) -> SimpleNamespace:
        text = {llm.HUNT_SYSTEM: CLAIMS, llm.SKEPTIC_SYSTEM: '{"keep": [0]}'}
        for system, reply in text.items():
            if prompt.startswith(system):
                calls.append(prompt)
                return SimpleNamespace(text=reply)
        return fake.review(prompt, **kw)

    monkeypatch.setattr(llm, "run_claude", claude)
    return calls


def test_a_waiting_bug_whose_line_is_gone_no_longer_holds_the_hunt(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    calls = hopeless_hunter(monkeypatch)
    state = run.State(Path(":memory:"))
    spent_run(Target(str(src), hunt=True), state)
    (src / "demo.py").write_text("# moved\n" + CLAMP)
    git(src, "commit", "-qam", "rewrite")
    git(src, "push", "-q", "origin", "main")
    digest = spent_run(Target(str(src), hunt=True), state)
    assert len(calls) == 4  # hunted again
    assert not any("wait for an agent slot" in p for p in digest.problems[1:])


def test_a_waiting_bug_promises_no_retry_when_the_repo_is_not_hunted(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CLAMP, "tests/test_demo.py": CLAMP_TEST})
    hopeless_hunter(monkeypatch)
    state = run.State(Path(":memory:"))
    spent_run(Target(str(src), hunt=True), state)
    digest = spent_run(Target(str(src), hunt=False), state)
    assert digest.clean == 1 and not digest.problems


def test_waiting_tests_count_toward_the_parked_tests_cap(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {f"m{i}.py": BIG for i in range(9)})
    fake = fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {})
    state = run.State(Path(":memory:"))
    calls = []
    for _ in range(4):
        digest = spent_run(Target(str(src)), state)
        calls.append(len(fake.patch_prompts))
    assert calls == [6, 12, 12, 12] and "wait for an agent slot" in digest.problems[0]
    # the cap never blocks a waiting finding: with free slots each of the four gets the agent
    for _ in range(2):
        state.lift_cool_down("demo")
        run.run_repo(Target(str(src)), run.Options(False, 3, "x", False), state, Digest())
    assert len(prompts) == 4 and len(fake.patch_prompts) == 16
    assert [r["status"] for r in state.rows()] == ["parked"] * 4


def test_a_waiting_finding_is_skipped_once_an_earlier_one_takes_the_last_slot(
    tmp_path, monkeypatch
):
    src = make_repo(tmp_path, monkeypatch, {f"m{i}.py": BIG for i in range(3)})
    fake = fake_llm(monkeypatch, ["no"])
    prompts = fake_agent(monkeypatch, {})
    state = run.State(Path(":memory:"))
    state.set("demo", "untested:m1.py", attempts=run.MAX_ATTEMPTS)
    digest = Digest(escalated=["a: x"])
    run.run_repo(Target(str(src)), run.Options(False, 3, "x", False), state, digest)
    # m0: three attempts, the last slot, parked; m1: skipped; m2: three attempts, waits
    assert len(prompts) == 1 and len(fake.patch_prompts) == 2 * run.MAX_ATTEMPTS
    assert state.status("demo", "untested:m0.py") == "parked"
    assert state.attempts("demo", "untested:m1.py") == run.MAX_ATTEMPTS
    assert state.is_workable("demo", "untested:m2.py")
    assert state.attempts("demo", "untested:m2.py") == run.MAX_ATTEMPTS
    assert state.cool_down_of("demo") is None  # one parked and one waiting: no cool-down


class Killed(BaseException):
    """What SIGTERM is to the run: no handler, nothing after this point happens."""


class FakeGh:
    """The `gh` calls a push run makes, on the real bare origin: a merge really lands on main."""

    def __init__(self, monkeypatch) -> None:
        self.prs: dict[str, dict] = {}  # head branch -> {"n", "state"}
        self.issues: list[int] = []
        self.closed_issues: list[int] = []
        self.kill = ""  # "before_merge" | "after_merge": the next merge dies there
        monkeypatch.setattr(github, "sh", self)

    def __call__(self, cmd, cwd, *, check=True, timeout=0):
        if cmd[0] == "git":  # `abandon` deleting a branch that has no PR
            return workspace.sh(cmd, cwd, check=check)
        assert cmd[0] == "gh", cmd
        out = getattr(self, "_" + "_".join(cmd[1:3]).replace("-", "_"), self._ok)(cmd, cwd)
        return subprocess.CompletedProcess(cmd, *out) if isinstance(out, tuple) else out

    def _ok(self, cmd, cwd):
        return 0, "", ""

    def _issue_create(self, cmd, cwd):
        self.issues.append(len(self.issues) + 1)
        return 0, f"https://github.com/o/r/issues/{self.issues[-1]}\n", ""

    def _issue_close(self, cmd, cwd):
        self.closed_issues.append(int(cmd[3]))
        return 0, "", ""

    def _pr_list(self, cmd, cwd):
        pr = self.prs.get(cmd[cmd.index("--head") + 1])
        want = cmd[cmd.index("--state") + 1].upper()
        return 0, str(pr["n"]) if pr and pr["state"] == want else "", ""

    def _pr_create(self, cmd, cwd):
        if self.kill == "before_create":
            raise Killed
        n = len(self.prs) + 1
        self.prs[cmd[cmd.index("--head") + 1]] = {"n": n, "state": "OPEN"}
        return 0, f"https://github.com/o/r/pull/{n}\n", ""

    def _pr_merge(self, cmd, cwd):
        pr = next(p for p in self.prs.values() if p["n"] == int(cmd[3]))
        if self.kill == "before_merge":
            raise Killed
        pr["state"] = "MERGED"
        git(cwd, "push", "-q", "origin", "HEAD:main")
        if self.kill == "after_merge":
            raise Killed
        return 0, "", ""

    def _pr_view(self, cmd, cwd):
        if "state" in cmd:
            return 0, next(p["state"] for p in self.prs.values() if p["n"] == int(cmd[3])), ""
        return 0, "abc123\n", ""

    def _pr_close(self, cmd, cwd):
        pr = self.prs.get(cmd[3])
        if not pr or pr["state"] != "OPEN":
            return 1, "", "no pull requests found"
        pr["state"] = "CLOSED"
        git(cwd, "push", "-q", "origin", "--delete", cmd[3])
        return 0, "", ""


def push_run(src: Path, state: run.State) -> Digest:
    digest = Digest()
    run.run_repo(Target(str(src)), run.Options(True, 3, "x", False), state, digest)
    return digest


def killed_run(src: Path, state: run.State, gh: FakeGh, where: str) -> None:
    gh.kill = where
    with pytest.raises(Killed):
        push_run(src, state)
    gh.kill = ""


def origin_branches(tmp_path: Path) -> set[str]:
    return set(git(tmp_path / "origin.git", "branch", "--format=%(refname:short)").split())


def test_a_run_killed_after_the_pr_opened_reuses_that_pr_next_time(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))
    killed_run(src, state, gh, "before_merge")
    [branch] = gh.prs
    [fp] = [r["fp"] for r in state.rows()]
    assert state.status("demo", fp) == "open"  # the killed run recorded nothing
    digest = push_run(src, state)
    assert list(gh.prs) == [branch] and gh.prs[branch] == {"n": 1, "state": "MERGED"}
    assert len(digest.merged) == 1 and digest.merged[0].endswith("(PR #1)")
    assert state.merged_today() == 1 and state.status("demo", fp) == "merged"
    assert len(gh.issues) == 1  # the plan issue is not opened twice
    assert "import os" not in git(tmp_path / "origin.git", "show", "main:demo.py")


def test_a_run_killed_after_github_merged_closes_the_issue_next_time(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))
    killed_run(src, state, gh, "after_merge")
    [fp] = [r["fp"] for r in state.rows()]
    digest = push_run(src, state)
    assert gh.closed_issues == [1] and state.issue("demo", fp) is None
    assert digest.merged == [] and len(gh.prs) == 1  # nothing worked twice
    # the merge is found on GitHub and recorded: the budget counts it, the revert check watches it
    assert state.status("demo", fp) == "merged" and state.merged_today() == 1
    assert state.merges("demo") == [(fp, 1, "abc123")]


def test_a_run_killed_with_a_pr_open_closes_it_when_the_finding_is_gone(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))
    killed_run(src, state, gh, "before_merge")
    [branch] = gh.prs
    assert branch in origin_branches(tmp_path)
    (src / "demo.py").write_text(CODE.replace("import os\n\n\n", ""))  # the owner fixed it
    git(src, "commit", "-qam", "owner fix")
    git(src, "push", "-q", "origin", "main")
    push_run(src, state)
    assert gh.closed_issues == [1]
    assert gh.prs[branch]["state"] == "CLOSED" and branch not in origin_branches(tmp_path)


def test_a_run_killed_between_push_and_pr_leaves_no_branch_when_the_finding_is_gone(
    tmp_path, monkeypatch
):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))
    killed_run(src, state, gh, "before_create")
    [branch] = origin_branches(tmp_path) - {"main"}
    (src / "demo.py").write_text(CODE.replace("import os\n\n\n", ""))
    git(src, "commit", "-qam", "owner fix")
    git(src, "push", "-q", "origin", "main")
    push_run(src, state)
    assert branch not in origin_branches(tmp_path) and gh.prs == {}


def test_a_heal_killed_while_its_merge_waits_is_tried_again_and_reuses_its_pr(
    tmp_path, monkeypatch
):
    src = make_repo(tmp_path, monkeypatch, RED)
    fake_llm(monkeypatch, ["no"])
    fake_agent(monkeypatch, {"demo.py": RED["demo.py"].replace("a - b", "a + b")})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))
    killed_run(src, state, gh, "before_merge")
    assert state.mark("heal:demo") == ""  # the mark waits for the merge's outcome
    digest = push_run(src, state)
    assert len(gh.prs) == 1 and next(iter(gh.prs.values()))["state"] == "MERGED"
    assert digest.merged == ["demo: the test suite is green again (agent, PR #1)"]
    assert state.mark("heal:demo") != ""


def test_a_red_baseline_goes_to_the_owner_only_when_the_heal_tried_or_cannot_try():
    d = Digest()
    for why in (repair.FAILED, repair.HUNG, repair.NO_SLOT, repair.CRASHED):
        run._red_baseline("demo", why, d)
    assert len(d.owner) == 2 and len(d.problems) == 2
    assert "did not fix" in d.owner[0] and "hang" in d.owner[1]
    assert "no agent slot left, the next run" in d.problems[0]
    assert "crashed" in d.problems[1] and "next run tries again" in d.problems[1]


def settle_job(tmp_path, monkeypatch, merged_pr, merge_sha):
    state = run.State(Path(":memory:"))
    state.set("demo", "lint:x", issue=4)
    ws = workspace.Workspace("demo", tmp_path, tmp_path, "main")
    abandoned = []
    monkeypatch.setattr(github, "merged_pr", merged_pr)
    monkeypatch.setattr(github, "merge_sha", merge_sha)
    monkeypatch.setattr(github, "abandon", lambda ws, b: abandoned.append(b))
    return SimpleNamespace(ws=ws, state=state), abandoned


def test_a_failed_gh_call_leaves_the_vanished_finding_alone_for_this_run(tmp_path, monkeypatch):
    def down(ws, branch):
        raise workspace.WorkspaceError("gh pr list exit 1")

    job, abandoned = settle_job(tmp_path, monkeypatch, down, lambda ws, pr: "x")
    closed = []
    monkeypatch.setattr(github, "close_issue", lambda ws, n, why: closed.append(n) or True)
    monkeypatch.setattr(run, "lint", lambda ws, *p: [])
    job.base = run.Baseline(workspace.TestRun(True, {"totals": {}}, ""), frozenset(), [])
    run.close_vanished(job)
    assert closed == [] and job.state.issue("demo", "lint:x") == 4
    assert abandoned == [] and job.state.status("demo", "lint:x") == "open"


def test_a_push_merge_whose_sha_cannot_be_fetched_is_still_recorded(tmp_path, monkeypatch):
    src = make_repo(tmp_path, monkeypatch, {"demo.py": CODE, "tests/test_demo.py": TEST})
    gh, state = FakeGh(monkeypatch), run.State(Path(":memory:"))

    def down(ws, pr):
        raise workspace.WorkspaceError("gh pr view exit 1")

    monkeypatch.setattr(github, "merge_sha", down)
    digest = push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    assert state.status("demo", fp) == "merged" and state.attempts("demo", fp) == 0
    assert state.merges("demo") == [(fp, 1, "")]
    assert digest.merged == ["demo: " + state.rows()[0]["title"] + " (PR #1)"]
    assert len(gh.prs) == 1


def test_a_merge_whose_sha_cannot_be_fetched_is_recorded_with_an_empty_sha(tmp_path, monkeypatch):
    def down(ws, pr):
        raise workspace.WorkspaceError("gh pr view exit 1")

    job, _ = settle_job(tmp_path, monkeypatch, lambda ws, b: 7, down)
    assert run._settle_branch(job, "lint:x") is True
    assert job.state.status("demo", "lint:x") == "merged"
    assert job.state.merges("demo") == [("lint:x", 7, "")]  # reverts.check backfills it


def plan_push(tmp_path, monkeypatch):
    files = {
        "demo.py": CLAMP,
        "tests/test_demo.py": CLAMP_TEST,
        "PLAN.md": f"## Bugs\n\n- [ ] {PLAN_ITEM}\n",
    }
    src = make_repo(tmp_path, monkeypatch, files)
    fake_llm(monkeypatch, [FIX + bug_test("assert clamp(11, 0, 10) == 10")])
    return src, FakeGh(monkeypatch), run.State(Path(":memory:"))


def test_a_plan_pr_is_opened_not_merged_and_told_once(tmp_path, monkeypatch):
    src, gh, state = plan_push(tmp_path, monkeypatch)
    first = push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    [pr] = gh.prs.values()
    assert pr["state"] == "OPEN" and state.status("demo", fp) == "proposed"
    assert state.merged_today() == 0 and first.merged == []
    assert any(o.startswith("demo: PR #1 waits for your merge: ") for o in first.owner)
    assert first.new_notes
    unsent = push_run(src, state)  # the first digest never went out: told again
    assert any("PR #1 waits for your merge" in o for o in unsent.owner)
    unsent.mark_told(state)
    second = push_run(src, state)  # not taken again, not told again
    assert len(gh.prs) == 1 and state.status("demo", fp) == "proposed"
    assert not any("waits for your merge" in o for o in second.owner)


def test_an_owner_merged_plan_pr_is_recorded_as_merged(tmp_path, monkeypatch):
    src, gh, state = plan_push(tmp_path, monkeypatch)
    push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    gh.prs[run._branch_of(fp)]["state"] = "MERGED"
    (src / "PLAN.md").write_text(f"## Bugs\n\n{TODAY_TICK}{PLAN_ITEM}\n")  # ticked on main
    git(src, "commit", "-qam", "tick")
    git(src, "push", "-q", "origin", "main")
    push_run(src, state)
    assert state.status("demo", fp) == "merged" and state.merges("demo")[0][1] == 1


def test_a_plan_pr_merged_and_reverted_between_runs_frees_the_other_items(tmp_path, monkeypatch):
    src, gh, state = plan_push(tmp_path, monkeypatch)
    push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    branch = run._branch_of(fp)
    git(src, "fetch", "-q")
    git(src, "merge", "-q", "--squash", f"origin/{branch}")
    git(src, "commit", "-qm", "plan (#1)")
    sha = git(src, "rev-parse", "HEAD").strip()
    git(src, "revert", "--no-edit", sha)  # the item is open again
    git(src, "push", "-q", "origin", "main")
    gh.prs[branch]["state"] = "MERGED"
    monkeypatch.setattr(github, "merge_sha", lambda ws, pr: sha)
    push_run(src, state)
    assert state.merges("demo") == [(fp, 1, sha)] and state.proposed("demo") == []
    digest = push_run(src, state)
    assert state.status("demo", fp) == "reverted"
    assert any("merge #1 was reverted" in p for p in digest.problems)


def test_a_plan_pr_the_owner_closed_parks_the_finding(tmp_path, monkeypatch):
    src, gh, state = plan_push(tmp_path, monkeypatch)
    push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    gh.prs[run._branch_of(fp)]["state"] = "CLOSED"
    push_run(src, state)
    assert state.status("demo", fp) == "parked"


def test_an_older_closed_pr_of_the_branch_does_not_park_the_finding(tmp_path, monkeypatch):
    src, gh, state = plan_push(tmp_path, monkeypatch)
    push_run(src, state)
    [fp] = [r["fp"] for r in state.rows()]
    gh.prs[run._branch_of(fp)]["state"] = "OPEN"  # the newer PR, the one in the state
    gh.prs["old-closed"] = {"n": 99, "state": "CLOSED"}  # an older closed PR, same branch
    push_run(src, state)
    assert state.status("demo", fp) == "proposed"


def test_a_failed_gh_call_leaves_a_proposed_finding_alone(tmp_path, monkeypatch):
    def down(ws, branch):
        raise workspace.WorkspaceError("gh pr list exit 1")

    job, _ = settle_job(tmp_path, monkeypatch, down, lambda ws, pr: "x")
    job.state.set("demo", "plan:1", status="proposed", pr=3)
    monkeypatch.setattr(github, "pr_state", down)
    job.base = run.Baseline(
        workspace.TestRun(True, {}, ""), frozenset(), [SimpleNamespace(fingerprint="plan:1")]
    )
    run.settle_proposals(job)
    assert job.state.status("demo", "plan:1") == "proposed"


def test_a_vanished_proposed_finding_gets_its_open_pr_closed(tmp_path, monkeypatch):
    job, abandoned = settle_job(tmp_path, monkeypatch, lambda ws, b: None, lambda ws, pr: "x")
    job.state.set("demo", "plan:1", status="proposed", pr=3, issue=5)
    monkeypatch.setattr(github, "close_issue", lambda ws, n, why: True)
    monkeypatch.setattr(run, "lint", lambda ws, *p: [])
    job.base = run.Baseline(workspace.TestRun(True, {}, ""), frozenset(), [])
    run.close_vanished(job)
    assert run._branch_of("plan:1") in abandoned
    assert job.state.status("demo", "plan:1") == "parked"
    other = Finding("plan", "other", "a.py", 0, "m", "plan:other")
    cov = {"files": {"a.py": {"summary": {"percent_covered": 100.0}}}}
    job.base = run.Baseline(workspace.TestRun(True, cov, ""), frozenset(), [other])
    job.ws = SimpleNamespace(name="demo", root=tmp_path)
    assert run._candidates(job) == [other]


def test_a_second_plan_item_waits_while_one_is_proposed(tmp_path, monkeypatch):
    job = SimpleNamespace(ws=SimpleNamespace(name="demo"), state=run.State(Path(":memory:")))
    job.state.set("demo", "plan:1", status="proposed", pr=3)
    other = kind_finding("plan", "other")
    job.base = SimpleNamespace(findings=[other])
    assert run._candidates(job) == []
